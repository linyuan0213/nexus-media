"""插件存储 SDK 单元测试。"""

import sqlite3
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import app.plugin_framework.context as context_module
import app.plugin_sdk.storage as storage_module
from app.plugin_framework.context import PluginContext
from app.plugin_framework.sandbox import PluginSandbox
from app.plugin_sdk.storage import Migration, PluginStorage


@pytest.fixture
def store(tmp_path):
    instance = PluginStorage("demo", tmp_path / "plugins_data" / "demo")
    try:
        yield instance
    finally:
        instance.close()


def test_path_is_plugin_scoped(store):
    assert store.path.name == "storage.sqlite3"
    assert store.path.parent.name == "demo"


def test_migrate_sets_user_version_and_is_idempotent(store):
    migrations = [
        Migration(1, "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT)"),
        Migration(2, ["CREATE TABLE u(id INTEGER PRIMARY KEY)", "CREATE INDEX ix_u ON u(id)"]),
    ]
    store.migrate(migrations)
    with store.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA user_version").scalar_one() == 2
        conn.exec_driver_sql("INSERT INTO t(name) VALUES ('a')")
    store.migrate(migrations)
    with store.begin() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM t").scalar_one() == 1


def test_migrate_rejects_non_increasing_versions(store):
    with pytest.raises(ValueError):
        store.migrate([Migration(1, "CREATE TABLE t(id INTEGER)"), Migration(1, "CREATE TABLE u(id INTEGER)")])


def test_migrate_rejects_forbidden_statements(store):
    with pytest.raises(ValueError):
        store.migrate([Migration(1, "VACUUM")])
    with pytest.raises(ValueError):
        store.migrate([Migration(1, "PRAGMA journal_mode=DELETE")])


def test_migrate_rejects_code_behind_database(store):
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER)"), Migration(2, "CREATE TABLE u(id INTEGER)")])
    with pytest.raises(RuntimeError):
        store.migrate([Migration(1, "CREATE TABLE t(id INTEGER)")])


def test_begin_rolls_back_on_exception(store):
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER PRIMARY KEY)")])
    with pytest.raises(RuntimeError):
        with store.begin() as conn:
            conn.exec_driver_sql("INSERT INTO t DEFAULT VALUES")
            raise RuntimeError("boom")
    with store.begin() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM t").scalar_one() == 0


def test_begin_commits_on_success(store):
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER PRIMARY KEY)")])
    with store.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t DEFAULT VALUES")
    with store.begin() as conn:
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM t").scalar_one() == 1


def test_journal_mode_defaults_to_wal(store):
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER)")])
    with store.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one().lower() == "wal"


def test_journal_mode_can_be_delete(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_PLUGIN_STORAGE_JOURNAL", "delete")
    instance = PluginStorage("demo_delete", tmp_path / "demo_delete")
    try:
        instance.migrate([Migration(1, "CREATE TABLE t(id INTEGER)")])
        with instance.begin() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one().lower() == "delete"
    finally:
        instance.close()


def test_backup_keeps_latest_three(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "settings", SimpleNamespace(data_path=str(tmp_path / "data")))
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER PRIMARY KEY)")])
    with store.begin() as conn:
        conn.exec_driver_sql("INSERT INTO t DEFAULT VALUES")

    for _ in range(5):
        store.backup(keep=3)

    backup_dir = tmp_path / "data" / "backups" / "plugins" / "demo"
    files = sorted(backup_dir.glob("storage-*.sqlite3"))
    assert len(files) == 3
    latest = max(files, key=lambda path: path.stat().st_mtime)
    with sqlite3.connect(latest) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_backup_keep_zero_does_not_prune(store, tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "settings", SimpleNamespace(data_path=str(tmp_path / "data")))
    store.migrate([Migration(1, "CREATE TABLE t(id INTEGER)")])
    for _ in range(4):
        store.backup(keep=0)
    backup_dir = tmp_path / "data" / "backups" / "plugins" / "demo"
    assert len(list(backup_dir.glob("storage-*.sqlite3"))) == 4


def test_non_sqlite_url_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_PLUGIN_STORAGE_URL", "mysql://user:pass@localhost/db")
    instance = PluginStorage("demo_mysql", tmp_path / "demo_mysql")
    with pytest.raises(NotImplementedError):
        instance.migrate([Migration(1, "CREATE TABLE t(id INTEGER)")])


def test_context_exposes_plugin_scoped_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(context_module, "settings", SimpleNamespace(data_path=str(tmp_path)))
    closed: list[object] = []
    monkeypatch.setattr(PluginStorage, "close", lambda self: closed.append(self.path))

    ctx = PluginContext("demo")
    storage = ctx.storage

    assert isinstance(storage, PluginStorage)
    assert storage.path == tmp_path / "plugins_data" / "demo" / "storage.sqlite3"
    assert ctx.storage is storage

    ctx.close()
    assert closed == [storage.path]
    assert ctx.storage is not storage


def test_sandbox_unload_closes_context_even_when_disable_fails():
    registry = MagicMock()
    registry.get.return_value = None
    sandbox = PluginSandbox(
        registry,
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )
    ctx = MagicMock()
    instance = MagicMock()
    instance.on_disable.side_effect = RuntimeError("disable failed")
    sandbox._contexts["demo"] = ctx
    sandbox._instances["demo"] = instance

    sandbox.unload("demo", uninstalling=False)

    ctx.close.assert_called_once_with()
