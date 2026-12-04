"""季集映射必须幂等：同一 MediaInfo 不能反复 remap。"""

from unittest.mock import MagicMock

from app.domain.media_types import ProviderMediaType
from app.media.models import MediaInfo
from app.media.service import MediaService


def test_remap_is_idempotent_for_same_season_mapping():
    service = object.__new__(MediaService)
    service._episode_mapping_enabled = True
    remapper = MagicMock()
    remapper.remap.return_value = (23, 22)
    service._episode_remapper = remapper

    info = MediaInfo(
        type=ProviderMediaType.ANIME,
        tmdb_id=37854,
        begin_season=23,
        begin_episode=1177,
    )
    MediaService._remap_season_episode(service, info)
    MediaService._remap_season_episode(service, info)

    assert remapper.remap.call_count == 1
    assert (info.begin_season, info.begin_episode) == (23, 22)
    assert info.seeds_episode == 1177
