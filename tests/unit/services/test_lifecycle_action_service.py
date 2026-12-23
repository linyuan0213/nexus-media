"""生命周期人工动作服务测试。"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.domain.lifecycle import LifecycleStage, LifecycleStatus
from app.services.lifecycle_action_service import LifecycleActionError, LifecycleActionService
from app.utils.json_utils import JsonUtils


def _event(event_type: str, payload: dict):
    return SimpleNamespace(
        EVENT_TYPE=event_type,
        as_dict=lambda: {"PAYLOAD": JsonUtils.dumps(payload)},
    )


def _state(stage: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(STAGE=stage, STATUS=status)


def test_rescrape_uses_transfer_ledger_media_target():
    repo = MagicMock()
    repo.get_current.return_value = _state(LifecycleStage.IN_LIBRARY.value, LifecycleStatus.SUCCEEDED.value)
    repo.latest_media_file.return_value = ("/media/Show/S01E02.mkv", "2")
    media_file_service = MagicMock()
    media_file_service.scrap_media_path.return_value = "刮削任务已提交，正在后台运行。"

    result = LifecycleActionService(repo=repo, media_file_service=media_file_service).rescrape(
        "identity-1", season=1, episode=2
    )

    repo.latest_media_file.assert_called_once_with("identity-1", season=1, episode=2)
    media_file_service.scrap_media_path.assert_called_once_with(
        path="/media/Show/S01E02.mkv",
        backend_id="2",
    )
    assert result["action"] == "rescrape"


def test_rescrape_falls_back_to_lifecycle_event_path():
    repo = MagicMock()
    repo.get_current.return_value = _state(LifecycleStage.SCRAPED.value, LifecycleStatus.SUCCEEDED.value)
    repo.latest_media_file.return_value = None
    repo.list_events.return_value = [
        _event(
            "reconcile.scrape.completed",
            {"source": "NFO", "path": "/media/Show", "backend_id": "3"},
        )
    ]
    media_file_service = MagicMock()
    media_file_service.scrap_media_path.return_value = "刮削任务已提交，正在后台运行。"

    LifecycleActionService(repo=repo, media_file_service=media_file_service).rescrape("identity-2")

    media_file_service.scrap_media_path.assert_called_once_with(path="/media/Show", backend_id="3")


def test_rescrape_falls_back_to_scrape_queue_task_payload():
    repo = MagicMock()
    repo.get_current.return_value = _state(LifecycleStage.SCRAPED.value, LifecycleStatus.SUCCEEDED.value)
    repo.latest_media_file.return_value = None
    repo.list_events.return_value = [
        _event("scrape.completed", {"queue": "scrape:file", "task_id": "task-1"}),
    ]
    task = SimpleNamespace(
        payload={
            "dir_path": "/media/Show",
            "file_name": "S01E02",
            "file_ext": ".mkv",
            "backend_id": "local",
        }
    )
    queue = MagicMock()
    queue.get.return_value = task
    media_file_service = MagicMock()
    media_file_service.scrap_media_path.return_value = "刮削任务已提交，正在后台运行。"

    with patch("app.services.lifecycle_action_service.create_task_queue", return_value=queue):
        LifecycleActionService(repo=repo, media_file_service=media_file_service).rescrape("identity-3")

    queue.get.assert_called_once_with("task-1")
    queue.close.assert_called_once()
    media_file_service.scrap_media_path.assert_called_once_with(
        path="/media/Show/S01E02.mkv",
        backend_id="local",
    )


def test_rescrape_rejects_unsupported_stage():
    repo = MagicMock()
    repo.get_current.return_value = _state(LifecycleStage.DOWNLOADING.value, LifecycleStatus.RUNNING.value)

    with pytest.raises(LifecycleActionError, match="不支持重新刮削"):
        LifecycleActionService(repo=repo, media_file_service=MagicMock()).rescrape("identity-4")


def test_rescrape_requires_resolvable_media_path():
    repo = MagicMock()
    repo.get_current.return_value = _state(LifecycleStage.IN_LIBRARY.value, LifecycleStatus.SUCCEEDED.value)
    repo.latest_media_file.return_value = None
    repo.list_events.return_value = []

    with pytest.raises(LifecycleActionError, match="未找到"):
        LifecycleActionService(repo=repo, media_file_service=MagicMock()).rescrape("identity-5")
