"""add ledger lifecycle fields

Revision ID: 527999ba1d8a
Revises: b71e1b2f03bf
Create Date: 2026-11-23 18:30:00.000000

"""

import sqlalchemy as sa

from alembic import op

revision = "527999ba1d8a"
down_revision = "b71e1b2f03bf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("TRANSFER_LEDGER", sa.Column("SOURCE_DELETED_AT", sa.String(length=20), nullable=True))
    op.add_column("TRANSFER_LEDGER", sa.Column("DEST_DELETED_AT", sa.String(length=20), nullable=True))
    op.add_column("TRANSFER_LEDGER", sa.Column("OWNER_USER_ID", sa.Integer(), nullable=True))
    op.add_column(
        "TRANSFER_LEDGER",
        sa.Column("REPAIR_COUNT", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("TRANSFER_LEDGER", sa.Column("LAST_EVENT_ID", sa.Integer(), nullable=True))
    op.add_column("TRANSFER_LEDGER", sa.Column("PURGED_AT", sa.String(length=20), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("TRANSFER_LEDGER") as batch:
        batch.drop_column("PURGED_AT")
        batch.drop_column("LAST_EVENT_ID")
        batch.drop_column("REPAIR_COUNT")
        batch.drop_column("OWNER_USER_ID")
        batch.drop_column("DEST_DELETED_AT")
        batch.drop_column("SOURCE_DELETED_AT")
