"""搜索落库前的唯一字段归一化边界。

身份识别/缓存可以决定作品级字段，但季集、发布组、分辨率、编码等
种子级字段必须从原始种子标题重新解析，不能信任上游缓存对象。
"""

from app.domain.parsed_torrent import ParsedTorrent
from app.media.models import MediaInfo
from app.media.parser._metainfo import meta_info

_RESOURCE_FIELDS = (
    "resource_team",
    "resource_pix",
    "resource_type",
    "resource_effect",
    "video_encode",
    "audio_encode",
)


def normalize_search_result(media: MediaInfo) -> MediaInfo:
    title = str(getattr(media, "org_string", "") or "").strip()
    if not title:
        return media
    parsed = meta_info(title=title)
    if not parsed.get_name():
        parsed = meta_info(title=title, mtype=media.type)
    if not parsed.get_name():
        return media

    # 种子级标签始终取原始标题的解析结果。
    for field in _RESOURCE_FIELDS:
        value = getattr(parsed, field, None)
        if value:
            setattr(media, field, value)

    # 已成规范映射的季集不能回退；只补空值，避免破坏 remap。
    if media.begin_episode is None and parsed.begin_episode is not None:
        media.begin_episode = parsed.begin_episode
        media.end_episode = parsed.end_episode
    if media.begin_season is None and parsed.begin_season is not None:
        media.begin_season = parsed.begin_season
    if media.type is None or str(media.type) in {"", "unknown", "ProviderMediaType.UNKNOWN"}:
        media.type = parsed.type
    media.org_string = title
    if media.parsed_seed is None:
        media.parsed_seed = ParsedTorrent.from_media(media)
    return media
