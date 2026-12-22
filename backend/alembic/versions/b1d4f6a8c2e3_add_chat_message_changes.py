"""add chat_messages.changes

Revision ID: b1d4f6a8c2e3
Revises: a9c3e5f7b1d2
Create Date: 2026-12-21 23:00:00.000000

The changes the assistant proposes, shown as approval cards (docs/plans/assistant.md, step 5).

"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "b1d4f6a8c2e3"
down_revision: str | Sequence[str] | None = "a9c3e5f7b1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("chat_messages", sa.Column("changes", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_messages", "changes")
