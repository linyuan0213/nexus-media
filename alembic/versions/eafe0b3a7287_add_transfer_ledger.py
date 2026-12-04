"""add transfer ledger

Revision ID: eafe0b3a7287
Revises: a2694d175cde
Create Date: 2026-11-23 14:03:23.856892

"""

import sqlalchemy as sa

from alembic import op

revision = "eafe0b3a7287"
down_revision = "a2694d175cde"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "TRANSFER_LEDGER",
        sa.Column("ID", sa.Integer(), nullable=False),
        sa.Column("LEDGER_KEY", sa.String(length=64), nullable=False),
        sa.Column("SOURCE_KEY", sa.String(length=64), nullable=False),
        sa.Column("DEST_KEY", sa.String(length=64), nullable=False),
        sa.Column("SOURCE_PATH", sa.String(length=1024), nullable=False),
        sa.Column("SOURCE_FILENAME", sa.String(length=512), nullable=False),
        sa.Column("SOURCE_BACKEND", sa.String(length=64), nullable=False),
        sa.Column("DEST_PATH", sa.String(length=1024), nullable=False),
        sa.Column("DEST_FILENAME", sa.String(length=512), nullable=False),
        sa.Column("DEST_BACKEND", sa.String(length=64), nullable=False),
        sa.Column("ORIGIN", sa.String(length=32), nullable=False),
        sa.Column("MODE", sa.String(length=32), nullable=False),
        sa.Column("ROLE", sa.String(length=16), nullable=False),
        sa.Column("MEDIA_TYPE", sa.String(length=32), nullable=False),
        sa.Column("TITLE", sa.String(length=255), nullable=False),
        sa.Column("YEAR", sa.String(length=16), nullable=False),
        sa.Column("TMDBID", sa.Integer(), nullable=False),
        sa.Column("IDENTITY_ID", sa.String(length=26), nullable=True),
        sa.Column("ANCHOR_PROVIDER", sa.String(length=64), nullable=True),
        sa.Column("ANCHOR_EXTERNAL_ID", sa.String(length=255), nullable=True),
        sa.Column("CONTENT_PROFILE", sa.String(length=64), nullable=True),
        sa.Column("SEASON_NUMBER", sa.Integer(), nullable=True),
        sa.Column("EPISODE_NUMBER", sa.Integer(), nullable=True),
        sa.Column("EPISODE_END", sa.Integer(), nullable=True),
        sa.Column("SOURCE_STATE", sa.String(length=16), nullable=True),
        sa.Column("DEST_STATE", sa.String(length=16), nullable=True),
        sa.Column("USER_DELETED_DEST_AT", sa.String(length=20), nullable=True),
        sa.Column("FIRST_AT", sa.String(length=20), nullable=False),
        sa.Column("LAST_AT", sa.String(length=20), nullable=False),
        sa.Column("PLACEMENT_COUNT", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("ID"),
    )
    op.create_index("uq_TRANSFER_LEDGER_LEDGER_KEY", "TRANSFER_LEDGER", ["LEDGER_KEY"], unique=True)
    op.create_index("INDX_TRANSFER_LEDGER_SOURCE", "TRANSFER_LEDGER", ["SOURCE_KEY"], unique=False)
    op.create_index("INDX_TRANSFER_LEDGER_DEST", "TRANSFER_LEDGER", ["DEST_KEY"], unique=False)
    op.create_index(
        "INDX_TRANSFER_LEDGER_IDENTITY",
        "TRANSFER_LEDGER",
        ["IDENTITY_ID", "SEASON_NUMBER", "EPISODE_NUMBER"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("INDX_TRANSFER_LEDGER_IDENTITY", table_name="TRANSFER_LEDGER")
    op.drop_index("INDX_TRANSFER_LEDGER_DEST", table_name="TRANSFER_LEDGER")
    op.drop_index("INDX_TRANSFER_LEDGER_SOURCE", table_name="TRANSFER_LEDGER")
    op.drop_index("uq_TRANSFER_LEDGER_LEDGER_KEY", table_name="TRANSFER_LEDGER")
    op.drop_table("TRANSFER_LEDGER")
