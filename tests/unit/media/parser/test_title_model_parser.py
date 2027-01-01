"""本地标题模型客户端与规则融合解析器测试."""

from __future__ import annotations

from typing import Any, cast

from app.domain.media_types import ProviderMediaType
from app.media.parser.title_model import TitleModelParser
from title_model_runner.runner import OnnxTitleModelRunner, TitleModelRunner

SAMPLE = "[LoliHouse] 青之箱 第二季 / アオのハコ Season 2 / Ao no Hako - 07 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"


class _FakeWorker:
    def __init__(self, result: dict[str, Any] | None = None, available: bool = True):
        self.result = result
        self._available = available
        self.calls: list[Any] = []

    @property
    def available(self) -> bool:
        return self._available

    def parse(self, title: str) -> dict[str, Any] | None:
        self.calls.append(title)
        return self.result

    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]:
        self.calls.append(list(titles))
        return [self.result for _ in titles]

    def stop(self) -> None:
        return None


def _model_result() -> dict[str, Any]:
    return {
        "title_variants": [
            {"text": "青之箱 第二季", "language": "zh-Hans"},
            {"text": "アオのハコ Season 2", "language": "ja"},
            {"text": "Ao no Hako", "language": None},
        ],
        "year": 2026,
        "seasons": [2],
        "episode_ranges": [{"start": 7, "end": 7}],
        "release_group": "LoliHouse",
        "resolution": "1080p",
        "video_codec": "HEVC",
        "media_type_hint": "tv",
        "field_meta": {
            "title": {"source": "model", "confidence": 0.87},
            "episode": {"source": "model", "confidence": 0.91},
        },
    }


def test_merge_prefers_model_fields_and_keeps_rule_tech():
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(_model_result())), regex_parser=None)
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn == "青之箱 第二季"
    assert parsed.title_en == "Ao no Hako"
    assert parsed.year == "2026"
    assert parsed.season == 2
    assert parsed.episode == 7
    assert parsed.end_episode is None
    assert parsed.resource_team == "LoliHouse"
    assert parsed.resource_pix == "1080p"
    assert parsed.video_encode == "HEVC"
    assert parsed.type == ProviderMediaType.SERIES
    assert parsed.confidence == 0.87
    parser.close()


def test_episode_range_sets_end_episode():
    data = _model_result()
    data["episode_ranges"] = [{"start": 1, "end": 12}]
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.episode == 1
    assert parsed.end_episode == 12


def test_fallback_to_regex_when_model_returns_none():
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(None)), regex_parser=None)
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn or parsed.title_en
    assert parsed.episode == 7


def test_merge_fills_missing_title_language_from_regex():
    data = _model_result()
    data["title_variants"] = [
        {"text": "青之箱 第二季", "language": "zh-Hans"},
        {"text": "アオのハコ Season 2", "language": "ja"},
    ]
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn == "青之箱 第二季"
    assert parsed.title_en is not None
    assert parsed.title_en.lower() == "ao no hako"


def test_low_confidence_model_episode_keeps_regex_episode():
    data = {
        "title_variants": [{"text": "One Piece"}],
        "episode_ranges": [{"start": 11, "end": 11}],
        "release_group": "SubsPlease",
        "field_meta": {
            "title": {"source": "model", "confidence": 0.95},
            "episode": {"source": "model", "confidence": 0.43},
            "release_group": {"source": "model", "confidence": 1.0},
        },
    }
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)
    parsed = parser.parse("[SubsPlease] One Piece - 1123 (1080p) [ABCDEF12].mkv")
    assert parsed is not None
    assert parsed.episode == 1123


def test_high_confidence_model_episode_overrides_regex_episode():
    data = _model_result()
    data["episode_ranges"] = [{"start": 8, "end": 8}]
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)
    parsed = parser.parse("[LoliHouse] 青之箱 第二季 - 07 [1080p]")
    assert parsed is not None
    assert parsed.episode == 8


def test_batch_merge():
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(_model_result())), regex_parser=None)
    results = parser.parse_batch([SAMPLE, SAMPLE])
    assert len(results) == 2
    assert all(item is not None and item.title_cn == "青之箱 第二季" for item in results)


class _ShortBatchWorker(_FakeWorker):
    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]:
        self.calls.append(list(titles))
        return [self.result]


class _NullParser:
    def parse(self, title: str, subtitle: str = ""):
        return None


def test_batch_pads_short_model_results():
    parser = TitleModelParser(
        runner=cast(TitleModelRunner, _ShortBatchWorker(_model_result())),
        regex_parser=None,
    )
    results = parser.parse_batch([SAMPLE, SAMPLE])
    assert len(results) == 2
    assert results[0] is not None and results[0].title_cn == "青之箱 第二季"
    assert results[1] is not None


def test_unavailable_worker_returns_regex_result():
    parser = TitleModelParser(
        runner=cast(TitleModelRunner, _FakeWorker(_model_result(), available=False)),
        regex_parser=None,
    )
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.episode == 7


def test_no_title_from_both_parsers_returns_none():
    data = {"title_variants": [], "year": None, "seasons": [], "episode_ranges": []}
    parser = TitleModelParser(
        runner=cast(TitleModelRunner, _FakeWorker(data)),
        regex_parser=cast(Any, _NullParser()),
    )
    assert parser.parse("not a real title") is None


def test_worker_parse_batch_returns_none_when_model_unavailable():
    worker = OnnxTitleModelRunner(model_dir="/tmp/nonexistent-title-model")
    results = worker.parse_batch([str(i) for i in range(130)])
    assert len(results) == 130
    assert all(item is None for item in results)


def test_worker_stop_releases_model_reference():
    worker = OnnxTitleModelRunner(model_dir="/tmp/nonexistent-title-model")
    worker._parser = object()
    worker.stop()
    assert worker._parser is None


def test_trailing_open_paren_in_model_variant_is_trimmed():
    data = _model_result()
    data["title_variants"] = [{"text": "青之箱 第二季"}, {"text": "Ao no Hako ("}]
    parser = TitleModelParser(
        runner=cast(TitleModelRunner, _FakeWorker(data)),
        regex_parser=None,
    )
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_en == "Ao no Hako"


def test_parse_with_diagnostics_reports_low_confidence_and_conflict():
    data = _model_result()
    data["title_variants"] = [{"text": "错误标题", "language": "zh-Hans"}]
    data["episode_ranges"] = [{"start": 8, "end": 8}]
    data["field_meta"] = {
        "title": {"source": "model", "confidence": 0.4},
        "episode": {"source": "model", "confidence": 0.4},
    }
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)

    parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert parsed is not None
    assert diagnostics is not None
    assert "low_confidence" in diagnostics["reasons"]
    assert "model_regex_conflict" in diagnostics["reasons"]


def test_parse_with_diagnostics_reports_model_empty():
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(None)), regex_parser=None)

    parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert parsed is not None
    assert diagnostics is not None
    assert diagnostics["reasons"] == ["model_empty"]


def test_parse_with_diagnostics_reports_no_title():
    data = {"title_variants": [], "year": None, "seasons": [], "episode_ranges": []}
    parser = TitleModelParser(
        runner=cast(TitleModelRunner, _FakeWorker(data)),
        regex_parser=cast(Any, _NullParser()),
    )

    parsed, diagnostics = parser.parse_with_diagnostics("not a real title")

    assert parsed is None
    assert diagnostics is not None
    assert "model_missing_title" in diagnostics["reasons"]
    assert "no_title" in diagnostics["reasons"]


def test_parse_with_diagnostics_reports_model_fallback():
    data = _model_result()
    data["parser"] = {"fallback_used": True, "model_version": "test-model"}
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(data)), regex_parser=None)

    _parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert diagnostics is not None
    assert "fallback_used" in diagnostics["reasons"]


def test_parse_batch_with_diagnostics_preserves_results():
    parser = TitleModelParser(runner=cast(TitleModelRunner, _FakeWorker(_model_result())), regex_parser=None)

    results = parser.parse_batch_with_diagnostics([SAMPLE, SAMPLE])

    assert len(results) == 2
    assert all(parsed is not None and diagnostics is not None for parsed, diagnostics in results)
