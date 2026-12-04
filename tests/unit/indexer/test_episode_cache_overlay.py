"""身份缓存与种子季集的边界：季集必须来自单条种子解析。"""

from app.indexer.core.result_filter import ResultFilter
from app.media.models import MediaInfo


def test_apply_parsed_season_episode_overrides_identity_default():
    media_info = MediaInfo(tmdb_id=123, begin_season=1, begin_episode=None)
    parsed = MediaInfo(begin_season=1, begin_episode=7, end_episode=None)

    result = ResultFilter._apply_parsed_season_episode(media_info, parsed)

    assert result.begin_episode == 7
    assert result.begin_season == 1


def test_apply_parsed_episode_does_not_undo_remap():
    media_info = MediaInfo(tmdb_id=37854, begin_season=23, begin_episode=22)
    media_info.seeds_season = 23
    media_info.seeds_episode = 1177
    parsed = MediaInfo(begin_season=23, begin_episode=1177)

    result = ResultFilter._apply_parsed_season_episode(media_info, parsed)

    assert result.begin_episode == 22


def test_apply_parsed_attrs_keeps_per_torrent_release_group():
    media_info = MediaInfo(tmdb_id=1, begin_season=1, begin_episode=1, resource_team="first")
    parsed = MediaInfo(begin_season=1, begin_episode=1, resource_team="AnimeS@ADWeb")

    result = ResultFilter._apply_parsed_season_episode(media_info, parsed)

    assert result.resource_team == "AnimeS@ADWeb"


def test_apply_parsed_builds_seed_object_from_candidate():
    media_info = MediaInfo(tmdb_id=1, begin_season=1, begin_episode=None, resource_team="")
    parsed = MediaInfo(begin_season=1, begin_episode=1, resource_team="SFSub")

    result = ResultFilter._apply_parsed_season_episode(media_info, parsed)

    assert result.parsed_seed is not None
    assert result.parsed_seed.begin_episode == 1
    assert result.parsed_seed.resource_team == "SFSub"
