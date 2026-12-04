"""季号归一：转移事件的 23 与订阅库的 S23 必须互相匹配."""

from app.domain.season import season_candidates, season_key, season_number


def test_season_candidates_match_transfer_and_subscribe_formats():
    assert season_candidates(23) == ("S23", "23")
    assert season_candidates("S03") == ("S03", "3", "S3")
    assert season_candidates("S23") == ("S23", "23")
    assert season_candidates(None) == ()


def test_season_key_is_canonical_for_storage_and_ui():
    assert season_key(23) == "S23"
    assert season_key("S3") == "S03"
    assert season_key("Season 2") == "S02"
    assert season_number("第2季") == 2
