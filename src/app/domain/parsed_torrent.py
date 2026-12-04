"""单条种子解析结果 — 与可缓存的作品身份严格分离."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.season import episode_label, episode_number, season_episode_label, season_label, season_number


@dataclass(frozen=True)
class ParsedTorrent:
    """不可缓存的种子级字段；仓储只能从这里读取季集/发布组."""

    org_string: str = ""
    begin_season: int | None = None
    end_season: int | None = None
    begin_episode: int | None = None
    end_episode: int | None = None
    resource_team: str | None = None
    resource_pix: str | None = None
    resource_type: str | None = None
    resource_effect: str | None = None
    video_encode: str | None = None
    audio_encode: str | None = None

    @classmethod
    def from_media(cls, media: Any) -> "ParsedTorrent":
        season = season_number(getattr(media, "begin_season", None))
        episode = episode_number(getattr(media, "begin_episode", None))
        if season is None and episode is not None:
            season = 1
        return cls(
            org_string=str(getattr(media, "org_string", "") or ""),
            begin_season=season,
            end_season=season_number(getattr(media, "end_season", None)),
            begin_episode=episode,
            end_episode=episode_number(getattr(media, "end_episode", None)),
            resource_team=str(getattr(media, "resource_team", "") or "") or None,
            resource_pix=str(getattr(media, "resource_pix", "") or "") or None,
            resource_type=str(getattr(media, "resource_type", "") or "") or None,
            resource_effect=str(getattr(media, "resource_effect", "") or "") or None,
            video_encode=str(getattr(media, "video_encode", "") or "") or None,
            audio_encode=str(getattr(media, "audio_encode", "") or "") or None,
        )

    @property
    def season_text(self) -> str:
        return season_label(self.begin_season)

    @property
    def episode_text(self) -> str:
        return episode_label(self.begin_episode, self.end_episode)

    @property
    def season_episode_text(self) -> str:
        return season_episode_label(self.begin_season, self.begin_episode, self.end_episode)
