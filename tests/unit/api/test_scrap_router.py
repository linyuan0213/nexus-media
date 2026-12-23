"""手动刮削与生命周期重新刮削 API 测试。"""

from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from api.routers import lifecycle as lifecycle_router
from api.routers.media import MediaPathScrapRequest, media_path_scrap
from app.services.lifecycle_action_service import LifecycleActionError


def test_media_scrap_router_accepts_batch_paths():
    svc = MagicMock()
    svc.scrap_media_paths.return_value = "已提交 2 个刮削任务，正在后台运行。"

    response = media_path_scrap(
        MediaPathScrapRequest(paths=["/media/A.mkv", "/media/B.mkv"]),
        current_user=MagicMock(),
        svc=svc,
    )

    svc.scrap_media_paths.assert_called_once_with(
        paths=["/media/A.mkv", "/media/B.mkv"],
        backend_id="local",
    )
    assert response["code"] == 0


def test_media_scrap_router_keeps_single_path_compatibility():
    svc = MagicMock()
    svc.scrap_media_path.return_value = "刮削任务已提交，正在后台运行。"

    media_path_scrap(
        MediaPathScrapRequest(path="/media/A.mkv"),
        current_user=MagicMock(),
        svc=svc,
    )

    svc.scrap_media_path.assert_called_once_with(path="/media/A.mkv", backend_id="local")


def test_rescrape_lifecycle_route_uses_media_file_service():
    media_file_svc = MagicMock()
    with patch("api.routers.lifecycle.LifecycleActionService") as action_cls:
        action_cls.return_value.rescrape.return_value = {"action": "rescrape", "message": "已提交"}
        response = lifecycle_router.rescrape_lifecycle(
            "identity-1",
            season=1,
            episode=2,
            media_file_svc=media_file_svc,
            _current_user=MagicMock(),
        )

    action_cls.assert_called_once_with(media_file_service=media_file_svc)
    action_cls.return_value.rescrape.assert_called_once_with("identity-1", 1, 2)
    assert response["data"]["action"] == "rescrape"


def test_rescrape_lifecycle_route_returns_400_for_action_error():
    with patch("api.routers.lifecycle.LifecycleActionService") as action_cls:
        action_cls.return_value.rescrape.side_effect = LifecycleActionError("当前状态不支持重新刮削")
        with pytest.raises(HTTPException) as exc:
            lifecycle_router.rescrape_lifecycle(
                "identity-1",
                media_file_svc=MagicMock(),
                _current_user=MagicMock(),
            )

    assert exc.value.status_code == 400
    assert exc.value.detail == "当前状态不支持重新刮削"
