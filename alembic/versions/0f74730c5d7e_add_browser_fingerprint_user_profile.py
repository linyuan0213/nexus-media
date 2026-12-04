"""add browser fingerprint user profile

Revision ID: 0f74730c5d7e
Revises: aa3c0482e7f0
Create Date: 2026-11-24 10:15:29.905719

用户指纹画像绑定表：每个用户各自保存画像快照，站点按 fingerprint_source
策略选择节点基线/用户画像，避免全局覆盖。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0f74730c5d7e"
down_revision = "aa3c0482e7f0"
branch_labels = None
depends_on = None


def _has_table(bind, name: str) -> bool:
    return name in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind, "BROWSER_FP_USER_PROFILE"):
        return
    op.create_table(
        "BROWSER_FP_USER_PROFILE",
        sa.Column("ID", sa.Integer(), primary_key=True),
        sa.Column("USER_ID", sa.Integer(), nullable=False),
        sa.Column("PROFILE_ID", sa.String(length=128), nullable=False),
        sa.Column("PLATFORM", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("FINGERPRINT", sa.Text(), nullable=False),
        sa.Column("ACTIVE", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("CREATED_AT", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("UPDATED_AT", sa.String(length=32), nullable=False, server_default=""),
        sa.UniqueConstraint("PROFILE_ID", name="UN_BROWSER_FP_PROFILE_ID"),
    )
    op.create_index(
        "ix_BROWSER_FP_USER_PROFILE_USER_ID",
        "BROWSER_FP_USER_PROFILE",
        ["USER_ID"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "BROWSER_FP_USER_PROFILE"):
        return
    op.drop_index("ix_BROWSER_FP_USER_PROFILE_USER_ID", table_name="BROWSER_FP_USER_PROFILE")
    op.drop_table("BROWSER_FP_USER_PROFILE")
