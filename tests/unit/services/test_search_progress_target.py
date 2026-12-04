"""搜索目标由后端解析并随进度下发，前端不再自行猜测。"""

from typing import Any, cast

from app.domain.media_types import ProviderMediaType
from app.media.models import MediaInfo
from app.services.search_orchestrator import SearchContext, SearchOrchestrator


class _Progress:
    def __init__(self):
        self.extra = {}

    def set_extra(self, key, **fields):
        self.extra = fields


class _Ctx:
    def __init__(self, media):
        self.match_media = media


def test_publish_search_target_includes_poster_and_anchor():
    svc = object.__new__(SearchOrchestrator)
    setattr(svc, "_progress", _Progress())
    media = MediaInfo(
        title="FX战士久留美",
        year="2026",
        type=ProviderMediaType.ANIME,
        tmdb_id=311842,
        poster_path="/p.jpg",
    )
    svc._publish_search_target(cast(SearchContext, _Ctx(media)), "search:s1")
    target = cast(Any, getattr(svc, "_progress")).extra["target"]
    assert target["title"]
    assert target["poster"] == "/p.jpg"
    assert target["tmdb_id"] == "311842"
    assert target["metadata_ref"] == "tmdb:311842"


def test_normalize_blank_result_restores_torrent_fields():
    from app.media.models import MediaInfo
    from app.services.search_result_normalizer import normalize_search_result

    media = MediaInfo()
    media.org_string = "[SFSub] FX战士久留美 / FX Senshi Kurumi-chan - 07 [WebRip][1080P][AVC][AAC][简日内嵌][MP4]"
    normalize_search_result(media)
    assert media.begin_episode == 7
    assert media.resource_team == "SFSub"
