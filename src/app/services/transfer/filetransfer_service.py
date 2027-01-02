"""FileTransferService - 文件转移业务 Facade.

保留与原 FileTransfer 兼容的公共 API，核心转移流程保留在 Facade 中，
路径解析、存在性检查、历史管理、清理逻辑委托给独立组件.
"""

import hashlib
import os
import re
import shutil
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import Future, wait
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy.exc import IntegrityError

import log
from app.core.constants import RMT_MEDIAEXT, RMT_MIN_FILESIZE
from app.core.exceptions import DomainError, RepositoryError, ServiceError
from app.core.settings import settings
from app.db.repositories.category_repo_adapter import CategoryConfigRepositoryAdapter
from app.db.repositories.download_repo_adapter import DownloadHistoryRepositoryAdapter
from app.db.repositories.identity_resolver import IdentityResolver
from app.db.repositories.subscribe_repository import SubscribeRepository
from app.db.repositories.sync_repo_adapter import SyncPathRepositoryAdapter
from app.domain.enums import ProgressKey, SyncType
from app.domain.media_ref import canonical_metadata_ref
from app.domain.media_types import MediaKind, ProviderMediaType, media_type_registry
from app.events import Event
from app.events.bus import EventBus
from app.events.constants import MEDIA_EPISODE_TRANSFERRED, MEDIA_TRANSFER_FINISHED, SUBTITLE_DOWNLOAD, TRANSFER_FAIL
from app.events.payloads import (
    MediaEpisodeTransferredPayload,
    MediaTransferFinishedPayload,
    SubtitleDownloadPayload,
    TransferFailPayload,
)
from app.infrastructure.distributed_lock.lock_manager import get_lock_manager
from app.infrastructure.message_queue.memory_queue import MemoryMessageQueue
from app.infrastructure.progress import ProgressTracker
from app.infrastructure.thread import ThreadExecutor
from app.media import MediaService
from app.media import meta_info as meta_info_fn
from app.media.category_matcher import get_category
from app.media.metadata.gateway import MetadataContext, MetadataGateway
from app.media.metadata.parsing import ParserChain
from app.media.metadata.refs import parse_media_ref
from app.media.parser import get_parser_provider
from app.message import Message
from app.schemas.media import TransferMediaDTO
from app.services.scrape_queue_service import ScrapeQueueService
from app.services.search_subject import SearchSubject
from app.services.series_service import SeriesService
from app.services.transfer.cleanup_service import TransferCleanupService
from app.services.transfer.existence_checker import MediaExistenceChecker
from app.services.transfer.history_manager import TransferHistoryManager
from app.services.transfer.library_rename_backend import target_dir_lock_key
from app.services.transfer.path_resolver import TransferPathResolver
from app.services.transfer_engine import TransferEngine
from app.utils import ExceptionUtils, PathUtils, StringUtils
from app.utils.json_utils import JsonUtils

# 多后端镜像上传：后端间写入间隔（秒），避免连续上传压垮后端
MIRROR_BACKEND_DELAY = 1.0

# 文件转移锁：短 TTL + 心跳续期，进程崩溃后最多遗留 3 分钟而不是 1 小时
TRANSFER_LOCK_TTL = 180
TRANSFER_LOCK_HEARTBEAT = 30

# 目录内常见的附加/广告视频（非正片），识别前先排除
_EXTRA_MEDIA_RE = re.compile(
    r"(?:^|[-_.\s\[\(])(?:sample|trailer|preview|teaser|广告|預告|预告)(?:$|[-_.\s\]\)])",
    re.IGNORECASE,
)

_mirror_queue: MemoryMessageQueue | None = None
_mirror_queue_lock = threading.Lock()


def _get_mirror_queue() -> MemoryMessageQueue:
    """镜像上传专用串行队列（单 worker，惰性单例）"""
    global _mirror_queue
    if _mirror_queue is None:
        with _mirror_queue_lock:
            if _mirror_queue is None:
                _mirror_queue = MemoryMessageQueue(max_workers=1, maxsize=1000)
                _mirror_queue.start()
    return _mirror_queue


# 并发转移分组等待上限（秒）；超时按失败处理，避免同池嵌套导致永久挂起
_PARALLEL_WAIT_TIMEOUT = 1800


def _coerce_optional_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return int(text) if text.isdigit() else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


class FileTransferService:
    """文件转移业务 Facade."""

    _metadata_gateway: MetadataGateway | None = None

    def __init__(
        self,
        media_service: MediaService,
        message: Message,
        scrape_queue_service: ScrapeQueueService,
        thread_executor: ThreadExecutor,
        history_manager: TransferHistoryManager,
        progress: ProgressTracker,
        event_bus: EventBus,
        engine: TransferEngine,
        sync_path_repo: SyncPathRepositoryAdapter,
        path_resolver: TransferPathResolver,
        existence_checker: MediaExistenceChecker,
        cleanup_service: TransferCleanupService,
        download_repo=None,
        subscribe_repo=None,
        metadata_gateway: MetadataGateway | None = None,
        identity_resolver: IdentityResolver | None = None,
    ):
        self.media = media_service
        self.message = message
        self._scrape_queue_service = scrape_queue_service
        self._thread_executor = thread_executor
        self.progress = progress
        self._event_bus = event_bus
        self._engine = engine
        self._default_operation: str = "copy"
        self._min_filesize = RMT_MIN_FILESIZE
        self._filesize_cover = False
        self._ignored_paths: re.Pattern[str] | None = None
        self._duplicate_scrape_at: dict[str, float] = {}
        self._fail_notified_at: dict[str, float] = {}
        self._ignored_files: re.Pattern[str] | None = None
        self._sync_repo = sync_path_repo

        self._path_resolver = path_resolver
        self._existence = existence_checker
        self._history = history_manager
        self._download_repo = download_repo or DownloadHistoryRepositoryAdapter()
        self._subscribe_repo = subscribe_repo or SubscribeRepository()
        self._cleanup = cleanup_service
        self._metadata_gateway = metadata_gateway
        self._identity_resolver = identity_resolver or IdentityResolver()

        # 从配置读取媒体处理参数
        media = settings.get("media")
        if media:
            min_filesize = media.get("min_filesize")
            if isinstance(min_filesize, int):
                self._min_filesize = min_filesize * 1024 * 1024
            elif isinstance(min_filesize, str) and min_filesize.isdigit():
                self._min_filesize = int(min_filesize) * 1024 * 1024
            ignored_paths = media.get("ignored_paths")
            if ignored_paths:
                ignored_paths = ignored_paths.removesuffix(";")
                self._ignored_paths = re.compile(r"{}".format(re.sub(r";", r"|", ignored_paths)))
            ignored_files = media.get("ignored_files")
            if ignored_files:
                ignored_files = ignored_files.removesuffix(";")
                self._ignored_files = re.compile(r"{}".format(re.sub(r";", r"|", ignored_files)))
            self._filesize_cover = media.get("filesize_cover")

        self._default_operation = (settings.get("pt") or {}).get("rmt_mode", "copy") or "copy"

    @property
    def _metadata(self):
        return self._metadata_gateway

    def _metadata_context(self, media=None) -> MetadataContext:
        return MetadataContext(
            user_id=getattr(media, "user_id", None),
            purpose="transfer",
            allow_private=True,
            content_profile=str(getattr(media, "content_profile", "") or "default"),
        )

    def _metadata_lookup(self, provider: str, external_id: str, **kwargs):
        if self._metadata_gateway is None:
            return None
        kwargs.pop("allow_private", None)
        kwargs.pop("permissions", None)
        kwargs["context"] = MetadataContext(
            purpose="transfer",
            allow_private=True,
            content_profile=str(kwargs.get("content_profile") or "default"),
        )
        return self._metadata_gateway.lookup(provider, external_id, **kwargs)

    @staticmethod
    def _policy_key_for_media(metadata_client, media_info) -> str:
        """解析媒体应使用的策略键；优先由元数据服务按锚点/画像统一解析."""
        resolver = getattr(metadata_client, "policy_for_media", None)
        if callable(resolver):
            try:
                resolved = resolver(media_info, policy=None)
                raw_key = getattr(resolved, "key", None)
                if isinstance(raw_key, str) and raw_key.strip():
                    return raw_key.strip()
            except Exception as exc:  # noqa: BLE001 - 回退配置解析，避免阻断识别
                log.debug(f"[Rmt]解析媒体元数据策略失败: {exc}")
        media_cfg = settings.get("media") or {}
        profile = str(getattr(media_info, "content_profile", "") or "default").strip().lower() or "default"
        profile_policies = media_cfg.get("metadata_policy_by_profile")
        if isinstance(profile_policies, dict):
            mapped = str(profile_policies.get(profile) or "").strip()
            if mapped:
                return mapped
        return str(media_cfg.get("metadata_default_policy") or "tmdb_primary")

    # ---------- 路径相关委托方法（公共 API 兼容） ----------

    def _apply_subscription_hint(self, media) -> None:
        """转移前复用订阅记录里的海报与画像，避免通知/历史丢图."""
        if media is None or self._subscribe_repo is None:
            return
        media_type = getattr(media, "type", None)
        type_value = str(getattr(media_type, "value", media_type) or "").lower()
        if type_value and type_value != ProviderMediaType.MOVIE.value:
            return
        provider = str(getattr(media, "anchor_provider", "") or "")
        external = str(getattr(media, "anchor_external_id", "") or "")
        keyword = str(getattr(media, "keyword", "") or getattr(media, "title", "") or "").strip()
        try:
            hint = self._subscribe_repo.get_movie_subscription_hint(
                provider,
                external,
                keyword,
                identity_id=getattr(media, "identity_id", None),
            )
        except Exception as e:  # noqa: BLE001
            log.debug(f"[Rmt]订阅海报提示查询失败: {e}")
            return
        if not hint:
            return
        if not str(getattr(media, "poster_path", "") or "") and hint.get("image"):
            media.poster_path = hint["image"]
        if (
            not str(getattr(media, "content_profile", "") or "")
            or str(getattr(media, "content_profile", "")) == "default"
        ) and hint.get("content_profile"):
            media.content_profile = hint["content_profile"]
        if not getattr(media, "anchor_provider", None) and hint.get("anchor_provider"):
            media.anchor_provider = hint["anchor_provider"]
        if not getattr(media, "anchor_external_id", None) and hint.get("anchor_external_id"):
            media.anchor_external_id = hint["anchor_external_id"]
        if hint.get("metadata_ref") and not getattr(media, "provider_data", None):
            media.provider_data = {"metadata_ref": hint["metadata_ref"]}

    def _resolve_owner_user_id(self, path: str | None, media=None) -> int | None:
        """解析入库事件的归属用户（转移通知定向用）。

        优先按源路径查下载历史；历史被清理后回退按订阅（TMDB+季/电影 TMDB）反查，
        避免用户级入库消息退化为系统级广播。
        """
        if path and self._download_repo is not None:
            try:
                row = self._download_repo.get_download_history_by_path(path)
                if row is not None and row.USER_ID is not None:
                    return int(row.USER_ID)
            except Exception:  # noqa: BLE001
                log.debug("[FileTransfer]按路径解析归属失败，回退订阅反查")
        if media is None or self._subscribe_repo is None:
            return None
        try:
            tmdb_id = str(getattr(media, "tmdb_id", "") or "")
            if tmdb_id:
                if getattr(media, "type", None) == ProviderMediaType.MOVIE:
                    owner = self._subscribe_repo.find_movie_owner_user_id(tmdb_id)
                else:
                    season = media.get_season_string() if hasattr(media, "get_season_string") else None
                    owner = self._subscribe_repo.find_tv_owner_user_id(tmdb_id, season)
                if owner is not None:
                    return owner
            # 锚点订阅可能没有 TMDB 行，TMDB 未命中时继续按锚点反查。
            raw_provider = getattr(media, "anchor_provider", None)
            raw_external = getattr(media, "anchor_external_id", None)
            provider = raw_provider.strip() if isinstance(raw_provider, str) else ""
            external = raw_external.strip() if isinstance(raw_external, str) else ""
            if provider and external:
                return self._subscribe_repo.find_owner_by_anchor(
                    provider, external, getattr(media, "type", None) or ProviderMediaType.MOVIE
                )
            return None
        except Exception:  # noqa: BLE001
            log.debug("[FileTransfer]按订阅解析归属失败")
            return None

    def is_target_dir_path(self, path):
        return self._path_resolver.is_target_dir_path(path)

    def get_dest_path_by_info(self, dest, meta_info):
        return self._path_resolver.get_dest_path_by_info(dest, meta_info, self.media)

    def get_no_exists_medias(self, meta_info, season=None, total_num=None):
        # 先查转移历史 DB：已转移过的剧集视为已存在
        # 仅信任源路径仍存在的历史记录（调试/测试残留的假记录源已删除，不参与判断）
        if meta_info.type != ProviderMediaType.MOVIE and season and total_num:
            try:
                match = re.search(r"\d+", str(season))
                season_num = int(match.group()) if match else int(season)
                season_str = f"S{season_num:02d}"
                history = self._history.get_transfer_info_by_ref(
                    canonical_metadata_ref(meta_info),
                    season=season_str,
                    media_type=str(meta_info.type.value) if meta_info.type else None,
                )
                transferred: set[int] = set()
                if history:
                    for h in history:
                        if not getattr(h, "source_path", "") or not os.path.exists(str(getattr(h, "source_path", ""))):
                            continue
                        # 目标硬链接/文件必须实际存在，否则视为缺失（如目标被删除）→ 触发重新硬链接
                        backend = getattr(h, "dst_backend", None) or "local"
                        if not self._history_dest_exists(h, backend):
                            continue
                        se = h.season_episode or ""
                        parts = [part.strip() for part in se.replace("S", "").split("E")]
                        if len(parts) >= 2 and parts[0].isdigit() and int(parts[0]) == season_num:
                            ep = parts[1]
                            if "-" in ep:
                                a, b = ep.split("-")
                                transferred.update(range(int(a), int(b) + 1))
                            elif ep.isdigit():
                                transferred.add(int(ep))
                if transferred:
                    all_episodes = set(range(1, total_num + 1))
                    return list(all_episodes - transferred)
            except Exception:
                log.debug("[FileTransfer]历史查询失败，回退文件扫码")

        # 回退：文件系统扫码
        return self._existence.get_no_exists_medias(meta_info, meta_info_fn, season, total_num)

    def get_best_target_path(self, mtype, in_path=None, size=0):
        return self._path_resolver.get_best_target_path(mtype, in_path, size)

    def get_moive_dest_path(self, media_info):
        return self._path_resolver.get_movie_dest_path(media_info, self.media)

    def get_tv_dest_path(self, media_info):
        return self._path_resolver.get_tv_dest_path(media_info, self.media)

    # ---------- 历史记录委托方法（公共 API 兼容） ----------

    def get_transfer_info_by(self, tmdbid, season=None, season_episode=None):
        return self._history.get_transfer_info_by(tmdbid, season, season_episode)

    def get_transfer_info_by_path(self, dest_path, filename=None):
        return self._history.get_transfer_info_by_path(dest_path, filename)

    def get_transfer_info_by_id(self, logid):
        return self._history.get_transfer_info_by_id(logid)

    def get_transfer_history(self, search, page, rownum, media_type=None):
        return self._history.get_transfer_history(search, page, rownum, media_type)

    def update_transfer_history_poster(self, logid: int | None, poster: str) -> None:
        return self._history.update_transfer_history_poster(logid=logid, poster=poster)

    def delete_transfer_log_by_id(self, logid):
        return self._history.delete_transfer_log_by_id(logid)

    def delete_transfer_logs(self, logids: list[int]) -> None:
        return self._history.delete_transfer_logs(logids)

    def delete_transfer(self):
        return self._history.delete_transfer()

    def delete_transfer_unknown(self, tid):
        return self._history.delete_transfer_unknown(tid)

    def delete_transfer_unknowns(self, tids: list[int]) -> None:
        return self._history.delete_transfer_unknowns(tids)

    def get_unknown_info_by_id(self, tid):
        return self._history.get_unknown_info_by_id(tid)

    def update_transfer_unknown_state(self, path):
        return self._history.update_transfer_unknown_state(path)

    def delete_transfer_blacklist(self, path):
        return self._history.delete_transfer_blacklist(path)

    def truncate_transfer_blacklist(self):
        return self._history.truncate_transfer_blacklist()

    def get_transfer_statistics(self, days=30):
        return self._history.get_transfer_statistics(days)

    def get_transfer_series_statistics(self, days=30):
        return self._history.get_transfer_series_statistics(days)

    def get_transfer_unknown_paths(self):
        return self._history.get_transfer_unknown_paths()

    def get_transfer_unknown_paths_by_page(self, search, page, rownum):
        return self._history.get_transfer_unknown_paths_by_page(search, page, rownum)

    # ---------- 清理服务委托方法 ----------

    def delete_history(self, logids, flag=None):
        lock_key = f"transfer:delete:{hashlib.md5(str(logids).encode(), usedforsecurity=False).hexdigest()}"
        lock = get_lock_manager().create_lock(lock_key, ttl_seconds=300)
        acquired = lock.acquire()
        if not acquired:
            log.info("[Rmt]删除历史任务正在执行，跳过")
            return None
        try:
            return self._cleanup.delete_history(logids, flag)
        finally:
            lock.release()

    def delete_records(self, logids: list[int]) -> list[dict]:
        lock_key = f"transfer:delete-records:{hashlib.md5(str(logids).encode(), usedforsecurity=False).hexdigest()}"
        lock = get_lock_manager().create_lock(lock_key, ttl_seconds=300)
        if not lock.acquire():
            return [{"id": int(logid), "status": "failed", "message": "删除任务正在执行"} for logid in logids]
        try:
            return self._cleanup.delete_records(logids)
        finally:
            lock.release()

    def delete_record_files(self, logids: list[int], targets: list[str]) -> list[dict]:
        lock_key = f"transfer:delete-files:{hashlib.md5(str(logids).encode(), usedforsecurity=False).hexdigest()}"
        lock = get_lock_manager().create_lock(lock_key, ttl_seconds=300)
        if not lock.acquire():
            return [
                {"id": int(logid), "target": target, "status": "failed", "message": "删除任务正在执行"}
                for logid in logids
                for target in targets
            ]
        try:
            return self._cleanup.delete_record_files(logids, targets)
        finally:
            lock.release()

    def check_record_files(self, logids: list[int], targets: list[str] | None = None) -> list[dict]:
        return self._cleanup.check_record_files(logids, targets)

    def delete_media_file(self, filedir, filename, backend_id="local"):
        return self._cleanup.delete_media_file(filedir, filename, backend_id)

    # ---------- 过滤与工具方法 ----------

    def check_ignore(self, file_list):
        """检查过滤文件列表中忽略项目."""
        if not file_list:
            return [], ""
        ignored_paths = self._ignored_paths
        if ignored_paths:
            try:
                file_list = [f for f in file_list if not re.findall(ignored_paths, os.path.dirname(f))]
                if not file_list:
                    return [], "排除文件路径转移忽略词后，没有新文件需要处理"
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error(f"[Rmt]文件路径转移忽略词设置有误：{err!s}")

        ignored_files = self._ignored_files
        if ignored_files:
            try:
                file_list = [f for f in file_list if not re.findall(ignored_files, os.path.basename(f))]
                if not file_list:
                    return [], "排除文件名转移忽略词后，没有新文件需要处理"
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error(f"[Rmt]文件名转移忽略词设置有误：{err!s}")

        return file_list, ""

    def link_sync_file(self, src_path, in_file, target_dir, operation):
        """对文件做纯链接处理，不做识别重命名（监控模块调用）."""
        rel = os.path.relpath(in_file, src_path)
        if rel.startswith(".."):
            rel = os.path.basename(in_file)
        new_file = os.path.join(target_dir, rel)
        new_file_list, msg = self.check_ignore(file_list=[new_file])
        if not new_file_list:
            return 0, msg
        else:
            new_file = new_file_list[0]
        new_dir = os.path.dirname(new_file)
        if not os.path.exists(new_dir):
            os.makedirs(new_dir, exist_ok=True)
        try:
            self._engine._execute(in_file, new_file, operation)
            return 0, ""
        except ServiceError, RepositoryError, DomainError:
            raise
        except Exception as e:
            log.error(f"[Rmt]link_sync_file 失败：{e}")
            return 1, str(e)

    # ---------- 核心转移流程（保留在 Facade） ----------

    @staticmethod
    def _start_lock_heartbeat(
        lock,
        ttl_seconds: int = TRANSFER_LOCK_TTL,
        interval: float = TRANSFER_LOCK_HEARTBEAT,
    ) -> threading.Thread:
        """后台续期转移锁；进程崩溃后停止续期，锁在 TTL 后自动释放."""

        def _beat() -> None:
            while lock.owned:
                time.sleep(interval)
                if not lock.owned or not lock.extend(ttl_seconds):
                    return

        thread = threading.Thread(target=_beat, daemon=True, name="filetransfer-lock-heartbeat")
        thread.start()
        return thread

    def transfer_media(
        self,
        in_from,
        in_path,
        operation=None,
        files=None,
        target_dir=None,
        unknown_dir=None,
        provider_data=None,
        media_type=None,
        season=None,
        episode=None,
        min_filesize=None,
        udf_flag=False,
        root_path=False,
        src_backend=None,
        dst_backend=None,
        fallback_episode=None,
        force_scrape: bool = False,
        identity_id=None,
        anchor_provider=None,
        anchor_external_id=None,
        content_profile=None,
        title=None,
        year=None,
        poster=None,
    ) -> tuple[bool, str]:
        """识别并转移一个文件、多个文件或者目录."""
        if not in_path or not (src_backend.exists(in_path) if src_backend is not None else os.path.exists(in_path)):
            return self._finish_transfer(False, f"文件转移失败，目录或文件不存在：{in_path}", in_path)

        # 分布式锁：多实例同时处理同一文件/目录时互斥
        lock_key = f"filetransfer:media:{hashlib.md5(in_path.encode(), usedforsecurity=False).hexdigest()}"
        lock = get_lock_manager().create_lock(lock_key, ttl_seconds=TRANSFER_LOCK_TTL)
        acquired = lock.acquire()
        if not acquired:
            log.info(f"[Rmt]{in_path} 正在其他实例转移中，跳过")
            return self._finish_transfer(False, f"文件正在转移中：{in_path}", in_path)

        self._start_lock_heartbeat(lock)

        with lock:
            if not operation:
                operation = self._default_operation

            self.progress.start(ProgressKey.FileTransfer)
            assert operation is not None
            log.info(f"[Rmt]开始处理：{in_path}，转移方式：{operation}")

            # 刷新路径解析配置（媒体库路径变更后无需重启即可生效）
            self._path_resolver.refresh()

            episode = episode if episode else (None, False)

            # ---------- 阶段 1：发现文件 ----------
            bluray_disk_dir, file_list = self._discover_files(in_path, files, episode, min_filesize, src_backend)
            if file_list is None:
                return self._finish_transfer(False, "输入路径错误", in_path)
            if not file_list:
                if bluray_disk_dir is None:
                    msg = "目录下未找到媒体文件"
                    if self._history.is_need_insert_transfer_unknown(in_path):
                        self._history.insert_transfer_unknown(in_path, target_dir, operation or self._default_operation)
                    return self._finish_transfer(False, msg, in_path)
                return self._finish_transfer(True, "", in_path)

            # ---------- 阶段 2：过滤 ----------
            file_list, msg = self.check_ignore(file_list=file_list)
            if not file_list:
                return self._finish_transfer(True, msg)

            if in_from == SyncType.MON:
                file_list = list(filter(self._history.is_transfer_notin_blacklist, file_list))
                if not file_list:
                    log.debug("[Rmt]所有文件均已成功转移过")
                    return self._finish_transfer(True, "没有新文件需要处理")

            # ---------- 阶段 3：查下载记录 + 批量识别 ----------
            dl_season = None
            dl_episode = None
            hint_record = self._download_hint_record(
                identity_id=identity_id,
                anchor_provider=anchor_provider,
                anchor_external_id=anchor_external_id,
                content_profile=content_profile,
                title=title,
                year=year,
                poster=poster,
                media_type=media_type,
                season=season,
                episode=fallback_episode,
            )
            download_record = hint_record
            if not provider_data:
                found_record = self._find_download_record(in_path)
                download_record = self._merge_download_records(found_record, hint_record)
                provider_data, media_type, dl_season, dl_episode = self._lookup_download_record(
                    in_path, download_record
                )
            elif download_record is not None:
                dl_season = getattr(download_record, "SEASON_NUMBER", None)
                dl_episode = getattr(download_record, "EPISODE_NUMBER", None)

            anchor_medias: dict[str, object] = {}
            if download_record is not None:
                for _path in file_list:
                    anchor_info = self._media_info_from_anchor_record(download_record, _path, dl_season, dl_episode)
                    if anchor_info is not None:
                        anchor_medias[_path] = anchor_info

            # 先用插件 ParserProfile 短路识别，避免已识别文件再走一次 TMDB。
            parser_chain = ParserChain()
            profile_medias = {}
            unprofiled_files = []
            primary_medias = {}
            for _path in file_list:
                parsed_profile = None
                try:
                    parsed_profile = parser_chain.extract(os.path.basename(_path))
                except Exception:
                    parsed_profile = None
                if _path in anchor_medias:
                    continue
                if parsed_profile is None or not getattr(parsed_profile, "content_profile", None):
                    # 普通媒体：非 TMDB 主源先按策略识别，命中则完全跳过 TMDB。
                    metadata_client = self._metadata
                    if metadata_client is not None:
                        try:
                            candidate = meta_info_fn(os.path.basename(_path))
                            policy_key = self._policy_key_for_media(metadata_client, candidate)
                            if not policy_key.startswith("tmdb_") and metadata_client.identify_anchor(
                                candidate, policy=None
                            ):
                                primary_medias[_path] = candidate
                                continue
                        except Exception as exc:  # noqa: BLE001
                            log.debug(f"[Rmt]主源预识别失败: {exc}")
                    unprofiled_files.append(_path)
                    continue
                parsed_code = getattr(parsed_profile, "anchor_external_id", "") or getattr(
                    parsed_profile, "content_id", ""
                )
                _info = meta_info_fn(
                    str(parsed_code or os.path.splitext(os.path.basename(_path))[0]),
                    mtype=getattr(parsed_profile, "type", None) or ProviderMediaType.MOVIE,
                )
                _info.org_string = os.path.basename(_path)
                _info.content_profile = parsed_profile.content_profile
                _info.anchor_provider = getattr(parsed_profile, "anchor_provider", "") or ""
                _info.anchor_external_id = str(parsed_code or "")
                if parsed_code:
                    _info.title = str(parsed_code)
                profile_medias[_path] = _info

            medias = {**primary_medias, **profile_medias, **anchor_medias}
            if unprofiled_files:
                identified = self.media.get_media_info_on_files(
                    unprofiled_files,
                    provider_data,
                    media_type,
                    season,
                    episode[0],
                    backend=src_backend,
                )
                if identified:
                    medias.update(identified)
            if not medias:
                return self._finish_transfer(False, "搜索媒体信息出错", in_path)

            for _info in medias.values():
                self._apply_download_record_hint(_info, download_record)
                self._apply_subscription_hint(_info)
                self._ensure_identity(_info)
                self._apply_media_type_ref(_info)
            for _path, _info in medias.items():
                if not getattr(_info, "org_string", ""):
                    _info.org_string = os.path.basename(_path)
                if not getattr(_info, "title", ""):
                    _info.title = os.path.splitext(os.path.basename(_path))[0]
                metadata_client = self._metadata
                if metadata_client is not None:
                    started = time.perf_counter()
                    try:
                        explicit_policy = str(getattr(_info, "metadata_policy", "") or "").strip() or None
                        metadata_client.identify_anchor(_info, policy=explicit_policy)
                        _snapshot = metadata_client.compose_for_media(
                            _info,
                            policy=explicit_policy,
                            with_episodes=True,
                            persist=True,
                            max_age_seconds=1800,
                        )
                        if _snapshot is not None:
                            _info.snapshot = _snapshot
                            self._apply_snapshot_to_media(_info, _snapshot)
                        log.debug(f"[Rmt]元数据合成完成 {_info.title}：{time.perf_counter() - started:.2f}s")
                    except Exception as exc:  # noqa: BLE001
                        log.debug(f"[Rmt]主源识别失败: {exc}")

            # 规范剧集标题优先：元数据快照可能带回“第一季/第二季”来源标题
            for _info in medias.values():
                canonical_title = SeriesService().get_title(getattr(_info, "series_key", None))
                if canonical_title:
                    _info.title = canonical_title
                    _info.cn_name = canonical_title

            # 订阅/下载历史已知季集时兜底：文件名解析失败的动漫单集用订阅记录的集号补齐，
            # 避免"无法从文件名中识别出集数"导致订阅下载的剧集无法入库
            fallback_season = season if season is not None else dl_season
            fallback_ep = fallback_episode if fallback_episode is not None else dl_episode
            if fallback_season is not None or fallback_ep is not None:
                fallback_applied = False
                for _path, _info in medias.items():
                    if (
                        fallback_season is not None
                        and _info.begin_season is None
                        and _info.type != ProviderMediaType.MOVIE
                    ):
                        _info.begin_season = fallback_season
                        fallback_applied = True
                    if fallback_ep is not None and _info.begin_episode is None:
                        _info.begin_episode = fallback_ep
                        fallback_applied = True
                if fallback_applied:
                    log.info(f"[Rmt]按订阅/下载记录补齐季集: S{fallback_season or '-'}E{fallback_ep or '-'}")

            self.progress.update(ptype=ProgressKey.FileTransfer, text=f"共 {len(medias)} 个文件需要处理...")

            # ---------- 阶段 4：逐个文件转移 ----------
            result = self._transfer_files_loop(
                medias,
                in_from,
                in_path,
                operation,
                target_dir,
                unknown_dir,
                bluray_disk_dir,
                episode,
                udf_flag,
                src_backend,
                dst_backend,
                force_scrape,
            )

            # ---------- 阶段 5：后处理 ----------
            return self._transfer_post_process(result, in_from, in_path, operation, root_path)

    # ---------- 转移流水线私有方法 ----------

    def _finish_transfer(self, status, message, in_path: str = ""):
        self.progress.update(
            ptype=ProgressKey.FileTransfer, value=100, text=f"转移{'成功' if status else '失败'}：{message}！"
        )
        self.progress.end(ProgressKey.FileTransfer)
        if not status and in_path:
            self._notify_failure(in_path, 1, message)
        return status, message

    def _notify_failure(self, path: str, count: int, message: str) -> None:
        """转移失败通知：同一路径 10 分钟内只提醒一次，避免重试刷屏。"""
        if not path:
            return
        now = time.time()
        if now - self._fail_notified_at.get(path, 0) < 600:
            return
        self._fail_notified_at[path] = now
        try:
            self.message.send_transfer_fail_message(path, count or 1, message)
        except Exception as exc:  # noqa: BLE001
            log.warn(f"[Rmt]发送转移失败通知失败: {exc}")

    def _get_bluray_dir(self, in_path: str, src_backend=None) -> str | None:
        """识别蓝光原盘根目录，支持本地与远程源（后端感知）"""
        if src_backend is None:
            return PathUtils.get_bluray_dir(in_path)
        norm = os.path.normpath(in_path).replace("\\", "/")
        exists = src_backend.exists
        try:
            if exists(f"{norm}/BDMV/index.bdmv"):
                return norm
            if norm.endswith("BDMV") and exists(f"{norm}/index.bdmv"):
                return os.path.dirname(norm)
            if norm.endswith("STREAM") and exists(f"{os.path.dirname(norm)}/index.bdmv"):
                return PathUtils.get_parent_paths(norm, 2)
            # 多碟：一级子目录含 BDMV/index.bdmv（如 剧名/Disc1/BDMV）
            for fi in src_backend.list_dir(norm):
                if fi.is_dir and exists(f"{fi.path.rstrip('/')}/BDMV/index.bdmv"):
                    return norm
        except Exception as e:  # noqa: BLE001
            log.debug(f"[Rmt]蓝光目录检测失败: {e}")
        return None

    def _is_virtual_provider(self, provider: str) -> bool:
        if provider == "content_id":
            return True
        return self._metadata_gateway is not None and self._metadata_gateway.provider_is_virtual(provider)

    def _apply_snapshot_to_media(self, media_info, snapshot) -> None:
        """把快照结果回填到 MediaInfo，供转移通知与命名使用."""

        def _record_poster(record):
            if not record:
                return []
            images = record.get("images") if isinstance(record, dict) else getattr(record, "images", {})
            return (images or {}).get("poster") or []

        def _poster_value(asset, key, default=None):
            if isinstance(asset, dict):
                return asset.get(key, default)
            return getattr(asset, key, default)

        fields = getattr(snapshot, "fields", {}) or {}
        snapshot_profile = str(getattr(snapshot, "content_profile", "") or "")
        if snapshot_profile and (
            not str(getattr(media_info, "content_profile", "") or "")
            or str(getattr(media_info, "content_profile", "")) == "default"
        ):
            media_info.content_profile = snapshot_profile
        for key in ("title", "year"):
            value = fields.get(key)
            value = getattr(value, "value", value)
            if value:
                setattr(media_info, key, value)
        category = self._category_from_snapshot(snapshot, media_info)
        if category:
            media_info.category = category
        images = getattr(snapshot, "images", {}) or {}
        poster = images.get("poster") or []
        extra = getattr(snapshot, "extra", {}) or {}
        source = extra.get("source_provider") or next(
            (value for key, value in extra.items() if str(key).endswith(".source_provider")),
            None,
        )
        if not poster and self._metadata_gateway is not None:
            # 部分插件快照只带字段，图片在单独 lookup 中；用 refs 找一张真实海报。
            for ref in getattr(snapshot, "refs", []) or []:
                provider = str(getattr(ref, "provider", "") or "")
                external_id = str(getattr(ref, "external_id", "") or "")
                if (
                    not provider
                    or not external_id
                    or self._is_virtual_provider(provider)
                    or provider in {"tmdb", "imdb"}
                ):
                    continue
                try:
                    record = self._metadata_lookup(
                        provider=provider,
                        external_id=external_id,
                        media_type=getattr(snapshot, "media_type", None),
                        scope=str(getattr(media_info, "content_profile", "") or "default"),
                        content_profile=str(getattr(media_info, "content_profile", "") or ""),
                        allow_private=True,
                    )
                    poster = _record_poster(record)
                    if poster:
                        source = _poster_value(poster[0], "provider") or provider
                        break
                except Exception:
                    continue
        if not poster and self._metadata_gateway is not None:
            source_ref = str(
                extra.get("source_ref")
                or next(
                    (value for key, value in extra.items() if str(key).endswith(".source_ref")),
                    "",
                )
            )
            if not source_ref:
                primary = str(getattr(snapshot, "primary_provider", "") or "")
                external = str(getattr(media_info, "anchor_external_id", "") or "")
                if primary and external:
                    source_ref = f"{primary}:{external}"
            if ":" in source_ref:
                lookup_provider, lookup_external = source_ref.split(":", 1)
                try:
                    record = self._metadata_lookup(
                        provider=lookup_provider,
                        external_id=lookup_external,
                        media_type=getattr(snapshot, "media_type", None) or getattr(media_info, "type", None),
                        scope=str(getattr(media_info, "content_profile", "") or "default"),
                        content_profile=str(getattr(media_info, "content_profile", "") or ""),
                    )
                    poster = _record_poster(record)
                    if poster:
                        source = _poster_value(poster[0], "provider") or source
                except Exception as exc:  # noqa: BLE001
                    log.debug(f"[Rmt]主来源海报补全失败: {exc}")
        if poster:
            media_info.poster_path = _poster_value(poster[0], "url") or str(poster[0])
        if not poster:
            # 没有竖版海报时用插件快照的横版剧照，至少不要推 TMDB 占位图。
            for kind in ("fanart", "backdrop"):
                assets = images.get(kind) or []
                if not assets:
                    continue
                image_url = _poster_value(assets[0], "url") or str(assets[0])
                if image_url:
                    media_info.fanart_backdrop = image_url
                    media_info.fanart_poster = image_url
                    break
        if (not source or self._is_virtual_provider(str(source))) and poster:
            source = _poster_value(poster[0], "provider")
        if not source or self._is_virtual_provider(str(source)):
            for ref in getattr(snapshot, "refs", []) or []:
                provider = str(getattr(ref, "provider", "") or "")
                if provider and not self._is_virtual_provider(provider):
                    source = provider
                    break
        if source:
            media_info.anchor_provider = str(source)
        elif getattr(snapshot, "primary_provider", ""):
            media_info.anchor_provider = str(snapshot.primary_provider)

    def _category_from_snapshot(self, snapshot, media_info) -> str:
        """用统一分类规则，从任意 provider 的快照计算媒体分类."""
        try:
            media_type = getattr(media_info, "type", None) or getattr(snapshot, "media_type", None)
            media_type_value = getattr(media_type, "value", media_type)
            key = str(media_type_value or "unknown").lower()
            if key not in {"movie", "tv", "anime", "episodic"}:
                key = "unknown"
            if key == "episodic":
                key = "tv"
            now = time.time()
            cached = getattr(self, "_category_rule_cache", None)
            if cached is not None and now - cached[0] < 60:
                rule_map = cached[1]
            else:
                entities = CategoryConfigRepositoryAdapter().get_all()
                rule_map = {"movie": {}, "tv": {}, "anime": {}}
                for entity in entities:
                    mt = str(getattr(entity, "media_type", "") or "").lower()
                    if mt in rule_map and bool(getattr(entity, "enabled", True)):
                        rule_map[mt][entity.name] = {} if getattr(entity, "is_default", False) else entity.rules
                self._category_rule_cache = (now, rule_map)
            fields = getattr(snapshot, "fields", {}) or {}
            original_language = getattr(snapshot, "original_language", "") or ""
            if not original_language:
                field_value = fields.get("original_language")
                original_language = getattr(field_value, "value", field_value) or ""
            info = {
                "genres": list(getattr(snapshot, "genres", []) or []),
                "countries": list(getattr(snapshot, "countries", []) or []),
                "spoken_languages": list(getattr(snapshot, "spoken_languages", []) or []),
                "original_language": str(original_language or "").strip(),
                "tags": list(getattr(snapshot, "tags", []) or []),
                "content_profile": getattr(snapshot, "content_profile", "") or "",
                "providers": [str(getattr(snapshot, "primary_provider", "") or "")]
                + [str(getattr(ref, "provider", "") or "") for ref in getattr(snapshot, "refs", []) or []],
            }
            return str(get_category(rule_map.get(key), info, str(media_type_value or key)) or "")
        except Exception as exc:  # noqa: BLE001 - 分类失败不阻断转移
            log.debug(f"[Rmt]快照分类匹配失败: {exc}")
            return ""

    def _discover_files(self, in_path, files, episode, min_filesize, src_backend=None):
        """发现待处理文件列表，返回 (bluray_disk_dir, file_list). 支持远程源（src_backend 非空）。"""
        bluray_disk_dir = None
        if not files:
            if src_backend is None and os.path.isdir(in_path) and PathUtils.is_incomplete_media_dir(in_path):
                log.info(f"[Rmt]{in_path} 下载未完成，跳过")
                return None, []
            if src_backend is not None:
                # 远程源：先判断是否蓝光原盘（整个盘作为一个媒体）
                bluray_disk_dir = self._get_bluray_dir(in_path, src_backend)
                if bluray_disk_dir:
                    file_list = [bluray_disk_dir]
                    log.info(f"[Rmt]当前为蓝光原盘文件夹：{in_path!s}")
                    return bluray_disk_dir, file_list
                # 非蓝光：后端目录列举（文件名即媒体标识，无需下载）
                src_stat = src_backend.stat(in_path)
                is_dir = src_stat is not None and src_stat.is_dir
                if is_dir:
                    if os.path.splitext(os.path.normpath(in_path).rstrip(os.sep))[-1].lower() in RMT_MEDIAEXT:
                        log.info(f"[Rmt]{in_path} 为下载未完成目录，跳过")
                        return None, []
                    now_filesize = self._resolve_discovery_filesize(min_filesize)
                    file_list = self._filter_obvious_extras(
                        self._list_backend_media_files(src_backend, in_path, RMT_MEDIAEXT, now_filesize)
                    )
                    if not file_list:
                        log.warn(
                            f"[Rmt]{in_path} 目录下未找到媒体文件，"
                            f"最小文件大小限制为 {StringUtils.str_filesize(now_filesize)}"
                        )
                else:
                    if os.path.splitext(in_path)[-1].lower() not in RMT_MEDIAEXT:
                        log.warn(f"[Rmt]不支持的媒体文件格式，不处理：{in_path}")
                        return None, []
                    size = getattr(src_stat, "size", 0) or 0
                    if size and size < self._resolve_discovery_filesize(min_filesize):
                        log.info(f"[Rmt]{in_path} 小于最小文件大小限制，跳过")
                        return None, []
                    file_list = [in_path]
            elif os.path.isdir(in_path):
                if PathUtils.is_invalid_path(in_path):
                    return None, None
                bluray_disk_dir = PathUtils.get_bluray_dir(in_path)
                if bluray_disk_dir:
                    file_list = [bluray_disk_dir]
                    log.info(f"[Rmt]当前为蓝光原盘文件夹：{in_path!s}")
                else:
                    now_filesize = self._resolve_discovery_filesize(min_filesize)
                    file_list = self._filter_obvious_extras(
                        PathUtils.get_dir_files(
                            in_path=in_path, episode_format=episode[0], exts=RMT_MEDIAEXT, filesize=now_filesize
                        )
                    )
                    if not file_list:
                        log.warn(
                            f"[Rmt]{in_path} 目录下未找到媒体文件，"
                            f"最小文件大小限制为 {StringUtils.str_filesize(now_filesize)}"
                        )
            else:
                if os.path.splitext(in_path)[-1].lower() not in RMT_MEDIAEXT:
                    log.warn(f"[Rmt]不支持的媒体文件格式，不处理：{in_path}")
                    return None, []
                bluray_disk_dir = PathUtils.get_bluray_dir(in_path)
                if bluray_disk_dir:
                    file_list = [bluray_disk_dir]
                else:
                    try:
                        if os.path.getsize(in_path) < self._resolve_discovery_filesize(min_filesize):
                            log.info(f"[Rmt]{in_path} 小于最小文件大小限制，跳过")
                            return None, []
                    except OSError:
                        return None, []
                    file_list = [in_path]
        else:
            file_list = self._filter_explicit_files(files, min_filesize, src_backend)
        return bluray_disk_dir, file_list

    def _filter_explicit_files(self, files, min_filesize, src_backend=None) -> list[str]:
        """显式文件列表同样执行下载完整性/最小大小校验，避免广告文件进入识别."""
        if not files:
            return []
        size_limit = self._resolve_discovery_filesize(min_filesize)
        kept: list[str] = []
        for path in files:
            if not path:
                continue
            if src_backend is None:
                if os.path.isdir(path):
                    if PathUtils.is_incomplete_media_dir(path):
                        log.info(f"[Rmt]{path} 下载未完成，跳过")
                        continue
                    kept.append(path)
                    continue
                if os.path.splitext(path)[-1].lower() in RMT_MEDIAEXT:
                    try:
                        if os.path.getsize(path) < size_limit:
                            log.info(f"[Rmt]{path} 小于最小文件大小限制，跳过")
                            continue
                    except OSError:
                        continue
                kept.append(path)
                continue
            stat = src_backend.stat(path)
            is_dir = stat is not None and stat.is_dir
            if is_dir:
                ext = os.path.splitext(os.path.normpath(path).rstrip(os.sep))[-1].lower()
                if RMT_MEDIAEXT and ext in RMT_MEDIAEXT:
                    log.info(f"[Rmt]{path} 为下载未完成目录，跳过")
                    continue
                kept.append(path)
                continue
            if os.path.splitext(path)[-1].lower() in RMT_MEDIAEXT:
                size = getattr(stat, "size", 0) or 0
                if size and size < size_limit:
                    log.info(f"[Rmt]{path} 小于最小文件大小限制，跳过")
                    continue
            kept.append(path)
        return kept

    def _resolve_discovery_filesize(self, min_filesize) -> int:
        """解析本次转移的最小文件大小（MB 配置 → 字节）."""
        if min_filesize is None:
            return self._min_filesize
        return PathUtils.resolve_min_filesize(min_filesize, default_bytes=self._min_filesize)

    @staticmethod
    def _filter_obvious_extras(file_list: list[str]) -> list[str]:
        """多文件目录中排除 Sample/Trailer 等附加视频，避免它们被当作正片."""
        if len(file_list) <= 1:
            return file_list
        kept = [path for path in file_list if not _EXTRA_MEDIA_RE.search(os.path.basename(path))]
        return kept or file_list

    def _list_backend_media_files(self, backend, dir_path: str, exts, min_size: int) -> list[str]:
        """递归列举后端目录下的媒体文件（按扩展名与最小大小过滤）"""
        files: list[str] = []
        try:
            stack = [dir_path]
            while stack:
                current = stack.pop()
                for finfo in backend.list_dir(current):
                    if finfo.is_dir:
                        stack.append(finfo.path)
                        continue
                    ext = os.path.splitext(finfo.path)[1].lower()
                    if exts and ext not in exts:
                        continue
                    if min_size and finfo.size and finfo.size < min_size:
                        continue
                    files.append(finfo.path)
        except Exception as e:  # noqa: BLE001
            log.debug(f"[Rmt]后端目录递归列举失败: {e}")
        return files

    def _pick_record_by_filename(self, in_path, records, candidate=None):
        """聚合目录命中多条下载记录时，按文件名与记录的 TORRENT/TITLE 相似度消歧，唯一最佳才采用。"""
        file_name = os.path.basename(in_path)
        if candidate:
            try:
                relative = os.path.relpath(in_path, candidate)
            except ValueError:
                relative = ""
            if relative and relative != "." and not relative.startswith(os.pardir + os.sep):
                file_name = relative.split(os.sep, 1)[0]
        scored = []
        for rec in records or []:
            torrent = getattr(rec, "TORRENT", None) or getattr(rec, "torrent", "") or ""
            title = getattr(rec, "TITLE", None) or getattr(rec, "title", "") or ""
            score = max(StringUtils.similarity(file_name, torrent), StringUtils.similarity(file_name, title))
            scored.append((score, rec))
        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        best_score, best_rec = scored[0]
        if best_score < 0.35:
            return None
        # 歧义只在“不同 TMDBID”之间比较：同一部剧的多条记录（如同一剧的 E01/E02）不算歧义
        best_tmdb = str(getattr(best_rec, "TMDBID", "") or "")
        second_distinct = 0.0
        for score, rec in scored[1:]:
            if str(getattr(rec, "TMDBID", "") or "") != best_tmdb:
                second_distinct = score
                break
        if second_distinct and (best_score - second_distinct) < 0.05:
            return None
        return best_rec

    @staticmethod
    def _download_record_identity(rec) -> tuple[str, str, str]:
        return (
            str(getattr(rec, "ANCHOR_PROVIDER", "") or ""),
            str(getattr(rec, "ANCHOR_EXTERNAL_ID", "") or ""),
            str(getattr(rec, "TMDBID", "") or ""),
        )

    def _find_download_record(self, in_path):
        """按路径/父目录定位唯一下载记录；聚合目录无法消歧时返回 None."""
        repo = self._history.download_repo

        def _resolve(candidate: str):
            download_info = repo.get_download_history_by_path(candidate)
            raw_count = (
                repo.count_download_history_by_path(candidate) if hasattr(repo, "count_download_history_by_path") else 0
            )
            count = raw_count if isinstance(raw_count, int) else 0
            if not download_info and count == 0:
                return None
            if count > 1:
                records = repo.get_download_history_list_by_path(candidate) or []
                identities = {self._download_record_identity(r) for r in records}
                if records and len(identities) == 1:
                    return records[0]
                picked = self._pick_record_by_filename(in_path, records, candidate=candidate)
                if picked is None:
                    log.debug(f"[Rmt]{in_path} 命中 {count} 条下载记录（{candidate}），无法按文件名消歧，跳过")
                return picked
            if download_info:
                return download_info
            records = repo.get_download_history_list_by_path(candidate) or []
            return records[0] if len(records) == 1 else None

        exact = _resolve(in_path)
        if exact is not None:
            return exact

        # 下载历史的 SAVE_PATH 常是下载根目录/分类目录，而 in_path 是种子子目录或文件。
        # 精确匹配失败后逐级向上匹配，覆盖同一 SAVE_PATH 下多条记录的情况。
        cursor = os.path.dirname(os.path.normpath(in_path))
        while cursor and cursor != os.path.dirname(cursor):
            found = _resolve(cursor)
            if found is not None:
                return found
            cursor = os.path.dirname(cursor)
        return None

    @staticmethod
    def _download_hint_record(
        *,
        identity_id=None,
        anchor_provider=None,
        anchor_external_id=None,
        content_profile=None,
        title=None,
        year=None,
        poster=None,
        media_type=None,
        season=None,
        episode=None,
    ):
        if not any(
            (identity_id, anchor_provider, anchor_external_id, content_profile, title, year, poster, media_type)
        ):
            return None
        provider = str(anchor_provider or "").strip()
        external = str(anchor_external_id or "").strip()
        profile = str(content_profile or "").strip()
        record_type = str(media_type or ("anime" if profile == "anime" else "")).strip()
        tmdb_id = external if provider.lower() == "tmdb" and external.isdigit() else ""
        season_value = _coerce_optional_int(season)
        episode_value = _coerce_optional_int(episode)
        return SimpleNamespace(
            TYPE=record_type,
            TITLE=str(title or ""),
            YEAR=str(year or ""),
            POSTER=str(poster or ""),
            TMDBID=tmdb_id,
            ANCHOR_PROVIDER=provider,
            ANCHOR_EXTERNAL_ID=external,
            IDENTITY_ID=str(identity_id or ""),
            CONTENT_PROFILE=profile,
            SEASON_NUMBER=season_value,
            EPISODE_NUMBER=episode_value,
            EPISODE_END=episode_value,
            SE="",
            TOTAL=None,
            TORRENT="",
        )

    @staticmethod
    def _merge_download_records(primary, fallback):
        if primary is None:
            return fallback
        if fallback is None:
            return primary
        values = {}
        for name in (
            "TYPE",
            "TITLE",
            "YEAR",
            "POSTER",
            "TMDBID",
            "ANCHOR_PROVIDER",
            "ANCHOR_EXTERNAL_ID",
            "IDENTITY_ID",
            "CONTENT_PROFILE",
            "SEASON_NUMBER",
            "EPISODE_NUMBER",
            "EPISODE_END",
            "SE",
            "TOTAL",
            "TORRENT",
        ):
            value = getattr(primary, name, None)
            if value in (None, ""):
                value = getattr(fallback, name, None)
            values[name] = value
        return SimpleNamespace(**values)

    def _lookup_download_record(self, in_path, download_info=None):
        if download_info is None:
            download_info = self._find_download_record(in_path)
        if download_info:
            parsed_type = ProviderMediaType.from_value(download_info.TYPE)
            dl_season = _coerce_optional_int(getattr(download_info, "SEASON_NUMBER", None))
            dl_episode = _coerce_optional_int(getattr(download_info, "EPISODE_NUMBER", None))
            se = getattr(download_info, "SE", "") or ""
            if se and (dl_season is None or dl_episode is None):
                se_parsed = get_parser_provider().get(use_title_model=False).parse(str(se))
                if se_parsed:
                    if dl_season is None:
                        dl_season = se_parsed.season
                    if dl_episode is None:
                        dl_episode = se_parsed.episode
            if str(download_info.TMDBID or ""):
                log.info(f"[Rmt]{in_path} 找到下载记录，TMDBID：{download_info.TMDBID}")
                tmdb_info = (
                    self._metadata_gateway.details("tmdb", download_info.TMDBID, media_type=parsed_type)
                    if self._metadata_gateway is not None
                    else {}
                )
                return (tmdb_info, parsed_type, dl_season, dl_episode)
            if getattr(download_info, "ANCHOR_PROVIDER", None) and getattr(download_info, "ANCHOR_EXTERNAL_ID", None):
                # 非 TMDB 记录仍需回传画像/季集，供 ParserProfile 之外的识别兜底。
                return None, parsed_type, dl_season, dl_episode
        return None, None, None, None

    def _media_info_from_anchor_record(self, record, path: str, season, episode):
        """下载记录有非 TMDB 锚点时，直接用该来源识别，避免先去查 TMDB."""
        provider = str(getattr(record, "ANCHOR_PROVIDER", "") or "").strip()
        external = str(getattr(record, "ANCHOR_EXTERNAL_ID", "") or "").strip()
        if not provider or not external or provider == "tmdb":
            return None
        profile = str(getattr(record, "CONTENT_PROFILE", "") or "default")
        subject = SearchSubject.classify(
            getattr(record, "TYPE", ""),
            profile,
            provider,
            external,
        )
        mtype = (
            subject.display_type
            or ProviderMediaType.from_value(str(getattr(record, "TYPE", "") or ""))
            or ProviderMediaType.MOVIE
        )
        record_data = None
        if self._metadata is not None:
            try:
                record_data = self._metadata_lookup(
                    provider=provider,
                    external_id=external,
                    media_type=mtype,
                    scope=profile,
                    content_profile=profile,
                    allow_private=True,
                )
            except Exception as exc:  # noqa: BLE001 - 来源失败仍保留锚点继续识别
                log.warn(f"[Rmt]按锚点 {provider}:{external} 读取元数据失败: {exc}")
        title = str((record_data or {}).get("title") or getattr(record, "TITLE", "") or "").strip()
        if not title:
            title = os.path.splitext(os.path.basename(path))[0]
        info = meta_info_fn(title, mtype=mtype)
        info.title = title
        info.year = str((record_data or {}).get("year") or getattr(record, "YEAR", "") or "")
        info.org_string = os.path.basename(path)
        info.anchor_provider = provider
        info.anchor_external_id = external
        info.content_profile = profile
        info.identity_id = getattr(record, "IDENTITY_ID", None)
        if record_data:
            info.original_title = str(record_data.get("original_title") or info.original_title or "")
            info.aliases = list(record_data.get("aliases") or [])
        try:
            resolution = SeriesService().resolve(
                provider=provider,
                external_id=external,
                title=title,
                year=str(info.year or "") or None,
                season_number=int(season) if season else None,
                scope=profile,
                total_episodes=getattr(record, "TOTAL", None),
                original_title=info.original_title,
            )
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[Rmt]规范剧集解析失败: {exc}")
        else:
            info.series_key = resolution.series_key
            if resolution.title:
                info.title = resolution.title
                info.cn_name = resolution.title
        parsed_season = None
        parsed_episode = None
        parsed_end_episode = None
        try:
            parsed = meta_info_fn(os.path.basename(path))
        except Exception as exc:  # noqa: BLE001 - 文件名季集解析失败仍保留锚点信息
            log.debug(f"[Rmt]锚点记录解析文件名季集失败: {exc}")
        else:
            parsed_season = parsed.begin_season
            parsed_episode = parsed.begin_episode
            parsed_end_episode = parsed.end_episode
        # 多集下载任务的历史记录只有一个起始集号，单文件仍应以文件名为准。
        if parsed_season is not None:
            season = parsed_season
        if parsed_episode is not None:
            episode = parsed_episode
        if season:
            info.begin_season = int(season)
            if episode:
                info.begin_episode = int(episode)
                if parsed_end_episode is not None and parsed_episode == episode:
                    end_episode = int(parsed_end_episode)
                else:
                    end_episode = int(episode)
                info.end_episode = end_episode
        return info

    @staticmethod
    def _apply_media_type_ref(media) -> None:
        if media is None:
            return
        value = getattr(media, "media_type_key", None) or getattr(getattr(media, "type", None), "value", None)
        profile = str(getattr(media, "content_profile", "") or "default")
        ref = media_type_registry.resolve_profile(profile) or media_type_registry.resolve(value, profile)
        if ref.key == "unknown" and getattr(media, "media_type_key", None):
            return
        media.media_type_key = ref.key
        media.media_kind = ref.kind.value
        if ref.key == ProviderMediaType.ANIME.value:
            media.type = ProviderMediaType.ANIME
        elif ref.kind == MediaKind.MOVIE:
            media.type = ProviderMediaType.MOVIE
        elif ref.kind == MediaKind.EPISODIC:
            media.type = ProviderMediaType.SERIES

    def _ensure_identity(self, media) -> None:
        """执行边界统一解析并回写身份，禁止仅依赖调用方是否提前赋值."""
        if media is None or getattr(media, "identity_id", None):
            return
        try:
            self._identity_resolver.ensure_media(media)
        except Exception as exc:  # noqa: BLE001 - 身份补全失败不阻塞转移
            log.debug(f"[Rmt]身份补全失败: {exc}")

    @staticmethod
    def _apply_download_record_hint(media, record) -> None:
        """下载记录里的锚点补到媒体对象，避免只有 TMDB 记录才可转移."""
        if media is None or record is None:
            return
        provider = str(getattr(record, "ANCHOR_PROVIDER", "") or "")
        external = str(getattr(record, "ANCHOR_EXTERNAL_ID", "") or "")
        if provider and external and not getattr(media, "anchor_provider", None):
            media.anchor_provider = provider
            media.anchor_external_id = external
        if getattr(record, "IDENTITY_ID", None) and not getattr(media, "identity_id", None):
            media.identity_id = record.IDENTITY_ID
        profile = str(getattr(record, "CONTENT_PROFILE", "") or "")
        subject = SearchSubject.classify(
            getattr(record, "TYPE", ""),
            profile,
            provider,
            external,
        )
        record_type = subject.display_type or ProviderMediaType.from_value(str(getattr(record, "TYPE", "") or ""))
        current_type = getattr(media, "type", None)
        if record_type and current_type != record_type:
            log.info(f"[Rmt]按下载记录纠正媒体类型：{current_type} -> {record_type}")
            media.type = record_type
        if profile and (
            not str(getattr(media, "content_profile", "") or "")
            or str(getattr(media, "content_profile", "")) == "default"
        ):
            media.content_profile = profile
        if not getattr(media, "poster_path", None) and getattr(record, "POSTER", None):
            media.poster_path = record.POSTER
        if not getattr(media, "title", None) and getattr(record, "TITLE", None):
            media.title = record.TITLE
        raw_tmdb = str(getattr(record, "TMDBID", "") or "")
        if raw_tmdb.isdigit() and not str(getattr(media, "tmdb_id", "") or "").strip():
            media.tmdb_id = raw_tmdb
        if not getattr(media, "year", None) and getattr(record, "YEAR", None):
            media.year = str(record.YEAR)

    def _transfer_files(
        self,
        medias,
        in_from,
        in_path,
        operation,
        target_dir,
        unknown_dir,
        bluray_disk_dir,
        episode,
        udf_flag,
        src_backend,
        dst_backend,
    ):
        """按目标目录分组并发转移，同一目录内串行避免重命名冲突."""
        if bluray_disk_dir or len(medias) <= 1 or self._thread_executor is None:
            return self._transfer_files_loop(
                medias,
                in_from,
                in_path,
                operation,
                target_dir,
                unknown_dir,
                bluray_disk_dir,
                episode,
                udf_flag,
                src_backend,
                dst_backend,
            )

        groups = defaultdict(dict)
        for file_item, media in medias.items():
            dist_path = target_dir or self._path_resolver.get_best_target_path(
                mtype=media.type,
                in_path=in_path,
                size=getattr(media, "size", 0),
                media=media,
                media_service=self.media,
            )
            if not dist_path:
                dist_path = ""
            groups[dist_path][file_item] = media

        def _transfer_group(group_medias: dict) -> dict:
            return self._transfer_files_loop(
                group_medias,
                in_from,
                in_path,
                operation,
                target_dir,
                unknown_dir,
                bluray_disk_dir,
                episode,
                udf_flag,
                src_backend,
                dst_backend,
            )

        results = self._run_parallel(list(groups.values()), _transfer_group)
        return self._merge_transfer_results([r for r in results if r is not None])

    def _merge_transfer_results(self, results: list[dict]) -> dict:
        """合并多组文件转移结果."""
        merged = {
            "total_count": 0,
            "failed_count": 0,
            "alert_count": 0,
            "alert_messages": [],
            "message_medias": {},
            "success_flag": True,
            "error_message": "",
            "exist_filenum": 0,
        }
        seen_messages = set()
        for result in results:
            merged["total_count"] += result.get("total_count", 0)
            merged["failed_count"] += result.get("failed_count", 0)
            merged["alert_count"] += result.get("alert_count", 0)
            for msg in result.get("alert_messages", []):
                if msg not in seen_messages:
                    seen_messages.add(msg)
                    merged["alert_messages"].append(msg)
            merged["message_medias"].update(result.get("message_medias", {}))
            merged["exist_filenum"] += result.get("exist_filenum", 0)
            if not result.get("success_flag", True):
                merged["success_flag"] = False
            if not merged["error_message"] and result.get("error_message"):
                merged["error_message"] = result.get("error_message")
        return merged

    def _run_parallel(self, items: list, func: Callable[[Any], Any]) -> list[Any]:
        """对无依赖任务使用线程池并发执行；失败隔离，返回结果列表."""
        if not items or self._thread_executor is None:
            return [func(item) for item in items]

        def _wrapper(item):
            try:
                return func(item)
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                # 返回失败结果而非 None：避免合并时被过滤后默认成功（导致失败被写黑名单、永不重试）
                return self._failure_result(err)

        futures: list[Future] = [self._thread_executor.submit(_wrapper, item) for item in items]
        # 加超时：同池嵌套提交时避免所有 worker 阻塞在 wait() 造成进程级死锁挂起
        _done, not_done = wait(futures, timeout=_PARALLEL_WAIT_TIMEOUT)
        if not_done:
            log.error(f"[Rmt]转移并发任务超时，{len(not_done)} 个子任务未完成，按失败处理")
        results = []
        for future in futures:
            if future in not_done:
                results.append(self._failure_result(TimeoutError("transfer group timeout")))
            else:
                results.append(future.result())
        return results

    @staticmethod
    def _failure_result(err: Exception) -> dict:
        """构造与成功结果同构的失败结果字典."""
        return {
            "total_count": 0,
            "failed_count": 1,
            "alert_count": 1,
            "alert_messages": [str(err)],
            "message_medias": {},
            "success_flag": False,
            "error_message": str(err),
            "exist_filenum": 0,
        }

    def _transfer_files_loop(
        self,
        medias,
        in_from,
        in_path,
        operation,
        target_dir,
        unknown_dir,
        bluray_disk_dir,
        episode,
        udf_flag,
        src_backend,
        dst_backend,
        force_scrape: bool = False,
    ):
        failed_count = 0
        alert_count = 0
        alert_messages = []
        total_count = 0
        total_exist_filenum = 0
        message_medias = {}
        success_flag = True
        error_message = ""

        for file_item, media in medias.items():
            try:
                total_count += 1
                if not udf_flag and re.search(r"[./\s\[]+Sample[/\.\s\]]+", file_item, re.IGNORECASE):
                    log.warn(f"[Rmt]{file_item} 可能是预告片，跳过...")
                    continue

                file_name = os.path.basename(file_item)
                self.progress.update(
                    ptype=ProgressKey.FileTransfer,
                    value=round(total_count / len(medias) * 100) - (0.5 / len(medias) * 100),
                    text=f"正在处理：{file_name} ...",
                )

                reg_path = bluray_disk_dir if bluray_disk_dir else file_item

                profile_ref = bool(
                    media
                    and getattr(media, "content_profile", "") not in (None, "", "default")
                    and getattr(media, "anchor_external_id", "")
                )
                media_ref = str(getattr(media, "tmdb_id", "") or "").strip()
                anchor_ref = bool(
                    media and getattr(media, "anchor_provider", "") and getattr(media, "anchor_external_id", "")
                )
                parsed_media_ref = parse_media_ref(media_ref)
                legacy_ref = bool(parsed_media_ref)
                if (
                    not media
                    or (not media.provider_data and not profile_ref and not legacy_ref and not anchor_ref)
                    or not media.get_title_string()
                    or media.get_title_string().strip().isdigit()
                    or len(media.get_title_string().strip()) < 2
                    or (not profile_ref and not legacy_ref and not anchor_ref and not media_ref)
                ):
                    fc, ac, am = self._handle_unrecognized_file(
                        file_item,
                        reg_path,
                        in_path,
                        unknown_dir,
                        operation,
                        target_dir,
                        udf_flag,
                        alert_messages,
                        src_backend,
                    )
                    failed_count += fc
                    alert_count += ac
                    alert_messages = am
                    if fc > 0:
                        success_flag = False
                    if udf_flag:
                        return {
                            "total_count": total_count,
                            "failed_count": failed_count,
                            "alert_count": alert_count,
                            "alert_messages": alert_messages,
                            "message_medias": message_medias,
                            "success_flag": False,
                            "error_message": "无法识别媒体信息",
                        }
                    continue

                if src_backend is not None:
                    st = src_backend.stat(file_item)
                    media.size = st.size if st else 0
                else:
                    media.size = os.path.getsize(file_item)
                dist_path = target_dir or self._path_resolver.get_best_target_path(
                    mtype=media.type,
                    in_path=in_path,
                    size=media.size,
                    media=media,
                    media_service=self.media,
                )
                if not dist_path:
                    log.error("[Rmt]文件转移失败，目的路径不存在！")
                    failed_count += 1
                    alert_count += 1
                    alert_messages.append("目的路径不存在")
                    continue
                resolved_backend = dst_backend or self._path_resolver.resolve_dst_backend(dist_path, media.type)
                if not os.path.exists(dist_path) and not resolved_backend:
                    return {
                        "total_count": total_count,
                        "failed_count": failed_count,
                        "alert_count": alert_count,
                        "alert_messages": alert_messages,
                        "message_medias": message_medias,
                        "success_flag": False,
                        "error_message": f"目录不存在：{dist_path}",
                    }

                fc, ac, am, exist_filenum, new_file, ret_file_path, ret_dir_path = self._do_transfer_file(
                    file_item,
                    media,
                    dist_path,
                    bluray_disk_dir,
                    operation,
                    reg_path,
                    target_dir,
                    udf_flag,
                    alert_messages,
                    src_backend,
                    resolved_backend,
                )
                failed_count += fc
                alert_count += ac
                alert_messages = am
                total_exist_filenum += exist_filenum
                # 失败或已存在（转移历史/目标文件已存在）都不进入成功处理与消息聚合
                if fc > 0:
                    success_flag = False
                # _record_fail 在已有待处理记录时返回 0 失败数，但路径为空；
                # 不能把这种情况当成成功继续入队刮削，否则会生成 dir/file 为空的死任务。
                if fc > 0 or exist_filenum > 0 or (not ret_file_path and not ret_dir_path):
                    if fc > 0 or (not ret_file_path and not ret_dir_path):
                        success_flag = False
                    if exist_filenum > 0 and ret_file_path and ret_dir_path:
                        # 目标文件已存在即已入库；补刮时携带 finalize，
                        # 让刮削成功后照常发送入库消息并触发订阅定稿。
                        duplicate_finalize = {
                            "in_path": in_path,
                            "file_item": file_item,
                            "out_path": ret_file_path,
                            "dist_path": dist_path,
                            "media": JsonUtils.model_to_jsonable(media),
                            "media_info": media.to_dict(),
                            "in_from": getattr(in_from, "value", in_from),
                            "exist_filenum": exist_filenum,
                            "category_flag": self._path_resolver.movie_category_flag or False,
                            "bluray": bool(bluray_disk_dir),
                            "file_ext": os.path.splitext(file_item)[-1],
                            "ret_file_path": ret_file_path,
                        }
                        try:
                            src_size = src_backend.stat(reg_path).size if src_backend else os.path.getsize(reg_path)
                            dst_size = (
                                dst_backend.stat(ret_file_path).size if dst_backend else os.path.getsize(ret_file_path)
                            )
                            if src_size and dst_size and int(src_size) != int(dst_size):
                                failed_count += 1
                                alert_count += 1
                                alert_messages.append("目标同名文件大小不一致，未执行覆盖")
                                self._notify_failure(reg_path, 1, "目标同名文件大小不一致")
                                continue
                        except Exception as exc:  # noqa: BLE001
                            log.debug(f"[Rmt]目标大小校验失败: {exc}")
                        media.user_id = self._resolve_owner_user_id(reg_path, media)
                        self._record_transfer_history(
                            media,
                            in_from,
                            operation,
                            reg_path,
                            ret_file_path,
                            dist_path,
                            resolved_backend,
                        )
                        self._scrape_duplicate_if_incomplete(
                            media,
                            ret_dir_path,
                            ret_file_path,
                            resolved_backend,
                            force_scrape,
                            finalize=duplicate_finalize,
                        )
                    continue

                self._record_transfer_history(
                    media,
                    in_from,
                    operation,
                    reg_path,
                    new_file if not bluray_disk_dir else ret_dir_path,
                    dist_path,
                    resolved_backend,
                )

                if media.type == ProviderMediaType.MOVIE:
                    media.user_id = self._resolve_owner_user_id(reg_path, media)
                else:
                    message_key = f"{media.get_title_string()}-{media.get_season_string()}"
                    # 每一集都要带归属用户：单集事件用于更新对应订阅，不能只有首集有 owner。
                    media.user_id = self._resolve_owner_user_id(reg_path, media)
                    if not message_medias.get(message_key):
                        message_medias[message_key] = media
                    if not message_medias[message_key].is_in_episode(media.get_episode_list()):
                        message_medias[message_key].total_episodes += media.total_episodes
                        message_medias[message_key].size += media.size

                # 文件已到达最终路径；刮削任务完成后才发布 transfer_finished，
                # 避免媒体服务器先扫描到无 NFO/图片的目录。
                file_ext = os.path.splitext(file_item)[-1]
                out_path = new_file if not bluray_disk_dir else ret_dir_path
                finalize = {
                    "in_path": in_path,
                    "file_item": file_item,
                    "out_path": out_path or "",
                    "dist_path": dist_path,
                    "media": JsonUtils.model_to_jsonable(media),
                    "media_info": media.to_dict(),
                    "in_from": getattr(in_from, "value", in_from),
                    "exist_filenum": exist_filenum,
                    "category_flag": self._path_resolver.movie_category_flag or False,
                    "bluray": bool(bluray_disk_dir),
                    "file_ext": file_ext,
                    "ret_file_path": ret_file_path or "",
                }
                self._scrape_queue_service.submit_file_scrape(
                    media=media,
                    dir_path=ret_dir_path,
                    file_name=self._scrape_file_base_name(ret_file_path, ret_dir_path),
                    file_ext=file_ext,
                    dst_backend=resolved_backend,
                    finalize=finalize,
                )

                self.progress.update(
                    ptype=ProgressKey.FileTransfer,
                    value=round(total_count / len(medias) * 100),
                    text=f"{file_name} 转移完成",
                )

            except ServiceError, RepositoryError, DomainError:
                raise
            except Exception as err:
                ExceptionUtils.exception_traceback(err)
                log.error(f"[Rmt]文件转移时发生错误：{err!s}")
                failed_count += 1
                success_flag = False
                if not error_message:
                    error_message = str(err)

        return {
            "total_count": total_count,
            "failed_count": failed_count,
            "alert_count": alert_count,
            "alert_messages": alert_messages,
            "message_medias": message_medias,
            "success_flag": success_flag,
            "error_message": error_message,
            "exist_filenum": total_exist_filenum,
        }

    @staticmethod
    def _scrape_file_base_name(ret_file_path: str | None, ret_dir_path: str | None) -> str:
        """刮削 NFO 基础名：文件取去扩展名的文件名，目录（蓝光原盘）取目录名。

        直接用含扩展名的文件名会导致生成 `xxx.mkv.nfo`，媒体库无法识别并自行生成 movie.nfo。
        """
        if ret_file_path:
            return os.path.splitext(os.path.basename(ret_file_path))[0]
        return os.path.basename(ret_dir_path or "")

    def _publish_subtitle_download(self, media, ret_file_path, file_ext, bluray):
        self._thread_executor.submit(
            self._event_bus.publish,
            Event(
                event_type=SUBTITLE_DOWNLOAD,
                payload=SubtitleDownloadPayload(
                    media_info=media.to_dict(),
                    file=ret_file_path,
                    file_ext=file_ext,
                    bluray=bluray,
                ),
            ),
        )

    def _publish_transfer_finished(self, in_path, file_item, out_path, dist_path, media):
        self._thread_executor.submit(
            self._event_bus.publish,
            Event(
                event_type=MEDIA_TRANSFER_FINISHED,
                payload=MediaTransferFinishedPayload(
                    in_path=in_path,
                    file=file_item,
                    target_path=out_path,
                    dest=dist_path,
                    media_info=media.to_dict(),
                ),
            ),
        )

    def _publish_episode_transferred(self, media):
        self._thread_executor.submit(
            self._event_bus.publish,
            Event(
                event_type=MEDIA_EPISODE_TRANSFERRED,
                payload=MediaEpisodeTransferredPayload(
                    tmdb_id=media.tmdb_id,
                    title=media.title,
                    season_number=int(media.get_season_seq() or 0) or None,
                    episodes=media.get_episode_list(),
                    total_episodes=media.total_episodes,
                    media_type=media.type.value if media.type else None,
                    anchor_provider=getattr(media, "anchor_provider", None),
                    anchor_external_id=getattr(media, "anchor_external_id", None),
                    identity_id=getattr(media, "identity_id", None),
                    content_profile=getattr(media, "content_profile", None),
                    user_id=getattr(media, "user_id", None),
                ),
            ),
        )

    def _handle_unrecognized_file(
        self,
        file_item,
        reg_path,
        in_path,
        unknown_dir,
        operation,
        target_dir,
        udf_flag,
        alert_messages,
        src_backend=None,
    ):
        file_name = os.path.basename(file_item)
        error = "无法识别媒体信息"
        # 已在未识别列表：跳过（无论 STATE），避免每周期重复识别报错/重复通知
        if self._history.is_transfer_unknown_exists(reg_path):
            return 1, 0, alert_messages
        insert = self._history.is_need_insert_transfer_unknown(reg_path)
        if not insert:
            return 1, 0, alert_messages
        log.warn(f"[Rmt]{file_name} {error}！")
        self.progress.update(ptype=ProgressKey.FileTransfer, text=error)
        self._history.insert_transfer_unknown(reg_path, target_dir, operation)
        if error not in alert_messages:
            alert_messages = alert_messages + [error]
        if unknown_dir:
            log.warn(f"[Rmt]{file_name} 按原文件名转移到未识别目录：{unknown_dir}")
            new_file = os.path.join(unknown_dir, os.path.basename(file_item))
            self._engine.transfer(file_item, new_file, operation, src_backend=src_backend)
        elif self._path_resolver.unknown_path:
            p = self._path_resolver._get_best_unknown_path(in_path)
            if p:
                log.warn(f"[Rmt]{file_name} 按原文件名转移到未识别目录：{p}")
                new_file = os.path.join(p, os.path.basename(file_item))
                self._engine.transfer(file_item, new_file, operation, src_backend=src_backend)
        else:
            log.error(f"[Rmt]{file_name} {error}！")
        return 1, 1, alert_messages

    @staticmethod
    def _target_exists(path: str, dst_backend) -> bool:
        """目标文件是否存在：存储后端（远端）用 backend.exists，本地用 os.path.exists"""
        if dst_backend is not None:
            try:
                return bool(dst_backend.exists(path))
            except Exception:  # noqa: BLE001
                return os.path.exists(path)
        return os.path.exists(path)

    @classmethod
    def _history_dest_exists(cls, history, dst_backend) -> bool:
        """转移历史的目标文件是否仍存在（DEST 可能是库根，文件名在剧集子目录）."""
        dest_path = str(getattr(history, "dest_path", "") or "")
        dest_filename = str(getattr(history, "dest_filename", "") or "")
        if not dest_path or not dest_filename:
            return False
        if cls._target_exists(os.path.join(dest_path, dest_filename), dst_backend):
            return True
        if str(dst_backend or "local") != "local" or not os.path.isdir(dest_path):
            return False
        for _root, _dirs, files in os.walk(dest_path):
            if dest_filename in files:
                return True
        return False

    @staticmethod
    def _episode_in_history(history, episode) -> bool:
        """判断某集是否已存在于转移历史（支持 S01E01 与 S01E01-E05 格式）."""
        try:
            target = int(episode)
        except TypeError, ValueError:
            return False
        for h in history or []:
            se = str(getattr(h, "season_episode", None) or "")
            match = re.search(r"E(\d+)(?:\s*-\s*E?(\d+))?", se)
            if not match:
                continue
            try:
                begin = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else begin
            except TypeError, ValueError:
                continue
            if begin <= target <= end:
                return True
        return False

    def _with_library_target_lock(
        self,
        backend_id: Any,
        target_dir: str | None,
        action: Callable[[], Any],
    ) -> bool:
        """与批量重命名共享目标目录锁；竞争时跳过本次写入."""
        if not target_dir:
            action()
            return True
        lock = get_lock_manager().create_lock(target_dir_lock_key(backend_id, target_dir), ttl_seconds=1800)
        if not lock.acquire():
            if lock.last_error is not None:
                log.warn(f"[Rmt]目标锁后端不可用，继续执行：{target_dir} ({lock.last_error})")
                action()
                return True
            log.warn(f"[Rmt]目标目录正在被其他任务修改，跳过：{target_dir}")
            return False
        try:
            action()
            return True
        finally:
            lock.release()

    def _source_is_newer_than_history(self, source_full_path: str) -> bool:
        """源文件是否比最近一次转移更新（判定为重新下载/替换）."""
        if not source_full_path:
            return False
        try:
            history = self._history.get_by_source(source_full_path)
            if history is None:
                return False
            entries = history if isinstance(history, (list, tuple)) else [history]
            dates = [str(getattr(item, "date", "") or "") for item in entries]
            dates = [value for value in dates if value]
            if not dates:
                return False
            latest = max(time.mktime(time.strptime(value, "%Y-%m-%d %H:%M:%S")) for value in dates)
            return os.path.getmtime(source_full_path) > latest + 5
        except OSError, ValueError, Exception:  # noqa: BLE001 - 历史/文件异常时按旧任务处理
            return False

    def _source_transferred_path(self, source_full_path: str, dst_backend=None) -> str:
        """同一源文件已有成功转移记录且目标仍存在时返回目标路径."""
        if not source_full_path:
            return ""
        try:
            row = self._history.get_by_source(os.path.normpath(source_full_path))
        except Exception as e:  # noqa: BLE001
            log.debug(f"[Rmt]源文件转移记录查询失败: {e}")
            return ""
        if not row or not self._history_dest_exists(row, dst_backend):
            return ""
        return os.path.join(str(row.dest_path), str(row.dest_filename))

    def _scrape_duplicate_if_incomplete(
        self,
        media,
        dir_path: str,
        file_path: str,
        dst_backend=None,
        force: bool = False,
        finalize: dict | None = None,
    ) -> None:
        """目标已存在时，若 NFO 不完整则补刮，不重复搬运文件."""
        file_name = os.path.splitext(os.path.basename(file_path))[0]
        file_ext = os.path.splitext(file_path)[-1]
        key = os.path.normpath(os.path.join(dir_path, file_name))
        now = time.time()
        if not force and now - self._duplicate_scrape_at.get(key, 0) < 600:
            return
        nfo_candidates = [
            os.path.join(dir_path, "movie.nfo"),
            os.path.join(dir_path, f"{file_name}.nfo"),
        ]
        for nfo in nfo_candidates if not force else []:
            try:
                if dst_backend is not None:
                    if not dst_backend.exists(nfo):
                        continue
                    with dst_backend.read_stream(nfo) as stream:
                        content = stream.read().decode("utf-8", errors="ignore")
                else:
                    if not os.path.exists(nfo):
                        continue
                    content = Path(nfo).read_text(encoding="utf-8", errors="ignore")
                plot = re.search(r"<plot>\s*(.*?)\s*</plot>", content, re.S)
                actors = re.search(r"<actor>\s*<name>\s*(.*?)\s*</name>", content, re.S)
                if (plot and plot.group(1).strip()) or (actors and actors.group(1).strip()):
                    if finalize:
                        self._scrape_queue_service.finalize_duplicate(media, finalize)
                    return
            except Exception:
                continue
        self._duplicate_scrape_at[key] = now
        log.info(f"[Rmt]目标已存在但元数据不完整，补刮：{key}")
        try:
            self._scrape_queue_service.submit_file_scrape(
                media=media,
                dir_path=dir_path,
                file_name=file_name,
                file_ext=file_ext,
                dst_backend=dst_backend,
                finalize=finalize,
            )
        except Exception as e:  # noqa: BLE001 - 补刮失败不改变转移结果
            log.warn(f"[Rmt]补刮提交失败 {key}: {e}")

    def _do_transfer_file(
        self,
        file_item,
        media,
        dist_path,
        bluray_disk_dir,
        operation,
        reg_path,
        target_dir,
        udf_flag,
        alert_messages,
        src_backend=None,
        dst_backend=None,
    ):
        # 源文件级去重：同一个文件已成功转移且目标仍存在时跳过，多版本文件互不影响。
        # 源文件比转移历史更新（重新下载/替换）时放行，并按覆盖处理。
        redownload = not udf_flag and self._source_is_newer_than_history(reg_path)
        if not udf_flag:
            transferred_path = self._source_transferred_path(reg_path, dst_backend)
            if transferred_path and not redownload:
                log.warn(f"[Rmt]文件已转移，跳过重复转移：{reg_path} -> {transferred_path}")
                return (
                    0,
                    0,
                    alert_messages,
                    1,
                    transferred_path,
                    transferred_path,
                    os.path.dirname(transferred_path),
                )

        dir_exist_flag, ret_dir_path, file_exist_flag, ret_file_path = self._existence.is_media_exists(
            dist_path, media, dst_backend
        )
        file_ext = os.path.splitext(file_item)[-1]
        new_file = ret_file_path
        exist_filenum = 0

        # 结合转移历史去重：该 tmdb+季+集已转移过则跳过，
        # 避免目标路径规则变化（如分类子目录调整）导致重复入库。
        # 仅信任源路径仍存在的历史记录：调试/测试残留（源已删除，如 /tmp 假记录）不参与去重，
        # 避免真实文件被误判"已转移"而跳过实际转移
        if media.type != ProviderMediaType.MOVIE and media.begin_season and media.begin_episode is not None:
            try:
                season_str = f"S{media.begin_season:02d}"
                history = (
                    self._history.get_transfer_info_by_ref(
                        canonical_metadata_ref(media),
                        season=season_str,
                        media_type=str(media.type.value) if media.type else None,
                    )
                    or []
                )
                valid_history = [
                    h
                    for h in history
                    if getattr(h, "source_path", "")
                    and os.path.exists(str(getattr(h, "source_path", "")))
                    and self._history_dest_exists(h, dst_backend)
                ]
                if valid_history and self._episode_in_history(valid_history, media.begin_episode):
                    log.warn(
                        f"[Rmt]剧集已在转移历史中（{media.get_season_episode_string()}），跳过："
                        f"{ret_file_path or file_item}"
                    )
                    # 仅当目标文件真实存在（本地或存储后端）时才写黑名单，
                    # 防止误判（历史记录无效/目标缺失）把真实文件永久黑名单化
                    if ret_file_path and self._target_exists(ret_file_path, dst_backend):
                        self._history.insert_transfer_blacklist(file_item)
                    return 0, 0, alert_messages, 1, new_file, ret_file_path, ret_dir_path
            except Exception as e:  # noqa: BLE001
                log.debug(f"[Rmt]转移历史去重查询失败: {e}")

        if dir_exist_flag:
            if bluray_disk_dir:
                log.warn(f"[Rmt]蓝光原盘目录已存在：{ret_dir_path}")
                return 1, 0, alert_messages, 0, new_file, ret_file_path, ret_dir_path
            if file_exist_flag and ret_file_path:
                exist_filenum = 1
                if udf_flag or redownload:
                    # 手动转移，或检测到源文件已更新（重新下载）时覆盖；普通自动同步跳过
                    old = ret_file_path
                    base, _ = os.path.splitext(ret_file_path)
                    new_file = f"{base}{file_ext}"
                    log.info(f"[Rmt]文件 {old} 已存在，覆盖为 {new_file} ...")
                    acquired = self._with_library_target_lock(
                        getattr(dst_backend, "id", None) or "local",
                        ret_dir_path,
                        lambda: self._engine.transfer(
                            file_item,
                            new_file,
                            operation,
                            over_flag=True,
                            old_file=old,
                            src_backend=src_backend,
                            dst_backend=dst_backend,
                        ),
                    )
                    if not acquired:
                        return 0, 0, alert_messages, 1, new_file, ret_file_path, ret_dir_path
                    self._replicate_to_enabled_backends(media, new_file, dst_backend)
                    return 0, 0, alert_messages, exist_filenum, new_file, ret_file_path, ret_dir_path
                else:
                    log.warn(f"[Rmt]文件 {ret_file_path} 已存在，跳过")
                    return 0, 0, alert_messages, exist_filenum, new_file, ret_file_path, ret_dir_path
        else:
            if not ret_dir_path:
                return self._record_fail(
                    file_item,
                    reg_path,
                    target_dir,
                    operation,
                    udf_flag,
                    alert_messages,
                    "识别失败，无法从文件名中识别出季集信息",
                )
            elif not dst_backend:
                os.makedirs(ret_dir_path, exist_ok=True)

        if bluray_disk_dir:
            if not ret_dir_path:
                return self._record_fail(
                    file_item,
                    reg_path,
                    target_dir,
                    operation,
                    udf_flag,
                    alert_messages,
                    "识别失败，无法获取蓝光目录路径",
                )
            acquired = self._with_library_target_lock(
                getattr(dst_backend, "id", None) or "local",
                ret_dir_path,
                lambda: self._engine.transfer_bluray_dir(
                    file_item, ret_dir_path, operation, src_backend=src_backend, dst_backend=dst_backend
                ),
            )
            if not acquired:
                return 0, 0, alert_messages, 1, new_file, ret_file_path, ret_dir_path
        elif not ret_file_path:
            return self._record_fail(
                file_item,
                reg_path,
                target_dir,
                operation,
                udf_flag,
                alert_messages,
                "识别失败，无法从文件名中识别出集数",
            )
        else:
            ret_file_path = f"{ret_file_path}{file_ext}"
            new_file = ret_file_path
            transfer_result = {"ok": False}

            def _transfer() -> None:
                transfer_result["ok"] = self._engine.transfer(
                    file_item,
                    ret_file_path,
                    operation,
                    over_flag=False,
                    src_backend=src_backend,
                    dst_backend=dst_backend,
                )

            acquired = self._with_library_target_lock(
                getattr(dst_backend, "id", None) or "local",
                ret_dir_path,
                _transfer,
            )
            if not acquired:
                return 0, 0, alert_messages, 1, new_file, ret_file_path, ret_dir_path
            if not transfer_result["ok"]:
                return self._record_fail(
                    file_item,
                    reg_path,
                    target_dir,
                    operation,
                    udf_flag,
                    alert_messages,
                    "目标文件在转移过程中已存在，未执行转移",
                )
        # 多后端镜像：复制到其他已启用且缺失该文件的后端
        self._replicate_to_enabled_backends(media, new_file, dst_backend)
        return 0, 0, alert_messages, exist_filenum, new_file, ret_file_path, ret_dir_path

    def _record_transfer_history(
        self, media, in_from, operation, reg_path, out_path, dist_path, resolved_backend
    ) -> None:
        """记录转移结果。新转移与目标已存在（重复转移）都必须落历史。"""
        raw_tmdb_id = str(media.tmdb_id or "").strip()
        if raw_tmdb_id.isdigit() and self._metadata_gateway is not None:
            media.set_provider_data(
                self._metadata_gateway.details(
                    "tmdb",
                    raw_tmdb_id,
                    media_type=media.type,
                    append_to_response="all",
                )
            )
        snapshot = self._metadata.latest_snapshot_for_media(media) if self._metadata is not None else None
        season_episode = media.get_season_episode_string() if out_path else media.get_season_string()
        try:
            series_key = SeriesService().ensure_media_series(media)
        except Exception:  # noqa: BLE001 - 剧集映射失败不阻断转移历史
            series_key = getattr(media, "series_key", None)
        media_dto = TransferMediaDTO(
            title=media.title or "",
            type_value=media.type.value if media.type else "",
            category=media.category or "",
            tmdb_id=int(raw_tmdb_id) if raw_tmdb_id.isdigit() else 0,
            year=media.year or "",
            season_episode=season_episode,
            poster=media.get_poster_image() or "",
            identity_id=getattr(snapshot, "identity_id", None) or getattr(media, "identity_id", None),
            series_key=series_key,
            anchor_provider=getattr(media, "anchor_provider", None),
            anchor_external_id=getattr(media, "anchor_external_id", None),
            content_profile=getattr(media, "content_profile", None),
        )
        try:
            self._history.insert_transfer_history(
                in_from=in_from,
                rmt_mode=operation,
                in_path=reg_path,
                out_path=out_path or "",
                dest=dist_path,
                media_info=media_dto,
                dst_backend=getattr(resolved_backend, "id", None) or "local",
            )
        except IntegrityError:
            # 队列重投/重复转移：同源同目标历史已存在即视为成功，不再报错
            log.info(f"[Rmt]转移历史已存在，跳过重复写入：{reg_path}")
        self._history.update_transfer_unknown_state(reg_path)

    def _replicate_to_enabled_backends(self, media, transferred_path, primary_backend) -> None:
        """转移成功后，将该媒体镜像到其他已启用且缺失该文件的后端。

        通过串行后台队列（单 worker）执行，避免并发上传打爆多个后端。
        """
        try:
            dest_pairs = self._path_resolver.list_enabled_dest_backends(media.type)
            if not dest_pairs:
                return
            primary_id = str(getattr(primary_backend, "id", "")) if primary_backend is not None else "local"
            file_name = os.path.basename(transferred_path or "")
            if not file_name:
                return
            targets = [
                (dest_root, backend)
                for dest_root, backend in dest_pairs
                if str(getattr(backend, "id", "")) != primary_id
            ]
            if not targets:
                return
            mirror_queue = _get_mirror_queue()
            mirror_queue.submit(
                self._mirror_upload,
                media,
                transferred_path,
                primary_backend,
                targets,
                file_name,
                name=f"mirror:{file_name}",
            )
        except Exception as e:  # noqa: BLE001
            log.warn(f"[Rmt]多后端镜像任务提交失败: {e}")

    def _mirror_upload(self, media, transferred_path, primary_backend, targets: list, file_name: str) -> None:
        """后台串行执行镜像上传（同一时间仅一个后端写入）"""
        for dest_root, backend in targets:
            backend_id = str(getattr(backend, "id", ""))
            try:
                dest_dir = self._path_resolver.get_dest_path_by_info(dest_root, media, self.media)
            except Exception as e:  # noqa: BLE001
                log.debug(f"[Rmt]镜像目标路径计算失败: {e}")
                continue
            if not dest_dir:
                continue
            dest_file = os.path.join(dest_dir, file_name)
            try:
                if backend.exists(dest_file):
                    continue
                if primary_backend is None:
                    with open(transferred_path, "rb") as src:
                        backend.write_stream(dest_file, src)
                else:
                    with primary_backend.read_stream(transferred_path) as src:
                        backend.write_stream(dest_file, src)
                log.info(f"[Rmt]已镜像到后端 {backend_id}: {dest_file}")
            except Exception as e:  # noqa: BLE001
                log.warn(f"[Rmt]镜像到后端 {backend_id} 失败: {e}")
            # 后端间间隔，避免连续上传压垮后端
            time.sleep(MIRROR_BACKEND_DELAY)

    def _record_fail(self, file_item, reg_path, target_dir, operation, udf_flag, alert_messages, msg):
        self.progress.update(ptype=ProgressKey.FileTransfer, text=msg)
        unknowns = (
            [item for item in self._history.transfer_unknown_repo.get_all() if item.path == reg_path]
            if reg_path
            else []
        )
        has_pending = any(str(getattr(item, "state", "") or "") == "N" for item in unknowns)
        insert = bool(reg_path) and not has_pending and self._history.is_need_insert_transfer_unknown(reg_path)
        if insert:
            self._history.insert_transfer_unknown(reg_path, target_dir, operation)
        if msg not in alert_messages and insert:
            alert_messages = alert_messages + [msg]
        # 已存在待处理记录时不重复入库/告警，但本次失败仍必须计入批处理失败数。
        return 1, (1 if insert else 0), alert_messages, 0, None, None, None

    def _transfer_post_process(self, result, in_from, in_path, operation, root_path) -> tuple[bool, str]:
        total_count = result["total_count"]
        failed_count = result["failed_count"]
        alert_count = result["alert_count"]
        alert_messages = result["alert_messages"]
        success_flag = result["success_flag"]
        error_message = result["error_message"]

        # 兜底：部分失败分支只把原因写进 alert_messages，未写 error_message，
        # 会让上游日志出现「转移失败：」（原因为空），无法定位问题
        if not success_flag and not error_message:
            error_message = (
                "、".join(dict.fromkeys(alert_messages)) if alert_messages else f"{failed_count} 个文件转移失败"
            )

        log.info(f"[Rmt]{in_path} 处理完成，总数：{total_count}，失败：{failed_count}")
        if alert_count > 0:
            reason = "、".join(alert_messages)
            self._event_bus.publish(
                Event(
                    event_type=TRANSFER_FAIL,
                    payload=TransferFailPayload(path=in_path, count=alert_count, reason=reason),
                )
            )
            self._notify_failure(in_path, alert_count, reason)
        elif failed_count > 0:
            self._notify_failure(in_path, failed_count, error_message or "转移失败")
        elif failed_count == 0:
            if (
                operation == "move"
                and os.path.exists(in_path)
                and os.path.isdir(in_path)
                and not root_path
                and not PathUtils.get_dir_files(in_path=in_path, exts=RMT_MEDIAEXT)
                and not PathUtils.get_dir_files(in_path=in_path, exts=[".!qb", ".part"])
            ):
                log.info(f"[Rmt]目录下已无媒体文件，移动模式下删除目录：{in_path}")
                shutil.rmtree(in_path)
        return self._finish_transfer(success_flag, error_message, in_path)

    def transfer_manually(self, s_path, t_path, operation):
        """全量转移，用于使用命令调用."""
        if not s_path:
            return
        if not os.path.exists(s_path):
            log.warn(f"[Rmt]源目录不存在：{s_path}")
            return

        lock_key = f"filetransfer:manual:{hashlib.md5(s_path.encode(), usedforsecurity=False).hexdigest()}"
        lock = get_lock_manager().create_lock(lock_key, ttl_seconds=3600)
        acquired = lock.acquire()
        if not acquired:
            log.warn(f"[Rmt]源目录正在转移中：{s_path}")
            return

        try:
            if t_path and not os.path.exists(t_path):
                log.warn(f"[Rmt]目的目录不存在：{t_path}")
                return
            log.info(f"[Rmt]转移模式为：{operation}")
            log.info(f"[Rmt]正在转移以下目录中的全量文件：{s_path}")
            paths = [
                path
                for path in PathUtils.get_dir_level1_medias(s_path, RMT_MEDIAEXT)
                if not PathUtils.is_invalid_path(path)
            ]

            def _transfer_one(path: str) -> None:
                ret, ret_msg = self.transfer_media(
                    in_from=SyncType.MAN, in_path=path, target_dir=t_path, operation=operation
                )
                if not ret:
                    log.error(f"[Rmt]{path} 处理失败：{ret_msg}")

            self._run_parallel(paths, _transfer_one)
        finally:
            lock.release()

    def get_sync_backend_by_dest(self, dest: str) -> str:
        """根据目的目录查找对应同步配置的目标后端."""
        if not dest:
            return "local"
        try:
            for entity in self._sync_repo.get_all():
                if str(entity.dest or "") == dest:
                    return str(entity.dst_backend or "local") or "local"
        except ServiceError, RepositoryError, DomainError:
            raise
        except Exception:
            log.error("[Rmt]获取同步配置失败，无法根据目的目录识别目标后端，默认使用 local")
        return "local"
