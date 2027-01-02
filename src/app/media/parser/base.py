from typing import Protocol

from pydantic import BaseModel

from app.domain.media_types import ProviderMediaType


class ParserResult(BaseModel):
    """文件名解析结果 — 纯数据，无外部依赖"""

    title_en: str | None = None
    title_cn: str | None = None
    year: str | None = None
    season: int | None = None
    end_season: int | None = None
    episode: int | None = None
    end_episode: int | None = None
    resource_pix: str | None = None
    resource_type: str | None = None
    video_encode: str | None = None
    audio_encode: str | None = None
    resource_team: str | None = None
    type: ProviderMediaType | None = None
    confidence: float = 0.0
    org_string: str | None = None
    content_profile: str = "default"
    anchor_provider: str | None = None
    anchor_external_id: str | None = None


class TitleRecognizer(Protocol):
    """外部标题识别器协议（如 LLM 适配器）；不是解析器实现."""

    @property
    def ready(self) -> bool: ...

    def parse_title(self, title: str) -> ParserResult | None: ...

    def parse_titles(self, titles: list[str]) -> list[ParserResult | None]: ...


class BaseParser:
    """解析器基类"""

    @property
    def ready(self) -> bool:
        """解析器是否可用；本地规则解析器恒可用，LLM 解析器按提供商状态"""
        return True

    def parse(self, title: str, subtitle: str = "") -> ParserResult | None:
        raise NotImplementedError

    def parse_batch(self, titles: list[str]) -> list[ParserResult | None]:
        """默认逐条解析，子类可 override 实现 true batch"""
        return [self.parse(t) for t in titles]
