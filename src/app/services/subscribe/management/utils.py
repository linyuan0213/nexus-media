"""Subscribe utils - 订阅模块共享工具函数."""

from typing import Any

import log
from app.utils.json_utils import JsonUtils


def parse_rss_desc(desc: Any) -> dict[str, Any]:
    """解析订阅 JSON 字段；历史纯文本或损坏数据回退为空字典."""
    if not desc or not isinstance(desc, (str, bytes)):
        return {}
    try:
        value = JsonUtils.loads(desc)
    except (ValueError, TypeError) as exc:
        log.debug(f"[Subscribe]忽略无法解析的 JSON 字段: {exc}")
        return {}
    return value if isinstance(value, dict) else {}


def gen_rss_note(media: Any) -> str:
    """生成订阅的JSON备注信息"""
    if not media:
        return "{}"
    note = {
        "poster": media.get_poster_image(),
        "release_date": media.release_date,
        "vote": media.vote_average,
        # 订阅媒体类型（movie/tv/anime）：动漫需与电视剧区分，避免入库到电视剧库
        "media_type": str(getattr(media, "type", "") or ""),
        # 通用题材：非 TMDB 来源也能据此判断动漫分类
        "genres": list(getattr(media, "genres", []) or []),
        "source_provider": (
            (getattr(media, "provider_data", None) or {}).get("source_provider")
            if isinstance(getattr(media, "provider_data", None), dict)
            else ""
        ),
    }
    return JsonUtils.dumps(note, separators=(", ", ": "))


def tv_filter_signature(row) -> tuple:
    """订阅过滤要求签名（实体/模型字段名兼容）.

    用于判断兄弟订阅能否共享同一下载/进度：质量/规则/免费等要求一致才联动。
    """

    def g(name):
        val = getattr(row, name, None)
        if val is None:
            val = getattr(row, name.upper(), None)
        return val

    return (
        g("filter_restype") or "",
        g("filter_pix") or "",
        g("filter_team") or "",
        str(g("filter_rule") or ""),
        g("filter_include") or "",
        g("filter_exclude") or "",
        str(g("filter_free") if g("filter_free") is not None else ""),
    )
