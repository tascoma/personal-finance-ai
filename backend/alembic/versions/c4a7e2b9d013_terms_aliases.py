"""terms: aliases

Revision ID: c4a7e2b9d013
Revises: fa29f98b9ed4
Create Date: 2026-12-21 12:00:00.000000

A third kind of term: a name (an institution, the employer) with a stable alias
the models see instead (docs/plans/completed/aliases.md). The migration holds no values.

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c4a7e2b9d013"
down_revision: str | Sequence[str] | None = "fa29f98b9ed4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("terms", sa.Column("alias", sa.Text(), nullable=True))
    op.drop_constraint("ck_terms_kind", "terms", type_="check")
    op.create_check_constraint("ck_terms_kind", "terms", "kind IN ('name', 'number', 'alias')")
    op.create_check_constraint("ck_terms_alias", "terms", "(kind = 'alias') = (alias IS NOT NULL)")


def downgrade() -> None:
    op.execute("DELETE FROM terms WHERE kind = 'alias'")
    op.drop_constraint("ck_terms_alias", "terms", type_="check")
    op.drop_constraint("ck_terms_kind", "terms", type_="check")
    op.create_check_constraint("ck_terms_kind", "terms", "kind IN ('name', 'number')")
    op.drop_column("terms", "alias")
