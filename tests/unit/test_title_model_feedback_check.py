"""标题模型反馈样本检查脚本测试."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.check_title_model_feedback import DEFAULT_PATH, inspect_file, validate_record


def _record(**overrides):
    data = {
        "id": "sample-1",
        "raw_title": "Show.S01E01.mkv",
        "source": "identify",
        "reasons": ["low_confidence"],
        "model_version": "v10",
        "parser_version": "v6.0.2",
        "model_result": {"parser": {"model_version": "v10"}},
        "regex_result": {"org_string": "Show.S01E01.mkv"},
        "final_result": {"org_string": "Show.S01E01.mkv"},
        "reviewed": False,
    }
    data.update(overrides)
    return data


def test_default_path_uses_dedicated_directory():
    assert DEFAULT_PATH == Path("data/title_model_feedback/samples.jsonl")


def test_inspect_file_reports_valid_samples(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_record(), ensure_ascii=False) + "\n", encoding="utf-8")

    summary = inspect_file(path)

    assert summary["exists"] is True
    assert summary["total"] == 1
    assert summary["valid"] == 1
    assert summary["invalid"] == 0
    assert summary["reasons"] == {"low_confidence": 1}
    assert summary["sources"] == {"identify": 1}


def test_validate_record_rejects_path_leak_and_missing_reasons():
    record = _record(
        raw_title="/private/downloads/Show.S01E01.mkv",
        reasons=[],
        regex_result={"org_string": "/private/downloads/Show.S01E01.mkv"},
    )

    issues = validate_record(record, 3)

    assert any("raw_title contains path separator" in issue for issue in issues)
    assert any("reasons must be a non-empty list" in issue for issue in issues)
    assert any("regex_result.org_string contains path separator" in issue for issue in issues)


def test_inspect_file_counts_malformed_and_invalid_records(tmp_path):
    path = tmp_path / "title_model_feedback" / "samples.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "{not-json",
        json.dumps(_record(raw_title="/private/path.mkv"), ensure_ascii=False),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = inspect_file(path)

    assert summary["total"] == 2
    assert summary["malformed_lines"] == 1
    assert summary["invalid"] == 1
    assert summary["valid"] == 0
