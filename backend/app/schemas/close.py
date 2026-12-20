"""Where a month is in its close, as `app.workflows.close` works it out from the data."""

import uuid
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from app.schemas.api_responses import ReconciliationAnalysisSchema
from app.schemas.period import PeriodRead

StepKey = Literal["ingest", "review", "post", "balances", "reconcile", "close"]


class CloseStep(BaseModel):
    key: StepKey
    done: bool
    # Why the step isn't done, in words for the user. None when it's done.
    blocked_reason: str | None


class SuggestedBalance(BaseModel):
    """A stated balance the Balances form opens with. Nothing is saved until the user confirms."""

    account_code: int
    stated_balance: Decimal
    # statement: what a statement uploaded this month printed (a bank export's running
    # balance, a mortgage statement's outstanding principal).
    # carried_forward: last month's stated balance, for an account with no activity this month.
    source: Literal["statement", "carried_forward"]


class CloseState(BaseModel):
    period: PeriodRead
    # The first step that isn't done; "close" once the period is closed.
    current_step: StepKey
    steps: list[CloseStep]
    suggested_balances: list[SuggestedBalance]
    # Why accounts still have gaps, from the reconcile step that just ran. Not stored:
    # only the reconcile response carries it, and /reconcile/analyze runs it again.
    analysis: ReconciliationAnalysisSchema | None = None


class IngestRequest(BaseModel):
    # Parse this one document again with its current type and source account, skipping
    # the router. Omit to ingest every pending document.
    document_id: uuid.UUID | None = None


class RecategorizeRequest(BaseModel):
    raw_txn_id: uuid.UUID
    account_code: int
