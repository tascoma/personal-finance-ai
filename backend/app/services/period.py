"""Period service — month-based accounting periods.

Periods are the root workflow entity. Each period represents one calendar month
and progresses through a linear status lifecycle:

    open → pending_review → pending_close → closed

A closed period can also be reopened (closed → open), resetting closed_at.

Business rules:
- period_start is the first day of the month; period_end is the last day.
- Only one period may exist per month (enforced by unique index on period_start).
- Forward transitions are one step at a time along the lifecycle.
- A period can be deleted at any status; all child records are removed first.
"""

import calendar
import logging
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.reconciliation import Reconciliation
from app.models.review_queue import ReviewQueue
from app.models.stated_balance import StatedBalance
from app.schemas.account import AccountRead
from app.schemas.api_responses import ParseResult, PeriodDetailResponse, StatedBalanceItem
from app.schemas.document import DocumentRead
from app.schemas.period import PeriodRead
from app.services import document as document_service
from app.services import parse as parse_service
from app.services import stated_balance as stated_balance_service
from app.services.document import remove_files

logger = logging.getLogger(__name__)

_STATUS_ORDER: tuple[str, ...] = ("open", "pending_review", "pending_close", "closed")


def next_status(current: str) -> str | None:
    """Return the next status in the lifecycle, or None if already at the end."""
    try:
        idx = _STATUS_ORDER.index(current)
    except ValueError:
        return None
    if idx + 1 >= len(_STATUS_ORDER):
        return None
    return _STATUS_ORDER[idx + 1]


def prev_status(current: str) -> str | None:
    """Return the previous status in the lifecycle, or None if already at the start."""
    try:
        idx = _STATUS_ORDER.index(current)
    except ValueError:
        return None
    if idx == 0:
        return None
    return _STATUS_ORDER[idx - 1]


class PeriodError(Exception):
    """Raised for invalid period operations (bad input, conflicts, illegal transitions)."""


def month_bounds(year: int, month: int) -> tuple[date, date]:
    """Return (first-day, last-day) for the given calendar month."""
    first = date(year, month, 1)
    _, last_day = calendar.monthrange(year, month)
    last = date(year, month, last_day)
    return first, last


async def create_period(db: AsyncSession, year: int, month: int) -> Period:
    start, end = month_bounds(year, month)
    existing = await db.scalar(select(Period).where(Period.period_start == start))
    if existing is not None:
        raise PeriodError(f"Period for {year}-{month:02d} already exists")
    period = Period(period_start=start, period_end=end, status="open")
    db.add(period)
    await db.commit()
    await db.refresh(period)
    logger.info("Created period %s (%s → %s)", period.period_id, start, end)
    return period


async def list_periods(
    db: AsyncSession, *, limit: int | None = None, offset: int = 0
) -> Sequence[Period]:
    query = select(Period).order_by(Period.period_start.desc())
    # Default (limit omitted) returns all rows, preserving existing client behavior.
    if limit is not None:
        query = query.offset(offset).limit(limit)
    result = await db.scalars(query)
    return result.all()


async def get_period(db: AsyncSession, period_id: uuid.UUID) -> Period | None:
    return await db.get(Period, period_id)


async def get_current_open_period(db: AsyncSession) -> Period | None:
    """Most recent in-progress period (any non-closed status)."""
    return await db.scalar(
        select(Period)
        .where(Period.status != "closed")
        .order_by(Period.period_start.desc())
        .limit(1)
    )


async def update_status(
    db: AsyncSession, period_id: uuid.UUID, new_status: str
) -> Period:
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")

    try:
        current_idx = _STATUS_ORDER.index(period.status)
        target_idx = _STATUS_ORDER.index(new_status)
    except ValueError as exc:
        raise PeriodError(f"Unknown status: {exc}") from exc

    # Forward-only transitions, one step at a time. This keeps the close workflow
    # honest — you can't skip from 'open' straight to 'closed' and bypass review.
    if target_idx != current_idx + 1:
        raise PeriodError(
            f"Illegal transition {period.status} → {new_status}"
        )

    period.status = new_status
    if new_status == "closed":
        period.closed_at = datetime.now(UTC).replace(tzinfo=None)
    await db.commit()
    await db.refresh(period)
    logger.info("Period %s → %s", period.period_id, new_status)
    return period


async def step_back(db: AsyncSession, period_id: uuid.UUID) -> Period:
    """Move the period one step backward in the lifecycle."""
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")
    previous = prev_status(period.status)
    if previous is None:
        raise PeriodError(f"Period is already at the earliest status ({period.status})")
    period.status = previous
    if previous != "closed":
        period.closed_at = None
    await db.commit()
    await db.refresh(period)
    logger.info("Period %s stepped back to %s", period.period_id, previous)
    return period


async def reopen_period(db: AsyncSession, period_id: uuid.UUID) -> Period:
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")
    if period.status != "closed":
        raise PeriodError(f"Only closed periods can be reopened (current: {period.status})")
    period.status = "open"
    period.closed_at = None
    await db.commit()
    await db.refresh(period)
    logger.info("Reopened period %s", period.period_id)
    return period


async def delete_period(db: AsyncSession, period_id: uuid.UUID) -> None:
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")

    # Delete in FK dependency order so no constraint is violated.
    # review_queue → raw_transactions → journal_lines → journal_entries
    #              → documents → stated_balances → reconciliation → period
    storage_keys = list(
        await db.scalars(select(Document.storage_key).where(Document.period_id == period_id))
    )
    await db.execute(delete(ReviewQueue).where(ReviewQueue.period_id == period_id))
    await db.execute(delete(RawTransaction).where(RawTransaction.period_id == period_id))
    entry_ids = await db.scalars(
        select(JournalEntry.entry_id).where(JournalEntry.period_id == period_id)
    )
    await db.execute(delete(JournalLine).where(JournalLine.entry_id.in_(list(entry_ids))))
    await db.execute(delete(JournalEntry).where(JournalEntry.period_id == period_id))
    await db.execute(delete(Document).where(Document.period_id == period_id))
    await db.execute(delete(StatedBalance).where(StatedBalance.period_id == period_id))
    await db.execute(delete(Reconciliation).where(Reconciliation.period_id == period_id))
    await db.delete(period)
    await db.commit()
    await remove_files(storage_keys)
    logger.info("Deleted period %s", period_id)


async def get_period_detail(db: AsyncSession, period: Period) -> PeriodDetailResponse:
    period_id = period.period_id
    documents = await document_service.list_documents(db, period_id)

    accounts_result = await db.scalars(
        select(Account).where(Account.is_active.is_(True)).order_by(Account.account_code)
    )
    accounts = list(accounts_result.all())

    balance_accounts = await stated_balance_service.list_balance_accounts(db)
    balances = await stated_balance_service.list_balances(db, period_id)
    stated_balances = {row.account_code: str(row.stated_balance) for row in balances}

    txn_count = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(RawTransaction.period_id == period_id)
    ) or 0
    staged_count = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.period_id == period_id, RawTransaction.status == "staged"
        )
    ) or 0
    approved_count = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.period_id == period_id, RawTransaction.status == "approved"
        )
    ) or 0
    posted_count = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.period_id == period_id, RawTransaction.status == "posted"
        )
    ) or 0
    unclassified_count = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "staged",
            RawTransaction.classifier_confidence == Decimal("0"),
            RawTransaction.is_duplicate.is_(False),
        )
    ) or 0
    posted_doc_ids_result = await db.scalars(
        select(RawTransaction.document_id).where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "posted",
        ).distinct()
    )
    posted_doc_ids = [str(did) for did in posted_doc_ids_result.all() if did is not None]

    return PeriodDetailResponse(
        period=PeriodRead.model_validate(period),
        transaction_count=int(txn_count),
        staged_count=int(staged_count),
        approved_count=int(approved_count),
        posted_count=int(posted_count),
        unclassified_count=int(unclassified_count),
        documents=[DocumentRead.model_validate(d) for d in documents],
        accounts=[AccountRead.model_validate(a) for a in accounts],
        balance_accounts=[AccountRead.model_validate(a) for a in balance_accounts],
        stated_balances=stated_balances,
        has_pending_documents=any(d.parse_status == "pending" for d in documents),
        posted_doc_ids=posted_doc_ids,
        next_status=next_status(period.status),
        prev_status=prev_status(period.status),
    )


async def parse_all_documents(db: AsyncSession, period_id: uuid.UUID) -> ParseResult:
    results = await parse_service.parse_period(db, period_id)
    errors = [str(err) for err in results.values() if isinstance(err, str)]
    parsed = sum(1 for v in results.values() if not isinstance(v, str))
    logger.info("Parsed %d documents for period %s, %d errors", parsed, period_id, len(errors))
    return ParseResult(parsed=parsed, errors=errors)


async def upsert_balances(
    db: AsyncSession, period_id: uuid.UUID, items: list[StatedBalanceItem]
) -> None:
    """Upsert stated balances, skipping non-balance accounts.

    Raises PeriodError for an unparsable amount; stated_balance_service.BalanceError
    propagates from the batch upsert.
    """
    valid_codes = {
        acct.account_code
        for acct in await stated_balance_service.list_balance_accounts(db)
    }
    batch: dict[int, Decimal] = {}
    for item in items:
        if item.account_code not in valid_codes:
            continue
        try:
            batch[item.account_code] = Decimal(item.stated_balance)
        except InvalidOperation as exc:
            raise PeriodError(f"Invalid balance for account {item.account_code}") from exc
    count = await stated_balance_service.upsert_balances_batch(db, period_id, batch)
    logger.info("Upserted %d balance(s) for period %s", count, period_id)
