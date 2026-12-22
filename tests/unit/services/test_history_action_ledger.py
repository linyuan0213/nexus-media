"""识别历史删除/文件状态在账本 ID 下的行为测试."""

import os
from unittest.mock import MagicMock

import pytest

from app.domain.entities.transfer import TransferHistoryEntity
from app.services.transfer.history_action_service import HistoryActionService
from app.services.transfer.history_manager import TransferHistoryManager
from app.utils.transfer_ledger import decode_ledger_id, encode_ledger_id


def _ledger_entity(tmp_path) -> TransferHistoryEntity:
    return TransferHistoryEntity(
        id=encode_ledger_id(42),
        mode="link",
        media_type="movie",
        category="",
        tmdb_id=1,
        title="Movie",
        year="2024",
        season_episode="",
        source="",
        source_path=str(tmp_path),
        source_filename="source.mkv",
        dest=str(tmp_path / "library"),
        dest_path=str(tmp_path / "library"),
        dest_filename="dest.mkv",
        date="2024-01-01 00:00:00",
        dst_backend="local",
        source_state="present",
        dest_state="present",
    )


@pytest.fixture
def history():
    return MagicMock()


@pytest.fixture
def service(history, tmp_path):
    return HistoryActionService(history, MagicMock(), MagicMock())


class TestLedgerDeleteRecords:
    def test_ledger_id_only_purges_ledger_row(self, service, history):
        record = TypeLedgerRecordFactory.build()
        history.get_transfer_info_by_id.side_effect = lambda logid: record if int(logid) == record.id else None

        result = service.delete_records([record.id])

        assert result[0]["status"] == "deleted"
        history.purge_ledger_by_id.assert_called_once()
        history.purge_ledger_by_dest.assert_not_called()
        history.delete_transfer_logs.assert_not_called()
        history.delete_transfer_blacklist.assert_not_called()

    def test_legacy_id_keeps_old_delete_path(self, service, history):
        record = MagicMock()
        record.ID = 3
        record.SOURCE_PATH = "/src"
        record.SOURCE_FILENAME = "a.mkv"
        record.DEST_PATH = "/lib"
        record.DEST_FILENAME = "a.mkv"
        history.get_transfer_info_by_id.side_effect = lambda logid: record if int(logid) == 3 else None

        result = service.delete_records([3])

        assert result[0]["status"] == "deleted"
        history.purge_ledger_by_id.assert_not_called()
        purge_args = history.purge_ledger_by_dest.call_args.args
        assert purge_args[:2] == ("/lib", "a.mkv")
        history.delete_transfer_logs.assert_called_once_with([3])
        history.delete_transfer_blacklist.assert_called_once_with(os.path.join("/src", "a.mkv"))

    def test_missing_id_skipped(self, service, history):
        history.get_transfer_info_by_id.return_value = None
        result = service.delete_records([99])
        assert result == [{"id": 99, "status": "skipped", "message": "记录不存在"}]

    def test_delete_records_with_real_manager_purges_with_timestamp(self, tmp_path):
        record = _ledger_entity(tmp_path)
        repo = MagicMock()
        repo.get_transfer_info_by_id.return_value = record
        manager = TransferHistoryManager(transfer_repo=repo)
        service = HistoryActionService(manager, MagicMock(), MagicMock())

        result = service.delete_records([record.id])

        assert result[0]["status"] == "deleted"
        repo.purge_ledger_by_id.assert_called_once()
        raw_id, purged_at = repo.purge_ledger_by_id.call_args.args
        assert raw_id == 42
        assert isinstance(purged_at, str) and purged_at

    def test_delete_legacy_record_with_real_manager_passes_timestamp(self):
        record = MagicMock()
        record.ID = 3
        record.SOURCE_PATH = "/src"
        record.SOURCE_FILENAME = "a.mkv"
        record.DEST_PATH = "/lib"
        record.DEST_FILENAME = "a.mkv"
        repo = MagicMock()
        repo.get_transfer_info_by_id.return_value = record
        manager = TransferHistoryManager(transfer_repo=repo)
        service = HistoryActionService(manager, MagicMock(), MagicMock())

        result = service.delete_records([3])

        assert result[0]["status"] == "deleted"
        dest_path, dest_filename, purged_at = repo.purge_ledger_by_dest.call_args.args
        assert (dest_path, dest_filename) == ("/lib", "a.mkv")
        assert isinstance(purged_at, str) and purged_at


class TestLedgerFileState:
    def test_persist_dest_state_uses_ledger_id(self, service, history, tmp_path):
        record = _ledger_entity(tmp_path)

        service.persist_file_state(record, "dest", "deleted", "2024-02-01 00:00:00")

        history.update_ledger_file_state_by_id.assert_called_once_with(
            decode(record.id), "dest", "deleted", "2024-02-01 00:00:00", user_deleted=True
        )
        history.update_transfer_file_state.assert_not_called()
        history.update_ledger_file_state.assert_not_called()
        assert record.DEST_STATE == "deleted"

    def test_persist_source_state_uses_ledger_id(self, service, history, tmp_path):
        record = _ledger_entity(tmp_path)

        service.persist_file_state(record, "source", "missing", None)

        history.update_ledger_file_state_by_id.assert_called_once()
        assert history.update_ledger_file_state_by_id.call_args.args[:3] == (
            decode(record.id),
            "source",
            "missing",
        )
        history.update_transfer_file_state.assert_not_called()

    def test_check_files_skips_legacy_checked_at_for_ledger(self, service, history, tmp_path):
        record = _ledger_entity(tmp_path)
        source = tmp_path / "source.mkv"
        source.write_bytes(b"x")
        history.get_transfer_info_by_id.side_effect = lambda logid: record if int(logid) == record.id else None

        result = service.check_record_files([record.id], ["source"])

        assert result[0]["state"] == "present"
        history.update_ledger_file_state_by_id.assert_called_once()
        history.update_transfer_file_state.assert_not_called()


def decode(public_id: int) -> int:
    value = decode_ledger_id(public_id)
    assert value is not None
    return value


class TypeLedgerRecordFactory:
    """构造带偏移 ID 的账本实体，避免依赖数据库."""

    @staticmethod
    def build() -> TransferHistoryEntity:
        return TransferHistoryEntity(
            id=encode_ledger_id(42),
            mode="link",
            media_type="movie",
            category="",
            tmdb_id=1,
            title="Movie",
            year="2024",
            season_episode="",
            source="",
            source_path="/src",
            source_filename="a.mkv",
            dest="/lib",
            dest_path="/lib",
            dest_filename="a.mkv",
            date="2024-01-01 00:00:00",
        )
