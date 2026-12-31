"""标题模型开关热重载测试."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

from app.di.context import AppContext
from app.media import service as media_service_module
from app.media.lookup.tmdb_lookup import TmdbLookup
from app.media.parser.regex import RegexParser
from app.media.parser.title_model import TitleModelParser
from app.media.service import MediaService
from app.services import config_reloader as module
from app.services.config_reloader import ConfigReloader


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
    monkeypatch.setattr(
        media_service_module,
        "OnnxTitleModelRunner",
        lambda: SimpleNamespace(available=True),
    )

    svc = MediaService(tmdb_lookup=cast(TmdbLookup, object()), llm_parser=RegexParser())
    assert isinstance(svc._parser, TitleModelParser)

    settings.title_model_enabled = False
    svc.reload_parser()
    assert isinstance(svc._parser, RegexParser)

    settings.title_model_enabled = True
    svc.reload_parser()
    assert isinstance(svc._parser, TitleModelParser)
