"""本地标题模型客户端与规则融合解析器测试."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

from app.domain.media_types import ProviderMediaType
from app.media.metadata.parsing import ParserChain
from app.media.metadata.registry import MetadataRegistry
from app.media.parser._metainfo import meta_info
from app.media.parser.base import ParserResult
from app.media.parser.provider import MediaTitleParserProvider
from app.media.parser.unified import UnifiedParser
from app.media.title_model_feedback import TitleModelFeedbackCollector
from title_model_runner.runner import OnnxTitleModelRunner, TitleModelRunner

SAMPLE = "[LoliHouse] 青之箱 第二季 / アオのハコ Season 2 / Ao no Hako - 07 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"


def _read_records(path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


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
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(_model_result())))
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn == "青之箱"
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


def test_unified_parser_without_model_reports_no_diagnostics():
    parser = UnifiedParser()
    assert parser.title_model_available is False

    parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert parsed is not None
    assert diagnostics is None


def test_episode_range_sets_end_episode():
    data = _model_result()
    data["episode_ranges"] = [{"start": 1, "end": 12}]
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.episode == 1
    assert parsed.end_episode == 12


def test_fallback_to_rules_when_model_returns_none():
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(None)))
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn or parsed.title_en
    assert parsed.episode == 7


def test_merge_fills_missing_title_language_from_rules():
    data = _model_result()
    data["title_variants"] = [
        {"text": "青之箱 第二季", "language": "zh-Hans"},
        {"text": "アオのハコ Season 2", "language": "ja"},
    ]
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.title_cn == "青之箱"
    assert parsed.title_en is not None
    assert parsed.title_en.lower() == "ao no hako"


def test_low_confidence_model_episode_keeps_rule_episode():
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
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))
    parsed = parser.parse("[SubsPlease] One Piece - 1123 (1080p) [ABCDEF12].mkv")
    assert parsed is not None
    assert parsed.episode == 1123


def test_high_confidence_model_episode_overrides_rule_episode():
    data = _model_result()
    data["episode_ranges"] = [{"start": 8, "end": 8}]
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))
    parsed = parser.parse("[LoliHouse] 青之箱 第二季 - 07 [1080p]")
    assert parsed is not None
    assert parsed.episode == 8


class _PluginProfile:
    priority = 100

    def extract(self, title: str, subtitle: str = "") -> ParserResult:
        return ParserResult(title_en="PLUGIN_TITLE", episode=99)


def test_parser_profile_short_circuits_before_title_model():
    registry = MetadataRegistry()
    registry.register_profile("parser", "test-strict-profile", _PluginProfile())
    worker = _FakeWorker(_model_result())
    parser = UnifiedParser(
        parser_chain=ParserChain(registry=registry),
        title_model_runner=cast(TitleModelRunner, worker),
    )

    parsed = parser.parse(SAMPLE)

    assert parsed is not None
    assert parsed.title_en == "PLUGIN_TITLE"
    assert parsed.episode == 99
    assert worker.calls == []


def test_model_fields_override_rule_fields():
    data = _model_result()
    data["resolution"] = "2160p"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse(SAMPLE)

    assert parsed is not None
    assert parsed.resource_pix == "2160p"


def test_explicit_episode_and_anime_type_are_protected_from_model_conflict():
    data = _model_result()
    data["title_variants"] = [{"text": "One Piece 海賊王", "language": "zh-Hans"}]
    data["episode_ranges"] = [{"start": 11, "end": 11}]
    data["media_type_hint"] = "tv"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("[Skymoon-Raws][One Piece 海賊王][1158][ViuTV][WEB-RIP][CHT][SRT][1080p][MKV]")

    assert parsed is not None
    assert parsed.episode == 1158
    assert parsed.type == ProviderMediaType.ANIME


def test_model_truncated_title_falls_back_to_rule_title():
    data = _model_result()
    data["title_variants"] = [{"text": "Breaking", "language": None}]
    data["episode_ranges"] = [{"start": 5, "end": 5}]
    data["media_type_hint"] = "tv"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("Breaking.Bad.S01E05.1080p.BluRay.x264.DTS")

    assert parsed is not None
    assert parsed.title_en == "Breaking Bad"


def test_model_title_with_latin_transliteration_falls_back_to_clean_chinese_title():
    data = _model_result()
    data["title_variants"] = [
        {"text": "美顺与长生 Mei Shun Yu Chang Sheng", "language": "zh-Hans"},
        {"text": "Mei Shun Yu Chang Sheng", "language": None},
    ]
    data["year"] = 2026
    data["seasons"] = [1]
    data["episode_ranges"] = [{"start": 10, "end": 10}]
    data["media_type_hint"] = "tv"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("美顺与长生.Mei.Shun.Yu.Chang.Sheng.S01E10.2026.1080p.MGTV.WEB-DL.H.264.AAC.2.0-LongWeb.mkv")

    assert parsed is not None
    assert parsed.title_cn == "美顺与长生"
    assert parsed.episode == 10


def test_model_keeps_clean_title_when_rule_extra_is_edition_noise():
    data = _model_result()
    data["title_variants"] = [{"text": "Pieces", "language": None}]
    data["year"] = 1982
    data["seasons"] = []
    data["episode_ranges"] = []
    data["media_type_hint"] = "movie"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("Pieces.1982.2in1.1080p.GER.Blu-ray.AVC.DTS-HD.MA.2.0-OLDHAM")

    assert parsed is not None
    assert parsed.title_en == "Pieces"


def test_model_title_strips_english_season_marker():
    data = _model_result()
    data["title_variants"] = [{"text": "Show Name Season 2", "language": None}]
    data["seasons"] = []
    data["episode_ranges"] = []
    data["year"] = None
    data["media_type_hint"] = "tv"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("Show Name Season 2 Episode 3 1080p WEB-DL")

    assert parsed is not None
    assert parsed.title_en == "Show Name"
    assert parsed.season == 2
    assert parsed.episode == 3


def test_model_title_strips_unicode_roman_season_marker():
    data = _model_result()
    data["title_variants"] = [{"text": "Mushoku Tensei Ⅲ Isekai Ittara Honki Dasu", "language": None}]
    data["seasons"] = []
    data["episode_ranges"] = [{"start": 6, "end": 6}]
    data["year"] = None
    data["media_type_hint"] = "tv"
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed = parser.parse("[Skymoon-Raws] Mushoku Tensei Ⅲ Isekai Ittara Honki Dasu - 06")

    assert parsed is not None
    assert parsed.title_en == "Mushoku Tensei Isekai Ittara Honki Dasu"
    assert parsed.season == 3
    assert parsed.episode == 6


def test_batch_merge():
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(_model_result())))
    results = parser.parse_batch([SAMPLE, SAMPLE])
    assert len(results) == 2
    assert all(item is not None and item.title_cn == "青之箱" for item in results)


class _ShortBatchWorker(_FakeWorker):
    def parse_batch(self, titles: list[str]) -> list[dict[str, Any] | None]:
        self.calls.append(list(titles))
        return [self.result]


class _NoRuleUnifiedParser(UnifiedParser):
    def _parse_rule_pipeline(self, title: str, subtitle: str = ""):
        return None


def test_batch_pads_short_model_results():
    parser = UnifiedParser(
        title_model_runner=cast(TitleModelRunner, _ShortBatchWorker(_model_result())),
    )
    results = parser.parse_batch([SAMPLE, SAMPLE])
    assert len(results) == 2
    assert results[0] is not None and results[0].title_cn == "青之箱"
    assert results[1] is not None


def test_unavailable_worker_returns_rule_result():
    parser = UnifiedParser(
        title_model_runner=cast(TitleModelRunner, _FakeWorker(_model_result(), available=False)),
    )
    parsed = parser.parse(SAMPLE)
    assert parsed is not None
    assert parsed.episode == 7


def test_no_title_from_both_parsers_returns_none():
    data = {"title_variants": [], "year": None, "seasons": [], "episode_ranges": []}
    parser = _NoRuleUnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))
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
    parser = UnifiedParser(
        title_model_runner=cast(TitleModelRunner, _FakeWorker(data)),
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
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert parsed is not None
    assert diagnostics is not None
    assert "low_confidence" in diagnostics["reasons"]
    assert "model_regex_conflict" in diagnostics["reasons"]


def test_parse_with_diagnostics_reports_model_empty():
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(None)))

    parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert parsed is not None
    assert diagnostics is not None
    assert diagnostics["reasons"] == ["model_empty"]


def test_parse_with_diagnostics_reports_no_title():
    data = {"title_variants": [], "year": None, "seasons": [], "episode_ranges": []}
    parser = _NoRuleUnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    parsed, diagnostics = parser.parse_with_diagnostics("not a real title")

    assert parsed is None
    assert diagnostics is not None
    assert "model_missing_title" in diagnostics["reasons"]
    assert "no_title" in diagnostics["reasons"]


def test_parse_with_diagnostics_reports_model_fallback():
    data = _model_result()
    data["parser"] = {"fallback_used": True, "model_version": "test-model"}
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(data)))

    _parsed, diagnostics = parser.parse_with_diagnostics(SAMPLE)

    assert diagnostics is not None
    assert "fallback_used" in diagnostics["reasons"]


def test_meta_info_uses_configured_title_model(monkeypatch):
    provider = MediaTitleParserProvider(
        runner_factory=lambda: cast(TitleModelRunner, _FakeWorker(_model_result())),
        model_enabled_getter=lambda: True,
    )
    monkeypatch.setattr("app.media.parser._metainfo.get_parser_provider", lambda: provider)

    info = meta_info(SAMPLE)

    assert info.cn_name == "青之箱"
    assert info.en_name == "Ao no Hako"
    assert info.begin_season == 2
    assert info.begin_episode == 7


def test_meta_info_records_indexer_feedback(monkeypatch, tmp_path):

    data = _model_result()
    data["title_variants"] = [{"text": "错误标题", "language": "zh-Hans"}]
    data["episode_ranges"] = [{"start": 8, "end": 8}]
    data["field_meta"] = {
        "title": {"source": "model", "confidence": 0.4},
        "episode": {"source": "model", "confidence": 0.4},
    }
    provider = MediaTitleParserProvider(
        runner_factory=lambda: cast(TitleModelRunner, _FakeWorker(data)),
        model_enabled_getter=lambda: True,
    )
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path))
    monkeypatch.setattr("app.media.parser._metainfo.get_parser_provider", lambda: provider)
    monkeypatch.setattr("app.media.parser._metainfo.get_title_model_feedback_collector", lambda: collector)
    monkeypatch.setattr(
        "app.media.parser._metainfo.settings",
        SimpleNamespace(get=lambda key: {"media": {"title_model_feedback_enabled": True}} if key == "media" else {}),
    )

    info = meta_info(SAMPLE, feedback_source="indexer_result_filter")

    assert info.cn_name == "错误标题"
    records = _read_records(path)
    assert len(records) == 1
    assert records[0]["source"] == "indexer_result_filter"
    assert "low_confidence" in records[0]["reasons"]


def test_parse_batch_with_diagnostics_preserves_results():
    parser = UnifiedParser(title_model_runner=cast(TitleModelRunner, _FakeWorker(_model_result())))

    results = parser.parse_batch_with_diagnostics([SAMPLE, SAMPLE])

    assert len(results) == 2
    assert all(parsed is not None and diagnostics is not None for parsed, diagnostics in results)
