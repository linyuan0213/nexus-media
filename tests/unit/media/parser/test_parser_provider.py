"""统一标题解析器 Provider 测试."""

from __future__ import annotations

from typing import Any

from app.domain.media_types import ProviderMediaType
from app.media.parser.provider import MediaTitleParserProvider


class _FakeRunner:
    def __init__(self, result: dict[str, Any] | None = None, *, available: bool = True) -> None:
        self.result = result
        self._available = available
        self.parse_calls = 0
        self.batch_calls = 0
        self.stop_calls = 0

    @property
    def available(self) -> bool:
        return self._available

    def parse(self, title: str) -> dict[str, Any] | None:
        self.parse_calls += 1
        return self.result

    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]:
        self.batch_calls += 1
        return [self.result for _ in titles]

    def stop(self) -> None:
        self.stop_calls += 1


def _model_result() -> dict[str, Any]:
    return {
        "title_variants": [{"text": "显式模型标题", "language": "zh-Hans"}],
        "episode_ranges": [{"start": 3, "end": 3}],
        "media_type_hint": "tv",
        "field_meta": {
            "title": {"source": "model", "confidence": 0.9},
            "episode": {"source": "model", "confidence": 0.9},
        },
    }


def test_provider_caches_rule_and_model_parsers():
    enabled = True
    runner = _FakeRunner(_model_result())
    provider = MediaTitleParserProvider(
        runner_factory=lambda: runner,
        model_enabled_getter=lambda: enabled,
    )

    rule_parser = provider.get(use_title_model=False)
    model_parser = provider.get()

    assert provider.get(use_title_model=False) is rule_parser
    assert provider.get() is model_parser
    assert not rule_parser.title_model_available
    assert model_parser.title_model_available
    assert model_parser.parse("Show.S01E03.1080p") is not None
    assert runner.parse_calls == 1

    enabled = False
    assert provider.get() is rule_parser


def test_provider_falls_back_to_rules_when_model_unavailable():
    runner = _FakeRunner(_model_result(), available=False)
    provider = MediaTitleParserProvider(
        runner_factory=lambda: runner,
        model_enabled_getter=lambda: True,
    )

    parser = provider.get(use_title_model=True)

    assert not parser.title_model_available
    parsed = parser.parse("Show.S01E03.1080p")
    assert parsed is not None
    assert parsed.type == ProviderMediaType.SERIES
    assert runner.parse_calls == 0


def test_provider_separates_plugin_profile_modes():
    runner = _FakeRunner(_model_result())
    provider = MediaTitleParserProvider(
        runner_factory=lambda: runner,
        model_enabled_getter=lambda: True,
    )

    with_profiles = provider.get(use_title_model=True, use_plugin_profiles=True)
    without_profiles = provider.get(use_title_model=True, use_plugin_profiles=False)

    assert with_profiles is not without_profiles
    assert with_profiles.title_model_available
    assert without_profiles.title_model_available
