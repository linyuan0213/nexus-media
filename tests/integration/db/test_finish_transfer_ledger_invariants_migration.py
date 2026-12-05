"""转移账本不变量迁移的跨方言与缺表回归测试。"""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql

_MIGRATION = "1d01dff552f1_finish_transfer_ledger_invariants"
_MIGRATION_FILE = f"{_MIGRATION}.py"

_META = sa.MetaData()
_HISTORY = sa.Table(
    "TRANSFER_HISTORY",
    _META,
    sa.Column("ID", sa.Integer, primary_key=True),
    sa.Column("DST_BACKEND", sa.String(64), nullable=True),
)
_BLACKLIST = sa.Table(
    "TRANSFER_BLACKLIST",
    _META,
    sa.Column("ID", sa.Integer, primary_key=True),
    sa.Column("PATH", sa.String(512), nullable=False),
    sa.Index("ix_TRANSFER_BLACKLIST_PATH", "PATH"),
)
_SYNC = sa.Table(
    "SYNC_HISTORY",
    _META,
    sa.Column("ID", sa.Integer, primary_key=True),
    sa.Column("PATH", sa.String(512), nullable=False),
    sa.Column("SRC", sa.String(255), nullable=False),
    sa.Column("DEST", sa.String(255), nullable=False),
    sa.Index("ix_SYNC_HISTORY_PATH", "PATH"),
)


def _migration_module():
    versions_dir = Path(__file__).resolve().parents[3] / "alembic" / "versions"
    spec = importlib.util.spec_from_file_location(f"alembic_versions_{_MIGRATION}", versions_dir / _MIGRATION_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"迁移模块加载失败: {_MIGRATION_FILE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration(conn, fn) -> None:
    module = _migration_module()
    ctx = MigrationContext.configure(conn)
    setattr(module, "op", Operations(ctx))
    fn(module)


def test_postgres_statements_quote_mixed_case_identifiers():
    module = _migration_module()
    dialect = postgresql.dialect()
    statements = {
        "TRANSFER_HISTORY": module._history_null_backend_update(),
        "TRANSFER_BLACKLIST": module._blacklist_dedupe_delete(),
        "SYNC_HISTORY": module._sync_dedupe_delete(),
    }
    for table, statement in statements.items():
        sql = str(statement.compile(dialect=dialect))
        assert f'"{table}"' in sql


def test_upgrade_skips_missing_legacy_tables():
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        _run_migration(conn, lambda module: module.upgrade())
        _run_migration(conn, lambda module: module.downgrade())
    engine.dispose()


def test_upgrade_normalizes_and_deduplicates_legacy_tables():
    engine = sa.create_engine("sqlite://")
    _META.create_all(engine)
    with engine.connect() as conn:
        conn.execute(_HISTORY.insert(), [{"ID": 1, "DST_BACKEND": None}, {"ID": 2, "DST_BACKEND": "remote"}])
        conn.execute(
            _BLACKLIST.insert(),
            [{"ID": 1, "PATH": "/a"}, {"ID": 2, "PATH": "/a"}, {"ID": 3, "PATH": "/b"}],
        )
        conn.execute(
            _SYNC.insert(),
            [
                {"ID": 1, "PATH": "/a", "SRC": "/src", "DEST": "/dst"},
                {"ID": 2, "PATH": "/a", "SRC": "/src", "DEST": "/dst"},
                {"ID": 3, "PATH": "/b", "SRC": "/src", "DEST": "/dst"},
            ],
        )

        _run_migration(conn, lambda module: module.upgrade())

        backends = dict(conn.execute(sa.select(_HISTORY.c.ID, _HISTORY.c.DST_BACKEND)).all())
        assert backends == {1: "local", 2: "remote"}
        assert conn.execute(sa.select(sa.func.count()).select_from(_BLACKLIST)).scalar_one() == 2
        assert conn.execute(sa.select(sa.func.count()).select_from(_SYNC)).scalar_one() == 2

        sync = sa.Table("SYNC_HISTORY", sa.MetaData(), autoload_with=conn)
        sync_rows = conn.execute(sa.select(sync.c.SYNC_KEY)).scalars().all()
        assert len(sync_rows) == 2
        assert all(len(value) == 64 for value in sync_rows)

        blacklist_indexes = {item["name"] for item in sa.inspect(conn).get_indexes("TRANSFER_BLACKLIST")}
        sync_indexes = {item["name"] for item in sa.inspect(conn).get_indexes("SYNC_HISTORY")}
        assert "uq_TRANSFER_BLACKLIST_PATH" in blacklist_indexes
        assert "uq_SYNC_HISTORY_KEY" in sync_indexes
    engine.dispose()
