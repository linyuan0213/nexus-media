"""TransferHistoryService 账本唯一读源测试."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.domain.entities.transfer import TransferHistoryEntity
from app.services.transfer_history_service import TransferHistoryService
from app.utils.transfer_ledger import encode_ledger_id


def _ledger_entity() -> TransferHistoryEntity:
    entity = TransferHistoryEntity.from_ledger(
        SimpleNamespace(
            ID=7,
            MODE="link",
            MEDIA_TYPE="movie",
            CATEGORY="movie",
            TMDBID=1,
            TITLE="Ledger Movie",
            YEAR="2024",
            SEASON_NUMBER=None,
            EPISODE_NUMBER=None,
            EPISODE_END=None,
            SOURCE_PATH="/src",
            SOURCE_FILENAME="movie.mkv",
            DEST_PATH="/lib",
            DEST_FILENAME="movie.mkv",
            DEST_BACKEND="local",
            ORIGIN="transfer",
            POSTER=None,
            SOURCE="",
            LAST_AT="2024-01-01 10:00:00",
            FIRST_AT="2024-01-01 10:00:00",
            FILES_CHECKED_AT=None,
            IDENTITY_ID="id-1",
            ANCHOR_PROVIDER="tmdb",
            ANCHOR_EXTERNAL_ID="1",
            CONTENT_PROFILE="movie",
            SOURCE_STATE="present",
            SOURCE_DELETED_AT=None,
            DEST_STATE="present",
            DEST_DELETED_AT=None,
        )
    )
    assert entity is not None
    return entity


@pytest.fixture
def mock_filetransfer():
    return MagicMock()


@pytest.fixture
def service(mock_filetransfer):
    svc = TransferHistoryService(
        filetransfer=mock_filetransfer,
        sync_service=MagicMock(),
        cache_ttl=30,
    )
    svc._cache.clear()
    return svc


class TestHistoryPageLedgerRead:
    def test_always_reads_ledger(self, service, mock_filetransfer):
        mock_filetransfer.get_ledger_history.return_value = (1, [_ledger_entity()])

        result = service.get_transfer_history_page("", 1, 20)

        mock_filetransfer.get_ledger_history.assert_called_once_with("", 1, 20, None)
        mock_filetransfer.get_transfer_history.assert_not_called()
        assert result.total == 1
        item = result.result[0]
        assert item["ID"] == encode_ledger_id(7)
        assert item["TITLE"] == "Ledger Movie"
        assert item["CATEGORY"] == "movie"
        assert item["SYNC_MODE"] == "link"
        assert item["CAPABILITIES"]["delete_record"] is True

    def test_empty_ledger(self, service, mock_filetransfer):
        mock_filetransfer.get_ledger_history.return_value = (0, [])

        result = service.get_transfer_history_page("", 1, 20)

        assert result.total == 0
        mock_filetransfer.get_transfer_history.assert_not_called()

    def test_ledger_poster_written_back(self, service, mock_filetransfer, monkeypatch):
        mock_filetransfer.get_ledger_history.return_value = (1, [_ledger_entity()])
        monkeypatch.setattr(service, "_resolve_poster", lambda history: "https://img.example/p.jpg")

        result = service.get_transfer_history_page("", 1, 20)

        mock_filetransfer.update_transfer_history_poster.assert_called_once_with(
            encode_ledger_id(7), "https://img.example/p.jpg"
        )
        assert result.result[0]["image"] == "https://img.example/p.jpg"


class TestStatisticsSource:
    def test_transfer_scope_uses_ledger(self, service, mock_filetransfer):
        mock_filetransfer.get_ledger_statistics.return_value = [("movie", "2024-01-01", 5)]
        mock_filetransfer.get_ledger_series_statistics.return_value = [("2024-01-01", 2)]

        result = service.get_transfer_statistics(days=7, scope="transfer")

        assert result["labels"] == ["2024-01-01"]
        assert result["movie_nums"] == [5]
        assert result["tv_series_nums"] == [2]
        mock_filetransfer.get_transfer_statistics.assert_not_called()
        mock_filetransfer.get_transfer_series_statistics.assert_not_called()

    def test_lifecycle_scope_only_uses_lifecycle(self, service, mock_filetransfer):
        service._lifecycle_repo = MagicMock()
        service._lifecycle_repo.get_in_library_statistics.return_value = {
            "2024-01-01": {"movie": 2, "tv": 1, "anime": 0}
        }
        service._lifecycle_repo.get_in_library_series_statistics.return_value = [("2024-01-01", 1)]

        result = service.get_transfer_statistics(days=7, scope="lifecycle")

        assert result["movie_nums"] == [2]
        assert result["tv_nums"] == [1]
        assert result["tv_series_nums"] == [1]
        mock_filetransfer.get_ledger_statistics.assert_not_called()

    def test_clear_history_purges_ledger_and_markers(self, service, mock_filetransfer):
        service.clear_history()
        mock_filetransfer.purge_all_ledger_history.assert_called_once()
        mock_filetransfer.truncate_transfer_blacklist.assert_called_once()
        mock_filetransfer.delete_transfer.assert_not_called()
