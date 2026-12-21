"""Parse phase: turn one Document into RawTransaction rows in `staged` status.

A parse has three parts, so the close workflow can run a month's model calls
concurrently while every database write stays on its one session, in order:

1. `prepare` (session): check the document's type against its file, redact the
   text a model will see and learn the private terms it found. Sequential, so a
   term learned from one document is redacted from the next.
2. `extract` (no session): the model calls, or the deterministic mapper.
3. `save` (session): replace the document's rows with the extracted ones.

`parse_document` runs the three in a row for one document. Tests should target
it (with stubbed agents) rather than the routes.
"""

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models import (
    MORTGAGE_MODEL,
    PAYSTUB_MODEL,
    SCHEMA_MAPPER_MODEL,
    STATEMENT_MODEL,
    get_model,
)
from app.agents.mortgage import ExtractedMortgage, mortgage_agent
from app.agents.paystub import ExtractedPaystubs, PaystubLine, paystub_agent
from app.agents.statement import ExtractedStatement, ExtractedTxn, statement_agent
from app.core.config import get_settings
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import mask, scrub
from app.services import term as term_service
from app.services.document import read_file
from app.services.file_readers import (
    Decoded,
    ParseError,
    decode,
    read_opening_balances_xlsx,
)
from app.services.scrub import PrivateTerm
from app.services.statement_mapper import (
    closing_balance,
    csv_to_transactions_async,
    xlsx_to_transactions_async,
)

logger = logging.getLogger(__name__)

# The types whose files must be PDFs, read by a model, and the label each logs under.
_PDF_TYPES = {"paystub": "paystub", "mortgage_statement": "mortgage statement"}


# ── what a run loads once ───────────────────────────────────────────────────


class PaystubRule(NamedTuple):
    """An account's `paystub_mapping`, and which side of the paystub it applies to."""

    pattern: re.Pattern[str]
    account_code: int
    is_earning: bool  # an Income account takes earnings; any other takes deductions and taxes


@dataclass(slots=True)
class ParseContext:
    """What every document in a run needs from the database, loaded once.

    `keep_terms` are the active account names, which must survive redaction: the
    router matches a statement to its account on the institution or product name.
    `redact_terms` grows as `prepare` learns terms from each document.
    `aliases` mask institution names in what a model sees (`mask.for_llm`).
    """

    keep_terms: list[str]
    redact_terms: list[PrivateTerm]
    paystub_rules: list[PaystubRule]
    aliases: mask.Aliases = ()


async def load_context(db: AsyncSession) -> ParseContext:
    """One query for the chart of accounts, one for the private terms and one for aliases."""
    accounts = (await db.scalars(select(Account).order_by(Account.account_code))).all()
    return ParseContext(
        keep_terms=[a.account_name for a in accounts if a.is_active and a.account_name],
        redact_terms=await term_service.load(db),
        paystub_rules=[
            PaystubRule(_wildcard_to_regex(a.paystub_mapping), a.account_code, a.account_type == "Income")
            for a in accounts
            if a.paystub_mapping
        ],
        aliases=await term_service.load_aliases(db),
    )


def _wildcard_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a paystub mapping like ``INS MED U *`` or ``CO STK CONT|STOCK PURCH``
    into an anchored regex. ``*`` matches anything; ``|`` separates alternatives."""
    alternatives = [alt.strip() for alt in pattern.split("|") if alt.strip()]
    parts = []
    for alt in alternatives:
        # A model sometimes drops the " *" the paystub prints after a label, so it's optional.
        ending = "(?: .*)?" if alt.endswith(" *") else ""
        escaped = re.escape(alt.removesuffix(" *")).replace(r"\*", ".*") + ending
        parts.append(escaped)
    joined = "|".join(parts)
    return re.compile(rf"^(?:{joined})$", re.IGNORECASE)


def match_paystub_line(rules: list[PaystubRule], label: str, *, is_earning: bool) -> int | None:
    """The account whose `paystub_mapping` matches the label, or None.

    One label can be on both sides: the employer's stock contribution is income as an
    earning and goes into the stock account as a deduction.
    """
    for rule in rules:
        if rule.is_earning == is_earning and rule.pattern.match(label.strip()):
            return rule.account_code
    return None


def normalize_description(desc: str) -> str:
    return re.sub(r"\s+", " ", desc.strip().lower())


def _dedup_hash(period_id: uuid.UUID, txn_date: object, description: str, amount: Decimal) -> str:
    payload = f"{period_id}|{txn_date}|{normalize_description(description)}|{amount}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── the three parts ─────────────────────────────────────────────────────────


@dataclass(slots=True)
class Job:
    """One document ready to extract. Plain values, so `extract` needs no session."""

    document_id: uuid.UUID
    period_id: uuid.UUID
    document_type: str
    file_name: str
    source_account_code: int | None
    decoded: Decoded
    period_end: date
    # The redacted PDF text: the only full document text a model ever sees.
    llm_text: str | None = None


@dataclass(slots=True)
class Extraction:
    rows: list["_PreparedTxn"]
    llm_model: str | None
    # What the statement printed, for the Balances step (see `Document.statement_balance`).
    statement_balance: Decimal | None = None


def check_parseable(document: Document) -> None:
    """Raise ParseError if the document's type can't be parsed from its file. Reads nothing."""
    extension = Path(document.file_name).suffix.lower()
    doc_type = document.document_type

    if doc_type == "manual":
        raise ParseError("manual documents are not parsed")
    if doc_type == "unknown":
        # Without a resolved type a PDF would go to the statement extractor, which
        # mis-parses paystubs and mortgage statements as bank statements.
        raise ParseError(
            "Document type is 'unknown' — run the orchestrator to classify it before parsing"
        )
    if doc_type == "opening_balances" and extension != ".xlsx":
        raise ParseError(f"Opening balances must be uploaded as .xlsx (got {extension})")
    if doc_type == "paystub" and extension != ".pdf":
        raise ParseError(f"Paystubs must be .pdf (got {extension})")
    if doc_type == "mortgage_statement" and extension != ".pdf":
        raise ParseError(f"Mortgage statements must be .pdf (got {extension})")


async def prepare(
    db: AsyncSession, document: Document, decoded: Decoded, ctx: ParseContext
) -> Job:
    """Check the document can be parsed and redact what a model will read.

    Raises ParseError for a type the file can't be. Learned terms are added to
    the session (the caller commits) and to `ctx`, for the documents after this one.
    """
    check_parseable(document)
    name = document.file_name
    doc_type = document.document_type
    job = Job(
        document_id=document.document_id,
        period_id=document.period_id,
        document_type=doc_type,
        file_name=name,
        source_account_code=document.source_account_code,
        decoded=decoded,
        period_end=(await db.get(Period, document.period_id)).period_end,
    )
    if decoded.pdf_text is not None and doc_type != "opening_balances":
        scrubbed, report = scrub.for_llm(
            decoded.pdf_text, "document", keep_terms=ctx.keep_terms, redact_terms=ctx.redact_terms
        )
        # The rules found a name or a short account number they were sure of: save it,
        # so it's caught everywhere from now on, unlabelled mentions included.
        ctx.redact_terms.extend(await term_service.learn(db, report.detected, ctx.keep_terms))
        logger.info("Scrubbed %s %s: %s", _PDF_TYPES.get(doc_type, "statement"), name, report.summary())
        job.llm_text = mask.for_llm(scrubbed, ctx.aliases)
    return job


async def extract(job: Job, ctx: ParseContext) -> Extraction:
    """Run the right extractor. Model calls happen here, and nothing touches the session."""
    doc_type = job.document_type
    decoded = job.decoded

    if doc_type == "opening_balances":
        return Extraction([], None)  # `save` posts the entry from the file itself

    if doc_type == "paystub":
        logger.debug("Extracting paystub via LLM: %s", job.file_name)
        extracted: ExtractedPaystubs = mask.restore(
            (await paystub_agent.run(job.llm_text, model=get_model(PAYSTUB_MODEL))).output, ctx.aliases
        )
        for paystub in extracted.paystubs:
            paystub.lines = [line for line in paystub.lines if line.amount != 0]
        return Extraction(
            _prepare_paystub_lines(extracted, job.source_account_code, ctx.paystub_rules),
            PAYSTUB_MODEL,
        )

    if doc_type == "mortgage_statement":
        logger.debug("Extracting mortgage statement via LLM: %s", job.file_name)
        extracted_mortgage: ExtractedMortgage = mask.restore(
            (await mortgage_agent.run(job.llm_text, model=get_model(MORTGAGE_MODEL))).output, ctx.aliases
        )
        return Extraction(
            _prepare_mortgage_lines(extracted_mortgage), MORTGAGE_MODEL, extracted_mortgage.principal_balance
        )

    # All other types follow the statement shape regardless of upstream tag.
    # Rows are always decoded deterministically; the LLM is only consulted when the
    # header row itself is unrecognized, so `llm_model` is set only if that happened.
    if decoded.csv_rows is not None:
        logger.debug("Parsing CSV statement: %s", job.file_name)
        txns, used_llm = await csv_to_transactions_async(
            decoded.csv_rows, ctx.redact_terms, ctx.aliases
        )
        return Extraction(
            _prepare_statement_txns(txns), SCHEMA_MAPPER_MODEL if used_llm else None, _bank_balance(job, txns)
        )

    if decoded.xlsx_rows is not None:
        logger.debug("Parsing XLSX statement: %s", job.file_name)
        txns, used_llm = await xlsx_to_transactions_async(
            decoded.xlsx_rows, ctx.redact_terms, ctx.aliases
        )
        return Extraction(
            _prepare_statement_txns(txns), SCHEMA_MAPPER_MODEL if used_llm else None, _bank_balance(job, txns)
        )

    logger.debug("Extracting PDF statement via LLM: %s", job.file_name)
    extracted_stmt: ExtractedStatement = mask.restore(
        (await statement_agent.run(job.llm_text, model=get_model(STATEMENT_MODEL))).output, ctx.aliases
    )
    return Extraction(_prepare_statement_txns(extracted_stmt.transactions), STATEMENT_MODEL)


def _bank_balance(job: Job, txns: list[ExtractedTxn]) -> Decimal | None:
    """A bank export's balance at period end. Other exports' balance columns aren't trusted:
    a card's sign convention differs from the ledger's."""
    if job.document_type != "bank_statement":
        return None
    return closing_balance(txns, job.period_end)


async def save(db: AsyncSession, job: Job, extraction: Extraction) -> int:
    """Replace the document's rows with the extraction's. Returns the rows (or lines) written.

    Flushes, never commits. Raises ParseError and leaves the caller to roll back
    and mark the document failed (`document.mark_parse_failed`).
    """
    document = await db.get(Document, job.document_id)
    if document is None:
        raise ParseError("Document not found")

    await db.execute(delete(RawTransaction).where(RawTransaction.document_id == job.document_id))

    if job.document_type == "opening_balances":
        # A reparse replaces the earlier opening entry rather than adding a second one.
        earlier = select(JournalEntry.entry_id).where(JournalEntry.source_document_id == job.document_id)
        await db.execute(delete(JournalLine).where(JournalLine.entry_id.in_(earlier)))
        await db.execute(delete(JournalEntry).where(JournalEntry.source_document_id == job.document_id))
        written = await _post_opening_balances(db, document, job.decoded.data)
    else:
        written = await _persist_transactions(db, document, extraction.rows)

    document.parse_status = "complete"
    document.parsed_at = datetime.now(UTC).replace(tzinfo=None)
    document.llm_model = extraction.llm_model
    document.statement_balance = extraction.statement_balance
    await db.flush()
    logger.info(
        "Parsed document %s into %d rows (model=%s)", job.document_id, written, extraction.llm_model
    )
    return written


async def parse_document(
    db: AsyncSession,
    document_id: uuid.UUID,
    ctx: ParseContext | None = None,
) -> int:
    """Read, decode and parse one Document. Returns the rows (or lines) written.

    Flushes, never commits. On failure it raises ParseError and leaves the
    caller to roll back and mark the document failed (`document.mark_parse_failed`).
    """
    document = await db.get(Document, document_id)
    if document is None:
        raise ParseError("Document not found")

    document.parse_status = "in_progress"
    await db.flush()

    try:
        check_parseable(document)
        ctx = ctx or await load_context(db)
        decoded = decode(await read_file(document), document.file_name)
        job = await prepare(db, document, decoded, ctx)
        return await save(db, job, await extract(job, ctx))
    except ParseError:
        raise
    except Exception as exc:
        logger.error("Unexpected error parsing document %s", document_id, exc_info=True)
        raise ParseError(f"Unexpected parse failure: {exc}") from exc


# ── prepared-row helpers ────────────────────────────────────────────────────


@dataclass(slots=True)
class _PreparedTxn:
    """Internal carrier between extraction and persistence."""

    txn_date: date
    description: str
    amount: Decimal
    suggested_account_code: int | None
    classifier_confidence: Decimal
    is_flagged: bool


def _prepare_statement_txns(txns: list[ExtractedTxn]) -> list[_PreparedTxn]:
    """Statement rows arrive unclassified; the classifier suggests their accounts."""
    return [
        _PreparedTxn(
            txn_date=t.txn_date,
            description=t.description,
            amount=t.amount,
            suggested_account_code=None,
            classifier_confidence=Decimal("0"),
            is_flagged=False,
        )
        for t in txns
    ]


def _prepare_paystub_lines(
    paystubs: ExtractedPaystubs,
    source_account_code: int | None,
    rules: list[PaystubRule],
) -> list[_PreparedTxn]:
    prepared: list[_PreparedTxn] = []
    for paystub in paystubs.paystubs:
        # It can't post like this, so its net pay is flagged now rather than found at posting.
        unbalanced = paystub.imbalance() != 0
        if unbalanced:
            logger.warning(
                "Paystub %s doesn't add up to its net pay: off by %s", paystub.pay_date, paystub.imbalance()
            )
        for line in paystub.lines:
            if line.kind == "net_pay":
                # Include net pay as the cash-to-checking transaction line.
                # suggested_account_code points to the deposit account (source).
                prepared.append(
                    _PreparedTxn(
                        txn_date=paystub.pay_date,
                        description=line.label,
                        amount=line.amount,  # always positive
                        suggested_account_code=source_account_code,
                        classifier_confidence=Decimal("1.000") if source_account_code else Decimal("0"),
                        is_flagged=source_account_code is None or unbalanced,
                    )
                )
                continue
            suggested = match_paystub_line(rules, line.label, is_earning=line.kind == "earning")
            if suggested is None:
                logger.warning(
                    "No paystub_mapping match for label %r — line will be flagged for review",
                    line.label,
                )
            prepared.append(
                _PreparedTxn(
                    txn_date=paystub.pay_date,
                    description=line.label,
                    amount=_signed_paystub_amount(line),
                    suggested_account_code=suggested,
                    classifier_confidence=Decimal("1.000") if suggested else Decimal("0"),
                    is_flagged=suggested is None,
                )
            )
    return prepared


# The loan the principal pays down. A mortgage statement's `principal_balance` is its balance.
MORTGAGE_LOAN_ACCOUNT = 210102

_MORTGAGE_COMPONENTS: list[tuple[str, str, int]] = [
    ("principal",      "Mortgage Principal",  MORTGAGE_LOAN_ACCOUNT),
    ("interest",       "Mortgage Interest",   510101),
    ("escrow",         "Escrow Deposit",      100202),
    ("property_tax",   "Property Tax",        510102),
    ("home_insurance", "Home Insurance",      510103),
]


def _prepare_mortgage_lines(mortgage: ExtractedMortgage) -> list[_PreparedTxn]:
    prepared: list[_PreparedTxn] = []
    for field, description, account_code in _MORTGAGE_COMPONENTS:
        amount = getattr(mortgage, field)
        if amount <= Decimal("0"):
            continue
        prepared.append(
            _PreparedTxn(
                txn_date=mortgage.payment_date,
                description=description,
                amount=-amount,  # outflow from source account (checking)
                suggested_account_code=account_code,
                classifier_confidence=Decimal("1.000"),
                is_flagged=False,
            )
        )
    return prepared


def _signed_paystub_amount(line: PaystubLine) -> Decimal:
    """Earnings are positive; deductions and taxes reduce net pay (stored negative)."""
    amount = line.amount
    if line.kind == "earning":
        return amount
    return -amount


# ── opening balances ────────────────────────────────────────────────────────


_ZERO = Decimal("0")


async def _post_opening_balances(db: AsyncSession, document: Document, data: bytes) -> int:
    """Read the opening-balances XLSX and write one balanced JournalEntry.

    Sign convention in the workbook:
      positive balance → debit-normal account (Asset / Expense)
      negative balance → credit-normal account (Liability / Equity / Income)

    The reader only checks shape; we validate sign-vs-account-type here so a
    user-facing ParseError carries the offending account.
    """
    rows = read_opening_balances_xlsx(data, document.file_name)

    period = await db.get(Period, document.period_id)
    if period is None:
        raise ParseError("Period not found")

    needed_codes = {code for code, _ in rows}
    needed_codes.add(get_settings().opening_balance_equity_account_code)
    accounts_result = await db.scalars(
        select(Account).where(Account.account_code.in_(needed_codes))
    )
    accounts_by_code: dict[int, Account] = {a.account_code: a for a in accounts_result.all()}

    equity_code = get_settings().opening_balance_equity_account_code
    if equity_code not in accounts_by_code:
        raise ParseError(
            f"Equity offset account {equity_code} not found in Chart of Accounts — "
            "set OPENING_BALANCE_EQUITY_ACCOUNT_CODE or add the account"
        )

    eid = uuid.uuid4()
    entry = JournalEntry(
        entry_id=eid,
        period_id=document.period_id,
        entry_date=period.period_end,
        description=f"Opening balances — {document.file_name}",
        source_type="adjusting",
        source_document_id=document.document_id,
        is_adjusting=True,
        created_by="python",
    )

    lines: list[JournalLine] = []
    total_debits = _ZERO
    total_credits = _ZERO
    for code, balance in rows:
        if balance == _ZERO:
            continue
        acct = accounts_by_code.get(code)
        if acct is None:
            raise ParseError(f"Account {code} not found in Chart of Accounts")
        amount = abs(balance)
        if balance > _ZERO:
            if acct.normal_balance != "debit":
                raise ParseError(
                    f"Account {code} ({acct.account_name}) is a {acct.account_type} "
                    f"(normal balance: credit) but received a positive value {balance} — "
                    "use a negative number for credit-normal accounts"
                )
            lines.append(JournalLine(
                entry_id=eid,
                account_code=code,
                debit_amount=amount,
                credit_amount=_ZERO,
                memo="Opening balance",
            ))
            total_debits += amount
        else:
            if acct.normal_balance != "credit":
                raise ParseError(
                    f"Account {code} ({acct.account_name}) is a {acct.account_type} "
                    f"(normal balance: debit) but received a negative value {balance} — "
                    "use a positive number for debit-normal accounts"
                )
            lines.append(JournalLine(
                entry_id=eid,
                account_code=code,
                debit_amount=_ZERO,
                credit_amount=amount,
                memo="Opening balance",
            ))
            total_credits += amount

    if not lines:
        raise ParseError("Opening-balances file produced no non-zero lines")

    diff = total_debits - total_credits
    if diff > _ZERO:
        lines.append(JournalLine(
            entry_id=eid,
            account_code=equity_code,
            debit_amount=_ZERO,
            credit_amount=diff,
            memo="Opening balance offset",
        ))
    elif diff < _ZERO:
        lines.append(JournalLine(
            entry_id=eid,
            account_code=equity_code,
            debit_amount=-diff,
            credit_amount=_ZERO,
            memo="Opening balance offset",
        ))
    # If diff == 0 the entry is already balanced (rare but valid).

    db.add(entry)
    for line in lines:
        db.add(line)
    await db.flush()
    return len(lines)


# ── persistence ─────────────────────────────────────────────────────────────


async def _persist_transactions(
    db: AsyncSession,
    document: Document,
    transactions: list[_PreparedTxn],
) -> int:
    if not transactions:
        return 0

    existing_hashes_result = await db.scalars(
        select(RawTransaction.dedup_hash).where(
            RawTransaction.period_id == document.period_id,
            RawTransaction.dedup_hash.is_not(None),
        )
    )
    existing_hashes: set[str] = {h for h in existing_hashes_result.all() if h}

    for txn in transactions:
        dedup = _dedup_hash(document.period_id, txn.txn_date, txn.description, txn.amount)
        is_dup = dedup in existing_hashes
        existing_hashes.add(dedup)
        db.add(
            RawTransaction(
                document_id=document.document_id,
                period_id=document.period_id,
                txn_date=txn.txn_date,
                description=txn.description,
                amount=txn.amount,
                suggested_account_code=txn.suggested_account_code,
                classifier_confidence=txn.classifier_confidence,
                is_flagged=txn.is_flagged,
                is_duplicate=is_dup,
                dedup_hash=dedup,
                status="staged",
            )
        )
    await db.flush()
    return len(transactions)
