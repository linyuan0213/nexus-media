def test_season_episodes_counts_ranges_without_contiguity():
    from app.db.repositories.episode_progress import season_episodes

    values = ["S23 E01-E05", "S23 E07", "S24 E01", "S23 E22", None]
    assert season_episodes(values, 23) == {1, 2, 3, 4, 5, 7, 22}
    assert season_episodes(["S23"], 23) == set()
