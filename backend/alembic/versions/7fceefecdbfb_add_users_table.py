"""add_users_table

Revision ID: 7fceefecdbfb
Revises: add9c881d6b3
Create Date: 2026-05-05 20:32:06.028690

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7fceefecdbfb'
down_revision: str | Sequence[str] | None = 'add9c881d6b3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# This migration was empty when prod, stage and local ran it: their `users` table
# was made by the app's old startup `create_all`. It was filled in on 2026-12-19
# so a fresh database can migrate; databases already past it never run it again.
# token_version comes in a3e1f2c8d501.


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "users",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("hashed_password", sa.String(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
