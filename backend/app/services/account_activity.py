"""What an account did in a period: its journal lines and the statement rows never posted.

Read by the reconciliation agent's ledger tools (`app/tools/ledger.py`). Every description is
scrubbed here, so any caller gets text that is safe to send to a model.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.raw_transaction import RawTransaction
from app.services.scrub import scrub_descriptions_for_prompt

LEDGER_LIMIT = 200


@dataclass(frozen=True)
class LedgerLine:
    entry_date: date
    description: str
    source_type: str  # paystub, statement, manual, adjusting or closing
    debit: Decimal
    credit: Decimal


@dataclass(frozen=True)
class UnpostedTransaction:
    txn_date: date
    description: str
    amount: Decimal  # signed: positive = money in, negative = money out
    status: str  # staged, approved or rejected
    is_duplicate: bool


async def _scrub_for_account(
    db: AsyncSession, account_code: int, texts: list[str], context: str
) -> list[str]:
    # Descriptions derive from statement text and carry the same identifiers. The account
    # name is a keep_term: it comes from the chart of accounts, and the agent needs it.
    account = await db.get(Account, account_code)
    keep = [account.account_name] if account else []
    return scrub_descriptions_for_prompt(texts, keep_terms=keep, context=context)


async def account_ledger_lines(
    db: AsyncSession, period_id: uuid.UUID, account_code: int
) -> list[LedgerLine]:
    """The account's journal lines in the period, oldest first, with scrubbed descriptions."""
    rows = (
        await db.execute(
            select(
                JournalEntry.entry_date,
                JournalEntry.description,
                JournalEntry.source_type,
                JournalLine.debit_amount,
                JournalLine.credit_amount,
            )
            .join(JournalLine, JournalLine.entry_id == JournalEntry.entry_id)
            .where(
                JournalEntry.period_id == period_id,
                JournalLine.account_code == account_code,
            )
            .order_by(JournalEntry.entry_date, JournalEntry.created_at)
            .limit(LEDGER_LIMIT)
        )
    ).all()
    descriptions = await _scrub_for_account(
        db, account_code, [r.description for r in rows], "reconciliation ledger lines"
    )
    return [
        LedgerLine(r.entry_date, d, r.source_type, r.debit_amount, r.credit_amount)
        for r, d in zip(rows, descriptions, strict=True)
    ]


async def account_unposted_transactions(
    db: AsyncSession, period_id: uuid.UUID, account_code: int
) -> list[UnpostedTransaction]:
    """Statement rows for the account in the period that never reached the ledger."""
    rows = (
        await db.scalars(
            select(RawTransaction)
            .join(Document, Document.document_id == RawTransaction.document_id)
            .where(
                RawTransaction.period_id == period_id,
                Document.source_account_code == account_code,
                RawTransaction.status != "posted",
            )
            .order_by(RawTransaction.txn_date)
            .limit(LEDGER_LIMIT)
        )
    ).all()
    descriptions = await _scrub_for_account(
        db, account_code, [r.description for r in rows], "reconciliation unposted transactions"
    )
    return [
        UnpostedTransaction(r.txn_date, d, r.amount, r.status, r.is_duplicate)
        for r, d in zip(rows, descriptions, strict=True)
    ]
