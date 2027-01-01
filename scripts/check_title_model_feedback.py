"""检查标题模型反馈样本质量与隐私脱敏情况."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_PATH = Path("data/title_model_feedback/samples.jsonl")
_REQUIRED_FIELDS = ("raw_title", "source", "reasons", "model_version", "reviewed")
_RESULT_FIELDS = ("regex_result", "final_result")


def _contains_path_separator(value: str) -> bool:
    return "/" in value or "\\" in value


def validate_record(record: dict[str, Any], line_no: int) -> list[str]:
    issues: list[str] = []
    for field in _REQUIRED_FIELDS:
        if field not in record:
            issues.append(f"line {line_no}: missing {field}")
    raw_title = record.get("raw_title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        issues.append(f"line {line_no}: raw_title must be a non-empty string")
    elif _contains_path_separator(raw_title):
        issues.append(f"line {line_no}: raw_title contains path separator")
    reasons = record.get("reasons")
    if not isinstance(reasons, list) or not reasons:
        issues.append(f"line {line_no}: reasons must be a non-empty list")
    elif not all(isinstance(reason, str) and reason for reason in reasons):
        issues.append(f"line {line_no}: reasons must contain non-empty strings")
    if not isinstance(record.get("reviewed"), bool):
        issues.append(f"line {line_no}: reviewed must be a boolean")
    for field in _RESULT_FIELDS:
        value = record.get(field)
        if value is None:
            continue
        if not isinstance(value, dict):
            issues.append(f"line {line_no}: {field} must be an object or null")
            continue
        org_string = value.get("org_string")
        if isinstance(org_string, str) and _contains_path_separator(org_string):
            issues.append(f"line {line_no}: {field}.org_string contains path separator")
    model_result = record.get("model_result")
    if model_result is not None and not isinstance(model_result, dict):
        issues.append(f"line {line_no}: model_result must be an object or null")
    return issues


def inspect_file(path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "total": 0,
        "valid": 0,
        "invalid": 0,
        "malformed_lines": 0,
        "reviewed": 0,
        "reasons": {},
        "sources": {},
        "model_versions": {},
        "duplicate_ids": {},
        "issues": [],
    }
    if not path.exists():
        return summary

    reasons: Counter[str] = Counter()
    sources: Counter[str] = Counter()
    model_versions: Counter[str] = Counter()
    ids: Counter[str] = Counter()
    issues: list[str] = []
    valid = 0
    invalid = 0
    malformed = 0
    reviewed = 0
    total = 0
    with path.open(encoding="utf-8") as file:
        for line_no, line in enumerate(file, 1):
            line = line.strip()
            if not line:
                continue
            total += 1
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                issues.append(f"line {line_no}: invalid JSON")
                continue
            if not isinstance(record, dict):
                invalid += 1
                issues.append(f"line {line_no}: record must be an object")
                continue
            record_issues = validate_record(record, line_no)
            if record_issues:
                invalid += 1
                issues.extend(record_issues)
                continue
            valid += 1
            if record.get("reviewed"):
                reviewed += 1
            reasons.update(str(reason) for reason in record.get("reasons") or [])
            sources[str(record.get("source") or "")] += 1
            model_versions[str(record.get("model_version") or "")] += 1
            record_id = str(record.get("id") or "")
            if record_id:
                ids[record_id] += 1

    summary.update(
        {
            "total": total,
            "valid": valid,
            "invalid": invalid,
            "malformed_lines": malformed,
            "reviewed": reviewed,
            "reasons": dict(reasons.most_common()),
            "sources": dict(sources.most_common()),
            "model_versions": dict(model_versions.most_common()),
            "duplicate_ids": {key: count for key, count in ids.items() if count > 1},
            "issues": issues,
        }
    )
    return summary


def _print_summary(summary: dict[str, Any]) -> None:
    if not summary["exists"]:
        print(f"文件不存在: {summary['path']}")
        return
    print(f"样本文件: {summary['path']}")
    print(
        f"总计={summary['total']} 有效={summary['valid']} 无效={summary['invalid']} "
        f"JSON错误={summary['malformed_lines']} 已审核={summary['reviewed']}"
    )
    print(f"原因: {summary['reasons']}")
    print(f"来源: {summary['sources']}")
    print(f"模型版本: {summary['model_versions']}")
    if summary["duplicate_ids"]:
        print(f"重复 ID: {summary['duplicate_ids']}")
    for issue in summary["issues"][:20]:
        print(f"- {issue}")
    if len(summary["issues"]) > 20:
        print(f"- ... 其余 {len(summary['issues']) - 20} 条")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", default=None, help="反馈 JSONL 文件路径")
    parser.add_argument("--path", dest="path_option", default=None, help="反馈 JSONL 文件路径")
    parser.add_argument("--json", action="store_true", help="输出 JSON 摘要")
    parser.add_argument("--strict", action="store_true", help="存在无效样本或隐私问题时返回非零")
    args = parser.parse_args()
    summary = inspect_file(Path(args.path_option or args.path or DEFAULT_PATH))
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        _print_summary(summary)
    if args.strict and not summary["exists"]:
        return 1
    if args.strict and (summary["invalid"] or summary["malformed_lines"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
