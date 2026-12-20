"""add terms

Revision ID: e7f43eda361d
Revises: b8f5f7e74f0d
Create Date: 2026-12-20 11:10:16.726969

The private terms list behind the scrubber (close workflow step 0b). The
migration holds no values: migrations are committed, and the values are names
and account numbers.

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e7f43eda361d"
down_revision: str | Sequence[str] | None = "b8f5f7e74f0d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "terms",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("term", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("kind IN ('name', 'number')", name="ck_terms_kind"),
        sa.CheckConstraint("source IN ('user', 'detected')", name="ck_terms_source"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("term"),
    )
    # Locked down like every other table: RLS on with no policies, and no access for
    # Supabase's API roles. The backend connects as the table owner, so it's unaffected.
    # The roles exist only on Supabase, not in local Postgres.
    op.execute("ALTER TABLE terms ENABLE ROW LEVEL SECURITY")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL ON TABLE terms FROM anon, authenticated;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.drop_table("terms")
