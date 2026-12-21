"""What an account did in a period: its journal lines, the statement rows never posted,
and the documents uploaded for it.

Read by the reconciliation agent's ledger tools (`app/tools/ledger.py`). Every description is
scrubbed and masked here, so any caller gets text that is safe to send to a model.
"""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.raw_transaction import RawTransaction
from app.services import mask, scrub
from app.services import term as term_service
from app.services.parse import MORTGAGE_LOAN_ACCOUNT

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


@dataclass(frozen=True)
class AccountDocument:
    file_name: str
    document_type: str
    parse_status: str  # pending, in_progress, complete or failed
    transaction_count: int
    net_amount: Decimal  # the rows' amounts added up: positive = money in
    statement_balance: Decimal | None  # what the statement printed, if it printed one


async def _scrub_for_account(
    db: AsyncSession, account_code: int, texts: list[str]
) -> list[str]:
    # Descriptions derive from statement text and carry the same identifiers. The account
    # name is a keep_term: it comes from the chart of accounts, and the agent needs it.
    account = await db.get(Account, account_code)
    keep = [account.account_name] if account else []
    redact = await term_service.load(db)
    aliases = await term_service.load_aliases(db)
    return [
        mask.for_llm(scrub.for_llm(t, "description", keep_terms=keep, redact_terms=redact)[0], aliases)
        for t in texts
    ]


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
        db, account_code, [r.description for r in rows]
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
        db, account_code, [r.description for r in rows]
    )
    return [
        UnpostedTransaction(r.txn_date, d, r.amount, r.status, r.is_duplicate)
        for r, d in zip(rows, descriptions, strict=True)
    ]


async def account_documents(
    db: AsyncSession, period_id: uuid.UUID, account_code: int
) -> list[AccountDocument]:
    """The documents uploaded for the account in the period, with what each one holds.

    A mortgage statement counts for the loan as well as for the account that paid it.
    """
    for_account = Document.source_account_code == account_code
    if account_code == MORTGAGE_LOAN_ACCOUNT:
        for_account = or_(for_account, Document.document_type == "mortgage_statement")
    rows = (
        await db.execute(
            select(
                Document.file_name,
                Document.document_type,
                Document.parse_status,
                Document.statement_balance,
                func.count(RawTransaction.raw_txn_id),
                func.coalesce(func.sum(RawTransaction.amount), 0),
            )
            .outerjoin(RawTransaction, RawTransaction.document_id == Document.document_id)
            .where(Document.period_id == period_id, for_account)
            .group_by(Document.document_id)
            .order_by(Document.created_at, Document.file_name)
        )
    ).all()
    # File names are typed by banks and people, and can carry a name or an account number.
    names = await _scrub_for_account(db, account_code, [r.file_name for r in rows])
    return [
        AccountDocument(name, r.document_type, r.parse_status, r[4], Decimal(r[5]), r.statement_balance)
        for r, name in zip(rows, names, strict=True)
    ]
