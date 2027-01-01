"""标题模型反馈样本收集 — 本地 JSONL，供人工审核与离线训练."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime
from typing import Any

import log
from app.core.settings import settings
from version import APP_VERSION

_MAX_BYTES = 10 * 1024 * 1024
_NORMAL_SAMPLE_EVERY = 100
_MODEL_RESULT_KEYS = (
    "title_variants",
    "year",
    "media_type_hint",
    "media_type_evidence",
    "media_subtype",
    "seasons",
    "episode_ranges",
    "resolution",
    "platform",
    "source",
    "video_codec",
    "audio_codec",
    "subtitle_languages",
    "container",
    "release_group",
    "field_meta",
    "parser",
    "warnings",
)


def _safe_title(value: str) -> str:
    """只保留文件名，避免把用户目录结构写入训练样本."""
    text = str(value or "").replace("\\", "/").strip()
    return os.path.basename(text) if text else ""


def _normalize_for_key(value: str) -> str:
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def _serialize_result(result: Any) -> Any:
    if result is None:
        return None
    if hasattr(result, "model_dump"):
        data = result.model_dump(mode="json", exclude_none=True)
    elif isinstance(result, dict):
        data = dict(result)
    else:
        return result
    if isinstance(data, dict) and data.get("org_string"):
        data["org_string"] = _safe_title(str(data["org_string"]))
    return data


def _compact_model_result(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    return {key: data[key] for key in _MODEL_RESULT_KEYS if key in data}


class TitleModelFeedbackCollector:
    """收集低置信度、规则冲突和人工纠正的标题模型样本."""

    def __init__(
        self,
        path: str | None = None,
        *,
        max_bytes: int = _MAX_BYTES,
        sample_every: int = _NORMAL_SAMPLE_EVERY,
    ) -> None:
        self._path = path or os.path.join(settings.data_path, "title_model_feedback", "samples.jsonl")
        self._max_bytes = max(1, int(max_bytes))
        self._sample_every = max(0, int(sample_every))
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._load_seen()

    def _load_seen(self) -> None:
        try:
            with open(self._path, encoding="utf-8") as file:
                for line in file:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    key = self._dedup_key(
                        str(record.get("raw_title") or ""),
                        str(record.get("model_version") or ""),
                        record.get("reasons") or [],
                    )
                    if key:
                        self._seen.add(key)
        except OSError:
            return

    @staticmethod
    def _dedup_key(raw_title: str, model_version: str, reasons: list[str] | tuple[str, ...]) -> str:
        normalized = _normalize_for_key(_safe_title(raw_title))
        if not normalized:
            return ""
        reason_key = ",".join(sorted({str(reason) for reason in reasons if reason}))
        value = f"{normalized}|{model_version}|{reason_key}"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _should_sample_normal(self, raw_title: str) -> bool:
        if self._sample_every <= 0:
            return False
        normalized = _normalize_for_key(_safe_title(raw_title))
        if not normalized:
            return False
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        return int(digest[:8], 16) % self._sample_every == 0

    def _rotate_if_needed(self, incoming: int) -> None:
        if os.path.exists(self._path) and os.path.getsize(self._path) + incoming > self._max_bytes:
            os.replace(self._path, self._path + ".1")

    def record(
        self,
        *,
        source: str,
        raw_title: str,
        reasons: list[str] | tuple[str, ...] | None = None,
        model_result: dict[str, Any] | None = None,
        regex_result: Any = None,
        final_result: Any = None,
        model_version: str | None = None,
        parser_version: str | None = None,
        reviewed: bool = False,
        force: bool = False,
    ) -> bool:
        title = _safe_title(raw_title)
        if not title:
            return False
        reason_list = sorted({str(reason) for reason in (reasons or []) if reason})
        if not reason_list:
            if not self._should_sample_normal(title):
                return False
            reason_list = ["random_sample"]
        model_info = model_result.get("parser") if isinstance(model_result, dict) else None
        model_ver = str(
            model_version or (model_info.get("model_version") if isinstance(model_info, dict) else "") or ""
        )
        key = self._dedup_key(title, model_ver, reason_list)
        if not key:
            return False
        if not force and key in self._seen:
            return False
        record = {
            "id": key[:16],
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": str(source or ""),
            "raw_title": title,
            "model_version": model_ver,
            "parser_version": str(parser_version or APP_VERSION),
            "reasons": reason_list,
            "model_result": _compact_model_result(model_result),
            "regex_result": _serialize_result(regex_result),
            "final_result": _serialize_result(final_result),
            "reviewed": bool(reviewed),
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        try:
            with self._lock:
                if not force and key in self._seen:
                    return False
                self._rotate_if_needed(len(line.encode("utf-8")) + 1)
                os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
                with open(self._path, "a", encoding="utf-8") as file:
                    file.write(line + "\n")
                self._seen.add(key)
            return True
        except OSError as exc:
            log.debug(f"[TitleModelFeedback]写入失败: {exc}")
            return False

    def record_manual_correction(
        self,
        *,
        raw_title: str,
        corrected_result: Any,
        source: str = "manual",
        model_result: dict[str, Any] | None = None,
        regex_result: Any = None,
        original_result: Any = None,
        model_version: str | None = None,
    ) -> bool:
        """记录人工纠正结果；人工确认过的样本优先保留."""
        return self.record(
            source=source,
            raw_title=raw_title,
            reasons=["manual_correction"],
            model_result=model_result,
            regex_result=regex_result if regex_result is not None else original_result,
            final_result=corrected_result,
            model_version=model_version,
            reviewed=True,
            force=True,
        )


_collector: TitleModelFeedbackCollector | None = None
_collector_lock = threading.Lock()


def get_title_model_feedback_collector() -> TitleModelFeedbackCollector:
    global _collector
    if _collector is None:
        with _collector_lock:
            if _collector is None:
                _collector = TitleModelFeedbackCollector()
    return _collector
