"""标题模型反馈样本收集器与 MediaService 接入测试."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock

from app.media.parser.base import ParserResult
from app.media.parser.regex import RegexParser
from app.media.parser.title_model import TitleModelParser
from app.media.service import MediaService
from app.media.title_model_feedback import TitleModelFeedbackCollector
from title_model_runner.runner import TitleModelRunner

SAMPLE = "[LoliHouse] 青之箱 第二季 / アオのハコ Season 2 / Ao no Hako - 07 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕]"


def _read_records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_record_sanitizes_title_and_serializes_results(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path), max_bytes=1024 * 1024, sample_every=100)
    model_result = {
        "title_variants": [{"text": "青之箱", "language": "zh-Hans"}],
        "field_meta": {"title": {"source": "model", "confidence": 0.5}},
        "parser": {"model_version": "nexus-title-model-v10"},
        "raw_title": "/private/path/Show.S01E01.mkv",
    }
    regex_result = ParserResult(title_cn="旧标题", org_string="/private/path/Show.S01E01.mkv")
    final_result = ParserResult(title_cn="青之箱", org_string="/private/path/Show.S01E01.mkv")

    assert collector.record(
        source="identify",
        raw_title="/private/path/Show.S01E01.mkv",
        reasons=["low_confidence"],
        model_result=model_result,
        regex_result=regex_result,
        final_result=final_result,
    )

    records = _read_records(path)
    assert len(records) == 1
    record = records[0]
    assert record["raw_title"] == "Show.S01E01.mkv"
    assert record["source"] == "identify"
    assert record["model_version"] == "nexus-title-model-v10"
    assert record["parser_version"]
    assert record["reasons"] == ["low_confidence"]
    assert record["reviewed"] is False
    assert record["regex_result"]["org_string"] == "Show.S01E01.mkv"
    assert record["final_result"]["org_string"] == "Show.S01E01.mkv"
    assert "raw_title" not in record["model_result"]


def test_record_deduplicates_same_reason_and_keeps_different_reason(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path), max_bytes=1024 * 1024, sample_every=100)
    model_result = {"parser": {"model_version": "v10"}}

    assert collector.record(
        source="identify",
        raw_title="Show.S01E01.mkv",
        reasons=["low_confidence"],
        model_result=model_result,
    )
    assert not collector.record(
        source="identify_files",
        raw_title="Show.S01E01.mkv",
        reasons=["low_confidence"],
        model_result=model_result,
    )
    assert collector.record(
        source="identify",
        raw_title="Show.S01E01.mkv",
        reasons=["model_regex_conflict"],
        model_result=model_result,
    )

    assert len(_read_records(path)) == 2


def test_rotation_when_file_exceeds_limit(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path), max_bytes=120, sample_every=100)

    assert collector.record(source="identify", raw_title="Show.S01E01.mkv", reasons=["low_confidence"])
    assert collector.record(source="identify", raw_title="Show.S01E02.mkv", reasons=["low_confidence"])

    assert path.exists()
    assert (tmp_path / "title_model_feedback" / "samples.jsonl.1").exists()
    assert len(_read_records(path)) == 1


def test_manual_correction_is_kept_as_reviewed_sample(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path), max_bytes=1024 * 1024, sample_every=100)
    original = ParserResult(title_cn="旧标题", org_string="/private/Show.S01E01.mkv")
    corrected = ParserResult(title_cn="正确标题", org_string="/private/Show.S01E01.mkv")

    assert collector.record_manual_correction(
        raw_title="/private/Show.S01E01.mkv",
        corrected_result=corrected,
        original_result=original,
        model_result={"parser": {"model_version": "v10"}},
    )

    record = _read_records(path)[0]
    assert record["reasons"] == ["manual_correction"]
    assert record["reviewed"] is True
    assert record["regex_result"]["title_cn"] == "旧标题"
    assert record["final_result"]["title_cn"] == "正确标题"


def test_normal_sample_is_sampled(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    collector = TitleModelFeedbackCollector(str(path), sample_every=1)

    assert collector.record(source="identify", raw_title="Normal.Show.S01E01.mkv", reasons=[])

    record = _read_records(path)[0]
    assert record["reasons"] == ["random_sample"]


def test_default_path_uses_dedicated_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.media.title_model_feedback.settings",
        SimpleNamespace(data_path=str(tmp_path)),
    )
    collector = TitleModelFeedbackCollector(sample_every=100)

    assert collector.record(source="identify", raw_title="Show.S01E01.mkv", reasons=["low_confidence"])

    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    assert path.exists()
    assert len(_read_records(path)) == 1


def test_media_service_records_diagnostics_and_respects_switch(monkeypatch):
    worker = MagicMock()
    worker.available = True
    worker.parse.return_value = {
        "title_variants": [{"text": "错误标题", "language": "zh-Hans"}],
        "episode_ranges": [{"start": 7, "end": 7}],
        "field_meta": {
            "title": {"source": "model", "confidence": 0.4},
            "episode": {"source": "model", "confidence": 0.4},
        },
        "parser": {"model_version": "test-model"},
    }
    svc = MediaService.__new__(MediaService)
    svc._parser = TitleModelParser(runner=cast(TitleModelRunner, worker), regex_parser=RegexParser())
    collector = MagicMock()
    collector.record.return_value = True
    media_cfg = {"title_model_feedback_enabled": True}
    monkeypatch.setattr(
        "app.media.service.settings",
        SimpleNamespace(get=lambda key: {"media": media_cfg}.get(key, {})),
    )
    monkeypatch.setattr("app.media.service.get_title_model_feedback_collector", lambda: collector)

    parsed = svc._parse_with_feedback(SAMPLE, source="identify")

    assert parsed is not None
    collector.record.assert_called_once()
    kwargs = collector.record.call_args.kwargs
    assert kwargs["source"] == "identify"
    assert kwargs["raw_title"] == SAMPLE
    assert "low_confidence" in kwargs["reasons"]
    assert "model_regex_conflict" in kwargs["reasons"]
    assert kwargs["model_result"]["parser"]["model_version"] == "test-model"

    collector.reset_mock()
    media_cfg["title_model_feedback_enabled"] = False
    svc._parse_with_feedback(SAMPLE, source="identify")
    collector.record.assert_not_called()


def test_media_service_records_batch_diagnostics(monkeypatch):
    worker = MagicMock()
    worker.available = True
    worker.parse_batch.return_value = [
        {
            "title_variants": [{"text": "错误标题", "language": "zh-Hans"}],
            "field_meta": {"title": {"source": "model", "confidence": 0.4}},
            "parser": {"model_version": "test-model"},
        }
    ]
    svc = MediaService.__new__(MediaService)
    svc._parser = TitleModelParser(runner=cast(TitleModelRunner, worker), regex_parser=RegexParser())
    collector = MagicMock()
    collector.record.return_value = True
    monkeypatch.setattr(
        "app.media.service.settings",
        SimpleNamespace(get=lambda key: {"media": {"title_model_feedback_enabled": True}}.get(key, {})),
    )
    monkeypatch.setattr("app.media.service.get_title_model_feedback_collector", lambda: collector)

    results = svc._parse_batch_with_feedback([SAMPLE], source="identify_batch")

    assert len(results) == 1
    collector.record.assert_called_once()
    assert collector.record.call_args.kwargs["source"] == "identify_batch"
