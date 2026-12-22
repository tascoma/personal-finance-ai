"""Transfers: a bank row that is the second copy of money another document already books.

A paystub's net pay, a mortgage payment and a card payment each show up again on the bank
statement. The other document's entry stands, and the bank row is matched to it, so posting
skips it (`RawTransaction.is_copy`). See docs/plans/completed/source-accounts-and-transfers.md.

Matching is code, not AI. It runs over the whole period after every ingest, so the order
documents are uploaded in doesn't matter, and it only ever adds matches: a row matched
already, or unmatched by hand (`match_declined`), is left alone.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.raw_transaction import RawTransaction
from app.schemas.raw_transaction import MatchedTransactionRead, RawTransactionRead

logger = logging.getLogger(__name__)

WINDOW_DAYS = 5


@dataclass(frozen=True)
class Target:
    """What a bank row must look like to be the copy of `raw_txn_id`."""

    raw_txn_id: uuid.UUID
    txn_date: date
    amount: Decimal  # signed as the bank row shows it: a deposit positive, a withdrawal negative
    bank_account: int | None  # the bank statement's account it must be on; None for any


def targets(document: Document, rows: list[RawTransaction]) -> list[Target]:
    """The rows of one document that a bank row could copy."""
    rows = [r for r in rows if not r.is_duplicate]
    if not rows:
        return []
    if document.document_type == "paystub":
        # Net pay is the line debited to the deposit account, the paystub's source account.
        return [
            Target(r.raw_txn_id, r.txn_date, r.amount, document.source_account_code)
            for r in rows
            if r.amount > 0 and r.suggested_account_code == document.source_account_code
        ]
    if document.document_type == "mortgage_statement":
        # One payment, all its lines: the bank shows the total withdrawn.
        first = rows[0]
        total = sum((r.amount for r in rows), Decimal("0"))
        return [Target(first.raw_txn_id, first.txn_date, total, document.source_account_code)]
    if document.document_type == "credit_card":
        # A payment on the card (a positive row), withdrawn from the bank. Its account, once
        # classified, is the bank account it came from; before that, any bank account.
        return [
            Target(r.raw_txn_id, r.txn_date, -r.amount, r.suggested_account_code)
            for r in rows
            if r.amount > 0
        ]
    return []


def pair(
    bank_rows: list[tuple[RawTransaction, int | None]], candidates: list[Target]
) -> list[tuple[RawTransaction, Target]]:
    """One-to-one pairs, nearest dates first: equal to the cent, at most WINDOW_DAYS apart,
    on the bank account the target needs. `bank_rows` carry their statement's account."""
    options = []
    for i, (row, account) in enumerate(bank_rows):
        for j, t in enumerate(candidates):
            days = abs((row.txn_date - t.txn_date).days)
            if row.amount != t.amount or days > WINDOW_DAYS:
                continue
            if t.bank_account is not None and t.bank_account != account:
                continue
            options.append((days, i, j))
    used_rows: set[int] = set()
    used_targets: set[int] = set()
    pairs = []
    for _, i, j in sorted(options):
        if i in used_rows or j in used_targets:
            continue
        used_rows.add(i)
        used_targets.add(j)
        pairs.append((bank_rows[i][0], candidates[j]))
    return pairs


async def match_period(db: AsyncSession, period_id: uuid.UUID) -> int:
    """Match the period's free bank rows to the rows they copy. Flushes; returns new matches."""
    documents = {
        d.document_id: d
        for d in await db.scalars(
            select(Document).where(Document.period_id == period_id, Document.parse_status == "complete")
        )
    }
    rows = (
        await db.scalars(
            select(RawTransaction)
            .where(RawTransaction.period_id == period_id)
            .order_by(RawTransaction.txn_date, RawTransaction.created_at)
        )
    ).all()
    by_document: dict[uuid.UUID, list[RawTransaction]] = {}
    for r in rows:
        by_document.setdefault(r.document_id, []).append(r)

    taken = {r.matched_txn_id for r in rows if r.matched_txn_id is not None}
    candidates = [
        t
        for doc_id, doc_rows in by_document.items()
        if doc_id in documents
        for t in targets(documents[doc_id], doc_rows)
        if t.raw_txn_id not in taken
    ]
    bank_rows = [
        (r, documents[r.document_id].source_account_code)
        for r in rows
        if r.document_id in documents
        and documents[r.document_id].document_type == "bank_statement"
        and r.status in ("staged", "approved")
        and not r.is_copy
        and not r.match_declined
    ]
    pairs = pair(bank_rows, candidates)
    for row, target in pairs:
        row.matched_txn_id = target.raw_txn_id
        logger.info(
            "Matched bank row %s (%s %s) to %s", row.raw_txn_id, row.txn_date, row.amount, target.raw_txn_id
        )
    await db.flush()
    return len(pairs)


_KIND = {
    "paystub": "paystub net pay",
    "mortgage_statement": "mortgage statement total",
    "credit_card": "card payment",
}


async def matched_rows(db: AsyncSession, period_id: uuid.UUID) -> list[MatchedTransactionRead]:
    """The period's matched bank rows, each with what it matched, for review."""
    rows = (
        await db.scalars(
            select(RawTransaction)
            .where(RawTransaction.period_id == period_id, RawTransaction.matched_txn_id.is_not(None))
            .order_by(RawTransaction.txn_date, RawTransaction.created_at)
        )
    ).all()
    if not rows:
        return []
    found = await db.execute(
        select(RawTransaction.raw_txn_id, RawTransaction.txn_date, Document.document_type)
        .join(Document, Document.document_id == RawTransaction.document_id)
        .where(RawTransaction.raw_txn_id.in_([r.matched_txn_id for r in rows]))
    )
    other = {txn_id: (txn_date, document_type) for txn_id, txn_date, document_type in found}
    result = []
    for r in rows:
        txn_date, document_type = other[r.matched_txn_id]
        kind = _KIND.get(document_type, document_type.replace("_", " "))
        base = RawTransactionRead.model_validate(r).model_dump()
        result.append(MatchedTransactionRead(**base, matched_with=f"{kind}, {txn_date:%b} {txn_date.day}"))
    return result


async def unmatch(db: AsyncSession, period_id: uuid.UUID, txn_id: uuid.UUID) -> RawTransaction | None:
    """Take a bank row out of its match for good: it's then classified and posted like any
    other row. None if it isn't a matched row in the period."""
    row = await db.get(RawTransaction, txn_id)
    if row is None or row.period_id != period_id or row.matched_txn_id is None:
        return None
    row.matched_txn_id = None
    row.match_declined = True
    await db.flush()
    await db.refresh(row)
    logger.info("Unmatched bank row %s in period %s", txn_id, period_id)
    return row
