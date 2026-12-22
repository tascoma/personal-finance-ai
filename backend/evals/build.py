"""Classifier cases from the local database: one case per period, built fresh on every run.

Cases hold your transactions, so they are never written to disk. Each case sees the database as it
was when that month was classified: history only from periods that started earlier, and today's
chart of accounts. Rows that history matches in code never reach the model, as in production.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from pydantic_evals import Case
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.classifier import TxnInput
from app.models.account import Account
from app.models.document import Document
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import classify, mask, scrub
from app.services import history as history_service
from app.services import term as term_service
from app.services.history import History
from app.services.scrub import PrivateTerm

# The documents whose rows the classifier sees. Paystub and mortgage rows are mapped in code.
CLASSIFIED_TYPES = ("bank_statement", "credit_card")


def original_path(folder: Path, month: date, file_name: str) -> Path | None:
    """`<folder>/<MM>_<Month>/<file name>`, or None if there's no such file."""
    month_dir = next(iter(sorted(folder.glob(f"{month.month:02d}_*"))), None)
    path = month_dir / file_name if month_dir else None
    return path if path and path.is_file() else None


@dataclass
class ClassifierInputs:
    period_start: date
    coa_table: str
    history: History
    rows: list[TxnInput]  # sent to the model
    matched: dict[str, int]  # id -> account, matched from history in code
    valid_codes: set[int] = field(default_factory=set)  # active accounts, as in production
    keep_terms: Sequence[str] = ()
    redact_terms: Sequence[PrivateTerm] = ()
    aliases: mask.Aliases = ()  # as in production; `--no-aliases` clears them
    # id -> scrubbed description, for the misses file. Never the raw text.
    descriptions: dict[str, str] = field(default_factory=dict)


@dataclass
class AnswerKey:
    expected: dict[str, int]  # id -> the account the row was posted to


# The answer key is the case's metadata, not its expected output: the task returns a run with
# cost and usage, which an account map can't be compared to directly.
ClassifierCase = Case[ClassifierInputs, Any, AnswerKey]


async def classifier_cases(
    db: AsyncSession, months: Sequence[date] | None = None
) -> tuple[list[ClassifierCase], int]:
    """One case per period with posted statement rows, oldest first, and the number of rows
    left out because their posted account is no longer active (no model can pick it)."""
    accounts = (
        await db.scalars(
            select(Account).where(Account.is_active.is_(True)).order_by(Account.account_code)
        )
    ).all()
    by_code = {a.account_code: a for a in accounts}
    coa_table = classify.build_coa_table(accounts)
    keep_terms = [a.account_name for a in accounts if a.account_name]
    redact_terms = await term_service.load(db)
    aliases = await term_service.load_aliases(db)

    rows = (
        await db.execute(
            select(RawTransaction, Document.source_account_code, Period)
            .join(Document, Document.document_id == RawTransaction.document_id)
            .join(Period, Period.period_id == RawTransaction.period_id)
            .where(
                RawTransaction.status == "posted",
                RawTransaction.is_duplicate.is_(False),
                RawTransaction.suggested_account_code.is_not(None),
                Document.document_type.in_(CLASSIFIED_TYPES),
            )
            .order_by(Period.period_start, RawTransaction.txn_date, RawTransaction.raw_txn_id)
        )
    ).all()

    by_period: dict[date, list[tuple[RawTransaction, int | None, Period]]] = {}
    inactive = 0
    for txn, source_code, period in rows:
        if months and period.period_start not in months:
            continue
        if txn.suggested_account_code not in by_code:
            inactive += 1
            continue
        by_period.setdefault(period.period_start, []).append((txn, source_code, period))

    cases: list[ClassifierCase] = []
    for start, period_rows in by_period.items():
        period = period_rows[0][2]
        history = await history_service.load(
            db, period.period_id, keep_terms, redact_terms, before=start, aliases=aliases
        )
        inputs = ClassifierInputs(
            period_start=start,
            coa_table=coa_table,
            history=history,
            rows=[],
            matched={},
            valid_codes=set(by_code),
            keep_terms=keep_terms,
            redact_terms=redact_terms,
            aliases=aliases,
        )
        expected: dict[str, int] = {}
        for txn, source_code, _ in period_rows:
            txn_id = txn.raw_txn_id.hex[:8]
            expected[txn_id] = txn.suggested_account_code
            inputs.descriptions[txn_id] = scrub.for_llm(
                txn.description, "description", keep_terms=keep_terms, redact_terms=redact_terms
            )[0]
            code = history.single_account(txn.description)
            if code is not None:
                inputs.matched[txn_id] = code
                continue
            source = by_code.get(source_code) if source_code else None
            inputs.rows.append(
                TxnInput(
                    id=txn_id,
                    description=txn.description,
                    amount=txn.amount,
                    source_account_name=source.account_name if source else "Unknown",
                    source_account_type=source.account_type if source else "Asset",
                )
            )
        cases.append(
            Case(name=start.strftime("%Y-%m"), inputs=inputs, metadata=AnswerKey(expected))
        )
    return cases, inactive
