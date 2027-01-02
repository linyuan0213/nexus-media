"""标题模型开关热重载测试."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

from app.di.context import AppContext
from app.media import service as media_service_module
from app.media.lookup.tmdb_lookup import TmdbLookup
from app.media.parser.provider import MediaTitleParserProvider
from app.media.parser.unified import UnifiedParser
from app.media.service import MediaService
from app.services import config_reloader as module
from app.services.config_reloader import ConfigReloader
from title_model_runner.runner import TitleModelRunner


class _Settings:
    def __init__(self, media: dict):
        self.media = media

    def get(self, node=None):
        if node == "media":
            return self.media
        return {}


def test_title_model_toggle_reloads_media_parser():
    media_cfg = {"title_model_enabled": True}
    with patch.object(module, "settings", _Settings(media_cfg)):
        ctx = SimpleNamespace(
            media_service=MagicMock(),
            knowledge_ingestor=None,
            conversation_store=None,
        )
        reloader = ConfigReloader(cast("AppContext", ctx))
        media_cfg["title_model_enabled"] = False
        reloader._reload_media_parser()

    ctx.media_service.reload_parser.assert_called_once()
    assert reloader._media_parser_snapshot is False


def test_unchanged_title_model_toggle_does_not_reload_media_parser():
    media_cfg = {"title_model_enabled": True}
    with patch.object(module, "settings", _Settings(media_cfg)):
        ctx = SimpleNamespace(
            media_service=MagicMock(),
            knowledge_ingestor=None,
            conversation_store=None,
        )
        reloader = ConfigReloader(cast("AppContext", ctx))
        reloader._reload_media_parser()

    ctx.media_service.reload_parser.assert_not_called()


class _MediaServiceSettings:
    def __init__(self, enabled: bool):
        self.title_model_enabled = enabled

    def get(self, node=None):
        if node == "media":
            return {"title_model_enabled": self.title_model_enabled}
        if node in ("app", "agent", "laboratory"):
            return {}
        return {}


def test_media_service_reload_parser_toggles_title_model(monkeypatch):
    settings = _MediaServiceSettings(True)
    monkeypatch.setattr(media_service_module, "settings", settings)
    runner = cast(TitleModelRunner, SimpleNamespace(available=True))
    provider = MediaTitleParserProvider(
        runner_factory=lambda: runner,
        model_enabled_getter=lambda: settings.title_model_enabled,
    )
    monkeypatch.setattr(media_service_module, "get_parser_provider", lambda: provider)

    svc = MediaService(tmdb_lookup=cast(TmdbLookup, object()))
    assert isinstance(svc._parser, UnifiedParser)
    assert svc._parser.title_model_available

    settings.title_model_enabled = False
    svc.reload_parser()
    assert isinstance(svc._parser, UnifiedParser)
    assert not svc._parser.title_model_available

    settings.title_model_enabled = True
    svc.reload_parser()
    assert isinstance(svc._parser, UnifiedParser)
    assert svc._parser.title_model_available
