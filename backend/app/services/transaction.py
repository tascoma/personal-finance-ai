"""Raw-transaction service — list, manual entry, approve/reject and bulk status changes for a period."""

import logging
import uuid
from datetime import date as date_type
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.review_queue import ReviewQueue
from app.schemas.api_responses import ManualTransactionBatch
from app.services import document as document_service

logger = logging.getLogger(__name__)


class TransactionError(Exception):
    """Raised for invalid transaction operations (bad input, closed period, unknown account)."""


async def list_transactions(
    db: AsyncSession, period_id: uuid.UUID, limit: int | None, offset: int
) -> list[RawTransaction]:
    query = (
        select(RawTransaction)
        .where(RawTransaction.period_id == period_id)
        .order_by(RawTransaction.txn_date, RawTransaction.created_at)
    )
    # Default (limit omitted) returns all rows, preserving existing client behavior.
    if limit is not None:
        query = query.offset(offset).limit(limit)
    result = await db.scalars(query)
    return list(result.all())


async def add_manual_transactions(
    db: AsyncSession, period: Period, body: ManualTransactionBatch
) -> list[RawTransaction]:
    period_id = period.period_id
    if period.status not in ("open", "pending_close"):
        raise TransactionError("Period is not open for new transactions")

    manual_doc = await document_service.get_or_create_manual_document(db, period_id)
    created: list[RawTransaction] = []

    for item in body.transactions:
        try:
            txn_date = date_type.fromisoformat(item.txn_date)
            amount = Decimal(item.amount)
        except (ValueError, InvalidOperation) as exc:
            raise TransactionError(f"Invalid value: {exc}") from exc

        account = await db.get(Account, item.account_code)
        if account is None:
            raise TransactionError(f"Unknown account {item.account_code}")

        txn = RawTransaction(
            document_id=manual_doc.document_id,
            period_id=period_id,
            txn_date=txn_date,
            description=item.description.strip(),
            amount=amount,
            suggested_account_code=item.account_code,
            classifier_confidence=Decimal("1.000"),
            is_flagged=False,
            is_duplicate=False,
            status="staged",
        )
        db.add(txn)
        created.append(txn)

    await db.commit()
    for txn in created:
        await db.refresh(txn)
    logger.info("Added %d manual transaction(s) for period %s", len(created), period_id)
    return created


async def _get_in_period(db: AsyncSession, period_id: uuid.UUID, txn_id: uuid.UUID) -> RawTransaction | None:
    txn = await db.get(RawTransaction, txn_id)
    if txn is None or txn.period_id != period_id:
        return None
    return txn


async def set_status(
    db: AsyncSession, period_id: uuid.UUID, txn_id: uuid.UUID, status: str
) -> RawTransaction | None:
    """Set one transaction's status (approve/unapprove). None if it is not in the period."""
    txn = await _get_in_period(db, period_id, txn_id)
    if txn is None:
        return None
    txn.status = status
    await db.commit()
    await db.refresh(txn)
    return txn


async def reject_transaction(db: AsyncSession, period_id: uuid.UUID, txn_id: uuid.UUID) -> bool:
    """Delete one transaction and its review-queue rows. False if it is not in the period."""
    txn = await _get_in_period(db, period_id, txn_id)
    if txn is None:
        return False
    await db.execute(delete(ReviewQueue).where(ReviewQueue.raw_txn_id == txn_id))
    await db.delete(txn)
    await db.commit()
    logger.info("Rejected transaction %s in period %s", txn_id, period_id)
    return True


async def approve_all_staged(db: AsyncSession, period_id: uuid.UUID) -> int:
    result = await db.execute(
        update(RawTransaction)
        .where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "staged",
        )
        .values(status="approved")
    )
    await db.commit()
    updated = result.rowcount or 0
    logger.info("Approved all %d staged transactions for period %s", updated, period_id)
    return updated


async def unapprove_all(db: AsyncSession, period_id: uuid.UUID) -> int:
    result = await db.execute(
        update(RawTransaction)
        .where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "approved",
        )
        .values(status="staged")
    )
    await db.commit()
    updated = result.rowcount or 0
    logger.info("Unapproved all %d transactions for period %s", updated, period_id)
    return updated


async def _delete_by_status(db: AsyncSession, period_id: uuid.UUID, statuses: list[str]) -> int:
    ids_result = await db.scalars(
        select(RawTransaction.raw_txn_id).where(
            RawTransaction.period_id == period_id,
            RawTransaction.status.in_(statuses),
        )
    )
    ids = ids_result.all()
    if ids:
        await db.execute(delete(ReviewQueue).where(ReviewQueue.raw_txn_id.in_(ids)))
        await db.execute(delete(RawTransaction).where(RawTransaction.raw_txn_id.in_(ids)))
        await db.commit()
    return len(ids)


async def reject_all_staged(db: AsyncSession, period_id: uuid.UUID) -> int:
    deleted = await _delete_by_status(db, period_id, ["staged"])
    logger.info("Rejected all %d staged transactions for period %s", deleted, period_id)
    return deleted


async def clear_all_transactions(db: AsyncSession, period_id: uuid.UUID) -> int:
    deleted = await _delete_by_status(db, period_id, ["staged", "approved"])
    logger.info("Cleared all %d transactions for period %s", deleted, period_id)
    return deleted


async def update_account(
    db: AsyncSession, period_id: uuid.UUID, txn_id: uuid.UUID, account_code: int
) -> RawTransaction | None:
    """Re-categorise a transaction. None if it is not in the period; TransactionError for an unknown account."""
    txn = await _get_in_period(db, period_id, txn_id)
    if txn is None:
        return None
    account = await db.get(Account, account_code)
    if account is None:
        raise TransactionError(f"Unknown account {account_code}")
    txn.suggested_account_code = account_code
    txn.classifier_confidence = Decimal("1.000")
    await db.commit()
    await db.refresh(txn)
    return txn
