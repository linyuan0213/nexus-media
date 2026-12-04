"""add transfer event

Revision ID: b71e1b2f03bf
Revises: 1d01dff552f1
Create Date: 2026-11-23 18:20:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "b71e1b2f03bf"
down_revision = "1d01dff552f1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "TRANSFER_EVENT",
        sa.Column("ID", sa.Integer(), nullable=False),
        sa.Column("EVENT_KEY", sa.String(length=128), nullable=False),
        sa.Column("LEDGER_ID", sa.Integer(), nullable=True),
        sa.Column("LEDGER_KEY", sa.String(length=64), nullable=False),
        sa.Column("EVENT_TYPE", sa.String(length=64), nullable=False),
        sa.Column("STATUS", sa.String(length=16), nullable=False),
        sa.Column("ORIGIN", sa.String(length=32), nullable=False),
        sa.Column("MODE", sa.String(length=32), nullable=False),
        sa.Column("ROLE", sa.String(length=16), nullable=False),
        sa.Column("KIND", sa.String(length=8), nullable=False),
        sa.Column("SOURCE_KEY", sa.String(length=64), nullable=False),
        sa.Column("SOURCE_BACKEND", sa.String(length=64), nullable=False),
        sa.Column("SOURCE_PATH", sa.String(length=1024), nullable=False),
        sa.Column("SOURCE_FILENAME", sa.String(length=512), nullable=False),
        sa.Column("DEST_KEY", sa.String(length=64), nullable=False),
        sa.Column("DEST_BACKEND", sa.String(length=64), nullable=False),
        sa.Column("DEST_PATH", sa.String(length=1024), nullable=False),
        sa.Column("DEST_FILENAME", sa.String(length=512), nullable=False),
        sa.Column("IDENTITY_ID", sa.String(length=26), nullable=True),
        sa.Column("MEDIA_TYPE", sa.String(length=32), nullable=False),
        sa.Column("SEASON_NUMBER", sa.Integer(), nullable=True),
        sa.Column("EPISODE_NUMBER", sa.Integer(), nullable=True),
        sa.Column("EPISODE_END", sa.Integer(), nullable=True),
        sa.Column("ACTOR_USER_ID", sa.Integer(), nullable=True),
        sa.Column("OWNER_USER_ID", sa.Integer(), nullable=True),
        sa.Column("TRACE_ID", sa.String(length=64), nullable=True),
        sa.Column("RUN_ID", sa.String(length=64), nullable=True),
        sa.Column("REASON", sa.String(length=255), nullable=True),
        sa.Column("PAYLOAD", sa.Text(), nullable=True),
        sa.Column("OCCURRED_AT", sa.String(length=20), nullable=False),
        sa.Column("CREATED_AT", sa.String(length=20), nullable=False),
        sa.PrimaryKeyConstraint("ID"),
    )
    op.create_index("uq_TRANSFER_EVENT_KEY", "TRANSFER_EVENT", ["EVENT_KEY"], unique=True)
    op.create_index("INDX_TRANSFER_EVENT_LEDGER", "TRANSFER_EVENT", ["LEDGER_ID", "OCCURRED_AT", "ID"], unique=False)
    op.create_index(
        "INDX_TRANSFER_EVENT_IDENTITY",
        "TRANSFER_EVENT",
        ["IDENTITY_ID", "SEASON_NUMBER", "EPISODE_NUMBER", "OCCURRED_AT"],
        unique=False,
    )
    op.create_index("INDX_TRANSFER_EVENT_TYPE", "TRANSFER_EVENT", ["EVENT_TYPE", "OCCURRED_AT"], unique=False)
    op.create_index("INDX_TRANSFER_EVENT_TRACE", "TRANSFER_EVENT", ["TRACE_ID"], unique=False)


def downgrade() -> None:
    op.drop_index("INDX_TRANSFER_EVENT_TRACE", table_name="TRANSFER_EVENT")
    op.drop_index("INDX_TRANSFER_EVENT_TYPE", table_name="TRANSFER_EVENT")
    op.drop_index("INDX_TRANSFER_EVENT_IDENTITY", table_name="TRANSFER_EVENT")
    op.drop_index("INDX_TRANSFER_EVENT_LEDGER", table_name="TRANSFER_EVENT")
    op.drop_index("uq_TRANSFER_EVENT_KEY", table_name="TRANSFER_EVENT")
    op.drop_table("TRANSFER_EVENT")
