"""Journal posting service.

Converts approved RawTransactions into balanced double-entry JournalEntry +
JournalLine records. All debit/credit decisions are deterministic Python.

Posting rules
─────────────
Statement transactions (bank_statement, credit_card, investment, mortgage_statement):
  One 2-line entry per transaction.
  amount >= 0  →  Debit source_account,   Credit category_account
  amount <  0  →  Debit category_account, Credit source_account
  Both lines use abs(amount). Uniform across Asset and Liability sources because
  the Parse phase signs amounts from the cardholder's perspective.

Paystub transactions:
  One multi-line entry per paystub document (all txns for that doc grouped together).
  earning   (amount > 0)  →  Credit suggested_account_code
  deduction (amount < 0)  →  Debit  suggested_account_code  (abs value)
  Balancing line: Debit doc.source_account_code with net_pay = sum(amounts).
  Raises JournalError if source_account_code is None or net_pay <= 0.
"""

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.schemas.account import AccountRead
from app.schemas.api_responses import (
    JournalEntryWithLines,
    JournalPageResponse,
    ManualJournalEntryCreate,
    PostedRow,
)
from app.schemas.document import DocumentRead
from app.schemas.journal import JournalEntryRead, JournalLineRead
from app.schemas.period import PeriodRead
from app.schemas.raw_transaction import RawTransactionRead
from app.services import transfers as transfers_service

logger = logging.getLogger(__name__)

_ZERO = Decimal("0")


class JournalError(Exception):
    """Raised for invalid or unpostable journal operations."""


_VALID_MANUAL_SOURCE_TYPES = frozenset({"manual", "adjusting", "closing"})


async def create_manual_entry(
    db: AsyncSession,
    period_id: uuid.UUID,
    entry_date: date,
    description: str,
    source_type: str,
    lines: list[tuple[int, Decimal, Decimal, str | None]],
) -> JournalEntry:
    """Create a balanced journal entry directly (no RawTransaction workflow).

    Each line is (account_code, debit_amount, credit_amount, memo).
    Raises JournalError if the entry is empty or does not balance.
    """
    if source_type not in _VALID_MANUAL_SOURCE_TYPES:
        raise JournalError(f"Invalid source_type: {source_type!r}")
    if not lines:
        raise JournalError("Entry must have at least one line")

    total_debits = sum(d for _, d, _, _ in lines)
    total_credits = sum(c for _, _, c, _ in lines)
    if total_debits != total_credits:
        raise JournalError(
            f"Entry does not balance: debits={total_debits} credits={total_credits}"
        )

    eid = uuid.uuid4()
    entry = JournalEntry(
        entry_id=eid,
        period_id=period_id,
        entry_date=entry_date,
        description=description,
        source_type=source_type,
        is_adjusting=(source_type == "adjusting"),
        is_closing=(source_type == "closing"),
        created_by="user",
    )
    db.add(entry)
    for account_code, debit, credit, memo in lines:
        db.add(JournalLine(
            entry_id=eid,
            account_code=account_code,
            debit_amount=debit,
            credit_amount=credit,
            memo=memo,
        ))
    await db.flush()
    await db.refresh(entry)
    logger.info("Created manual journal entry %s for period %s", eid, period_id)
    return entry


async def delete_manual_entry(
    db: AsyncSession,
    entry_id: uuid.UUID,
    period_id: uuid.UUID,
) -> None:
    """Delete a user-created journal entry and its lines.

    Only entries with created_by='user' belonging to the given period may be deleted.
    """
    entry = await db.get(JournalEntry, entry_id)
    if entry is None or entry.period_id != period_id:
        raise JournalError("Journal entry not found")
    if entry.created_by != "user":
        raise JournalError("Only manually-created entries can be deleted")

    await db.execute(delete(JournalLine).where(JournalLine.entry_id == entry_id))
    await db.execute(delete(JournalEntry).where(JournalEntry.entry_id == entry_id))
    await db.flush()
    logger.info("Deleted manual journal entry %s", entry_id)


async def delete_entry(
    db: AsyncSession,
    entry_id: uuid.UUID,
    period_id: uuid.UUID,
) -> None:
    """Delete any journal entry and its lines.

    For system-created entries (paystub/statement), also reverts the associated
    RawTransactions back to 'approved' so they can be corrected and re-posted.
    """
    entry = await db.get(JournalEntry, entry_id)
    if entry is None or entry.period_id != period_id:
        raise JournalError("Journal entry not found")

    if entry.created_by == "python":
        await db.execute(
            update(RawTransaction)
            .where(
                RawTransaction.journal_entry_id == entry_id,
                RawTransaction.period_id == period_id,
            )
            .values(status="approved", journal_entry_id=None)
        )

    await db.execute(delete(JournalLine).where(JournalLine.entry_id == entry_id))
    await db.execute(delete(JournalEntry).where(JournalEntry.entry_id == entry_id))
    await db.flush()
    logger.info("Deleted journal entry %s (created_by=%s)", entry_id, entry.created_by)


_Built = tuple[JournalEntry, list[JournalLine], list[RawTransaction]]


async def _build_period_entries(
    db: AsyncSession, period_id: uuid.UUID, only: set[uuid.UUID] | None = None
) -> tuple[list[_Built], list[str]]:
    """Build the entries for every approved, unposted transaction (or just those in
    `only`), without adding them.

    Returns (entries, problems): each entry with the transactions it posts, and one
    message per transaction or document that can't post (no source account, no
    category, an unbalanced paystub). Those rows stay approved.
    """
    query = select(RawTransaction).where(
        RawTransaction.period_id == period_id,
        RawTransaction.status == "approved",
        RawTransaction.is_copy.is_(False),
    )
    if only is not None:
        query = query.where(RawTransaction.raw_txn_id.in_(only))
    txns_result = await db.scalars(query.order_by(RawTransaction.document_id, RawTransaction.txn_date))
    approved: Sequence[RawTransaction] = txns_result.all()
    if not approved:
        return [], []

    doc_ids = {t.document_id for t in approved}
    docs_result = await db.scalars(
        select(Document).where(Document.document_id.in_(doc_ids))
    )
    docs_by_id: dict[uuid.UUID, Document] = {d.document_id: d for d in docs_result.all()}

    # Collect all account codes we'll need and load them in one query
    needed_codes: set[int] = set()
    for txn in approved:
        if txn.suggested_account_code:
            needed_codes.add(txn.suggested_account_code)
    for doc in docs_by_id.values():
        if doc.source_account_code:
            needed_codes.add(doc.source_account_code)

    accounts_result = await db.scalars(
        select(Account).where(Account.account_code.in_(needed_codes))
    )
    accounts_by_code: dict[int, Account] = {a.account_code: a for a in accounts_result.all()}

    # Paystubs and mortgage statements group all txns from one document into a
    # single balanced entry; other statement txns post individually.
    paystub_groups: dict[uuid.UUID, list[RawTransaction]] = {}
    mortgage_groups: dict[uuid.UUID, list[RawTransaction]] = {}
    statement_txns: list[RawTransaction] = []

    for txn in approved:
        doc = docs_by_id[txn.document_id]
        if doc.document_type == "paystub":
            paystub_groups.setdefault(doc.document_id, []).append(txn)
        elif doc.document_type == "mortgage_statement":
            mortgage_groups.setdefault(doc.document_id, []).append(txn)
        else:
            statement_txns.append(txn)

    built: list[_Built] = []
    problems: list[str] = []

    for txn in statement_txns:
        try:
            entry, lines = _build_statement_entry(txn, docs_by_id[txn.document_id], accounts_by_code)
        except JournalError as exc:
            problems.append(str(exc))
            continue
        built.append((entry, lines, [txn]))

    for doc_id, group in paystub_groups.items():
        try:
            built.extend(_build_paystub_entries(docs_by_id[doc_id], group, accounts_by_code))
        except JournalError as exc:
            problems.append(str(exc))

    for doc_id, group in mortgage_groups.items():
        try:
            entry, lines = _build_mortgage_entry(docs_by_id[doc_id], group, accounts_by_code)
        except JournalError as exc:
            problems.append(str(exc))
            continue
        built.append((entry, lines, group))

    return built, problems


async def posting_status(
    db: AsyncSession, period_id: uuid.UUID, only: set[uuid.UUID] | None = None
) -> tuple[int, list[str]]:
    """(entries ready to post, why the rest can't), without posting anything."""
    built, problems = await _build_period_entries(db, period_id, only)
    return len(built), problems


async def post_period(
    db: AsyncSession, period_id: uuid.UUID, only: set[uuid.UUID] | None = None
) -> int:
    """Post the period's approved transactions (or just those in `only`) as journal entries.

    Returns the number of JournalEntry records created. Rows that can't post
    (see `posting_status`) stay approved.
    """
    built, problems = await _build_period_entries(db, period_id, only)
    for problem in problems:
        logger.warning("Not posted in period %s: %s", period_id, problem)
    for entry, lines, txns in built:
        db.add(entry)
        db.add_all(lines)
        for txn in txns:
            txn.status = "posted"
            txn.journal_entry_id = entry.entry_id
    await db.flush()
    logger.info("Posted %d journal entries for period %s", len(built), period_id)
    return len(built)


def _build_statement_entry(
    txn: RawTransaction,
    doc: Document,
    accounts_by_code: dict[int, Account],
) -> tuple[JournalEntry, list[JournalLine]]:
    if doc.source_account_code is None:
        raise JournalError(f"{doc.file_name} has no source account")
    if txn.suggested_account_code is None:
        raise JournalError(f"{txn.description!r} ({txn.txn_date}) has no account")
    if doc.source_account_code not in accounts_by_code:
        raise JournalError(f"Source account {doc.source_account_code} not found")
    if txn.suggested_account_code not in accounts_by_code:
        raise JournalError(f"Category account {txn.suggested_account_code} not found")

    eid = uuid.uuid4()
    entry = JournalEntry(
        entry_id=eid,
        period_id=txn.period_id,
        entry_date=txn.txn_date,
        description=txn.description,
        source_type="statement",
        source_document_id=doc.document_id,
        created_by="python",
    )
    amount = abs(txn.amount)
    if txn.amount >= _ZERO:
        debit_code, credit_code = doc.source_account_code, txn.suggested_account_code
    else:
        debit_code, credit_code = txn.suggested_account_code, doc.source_account_code

    lines = [
        JournalLine(entry_id=eid, account_code=debit_code, debit_amount=amount, credit_amount=_ZERO),
        JournalLine(entry_id=eid, account_code=credit_code, debit_amount=_ZERO, credit_amount=amount),
    ]
    return entry, lines


def _build_mortgage_entry(
    doc: Document,
    txns: list[RawTransaction],
    accounts_by_code: dict[int, Account],
) -> tuple[JournalEntry, list[JournalLine]]:
    """Build one balanced entry per mortgage statement.

    Each component transaction (principal, interest, escrow, taxes, insurance)
    becomes a debit line against its suggested_account_code; the total is
    credited to the document's source_account_code (checking).
    """
    if doc.source_account_code is None:
        raise JournalError(f"{doc.file_name} has no source account")
    if doc.source_account_code not in accounts_by_code:
        raise JournalError(f"Source account {doc.source_account_code} not found")
    for txn in txns:
        if txn.suggested_account_code is None:
            raise JournalError(
                f"{doc.file_name}: {txn.description!r} has no account"
            )
        if txn.suggested_account_code not in accounts_by_code:
            raise JournalError(f"Account {txn.suggested_account_code} not found")

    eid = uuid.uuid4()
    entry = JournalEntry(
        entry_id=eid,
        period_id=txns[0].period_id,
        entry_date=txns[0].txn_date,
        description=f"Mortgage Payment — {doc.file_name}",
        source_type="statement",
        source_document_id=doc.document_id,
        created_by="python",
    )

    lines: list[JournalLine] = []
    total = _ZERO
    for txn in txns:
        amount = abs(txn.amount)
        lines.append(JournalLine(
            entry_id=eid,
            account_code=txn.suggested_account_code,
            debit_amount=amount,
            credit_amount=_ZERO,
            memo=txn.description,
        ))
        total += amount

    if total <= _ZERO:
        raise JournalError(
            f"{doc.file_name} has no positive payment components"
        )

    lines.append(JournalLine(
        entry_id=eid,
        account_code=doc.source_account_code,
        debit_amount=_ZERO,
        credit_amount=total,
    ))

    return entry, lines


async def unpost_document(
    db: AsyncSession,
    document_id: uuid.UUID,
    period_id: uuid.UUID,
) -> int:
    """Reverse posting for all transactions from a specific document.

    Deletes the JournalEntry and JournalLine records that were created during
    posting and resets those RawTransactions back to 'approved' so they can be
    corrected and re-posted. Returns the number of transactions reverted.
    """
    txns_result = await db.scalars(
        select(RawTransaction).where(
            RawTransaction.document_id == document_id,
            RawTransaction.period_id == period_id,
            RawTransaction.status == "posted",
        )
    )
    txns: Sequence[RawTransaction] = txns_result.all()
    if not txns:
        return 0

    entry_ids = {t.journal_entry_id for t in txns if t.journal_entry_id}

    for txn in txns:
        txn.status = "approved"
        txn.journal_entry_id = None

    await db.flush()

    await db.execute(delete(JournalLine).where(JournalLine.entry_id.in_(entry_ids)))
    await db.execute(delete(JournalEntry).where(JournalEntry.entry_id.in_(entry_ids)))

    await db.flush()
    logger.info(
        "Unposted %d transactions for document %s (deleted %d entries)",
        len(txns),
        document_id,
        len(entry_ids),
    )
    return len(txns)


def _build_paystub_entries(
    doc: Document,
    txns: list[RawTransaction],
    accounts_by_code: dict[int, Account],
) -> list[tuple[JournalEntry, list[JournalLine], list[RawTransaction]]]:
    """Build one balanced journal entry per pay date found in the document.

    Paystubs can contain multiple pay periods (e.g. two pay dates in one PDF).
    Each pay date becomes its own entry so the ledger shows discrete paychecks.
    """
    # Determine the deposit (source) account once for the whole document.
    # Prefer the document's own field; fall back to whichever transaction has
    # the LARGEST positive amount mapped to an Asset account — that is the net
    # pay deposit, not a small employer contribution like CO STK CONT.
    source_code: int | None = doc.source_account_code
    if source_code is None:
        best_amount = _ZERO
        for txn in txns:
            if txn.suggested_account_code and txn.amount > best_amount:
                acct = accounts_by_code.get(txn.suggested_account_code)
                if acct and acct.account_type == "Asset":
                    best_amount = txn.amount
                    source_code = txn.suggested_account_code
    if source_code is None:
        raise JournalError(
            f"{doc.file_name} has no deposit account — "
            "assign the checking account to the net pay line before posting"
        )

    # Group transactions by pay date; preserve document order within each date.
    date_groups: dict = {}
    for txn in txns:
        date_groups.setdefault(txn.txn_date, []).append(txn)

    results: list[tuple[JournalEntry, list[JournalLine], list[RawTransaction]]] = []
    for pay_date in sorted(date_groups):
        group = date_groups[pay_date]
        entry, lines = _build_single_paystub_entry(doc, pay_date, group, source_code, accounts_by_code)
        results.append((entry, lines, group))
    return results


def _build_single_paystub_entry(
    doc: Document,
    pay_date,
    txns: list[RawTransaction],
    source_code: int,
    accounts_by_code: dict[int, Account],
) -> tuple[JournalEntry, list[JournalLine]]:
    eid = uuid.uuid4()
    entry = JournalEntry(
        entry_id=eid,
        period_id=txns[0].period_id,
        entry_date=pay_date,
        description=f"Paystub — {doc.file_name}",
        source_type="paystub",
        source_document_id=doc.document_id,
        created_by="python",
    )

    lines: list[JournalLine] = []
    explicit_net_pay = _ZERO

    for txn in txns:
        if txn.suggested_account_code is None:
            raise JournalError(
                f"{doc.file_name}: {txn.description!r} has no account"
            )
        if txn.suggested_account_code not in accounts_by_code:
            raise JournalError(f"Account {txn.suggested_account_code} not found")

        # The net pay transaction maps to the deposit account — accumulate it
        # as the balancing debit rather than running it through P&L logic.
        if txn.suggested_account_code == source_code:
            explicit_net_pay += txn.amount
            continue

        amount = abs(txn.amount)
        if txn.amount >= _ZERO:
            lines.append(JournalLine(
                entry_id=eid,
                account_code=txn.suggested_account_code,
                debit_amount=_ZERO,
                credit_amount=amount,
                memo=txn.description,
            ))
        else:
            lines.append(JournalLine(
                entry_id=eid,
                account_code=txn.suggested_account_code,
                debit_amount=amount,
                credit_amount=_ZERO,
                memo=txn.description,
            ))

    # Use the explicit net pay amount if present; otherwise compute from P&L lines.
    net_pay = explicit_net_pay if explicit_net_pay > _ZERO else sum(
        t.amount for t in txns if t.suggested_account_code != source_code
    )
    if net_pay <= _ZERO:
        raise JournalError(
            f"{doc.file_name}: net pay computed as {net_pay} — check for missing earning lines"
        )
    lines.append(JournalLine(
        entry_id=eid,
        account_code=source_code,
        debit_amount=net_pay,
        credit_amount=_ZERO,
    ))

    total_debits = sum(line.debit_amount for line in lines)
    total_credits = sum(line.credit_amount for line in lines)
    if total_debits != total_credits:
        raise JournalError(
            f"Paystub entry does not balance: debits={total_debits} credits={total_credits}"
        )

    return entry, lines


def _build_entry_with_lines(
    entry: JournalEntry, lines_by_entry: dict, rows_by_entry: dict | None = None
) -> JournalEntryWithLines:
    entry_lines = [JournalLineRead.model_validate(ln) for ln in lines_by_entry.get(entry.entry_id, [])]
    rows = [PostedRow.model_validate(t) for t in (rows_by_entry or {}).get(entry.entry_id, [])]
    base = JournalEntryRead.model_validate(entry).model_dump()
    return JournalEntryWithLines(**base, lines=entry_lines, transactions=rows)


async def build_page(db: AsyncSession, period: Period) -> JournalPageResponse:
    period_id = period.period_id
    accounts_result = await db.scalars(
        select(Account).where(Account.is_active.is_(True)).order_by(Account.account_code)
    )
    accounts = list(accounts_result.all())

    staged_result = await db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "staged",
            RawTransaction.is_copy.is_(False),
        )
        .order_by(RawTransaction.txn_date, RawTransaction.created_at)
    )
    approved_result = await db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "approved",
            RawTransaction.is_copy.is_(False),
        )
        .order_by(RawTransaction.txn_date, RawTransaction.created_at)
    )
    entries_result = await db.scalars(
        select(JournalEntry)
        .where(JournalEntry.period_id == period_id)
        .order_by(JournalEntry.entry_date, JournalEntry.created_at)
    )
    lines_result = await db.scalars(
        select(JournalLine).join(JournalEntry, JournalLine.entry_id == JournalEntry.entry_id)
        .where(JournalEntry.period_id == period_id)
    )

    lines_by_entry: dict = defaultdict(list)
    for line in lines_result.all():
        lines_by_entry[line.entry_id].append(line)

    # The rows each posted entry came from, so the Post step can change their accounts.
    rows_by_entry: dict = defaultdict(list)
    for row in await db.scalars(
        select(RawTransaction)
        .where(RawTransaction.period_id == period_id, RawTransaction.status == "posted")
        .order_by(RawTransaction.txn_date, RawTransaction.created_at)
    ):
        rows_by_entry[row.journal_entry_id].append(row)

    staged = list(staged_result.all())
    has_unclassified = any(
        t.classifier_confidence == Decimal("0") and not t.is_copy for t in staged
    )

    all_docs_result = await db.scalars(
        select(Document)
        .where(Document.period_id == period_id)
        .order_by(Document.created_at)
    )
    all_docs = list(all_docs_result.all())
    docs_missing_source = [
        d for d in all_docs
        if d.source_account_code is None and d.parse_status == "complete"
    ]

    return JournalPageResponse(
        period=PeriodRead.model_validate(period),
        accounts=[AccountRead.model_validate(a) for a in accounts],
        staged=[RawTransactionRead.model_validate(t) for t in staged],
        approved=[RawTransactionRead.model_validate(t) for t in approved_result.all()],
        matched=await transfers_service.matched_rows(db, period_id),
        entries=[_build_entry_with_lines(e, lines_by_entry, rows_by_entry) for e in entries_result.all()],
        has_unclassified=has_unclassified,
        documents=[DocumentRead.model_validate(d) for d in all_docs],
        docs_missing_source=[DocumentRead.model_validate(d) for d in docs_missing_source],
    )


async def create_entry_from_request(
    db: AsyncSession, period: Period, body: ManualJournalEntryCreate
) -> JournalEntryWithLines:
    """Validate a manual-entry request body, create the entry and return it with its lines."""
    try:
        entry_date = date.fromisoformat(body.entry_date)
    except ValueError as exc:
        raise JournalError("Invalid date") from exc

    try:
        lines: list[tuple[int, Decimal, Decimal, str | None]] = [
            (ln.account_code, Decimal(ln.debit), Decimal(ln.credit), ln.memo)
            for ln in body.lines
        ]
    except InvalidOperation as exc:
        raise JournalError(f"Invalid amount: {exc}") from exc

    entry = await create_manual_entry(
        db, period.period_id, entry_date, body.description, body.source_type, lines
    )

    lines_result = await db.scalars(select(JournalLine).where(JournalLine.entry_id == entry.entry_id))
    lines_by_entry: dict = {entry.entry_id: list(lines_result.all())}
    logger.info("Created manual journal entry %s for period %s", entry.entry_id, period.period_id)
    return _build_entry_with_lines(entry, lines_by_entry)
