"""MediaRecognizer 外部标题识别适配器.

agent 层实现 media 层定义的 TitleRecognizer 协议：
media 层不 import agent 层，由 Builder 注入本适配器。
"""

from app.agent.agents.media_recognizer import MediaRecognizer, MediaResult
from app.domain.media_types import ProviderMediaType
from app.media.parser.base import ParserResult


class MediaRecognizerAdapter:
    """基于 LLM 的外部标题识别器 — 不属于 UnifiedParser 核心解析链."""

    def __init__(self, recognizer: MediaRecognizer):
        self._recognizer = recognizer

    @property
    def ready(self) -> bool:
        return self._recognizer.ready

    def parse_title(self, title: str) -> ParserResult | None:
        result = self._recognizer.recognize(title)
        return self._convert(result, title)

    def parse_titles(self, titles: list[str]) -> list[ParserResult | None]:
        results = self._recognizer.recognize_batch(titles)
        return [self._convert(result, title) for result, title in zip(results, titles, strict=False)]

    def _convert(self, result: MediaResult | None, org_title: str = "") -> ParserResult | None:
        if not result:
            return None
        return ParserResult(
            title_en=result.title_en,
            title_cn=result.title_cn,
            year=str(result.year) if result.year else None,
            season=result.season,
            end_season=result.end_season,
            episode=result.episode,
            end_episode=result.end_episode,
            resource_pix=result.resolution,
            video_encode=result.video_codec,
            audio_encode=result.audio_codec,
            resource_team=result.release_group,
            type=self._map_type(result.type),
            confidence=0.9,
            org_string=org_title or None,
        )

    @staticmethod
    def _map_type(type_str: str | None) -> ProviderMediaType | None:
        if type_str == "anime":
            return ProviderMediaType.ANIME
        if type_str == "tv":
            return ProviderMediaType.SERIES
        if type_str == "movie":
            return ProviderMediaType.MOVIE
        return None
