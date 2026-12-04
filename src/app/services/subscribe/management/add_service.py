"""Subscribe add service - 添加订阅."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Any, cast

import httpx

import log
from app.domain.entities.rss import SubscribeState
from app.domain.enums import SubscribeType, SystemConfigKey
from app.domain.media_types import ProviderMediaType
from app.domain.season import season_number
from app.events import Event
from app.events.constants import SUBSCRIBE_ADD
from app.events.payloads import SubscribeAddPayload
from app.infrastructure.image_proxy.referer_registry import image_referer_registry
from app.media import meta_info
from app.media.display_image_policy import unwrap_display_image_url
from app.media.metadata.gateway import MetadataContext, MetadataGateway
from app.services.search_subject import SearchSubject
from app.services.series_service import SeriesService
from app.services.subscribe.default_settings import get_default_setting
from app.services.subscribe.management.utils import gen_rss_note
from app.services.web.utils import WebUtils


def _provider_is_virtual(provider: str, metadata_gateway: MetadataGateway | None) -> bool:
    if metadata_gateway is None:
        return False
    return metadata_gateway.provider_is_virtual(provider)


def _is_concrete_source(value: Any, metadata_gateway: MetadataGateway | None) -> bool:
    source = str(value or "").strip().lower()
    if not source or source in {"content_id", "unknown"}:
        return False
    return not _provider_is_virtual(source, metadata_gateway)


def _source_from_record(record: Any, provider: str, metadata_gateway: MetadataGateway | None) -> str:
    """从插件记录中选出真实来源：显式来源 > refs > provider 本身."""
    if isinstance(record, dict):
        extra = record.get("extra") or {}
        refs = record.get("refs") or []
    else:
        extra = getattr(record, "extra", None) or {}
        refs = getattr(record, "refs", None) or []
    if not isinstance(extra, dict):
        extra = {}
    value = extra.get("source_provider")
    if _is_concrete_source(value, metadata_gateway):
        return str(value).strip().lower()
    for ref in refs:
        value = ref.get("provider") if isinstance(ref, dict) else getattr(ref, "provider", None)
        if _is_concrete_source(value, metadata_gateway):
            return str(value).strip().lower()
    return provider if _is_concrete_source(provider, metadata_gateway) else ""


def _resolve_provider_poster(
    provider: str,
    external_id: str,
    media_type: Any,
    metadata_gateway: MetadataGateway | None = None,
) -> tuple[str, str]:
    """从插件元数据解析真实海报和真实来源；失败时不使用 TMDB 占位图."""
    if metadata_gateway is not None:
        try:
            record = metadata_gateway.lookup(
                provider,
                external_id,
                context=MetadataContext(purpose="subscribe.poster", allow_private=True),
                media_type=media_type,
            )
        except Exception:  # noqa: BLE001
            return "", ""
        if not record:
            return "", ""
        images = record.get("images") or {}
        posters = images.get("poster") or []
        poster = str((posters[0] or {}).get("url") or "") if posters and isinstance(posters[0], dict) else ""
        source = _source_from_record(record, provider, metadata_gateway)
        if not source and posters:
            source = str((posters[0] or {}).get("provider") or "") if isinstance(posters[0], dict) else ""
        return poster, source
    return "", ""


def _split_provider_ref(value: Any) -> tuple[str, str] | None:
    """拆分 `<provider>:<external_id>`，并归一化 DB/BG/TMDB 等旧前缀.

    以显式字面前缀为准；只有旧别名才映射到规范 provider key，
    避免 registry 的 ref_prefix 映射把插件 provider 误判成 tmdb/douban。
    """
    if value is None:
        return None
    text = str(value).strip()
    if ":" not in text:
        return None
    provider, external_id = text.split(":", 1)
    provider = provider.strip().lower()
    external_id = external_id.strip()
    if not provider or not external_id:
        return None
    aliases = {
        "db": "douban",
        "douban": "douban",
        "bgm": "bangumi",
        "bg": "bangumi",
        "bangumi": "bangumi",
        "tmdb": "tmdb",
    }
    return aliases.get(provider, provider), external_id


def _preferred_profile_poster(
    image: str,
    content_profile: str | None,
    mediaid: str | int | None,
    media_type: Any,
    metadata_gateway: MetadataGateway | None = None,
) -> str:
    """自定义画像优先使用插件元数据海报，并验证外部图片可访问性。"""
    if not image or not content_profile or content_profile == "default":
        return image
    ref = _split_provider_ref(mediaid)
    if ref:
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(
            _resolve_provider_poster,
            content_profile,
            ref[1],
            media_type,
            metadata_gateway,
        )
        try:
            poster, _source = future.result(timeout=3)
        except Exception:  # noqa: BLE001 - 超时/失败回退原图
            poster = ""
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        if poster:
            return poster
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        referer = image_referer_registry.resolve(image)
        if referer:
            headers["Referer"] = referer
        with httpx.Client(timeout=2.5, follow_redirects=True) as client:
            response = client.get(image, headers=headers)
            if response.status_code < 400:
                return image
    except Exception as exc:  # noqa: BLE001
        log.debug(f"[Subscribe]海报可访问性检查失败，使用空海报: {exc}")
    return ""


class SubscribeAddService:
    """添加订阅服务"""

    _metadata_gateway: MetadataGateway | None = None

    def __init__(
        self,
        movie_repo,
        tv_repo,
        media_service,
        message,
        event_bus,
        system_config,
        web_utils: WebUtils,
        download_repo=None,
        transfer_history_manager=None,
        site_cache=None,
        indexer_service=None,
        series_service=None,
        metadata_gateway: MetadataGateway | None = None,
    ):
        self._movie_repo = movie_repo
        self._tv_repo = tv_repo
        self._media = media_service
        self._message = message
        self._event_bus = event_bus
        self._system_config = system_config
        self._web_utils = web_utils
        self._download_repo = download_repo
        self._transfer_history_manager = transfer_history_manager
        self._metadata_gateway = metadata_gateway
        self._site_cache = site_cache
        self._indexer_service = indexer_service
        self._series_service = series_service or SeriesService()

    @property
    def _metadata(self):
        return self._metadata_gateway

    @staticmethod
    def _context(*, content_profile: str | None, allow_private: bool, permissions: set[str] | None) -> MetadataContext:
        return MetadataContext(
            permissions=frozenset(permissions or ()),
            content_profile=str(content_profile or "default"),
            purpose="subscribe.add",
            allow_private=allow_private,
        )

    def _metadata_lookup(
        self,
        provider: str,
        external_id: str,
        *,
        content_profile: str | None,
        allow_private: bool,
        permissions: set[str] | None,
        media_type: ProviderMediaType | None = None,
    ):
        if self._metadata_gateway is None:
            return None
        return self._metadata_gateway.lookup(
            provider,
            external_id,
            context=self._context(
                content_profile=content_profile,
                allow_private=allow_private,
                permissions=permissions,
            ),
            media_type=media_type,
            content_profile=content_profile,
        )

    def _season_episode_count(
        self,
        *,
        provider: str,
        external_id: str,
        title: str,
        year: str | None,
        media_type: ProviderMediaType,
        season: int,
        content_profile: str,
        allow_private: bool,
        permissions: set[str] | None,
        provider_data: dict[str, Any] | None = None,
        prefer_detail: bool = False,
    ) -> int:
        if self._metadata_gateway is None:
            return 0
        return self._metadata_gateway.resolve_season_episode_count(
            context=self._context(
                content_profile=content_profile,
                allow_private=allow_private,
                permissions=permissions,
            ),
            provider=provider,
            external_id=external_id,
            title=title,
            year=year,
            media_type=media_type,
            season=season,
            content_profile=content_profile,
            provider_data=provider_data,
            prefer_detail=prefer_detail,
        )

    @property
    def default_subscribe_setting_tv(self) -> dict | None:
        return self._system_config.get(SystemConfigKey.DefaultSubscribeSettingTV) or {}

    @property
    def default_subscribe_setting_mov(self) -> dict | None:
        return self._system_config.get(SystemConfigKey.DefaultSubscribeSettingMovie) or {}

    def _identity_fields(
        self,
        media_info,
        mtype,
        mediaid=None,
        metadata_policy=None,
        content_profile=None,
        naming_profile=None,
    ) -> dict:
        if self._metadata_gateway is None:
            return {}
        return self._metadata_gateway.link_subscription(
            media_info,
            media_type=mtype,
            mediaid=mediaid,
            metadata_policy=metadata_policy,
            content_profile=content_profile,
            naming_profile=naming_profile,
        ).as_kwargs()

    def _provider_media_info(
        self,
        provider: str,
        external_id: str,
        *,
        name: str | None,
        year: Any,
        content_profile: str | None,
        allow_private: bool,
        permissions: set[str] | None,
        media_type: ProviderMediaType | None = None,
        season: int | None = None,
    ):
        """用插件 provider 的详情构造 MediaInfo，自定义画像不走 TMDB 查询."""
        if self._metadata is None:
            return None
        try:
            record = self._metadata_lookup(
                provider,
                external_id,
                media_type=media_type,
                content_profile=content_profile,
                allow_private=allow_private,
                permissions=permissions,
            )
        except Exception as exc:  # noqa: BLE001 - provider 失败回退旧查询
            log.warn(f"[SubscribeAdd] provider 详情查询失败 {provider}:{external_id}: {exc}")
            return None
        if not record:
            return None
        title = record.get("title") or name or external_id
        poster = record.get("poster")
        if not poster:
            images = record.get("images") or {}
            posters = images.get("poster") or []
            if posters:
                poster = posters[0].get("url")
        subject = SearchSubject.classify(
            media_type or record.get("media_type"),
            content_profile,
            provider,
            external_id,
        )
        resolved_type = (
            subject.display_type or media_type or ProviderMediaType.from_value(str(record.get("media_type") or ""))
        )
        if resolved_type not in (ProviderMediaType.MOVIE, ProviderMediaType.SERIES, ProviderMediaType.ANIME):
            resolved_type = ProviderMediaType.MOVIE
        media_info = meta_info(title=title, mtype=resolved_type)
        media_info.title = title
        media_info.cn_name = title
        media_info.year = str(record.get("year") or year or "") or None
        media_info.poster_path = poster or ""
        actors = [
            str(item.get("name"))
            for item in (record.get("credits") or [])
            if isinstance(item, dict) and item.get("role") in ("actor", "actress") and item.get("name")
        ]
        overview = str(record.get("overview") or "").strip()
        if not overview and actors:
            overview = f"演员：{' / '.join(actors[:12])}"
        media_info.overview = overview
        media_info.type = resolved_type
        extra = record.get("extra") or {}
        # 豆瓣等“一季一个条目”的来源，该条目自身只有一季，季号固定为 1；
        # 标题里的“第二季”只是条目标题，不作为订阅季号，避免生成第2季空目录。
        season_no = season_number(season) or 1
        total_episodes = (
            record.get("episode_count")
            or extra.get("bangumi.eps")
            or extra.get("douban.episodes_count")
            or extra.get("total_episodes")
        )
        for item in record.get("seasons") or []:
            if not isinstance(item, dict):
                continue
            if int(item.get("season_number") or -1) == season_no:
                total_episodes = item.get("episode_count") or total_episodes
                break
        if str(total_episodes or "").isdigit():
            media_info.total_episodes = int(str(total_episodes))
        media_info.begin_season = season_no
        media_info.content_profile = content_profile or record.get("content_profile") or "default"
        return media_info

    def _default_setting_for(
        self,
        mtype: Any,
        content_profile: str | None,
        user_id: int | str | None = None,
    ) -> dict:
        """按用户、载体和内容画像读取默认订阅设置；用户级缺失回退全局."""
        return get_default_setting(self._system_config, mtype, content_profile, user_id)

    def add_rss_subscribe(
        self,
        mtype: Any,
        name: str | None,
        year: Any,
        channel: str | None = None,
        keyword: str | None = None,
        season: int | None = None,
        fuzzy_match: bool = False,
        mediaid: str | None = None,
        metadata_ref: str | None = None,
        provider: str | None = None,
        rss_sites: list[str] | str | None = None,
        search_sites: list[str] | str | None = None,
        # None = 未显式指定，新增时应用默认订阅设置的"洗版"；显式 True/False 以调用方为准
        over_edition: bool | int | None = None,
        filter_restype: str | None = None,
        filter_pix: str | None = None,
        filter_team: str | None = None,
        filter_rule: int | str | None = None,
        filter_include: str | None = None,
        filter_exclude: str | None = None,
        filter_free: bool | None = None,
        image: str | None = None,
        save_path: str | None = None,
        download_setting: int | str | None = None,
        total_ep: int | None = None,
        current_ep: int | None = None,
        state: str = SubscribeState.PENDING.value,
        rssid: int | None = None,
        in_from: str | None = None,
        user_name: str | None = None,
        user_id: int | None = None,
        metadata_policy: str | None = None,
        content_profile: str | None = None,
        naming_profile: str | None = None,
        allow_private: bool = False,
        permissions: set[str] | None = None,
    ) -> tuple[int, str, Any]:
        """添加电影、电视剧订阅（user_id 为订阅归属用户，None 为系统/插件创建）"""
        if not name:
            return -1, "标题或类型有误", None
        if image:
            image = unwrap_display_image_url(image)
            image = _preferred_profile_poster(
                image,
                content_profile,
                mediaid,
                mtype,
                self._metadata_gateway,
            )
        year = int(year) if str(year).isdigit() else ""
        requested_season = season
        series_key = None

        # 新增订阅且未显式传值时，应用默认订阅设置
        if not rssid:
            default_rss_setting = self._default_setting_for(mtype, content_profile, user_id)
            if default_rss_setting:
                default_restype = default_rss_setting.get("restype")
                default_pix = default_rss_setting.get("pix")
                default_team = default_rss_setting.get("team")
                default_rule = default_rss_setting.get("rule")
                default_include = default_rss_setting.get("include")
                default_exclude = default_rss_setting.get("exclude")
                default_free = default_rss_setting.get("free")
                default_download_setting = default_rss_setting.get("download_setting")
                default_over_edition = default_rss_setting.get("over_edition")
                default_rss_sites = default_rss_setting.get("rss_sites")
                default_search_sites = default_rss_setting.get("search_sites")
                default_save_path = default_rss_setting.get("save_path")
                if filter_restype is None and default_restype:
                    filter_restype = default_restype
                if filter_pix is None and default_pix:
                    filter_pix = default_pix
                if filter_team is None and default_team:
                    filter_team = default_team
                if filter_rule is None and default_rule:
                    filter_rule = int(default_rule) if str(default_rule).isdigit() else None
                if filter_include is None and default_include:
                    filter_include = default_include
                if filter_exclude is None and default_exclude:
                    filter_exclude = default_exclude
                if filter_free is None and default_free is not None:
                    filter_free = bool(default_free)
                if over_edition is None and default_over_edition is not None:
                    over_edition = 1 if str(default_over_edition) == "1" else 0
                if download_setting is None and default_download_setting is not None:
                    download_setting = (
                        int(default_download_setting)
                        if str(default_download_setting).replace("-", "").isdigit()
                        else None
                    )
                # 订阅创建时把默认站点/目录写入订阅自身，编辑时无需再依赖运行时兜底。
                if not rss_sites and default_rss_sites:
                    rss_sites = default_rss_sites
                if not search_sites and default_search_sites:
                    search_sites = default_search_sites
                if not save_path and default_save_path:
                    save_path = str(default_save_path)

        # 未配置默认站点时，把当前可见站点固化为订阅快照，避免编辑时读不到。
        site_cache = getattr(self, "_site_cache", None)
        indexer_service = getattr(self, "_indexer_service", None)
        if not rss_sites and site_cache is not None:
            try:
                rss_sites = site_cache.get_site_names(rss=True)
            except Exception as exc:  # noqa: BLE001 - 站点快照失败不阻断订阅
                log.warn(f"[Subscribe]读取订阅站点快照失败: {exc}")
        if not search_sites and indexer_service is not None:
            try:
                search_sites = indexer_service.get_user_indexer_names()
            except Exception as exc:  # noqa: BLE001
                log.warn(f"[Subscribe]读取搜索站点快照失败: {exc}")
        rss_sites = rss_sites or []
        if isinstance(rss_sites, str):
            rss_sites = rss_sites.split(",")
        search_sites = search_sites or []
        if isinstance(search_sites, str):
            search_sites = search_sites.split(",")
        over_edition = 1 if over_edition else 0
        filter_rule = int(str(filter_rule)) if str(filter_rule).isdigit() else 0
        total_ep = int(str(total_ep)) if str(total_ep).isdigit() else None
        current_ep = int(str(current_ep)) if str(current_ep).isdigit() else None
        download_setting = int(str(download_setting)) if str(download_setting).replace("-", "").isdigit() else -1
        fuzzy_match = bool(fuzzy_match)

        provider_ref = _split_provider_ref(metadata_ref)
        source_provider = str(provider or (provider_ref[0] if provider_ref else "")).strip().lower() or None
        source_ref = str(metadata_ref).strip() if metadata_ref else None
        if not fuzzy_match:
            media_info = None
            if provider_ref:
                descriptor = (
                    self._metadata_gateway.provider_descriptor(provider_ref[0])
                    if self._metadata_gateway is not None
                    else None
                )
                if name and getattr(descriptor, "visibility", "public") == "private":
                    # 私有插件来源已有标题时先落库，详情和海报由插件列表异步补全，
                    # 避免被外部详情源/Cloudflare 请求阻塞。
                    media_info = meta_info(title=name, mtype=mtype)
                    media_info.title = name
                    media_info.cn_name = name
                    media_info.year = year or media_info.year
                    media_info.type = mtype
                    media_info.content_profile = content_profile or "default"
                    if image:
                        media_info.poster_path = image
                    # 只有缺海报时才同步抓详情；已有海报直接落库，避免聚合详情阻塞订阅。
                    if not media_info.poster_path:
                        poster, real_source = _resolve_provider_poster(
                            provider_ref[0],
                            provider_ref[1],
                            mtype,
                            self._metadata_gateway,
                        )
                        if poster:
                            media_info.poster_path = poster
                        if real_source:
                            media_info.provider_data = {
                                **(getattr(media_info, "provider_data", None) or {}),
                                "source_provider": real_source,
                            }
                else:
                    media_info = self._provider_media_info(
                        provider_ref[0],
                        provider_ref[1],
                        name=name,
                        year=year,
                        content_profile=content_profile,
                        allow_private=allow_private,
                        permissions=permissions,
                        media_type=mtype,
                        season=season_number(season),
                    )
                if media_info is not None:
                    media_info.tmdb_id = provider_ref[1] if provider_ref[0] == "tmdb" else ""
                    mtype = media_info.type
                    # 插件详情源熔断/超时时，用内容画像聚合源补海报，避免订阅卡片空白。
                    if not media_info.poster_path and content_profile:
                        profile_ref = _split_provider_ref(mediaid)
                        if profile_ref:
                            poster, _ = _resolve_provider_poster(
                                content_profile,
                                profile_ref[1],
                                mtype,
                                self._metadata_gateway,
                            )
                            if poster:
                                media_info.poster_path = poster
                    # 元数据来源判定为动漫时同步切换内容画像，避免落库成默认电视剧。
                    if mtype == ProviderMediaType.ANIME and str(content_profile or "").strip() in ("", "default"):
                        content_profile = "anime"
                        media_info.content_profile = "anime"
                    anchor_ref = _split_provider_ref(mediaid)
                    if anchor_ref:
                        media_info.anchor_provider = anchor_ref[0]
                        media_info.anchor_external_id = anchor_ref[1]
                    if not keyword:
                        # 动漫按标题搜索；只有插件内容画像才用内容编号/锚点作为关键词。
                        profile_key = str(content_profile or "").strip()
                        prefer_anchor = profile_key not in ("", "default", "anime")
                        if prefer_anchor and anchor_ref:
                            # 插件内容画像的锚点可能误带完整标题；关键词只取内容编号段。
                            keyword = str(anchor_ref[1]).strip().split()[0]
                        else:
                            keyword = media_info.title or name or provider_ref[1]
                    if keyword and str(keyword).startswith("content_id:"):
                        keyword = str(keyword).split(":", 1)[1]
                    media_info.keyword = keyword
                    media_info.provider = source_provider
                    media_info.metadata_ref = source_ref
            if media_info is None and mediaid:
                media_info = self._web_utils.get_mediainfo_from_id(mtype=mtype, mediaid=mediaid)
                if not season and media_info:
                    season = media_info.begin_season
            elif media_info is None:
                if season:
                    title = "%s %s 第%s季".strip() % (name, year, season)
                else:
                    title = "%s %s".strip() % (name, year)
                media_info = (
                    self._metadata_gateway.resolve_by_title(
                        title=title,
                        media_type=mtype,
                        year=str(year or "") or None,
                        strict=bool(year),
                        cache=False,
                        context=self._context(
                            content_profile=content_profile,
                            allow_private=allow_private,
                            permissions=permissions,
                        ),
                    )
                    if self._metadata_gateway is not None
                    else None
                )
            if media_info is None:
                # 外部详情源失败时，订阅已带锚点/海报就不应失败；用请求信息建立最小身份。
                if name and (mediaid or source_ref or image):
                    media_info = meta_info(title=name, mtype=mtype)
                    media_info.title = name
                    media_info.cn_name = name
                    media_info.year = year or media_info.year
                    media_info.type = mtype
                    media_info.content_profile = content_profile or "default"
                    media_info.provider = source_provider
                    media_info.metadata_ref = source_ref
                    anchor_ref = _split_provider_ref(mediaid or source_ref)
                    if anchor_ref:
                        media_info.anchor_provider = anchor_ref[0]
                        media_info.anchor_external_id = anchor_ref[1]
                    if image:
                        media_info.poster_path = image
                else:
                    return 1, "无法查询到媒体信息", None
            if image:
                media_info.poster_path = image
            has_source = bool(
                media_info.provider_data
                or getattr(media_info, "douban_id", None)
                or str(mediaid or "").startswith(("DB:", "BG:"))
                or getattr(media_info, "anchor_provider", None)
                or provider_ref is not None
            )
            if not has_source:
                return 1, "无法查询到媒体信息", None
            if media_info.type != ProviderMediaType.MOVIE:
                if not season:
                    if media_info.provider_data:
                        total_seasoninfo = (
                            self._metadata_gateway.season_summaries(media_info.provider_data)
                            if self._metadata_gateway is not None
                            else []
                        )
                        if not total_seasoninfo:
                            return 2, "获取剧集信息失败", media_info
                        total_seasoninfo = sorted(total_seasoninfo, key=lambda x: x.get("season_number"), reverse=True)
                        season = total_seasoninfo[0].get("season_number")
                        total_episode = total_seasoninfo[0].get("episode_count")
                    else:
                        season = media_info.begin_season or 1
                        total_episode = media_info.total_episodes or 0
                else:
                    total_episode = total_ep or (
                        self._season_episode_count(
                            provider="tmdb",
                            external_id=str(getattr(media_info, "tmdb_id", "") or ""),
                            title=str(media_info.title or name or ""),
                            year=str(media_info.year or year or "") or None,
                            media_type=mtype,
                            season=season_number(season) or 1,
                            content_profile=str(content_profile or "default"),
                            allow_private=allow_private,
                            permissions=permissions,
                            provider_data=media_info.provider_data,
                        )
                        if media_info.provider_data
                        else (media_info.total_episodes or 0)
                    )
                if not total_episode:
                    # 豆瓣/Bangumi 等非 TMDB 来源没有 provider_data，不能只依赖 TMDB 季集接口。
                    # 统一走 MetadataService 的 provider 优先级解析，避免总集数落成 0。
                    ref = media_info.get_media_ref()
                    source_provider = (
                        str(getattr(media_info, "anchor_provider", "") or "")
                        or (ref.provider if ref is not None else "")
                        or str(provider or "")
                    )
                    source_external = str(getattr(media_info, "anchor_external_id", "") or "") or (
                        ref.external_id if ref is not None else ""
                    )
                    if self._metadata is not None and source_provider and source_external:
                        try:
                            total_episode = self._season_episode_count(
                                provider=source_provider,
                                external_id=source_external,
                                title=str(name or media_info.title or ""),
                                year=str(media_info.year or year or "") or None,
                                media_type=mtype,
                                season=(season_number(season) or 1),
                                content_profile=str(content_profile or "default"),
                                allow_private=allow_private,
                                permissions=permissions,
                            )
                        except Exception as exc:  # noqa: BLE001 - 季集解析失败保留 0，订阅仍可编辑
                            log.warn(f"[SubscribeAdd]解析季集数失败 {name} S{season}: {exc}")
                if not total_episode and media_info.provider_data:
                    return 3, f"第{season}季获取剧集数失败，请确认该季是否存在", media_info
                media_info.begin_season = season_number(season) or 0
                media_info.total_episodes = int(total_episode or 0)
                series_key = None
                if mtype in (ProviderMediaType.SERIES, ProviderMediaType.ANIME):
                    series_provider = str(
                        getattr(media_info, "anchor_provider", "")
                        or getattr(media_info, "provider", "")
                        or provider
                        or ""
                    )
                    series_external = str(getattr(media_info, "anchor_external_id", "") or "")
                    if not series_external:
                        ref = _split_provider_ref(mediaid or metadata_ref)
                        if ref:
                            series_provider, series_external = ref
                    if not series_external and media_info.tmdb_id:
                        series_provider, series_external = "tmdb", str(media_info.tmdb_id)
                    series_service = getattr(self, "_series_service", None)
                    if series_provider and series_external and series_service is not None:
                        try:
                            resolution = series_service.resolve(
                                provider=series_provider,
                                external_id=str(series_external),
                                title=str(name or media_info.title or ""),
                                year=str(media_info.year or year or "") or None,
                                season_number=requested_season,
                                scope=str(content_profile or "default"),
                                total_episodes=media_info.total_episodes,
                            )
                        except Exception as exc:  # noqa: BLE001 - 规范剧集失败不阻断订阅
                            log.warn(f"[Subscribe]规范剧集解析失败，继续使用原锚点: {exc}")
                        else:
                            series_key = resolution.series_key
                            media_info.begin_season = resolution.season_number
                            # 续订断点必须按“解析后的真实季”查询；否则 S02 新订阅会拿 S01 的
                            # 转移历史把 current_ep 推到 total+1，导致整季被判为无缺失、无法下载。
                            season = resolution.season_number
                            setattr(media_info, "series_key", resolution.series_key)
                            if resolution.title:
                                # 统一剧集模型：标题用母标题，季由 SEASON 字段表达
                                media_info.title = resolution.title
                                base_keyword, _ = SeriesService.split_title_season(str(keyword or ""))
                                keyword = base_keyword or resolution.title
                                name = resolution.title
                if total_ep:
                    total = int(total_ep)
                else:
                    total = int(media_info.total_episodes or 0)
                # 重订阅续订：始终从转移记录/下载历史推导断点（历史推导只向前，不倒退），
                # 避免重新订阅从头重复下载已下载剧集，或前端传入旧 current_ep 导致进度卡住。
                # current_ep 语义 = 首个待下载集（与 RSS 兜底 range(current_ep, total+1) 一致）；
                # 已获得连续 N 集 → 首个待下载 = N+1。转移记录集数最可靠，二者取较大值。
                # 重订阅续订：统一按 media_ref/identity 查询历史，TMDB 只是 provider 之一。
                ref = media_info.get_media_ref()
                identity_id = getattr(media_info, "identity_id", None)
                if ref is not None or identity_id:
                    continue_ep = 0
                    sub_start = int(current_ep) if current_ep and str(current_ep).isdigit() else 1
                    season_no = season_number(season) or 1
                    media_type = str(media_info.type.value) if media_info.type else None
                    identity_ref = f"id:{identity_id}" if identity_id else ""
                    provider_ref = f"{ref.provider}:{ref.external_id}" if ref is not None else ""
                    if self._transfer_history_manager:
                        for ref_key in [value for value in (identity_ref, provider_ref) if value]:
                            try:
                                continue_ep = max(
                                    continue_ep,
                                    self._transfer_history_manager.get_contiguous_transferred_episode_by_ref(
                                        ref_key,
                                        season_no,
                                        media_type=media_type,
                                        start=sub_start,
                                    ),
                                )
                            except Exception as e:  # noqa: BLE001
                                log.debug(f"[SubscribeAdd] 查询转移历史失败: {e}")
                    if self._download_repo:
                        for ref_identity in [identity_id, None]:
                            if not ref_identity and ref is None:
                                continue
                            try:
                                continue_ep = max(
                                    continue_ep,
                                    self._download_repo.get_contiguous_completed_episode_by_ref(
                                        identity_id=ref_identity,
                                        anchor_provider=ref.provider if ref is not None else None,
                                        anchor_external_id=ref.external_id if ref is not None else None,
                                        season=season_no,
                                        start=sub_start,
                                    ),
                                )
                            except Exception as e:  # noqa: BLE001
                                log.debug(f"[SubscribeAdd] 查询下载历史失败: {e}")
                    if continue_ep > 0:
                        current_ep = max(current_ep or 0, continue_ep + 1)
                        log.info(
                            f"[SubscribeAdd]{media_info.get_title_string()} S{season} "
                            f"身份历史已有 {continue_ep} 集，从第 {current_ep} 集开始续订"
                        )
                if not current_ep and total:
                    # 新订阅未指定进度时，首个待下载集必须是 1，不能落成 0。
                    current_ep = 1
                if current_ep:
                    # 首个待下载集为 current_ep → 缺失集数 = total - current_ep + 1
                    lack = max(0, total - current_ep + 1)
                else:
                    lack = total
                if not total_ep:
                    total_ep = total
                identity_fields = self._identity_fields(
                    media_info,
                    mtype,
                    mediaid,
                    metadata_policy,
                    content_profile,
                    naming_profile,
                )
                rssid = self._tv_repo.insert(
                    media_info=media_info,
                    total=total,
                    lack=lack,
                    series_key=series_key,
                    **identity_fields,
                    state=state,
                    rss_sites=rss_sites,
                    search_sites=search_sites,
                    over_edition=over_edition,
                    filter_restype=filter_restype,
                    filter_pix=filter_pix,
                    filter_team=filter_team,
                    filter_rule=filter_rule,
                    filter_include=filter_include,
                    filter_exclude=filter_exclude,
                    filter_free=filter_free,
                    save_path=save_path,
                    download_setting=download_setting,
                    total_ep=total_ep,
                    current_ep=current_ep,
                    fuzzy_match=0,
                    desc=media_info.overview,
                    note=gen_rss_note(media_info),
                    keyword=keyword,
                    user_id=user_id,
                    provider=source_provider,
                    metadata_ref=source_ref,
                )
                code = 0 if rssid not in (-1, 9) else rssid
            else:
                identity_fields = self._identity_fields(
                    media_info,
                    mtype,
                    mediaid,
                    metadata_policy,
                    content_profile,
                    naming_profile,
                )
                rssid = self._movie_repo.insert(
                    media_info=media_info,
                    state=state,
                    **identity_fields,
                    rss_sites=rss_sites,
                    search_sites=search_sites,
                    over_edition=over_edition,
                    filter_restype=filter_restype,
                    filter_pix=filter_pix,
                    filter_team=filter_team,
                    filter_rule=filter_rule,
                    filter_include=filter_include,
                    filter_free=filter_free,
                    filter_exclude=filter_exclude,
                    save_path=save_path,
                    download_setting=download_setting,
                    fuzzy_match=0,
                    desc=media_info.overview,
                    note=gen_rss_note(media_info),
                    keyword=keyword,
                    user_id=user_id,
                    provider=source_provider,
                    metadata_ref=source_ref,
                )
                code = 0 if rssid not in (-1, 9) else rssid
        else:
            media_info = meta_info(title=name, mtype=mtype)
            media_info.title = name
            media_info.type = mtype
            if mtype == ProviderMediaType.ANIME and str(content_profile or "").strip() in ("", "default"):
                content_profile = "anime"
            media_info.content_profile = content_profile or "default"
            media_info.keyword = keyword
            media_info.content_profile = content_profile or "default"
            media_info.provider = source_provider
            media_info.metadata_ref = source_ref
            if image:
                media_info.poster_path = image
            if year:
                media_info.year = str(year)
            if season and not getattr(media_info, "series_key", None):
                media_info.begin_season = season_number(season) or 0
            if mtype == ProviderMediaType.MOVIE:
                identity_fields = self._identity_fields(
                    media_info,
                    mtype,
                    mediaid,
                    metadata_policy,
                    content_profile,
                    naming_profile,
                )
                rssid = self._movie_repo.insert(
                    media_info=media_info,
                    state=SubscribeState.RUNNING.value,
                    **identity_fields,
                    rss_sites=rss_sites,
                    search_sites=search_sites,
                    over_edition=over_edition,
                    filter_restype=filter_restype,
                    filter_pix=filter_pix,
                    filter_team=filter_team,
                    filter_rule=filter_rule,
                    filter_free=filter_free,
                    filter_include=filter_include,
                    filter_exclude=filter_exclude,
                    save_path=save_path,
                    download_setting=download_setting,
                    fuzzy_match=1,
                    keyword=keyword,
                    user_id=user_id,
                    provider=source_provider,
                    metadata_ref=source_ref,
                )
                code = 0 if rssid not in (-1, 9) else rssid
            else:
                identity_fields = self._identity_fields(
                    media_info,
                    mtype,
                    mediaid,
                    metadata_policy,
                    content_profile,
                    naming_profile,
                )
                rssid = self._tv_repo.insert(
                    media_info=media_info,
                    total=0,
                    lack=0,
                    series_key=series_key,
                    **identity_fields,
                    state=SubscribeState.RUNNING.value,
                    rss_sites=rss_sites,
                    search_sites=search_sites,
                    over_edition=over_edition,
                    filter_restype=filter_restype,
                    filter_pix=filter_pix,
                    filter_team=filter_team,
                    filter_free=filter_free,
                    filter_rule=filter_rule,
                    filter_include=filter_include,
                    filter_exclude=filter_exclude,
                    save_path=save_path,
                    download_setting=download_setting,
                    fuzzy_match=1,
                    keyword=keyword,
                    user_id=user_id,
                    provider=source_provider,
                    metadata_ref=source_ref,
                )
                code = 0 if rssid not in (-1, 9) else rssid

        if code == 0:
            # 归属信息必须先写入再发布事件/发通知，否则事件订阅方和定向通知会丢失 owner。
            media_info.user_name = user_name
            media_info.user_id = user_id
            self._event_bus.publish(
                Event(
                    event_type=SUBSCRIBE_ADD,
                    payload=asdict(
                        SubscribeAddPayload(
                            media=media_info.to_dict(),
                            rssid=rssid,
                            rss_sites=cast(list[str], rss_sites),
                            search_sites=cast(list[str], search_sites),
                            over_edition=bool(over_edition),
                            filter_restype=filter_restype,
                            filter_pix=filter_pix,
                            filter_team=filter_team,
                            filter_rule=filter_rule,
                            save_path=save_path,
                            download_setting=download_setting,
                            total_ep=total_ep,
                            current_ep=current_ep,
                            fuzzy_match=fuzzy_match,
                            keyword=keyword,
                        )
                    ),
                ),
            )
            # 通知必须使用最终落库的锚点/策略，而不是用户点击时的 TMDB 来源。
            if identity_fields:
                media_info.identity_id = identity_fields.get("identity_id") or getattr(media_info, "identity_id", None)
                media_info.anchor_provider = identity_fields.get("anchor_provider") or ""
                media_info.anchor_external_id = identity_fields.get("anchor_external_id") or ""
                media_info.content_profile = identity_fields.get("content_profile") or ""
                setattr(media_info, "metadata_policy", identity_fields.get("metadata_policy") or "")
            self._message.send_subscribe_success_message(
                in_from=cast(SubscribeType, in_from or SubscribeType.Manual),
                media_info=media_info,
            )
            return code, "添加订阅成功", media_info
        elif code == 9:
            return code, "订阅已存在", media_info
        else:
            return code, "添加订阅失败", media_info
