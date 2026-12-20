"""drop review_queue and the reconciliation status 'adjusted'

Revision ID: f1a2b3c4d5e6
Revises: e7f43eda361d
Create Date: 2026-12-20 12:00:00.000000

Close workflow step 1. The app never wrote `review_queue` (empty on prod) and
never set a reconciliation row to 'adjusted' (all 180 prod rows are
'reconciled'). If a row were 'adjusted', the new check would refuse it and the
migration would stop rather than lose it.

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: str | Sequence[str] | None = "e7f43eda361d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_index("ix_review_queue_pending", table_name="review_queue")
    op.drop_table("review_queue")
    op.drop_constraint("ck_recon_status", "reconciliation", type_="check")
    op.create_check_constraint("ck_recon_status", "reconciliation", "status IN ('reconciled', 'pending')")


def downgrade() -> None:
    op.drop_constraint("ck_recon_status", "reconciliation", type_="check")
    op.create_check_constraint(
        "ck_recon_status", "reconciliation", "status IN ('reconciled', 'adjusted', 'pending')"
    )
    op.create_table(
        "review_queue",
        sa.Column("review_id", sa.Uuid(), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("raw_txn_id", sa.Uuid(), nullable=False),
        sa.Column("review_type", sa.String(), nullable=False),
        sa.Column("llm_suggestion", sa.JSON(), nullable=True),
        sa.Column("llm_reasoning", sa.String(), nullable=True),
        sa.Column("user_decision", sa.String(), nullable=True),
        sa.Column("resolved_account_code", sa.Integer(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(CURRENT_TIMESTAMP)"), nullable=False),
        sa.CheckConstraint("review_type IN ('unclassified', 'ambiguous', 'adjusting')", name="ck_review_type"),
        sa.CheckConstraint(
            "user_decision IS NULL OR user_decision IN ('approved', 'overridden', 'skipped')",
            name="ck_user_decision",
        ),
        sa.ForeignKeyConstraint(["period_id"], ["periods.period_id"]),
        sa.ForeignKeyConstraint(["raw_txn_id"], ["raw_transactions.raw_txn_id"]),
        sa.ForeignKeyConstraint(["resolved_account_code"], ["accounts.account_code"]),
        sa.PrimaryKeyConstraint("review_id"),
    )
    op.create_index(
        "ix_review_queue_pending",
        "review_queue",
        ["user_decision"],
        unique=False,
        postgresql_where=sa.text("user_decision IS NULL"),
    )
    op.execute("ALTER TABLE review_queue ENABLE ROW LEVEL SECURITY")
