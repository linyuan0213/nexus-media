"""TMDB 季内绝对集号（如 S23E1156）与库内相对集号必须能映射。"""

from app.media.scraper.nfo_generator import select_episode


def test_select_episode_falls_back_to_season_order():
    episodes = [
        {"episode_number": 1156, "name": "first"},
        {"episode_number": 1157, "name": "second"},
    ]
    first = select_episode(episodes, 1)
    second = select_episode(episodes, 2)
    assert first is not None and first["name"] == "first"
    assert second is not None and second["name"] == "second"


def test_select_episode_keeps_exact_match():
    episodes = [{"episode_number": 1, "name": "first"}, {"episode_number": 2, "name": "second"}]
    match = select_episode(episodes, 1)
    assert match is not None and match["name"] == "first"
