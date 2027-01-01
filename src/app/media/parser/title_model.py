"""标题模型与规则解析器的融合解析器."""

from __future__ import annotations

import re
from typing import Any

from app.domain.media_types import ProviderMediaType
from app.media.parser.base import BaseParser, ParserResult
from app.media.parser.regex import RegexParser
from title_model_runner.runner import OnnxTitleModelRunner, TitleModelRunner

_LOCALIZED_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_MODEL_FIELD_MIN_CONFIDENCE = 0.6


def _clean_variant(text: str) -> str:
    text = text.strip()
    if text.endswith(("(", "（", "[")):
        opener = text[-1]
        closer = {"(": ")", "（": "）", "[": "]"}[opener]
        if text.count(opener) > text.count(closer):
            text = text[:-1].rstrip()
    return text


def _has_localized(text: str) -> bool:
    return bool(_LOCALIZED_RE.search(text))


def _compare_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"[\W_]+", "", str(value).casefold())


class TitleModelParser(BaseParser):
    """标题模型 + 规则解析器的融合解析器."""

    def __init__(
        self,
        runner: TitleModelRunner | None = None,
        regex_parser: BaseParser | None = None,
    ) -> None:
        self._runner = runner or OnnxTitleModelRunner()
        self._regex = regex_parser or RegexParser()

    @property
    def available(self) -> bool:
        return self._runner.available

    def close(self) -> None:
        self._runner.stop()

    def parse(self, title: str, subtitle: str = "") -> ParserResult | None:
        base = self._regex.parse(title, subtitle)
        if not self._runner.available:
            return base
        model = self._runner.parse(title)
        if not model:
            return base
        return self._merge(title, model, base)

    def parse_with_diagnostics(
        self, title: str, subtitle: str = ""
    ) -> tuple[ParserResult | None, dict[str, Any] | None]:
        base = self._regex.parse(title, subtitle)
        if not self._runner.available:
            return base, None
        model = self._runner.parse(title)
        if not model:
            return base, self._build_diagnostics(base, None, base)
        merged = self._merge(title, model, base)
        return merged, self._build_diagnostics(base, model, merged)

    def parse_batch(self, titles: list[str]) -> list[ParserResult | None]:
        bases = [self._regex.parse(title) for title in titles]
        if not self._runner.available:
            return bases
        models = list(self._runner.parse_batch(titles))
        models += [None] * max(0, len(titles) - len(models))
        return [self._merge(title, model, base) if model else base for title, model, base in zip(titles, models, bases)]

    def parse_batch_with_diagnostics(
        self, titles: list[str]
    ) -> list[tuple[ParserResult | None, dict[str, Any] | None]]:
        if not titles:
            return []
        bases = [self._regex.parse(title) for title in titles]
        if not self._runner.available:
            return [(base, None) for base in bases]
        models = list(self._runner.parse_batch(titles))
        models += [None] * max(0, len(titles) - len(models))
        results: list[tuple[ParserResult | None, dict[str, Any] | None]] = []
        for title, model, base in zip(titles, models, bases):
            if not model:
                results.append((base, self._build_diagnostics(base, None, base)))
                continue
            merged = self._merge(title, model, base)
            results.append((merged, self._build_diagnostics(base, model, merged)))
        return results

    @classmethod
    def _build_diagnostics(
        cls,
        base: ParserResult | None,
        model: dict[str, Any] | None,
        merged: ParserResult | None,
    ) -> dict[str, Any]:
        return {
            "model_result": model,
            "regex_result": base,
            "reasons": cls._feedback_reasons(model, base, merged),
        }

    @classmethod
    def _feedback_reasons(
        cls,
        model: dict[str, Any] | None,
        base: ParserResult | None,
        merged: ParserResult | None,
    ) -> list[str]:
        reasons: set[str] = set()
        if model is None:
            reasons.add("model_empty")
        else:
            model_title_cn, model_title_en = cls._pick_titles(model, None)
            if not model_title_cn and not model_title_en:
                reasons.add("model_missing_title")
            confidence = cls._model_confidence(model)
            if confidence is not None and confidence < _MODEL_FIELD_MIN_CONFIDENCE:
                reasons.add("low_confidence")
            parser_info = model.get("parser")
            if isinstance(parser_info, dict) and parser_info.get("fallback_used"):
                reasons.add("fallback_used")
            if base is not None and cls._has_model_regex_conflict(model, base, model_title_cn, model_title_en):
                reasons.add("model_regex_conflict")
        if merged is None or (not merged.title_cn and not merged.title_en):
            reasons.add("no_title")
        return sorted(reasons)

    @staticmethod
    def _has_model_regex_conflict(
        data: dict[str, Any],
        base: ParserResult,
        model_title_cn: str | None,
        model_title_en: str | None,
    ) -> bool:
        seasons = [
            int(value)
            for value in (data.get("seasons") or [])
            if isinstance(value, int) and not isinstance(value, bool)
        ]
        episode_ranges = data.get("episode_ranges") or []
        starts = [int(item["start"]) for item in episode_ranges if isinstance(item, dict) and "start" in item]
        pairs = (
            (model_title_cn, base.title_cn),
            (model_title_en, base.title_en),
            (str(data.get("year")) if data.get("year") else None, base.year),
            (min(seasons) if seasons else None, base.season),
            (min(starts) if starts else None, base.episode),
            (data.get("release_group"), base.resource_team),
        )
        for left, right in pairs:
            left_text = _compare_text(left)
            right_text = _compare_text(right)
            if left_text and right_text and left_text != right_text:
                return True
        return False

    @staticmethod
    def _pick_titles(data: dict[str, Any], base: ParserResult | None) -> tuple[str | None, str | None]:
        variants: list[str] = []
        for item in data.get("title_variants") or []:
            if isinstance(item, dict):
                text = _clean_variant(str(item.get("text") or ""))
            else:
                text = _clean_variant(str(item))
            if text and text not in variants:
                variants.append(text)
        title_cn = next((text for text in variants if _has_localized(text)), None)
        title_en = next((text for text in variants if not _has_localized(text)), None)
        if base is not None:
            title_cn = title_cn or base.title_cn
            title_en = title_en or base.title_en
        return title_cn, title_en

    @staticmethod
    def _model_field_confidence(data: dict[str, Any], field: str) -> float | None:
        meta = data.get("field_meta") or {}
        item = meta.get(field)
        if not isinstance(item, dict) or item.get("source") != "model":
            return None
        confidence = item.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            return None
        return max(0.0, min(1.0, float(confidence)))

    @classmethod
    def _model_confidence(cls, data: dict[str, Any]) -> float | None:
        values = [
            confidence
            for field in ("title", "year", "season", "episode", "release_group")
            if (confidence := cls._model_field_confidence(data, field)) is not None
        ]
        return min(values) if values else None

    @classmethod
    def _use_model_value(cls, data: dict[str, Any], field: str, model_value: Any, base_value: Any) -> bool:
        if model_value is None:
            return False
        if base_value is None:
            return True
        confidence = cls._model_field_confidence(data, field)
        return confidence is None or confidence >= _MODEL_FIELD_MIN_CONFIDENCE

    @classmethod
    def _prefer_model_value(cls, data: dict[str, Any], field: str, model_value: Any, base_value: Any) -> Any:
        return model_value if cls._use_model_value(data, field, model_value, base_value) else base_value

    @classmethod
    def _merge(cls, title: str, data: dict[str, Any], base: ParserResult | None) -> ParserResult | None:
        title_cn, title_en = cls._pick_titles(data, base)
        if base is None and title_cn is None and title_en is None:
            return None
        years = data.get("year")
        model_year = str(years) if years else None
        base_year = base.year if base else None
        year = cls._prefer_model_value(data, "year", model_year, base_year)

        seasons = [
            int(value)
            for value in (data.get("seasons") or [])
            if isinstance(value, int) and not isinstance(value, bool)
        ]
        model_season = min(seasons) if seasons else None
        model_end_season = max(seasons) if len(seasons) > 1 and max(seasons) != min(seasons) else None
        base_season = base.season if base else None
        use_model_season = cls._use_model_value(data, "season", model_season, base_season)
        season = model_season if use_model_season else base_season
        if use_model_season:
            end_season = model_end_season
            if end_season is None and base and base.season == season:
                end_season = base.end_season
        else:
            end_season = base.end_season if base else None

        episode_ranges = data.get("episode_ranges") or []
        starts = [int(item["start"]) for item in episode_ranges if isinstance(item, dict) and "start" in item]
        ends = [int(item["end"]) for item in episode_ranges if isinstance(item, dict) and "end" in item]
        model_episode = min(starts) if starts else None
        model_end_episode = max(ends) if ends else None
        if model_end_episode == model_episode:
            model_end_episode = None
        base_episode = base.episode if base else None
        use_model_episode = cls._use_model_value(data, "episode", model_episode, base_episode)
        episode = model_episode if use_model_episode else base_episode
        if use_model_episode:
            end_episode = model_end_episode
            if end_episode is None and base and base.episode == episode:
                end_episode = base.end_episode
        else:
            end_episode = base.end_episode if base else None

        if base and base.type not in (None, ProviderMediaType.UNKNOWN):
            media_type = base.type
        else:
            media_type = ProviderMediaType.from_value(data.get("media_type_hint"))
        if media_type == ProviderMediaType.UNKNOWN and base is not None:
            media_type = base.type or ProviderMediaType.UNKNOWN

        content_profile = (
            base.content_profile
            if base and base.content_profile not in ("", "default")
            else ("anime" if media_type == ProviderMediaType.ANIME else "default")
        )
        model_confidence = cls._model_confidence(data)
        resource_team = cls._prefer_model_value(
            data,
            "release_group",
            data.get("release_group") or None,
            base.resource_team if base else None,
        )
        return ParserResult(
            title_en=title_en,
            title_cn=title_cn,
            year=year,
            season=season,
            end_season=end_season,
            episode=episode,
            end_episode=end_episode,
            resource_pix=(base.resource_pix if base and base.resource_pix else data.get("resolution")),
            resource_type=(base.resource_type if base and base.resource_type else data.get("source")),
            video_encode=(base.video_encode if base and base.video_encode else data.get("video_codec")),
            audio_encode=(base.audio_encode if base and base.audio_encode else data.get("audio_codec")),
            resource_team=resource_team,
            type=media_type,
            confidence=model_confidence if model_confidence is not None else (base.confidence if base else 0.0),
            org_string=title,
            content_profile=content_profile,
            anchor_provider=base.anchor_provider if base else None,
            anchor_external_id=base.anchor_external_id if base else None,
        )
