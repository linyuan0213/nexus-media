"""订阅剧集拆分迁移的重复 RSSID 回归测试。"""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_MIGRATION = "6a5f633bb8e2_split_subscribe_tv_episodes"

_META = sa.MetaData()
_PARENTS = sa.Table(
    "SUBSCRIBE_TV_EPISODES",
    _META,
    sa.Column("ID", sa.Integer, primary_key=True),
    sa.Column("RSSID", sa.String(255), nullable=False),
    sa.Column("EPISODES", sa.Text, nullable=True),
)


def _migration_module():
    versions_dir = Path(__file__).resolve().parents[3] / "alembic" / "versions"
    spec = importlib.util.spec_from_file_location(f"alembic_versions_{_MIGRATION}", versions_dir / f"{_MIGRATION}.py")
    if spec is None or spec.loader is None:
        raise RuntimeError(f"迁移模块加载失败: {_MIGRATION}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_upgrade(conn) -> None:
    module = _migration_module()
    setattr(module, "op", Operations(MigrationContext.configure(conn)))
    module.upgrade()


def test_upgrade_dedupes_overlapping_parent_rows():
    engine = sa.create_engine("sqlite://")
    _META.create_all(engine)
    try:
        with engine.connect() as conn:
            conn.execute(
                _PARENTS.insert(),
                [
                    {"ID": 1, "RSSID": "8485", "EPISODES": "1,2,3"},
                    {"ID": 2, "RSSID": "8485", "EPISODES": "3,4,5"},
                    {"ID": 3, "RSSID": "8485", "EPISODES": "5,6"},
                    {"ID": 4, "RSSID": "9000", "EPISODES": "1"},
                ],
            )

            _run_upgrade(conn)

            items = sa.Table("SUBSCRIBE_TV_EPISODE_ITEMS", sa.MetaData(), autoload_with=conn)
            rows = conn.execute(
                sa.select(items.c.RSSID, items.c.EPISODE).order_by(items.c.RSSID, items.c.EPISODE)
            ).all()
            assert rows == [("8485", 1), ("8485", 2), ("8485", 3), ("8485", 4), ("8485", 5), ("8485", 6), ("9000", 1)]
            parent_columns = {column["name"] for column in sa.inspect(conn).get_columns("SUBSCRIBE_TV_EPISODES")}
            assert "EPISODES" not in parent_columns
    finally:
        engine.dispose()


def test_upgrade_preserves_existing_items_and_dedupes_payload():
    engine = sa.create_engine("sqlite://")
    _META.create_all(engine)
    try:
        with engine.connect() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE SUBSCRIBE_TV_EPISODE_ITEMS "
                    "(ID INTEGER PRIMARY KEY AUTOINCREMENT, RSSID VARCHAR(255) NOT NULL, EPISODE INTEGER NOT NULL)"
                )
            )
            conn.execute(
                sa.text(
                    "CREATE UNIQUE INDEX UQ_SUBSCRIBE_TV_EPISODE_ITEM ON SUBSCRIBE_TV_EPISODE_ITEMS (RSSID, EPISODE)"
                )
            )
            conn.execute(sa.text("INSERT INTO SUBSCRIBE_TV_EPISODE_ITEMS (RSSID, EPISODE) VALUES ('8485', 3)"))
            conn.execute(
                _PARENTS.insert(),
                [
                    {"ID": 1, "RSSID": "8485", "EPISODES": "1,2,3,4"},
                    {"ID": 2, "RSSID": "8485", "EPISODES": "3,4,5"},
                ],
            )

            _run_upgrade(conn)

            rows = conn.execute(
                sa.text("SELECT RSSID, EPISODE FROM SUBSCRIBE_TV_EPISODE_ITEMS ORDER BY RSSID, EPISODE")
            ).all()
            assert rows == [("8485", 1), ("8485", 2), ("8485", 3), ("8485", 4), ("8485", 5)]
    finally:
        engine.dispose()
