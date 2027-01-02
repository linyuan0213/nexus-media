"""转移领域事件处理器."""

import os
from typing import Any

import log
from app.db.repositories.download_repo_adapter import DownloadHistoryRepositoryAdapter
from app.domain.entities.transfer_task import SourceType, TransferTask
from app.domain.media_types import media_type_registry
from app.downloader.client_factory import DownloadClientFactory
from app.events import Event, on_event
from app.events.bus import EventBus
from app.events.constants import DOWNLOAD_COMPLETED, MEDIA_TRANSFER_FINISHED, SUBTITLE_DOWNLOAD, TRANSFER_FAIL
from app.events.payloads import (
    DownloadCompletedPayload,
    MediaTransferFinishedPayload,
    SubtitleDownloadPayload,
    TransferFailPayload,
)
from app.media.parser import get_parser_provider
from app.services.transfer_pipeline import TransferPipeline


def _history_value(history: Any, *names: str, default: Any = None) -> Any:
    if history is None:
        return default
    for name in names:
        value = getattr(history, name, None)
        if value is not None:
            return value
    return default


def _history_int(history: Any, *names: str) -> int | None:
    value = _history_value(history, *names)
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return int(text) if text.isdigit() else None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


@on_event(MEDIA_TRANSFER_FINISHED)
def handle_media_transfer_finished(event: Event) -> None:
    """媒体转移完成事件处理器"""
    payload = event.payload
    if not isinstance(payload, MediaTransferFinishedPayload):
        payload = MediaTransferFinishedPayload(**payload)
    log.info(f"[Event]媒体转移完成: {payload.dest}")


@on_event(SUBTITLE_DOWNLOAD)
def handle_subtitle_download(event: Event) -> None:
    """字幕下载事件处理器"""
    payload = event.payload
    if not isinstance(payload, SubtitleDownloadPayload):
        payload = SubtitleDownloadPayload(**payload)
    log.info(f"[Event]字幕下载请求: {payload.file}")


@on_event(TRANSFER_FAIL)
def handle_transfer_fail(event: Event) -> None:
    """转移失败事件处理器"""
    payload = event.payload
    if not isinstance(payload, TransferFailPayload):
        payload = TransferFailPayload(**payload)
    log.warn(f"[Event]转移失败: {payload.path} 原因: {payload.reason}")


def handle_download_completed(
    event: Event,
    download_client_factory: DownloadClientFactory | None = None,
    transfer_pipeline: TransferPipeline | None = None,
    download_history_repo: Any = None,
    media_cache: Any = None,
    sync_path_repo: Any = None,
    transfer_queue_service: Any = None,
    metadata_gateway: Any = None,
) -> None:
    """下载完成事件处理器 — 触发文件转移."""
    payload = event.payload
    if not isinstance(payload, DownloadCompletedPayload):
        payload = DownloadCompletedPayload(**payload)
    try:
        client_factory = download_client_factory or DownloadClientFactory()
        downloader_conf = client_factory.get_downloader_conf(payload.downloader_id)
        if not downloader_conf:
            log.warn(f"[Event]下载器配置不存在: {payload.downloader_id}")
            return

        # 从下载历史中读取识别信息，供转移/刮削直接使用。适配器返回领域实体（小写字段），
        # 兼容旧仓储返回的 ORM 对象（大写字段）。
        tmdb_info = None
        media_type = ""
        season = None
        fallback_episode = None
        identity_id = ""
        anchor_provider = ""
        anchor_external_id = ""
        content_profile = ""
        title = ""
        year = ""
        poster = ""
        user_id = None
        history_repo = download_history_repo or DownloadHistoryRepositoryAdapter()
        getter = getattr(history_repo, "get_by_downloader", None)
        if not callable(getter):
            getter = getattr(history_repo, "get_download_history_by_downloader", None)
        history = None
        if callable(getter):
            try:
                history = getter(str(payload.downloader_id), str(payload.task_id))
            except Exception as e:  # noqa: BLE001
                log.warn(f"[Event]读取下载历史失败 {payload.downloader_id}:{payload.task_id}: {e}")

        if history is not None:
            tmdb_id = str(_history_value(history, "tmdb_id", "TMDBID", default="") or "")
            media_type = str(_history_value(history, "media_type", "TYPE", default="") or "")
            content_profile = str(_history_value(history, "content_profile", "CONTENT_PROFILE", default="") or "")
            anchor_provider = str(_history_value(history, "anchor_provider", "ANCHOR_PROVIDER", default="") or "")
            anchor_external_id = str(
                _history_value(history, "anchor_external_id", "ANCHOR_EXTERNAL_ID", default="") or ""
            )
            identity_id = str(_history_value(history, "identity_id", "IDENTITY_ID", default="") or "")
            title = str(_history_value(history, "title", "TITLE", default="") or "")
            year = str(_history_value(history, "year", "YEAR", default="") or "")
            poster = str(_history_value(history, "poster", "POSTER", default="") or "")
            user_id = _history_value(history, "user_id", "USER_ID")
            if anchor_provider.lower() == "tmdb" and anchor_external_id.isdigit():
                tmdb_id = tmdb_id or anchor_external_id
            season = _history_int(history, "season_number", "SEASON_NUMBER")
            fallback_episode = _history_int(history, "episode_number", "EPISODE_NUMBER")
            if season is None or fallback_episode is None:
                season_value = str(_history_value(history, "season_episode", "SE", default="") or "")
                parsed = get_parser_provider().get(use_title_model=False).parse(season_value) if season_value else None
                if parsed:
                    if season is None and parsed.season:
                        season = parsed.season
                    if fallback_episode is None and parsed.episode:
                        fallback_episode = parsed.episode
            if metadata_gateway is not None and tmdb_id:
                try:
                    tmdb_info = metadata_gateway.cached_details("tmdb", tmdb_id, media_type=media_type or None)
                except Exception as e:  # noqa: BLE001
                    log.warn(f"[Event]读取下载历史缓存失败 {tmdb_id}: {e}")

        if season is None and payload.name:
            parsed = get_parser_provider().get(use_title_model=False).parse(str(payload.name))
            if parsed and parsed.season:
                season = parsed.season

        effective_media_type = media_type or ("anime" if content_profile == "anime" else "")

        name = downloader_conf.get("name", "")
        operation = str(downloader_conf.get("rmt_mode") or "")
        target_dir = None
        unknown_dir = None
        # 下载器完成事件也必须遵循同步目录配置，否则会按媒体类型
        # 落入默认媒体库，而不是同步配置指定的目标库。
        if sync_path_repo is not None:
            try:
                path_norm = os.path.normpath(str(payload.path))
                candidates = [
                    cfg
                    for cfg in sync_path_repo.get_all()
                    if getattr(cfg, "enabled", False)
                    and path_norm.startswith(os.path.normpath(str(cfg.source)).rstrip(os.sep) + os.sep)
                ]
                if candidates:
                    cfg = max(candidates, key=lambda c: len(str(c.source)))
                    target_dir = str(cfg.dest or "") or None
                    unknown_dir = str(cfg.unknown or "") or None
                    if cfg.operation:
                        operation = str(cfg.operation)
            except Exception as e:  # noqa: BLE001 - 配置解析失败仍可按默认路径转移
                log.debug(f"[Event]解析同步目录失败: {e}")
        client = client_factory.get_client(payload.downloader_id)

        def _post_process(task: TransferTask, success: bool, msg: str) -> None:
            if not success:
                log.warn(f"[Event]任务 {payload.task_id} 转移失败: {msg}")
                if client:
                    client.set_torrents_status(ids=payload.task_id, tags=payload.tags)
                return
            if operation == "move":
                log.info(f"[Event]移动模式下删除种子: {payload.task_id}")
                if client:
                    client.delete_torrents(delete_file=True, ids=payload.task_id)
            else:
                if client:
                    client.set_torrents_status(ids=payload.task_id, tags=payload.tags)

        if transfer_pipeline is None:
            raise RuntimeError("transfer_pipeline is required")
        if transfer_queue_service is not None:
            profile_value = content_profile or None
            media_ref = media_type_registry.resolve_profile(profile_value) or media_type_registry.resolve(
                effective_media_type, profile_value
            )
            queued = transfer_queue_service.submit(
                {
                    "downloader_id": str(payload.downloader_id),
                    "task_id": str(payload.task_id),
                    "path": payload.path,
                    "name": name,
                    "tags": payload.tags,
                    "operation": operation,
                    "target_dir": target_dir,
                    "unknown_dir": unknown_dir,
                    "provider_data": tmdb_info,
                    "media_type": effective_media_type,
                    "media_type_key": media_ref.key,
                    "media_kind": media_ref.kind.value,
                    "season": season,
                    "episode": fallback_episode or 0,
                    "fallback_episode": fallback_episode,
                    "identity_id": identity_id or None,
                    "anchor_provider": anchor_provider or None,
                    "anchor_external_id": anchor_external_id or None,
                    "source_provider": anchor_provider or None,
                    "content_profile": content_profile or None,
                    "title": title or None,
                    "year": year or None,
                    "poster": poster or None,
                    "user_id": user_id,
                    "run_id": f"identity:{identity_id}" if identity_id else None,
                    "trace_id": f"identity:{identity_id}" if identity_id else None,
                }
            )
            if queued:
                log.info(f"[Event]下载完成转移已入队: {payload.path}")
                return

        task = TransferTask(
            source_type=SourceType.DOWNLOADER,
            source_id=name,
            file_paths=[payload.path],
            operation=operation,
            target_dir=target_dir,
            unknown_dir=unknown_dir,
            provider_data=tmdb_info,
            media_type=effective_media_type,
            season=season,
            fallback_episode=fallback_episode,
            identity_id=identity_id or None,
            anchor_provider=anchor_provider or None,
            anchor_external_id=anchor_external_id or None,
            content_profile=content_profile or None,
            title=title or None,
            year=year or None,
            poster=poster or None,
            post_process=_post_process,
        )
        success, message = transfer_pipeline.process(task)
        if success:
            log.info(f"[Event]下载完成转移成功: {payload.path}")
        else:
            log.warn(f"[Event]下载完成转移失败: {payload.path} — {message}")
    except Exception as e:
        log.error(f"[Event]处理下载完成事件失败: {e!s}")


def register_download_completed_handler(
    event_bus: EventBus,
    transfer_pipeline: TransferPipeline,
    download_client_factory: DownloadClientFactory | None = None,
    download_history_repo: Any = None,
    media_cache: Any = None,
    sync_path_repo: Any = None,
    transfer_queue_service: Any = None,
    metadata_gateway: Any = None,
) -> None:
    """注册下载完成事件处理器，外部显式注入依赖。"""

    def _handler(event: Event) -> None:
        handle_download_completed(
            event,
            download_client_factory=download_client_factory,
            transfer_pipeline=transfer_pipeline,
            download_history_repo=download_history_repo,
            media_cache=media_cache,
            sync_path_repo=sync_path_repo,
            transfer_queue_service=transfer_queue_service,
            metadata_gateway=metadata_gateway,
        )

    event_bus.subscribe(DOWNLOAD_COMPLETED, _handler)
