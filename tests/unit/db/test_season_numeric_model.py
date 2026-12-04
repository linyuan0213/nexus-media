"""季集数字模型与订阅数值查询回归测试."""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models.base import Base
from app.db.models.subscribe import SubscribeTvs
from app.db.repositories.subscribe_repository import SubscribeRepository
from app.db.session import SessionManager
from app.domain.season import (
    episode_range,
    parse_episode_numbers,
    parse_season_episode,
    season_episode_label,
    season_number,
    serialize_episode_numbers,
)


def test_parse_season_episode_variants():
    assert parse_season_episode("S23 E02") == (23, 2, 2)
    assert parse_season_episode("S23E01-E05") == (23, 1, 5)
    assert parse_season_episode("S23") == (23, None, None)
    assert parse_season_episode("23") == (23, None, None)
    assert parse_season_episode("") == (None, None, None)


def test_episode_range_and_label():
    assert episode_range("E01-E05") == (1, 5)
    assert episode_range("E02") == (2, 2)
    assert episode_range("S23") == (None, None)
    assert season_episode_label(23, 1, 5) == "S23 E01-E05"
    assert season_episode_label(23, None) == "S23"


def test_episode_numbers_roundtrip():
    assert parse_episode_numbers("1,2, 5, S03 E07-E08") == [1, 2, 5, 7, 8]
    assert parse_episode_numbers("") == []
    assert serialize_episode_numbers([3, 1, 3, "02"]) == "1,2,3"


def test_season_number_does_not_treat_plain_episode_as_season():
    assert season_number("S23") == 23
    assert season_number("第2季") == 2
    assert parse_season_episode("E02") == (None, 2, 2)


def _repo_with_legacy_display_row():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    mgr = SessionManager()
    mgr._engine = engine
    mgr._factory = sessionmaker(bind=engine, expire_on_commit=False)
    SubscribeRepository._session_manager = mgr
    with mgr.session_scope() as db:
        db.add(
            SubscribeTvs(
                NAME="数字季剧",
                YEAR="2024",
                SEASON="S23",
                SEASON_NUMBER=23,
                TMDBID="999",
                TOTAL_EP=12,
                CURRENT_EP=1,
                TOTAL=12,
                LACK=12,
                STATE="R",
                RETRY_COUNT=0,
            )
        )
    return mgr


def test_lookup_matches_numeric_season_even_if_caller_uses_legacy_string():
    _repo_with_legacy_display_row()
    repo = SubscribeRepository()
    assert repo.get_rss_tv_id("数字季剧", season="23") == 1
    assert repo.get_rss_tv_id("数字季剧", season=23) == 1
    assert repo.get_rss_tv_id("数字季剧", season="S23") == 1


def test_update_season_writes_numeric_and_display_columns():
    mgr = _repo_with_legacy_display_row()
    repo = SubscribeRepository()
    repo.update_rss_tv(rssid=1, season="24")
    with mgr.session_scope() as db:
        row = db.query(SubscribeTvs).filter(SubscribeTvs.ID == 1).first()
        assert row is not None
        assert row.SEASON_NUMBER == 24
        assert row.SEASON == "S24"
