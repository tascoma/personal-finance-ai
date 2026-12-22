"""raw_transactions: matched_txn_id, match_declined

Revision ID: d8e1f3a7b2c4
Revises: c4a7e2b9d013
Create Date: 2026-12-21 18:00:00.000000

A bank row matched to the paystub, mortgage or card row that already books the same money
(docs/plans/completed/source-accounts-and-transfers.md, step 2), and a flag for one unmatched by hand.

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d8e1f3a7b2c4"
down_revision: str | Sequence[str] | None = "c4a7e2b9d013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("raw_transactions", sa.Column("matched_txn_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "raw_transactions_matched_txn_id_fkey",
        "raw_transactions",
        "raw_transactions",
        ["matched_txn_id"],
        ["raw_txn_id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "raw_transactions",
        sa.Column("match_declined", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("raw_transactions", "match_declined")
    op.drop_constraint("raw_transactions_matched_txn_id_fkey", "raw_transactions", type_="foreignkey")
    op.drop_column("raw_transactions", "matched_txn_id")
