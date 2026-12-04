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
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def _column_names(bind, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _sync_key(path: str, src: str, dest: str) -> str:
    raw = "\x1f".join((os.path.normpath(path), os.path.normpath(src), os.path.normpath(dest)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def upgrade() -> None:
    bind = op.get_bind()
    # 旧数据统一本地后端，避免 NULL 在后端判重时绕过唯一键。
    op.execute("UPDATE TRANSFER_HISTORY SET DST_BACKEND = 'local' WHERE DST_BACKEND IS NULL")
    # 建唯一索引前先清理历史重复。
    op.execute(
        "DELETE FROM TRANSFER_BLACKLIST WHERE ID NOT IN "
        "(SELECT keep_id FROM (SELECT MIN(ID) AS keep_id FROM TRANSFER_BLACKLIST GROUP BY PATH) t)"
    )
    op.execute(
        "DELETE FROM SYNC_HISTORY WHERE ID NOT IN "
        "(SELECT keep_id FROM (SELECT MIN(ID) AS keep_id FROM SYNC_HISTORY GROUP BY PATH, SRC, DEST) t)"
    )

    blacklist_indexes = _index_names(bind, "TRANSFER_BLACKLIST")
    if "ix_TRANSFER_BLACKLIST_PATH" in blacklist_indexes:
        op.drop_index("ix_TRANSFER_BLACKLIST_PATH", table_name="TRANSFER_BLACKLIST")
    if "uq_TRANSFER_BLACKLIST_PATH" not in blacklist_indexes:
        op.create_index("uq_TRANSFER_BLACKLIST_PATH", "TRANSFER_BLACKLIST", ["PATH"], unique=True)

    sync_indexes = _index_names(bind, "SYNC_HISTORY")
    if "ix_SYNC_HISTORY_PATH" in sync_indexes:
        op.drop_index("ix_SYNC_HISTORY_PATH", table_name="SYNC_HISTORY")
    if "uq_SYNC_HISTORY_PATH_SRC_DEST" in sync_indexes:
        op.drop_index("uq_SYNC_HISTORY_PATH_SRC_DEST", table_name="SYNC_HISTORY")

    if "SYNC_KEY" not in _column_names(bind, "SYNC_HISTORY"):
        op.add_column("SYNC_HISTORY", sa.Column("SYNC_KEY", sa.String(length=64), nullable=True))
        rows = bind.execute(sa.text("SELECT ID, PATH, SRC, DEST FROM SYNC_HISTORY")).fetchall()
        for row_id, path, src, dest in rows:
            bind.execute(
                sa.text("UPDATE SYNC_HISTORY SET SYNC_KEY = :key WHERE ID = :id"),
                {"key": _sync_key(str(path or ""), str(src or ""), str(dest or "")), "id": row_id},
            )
        with op.batch_alter_table("SYNC_HISTORY") as batch:
            batch.alter_column("SYNC_KEY", existing_type=sa.String(length=64), nullable=False)

    sync_indexes = _index_names(bind, "SYNC_HISTORY")
    if "uq_SYNC_HISTORY_KEY" not in sync_indexes:
        op.create_index("uq_SYNC_HISTORY_KEY", "SYNC_HISTORY", ["SYNC_KEY"], unique=True)


def downgrade() -> None:
    bind = op.get_bind()
    sync_indexes = _index_names(bind, "SYNC_HISTORY")
    if "uq_SYNC_HISTORY_KEY" in sync_indexes:
        op.drop_index("uq_SYNC_HISTORY_KEY", table_name="SYNC_HISTORY")
    if "SYNC_KEY" in _column_names(bind, "SYNC_HISTORY"):
        with op.batch_alter_table("SYNC_HISTORY") as batch:
            batch.drop_column("SYNC_KEY")
    if "uq_TRANSFER_BLACKLIST_PATH" in _index_names(bind, "TRANSFER_BLACKLIST"):
        op.drop_index("uq_TRANSFER_BLACKLIST_PATH", table_name="TRANSFER_BLACKLIST")
    if "ix_TRANSFER_BLACKLIST_PATH" not in _index_names(bind, "TRANSFER_BLACKLIST"):
        op.create_index("ix_TRANSFER_BLACKLIST_PATH", "TRANSFER_BLACKLIST", ["PATH"], unique=False)
    if "ix_SYNC_HISTORY_PATH" not in _index_names(bind, "SYNC_HISTORY"):
        op.create_index("ix_SYNC_HISTORY_PATH", "SYNC_HISTORY", ["PATH"], unique=False)
