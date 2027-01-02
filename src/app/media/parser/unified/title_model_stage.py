"""UnifiedParser 内部标题模型融合阶段."""

from __future__ import annotations

import re
from typing import Any

from app.domain.media_types import ProviderMediaType
from app.media.parser.base import ParserResult
from title_model_runner.runner import TitleModelRunner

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


_ROMAN_SEASONS = {
    1: "I",
    2: "II",
    3: "III",
    4: "IV",
    5: "V",
    6: "VI",
    7: "VII",
    8: "VIII",
    9: "IX",
    10: "X",
}
_UNICODE_ROMAN_SEASONS = {
    1: "Ⅰ",
    2: "Ⅱ",
    3: "Ⅲ",
    4: "Ⅳ",
    5: "Ⅴ",
    6: "Ⅵ",
    7: "Ⅶ",
    8: "Ⅷ",
    9: "Ⅸ",
    10: "Ⅹ",
}


def _chinese_number(value: int) -> str:
    digits = "零一二三四五六七八九"
    if value < 1 or value > 99:
        return ""
    if value < 10:
        return digits[value]
    tens, ones = divmod(value, 10)
    prefix = "" if tens == 1 else digits[tens]
    suffix = "" if ones == 0 else digits[ones]
    return f"{prefix}十{suffix}"


def _strip_title_season_marker(title: str | None, season: int | None) -> str | None:
    """模型偶尔把季标保留在片名里；最终 season 已确定时清理该标记."""
    if not title or season is None or season <= 0:
        return title
    cleaned = title
    cleaned = re.sub(
        rf"(?i)(?<![A-Za-z0-9])Season[\s._-]*0*{season}(?![0-9])",
        " ",
        cleaned,
    )
    cleaned = re.sub(rf"第\s*0*{season}\s*季", " ", cleaned)
    cn_number = _chinese_number(season)
    if cn_number:
        cleaned = re.sub(rf"第\s*{cn_number}\s*季", " ", cleaned)
    roman = _ROMAN_SEASONS.get(season)
    if roman and season >= 2:
        cleaned = re.sub(
            rf"(?i)(?<![A-Za-z0-9]){re.escape(roman)}(?![A-Za-z0-9])",
            " ",
            cleaned,
        )
    unicode_roman = _UNICODE_ROMAN_SEASONS.get(season)
    if unicode_roman and season >= 2:
        cleaned = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(unicode_roman)}(?![A-Za-z0-9])",
            " ",
            cleaned,
        )
    cleaned = re.sub(
        rf"(?i)(?<![A-Za-z0-9])S0*{season}(?![A-Za-z0-9])",
        " ",
        cleaned,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_:/")
    return cleaned or title


_TITLE_NOISE_RE = re.compile(
    r"^(?:\d+in\d+|remastered|uncut|extended|director'?s?cut|proper|repack|internal|limited|special)$",
    re.IGNORECASE,
)


def _title_tokens(value: str) -> list[str]:
    return [
        token
        for token in re.split(
            r"[^0-9a-z\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+",
            str(value).casefold(),
        )
        if token
    ]


def _extra_title_is_meaningful(base_title: str, model_title: str) -> bool:
    base_tokens = _title_tokens(base_title)
    model_tokens = _title_tokens(model_title)
    if model_tokens and base_tokens[: len(model_tokens)] == model_tokens:
        extra_tokens = base_tokens[len(model_tokens) :]
        if extra_tokens:
            return any(not _TITLE_NOISE_RE.match(token) for token in extra_tokens)

    model_norm = _compare_text(model_title)
    base_norm = _compare_text(base_title)
    if model_norm and base_norm.startswith(model_norm):
        return bool(_has_localized(base_norm[len(model_norm) :]))
    return False


def _reconcile_title(model_title: str | None, base_title: str | None) -> str | None:
    if not model_title:
        return base_title
    if not base_title:
        return model_title

    model_norm = _compare_text(model_title)
    base_norm = _compare_text(base_title)
    if not model_norm or not base_norm or model_norm == base_norm:
        return model_title

    # 模型只识别出规则片名的前缀时，若规则多出的词不是版本/技术噪声，保留完整片名。
    if base_norm.startswith(model_norm) and _extra_title_is_meaningful(base_title, model_title):
        return base_title

    # 规则片名是中文/日文，模型额外拼接了拉丁音译时，保留干净的中文/日文标题。
    if _has_localized(base_title) and model_norm.startswith(base_norm):
        extra = model_norm[len(base_norm) :]
        if extra and re.fullmatch(r"[a-z0-9]+", extra):
            return base_title

    return model_title


class TitleModelStage:
    """UnifiedParser 内部的可选标题模型融合阶段。"""

    def __init__(self, runner: TitleModelRunner) -> None:
        self._runner = runner

    @property
    def available(self) -> bool:
        return self._runner.available

    def close(self) -> None:
        self._runner.stop()

    def model_result(self, title: str) -> dict[str, Any] | None:
        if not title or not self._runner.available:
            return None
        return self._runner.parse(title)

    def model_results(self, titles: list[str]) -> list[dict[str, Any] | None]:
        if not titles or not self._runner.available:
            return [None] * len(titles)
        models = list(self._runner.parse_batch(titles))
        models += [None] * max(0, len(titles) - len(models))
        return [model if title else None for title, model in zip(titles, models)]

    @classmethod
    def merge(
        cls,
        title: str,
        model: dict[str, Any] | None,
        rule_result: ParserResult | None,
    ) -> ParserResult | None:
        if not title or not model:
            return rule_result
        return cls._merge(title, model, rule_result)

    @classmethod
    def diagnostics(
        cls,
        rule_result: ParserResult | None,
        model: dict[str, Any] | None,
        merged: ParserResult | None,
    ) -> dict[str, Any]:
        return cls._build_diagnostics(rule_result, model, merged)

    @staticmethod
    def _explicit_markers(title: str) -> tuple[set[int], set[int]]:
        seasons: set[int] = set()
        episodes: set[int] = set()
        for match in re.finditer(r"(?i)\bS(\d{1,2})E(\d{1,4})\b", title):
            seasons.add(int(match.group(1)))
            episodes.add(int(match.group(2)))
        for match in re.finditer(r"(?i)(?<![A-Za-z0-9])E(\d{1,4})(?![A-Za-z0-9])", title):
            episodes.add(int(match.group(1)))
        for match in re.finditer(r"第\s*(\d+)\s*季", title):
            seasons.add(int(match.group(1)))
        for match in re.finditer(r"第\s*(\d+)\s*集", title):
            episodes.add(int(match.group(1)))
        for match in re.finditer(r"\[(\d{1,4})\]", title):
            episodes.add(int(match.group(1)))
        return seasons, episodes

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
        model_title_cn = next((text for text in variants if _has_localized(text)), None)
        model_title_en = next((text for text in variants if not _has_localized(text)), None)
        title_cn = _reconcile_title(model_title_cn, base.title_cn if base else None)
        title_en = _reconcile_title(model_title_en, base.title_en if base else None)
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
        explicit_seasons, explicit_episodes = cls._explicit_markers(title)
        use_model_season = cls._use_model_value(data, "season", model_season, base_season)
        if (
            use_model_season
            and base_season is not None
            and base_season in explicit_seasons
            and model_season != base_season
        ):
            use_model_season = False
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
        if (
            use_model_episode
            and base_episode is not None
            and base_episode in explicit_episodes
            and model_episode != base_episode
        ):
            use_model_episode = False
        episode = model_episode if use_model_episode else base_episode
        if use_model_episode:
            end_episode = model_end_episode
            if end_episode is None and base and base.episode == episode:
                end_episode = base.end_episode
        else:
            end_episode = base.end_episode if base else None
        title_cn = _strip_title_season_marker(title_cn, season)
        title_en = _strip_title_season_marker(title_en, season)

        model_type = ProviderMediaType.from_value(data.get("media_type_hint"))
        base_type = base.type if base else None
        base_profile = base.content_profile if base else ""
        if base_type == ProviderMediaType.ANIME or (base_profile and base_profile not in ("", "default")):
            media_type = base_type or model_type or ProviderMediaType.UNKNOWN
        elif model_type not in (None, ProviderMediaType.UNKNOWN):
            media_type = model_type
        elif base_type not in (None, ProviderMediaType.UNKNOWN):
            media_type = base_type
        else:
            media_type = ProviderMediaType.UNKNOWN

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
        resource_pix = cls._prefer_model_value(
            data,
            "resolution",
            data.get("resolution") or None,
            base.resource_pix if base else None,
        )
        resource_type = cls._prefer_model_value(
            data,
            "source",
            data.get("source") or None,
            base.resource_type if base else None,
        )
        video_encode = cls._prefer_model_value(
            data,
            "video_codec",
            data.get("video_codec") or None,
            base.video_encode if base else None,
        )
        audio_encode = cls._prefer_model_value(
            data,
            "audio_codec",
            data.get("audio_codec") or None,
            base.audio_encode if base else None,
        )
        return ParserResult(
            title_en=title_en,
            title_cn=title_cn,
            year=year,
            season=season,
            end_season=end_season,
            episode=episode,
            end_episode=end_episode,
            resource_pix=resource_pix,
            resource_type=resource_type,
            video_encode=video_encode,
            audio_encode=audio_encode,
            resource_team=resource_team,
            type=media_type,
            confidence=model_confidence if model_confidence is not None else (base.confidence if base else 0.0),
            org_string=title,
            content_profile=content_profile,
            anchor_provider=base.anchor_provider if base else None,
            anchor_external_id=base.anchor_external_id if base else None,
        )
