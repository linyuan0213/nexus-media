"""季集统一模型.

约定：
- 领域/事件/仓储内部一律使用 ``int``（season_number / episode_number）
- 持久化/API/UI 的 ``S##``、``S## E##`` 只作为显示字段，由数值格式化生成
- 所有季集解析集中在本模块，业务层禁止 ``replace("S", "")``、``lstrip("S")``、``int(str(...))``

旧字符串列仅用于显示与迁移回填；查询、比较、进度计算必须走数值。
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SEASON_RE = re.compile(r"(?:S|Season|第)\s*0*(\d+)", flags=re.IGNORECASE)
_PLAIN_NUMBER_RE = re.compile(r"^\s*0*(\d+)\s*$")
_SEASON_RANGE_RE = re.compile(r"(?i)S\s*0*(\d+)\s*[-~至]\s*S?\s*0*(\d+)")
_SEASON_EPISODE_RE = re.compile(r"(?i)S\s*0*(\d+)\s*[._\s-]*E(?:P)?\s*0*(\d+)(?:\s*[-~至]\s*E?\s*0*(\d+))?")
_EPISODE_RE = re.compile(r"(?i)(?:E|EP|Episode|第)\s*0*(\d+)")
_EPISODE_RANGE_RE = re.compile(r"(?i)(?:^|[\s._-])E(?:P)?\s*0*(\d+)(?:\s*[-~至]\s*E?\s*0*(\d+))?")


def _positive(value: int | None) -> int | None:
    if value is None or value <= 0:
        return None
    return value


def season_number(value: object) -> int | None:
    """解析为季号整数；无法识别返回 None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _positive(value)
    if isinstance(value, float):
        return _positive(int(value)) if value.is_integer() else None
    text = str(value).strip()
    if not text:
        return None
    plain = _PLAIN_NUMBER_RE.match(text)
    if plain:
        return _positive(int(plain.group(1)))
    match = _SEASON_RE.search(text)
    if not match:
        return None
    return _positive(int(match.group(1)))


def season_numbers(value: object) -> list[int]:
    """解析季号列表，支持 ``S01`` / ``S01-S03``；无法识别返回空列表."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        result: set[int] = set()
        for item in value:
            number = season_number(item)
            if number is not None:
                result.add(number)
        return sorted(result)
    text = str(value).strip()
    if not text:
        return []
    match = _SEASON_RANGE_RE.search(text)
    if match:
        start = _positive(int(match.group(1)))
        end = _positive(int(match.group(2)))
        if start is not None and end is not None and end >= start:
            return list(range(start, end + 1))
    number = season_number(text)
    return [number] if number is not None else []


def episode_number(value: object) -> int | None:
    """解析为单个集号整数；``S23`` 这类只有季的文本返回 None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return _positive(value)
    text = str(value).strip()
    if not text:
        return None
    plain = _PLAIN_NUMBER_RE.match(text)
    if plain:
        return _positive(int(plain.group(1)))
    match = _EPISODE_RE.search(text)
    if not match:
        return None
    return _positive(int(match.group(1)))


def episode_range(value: object) -> tuple[int | None, int | None]:
    """解析集号范围，返回 ``(start, end)``；无集号返回 ``(None, None)``."""
    if value is None or isinstance(value, bool):
        return (None, None)
    if isinstance(value, int):
        number = _positive(value)
        return (number, number if number is not None else None)
    text = str(value).strip()
    if not text:
        return (None, None)
    plain = _PLAIN_NUMBER_RE.match(text)
    if plain:
        number = _positive(int(plain.group(1)))
        return (number, number)
    match = _EPISODE_RANGE_RE.search(text) or _EPISODE_RE.search(text)
    if not match:
        return (None, None)
    start = _positive(int(match.group(1)))
    if start is None:
        return (None, None)
    end = _positive(int(match.group(2))) if len(match.groups()) >= 2 and match.group(2) else start
    if end is None or end < start:
        end = start
    return (start, end)


def parse_season_episode(value: object) -> tuple[int | None, int | None, int | None]:
    """解析季集文本，返回 ``(season, episode_start, episode_end)``.

    季包（如 ``S23``）返回 ``(23, None, None)``；范围（``S23 E01-E05``）
    返回 ``(23, 1, 5)``；无法识别返回 ``(None, None, None)``。
    """
    if value is None or isinstance(value, bool):
        return (None, None, None)
    if isinstance(value, int):
        return (season_number(value), None, None)
    text = str(value).strip()
    if not text:
        return (None, None, None)
    match = _SEASON_EPISODE_RE.search(text)
    if match:
        season = _positive(int(match.group(1)))
        start = _positive(int(match.group(2)))
        end = _positive(int(match.group(3))) if match.group(3) else start
        if start is not None and (end is None or end < start):
            end = start
        return (season, start, end)
    season = season_number(text)
    # 纯数字视为季号（如旧订阅列 "23"），不能同时当作集号
    if _PLAIN_NUMBER_RE.match(text):
        return (season, None, None)
    start, end = episode_range(text)
    return (season, start, end)


def season_key(value: object) -> str:
    """规范化为持久化/展示使用的 S##；无法识别时保留原值."""
    number = season_number(value)
    if number is None:
        return str(value or "").strip()
    return f"S{number:02d}"


def season_label(value: object) -> str:
    """季节显示文本；无法识别返回空串."""
    number = season_number(value)
    return f"S{number:02d}" if number is not None else ""


def episode_label(value: object, end: object | None = None) -> str:
    """单集/范围显示文本，如 ``E02``、``E01-E05``."""
    start = episode_number(value)
    if start is None:
        return ""
    stop = episode_number(end) if end is not None else start
    if stop is None or stop <= start:
        return f"E{start:02d}"
    return f"E{start:02d}-E{stop:02d}"


def season_episode_label(season: object, episode: object | None = None, episode_end: object | None = None) -> str:
    """季集显示文本，如 ``S23``、``S23 E02``、``S23 E01-E05``."""
    season_text = season_label(season)
    episode_text = episode_label(episode, episode_end)
    if season_text and episode_text:
        return f"{season_text} {episode_text}"
    return season_text or episode_text


def season_candidates(value: object) -> tuple[str, ...]:
    """只用于兼容旧数据的查询候选：S23 / 23 / S3（新查询请直接用 int）."""
    number = season_number(value)
    if number is None:
        text = str(value or "").strip()
        return (text,) if text else ()
    return tuple(dict.fromkeys((f"S{number:02d}", str(number), f"S{number}")))


def parse_episode_numbers(value: object) -> list[int]:
    """解析集号集合（逗号列表/范围/单值），返回升序去重 int 列表."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        result: set[int] = set()
        for item in value:
            number = episode_number(item)
            if number is not None:
                result.add(number)
        return sorted(result)
    text = str(value).strip()
    if not text:
        return []
    result: set[int] = set()
    for chunk in re.split(r"[,，\s]+", text):
        if not chunk:
            continue
        _, start, end = parse_season_episode(chunk)
        if start is None:
            start, end = episode_range(chunk)
        if start is None:
            continue
        result.update(range(start, (end or start) + 1))
    return sorted(result)


def serialize_episode_numbers(values: Iterable[object]) -> str:
    """集号集合序列化为逗号列表（仅作为存储编码，不参与比较）."""
    numbers: set[int] = set()
    for value in values:
        number = episode_number(value)
        if number is not None:
            numbers.add(number)
    return ",".join(str(number) for number in sorted(numbers))
