"""标题模型与规则解析器的融合解析器."""

from __future__ import annotations

import re
from typing import Any

from app.domain.media_types import ProviderMediaType
from app.media.parser.base import BaseParser, ParserResult
from app.media.parser.regex import RegexParser
from title_model_runner.runner import OnnxTitleModelRunner, TitleModelRunner

_LOCALIZED_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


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

    def parse_batch(self, titles: list[str]) -> list[ParserResult | None]:
        bases = [self._regex.parse(title) for title in titles]
        if not self._runner.available:
            return bases
        models = list(self._runner.parse_batch(titles))
        models += [None] * max(0, len(titles) - len(models))
        return [self._merge(title, model, base) if model else base for title, model, base in zip(titles, models, bases)]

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
        if title_cn is None and title_en is None and base is not None:
            return base.title_cn, base.title_en
        if title_cn is None and title_en is None and variants:
            title_cn = variants[0]
        return title_cn, title_en

    @staticmethod
    def _model_confidence(data: dict[str, Any]) -> float | None:
        meta = data.get("field_meta") or {}
        values: list[float] = []
        for key in ("title", "year", "episode", "release_group"):
            item = meta.get(key)
            if not isinstance(item, dict) or item.get("source") != "model":
                continue
            confidence = item.get("confidence")
            if isinstance(confidence, (int, float)):
                values.append(float(confidence))
        if not values:
            return None
        return max(0.0, min(1.0, min(values)))

    @classmethod
    def _merge(cls, title: str, data: dict[str, Any], base: ParserResult | None) -> ParserResult | None:
        title_cn, title_en = cls._pick_titles(data, base)
        if base is None and title_cn is None and title_en is None:
            return None
        years = data.get("year")
        year = str(years) if years else (base.year if base else None)
        seasons = [int(value) for value in (data.get("seasons") or []) if isinstance(value, int)]
        season = min(seasons) if seasons else (base.season if base else None)
        end_season = (
            max(seasons) if len(seasons) > 1 and max(seasons) != min(seasons) else (base.end_season if base else None)
        )
        episode_ranges = data.get("episode_ranges") or []
        starts = [int(item["start"]) for item in episode_ranges if isinstance(item, dict) and "start" in item]
        ends = [int(item["end"]) for item in episode_ranges if isinstance(item, dict) and "end" in item]
        episode = min(starts) if starts else (base.episode if base else None)
        end_episode = None
        if ends:
            last_end = max(ends)
            if episode is not None and last_end != episode:
                end_episode = last_end
        elif base is not None:
            end_episode = base.end_episode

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
            resource_team=data.get("release_group") or (base.resource_team if base else None),
            type=media_type,
            confidence=model_confidence if model_confidence is not None else (base.confidence if base else 0.0),
            org_string=title,
            content_profile=content_profile,
            anchor_provider=base.anchor_provider if base else None,
            anchor_external_id=base.anchor_external_id if base else None,
        )
