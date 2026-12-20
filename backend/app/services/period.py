"""Period service — month-based accounting periods.

Periods are the root workflow entity. Each period represents one calendar month
and is either `open` or `closed`. Where an open month is in its close is worked
out from its data, not stored. A closed period can't be changed until it's
reopened (closed → open), which resets closed_at.

Business rules:
- period_start is the first day of the month; period_end is the last day.
- Only one period may exist per month (enforced by unique index on period_start).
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
from app.models.stated_balance import StatedBalance
from app.schemas.account import AccountRead
from app.schemas.api_responses import PeriodDetailResponse, StatedBalanceItem
from app.schemas.document import DocumentRead
from app.schemas.period import PeriodRead
from app.services import document as document_service
from app.services import stated_balance as stated_balance_service

logger = logging.getLogger(__name__)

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
    await db.flush()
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
    """Most recent open period."""
    return await db.scalar(
        select(Period)
        .where(Period.status != "closed")
        .order_by(Period.period_start.desc())
        .limit(1)
    )


async def close_period(db: AsyncSession, period_id: uuid.UUID) -> Period:
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")
    if period.status == "closed":
        raise PeriodError("Period is already closed")
    period.status = "closed"
    period.closed_at = datetime.now(UTC).replace(tzinfo=None)
    await db.flush()
    await db.refresh(period)
    logger.info("Closed period %s", period.period_id)
    return period


async def reopen_period(db: AsyncSession, period_id: uuid.UUID) -> Period:
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")
    if period.status != "closed":
        raise PeriodError(f"Only closed periods can be reopened (current: {period.status})")
    period.status = "open"
    period.closed_at = None
    await db.flush()
    await db.refresh(period)
    logger.info("Reopened period %s", period.period_id)
    return period


async def delete_period(db: AsyncSession, period_id: uuid.UUID) -> list[str]:
    """Delete the period and all its children. Returns the storage keys of its
    documents: the caller removes the files after committing."""
    period = await db.get(Period, period_id)
    if period is None:
        raise PeriodError("Period not found")

    # Delete in FK dependency order so no constraint is violated.
    # raw_transactions → journal_lines → journal_entries
    #              → documents → stated_balances → reconciliation → period
    storage_keys = list(
        await db.scalars(select(Document.storage_key).where(Document.period_id == period_id))
    )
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
    await db.flush()
    logger.info("Deleted period %s", period_id)
    return storage_keys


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
    )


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
