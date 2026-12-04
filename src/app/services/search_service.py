"""
SearchService - 搜索业务层

按 Clean Architecture 拆分为：
- SearchQueryBuilder：搜索词构建
- SearchExecutor：并发搜索执行（统一线程池生命周期）
- SearchResultDeduplicator：搜索结果去重
- SearchResultProcessor：结果过滤、排序、入库、择优下载
- Searcher：对外保留的入口类（兼容旧调用）
- SearchService：Service 层包装
"""

import os
import re
import time
from concurrent.futures import as_completed
from typing import Any

import log
from app.core.exceptions import RepositoryError, ServiceError
from app.core.settings import settings
from app.db.repositories.transfer_repository import TransferRepository
from app.domain.enums import ProgressKey, SearchType, channel_key, channel_name
from app.domain.interfaces.download_repo import IDownloadHistoryRepository
from app.domain.interfaces.search_repo import ISearchRepository
from app.domain.media_types import ProviderMediaType
from app.events import Event
from app.events.bus import EventBus
from app.events.constants import SEARCH_START
from app.events.payloads import SearchStartPayload
from app.infrastructure.distributed_lock.lock_manager import get_lock_manager
from app.infrastructure.progress import ProgressTracker
from app.infrastructure.thread import ThreadExecutor
from app.media import meta_info
from app.media.metadata.aliases import select_aliases
from app.media.service import MediaService
from app.message import Message
from app.schemas.search import SearchMediasResultDTO, SearchOneMediaResultDTO
from app.services.downloader_core import DownloaderCore as Downloader
from app.services.indexer_service import IndexerService
from app.services.search_result_normalizer import normalize_search_result
from app.services.search_subject import SearchSubject
from app.services.subscription_download_guard import SubscriptionDownloadGuard
from app.sites.search.search_gate import get_site_search_gate
from app.storage.backend_resolver import storage_path_exists
from app.utils.string_utils import StringUtils

# 合集/多集资源不能用标题里的首个数字补成单集，否则整季包会被当成单集下载。
_PACK_EPISODE_HINT = re.compile(
    r"(?i)(?:complete|全集|合集|全\s*\d+\s*[集话話]"
    r"|\bS\d{1,2}\s*E\s*\d{1,4}\s*[-~]\s*E?\d{1,4}\b"
    r"|\bE(?:P)?\s*\d{1,4}\s*[-~]\s*E?\d{1,4}\b"
    r"|(?<![\w.])\d{1,3}\s*[-~]\s*\d{1,3}(?![\w.]))"
)


def _strip_season_suffix(name: str) -> str:
    """去掉“第二季 / Season 2 / S02”后缀，搜索词用母标题更容易命中资源."""
    value = str(name or "").strip()
    if not value:
        return ""
    try:
        parsed = StringUtils.get_keyword_from_string(value)
        keyword = str(parsed[1] or "").strip() if parsed else ""
        return keyword or value
    except Exception:  # noqa: BLE001 - 解析失败保留原名
        return value


class SearchQueryBuilder:
    """
    搜索查询构建器
    职责：根据媒体信息构建多语言搜索词列表
    """

    @staticmethod
    def build_search_names(media_info, metadata_gateway: Any) -> tuple[list[str], int]:
        """
        根据媒体信息构建多语言搜索词列表
        :return: (搜索词列表, 建议最大并发数)
        """
        # 统一由 SearchSubject 决定身份搜索模式，避免各层重复判断画像名称。
        profile = str(getattr(media_info, "content_profile", "") or "").strip()
        subject = SearchSubject.classify(
            getattr(media_info, "type", None),
            profile,
            getattr(media_info, "anchor_provider", ""),
            getattr(media_info, "tmdb_id", "") or getattr(media_info, "anchor_external_id", ""),
        )
        if subject.search_mode == "code":
            # 代码身份优先用锚点番号；订阅关键词可能是完整标题，不能覆盖番号。
            keyword = (
                str(getattr(media_info, "anchor_external_id", "") or "").split(":")[-1]
                or media_info.keyword
                or str(getattr(media_info, "tmdb_id", "") or "").split(":", 1)[-1]
            )
            if keyword:
                return [str(keyword)], 1

        search_name_list = []
        keyword = str(media_info.keyword or "").strip()
        identity_values = {
            str(getattr(media_info, "anchor_external_id", "") or ""),
            str(getattr(media_info, "tmdb_id", "") or "").split(":")[-1],
        }
        if keyword and keyword not in identity_values:
            search_name_list.append(keyword)

        # 中文名
        if media_info.cn_name:
            search_cn_name = media_info.cn_name
        else:
            search_cn_name = media_info.title

        raw_aliases = [str(item).strip() for item in (getattr(media_info, "aliases", None) or []) if str(item).strip()]
        aliases = select_aliases(
            search_cn_name,
            getattr(media_info, "original_title", None),
            raw_aliases,
            countries=getattr(media_info, "countries", None),
            original_language=getattr(media_info, "original_language", None),
        )

        # 英文名优先复用已持久化的多语言别名，避免每次搜索都请求 provider。
        search_en_name = None
        if media_info.en_name:
            search_en_name = media_info.en_name
        elif media_info.original_language == "en":
            search_en_name = media_info.original_title
        else:
            search_en_name = next(
                (item for item in aliases if any("a" <= ch.lower() <= "z" for ch in item)),
                None,
            )
            if not search_en_name and metadata_gateway is not None:
                search_en_name = metadata_gateway.en_title(media_info) or None

        def append_name(value: str | None) -> None:
            text = str(value or "").strip()
            if text and text not in search_name_list:
                search_name_list.append(text)

        for name in (search_cn_name, search_en_name):
            if not name:
                continue
            append_name(_strip_season_suffix(str(name)))
            append_name(str(name))
        for alias_text in aliases:
            append_name(_strip_season_suffix(alias_text))
            append_name(alias_text)
            if len(search_name_list) >= 4:
                break

        # 开启多语言搜索
        max_workers = 1
        try:
            multi_lang = settings.get("laboratory").get("search_multi_language")
        except ServiceError, RepositoryError:
            raise
        except Exception:
            multi_lang = False
        if multi_lang:
            # 多语言标题已在 aliases 中持久化，直接用别名展开，不再实时请求 provider。
            max_workers = len(search_name_list)

        # 去重（保持顺序；keyword 常与中文名相同）
        seen = set()
        deduped = []
        for n in search_name_list:
            if n and n not in seen:
                seen.add(n)
                deduped.append(n)
        return deduped, max(1, min(len(deduped), max_workers))


class SearchExecutor:
    """
    搜索执行器
    职责：统一管理搜索线程池生命周期，执行并发搜索
    """

    def __init__(self, max_workers: int = 8, thread_name_prefix: str = "search"):
        self._max_workers = max_workers
        self._thread_name_prefix = thread_name_prefix

    def execute(
        self, search_func, search_names: list, filter_args: dict, media_info, in_from: SearchType, progress_updater=None
    ) -> list[Any]:
        """
        并发执行多词搜索
        :param search_func: 单次搜索函数（如 Searcher.search_medias）
        :param progress_updater: 可选的进度更新回调 (finish_count, total)
        :return: 合并后的搜索结果列表
        """
        if not search_names:
            return []

        optimal_workers = min(len(search_names), self._max_workers)
        media_list = []
        all_task = []

        total_names = len(search_names)
        with ThreadExecutor(max_workers=optimal_workers, name=self._thread_name_prefix) as executor:
            for index, search_name in enumerate(search_names):
                task_args = dict(filter_args)
                task_args["progress_range"] = (
                    index * 100 / total_names,
                    100 / total_names,
                )
                try:
                    task = executor.submit(search_func, search_name, task_args, media_info, in_from)
                except RuntimeError as e:
                    # 应用退出/线程池关闭时提交会抛 RuntimeError，静默跳过，避免订阅处理报错刷屏
                    log.debug(f"[Search]执行器不可用，跳过搜索：{e}")
                    continue
                all_task.append(task)

            finish_count = 0
            total = len(all_task)
            for finish_count, future in enumerate(as_completed(all_task), start=1):
                result = future.result()
                if progress_updater:
                    progress_updater(finish_count, total)
                if result:
                    media_list.extend(result)

        return media_list


class SearchResultDeduplicator:
    """
    搜索结果去重器
    职责：基于 org_string + site + description 对搜索结果去重
    """

    @staticmethod
    def deduplicate(media_list: list) -> list:
        """对搜索结果列表进行去重"""
        if not media_list:
            return []
        unique_media_list = []
        media_seen = set()
        for d in media_list:
            org_string = StringUtils.md5_hash(f"{d.org_string}{d.site}{d.description or ''}")
            if org_string not in media_seen:
                unique_media_list.append(d)
                media_seen.add(org_string)
        return unique_media_list


class SearchResultProcessor:
    """
    搜索结果处理器
    职责：排序、入库、过滤已下载、择优下载
    """

    def __init__(
        self,
        downloader: Downloader,
        download_repo: IDownloadHistoryRepository,
        search_repo: ISearchRepository,
        message: Message,
    ):
        self._downloader = downloader
        self._download_repo = download_repo
        self._search_repo = search_repo
        self._message = message

    @staticmethod
    def sort_results(media_list: list, download_order: str | None = None) -> list:
        """按合集、集数、资源顺序、做种数/站点顺序（按 download_order）、标题排序。

        与 Torrent.get_download_list 的下载优先规则保持一致：
        seeder=做种数优先（做种数在站点顺序前），否则站点顺序优先；
        两种模式都按 规则顺序第二优先，再做种数/站点兜底。
        """

        def _sort_key(x):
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
            seasons = x.get_season_list() if hasattr(x, "get_season_list") else []
            season = max(seasons) if seasons else (getattr(x, "begin_season", 0) or 0)
            episode = getattr(x, "begin_episode", 0) or 0
            if download_order == "seeder":
                # 做种数优先：做种数 > 规则顺序 > 站点顺序
                order_key = "{}{}{}{}{}{}{}{}".format(
                    str(season).rjust(3, "0"),
                    str(collection_priority).rjust(1, "0"),
                    str(episode).rjust(3, "0"),
                    str(episode_count).rjust(3, "0"),
                    str(x.seeders).rjust(10, "0"),
                    str(x.res_order).rjust(3, "0"),
                    str(x.site_order).rjust(4, "0"),
                    str(x.title).ljust(100, " "),
                )
            else:
                # 站点优先：站点顺序 > 规则顺序 > 做种数
                order_key = "{}{}{}{}{}{}{}{}".format(
                    str(season).rjust(3, "0"),
                    str(collection_priority).rjust(1, "0"),
                    str(episode).rjust(3, "0"),
                    str(episode_count).rjust(3, "0"),
                    str(x.site_order).rjust(4, "0"),
                    str(x.res_order).rjust(3, "0"),
                    str(x.seeders).rjust(10, "0"),
                    str(x.title).ljust(100, " "),
                )
            return order_key

        return sorted(media_list, key=_sort_key, reverse=True)

    @staticmethod
    def fill_missing_episode(media_item) -> None:
        """种子标题未带季集时从原始标题补全单集；合集/多集资源保持原样."""
        if (
            getattr(media_item, "type", None) == ProviderMediaType.MOVIE
            or getattr(media_item, "begin_episode", None) is not None
        ):
            return
        try:
            total_episodes = int(getattr(media_item, "total_episodes", 0) or 0)
        except TypeError, ValueError:
            total_episodes = 0
        if total_episodes > 1:
            return
        raw_title = str(getattr(media_item, "org_string", "") or getattr(media_item, "title", "") or "")
        if _PACK_EPISODE_HINT.search(raw_title):
            return
        parsed = meta_info(raw_title)
        if not parsed.begin_episode:
            return
        media_item.begin_episode = parsed.begin_episode
        if getattr(media_item, "begin_season", None) is None:
            season = str(parsed.get_season_seq() or "").strip()
            media_item.begin_season = int(season) if season.isdigit() else 1

    def _has_present_transfer(self, media_item: Any, season_episode: str) -> bool:
        """目标文件已存在时，即使下载历史被清理也不能重复下载。"""
        try:
            repo = TransferRepository()
            identity_id = getattr(media_item, "identity_id", None)
            rows = repo.get_present_episode_rows(
                season_episode,
                identity_id=identity_id,
                tmdbid=getattr(media_item, "tmdb_id", None),
            )
            for row in rows:
                dest = os.path.join(
                    str(getattr(row, "DEST_PATH", "") or ""),
                    str(getattr(row, "DEST_FILENAME", "") or ""),
                )
                row_backend = getattr(row, "DEST_BACKEND", None) or "local"
                if dest and storage_path_exists(dest, row_backend):
                    return True
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[Searcher]转移记录去重查询失败: {exc}")
        return False

    def filter_downloaded(self, media_list: list, force: bool = False, over_edition: bool = False) -> list:
        """过滤已完成/在途下载；电影按整部，剧集动漫按分集，洗版模式放行."""
        if over_edition:
            return list(media_list)
        if force and media_list:
            media_item = media_list[0]
            ref = media_item.get_media_ref()
            if ref is not None and ref.provider != "tmdb":
                get_rows = getattr(self._download_repo, "get_by_identity", None)
                rows = (
                    get_rows(
                        identity_id=getattr(media_item, "identity_id", None),
                        anchor_provider=ref.provider,
                        anchor_external_id=ref.external_id,
                    )
                    if get_rows
                    else []
                )
                active = {"downloading", "pending", "running", "paused", "queued"}
                if not any(str(getattr(row, "state", "") or "").lower() in active for row in rows or []):
                    return list(media_list)
        filtered = []
        for media_item in media_list:
            self.fill_missing_episode(media_item)
            season_episode = media_item.get_season_episode_string()
            if self._has_present_transfer(media_item, season_episode):
                log.info(f"[Searcher]{media_item.title} {season_episode} 目标文件已存在，跳过下载")
                continue
            series_key = getattr(media_item, "series_key", None)
            if series_key:
                if self._download_repo.is_completed_by_series(series_key, season_episode):
                    log.info(f"[Searcher]{media_item.title} {season_episode} 已存在完成下载，跳过下载（series）")
                    continue
            ref = media_item.get_media_ref()
            if ref is not None and ref.provider != "tmdb":
                season_episode = media_item.get_season_episode_string()
                is_done = getattr(self._download_repo, "is_completed_by_identity", None)
                if is_done and is_done(
                    identity_id=getattr(media_item, "identity_id", None),
                    anchor_provider=ref.provider,
                    anchor_external_id=ref.external_id,
                    season_episode=season_episode,
                ):
                    log.info(f"[Searcher]{media_item.title} {season_episode} 已存在完成下载，跳过下载")
                    continue
            elif media_item.tmdb_id:
                season_episode = media_item.get_season_episode_string()
                if self._download_repo.is_completed_by_tmdb(media_item.tmdb_id, season_episode):
                    log.info(f"[Searcher]{media_item.title} {season_episode} 已存在完成下载，跳过下载")
                    continue
            filtered.append(media_item)
        return filtered

    def persist_results(self, media_list: list, title=None, ident_flag=True, session_id: str | None = None) -> None:
        """清空并保存搜索结果到数据库（加分布式锁防止并发覆盖，支持会话隔离）"""
        for media_item in media_list:
            normalize_search_result(media_item)
        lock = get_lock_manager().create_lock("search:persist_results", ttl_seconds=60)
        if not lock.acquire():
            log.warn("[Search]persist_results 正在执行，跳过")
            return
        try:
            if session_id:
                self._search_repo.delete_by_session(session_id)
            else:
                self._search_repo.delete_all_search_torrents()
            self._search_repo.insert_search_results(media_list, title, ident_flag, session_id)
        finally:
            lock.release()

    def batch_download(self, media_list: list, in_from: SearchType, no_exists: dict, user_name=None, user_id=None):
        """择优下载"""
        return self._downloader.batch_download(
            in_from=in_from, media_list=media_list, need_tvs=no_exists, user_name=user_name, user_id=user_id
        )


class Searcher:
    """
    搜索器（兼容原 app/searcher.py 的入口类）
    内部已拆分为 SearchQueryBuilder / SearchExecutor / SearchResultDeduplicator / SearchResultProcessor
    """

    def __init__(
        self,
        download_repo: IDownloadHistoryRepository,
        search_repo: ISearchRepository,
        downloader: Downloader,
        media_service: MediaService,
        message: Message,
        progress_helper: ProgressTracker,
        indexer_service: IndexerService,
        event_bus: EventBus,
        metadata_gateway: Any = None,
    ):
        self._download_repo = download_repo
        self._search_repo = search_repo
        self.downloader = downloader
        self.media = media_service
        self.message = message
        self.progress = progress_helper
        self.search_repo = self._search_repo
        self.indexer_service = indexer_service
        self._event_bus = event_bus
        self._metadata_gateway = metadata_gateway
        self._search_auto = settings.get("pt").get("search_auto", True)
        self._subscription_guard = SubscriptionDownloadGuard(self._download_repo)

    @property
    def download_repo(self):
        """兼容旧代码访问 download_repo 属性"""
        return self._download_repo

    def search_medias(self, key_word, filter_args: dict, match_media=None, in_from: SearchType | None = None):
        """
        根据关键字调用索引器检查媒体
        """
        if not key_word:
            return []
        if not self.indexer_service:
            return []
        if self._event_bus is None:
            return []
        self._event_bus.publish(
            Event(
                event_type=SEARCH_START,
                payload=SearchStartPayload(
                    key_word=key_word,
                    media_info=match_media.to_dict() if match_media else None,
                    filter_args=filter_args,
                    search_type=channel_name(in_from) if in_from else None,
                ),
            )
        )
        return self.indexer_service.search_by_keyword(
            key_word=key_word, filter_args=filter_args, match_media=match_media, in_from=in_from
        )

    def search_one_media(
        self,
        media_info,
        in_from: SearchType | None,
        no_exists: dict,
        sites: list | None = None,
        filters: dict | None = None,
        user_name=None,
        user_id: int | str | None = None,
        force_download: bool = False,
    ) -> tuple[Any, dict, int, int]:
        """
        只搜索和下载一个资源
        """
        if not media_info:
            return None, no_exists, 0, 0

        if self.progress is None:
            return None, no_exists, 0, 0
        self.progress.start(ProgressKey.SubscribeSearch if in_from == SearchType.SUBSCRIBE else ProgressKey.Search)

        # 季/集信息
        search_season = None if media_info.begin_season is None else media_info.get_season_list()
        search_episode = media_info.get_episode_list()
        if search_episode and not search_season:
            search_season = [1]

        filter_args = {
            "season": search_season,
            "episode": search_episode,
            "year": media_info.year,
            "type": media_info.type,
            "site": sites,
            "seeders": True,
        }
        if filters:
            # site 为权威参数，filters 中的同名键忽略，避免空列表覆盖 effective sites
            filter_args.update({k: v for k, v in filters.items() if k != "site"})
        if user_id:
            filter_args["user_id"] = user_id

        # 1. 构建搜索词（含关键词 + 多语言名，build_search_names 内已去重）
        search_name_list, max_workers = SearchQueryBuilder.build_search_names(media_info, self._metadata_gateway)

        search_started = time.time()
        log.info(f"[Searcher]开始搜索 {search_name_list} ...")
        optimal_workers = min(len(search_name_list), max_workers, 8)

        # 2. 并发执行搜索
        executor = SearchExecutor(max_workers=optimal_workers)

        def _update_progress(finish_count, total):
            if self.progress is None:
                return
            pkey = ProgressKey.SubscribeSearch if in_from == SearchType.SUBSCRIBE else ProgressKey.Search
            self.progress.update_max(
                ptype=pkey,
                value=round(100 * (finish_count / total)),
                text=f"搜索关键词 {finish_count}/{total} 完成",
            )

        media_list = executor.execute(
            search_func=self.search_medias,
            search_names=search_name_list,
            filter_args=filter_args,
            media_info=media_info,
            in_from=in_from or SearchType.WEB,
            progress_updater=_update_progress,
        )

        # 3. 去重；补全单集后再排序和下载判定，保证在途与已完成使用一致键
        media_list = SearchResultDeduplicator.deduplicate(media_list)
        for media_item in media_list:
            SearchResultProcessor.fill_missing_episode(media_item)

        if len(media_list) == 0:
            log.info(f"[Searcher]{search_name_list} 未搜索到任何资源")
            return None, no_exists, 0, 0

        if in_from == SearchType.SUBSCRIBE and get_site_search_gate().was_deferred_since(search_started):
            if not media_list:
                log.warn(f"[Searcher]{search_name_list} 站点限流/排队超时，本轮延迟，不回退低优先站点")
                return None, no_exists, 0, 0
            # 只要已有站点返回了结果就继续处理；延迟的站点下一轮再补，不能因为
            # 某个低优先站点排队超时把已经搜到的目标集整轮丢弃。
            log.warn(f"[Searcher]{search_name_list} 部分站点延迟，使用本轮已有 {len(media_list)} 条结果")

        processor = SearchResultProcessor(
            downloader=self.downloader,
            download_repo=self._download_repo,
            search_repo=self.search_repo,
            message=self.message,
        )

        if self.message is None:
            return None, no_exists, len(media_list), 0
        if channel_key(in_from) in self.message.get_search_types():
            # 排序并入库（排序尊重下载优先规则：做种数优先时做种数在前）
            download_order = (settings.get("pt") or {}).get("download_order")
            media_list = processor.sort_results(media_list, download_order=download_order)
            processor.persist_results(media_list)
            # 订阅始终自动下载；手动/WEB 搜索按"搜索后自动下载"开关决定
            if in_from != SearchType.SUBSCRIBE and not self._search_auto:
                return None, no_exists, len(media_list), 0

        # 4. 订阅侧去重：电影按整部、剧集/动漫按分集，洗版放行
        if in_from == SearchType.SUBSCRIBE:
            media_list = self._subscription_guard.filter_candidates(
                media_list,
                over_edition=bool(getattr(media_info, "over_edition", False)),
            )
        # 过滤已完成下载
        filtered_media_list = processor.filter_downloaded(
            media_list, force=force_download, over_edition=bool(getattr(media_info, "over_edition", False))
        )
        if not filtered_media_list:
            log.info("[Searcher]所有搜索结果已在下载历史中存在，跳过下载")
            return None, no_exists, len(media_list), 0

        # 5. 择优下载
        download_items, left_medias = processor.batch_download(
            filtered_media_list, in_from or SearchType.WEB, no_exists, user_name, user_id=user_id
        )

        if not download_items:
            log.info(f"[Searcher]{media_info.title} 未下载到资源")
            return None, no_exists, len(media_list), 0
        log.info(f"[Searcher]实际下载了 {len(download_items)} 个资源")
        # 电影没有"缺失集"概念：剩余候选只是同一部片的其它站点资源，不代表未完成。
        # 返回已下载项，避免订阅/搜索链路误判为"无结果"而重复下载或重复建订阅。
        if left_medias and getattr(media_info, "type", None) != ProviderMediaType.MOVIE:
            return None, no_exists, len(media_list), len(download_items)
        return download_items[0], no_exists, len(media_list), len(download_items)

    def get_search_result_by_id(self, dl_id):
        if self.search_repo is None:
            return None
        return self.search_repo.get_search_result_by_id(dl_id)

    def get_search_results(self, session_id: str | None = None, user_id: int | None = None):
        """获取搜索结果（user_id 非空时按数据归属过滤）"""
        if self.search_repo is None:
            return []
        return self.search_repo.get_search_results(session_id, user_id=user_id)

    def delete_all_search_torrents(self):
        if self.search_repo is None:
            return
        self.search_repo.delete_all_search_torrents()

    def insert_search_results(self, media_items: list, title=None, ident_flag=True, session_id: str | None = None):
        if self.search_repo is None:
            return
        for media_item in media_items:
            normalize_search_result(media_item)
        self.search_repo.insert_search_results(media_items, title, ident_flag, session_id)


class SearchService:
    """
    搜索业务服务（Service 层包装）
    """

    def __init__(
        self,
        searcher: Searcher,
        downloader: Downloader,
        media_service: MediaService,
        metadata_gateway: Any = None,
    ):
        self._searcher = searcher
        self._downloader = downloader
        self._media = media_service
        self._metadata_gateway = metadata_gateway

    def search_medias(
        self, key_word: Any, filter_args: dict, match_media=None, in_from: SearchType | None = None
    ) -> SearchMediasResultDTO:
        if not key_word:
            return SearchMediasResultDTO(results=[])
        results = self._searcher.search_medias(
            key_word=key_word, filter_args=filter_args, match_media=match_media, in_from=in_from or SearchType.WEB
        )
        return SearchMediasResultDTO(results=results or [])

    def search_one_media(
        self,
        media_info,
        in_from: SearchType | None,
        no_exists: dict,
        sites: list | None = None,
        filters: dict | None = None,
        user_name: str | None = None,
        user_id: int | str | None = None,
        force_download: bool = False,
    ) -> SearchOneMediaResultDTO:
        result = self._searcher.search_one_media(
            media_info=media_info,
            in_from=in_from or SearchType.WEB,
            no_exists=no_exists,
            sites=sites,
            filters=filters or {},
            user_name=user_name,
            user_id=user_id,
            force_download=force_download,
        )
        if not result:
            return SearchOneMediaResultDTO()
        download_item, left_medias, total_count, download_count = result
        return SearchOneMediaResultDTO(
            media_info=download_item,
            no_exists=left_medias,
            total_count=total_count or 0,
            download_count=download_count or 0,
        )

    def get_search_result_by_id(self, dl_id) -> Any:
        return self._searcher.get_search_result_by_id(dl_id)

    def get_search_results(self, session_id: str | None = None, user_id: int | None = None) -> Any:
        return self._searcher.get_search_results(session_id, user_id=user_id)

    def delete_all_search_torrents(self) -> None:
        self._searcher.delete_all_search_torrents()

    def insert_search_results(
        self, media_items: list, title=None, ident_flag=True, session_id: str | None = None
    ) -> None:
        self._searcher.insert_search_results(media_items, title, ident_flag, session_id)

    def build_search_names(self, media_info) -> list[str]:
        names, _ = SearchQueryBuilder.build_search_names(media_info, self._metadata_gateway)
        return names
