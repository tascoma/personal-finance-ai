"""period status: open and closed only

Revision ID: a2b3c4d5e6f7
Revises: f1a2b3c4d5e6
Create Date: 2026-12-20 18:00:00.000000

Close workflow step 2. `pending_review` and `pending_close` become `open`: the
step a month is on is worked out from its data, not stored. On prod every
period is `closed`, so no rows move. The downgrade can't tell which `open`
periods were pending, so they stay `open`.

"""
from collections.abc import Sequence

from alembic import op

revision: str = "a2b3c4d5e6f7"
down_revision: str | Sequence[str] | None = "f1a2b3c4d5e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("UPDATE periods SET status = 'open' WHERE status IN ('pending_review', 'pending_close')")
    op.drop_constraint("ck_period_status", "periods", type_="check")
    op.create_check_constraint("ck_period_status", "periods", "status IN ('open', 'closed')")


def downgrade() -> None:
    op.drop_constraint("ck_period_status", "periods", type_="check")
    op.create_check_constraint(
        "ck_period_status", "periods", "status IN ('open', 'pending_review', 'pending_close', 'closed')"
    )
