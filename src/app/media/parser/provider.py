"""统一标题解析器提供者 — 配置、缓存和模型 runner 生命周期管理."""

from __future__ import annotations

import threading
from collections.abc import Callable

from app.core.settings import settings
from app.media.metadata.parsing import ParserChain
from app.media.metadata.registry import MetadataRegistry
from app.media.parser.unified import UnifiedParser
from title_model_runner.runner import OnnxTitleModelRunner, TitleModelRunner


def _title_model_enabled() -> bool:
    media_cfg = settings.get("media") or {}
    return bool(media_cfg.get("title_model_enabled", True))


class MediaTitleParserProvider:
    """按配置提供缓存的 UnifiedParser，并复用同一个标题模型 runner."""

    def __init__(
        self,
        *,
        runner_factory: Callable[[], TitleModelRunner] | None = None,
        model_enabled_getter: Callable[[], bool] | None = None,
    ) -> None:
        self._runner_factory = runner_factory or OnnxTitleModelRunner
        self._model_enabled_getter = model_enabled_getter or _title_model_enabled
        self._runner: TitleModelRunner | None = None
        self._parsers: dict[tuple[bool, bool], UnifiedParser] = {}
        self._lock = threading.RLock()

    def _runner_for_model(self) -> TitleModelRunner | None:
        if self._runner is None:
            self._runner = self._runner_factory()
        return self._runner if self._runner.available else None

    def get(
        self,
        *,
        use_title_model: bool | None = None,
        use_plugin_profiles: bool = True,
    ) -> UnifiedParser:
        model_enabled = self._model_enabled_getter() if use_title_model is None else bool(use_title_model)
        with self._lock:
            runner = self._runner_for_model() if model_enabled else None
            model_active = runner is not None
            cache_key = (use_plugin_profiles, model_active)
            parser = self._parsers.get(cache_key)
            if parser is None:
                parser_chain = None if use_plugin_profiles else ParserChain(registry=MetadataRegistry())
                parser = UnifiedParser(
                    parser_chain=parser_chain,
                    title_model_runner=runner if model_active else None,
                )
                self._parsers[cache_key] = parser
            return parser

    def reload(self) -> None:
        with self._lock:
            parsers = list(self._parsers.values())
            self._parsers.clear()
            self._runner = None
        for parser in parsers:
            parser.close()

    def close(self) -> None:
        self.reload()


_provider = MediaTitleParserProvider()


def get_parser_provider() -> MediaTitleParserProvider:
    return _provider
