"""生命周期仓储统计与并发写入回归测试。"""

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.db.models import Base
from app.db.models.lifecycle import MediaLifecycle, MediaLifecycleEvent
from app.db.repositories.lifecycle_repository import LifecycleRepository
from app.db.session import SessionManager


def _snapshot(identity_id: str = "identity-1", *, created_at: datetime | None = None) -> dict:
    now = created_at or datetime.now()
    return {
        "IDENTITY_ID": identity_id,
        "SERIES_KEY": None,
        "MEDIA_TYPE": "movie",
        "SEASON": 0,
        "EPISODE": 0,
        "TITLE": "测试媒体",
        "YEAR": "2026",
        "POSTER": None,
        "STAGE": "in_library",
        "STATUS": "succeeded",
        "RUN_ID": "run-1",
        "TRACE_ID": "trace-1",
        "SOURCE_PROVIDER": "tmdb",
        "CONTENT_PROFILE": "default",
        "USER_ID": None,
        "STAGE_STARTED_AT": now,
        "LAST_EVENT_AT": now,
        "NEXT_RETRY_AT": None,
        "RETRY_COUNT": 0,
        "LAST_ERROR": None,
        "CREATED_AT": now,
        "UPDATED_AT": now,
        "PROGRESS": 100,
    }


def _lifecycle(
    identity_id: str,
    *,
    media_type: str = "movie",
    season: int = 0,
    episode: int = 0,
    created_at: datetime | None = None,
) -> MediaLifecycle:
    data = _snapshot(identity_id, created_at=created_at)
    data.update({"MEDIA_TYPE": media_type, "SEASON": season, "EPISODE": episode})
    return MediaLifecycle(**data)


def _event(key: str = "event-1", identity_id: str = "identity-1") -> MediaLifecycleEvent:
    now = datetime.now()
    return MediaLifecycleEvent(
        EVENT_KEY=key,
        IDENTITY_ID=identity_id,
        MEDIA_TYPE="movie",
        SEASON=0,
        EPISODE=0,
        STAGE="in_library",
        EVENT_TYPE="library.present",
        STATUS="succeeded",
        OCCURRED_AT=now,
        CREATED_AT=now,
    )


@pytest.fixture
def lifecycle_repo(monkeypatch):
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    manager = SessionManager()
    manager._engine = engine
    manager._factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(LifecycleRepository, "_session_manager", manager)
    yield LifecycleRepository(), manager
    engine.dispose()


def test_in_library_statistics_groups_timestamp_dates(lifecycle_repo):
    repo, manager = lifecycle_repo
    now = datetime.now()
    old = now - timedelta(days=5)
    with manager.session_scope() as db:
        db.add_all(
            [
                _lifecycle("movie-1", created_at=now),
                _lifecycle("tv-1", media_type="tv", season=1, episode=1, created_at=now),
                _lifecycle("tv-1", media_type="tv", season=1, episode=2, created_at=now),
                _lifecycle("movie-old", created_at=old),
            ]
        )

    stats = repo.get_in_library_statistics(2)

    assert stats[now.date().isoformat()] == {"movie": 1, "tv": 2, "anime": 0}
    assert old.date().isoformat() not in stats


def test_lifecycle_statistics_queries_compile_for_postgresql(lifecycle_repo):
    repo, manager = lifecycle_repo
    with manager.session_scope() as db:
        daily = LifecycleRepository._in_library_daily_query(db, datetime.now())
        daily_sql = str(daily.statement.compile(dialect=postgresql.dialect()))
        series = LifecycleRepository._in_library_series_query(db, datetime.now())
        series_sql = str(series.statement.compile(dialect=postgresql.dialect()))

    assert "date(" in daily_sql.lower()
    assert "created_at" in daily_sql.lower()
    assert "substr(" not in daily_sql.lower()
    assert "substr(" not in series_sql.lower()
    assert "min(" in series_sql.lower()
    assert "created_at" in series_sql.lower()


def test_in_library_series_statistics_uses_first_seen_date(lifecycle_repo):
    repo, manager = lifecycle_repo
    today = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    with manager.session_scope() as db:
        db.add_all(
            [
                _lifecycle("series-new", media_type="tv", season=1, episode=1, created_at=today),
                _lifecycle("series-new", media_type="tv", season=1, episode=2, created_at=today),
                _lifecycle("series-old", media_type="tv", season=1, episode=1, created_at=yesterday),
                _lifecycle(
                    "series-historical",
                    media_type="tv",
                    season=1,
                    episode=1,
                    created_at=today - timedelta(days=60),
                ),
                _lifecycle("series-historical", media_type="tv", season=1, episode=2, created_at=today),
            ]
        )

    rows = repo.get_in_library_series_statistics(30)

    assert rows == [
        (yesterday.date().isoformat(), 1),
        (today.date().isoformat(), 1),
    ]


def test_record_event_retries_once_after_integrity_error(lifecycle_repo, monkeypatch):
    repo, manager = lifecycle_repo
    original = LifecycleRepository._apply_snapshot
    calls = 0

    def racing_apply(self, db, event, snapshot):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise IntegrityError("INSERT", {}, Exception("duplicate lifecycle row"))
        return original(self, db, event, snapshot)

    monkeypatch.setattr(LifecycleRepository, "_apply_snapshot", racing_apply)
    event = _event()
    snapshot = _snapshot()

    assert repo.record_event(event, snapshot) is True
    assert calls == 2
    with manager.session_scope() as db:
        assert db.query(MediaLifecycle).count() == 1
        assert db.query(MediaLifecycleEvent).filter(MediaLifecycleEvent.EVENT_KEY == event.EVENT_KEY).count() == 1


def test_record_event_reraises_when_retry_also_conflicts(lifecycle_repo, monkeypatch):
    repo, _manager = lifecycle_repo
    calls = 0

    def always_conflict(_self, _db, _event, _snapshot):
        nonlocal calls
        calls += 1
        raise IntegrityError("INSERT", {}, Exception("duplicate lifecycle row"))

    monkeypatch.setattr(LifecycleRepository, "_apply_snapshot", always_conflict)

    with pytest.raises(IntegrityError):
        repo.record_event(_event(), _snapshot())
    assert calls == 2
