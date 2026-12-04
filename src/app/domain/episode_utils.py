"""季集字符串工具（兼容旧调用，解析统一委托 app.domain.season）."""

from __future__ import annotations

import re

from app.domain.season import episode_number, season_episode_label, season_number

_EPISODE_PATTERNS = (
    r"(?i)\bS\d{1,2}\s*[._ ]*E(?:P)?\s*(\d{1,4})\b",
    r"(?i)(?:^|[\s._-])E(?:P|pisode)?\s*(\d{1,4})(?=\b|$)",
    r"(?:^|[\s._-])-\s*(\d{1,3})(?=\s|\b|$|\()",
    r"第\s*(\d{1,3})\s*[集话話]",
    r"[\[【(]\s*(\d{1,3})\s*[\]】)]",
)


def extract_episode_number(title: str) -> int | None:
    """从标题中提取单个集号；数值解析统一走 season 模块."""
    text = str(title or "")
    for pattern in _EPISODE_PATTERNS:
        match = re.search(pattern, text)
        if not match:
            continue
        number = episode_number(match.group(1))
        if number is not None:
            return number
    return None


def infer_episode_key(se_key: str, title: str) -> str:
    """ES_STRING 只有季时，用标题中的常见集数写法补全，避免整季挤在一个表里."""
    if not se_key or se_key == "movie":
        return se_key
    season = season_number(se_key)
    if season is None:
        return se_key
    if episode_number(se_key) is not None:
        return se_key
    episode = extract_episode_number(title)
    if episode is None:
        return se_key
    return season_episode_label(season, episode)
