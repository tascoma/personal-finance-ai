"""raw_transactions ai suggestion

Revision ID: fa29f98b9ed4
Revises: bac4841f9b88
Create Date: 2026-12-20 16:02:02.169462

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'fa29f98b9ed4'
down_revision: str | Sequence[str] | None = 'bac4841f9b88'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK_NAME = 'raw_transactions_ai_account_code_fkey'


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('raw_transactions', sa.Column('ai_account_code', sa.Integer(), nullable=True))
    op.add_column('raw_transactions', sa.Column('ai_confidence', sa.Numeric(precision=4, scale=3), nullable=True))
    op.add_column('raw_transactions', sa.Column('ai_model', sa.String(), nullable=True))
    op.create_foreign_key(FK_NAME, 'raw_transactions', 'accounts', ['ai_account_code'], ['account_code'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint(FK_NAME, 'raw_transactions', type_='foreignkey')
    op.drop_column('raw_transactions', 'ai_model')
    op.drop_column('raw_transactions', 'ai_confidence')
    op.drop_column('raw_transactions', 'ai_account_code')
