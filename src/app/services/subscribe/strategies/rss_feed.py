"""RSS Feed 轮询策略 — 从站点 RSS Feed 收集资源并匹配订阅."""

import re

import log
from app.core.constants import site_priority_order
from app.core.exceptions import (
    DownloadError,
    IndexerError,
    MediaError,
    NetworkError,
    RepositoryError,
    ServiceError,
)
from app.core.settings import settings
from app.db.repositories.download_repo_adapter import DownloadHistoryRepositoryAdapter
from app.domain.entities.rss import SubscribeState
from app.domain.enums import SearchType
from app.domain.media_ref import media_series_scope_key
from app.domain.media_type_utils import ProviderMediaTypeMapper
from app.domain.media_types import ProviderMediaType, media_type_registry
from app.domain.season import season_number
from app.media.metadata.gateway import MetadataContext, MetadataGateway
from app.media.service import MediaService
from app.message import Message
from app.services.downloader_core import DownloaderCore
from app.services.rss_automation.custom_source_service import CustomRssSourceService
from app.services.rss_processor import RssHelper
from app.services.series_service import SeriesService
from app.services.subscribe.default_settings import get_default_setting
from app.services.subscribe.management.service import SubscribeService
from app.services.subscribe.matcher import SubscribeMatcher
from app.services.subscribe.strategy_lock import strategy_lock
from app.services.subscribe_repo_adapter import SubscribeHistoryRepositoryAdapter
from app.sites.download.torrent import Torrent
from app.sites.site_cache import SiteCache
from app.sites.siteconf import SiteConf
from app.utils import ExceptionUtils, JsonUtils

_TITLE_PROFILES = {"default", "anime", "tv", "movie"}
_CODE_KEYWORD_RE = re.compile(r"^[A-Za-z]{2,12}[-_ ]?\d{2,8}(?:[-_ ]?[A-Za-z0-9]+)?$")


class RssFeedStrategy:
    """RSS Feed 轮询策略：从站点 RSS Feed 收集资源，识别媒体，匹配订阅，择优下载."""

    _metadata_gateway: MetadataGateway | None = None

    def __init__(
        self,
        media: MediaService,
        downloader: DownloaderCore,
        sites: SiteCache,
        siteconf: SiteConf,
        download_repo: DownloadHistoryRepositoryAdapter,
        rss_repo: SubscribeHistoryRepositoryAdapter,
        rsshelper: RssHelper,
        subscribe: SubscribeService | None,
        matcher: SubscribeMatcher,
        message: Message,
        coordinator=None,
        system_config=None,
        site_grant_service=None,
        custom_rss: CustomRssSourceService | None = None,
        metadata_gateway: MetadataGateway | None = None,
    ):
        self.media = media
        self._metadata_gateway = metadata_gateway
        self.sites = sites
        self.siteconf = siteconf
        self.downloader = downloader
        self.download_repo = download_repo
        self.rss_repo = rss_repo
        self.rsshelper = rsshelper
        self.subscribe = subscribe
        self.matcher = matcher
        self.message = message
        self._coordinator = coordinator
        self._system_config = system_config
        self._site_grant_service = site_grant_service
        self._custom_rss = custom_rss
        self._series_service = SeriesService()
        # 站点授权缓存：一轮轮询内按归属用户复用，避免逐订阅查库
        self._grant_cache: dict[int, dict | None] = {}

    @staticmethod
    def _metadata_context(media_info) -> MetadataContext:
        return MetadataContext(
            purpose="subscribe.rss",
            allow_private=True,
            content_profile=str(getattr(media_info, "content_profile", "") or "default"),
        )

    def _filter_subscriptions_by_site_grant(self, subs: dict, site_name: str) -> dict:
        """执行时站点授权兜底（ADR-021 4.3）：剔除归属用户未获该站点 rss 用途授权的订阅.

        user_id 为 None（系统/插件创建）或授权服务未启用时不过滤。
        """
        if self._site_grant_service is None or not site_name:
            return subs
        filtered = {}
        for key, info in subs.items():
            owner = info.get("user_id")
            if owner is None:
                filtered[key] = info
                continue
            if owner not in self._grant_cache:
                self._grant_cache[owner] = self._site_grant_service.get_visible_sites_by_id(owner)
            visible = self._grant_cache[owner]
            if visible is None or self._site_grant_service.is_site_allowed(visible, site_name, "builtin", "rss"):
                filtered[key] = info
            else:
                log.info(f"[RssFeedStrategy] 订阅 {info.get('name')}(用户{owner}) 未授权站点 {site_name}，本轮跳过")
        return filtered

    def _filter_subscriptions_for_item(self, subs: dict, item: dict) -> dict:
        """自定义 RSS 是私有来源，只允许归属用户的订阅消费。"""
        if not item.get("custom_rss"):
            return self._filter_subscriptions_by_site_grant(subs, item["site_name"])
        owner = item.get("owner_user_id")
        if owner is None:
            return {}
        return {
            key: info
            for key, info in subs.items()
            if info.get("user_id") is not None and str(info.get("user_id")) == str(owner)
        }

    def set_coordinator(self, coordinator) -> None:
        """设置下载协调器（用于 SubscriptionMonitor 注入）."""
        self._coordinator = coordinator

    @staticmethod
    def _normalize_keyword(value: str) -> str:
        return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", str(value or "")).upper()

    @classmethod
    def _subscription_keywords(cls, subscriptions: dict) -> set[str]:
        """从订阅名称/关键词/系列名提取多关键词，用于识别前的廉价预筛."""
        terms: set[str] = set()
        for info in subscriptions.values():
            profile = str(info.get("content_profile") or "default")
            keyword_text = str(info.get("keyword") or "").strip()
            descriptor = media_type_registry.resolve_profile(profile)
            code_identity = descriptor.code_identity if descriptor is not None else profile not in _TITLE_PROFILES
            # 编号型订阅以编号为准，不把宽泛的标题别名加入预筛，避免误放行。
            if code_identity and _CODE_KEYWORD_RE.match(keyword_text):
                normalized = cls._normalize_keyword(keyword_text)
                if len(normalized) >= 2:
                    terms.add(normalized)
                continue
            raw_values = [info.get("name"), info.get("keyword"), info.get("series_title")]
            aliases = info.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [aliases]
            raw_values.extend(aliases)
            for raw_value in raw_values:
                raw = str(raw_value or "").strip()
                if not raw:
                    continue
                for part in re.split(r"[/|,，、;；]+", raw):
                    value = part.strip()
                    if not value:
                        continue
                    base, _ = SeriesService.split_title_season(value)
                    for candidate in (value, base):
                        normalized = cls._normalize_keyword(candidate)
                        if len(normalized) >= 2:
                            terms.add(normalized)
        return terms

    @classmethod
    def _title_matches_keywords(cls, title: str, keywords: set[str]) -> bool:
        if not keywords:
            return True
        normalized_title = cls._normalize_keyword(title)
        return any(keyword in normalized_title for keyword in keywords)

    def run(self) -> None:
        """RSS Feed 轮询入口，由 SubscriptionMonitor 调用，持锁期间自动续期."""
        with strategy_lock("rss:download", ttl_seconds=300) as acquired:
            if not acquired:
                log.info("[RssFeedStrategy] RSS 轮询正在其他实例执行，跳过")
                return
            self._do_rss_poll()

    def _get_default_rss_sites(
        self,
        mtype: ProviderMediaType,
        content_profile: str | None = None,
        user_id: int | str | None = None,
    ) -> list:
        """读取默认订阅设置的 rss_sites（订阅未配置时的回退站点）"""
        if not self._system_config:
            return []
        try:
            default_setting = get_default_setting(self._system_config, mtype, content_profile, user_id)
            return default_setting.get("rss_sites") or []
        except Exception as e:
            log.debug(f"[RssFeedStrategy]读取默认订阅设置 RSS 站点失败: {e}")
        return []

    def _do_rss_poll(self) -> None:
        self._grant_cache = {}
        if self.sites is None:
            return
        if self.subscribe is None:
            return
        rss_sites_info = self.sites.get_sites(rss=True, public=True)
        if self._custom_rss is not None:
            rss_sites_info = [*rss_sites_info, *self._custom_rss.poll_sites()]
        if not rss_sites_info:
            return

        log.info("[RssFeedStrategy] 开始 RSS 订阅轮询...")

        rss_movies = self.subscribe.get_subscribe_movies(state=SubscribeState.RUNNING.value)
        if not rss_movies:
            log.warn(f"[RssFeedStrategy] 没有正在订阅的{ProviderMediaType.MOVIE.display_name}")
        else:
            log.info(
                "[RssFeedStrategy] {}订阅清单：{}".format(
                    ProviderMediaType.MOVIE.display_name,
                    " ".join("{}".format(info.get("name")) for info in rss_movies.values()),
                )
            )

        rss_tvs = self.subscribe.get_subscribe_tvs(state=SubscribeState.RUNNING.value)
        if not rss_tvs:
            log.warn(f"[RssFeedStrategy] 没有正在订阅的{ProviderMediaType.SERIES.display_name}")
        else:
            log.info(
                "[RssFeedStrategy] {}订阅清单：{}".format(
                    ProviderMediaType.SERIES.display_name,
                    " ".join("{}".format(info.get("name")) for info in rss_tvs.values()),
                )
            )

        if not rss_movies and not rss_tvs:
            return

        check_sites: list = []
        for rinfo in [*rss_movies.values(), *rss_tvs.values()]:
            rss_sites = rinfo.get("rss_sites")
            if rss_sites:
                check_sites += list(rss_sites)
            else:
                if rinfo in rss_tvs.values():
                    mtype = ProviderMediaType.SERIES
                else:
                    mtype = ProviderMediaType.MOVIE
                check_sites += self._get_default_rss_sites(mtype, rinfo.get("content_profile"), rinfo.get("user_id"))
        check_sites = list(set(check_sites))

        all_articles = []
        for site_info in rss_sites_info:
            if not site_info:
                continue
            site_name = site_info.get("name")
            custom_rss = bool(site_info.get("custom_rss"))
            if custom_rss:
                if site_name not in check_sites:
                    continue
            elif check_sites and site_name not in check_sites:
                continue
            rss_url = site_info.get("rssurl")
            if not rss_url:
                log.info(f"[RssFeedStrategy] {site_name} 未配置 rssurl，跳过...")
                continue
            site_id = site_info.get("id")
            site_order = site_priority_order(site_info.get("pri"))

            log.info(f"[RssFeedStrategy] 正在处理：{site_info.get('display_name') or site_name}")
            if custom_rss and self._custom_rss is not None:
                rss_articles = self._custom_rss.poll_articles(site_info["source_id"])
            else:
                rss_articles = self.rsshelper.parse_rssxml(url=rss_url)
            if rss_articles is None:
                log.error(f"[RssFeedStrategy] 站点 {site_name} RSS 链接已过期，请重新获取！")
                self.message.send_site_message(title="[RSS 链接过期提醒]", text=f"站点：{site_name}\n链接：{rss_url}")
                continue
            if not rss_articles:
                log.warn(f"[RssFeedStrategy] {site_name} 未下载到数据")
                continue

            log.info(f"[RssFeedStrategy] {site_name} 获取数据：{len(rss_articles)}")
            for article in rss_articles:
                if custom_rss and not article.get("enclosure"):
                    log.info(f"[RssFeedStrategy] {article.get('title')} 缺少下载地址，跳过")
                    continue
                all_articles.append(
                    {
                        "article": article,
                        "site_name": site_name,
                        "site_id": site_id,
                        "site_order": site_order,
                        "site_cookie": site_info.get("cookie"),
                        "site_api_key": site_info.get("api_key"),
                        "site_bearer_token": site_info.get("bearer_token"),
                        "site_ua": site_info.get("ua"),
                        "site_headers": site_info.get("headers"),
                        "site_parse": site_info.get("parse"),
                        "site_proxy": site_info.get("proxy"),
                        "site_filter_rule": site_info.get("rule"),
                        "custom_rss": custom_rss,
                        "owner_user_id": site_info.get("owner_user_id"),
                    }
                )

        if not all_articles:
            log.info("[RssFeedStrategy] 所有站点 RSS 处理结束，无有效数据")
            return

        seen_enclosures = set()
        to_identify = []
        subscription_keywords = self._subscription_keywords({**rss_movies, **rss_tvs})
        keyword_filtered = 0

        for idx, item in enumerate(all_articles):
            article = item["article"]
            title = article.get("title")
            enclosure = article.get("enclosure")

            if not title:
                continue

            if enclosure and enclosure in seen_enclosures:
                continue
            if enclosure and self.rsshelper.is_rssd_by_enclosure(enclosure):
                log.info(f"[RssFeedStrategy] {title} 已成功订阅过")
                continue
            seen_enclosures.add(enclosure or "")

            # 先用订阅关键词做廉价预筛；标题和简介都参与，避免英文标题/中文简介的资源被漏掉。
            article_text = f"{title} {article.get('description') or ''}"
            if not self._title_matches_keywords(article_text, subscription_keywords):
                keyword_filtered += 1
                log.debug(f"[RssFeedStrategy] 关键词预筛跳过：{title}")
                continue

            to_identify.append({"idx": idx, "title": title})

        if keyword_filtered:
            log.info(
                f"[RssFeedStrategy] 关键词预筛：{len(all_articles)} 条资源 -> "
                f"{len(to_identify)} 条进入元数据识别，跳过 {keyword_filtered} 条"
            )

        identify_results = {}
        if to_identify:
            log.info(f"[RssFeedStrategy] 批量识别 {len(to_identify)} 条不重复结果 ...")
            try:
                batch_results = self.media.identify_batch(to_identify)
                for item, info in zip(to_identify, batch_results, strict=False):
                    identify_results[item["idx"]] = info
            except (MediaError, NetworkError) as e:
                log.error(f"[RssFeedStrategy] 批量识别出错: {e}")
            except Exception as e:  # noqa: BLE001
                # 单条资源解析异常不应中断整轮 RSS，保留堆栈便于定位
                ExceptionUtils.exception_traceback(e)
                log.error(f"[RssFeedStrategy] 批量识别出现未预期异常: {e}")

        rss_download_torrents = []
        rss_no_exists = {}

        for idx, item in enumerate(all_articles):
            try:
                article = item["article"]
                title = article.get("title")
                if not title:
                    continue

                enclosure = article.get("enclosure")
                page_url = article.get("link")
                size = article.get("size")
                site_name = item["site_name"]
                site_id = item["site_id"]
                site_order = item["site_order"]

                log.info(f"[RssFeedStrategy] 开始处理：{title}")

                if idx not in identify_results:
                    continue
                media_info = identify_results[idx]
                if not media_info:
                    log.warn(f"[RssFeedStrategy] {title} 无法识别出媒体信息！")
                    continue
                elif not media_info.provider_data:
                    log.info(f"[RssFeedStrategy] {title} 识别为 {media_info.get_name()} 未匹配到 TMDB 媒体信息")

                media_info.set_torrent_info(
                    size=size, page_url=page_url, site=site_name, site_order=site_order, enclosure=enclosure
                )

                ref = media_info.get_media_ref()
                season_episode = media_info.get_season_episode_string()
                if ref is not None and ref.provider != "tmdb":
                    is_done = getattr(self.download_repo, "is_completed_by_identity", None)
                    if is_done and is_done(
                        identity_id=getattr(media_info, "identity_id", None),
                        anchor_provider=ref.provider,
                        anchor_external_id=ref.external_id,
                        season_episode=season_episode,
                    ):
                        log.info(f"[RssFeedStrategy] {title} 已完成下载，跳过")
                        continue
                elif media_info.tmdb_id and self.download_repo.is_completed_by_tmdb(
                    str(media_info.tmdb_id), season_episode
                ):
                    log.info(f"[RssFeedStrategy] {title} 已完成下载，跳过")
                    continue

                match_flag, match_msg, match_info = self.matcher.match(
                    media_info=media_info,
                    rss_movies=self._filter_subscriptions_for_item(rss_movies, item),
                    rss_tvs=self._filter_subscriptions_for_item(rss_tvs, item),
                    site_id=site_id,
                    site_filter_rule=item["site_filter_rule"],
                    site_cookie=item["site_cookie"],
                    site_api_key=item.get("site_api_key"),
                    site_bearer_token=item.get("site_bearer_token"),
                    site_parse=item["site_parse"],
                    site_ua=item["site_ua"],
                    site_headers=JsonUtils.is_valid_json(item["site_headers"])
                    and JsonUtils.loads(item["site_headers"])
                    or {},
                    site_proxy=item["site_proxy"],
                )

                for msg in match_msg:
                    log.info(f"[RssFeedStrategy] {msg}")

                if not match_flag:
                    if match_info and any("站点属性解析失败" in m for m in match_msg):
                        # ANIME 存于电视剧表：按 to_tmdb 映射，避免误写电影表
                        rtype = ProviderMediaTypeMapper.to_tmdb(media_info.type) or ProviderMediaType.MOVIE.value
                        self.subscribe.update_rss_state(rtype, match_info.get("id"), SubscribeState.ERROR.value)
                        log.warn(f"[RssFeedStrategy] {match_info.get('name')} 站点属性解析失败，标记为错误状态")
                    continue

                if not match_info.get("fuzzy_match"):
                    ref = media_info.get_media_ref()
                    if not media_info.provider_data and ref is not None and self._metadata_gateway is not None:
                        media_info.set_provider_data(
                            self._metadata_gateway.details(ref.provider, ref.external_id, media_type=media_info.type)
                        )
                    elif not media_info.provider_data and media_info.tmdb_id and self._metadata_gateway is not None:
                        media_info.set_provider_data(
                            self._metadata_gateway.details("tmdb", media_info.tmdb_id, media_type=media_info.type)
                        )
                    if not media_info.provider_data:
                        # 插件内容画像/非 TMDB 锚点不依赖 TMDB provider_data；
                        # 命中订阅后继续走下载，避免插件订阅被静默跳过。
                        profile = str(match_info.get("content_profile") or "default")
                        anchor_provider = str(match_info.get("anchor_provider") or "")
                        if profile in ("", "default") and anchor_provider in ("", "tmdb"):
                            continue

                    if not match_info.get("over_edition"):
                        if media_info.type == ProviderMediaType.MOVIE:
                            exist_flag, rss_no_exists, _ = self.downloader.check_exists_medias(
                                meta_info=media_info, no_exists=rss_no_exists
                            )
                        else:
                            season = 1
                            if match_info.get("season"):
                                season = season_number(match_info.get("season")) or 1
                            total_ep = match_info.get("total")
                            current_ep = match_info.get("current_ep")
                            # 懒更新：TMDB 集数增加时自动同步，避免订阅停留在旧集数
                            # 优先用季详情集数（12h 缓存，episode_count 常滞后），失败再退回主详情
                            if match_info.get("id") and media_info.tmdb_id:
                                try:
                                    new_total = 0
                                    if self._metadata_gateway is not None:
                                        new_total = self._metadata_gateway.resolve_season_episode_count(
                                            context=self._metadata_context(media_info),
                                            provider="tmdb",
                                            external_id=str(media_info.tmdb_id or ""),
                                            title=str(media_info.title or ""),
                                            year=str(media_info.year or "") or None,
                                            media_type=media_info.type or ProviderMediaType.SERIES,
                                            season=season,
                                            content_profile=str(media_info.content_profile or "default"),
                                            provider_data=media_info.provider_data,
                                            prefer_detail=True,
                                        )
                                    if new_total > 0 and (total_ep is None or new_total > total_ep):
                                        log.info(
                                            f"[RssFeedStrategy] {media_info.get_title_string()} S{season} "
                                            f"TMDB 总集数更新: {total_ep or 0} -> {new_total}"
                                        )
                                        old_total = int(total_ep or 0)
                                        total_ep = int(new_total)
                                        new_missing = list(range(old_total + 1, int(new_total) + 1))
                                        self.subscribe._tv_repo.update_total(
                                            rssid=match_info.get("id"),
                                            total_ep=int(new_total),
                                            lack_episodes=new_missing,
                                        )
                                except Exception as e:  # noqa: BLE001
                                    log.debug(f"[RssFeedStrategy] TMDB 集数检查异常: {e}")
                            episodes = self.subscribe.get_subscribe_tv_episodes(match_info.get("id"))
                            if episodes is None:
                                episodes = []
                                if current_ep:
                                    episodes = list(range(int(current_ep), int(total_ep or 0) + 1))
                            media_key = media_series_scope_key(media_info) or media_info.tmdb_id
                            if media_key not in rss_no_exists:
                                rss_no_exists[media_key] = []
                            # 同一季可能因多条匹配规则被多次收集，按季覆盖而非追加，
                            # 否则重复条目会让后续策略对同一缺失季重复下载
                            season_entries = rss_no_exists[media_key]
                            series_key = str(match_info.get("series_key") or "")
                            entry = {
                                "season": season,
                                "episodes": episodes,
                                "total_episodes": total_ep,
                                "episode_offset": self._series_service.get_episode_offset(series_key, season),
                            }
                            for season_pos, exist in enumerate(season_entries):
                                if exist.get("season") == season:
                                    season_entries[season_pos] = entry
                                    break
                            else:
                                season_entries.append(entry)
                            exist_flag, library_no_exists, _ = self.downloader.check_exists_medias(
                                meta_info=media_info, total_ep={season: total_ep}
                            )
                            rss_no_exists = Torrent.get_intersection_episodes(
                                target=rss_no_exists, source=library_no_exists, title=media_key
                            )
                            if rss_no_exists.get(media_key):
                                missing = rss_no_exists.get(media_key)
                                log.info(f"[RssFeedStrategy] {media_info.get_title_string()} 订阅缺失季集：{missing}")
                        if exist_flag:
                            continue
                    else:
                        if media_info.type != ProviderMediaType.MOVIE and media_info.get_episode_list():
                            log.info(
                                f"[RssFeedStrategy] {media_info.get_title_string()}{media_info.get_season_string()} "
                                f"正在洗版，过滤掉季集不完整的资源：{title}"
                            )
                            continue
                        if not self.subscribe.check_subscribe_over_edition(
                            rtype=media_info.type, rssid=match_info.get("id"), res_order=match_info.get("res_order")
                        ):
                            log.info(
                                f"[RssFeedStrategy] {media_info.get_title_string()}{media_info.get_season_string()} "
                                f"正在洗版，跳过低优先级或同优先级资源：{title}"
                            )
                            continue

                if self.sites.check_ratelimit(site_id):
                    continue

                media_info.content_profile = str(match_info.get("content_profile") or media_info.content_profile or "")
                media_info.anchor_provider = match_info.get("anchor_provider")
                media_info.anchor_external_id = match_info.get("anchor_external_id")
                media_info.identity_id = match_info.get("identity_id")
                media_info.series_key = match_info.get("series_key")
                media_info.provider = match_info.get("provider")
                media_info.metadata_ref = match_info.get("metadata_ref")
                media_info.set_torrent_info(
                    res_order=match_info.get("res_order"),
                    filter_rule=match_info.get("filter_rule"),
                    over_edition=match_info.get("over_edition"),
                    download_volume_factor=match_info.get("download_volume_factor"),
                    upload_volume_factor=match_info.get("upload_volume_factor"),
                    rssid=match_info.get("id"),
                    sibling_rssids=match_info.get("sibling_rssids"),
                )
                media_info.set_download_info(
                    download_setting=match_info.get("download_setting"), save_path=match_info.get("save_path")
                )
                media_info.user_id = match_info.get("user_id")
                self.rsshelper.insert_rss_torrents(media_info)
                if media_info not in rss_download_torrents:
                    rss_download_torrents.append(media_info)
            except (MediaError, DownloadError, IndexerError, RepositoryError, ServiceError, NetworkError) as e:
                ExceptionUtils.exception_traceback(e)
                log.error(f"[RssFeedStrategy] 处理 RSS 发生错误：{e!s}")
                continue
            except Exception as e:  # noqa: BLE001
                # 未预期异常（如对 None 做正则）不应中断整轮 RSS：记录堆栈后跳过本条
                ExceptionUtils.exception_traceback(e)
                log.error(f"[RssFeedStrategy] 处理 RSS 出现未预期异常：{e!s}")
                continue

        log.info(f"[RssFeedStrategy] 所有 RSS 处理结束，共 {len(rss_download_torrents)} 个有效资源")
        self._download_matched_torrents(rss_download_torrents=rss_download_torrents, rss_no_exists=rss_no_exists)

    def _download_matched_torrents(self, rss_download_torrents, rss_no_exists):
        if not rss_download_torrents:
            return

        if self.subscribe is None:
            return
        if self.downloader is None:
            return
        pending_rss_torrents = []
        updated_rss_torrents = []

        def __mark_downloaded(download_item, mtype=ProviderMediaType.SERIES):
            # 下载成功（已按真实种子清单判定覆盖所需集）→ 登记为“待转移”：
            # 不删订阅、不写历史、不发通知；定稿由转移落盘确认，转移失败可回滚重下。
            if not download_item:
                return
            if not download_item.rssid or download_item.rssid in pending_rss_torrents:
                return
            pending_rss_torrents.append(download_item.rssid)
            if self.subscribe is None:
                return
            if mtype in (ProviderMediaType.SERIES, ProviderMediaType.ANIME):
                # 整季已覆盖：清空缺集，防止状态短暂回退到 RUNNING 时旧缺集再次触发下载
                self.subscribe.clear_subscribe_tv_lack(download_item.rssid, download_item)
            self.subscribe.update_rss_state(mtype, download_item.rssid, SubscribeState.COMPLETED.value)
            if mtype != ProviderMediaType.SERIES:
                return
            # 同媒体其他用户的订阅联动置为待转移（共享媒体库，ADR-021 记账分离）
            for sibling_id in getattr(download_item, "sibling_rssids", None) or []:
                if sibling_id in pending_rss_torrents:
                    continue
                pending_rss_torrents.append(sibling_id)
                log.info(f"[RssFeedStrategy] 联动登记待转移兄弟订阅 rssid={sibling_id}（同一媒体共享下载）")
                self.subscribe.update_rss_state(ProviderMediaType.SERIES, sibling_id, SubscribeState.COMPLETED.value)

        def __update_tv_rss(download_item, left_media):
            if not download_item or not left_media:
                return
            if not download_item.rssid or download_item.rssid in updated_rss_torrents:
                return
            updated_rss_torrents.append(download_item.rssid)
            if self.subscribe is None:
                return
            self.subscribe.update_subscribe_tv_lack(
                rssid=download_item.rssid, media_info=download_item, seasoninfo=left_media
            )

        def __update_over_edition(download_item):
            if not download_item:
                return
            if not download_item.rssid or download_item.rssid in updated_rss_torrents:
                return
            if download_item.get_episode_list():
                return
            updated_rss_torrents.append(download_item.rssid)
            if self.subscribe is None:
                return
            self.subscribe.update_subscribe_over_edition(
                rtype=download_item.type, rssid=download_item.rssid, media=download_item
            )

        # 同一轮 RSS 中同一资源可能因多条规则/多个条目被重复收集，
        # 先去重，避免对同一 dl 链接反复解析种子、反复下载触发站点限流
        seen_urls: set[str] = set()
        unique_media: list = []
        for _m in rss_download_torrents:
            _enclosure = getattr(_m, "enclosure", "") or ""
            _key = (
                _enclosure
                if _enclosure and not _enclosure.startswith("magnet:")
                else (getattr(_m, "page_url", "") or "")
            )
            _key = _key or str(getattr(_m, "rssid", "") or "")
            if not _key:
                unique_media.append(_m)
                continue
            if _key in seen_urls:
                log.info(f"[RssFeedStrategy] 重复候选已去重，跳过：{_key[:120]}")
                continue
            seen_urls.add(_key)
            unique_media.append(_m)
        rss_download_torrents = unique_media

        # 电影同一订阅的跨站候选必须在排序后再收敛（见下方 best_movies），
        # 不能在这里按 RSS 原始顺序先保留第一条，否则站点/做种优先失效。

        for media in rss_download_torrents:
            if media.type not in (ProviderMediaType.SERIES, ProviderMediaType.ANIME):
                continue
            if media.begin_episode is not None:
                continue
            if not media.enclosure or media.enclosure.startswith("magnet:"):
                continue
            try:
                episodes, file_path = self.downloader.get_torrent_episodes(media.enclosure, media.page_url)
                # 不删除种子文件：同轮后续策略会复用该解析结果与文件路径，避免重复取链
                # 消耗站点下载配额；临时文件由 temp_manager 定期清理。
                if episodes:
                    media.total_episodes = len(episodes)
                    media.begin_episode = min(episodes)
                    media.end_episode = max(episodes)
                    log.info(
                        f"[RssFeedStrategy] {media.org_string or media.title} 解析种子实际集数：{len(episodes)} 集"
                    )
                else:
                    log.info(f"[RssFeedStrategy] {media.org_string or media.title} 解析种子未识别出集数，视为单集")
            except DownloadError as e:
                log.debug(f"[RssFeedStrategy] 解析种子失败：{e!s}")

        def _rss_sort_key(x):
            episode_list = x.get_episode_list() if hasattr(x, "get_episode_list") else []
            episode_count = max(len(episode_list), getattr(x, "total_episodes", 0))
            if episode_count > 1:
                collection_priority = 2
            elif (
                getattr(x, "type", None) in (ProviderMediaType.SERIES, ProviderMediaType.ANIME)
                and getattr(x, "begin_season", None) is not None
                and getattr(x, "begin_episode", None) is None
            ):
                collection_priority = 1
            else:
                collection_priority = 0
            download_order = (settings.get("pt") or {}).get("download_order")
            # 规则固定第二，与下载优先规则一致
            if download_order == "seeder":
                return (
                    collection_priority,
                    episode_count,
                    x.seeders,
                    x.res_order,
                    x.site_order,
                )
            return (collection_priority, episode_count, x.site_order, x.res_order, x.seeders)

        rss_download_torrents.sort(key=_rss_sort_key, reverse=True)

        if self._coordinator:
            filtered = []
            for item in rss_download_torrents:
                if self._coordinator.try_acquire(item):
                    filtered.append(item)
                else:
                    log.info(f"[RssFeedStrategy] {item.title} 已被其他策略锁定，跳过")
            rss_download_torrents = filtered

        # 电影订阅同一 rssid 保留排序后的前几个候选：首选站点下载失败时
        # Downloader 会继续尝试备用源；成功一个后策略层会停止该电影。
        max_movie_candidates = 3
        movie_candidate_counts: dict = {}
        selected_movies = []
        for media in rss_download_torrents:
            if getattr(media, "type", None) != ProviderMediaType.MOVIE:
                selected_movies.append(media)
                continue
            rssid = getattr(media, "rssid", None)
            if rssid is None:
                selected_movies.append(media)
                continue
            count = movie_candidate_counts.get(rssid, 0)
            if count >= max_movie_candidates:
                log.info(f"[RssFeedStrategy] 订阅 {rssid} 备用候选已达上限，跳过：{media.title}")
                continue
            movie_candidate_counts[rssid] = count + 1
            selected_movies.append(media)
        rss_download_torrents = selected_movies

        try:
            download_items, _ = self.downloader.batch_download(
                SearchType.SUBSCRIBE, rss_download_torrents, rss_no_exists
            )

            if download_items:
                for item in download_items:
                    if not item.rssid:
                        continue
                    item_eps = item.get_episode_list() if hasattr(item, "get_episode_list") else []
                    raw_name = f"{getattr(item, 'org_string', '') or ''} {getattr(item, 'rev_string', '') or ''}"
                    whole_season_hint = bool(
                        re.search(r"complete|全集|合集|\bFin\b|全\s*\d+\s*[集话話]", raw_name, re.IGNORECASE)
                    )
                    # 整季由“季号 / 集数范围或清单 / 全集标记”识别；三者皆无才算无法判定
                    known_season_episode = (
                        bool(item_eps)
                        or getattr(item, "begin_season", None) is not None
                        or bool(getattr(item, "total_episodes", 0))
                        or whole_season_hint
                    )
                    if item.over_edition:
                        __update_over_edition(item)
                    elif getattr(item, "type", None) == ProviderMediaType.MOVIE:
                        # 电影：登记待转移，转移落盘确认后定稿
                        __mark_downloaded(item, ProviderMediaType.MOVIE)
                    elif not known_season_episode:
                        # 季号与集号范围都无法识别：不据此判定订阅完成，避免误判，交给下一轮
                        log.warn(f"[RssFeedStrategy]{getattr(item, 'org_string', '')} 未识别到季集，不判定订阅完成")
                        __update_tv_rss(
                            item,
                            rss_no_exists.get(media_series_scope_key(item) or item.tmdb_id) if rss_no_exists else None,
                        )
                    elif not rss_no_exists or not rss_no_exists.get(media_series_scope_key(item) or item.tmdb_id):
                        __mark_downloaded(item)
                    else:
                        __update_tv_rss(item, rss_no_exists.get(media_series_scope_key(item) or item.tmdb_id))
                log.info(f"[RssFeedStrategy] 实际下载了 {len(download_items)} 个资源")
            else:
                log.info("[RssFeedStrategy] 未下载到任何资源")
        finally:
            if self._coordinator:
                for item in rss_download_torrents:
                    self._coordinator.release(item)
