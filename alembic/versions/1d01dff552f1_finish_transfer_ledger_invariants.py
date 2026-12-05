"""finish transfer ledger invariants

Revision ID: 1d01dff552f1
Revises: eafe0b3a7287
Create Date: 2026-11-23 16:44:00.000000

"""

import hashlib
import os

import sqlalchemy as sa

from alembic import op

revision = "1d01dff552f1"
down_revision = "eafe0b3a7287"
branch_labels = None
depends_on = None


def _index_names(bind, table: str) -> set[str]:
    if not _has_table(bind, table):
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def _column_names(bind, table: str) -> set[str]:
    if not _has_table(bind, table):
        return set()
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _has_table(bind, table: str) -> bool:
    return table in sa.inspect(bind).get_table_names()


def _sync_key(path: str, src: str, dest: str) -> str:
    raw = "\x1f".join((os.path.normpath(path), os.path.normpath(src), os.path.normpath(dest)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _history_null_backend_update():
    history = sa.table("TRANSFER_HISTORY", sa.column("DST_BACKEND"))
    return history.update().where(history.c.DST_BACKEND.is_(None)).values(DST_BACKEND="local")


def _blacklist_dedupe_delete():
    blacklist = sa.table("TRANSFER_BLACKLIST", sa.column("ID"), sa.column("PATH"))
    keep_ids = sa.select(sa.func.min(blacklist.c.ID).label("keep_id")).group_by(blacklist.c.PATH).subquery("t")
    return blacklist.delete().where(blacklist.c.ID.not_in(sa.select(keep_ids.c.keep_id)))


def _sync_dedupe_delete():
    sync = sa.table(
        "SYNC_HISTORY",
        sa.column("ID"),
        sa.column("PATH"),
        sa.column("SRC"),
        sa.column("DEST"),
    )
    keep_ids = (
        sa.select(sa.func.min(sync.c.ID).label("keep_id")).group_by(sync.c.PATH, sync.c.SRC, sync.c.DEST).subquery("t")
    )
    return sync.delete().where(sync.c.ID.not_in(sa.select(keep_ids.c.keep_id)))


def upgrade() -> None:
    bind = op.get_bind()
    # 旧数据统一本地后端，避免 NULL 在后端判重时绕过唯一键。
    if _has_table(bind, "TRANSFER_HISTORY"):
        bind.execute(_history_null_backend_update())
    # 建唯一索引前先清理历史重复。
    if _has_table(bind, "TRANSFER_BLACKLIST"):
        bind.execute(_blacklist_dedupe_delete())
        blacklist_indexes = _index_names(bind, "TRANSFER_BLACKLIST")
        if "ix_TRANSFER_BLACKLIST_PATH" in blacklist_indexes:
            op.drop_index("ix_TRANSFER_BLACKLIST_PATH", table_name="TRANSFER_BLACKLIST")
        if "uq_TRANSFER_BLACKLIST_PATH" not in blacklist_indexes:
            op.create_index("uq_TRANSFER_BLACKLIST_PATH", "TRANSFER_BLACKLIST", ["PATH"], unique=True)

    if _has_table(bind, "SYNC_HISTORY"):
        bind.execute(_sync_dedupe_delete())
        sync_indexes = _index_names(bind, "SYNC_HISTORY")
        if "ix_SYNC_HISTORY_PATH" in sync_indexes:
            op.drop_index("ix_SYNC_HISTORY_PATH", table_name="SYNC_HISTORY")
        if "uq_SYNC_HISTORY_PATH_SRC_DEST" in sync_indexes:
            op.drop_index("uq_SYNC_HISTORY_PATH_SRC_DEST", table_name="SYNC_HISTORY")

        if "SYNC_KEY" not in _column_names(bind, "SYNC_HISTORY"):
            op.add_column("SYNC_HISTORY", sa.Column("SYNC_KEY", sa.String(length=64), nullable=True))
            sync = sa.table(
                "SYNC_HISTORY",
                sa.column("ID"),
                sa.column("PATH"),
                sa.column("SRC"),
                sa.column("DEST"),
                sa.column("SYNC_KEY"),
            )
            rows = bind.execute(sa.select(sync.c.ID, sync.c.PATH, sync.c.SRC, sync.c.DEST)).fetchall()
            for row_id, path, src, dest in rows:
                bind.execute(
                    sync.update()
                    .where(sync.c.ID == row_id)
                    .values(SYNC_KEY=_sync_key(str(path or ""), str(src or ""), str(dest or "")))
                )
            with op.batch_alter_table("SYNC_HISTORY") as batch:
                batch.alter_column("SYNC_KEY", existing_type=sa.String(length=64), nullable=False)

        sync_indexes = _index_names(bind, "SYNC_HISTORY")
        if "uq_SYNC_HISTORY_KEY" not in sync_indexes:
            op.create_index("uq_SYNC_HISTORY_KEY", "SYNC_HISTORY", ["SYNC_KEY"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "SYNC_HISTORY"):
        sync_indexes = _index_names(bind, "SYNC_HISTORY")
        if "uq_SYNC_HISTORY_KEY" in sync_indexes:
            op.drop_index("uq_SYNC_HISTORY_KEY", table_name="SYNC_HISTORY")
        if "SYNC_KEY" in _column_names(bind, "SYNC_HISTORY"):
            with op.batch_alter_table("SYNC_HISTORY") as batch:
                batch.drop_column("SYNC_KEY")
        if "ix_SYNC_HISTORY_PATH" not in _index_names(bind, "SYNC_HISTORY"):
            op.create_index("ix_SYNC_HISTORY_PATH", "SYNC_HISTORY", ["PATH"], unique=False)
    if _has_table(bind, "TRANSFER_BLACKLIST"):
        if "uq_TRANSFER_BLACKLIST_PATH" in _index_names(bind, "TRANSFER_BLACKLIST"):
            op.drop_index("uq_TRANSFER_BLACKLIST_PATH", table_name="TRANSFER_BLACKLIST")
        if "ix_TRANSFER_BLACKLIST_PATH" not in _index_names(bind, "TRANSFER_BLACKLIST"):
            op.create_index("ix_TRANSFER_BLACKLIST_PATH", "TRANSFER_BLACKLIST", ["PATH"], unique=False)
