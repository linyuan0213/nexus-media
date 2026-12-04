"""账本历史列表/统计/删除 ID 的仓储测试."""

import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import TRANSFEREVENT, TRANSFERLEDGER, Base
from app.db.repositories.transfer_repo_adapter import TransferHistoryRepositoryAdapter
from app.db.repositories.transfer_repository import TransferRepository
from app.db.session import SessionManager
from app.domain.entities.transfer import TransferHistoryEntity
from app.utils.transfer_ledger import decode_ledger_id, encode_ledger_id, ledger_key


@pytest.fixture
def repo():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    manager = SessionManager()
    manager._engine = engine
    manager._factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    old_manager = TransferRepository._session_manager
    TransferRepository._session_manager = manager
    try:
        yield TransferRepository()
    finally:
        TransferRepository._session_manager = old_manager
        engine.dispose()


def _add_ledger(
    repo: TransferRepository,
    *,
    index: int,
    title: str = "Title",
    filename: str = "E01.mkv",
    media_type: str = "tv",
    identity: str | None = "id-1",
    origin: str = "transfer",
    last_at: str = "2024-01-01 10:00:00",
    first_at: str = "2024-01-01 10:00:00",
    purged_at: str | None = None,
    source_state: str = "present",
    dest_state: str = "present",
) -> int:
    with repo.session() as db:
        row = TRANSFERLEDGER(
            LEDGER_KEY=ledger_key("test", str(index)),
            SOURCE_KEY=ledger_key("src", str(index)),
            DEST_KEY=ledger_key("dst", str(index)),
            SOURCE_PATH="/src",
            SOURCE_FILENAME=filename,
            SOURCE_BACKEND="local",
            DEST_PATH="/lib",
            DEST_FILENAME=filename,
            DEST_BACKEND="local",
            ORIGIN=origin,
            MODE="link",
            MEDIA_TYPE=media_type,
            TITLE=title,
            YEAR="2024",
            TMDBID=index,
            IDENTITY_ID=identity,
            SEASON_NUMBER=1,
            EPISODE_NUMBER=index,
            SOURCE_STATE=source_state,
            DEST_STATE=dest_state,
            FIRST_AT=first_at,
            LAST_AT=last_at,
            PURGED_AT=purged_at,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.ID


class TestLedgerHistoryQuery:
    def test_available_false_when_empty(self, repo):
        assert repo.ledger_history_available() is False

    def test_available_ignores_sync_and_purged(self, repo):
        _add_ledger(repo, index=1, origin="directory_sync")
        _add_ledger(repo, index=2, purged_at="2024-01-02 00:00:00")
        assert repo.ledger_history_available() is False

    def test_available_true_with_transfer(self, repo):
        _add_ledger(repo, index=1)
        assert repo.ledger_history_available() is True

    def test_search_type_and_pagination(self, repo):
        _add_ledger(repo, index=1, title="Alpha", filename="Alpha.E01.mkv", media_type="tv", last_at="2024-01-03")
        _add_ledger(repo, index=2, title="Alpha", filename="Alpha.E02.mkv", media_type="movie", last_at="2024-01-04")
        _add_ledger(repo, index=3, title="Beta", filename="Beta.E01.mkv", media_type="tv", last_at="2024-01-05")
        _add_ledger(repo, index=4, title="Purged", filename="Purged.E01.mkv", media_type="tv", purged_at="2024-01-06")
        _add_ledger(repo, index=5, title="Sync", filename="Sync.E01.mkv", media_type="tv", origin="directory_sync")

        total, rows = repo.get_ledger_history("Alpha", 1, 10, media_type="tv")
        assert total == 1
        assert [row.SOURCE_FILENAME for row in rows] == ["Alpha.E01.mkv"]

        total, rows = repo.get_ledger_history(None, 2, 2)
        assert total == 3
        assert [row.TITLE for row in rows] == ["Alpha"]

    def test_ledger_info_by_id_and_purge(self, repo):
        ledger_id = _add_ledger(repo, index=1)
        assert repo.get_ledger_info_by_id(ledger_id).TITLE == "Title"

        assert repo.purge_ledger_by_id(ledger_id, "2024-02-01 00:00:00") is True
        assert repo.get_ledger_info_by_id(ledger_id).PURGED_AT == "2024-02-01 00:00:00"
        with repo.session() as db:
            assert db.query(TRANSFEREVENT).filter(TRANSFEREVENT.EVENT_TYPE == "record.purged").count() == 1

    def test_purge_all_only_hides_transfer_rows(self, repo):
        first = _add_ledger(repo, index=1)
        second = _add_ledger(repo, index=2)
        sync = _add_ledger(repo, index=3, origin="directory_sync")

        assert repo.purge_all_ledger_history("2024-02-01 00:00:00") == 2

        assert repo.get_ledger_info_by_id(first).PURGED_AT == "2024-02-01 00:00:00"
        assert repo.get_ledger_info_by_id(second).PURGED_AT == "2024-02-01 00:00:00"
        assert repo.get_ledger_info_by_id(sync).PURGED_AT is None
        assert repo.ledger_history_available() is False

    def test_update_file_state_by_id_keeps_other_rows(self, repo):
        first = _add_ledger(repo, index=1)
        second = _add_ledger(repo, index=2)

        repo.update_ledger_file_state_by_id(first, "dest", "deleted", "2024-02-01 00:00:00", user_deleted=True)

        assert repo.get_ledger_info_by_id(first).DEST_STATE == "deleted"
        assert repo.get_ledger_info_by_id(second).DEST_STATE == "present"
        assert repo.get_ledger_info_by_id(first).USER_DELETED_DEST_AT == "2024-02-01 00:00:00"


class TestLedgerStatistics:
    def test_statistics_excludes_sync_by_default(self, repo):
        _add_ledger(repo, index=1, media_type="movie", last_at="2024-01-01 10:00:00")
        _add_ledger(repo, index=2, media_type="tv", last_at="2024-01-01 11:00:00")
        _add_ledger(repo, index=3, media_type="tv", origin="directory_sync", last_at="2024-01-01 12:00:00")
        _add_ledger(repo, index=4, media_type="tv", purged_at="2024-01-01 13:00:00")

        assert sorted(repo.get_ledger_statistics(days=0)) == [("movie", "2024-01-01", 1), ("tv", "2024-01-01", 1)]
        assert ("tv", "2024-01-01", 2) in repo.get_ledger_statistics(days=0, include_sync=True)

    def test_series_statistics_counts_first_day_per_identity(self, repo):
        _add_ledger(repo, index=1, identity="id-1", first_at="2024-01-01 10:00:00")
        _add_ledger(repo, index=2, identity="id-1", first_at="2024-01-01 11:00:00")
        _add_ledger(repo, index=3, identity="id-2", first_at="2024-01-02 10:00:00")
        _add_ledger(repo, index=4, identity="id-3", media_type="movie", first_at="2024-01-02 10:00:00")

        assert repo.get_ledger_series_statistics(days=0) == [("2024-01-01", 1), ("2024-01-02", 1)]


class TestLedgerEntityMapping:
    def test_entity_uses_offset_id_and_display_season(self, repo):
        ledger_id = _add_ledger(repo, index=1, filename="Show.S01E02.mkv")
        entity = TransferHistoryEntity.from_ledger(repo.get_ledger_info_by_id(ledger_id))

        assert entity is not None
        assert entity.id == encode_ledger_id(ledger_id)
        assert decode_ledger_id(entity.id) == ledger_id
        assert entity.season_episode == "S01 E01"
        assert entity.dest_path == os.path.normpath("/lib")

    def test_adapter_resolves_ledger_public_id(self, repo):
        ledger_id = _add_ledger(repo, index=1, title="LedgerTitle")
        adapter = TransferHistoryRepositoryAdapter(repo)

        entity = adapter.get_transfer_info_by_id(encode_ledger_id(ledger_id))

        assert entity is not None
        assert entity.id == encode_ledger_id(ledger_id)
        assert entity.title == "LedgerTitle"

    def test_checked_at_maps_from_ledger(self, repo):
        ledger_id = _add_ledger(repo, index=1)
        repo.update_ledger_checked_at(ledger_id, "2024-02-01 00:00:00")
        entity = TransferHistoryEntity.from_ledger(repo.get_ledger_info_by_id(ledger_id))
        assert entity is not None
        assert entity.files_checked_at == "2024-02-01 00:00:00"
