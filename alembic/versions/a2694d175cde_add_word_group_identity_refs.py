"""add word group identity refs

Revision ID: a2694d175cde
Revises: 6a5f633bb8e2
Create Date: 2026-11-22 19:05:10.391203

"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "a2694d175cde"
down_revision = "6a5f633bb8e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("CUSTOM_WORD_GROUPS", sa.Column("IDENTITY_ID", sa.String(length=26), nullable=True))
    op.add_column("CUSTOM_WORD_GROUPS", sa.Column("ANCHOR_PROVIDER", sa.String(length=32), nullable=True))
    op.add_column("CUSTOM_WORD_GROUPS", sa.Column("ANCHOR_EXTERNAL_ID", sa.String(length=128), nullable=True))
    op.add_column("CUSTOM_WORD_GROUPS", sa.Column("CONTENT_PROFILE", sa.String(length=32), nullable=True))
    op.create_index("ix_CUSTOM_WORD_GROUPS_IDENTITY_ID", "CUSTOM_WORD_GROUPS", ["IDENTITY_ID"])


def downgrade() -> None:
    op.drop_index("ix_CUSTOM_WORD_GROUPS_IDENTITY_ID", table_name="CUSTOM_WORD_GROUPS")
    op.drop_column("CUSTOM_WORD_GROUPS", "CONTENT_PROFILE")
    op.drop_column("CUSTOM_WORD_GROUPS", "ANCHOR_EXTERNAL_ID")
    op.drop_column("CUSTOM_WORD_GROUPS", "ANCHOR_PROVIDER")
    op.drop_column("CUSTOM_WORD_GROUPS", "IDENTITY_ID")
