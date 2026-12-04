"""基础搜索策略 — 提取 subscribe_search_engine 公共逻辑."""

import copy
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import log
from app.core.exceptions import (
    DownloadError,
    IndexerError,
    MediaError,
    NetworkError,
    RepositoryError,
    ServiceError,
)
from app.core.settings import settings
from app.db.engine import background_engine_context
from app.db.repositories.subscribe_repository import SubscribeRepository
from app.domain.entities.rss import SubscribeState
from app.domain.enums import SearchType
from app.domain.interfaces.rss_repo import (
    ISubscribeMovieRepository,
    ISubscribeTvEpisodeRepository,
    ISubscribeTvRepository,
)
from app.domain.lifecycle import LifecycleStage, LifecycleStatus
from app.domain.media_ref import media_series_scope_key
from app.domain.media_types import ProviderMediaType
from app.domain.season import season_number
from app.infrastructure.cache_system import get_cache_manager
from app.media import MediaService, meta_info
from app.media.metadata.gateway import MetadataContext, MetadataGateway
from app.message import Message
from app.services.downloader_core import DownloaderCore as Downloader
from app.services.filter_service import FilterService as Filter
from app.services.lifecycle_service import LifecycleProjector
from app.services.search_service import Searcher
from app.services.search_subject import SearchSubject
from app.services.series_service import SeriesService
from app.services.subscribe.coordinator import DownloadCoordinator
from app.services.subscribe.default_settings import get_default_setting
from app.services.subscribe.retry_policy import backoff_seconds, is_rate_limited
from app.services.subscribe_repo_adapter import (
    SubscribeMovieRepositoryAdapter,
    SubscribeTvEpisodeRepositoryAdapter,
    SubscribeTvRepositoryAdapter,
)
from app.sites.download.torrent import Torrent

# 订阅搜索每轮处理上限（subscribe.batch_limit 可覆盖）
_SUBSCRIBE_BATCH_DEFAULT = 20


def _record_search_lifecycle(media_info: Any, rssid: Any) -> None:
    """把订阅搜索阶段实时投影到媒体流转。"""
    try:
        identity = str(getattr(media_info, "identity_id", "") or "")
        event_key = f"search:{identity or getattr(media_info, 'title', '')}:{rssid}"
        LifecycleProjector().record_media(
            media_info,
            stage=LifecycleStage.SUBSCRIBED,
            status=LifecycleStatus.RUNNING,
            event_type="search.started",
            payload={"rssid": rssid, "source": "SUBSCRIBE"},
            event_key=event_key,
        )
    except Exception as exc:  # noqa: BLE001
        log.warn(f"[Lifecycle]记录订阅搜索阶段失败: {exc}")


def _in_background(func):
    """线程池任务使用后台连接池，避免订阅搜索占满 API 主池。"""

    def _run(item):
        with background_engine_context():
            return func(item)

    return _run


class BaseSearchStrategy:
    _batch_cursors: dict[str, int] = {}
    _metadata_gateway: MetadataGateway | None = None

    def _load_batch_cursor(self, kind: str, size: int) -> int:
        position = self._batch_cursors.get(kind, 0)
        try:
            position = self._rss_repo.get_search_cursor(kind)
        except Exception as e:  # noqa: BLE001 - 游标读取失败不应阻断搜索
            log.debug(f"[Subscribe]读取批次游标失败: {e}")
        if size <= 0:
            return 0
        position = max(0, int(position)) % size
        self._batch_cursors[kind] = position
        return position

    def _save_batch_cursor(self, kind: str, position: int) -> None:
        self._batch_cursors[kind] = position
        try:
            self._rss_repo.set_search_cursor(kind, position)
        except Exception as e:  # noqa: BLE001 - 持久化失败时退回内存游标
            log.debug(f"[Subscribe]保存批次游标失败: {e}")

    def _take_batch(self, items: list, kind: str, limit: int) -> list:
        """按轮转游标取一批，避免固定前 N 条长期饿死后续订阅。"""
        if len(items) <= limit:
            return items
        start = self._load_batch_cursor(kind, len(items))
        batch = items[start : start + limit]
        if len(batch) < limit:
            batch += items[: limit - len(batch)]
        self._save_batch_cursor(kind, (start + limit) % len(items))
        return batch

    """搜索策略基类 — 封装 movie/tv 的公共搜索/下载逻辑."""

    _movie_repo: ISubscribeMovieRepository
    _tv_repo: ISubscribeTvRepository
    _tv_episode_repo: ISubscribeTvEpisodeRepository

    LOCK_EXTEND_INTERVAL = 60

    @staticmethod
    def _seed_poster_from_subscription(media_info, rss_info: dict) -> None:
        """订阅行已有海报时同步到 MediaInfo，下载/通知链路无需再回查订阅."""
        if media_info is None:
            return
        image = str(rss_info.get("image") or "").strip()
        if image and not media_info.get_poster_image():
            media_info.poster_path = image

    def __init__(
        self,
        service: Any,
        searcher: Searcher,
        media_service: MediaService,
        downloader: Downloader,
        filter_service: Filter,
        message: Message,
        rss_repo: SubscribeRepository | None = None,
        movie_repo: ISubscribeMovieRepository | None = None,
        tv_repo: ISubscribeTvRepository | None = None,
        tv_episode_repo: ISubscribeTvEpisodeRepository | None = None,
        coordinator: DownloadCoordinator | None = None,
        system_config=None,
        metadata_gateway: MetadataGateway | None = None,
    ):
        self._service = service
        self._system_config = system_config
        self._metadata_gateway = metadata_gateway
        self._rss_repo = rss_repo or SubscribeRepository()
        if movie_repo is None:
            movie_repo = SubscribeMovieRepositoryAdapter(self._rss_repo)
        if tv_repo is None:
            tv_repo = SubscribeTvRepositoryAdapter(self._rss_repo)
        if tv_episode_repo is None:
            tv_episode_repo = SubscribeTvEpisodeRepositoryAdapter(self._rss_repo)
        self._movie_repo = movie_repo
        self._tv_repo = tv_repo
        self._tv_episode_repo = tv_episode_repo

        self._searcher = searcher
        self._coordinator = coordinator
        self._media_service = media_service
        self._downloader = downloader
        self._filter = filter_service
        self._message = message
        self._series_service = SeriesService()
        self._ident_cache = get_cache_manager().get_or_create(
            "subscribe_ident", cache_type="memory", maxsize=1000, ttl=3600
        )

    def set_coordinator(self, coordinator: DownloadCoordinator | None) -> None:
        """设置下载协调器（用于 SubscriptionMonitor 注入）."""
        self._coordinator = coordinator

    @staticmethod
    def _metadata_context(media_info: Any) -> MetadataContext:
        return MetadataContext(
            purpose="subscribe.search",
            allow_private=True,
            content_profile=str(getattr(media_info, "content_profile", "") or "default"),
        )

    @staticmethod
    def _get_batch_limit() -> int:
        """订阅搜索每轮处理上限（subscribe.batch_limit，默认 20）."""
        try:
            return max(1, int((settings.get("subscribe") or {}).get("batch_limit") or _SUBSCRIBE_BATCH_DEFAULT))
        except ValueError, TypeError:
            return _SUBSCRIBE_BATCH_DEFAULT

    def _get_batch_workers(self) -> int:
        """订阅搜索并发上限；站点配额低时应调小（如 M-Team 5/min 建议 2）."""
        try:
            value = int((settings.get("subscribe") or {}).get("batch_workers") or 3)
        except ValueError, TypeError:
            value = 3
        return max(1, min(value, 10))

    @staticmethod
    def _filter_due_retries(items: dict, state: str) -> dict:
        if state != SubscribeState.ERROR.value or not items:
            return items
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        return {
            key: item
            for key, item in items.items()
            if not item.get("next_retry_at") or str(item.get("next_retry_at")) <= now
        }

    def search_pending(self) -> None:
        """触发一次队列搜索（处理 PENDING 订阅），供事件处理器调用."""
        self._search_movies(state=SubscribeState.PENDING.value)
        self._search_tvs(state=SubscribeState.PENDING.value)

    def search_retry(self) -> None:
        """重试 ERROR 状态的订阅."""
        self._search_movies(state=SubscribeState.ERROR.value)
        self._search_tvs(state=SubscribeState.ERROR.value)

    def _get_effective_search_sites(self, rss_info: dict, mtype: ProviderMediaType) -> list | None:
        """订阅有效搜索站点.

        优先级：订阅显式配置 → 全局默认设置 → None（不限制，由用户可见站点集合决定）。
        返回 None 表示搜索全部当前用户可见站点，避免"未配置即搜不到"。
        """
        sites = rss_info.get("search_sites") or []
        if sites:
            return sites
        if not self._system_config:
            return None
        try:
            default_setting = get_default_setting(
                self._system_config,
                mtype,
                rss_info.get("content_profile"),
                rss_info.get("user_id"),
            )
            return default_setting.get("search_sites") or None
        except Exception as e:
            log.debug(f"[Subscribe]读取默认订阅设置站点失败: {e}")
            return None

    @contextmanager
    def _lock_context(self, media_info):
        """持锁期间自动续期，并在退出时释放锁。"""
        if self._coordinator is None or media_info is None:
            yield
            return

        stop_event = threading.Event()

        def _extend_loop():
            while not stop_event.wait(self.LOCK_EXTEND_INTERVAL):
                try:
                    if self._coordinator is not None:
                        self._coordinator.extend(media_info)
                except Exception as e:
                    log.debug(f"[BaseSearchStrategy] 锁续期失败: {e}")

        thread = threading.Thread(target=_extend_loop, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop_event.set()
            thread.join(timeout=1)
            self._coordinator.release(media_info)

    def _search_movies(
        self, state: str = SubscribeState.PENDING.value, rssid: int | None = None, force: bool = False
    ) -> None:
        if rssid:
            rss_movies = self._service.get_subscribe_movies(rid=rssid) if self._service else {}
        else:
            rss_movies = self._service.get_subscribe_movies(state=state) if self._service else {}
        rss_movies = self._filter_due_retries(rss_movies, state)
        if not rss_movies:
            return
        log.info(f"[Subscribe]共有 {len(rss_movies)} 个{ProviderMediaType.MOVIE.display_name}订阅需要搜索")

        def _process_one(rss_info: dict) -> None:
            if rss_info.get("fuzzy_match"):
                return
            rid = rss_info.get("id")
            name_val = rss_info.get("name")
            year_val = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            media_info = None
            try:
                is_external = (
                    self._is_external_ref(tmdbid)
                    or bool(rss_info.get("anchor_provider") and str(rss_info.get("anchor_provider")) != "tmdb")
                    or bool(rss_info.get("anchor_external_id"))
                    or str(rss_info.get("content_profile") or "default") not in ("", "default")
                )
                media_info = self._get_media_info(
                    tmdbid,
                    name_val,
                    year_val,
                    ProviderMediaType.MOVIE,
                    anchor_provider=rss_info.get("anchor_provider"),
                    anchor_external_id=rss_info.get("anchor_external_id"),
                    content_profile=str(rss_info.get("content_profile") or ""),
                )
                if media_info is not None:
                    self._seed_poster_from_subscription(media_info, rss_info)
                    if rss_info.get("content_profile"):
                        media_info.content_profile = str(rss_info.get("content_profile"))
                    media_info.anchor_provider = rss_info.get("anchor_provider")
                    media_info.anchor_external_id = rss_info.get("anchor_external_id")
                    media_info.identity_id = rss_info.get("identity_id")
                    media_info.series_key = rss_info.get("series_key")
                    media_info.provider = rss_info.get("provider")
                    media_info.metadata_ref = rss_info.get("metadata_ref")
                if not media_info or (not media_info.provider_data and not is_external):
                    log.warn(
                        f"[Subscribe]{ProviderMediaType.MOVIE.display_name} {name_val} TMDB 识别失败，标记为错误状态"
                    )
                    self._movie_repo.update_state(title=None, year=None, rssid=rid, state=SubscribeState.ERROR.value)
                    return

                media_info.set_download_info(
                    download_setting=rss_info.get("download_setting"), save_path=rss_info.get("save_path")
                )
                media_info.user_id = rss_info.get("user_id")
                media_info.keyword = keyword

                # 手动刷新允许重下，但已入库的媒体绝不能再创建下载任务。
                if force and self._service and self._service.media_exists(media_info):
                    log.info(f"[Subscribe]{name_val} 已入库，忽略刷新重新下载")
                    self._service.finish_rss_subscribe(rssid=rid, media=media_info)
                    return

                if self._coordinator and not self._coordinator.try_acquire(media_info):
                    log.info(f"[Subscribe]{ProviderMediaType.MOVIE.display_name} {name_val} 已被其他策略处理，跳过")
                    self._movie_repo.update_state(title=None, year=None, rssid=rid, state=SubscribeState.RUNNING.value)
                    return

                with self._lock_context(media_info):
                    if not over_edition and not is_external:
                        exist_flag, no_exists, _ = self._downloader.check_exists_medias(meta_info=media_info)
                        if exist_flag:
                            log.info(
                                f"[Subscribe]{ProviderMediaType.MOVIE.display_name} "
                                f"{media_info.get_title_string()} 已存在"
                            )
                            if self._service:
                                self._service.finish_rss_subscribe(rssid=rid, media=media_info)
                            return
                    else:
                        no_exists = {}
                        media_info.over_edition = over_edition
                        if rid is not None:
                            media_info.res_order = self._movie_repo.get_filter_order(rssid=rid)

                    self._movie_repo.update_state(
                        title=None, year=None, rssid=rid, state=SubscribeState.SEARCHING.value
                    )
                    _record_search_lifecycle(media_info, rid)

                    try:
                        filters = {
                            "restype": rss_info.get("filter_restype"),
                            "pix": rss_info.get("filter_pix"),
                            "team": rss_info.get("filter_team"),
                            "rule": rss_info.get("filter_rule"),
                            "include": rss_info.get("filter_include"),
                            "exclude": rss_info.get("filter_exclude"),
                            "free": rss_info.get("filter_free"),
                            "content_profile": rss_info.get("content_profile"),
                        }
                        search_result, _, _, downloaded_count = self._searcher.search_one_media(
                            media_info=media_info,
                            in_from=SearchType.SUBSCRIBE,
                            no_exists=no_exists,
                            sites=self._get_effective_search_sites(rss_info, ProviderMediaType.MOVIE),
                            filters=filters,
                            user_id=rss_info.get("user_id"),
                            force_download=force,
                        )
                        if over_edition:
                            if search_result:
                                if self._service:
                                    self._service.update_subscribe_over_edition(
                                        rtype=search_result.type, rssid=rid, media=search_result
                                    )
                            else:
                                self._movie_repo.update_state(
                                    title=None, year=None, rssid=rid, state=SubscribeState.RUNNING.value
                                )
                        elif search_result or downloaded_count:
                            # 已登记下载：标记待转移，等入库事件定稿（写历史/删订阅），
                            # 避免下载未完成或转移失败时订阅被提前删除。
                            self._movie_repo.update_state(
                                title=None, year=None, rssid=rid, state=SubscribeState.COMPLETED.value
                            )
                        else:
                            self._movie_repo.update_state(
                                title=None, year=None, rssid=rid, state=SubscribeState.RUNNING.value
                            )
                    except (
                        MediaError,
                        DownloadError,
                        IndexerError,
                        RepositoryError,
                        ServiceError,
                        NetworkError,
                    ) as exc:
                        if rid and is_rate_limited(exc):
                            delay = backoff_seconds(int(rss_info.get("retry_count") or 0) + 1)
                            self._movie_repo.schedule_rate_limit_retry(rid, delay)
                            log.warn(
                                f"[Subscribe]{ProviderMediaType.MOVIE.display_name} {name_val} 被限流，{delay}s 后重试"
                            )
                        else:
                            self._movie_repo.update_state(
                                title=None, year=None, rssid=rid, state=SubscribeState.RUNNING.value
                            )
                        log.error(
                            f"[Subscribe]{ProviderMediaType.MOVIE.display_name} {name_val}"
                            f" 订阅搜索失败：{traceback.format_exc()}"
                        )
            except Exception as exc:
                log.error(
                    f"[Subscribe]{ProviderMediaType.MOVIE.display_name} {name_val} 订阅处理失败："
                    f"{traceback.format_exc()}"
                )
                if rid:
                    try:
                        if is_rate_limited(exc):
                            delay = backoff_seconds(int(rss_info.get("retry_count") or 0) + 1)
                            self._movie_repo.schedule_rate_limit_retry(rid, delay)
                            log.warn(f"[Subscribe]订阅 {rid} 被限流，{delay}s 后重试")
                        else:
                            self._movie_repo.update_state(
                                title=None, year=None, rssid=rid, state=SubscribeState.ERROR.value
                            )
                    except Exception as update_err:
                        log.debug(f"[Subscribe]设置 ERROR 状态失败 rssid={rid}: {update_err}")

        batch_limit = self._get_batch_limit()
        if len(rss_movies) > batch_limit:
            log.info(
                f"[Subscribe]订阅数 {len(rss_movies)} 超过单轮上限 {batch_limit}，"
                f"本轮流处理前 {batch_limit} 个，其余保持 PENDING 下一轮继续"
            )
        with ThreadPoolExecutor(max_workers=self._get_batch_workers()) as executor:
            batch = self._take_batch(list(rss_movies.values()), "movie", batch_limit)
            list(executor.map(_in_background(_process_one), batch))

    def _search_tvs(
        self, state: str = SubscribeState.PENDING.value, rssid: int | None = None, force: bool = False
    ) -> None:
        if rssid:
            rss_tvs = self._service.get_subscribe_tvs(rid=rssid) if self._service else {}
        else:
            rss_tvs = self._service.get_subscribe_tvs(state=state) if self._service else {}
        rss_tvs = self._filter_due_retries(rss_tvs, state)
        if not rss_tvs:
            return
        log.info(f"[Subscribe]共有 {len(rss_tvs)} 个{ProviderMediaType.SERIES.display_name}订阅需要检索")

        def _process_one(rss_info: dict) -> None:
            if rss_info.get("fuzzy_match"):
                return
            rid = rss_info.get("id")
            name_val = rss_info.get("name")
            year_val = rss_info.get("year") or ""
            tmdbid = rss_info.get("tmdbid")
            over_edition = rss_info.get("over_edition")
            keyword = rss_info.get("keyword")

            try:
                media_info = self._get_media_info(
                    tmdbid,
                    name_val,
                    year_val,
                    ProviderMediaType.SERIES,
                    anchor_provider=rss_info.get("anchor_provider"),
                    anchor_external_id=rss_info.get("anchor_external_id"),
                    content_profile=str(rss_info.get("content_profile") or ""),
                )
                external_identity_anchor = (
                    bool(rss_info.get("anchor_provider") and rss_info.get("anchor_provider") != "tmdb")
                    or bool(rss_info.get("anchor_external_id"))
                    or str(tmdbid or "").startswith("DB:")
                    or self._is_external_ref(tmdbid)
                )
                if not media_info or (not media_info.provider_data and not external_identity_anchor):
                    log.warn(
                        f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} TMDB 识别失败，标记为错误状态"
                    )
                    self._tv_repo.update_state(
                        title=None, year=None, season=None, rssid=rid, state=SubscribeState.ERROR.value
                    )
                    return

                self._seed_poster_from_subscription(media_info, rss_info)
                if rss_info.get("content_profile"):
                    media_info.content_profile = str(rss_info.get("content_profile"))
                media_info.anchor_provider = rss_info.get("anchor_provider")
                media_info.anchor_external_id = rss_info.get("anchor_external_id")
                media_info.identity_id = rss_info.get("identity_id")
                media_info.series_key = rss_info.get("series_key")
                media_info.provider = rss_info.get("provider")
                media_info.metadata_ref = rss_info.get("metadata_ref")
                media_info.set_download_info(
                    download_setting=rss_info.get("download_setting"), save_path=rss_info.get("save_path")
                )
                media_info.user_id = rss_info.get("user_id")
                season = 1
                if rss_info.get("season"):
                    season = season_number(rss_info.get("season")) or 1
                media_info.begin_season = season
                media_info.rssid = rid
                # 订阅类型统一由画像+身份决定：动漫订阅必须落 ANIME，否则会进电视剧库。
                profile = str(getattr(media_info, "content_profile", "") or rss_info.get("content_profile") or "")
                subject = SearchSubject.classify(
                    getattr(media_info, "type", None) or ProviderMediaType.SERIES,
                    profile,
                    getattr(media_info, "anchor_provider", None),
                    getattr(media_info, "anchor_external_id", None),
                )
                if subject.display_type:
                    media_info.type = subject.display_type
                if not media_info.series_key and media_info.anchor_provider and media_info.anchor_external_id:
                    # 旧订阅/缓存行可能缺少 SERIES_KEY；按锚点解析，保证与候选资源的系列键一致。
                    try:
                        resolution = self._series_service.resolve(
                            provider=media_info.anchor_provider,
                            external_id=media_info.anchor_external_id,
                            title=name_val or media_info.title or "",
                            year=year_val or media_info.year or None,
                            season_number=season,
                            scope=str(media_info.content_profile or "default"),
                        )
                        media_info.series_key = resolution.series_key
                    except Exception as exc:  # noqa: BLE001
                        log.debug(f"[Subscribe]解析订阅系列键失败: {exc}")
                total_ep = rss_info.get("total")
                current_ep = rss_info.get("current_ep")

                # 懒更新：TMDB 集数增加时自动同步（优先季详情集数，episode_count 常滞后）
                if rid:
                    try:
                        new_total = 0
                        try:
                            if media_info.provider_data and self._metadata_gateway is not None:
                                ref = media_info.get_media_ref()
                                new_total = self._metadata_gateway.resolve_season_episode_count(
                                    context=self._metadata_context(media_info),
                                    provider=ref.provider if ref is not None else "tmdb",
                                    external_id=str(ref.external_id if ref is not None else (media_info.tmdb_id or "")),
                                    title=str(name_val or media_info.title or ""),
                                    year=str(media_info.year or year_val or "") or None,
                                    media_type=media_info.type or ProviderMediaType.SERIES,
                                    season=season,
                                    content_profile=str(media_info.content_profile or "default"),
                                    provider_data=media_info.provider_data,
                                    prefer_detail=True,
                                )
                        except Exception:  # noqa: BLE001
                            new_total = 0
                        if new_total > 0 and (total_ep is None or new_total > total_ep):
                            log.info(f"[Subscribe]{name_val} S{season} TMDB 总集数更新: {total_ep or 0} -> {new_total}")
                            old_total = int(total_ep or 0)
                            total_ep = int(new_total)
                            new_missing = list(range(old_total + 1, int(new_total) + 1))
                            self._tv_repo.update_total(rssid=rid, total_ep=int(new_total), lack_episodes=new_missing)
                    except Exception as e:  # noqa: BLE001
                        log.debug(f"[Subscribe]{name_val} TMDB 集数检查异常: {e}")
                media_info.keyword = keyword

                episodes = self._tv_episode_repo.get(rid) if rid is not None else None
                if episodes is None:
                    episodes_list = []
                    if current_ep and total_ep is not None:
                        episodes_list = list(range(current_ep, total_ep + 1))
                    elif total_ep is not None and total_ep > 0:
                        tep: int = total_ep
                        episodes_list = list(range(1, tep + 1))
                else:
                    episodes_list = episodes

                media_key = media_series_scope_key(media_info) or media_info.tmdb_id
                episode_offset = self._series_service.get_episode_offset(media_info.series_key, season)
                rss_no_exists_local = {
                    media_key: [
                        {
                            "season": season,
                            "episodes": episodes_list,
                            "total_episodes": total_ep,
                            "episode_offset": episode_offset,
                        }
                    ]
                }

                if self._coordinator and not self._coordinator.try_acquire(media_info):
                    log.info(f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} 已被其他策略处理，跳过")
                    self._tv_repo.update_state(
                        title=None, year=None, season=None, rssid=rid, state=SubscribeState.RUNNING.value
                    )
                    return

                with self._lock_context(media_info):
                    if not over_edition:
                        exist_flag, library_no_exists, _ = self._downloader.check_exists_medias(
                            meta_info=media_info, total_ep={season: total_ep}
                        )
                        if exist_flag:
                            if not library_no_exists or not library_no_exists.get(media_key):
                                log.info(
                                    f"[Subscribe]{ProviderMediaType.SERIES.display_name}"
                                    f" {media_info.get_title_string()} 订阅剧集已全部存在"
                                )
                                if self._service:
                                    self._service.finish_rss_subscribe(rssid=rss_info.get("id"), media=media_info)
                            return
                        rss_no_exists_local = Torrent.get_intersection_episodes(
                            target=rss_no_exists_local, source=library_no_exists, title=media_key
                        )
                        if rss_no_exists_local.get(media_key):
                            missing = rss_no_exists_local.get(media_key)
                            log.info(f"[Subscribe]{media_info.get_title_string()} 订阅缺失季集：{missing}")
                            if self._service:
                                self._service.update_subscribe_tv_lack(
                                    rssid=rid, media_info=media_info, seasoninfo=missing
                                )
                    else:
                        media_info.over_edition = over_edition
                        if rid is not None:
                            media_info.res_order = self._tv_repo.get_filter_order(rssid=rid)

                    self._tv_repo.update_state(
                        title=None, year=None, season=None, rssid=rid, state=SubscribeState.SEARCHING.value
                    )
                    _record_search_lifecycle(media_info, rid)
                    # 搜索站点：订阅未配置时回退到默认订阅设置的 search_sites（与手动搜索一致）。
                    # 不能直接用 rss_info.get("search_sites")，否则空列表会覆盖 effective sites → 0 站点搜索
                    sites = self._get_effective_search_sites(rss_info, ProviderMediaType.SERIES)
                    filters_tv = {
                        "restype": rss_info.get("filter_restype"),
                        "pix": rss_info.get("filter_pix"),
                        "team": rss_info.get("filter_team"),
                        "rule": rss_info.get("filter_rule"),
                        "include": rss_info.get("filter_include"),
                        "exclude": rss_info.get("filter_exclude"),
                        "free": rss_info.get("filter_free"),
                        "content_profile": rss_info.get("content_profile"),
                    }
                    had_missing_entry = bool(rss_no_exists_local.get(media_key))
                    search_result, no_exists, _, _ = self._searcher.search_one_media(
                        media_info=media_info,
                        in_from=SearchType.SUBSCRIBE,
                        no_exists=rss_no_exists_local,
                        sites=sites,
                        filters=filters_tv,
                        user_id=rss_info.get("user_id"),
                    )
                    if over_edition:
                        if search_result:
                            if self._service:
                                self._service.update_subscribe_over_edition(
                                    rtype=media_info.type, rssid=rid, media=search_result
                                )
                        else:
                            self._tv_repo.update_state(
                                title=None, year=None, season=None, rssid=rid, state=SubscribeState.RUNNING.value
                            )
                    else:
                        # 完成判定只认「正向证据」：媒体库确认整季已存在（exist_flag=True）。
                        # 不可用 library_no_exists 为空来判定完成——当 TMDB 集数未知 / 媒体库目录尚不存在 /
                        # 无转移历史时，check_exists_medias 会返回 (False, {}, ...)，那是“无法确认”而非“已完成”。
                        exist_flag, library_no_exists, _ = self._downloader.check_exists_medias(
                            meta_info=media_info, total_ep={season: total_ep}
                        )
                        if exist_flag:
                            if self._service:
                                self._service.finish_rss_subscribe(rssid=rid, media=media_info)
                        elif had_missing_entry:
                            # 下载后以更新过的 no_exists 为准；媒体库此刻可能尚未完成转移，
                            # 不能用 library_no_exists 把刚下载的集重新写回缺集。
                            remaining = (no_exists or {}).get(media_key)
                            if remaining:
                                if self._service:
                                    self._service.update_subscribe_tv_lack(
                                        rssid=rid, media_info=media_info, seasoninfo=remaining
                                    )
                            else:
                                if self._service:
                                    self._service.clear_subscribe_tv_lack(rid, media_info)
                                self._tv_repo.update_state(
                                    title=None,
                                    year=None,
                                    season=None,
                                    rssid=rid,
                                    state=SubscribeState.RUNNING.value,
                                )
                        elif library_no_exists and library_no_exists.get(media_key):
                            if self._service:
                                self._service.update_subscribe_tv_lack(
                                    rssid=rid,
                                    media_info=media_info,
                                    seasoninfo=library_no_exists.get(media_key),
                                )
                        elif no_exists and no_exists.get(media_key):
                            if self._service:
                                self._service.update_subscribe_tv_lack(
                                    rssid=rid, media_info=media_info, seasoninfo=no_exists.get(media_key)
                                )
                        else:
                            log.info(f"[Subscribe]{media_info.get_title_string()} 订阅完成情况无法确认，保持运行")
                            self._tv_repo.update_state(
                                title=None, year=None, season=None, rssid=rid, state=SubscribeState.RUNNING.value
                            )
            except (MediaError, DownloadError, IndexerError, RepositoryError, ServiceError, NetworkError) as exc:
                log.error(
                    f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} 订阅搜索失败："
                    f"{traceback.format_exc()}"
                )
                if rid and is_rate_limited(exc):
                    delay = backoff_seconds(int(rss_info.get("retry_count") or 0) + 1)
                    self._tv_repo.schedule_rate_limit_retry(rid, delay)
                    log.warn(f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} 被限流，{delay}s 后重试")
                else:
                    self._tv_repo.update_state(
                        title=None, year=None, season=None, rssid=rid, state=SubscribeState.RUNNING.value
                    )
            except Exception as exc:
                log.error(
                    f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} 订阅处理失败："
                    f"{traceback.format_exc()}"
                )
                if rid and is_rate_limited(exc):
                    delay = backoff_seconds(int(rss_info.get("retry_count") or 0) + 1)
                    self._tv_repo.schedule_rate_limit_retry(rid, delay)
                    log.warn(f"[Subscribe]{ProviderMediaType.SERIES.display_name} {name_val} 被限流，{delay}s 后重试")
                else:
                    self._tv_repo.update_state(
                        title=None, year=None, season=None, rssid=rid, state=SubscribeState.ERROR.value
                    )

        batch_limit = self._get_batch_limit()
        if len(rss_tvs) > batch_limit:
            log.info(
                f"[Subscribe]订阅数 {len(rss_tvs)} 超过单轮上限 {batch_limit}，"
                f"本轮流处理前 {batch_limit} 个，其余保持 PENDING 下一轮继续"
            )
        with ThreadPoolExecutor(max_workers=self._get_batch_workers()) as executor:
            batch = self._take_batch(list(rss_tvs.values()), "tv", batch_limit)
            list(executor.map(_in_background(_process_one), batch))

    @staticmethod
    def _is_external_ref(value) -> bool:
        """插件 provider 引用（如 content_id:START-660）不是 TMDB ID."""
        text = str(value or "")
        if ":" not in text:
            return False
        prefix = text.split(":", 1)[0].strip().upper()
        return prefix not in {"DB", "TMDB", "DOUBAN", "BANGUMI", "BGM", "BG"}

    @staticmethod
    def _tmdb_name_matches(tmdb_info, requested_name: str) -> bool:
        """校验 TMDB ID 对应的标题，防止错误 ID 把搜索改成无关影片."""
        if not tmdb_info or not requested_name:
            return False

        def norm(value: str) -> str:
            return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())

        wanted = norm(requested_name)
        if not wanted:
            return False
        candidates: list[str] = []
        for key in ("name", "title", "original_name", "original_title", "cn_name", "zh_name"):
            value = tmdb_info.get(key) if isinstance(tmdb_info, dict) else None
            if value:
                candidates.append(str(value))
        for key in ("aliases", "aka", "alternative_titles"):
            value = tmdb_info.get(key) if isinstance(tmdb_info, dict) else None
            if isinstance(value, list):
                candidates.extend(str(item) for item in value if item)
        if not candidates:
            # 明确给的是 TMDB ID 且 TMDB 没有返回标题时，保留该 provider 结果。
            return True
        return any(
            wanted in norm(candidate) or norm(candidate) in wanted for candidate in candidates if norm(candidate)
        )

    def _get_media_info(
        self,
        tmdbid,
        name,
        year,
        mtype,
        cache=True,
        anchor_provider=None,
        anchor_external_id=None,
        content_profile: str = "",
    ):
        """综合返回媒体信息；非 TMDB 来源不查询 TMDB."""
        key = (
            f"ident:{mtype}:{name or ''}:{year or ''}:{tmdbid or ''}:{anchor_provider or ''}:"
            f"{anchor_external_id or ''}:{content_profile or ''}"
        )
        cached = self._ident_cache.get(key)
        if cached is not None:
            # 识别结果会被调用方原地写入 user/season/rssid，必须返回副本，避免并发串数据。
            return copy.deepcopy(cached)

        if anchor_provider and anchor_provider != "tmdb" and anchor_external_id:
            media_info = meta_info(title=("%s %s" % (name, year)).strip(), mtype=mtype)
            media_info.tmdb_id = ""
            media_info.anchor_provider = str(anchor_provider)
            media_info.anchor_external_id = str(anchor_external_id)
            if anchor_provider == "douban":
                media_info.douban_id = str(anchor_external_id)
            media_info.type = mtype
            media_info.title = name or media_info.title
            media_info.cn_name = name or media_info.cn_name
            media_info.year = year or media_info.year
            # 核心画像（default/anime）可用 TMDB 补充海报/简介；插件画像由插件负责。
            raw_tmdb = str(tmdbid or "").strip()
            if (
                raw_tmdb.isdigit()
                and not anchor_provider
                and str(content_profile or "").strip().lower() in ("", "default", "anime")
            ):
                tmdb_info = (
                    self._metadata_gateway.cached_details("tmdb", raw_tmdb, media_type=mtype)
                    if self._metadata_gateway is not None
                    else None
                ) or {}
                if self._tmdb_name_matches(tmdb_info, str(name or "")):
                    media_info.tmdb_id = raw_tmdb
                    media_info.provider_data = tmdb_info
        elif self._is_external_ref(tmdbid):
            media_info = meta_info(title=("%s %s" % (name, year)).strip(), mtype=mtype)
            media_info.tmdb_id = ""
            media_info.anchor_provider = str(tmdbid).split(":", 1)[0].lower()
            media_info.anchor_external_id = str(tmdbid).split(":", 1)[-1]
            media_info.type = mtype
        elif str(tmdbid or "").startswith("DB:"):
            # 豆瓣锚点不再走 TMDB identify；直接按豆瓣标题/年份构造搜索媒体
            media_info = meta_info(title=("%s %s" % (name, year)).strip(), mtype=mtype)
            media_info.tmdb_id = ""
            media_info.douban_id = str(tmdbid)[3:]
            media_info.anchor_provider = "douban"
            media_info.anchor_external_id = str(tmdbid)[3:]
            media_info.type = mtype
            media_info.title = name or media_info.title
            media_info.cn_name = name or media_info.cn_name
            media_info.year = year or media_info.year
        elif str(content_profile or "").strip().lower() not in ("", "default", "anime"):
            media_info = meta_info(title=("%s %s" % (name, year)).strip(), mtype=mtype)
            media_info.tmdb_id = ""
            media_info.type = mtype
            media_info.title = name or media_info.title
            media_info.cn_name = name or media_info.cn_name
            media_info.year = year or media_info.year
        elif tmdbid and not str(tmdbid).startswith("DB:"):
            media_info = meta_info(title=("%s %s" % (name, year)).strip())
            tmdb_info = (
                self._metadata_gateway.cached_details("tmdb", tmdbid, media_type=mtype)
                if self._metadata_gateway is not None
                else None
            )
            if self._tmdb_name_matches(tmdb_info, str(name or "")):
                media_info.set_provider_data(tmdb_info)
            else:
                # 错误的历史 TMDB ID 不得覆盖标题和后续资源搜索词。
                log.warn(f"[BaseSearchStrategy] TMDB ID {tmdbid} 与标题不匹配，按原名称搜索：{name}")
                media_info.tmdb_id = ""
                media_info.provider_data = {}
            # en_name 为空或非拉丁时补全英文名，避免日语原名导致英文标题匹配失败
            if self._media_service:
                self._media_service.enrich_en_name(media_info)
            if not media_info.provider_data or not (
                hasattr(media_info, "get_poster_image") and media_info.get_poster_image()
            ):
                log.debug(f"[BaseSearchStrategy] 缺少 TMDB 信息，重新识别: {name} ({year})")
                identified = self._media_service.identify(title=f"{name} {year}".strip(), mtype=mtype)
                if identified and getattr(identified, "provider_data", None):
                    media_info = identified
        else:
            media_info = self._media_service.identify(title=f"{name} {year}".strip(), mtype=mtype)

        if media_info is not None:
            self._ident_cache.set(key, media_info)
        return media_info
