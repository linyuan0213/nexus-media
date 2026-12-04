"""drop legacy transfer tables

Revision ID: aa3c0482e7f0
Revises: ed3fbc920633
Create Date: 2026-11-23 20:13:28.221038

账本回填完成后显式删除旧表。降级只重建空表结构，
不恢复旧数据（数据已迁移到 TRANSFER_LEDGER / TRANSFER_EVENT）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "aa3c0482e7f0"
down_revision = "ed3fbc920633"
branch_labels = None
depends_on = None

_LEGACY_TABLES = ("TRANSFER_HISTORY", "TRANSFER_BLACKLIST", "SYNC_HISTORY")


def _has_table(bind, name: str) -> bool:
    return name in sa.inspect(bind).get_table_names()


def _index_names(bind, table: str) -> set[str]:
    if not _has_table(bind, table):
        return set()
    return {index["name"] for index in sa.inspect(bind).get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    # 旧表可能已被人工清理；只在存在时删除。
    for table in _LEGACY_TABLES:
        if _has_table(bind, table):
            op.drop_table(table)


def downgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "TRANSFER_HISTORY"):
        op.create_table(
            "TRANSFER_HISTORY",
            sa.Column("ID", sa.Integer(), primary_key=True),
            sa.Column("MODE", sa.String(length=255), nullable=False),
            sa.Column("TYPE", sa.String(length=255), nullable=False),
            sa.Column("CATEGORY", sa.String(length=255), nullable=False),
            sa.Column("TMDBID", sa.Integer(), nullable=False),
            sa.Column("TITLE", sa.String(length=255), nullable=False),
            sa.Column("YEAR", sa.String(length=255), nullable=False),
            sa.Column("SEASON_EPISODE", sa.String(length=255), nullable=False),
            sa.Column("SEASON_NUMBER", sa.Integer(), nullable=True),
            sa.Column("EPISODE_NUMBER", sa.Integer(), nullable=True),
            sa.Column("EPISODE_END", sa.Integer(), nullable=True),
            sa.Column("SOURCE", sa.String(length=255), nullable=False),
            sa.Column("SOURCE_PATH", sa.String(length=512), nullable=False),
            sa.Column("SOURCE_FILENAME", sa.String(length=255), nullable=False),
            sa.Column("DEST", sa.String(length=255), nullable=False),
            sa.Column("DEST_PATH", sa.String(length=255), nullable=False),
            sa.Column("DEST_FILENAME", sa.String(length=255), nullable=False),
            sa.Column("POSTER", sa.String(length=1024), nullable=True),
            sa.Column("DST_BACKEND", sa.String(length=64), nullable=True),
            sa.Column("DATE", sa.String(length=20), nullable=False),
            sa.Column("IDENTITY_ID", sa.String(length=26), nullable=True),
            sa.Column("SERIES_KEY", sa.String(length=64), nullable=True),
            sa.Column("ANCHOR_PROVIDER", sa.String(length=64), nullable=True),
            sa.Column("ANCHOR_EXTERNAL_ID", sa.String(length=255), nullable=True),
            sa.Column("CONTENT_PROFILE", sa.String(length=64), nullable=True),
            sa.Column("SOURCE_STATE", sa.String(length=16), nullable=True),
            sa.Column("SOURCE_DELETED_AT", sa.String(length=20), nullable=True),
            sa.Column("DEST_STATE", sa.String(length=16), nullable=True),
            sa.Column("DEST_DELETED_AT", sa.String(length=20), nullable=True),
            sa.Column("FILES_CHECKED_AT", sa.String(length=20), nullable=True),
        )
    indexes = _index_names(bind, "TRANSFER_HISTORY")
    for name, columns, unique, length in (
        ("INDX_TRANSFER_HISTORY_SOURCE", ["SOURCE_PATH", "SOURCE_FILENAME"], False, None),
        ("INDX_TRANSFER_HISTORY_TMDBID", ["TMDBID"], False, None),
        ("INDX_TRANSFER_HISTORY_DEST", ["DEST_PATH", "DEST_FILENAME"], False, None),
        (
            "uq_transfer_history_source_dest_backend",
            ["SOURCE_PATH", "SOURCE_FILENAME", "DEST_PATH", "DEST_FILENAME", "DST_BACKEND"],
            True,
            {
                "SOURCE_PATH": 128,
                "SOURCE_FILENAME": 128,
                "DEST_PATH": 128,
                "DEST_FILENAME": 128,
                "DST_BACKEND": 64,
            },
        ),
    ):
        if name in indexes:
            continue
        if length:
            op.create_index(
                name,
                "TRANSFER_HISTORY",
                columns,
                unique=unique,
                mysql_length=length,
            )
        else:
            op.create_index(name, "TRANSFER_HISTORY", columns, unique=unique)

    if not _has_table(bind, "TRANSFER_BLACKLIST"):
        op.create_table(
            "TRANSFER_BLACKLIST",
            sa.Column("ID", sa.Integer(), primary_key=True),
            sa.Column("PATH", sa.String(length=512), nullable=False),
        )
    if "uq_TRANSFER_BLACKLIST_PATH" not in _index_names(bind, "TRANSFER_BLACKLIST"):
        op.create_index("uq_TRANSFER_BLACKLIST_PATH", "TRANSFER_BLACKLIST", ["PATH"], unique=True)

    if not _has_table(bind, "SYNC_HISTORY"):
        op.create_table(
            "SYNC_HISTORY",
            sa.Column("ID", sa.Integer(), primary_key=True),
            sa.Column("SYNC_KEY", sa.String(length=64), nullable=False),
            sa.Column("PATH", sa.String(length=512), nullable=False),
            sa.Column("SRC", sa.String(length=255), nullable=False),
            sa.Column("DEST", sa.String(length=255), nullable=False),
        )
    if "uq_SYNC_HISTORY_KEY" not in _index_names(bind, "SYNC_HISTORY"):
        op.create_index("uq_SYNC_HISTORY_KEY", "SYNC_HISTORY", ["SYNC_KEY"], unique=True)
