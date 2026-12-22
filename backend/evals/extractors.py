"""The extractor evals: paystub, mortgage and schema mapper, one case per document.

Each document is read from the originals folder and prepared (scrubbed, masked) exactly as a
parse does, and nothing is written to disk or to the database. Paystubs and mortgage statements
then go through `parse.extract` itself, and the answer key is the rows posted from them.

The schema mapper only runs on an export whose header no alias list knows, which none of the
originals has. So its eval asks it about the ones the alias lists do know, and the answer key
is the rows they decode to.

A row is right when its date, amount and account (for an export: description) all match. An
account is what today's `paystub_mapping` gives the posted label, so a mapping changed since
the row was posted isn't counted against the model.
"""

import logging
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.messages import ModelResponse
from pydantic_evals import Case
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models import MORTGAGE_MODEL, PAYSTUB_MODEL, SCHEMA_MAPPER_MODEL, get_model
from app.agents.mortgage import mortgage_agent
from app.agents.paystub import paystub_agent
from app.agents.schema_mapper import schema_mapper_agent
from app.agents.statement import ExtractedTxn
from app.models.document import Document
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import parse as parse_service
from app.services import scrub, statement_mapper
from app.services.file_readers import Decoded, ParseError, decode
from app.services.parse import Job, ParseContext
from evals.build import original_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Extractor:
    agent: Agent[Any, Any]
    model: str  # what production runs
    document_types: tuple[str, ...]


EXTRACTORS = {
    "paystub": Extractor(paystub_agent, PAYSTUB_MODEL, ("paystub",)),
    "mortgage": Extractor(mortgage_agent, MORTGAGE_MODEL, ("mortgage_statement",)),
    "schema_mapper": Extractor(
        schema_mapper_agent, SCHEMA_MAPPER_MODEL, ("bank_statement", "credit_card")
    ),
}

# (date, amount, what): the row's account code, or an export row's description.
Row = tuple[date, Decimal, int | str | None]


@dataclass
class ExtractorInputs:
    extractor: str  # a key of EXTRACTORS
    job: Job
    ctx: ParseContext


@dataclass
class ExtractorKey:
    expected: list[Row]


@dataclass
class ExtractorRun:
    rows: list[Row] = field(default_factory=list)
    unbalanced: bool = False  # a paystub that doesn't add up to its net pay
    failed: int = 0
    requests: int = 0  # more than one means the model was sent back to try again
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0


ExtractorCase = Case[ExtractorInputs, Any, ExtractorKey]


def _table(decoded: Decoded) -> tuple[list[str], list[list[Any]]]:
    if decoded.csv_rows is not None:
        return statement_mapper.csv_headers_and_rows(decoded.csv_rows)
    return statement_mapper.xlsx_headers_and_rows(decoded.xlsx_rows or [])


def _decode_known(decoded: Decoded) -> list[ExtractedTxn]:
    """The export's rows by the alias lists alone. ParseError if they don't know its header."""
    if decoded.csv_rows is not None:
        return statement_mapper.csv_to_transactions(decoded.csv_rows)
    return statement_mapper.xlsx_to_transactions(decoded.xlsx_rows or [])


def _posted_row(txn: RawTransaction, ctx: ParseContext) -> Row:
    account = parse_service.match_paystub_line(
        ctx.paystub_rules, txn.description, is_earning=txn.amount > 0
    )
    return (txn.txn_date, txn.amount, account or txn.suggested_account_code)


async def extractor_cases(
    db: AsyncSession, extractor: str, folder: Path, months: Sequence[date] | None = None
) -> tuple[list[ExtractorCase], list[str]]:
    """Cases for closed periods, oldest first, and the documents left out, with why.

    `prepare` can add private terms to the session. The caller must not commit it.
    """
    ctx = await parse_service.load_context(db)
    docs = (
        await db.execute(
            select(Document, Period.period_start)
            .join(Period, Period.period_id == Document.period_id)
            .where(
                Period.status == "closed",
                Document.document_type.in_(EXTRACTORS[extractor].document_types),
            )
            .order_by(Period.period_start, Document.created_at)
        )
    ).all()

    cases: list[ExtractorCase] = []
    left_out: list[str] = []
    names: Counter[str] = Counter()
    for doc, start in docs:
        if months and start not in months:
            continue
        name = f"{start:%Y-%m} {doc.document_type}"
        names[name] += 1
        if names[name] > 1:
            name += f" {names[name]}"
        path = original_path(folder, start, doc.file_name)
        if path is None:
            left_out.append(f"{name} (no file)")
            continue
        decoded = decode(path.read_bytes(), doc.file_name)
        if extractor == "schema_mapper":
            if decoded.pdf_text is not None:
                left_out.append(f"{name} (a PDF)")
                continue
            try:
                txns = _decode_known(decoded)
            except ParseError:
                left_out.append(f"{name} (no known layout to check against)")
                continue
            expected: list[Row] = [(t.txn_date, t.amount, t.description) for t in txns]
        else:
            posted = await db.scalars(
                select(RawTransaction).where(
                    RawTransaction.document_id == doc.document_id, RawTransaction.status == "posted"
                )
            )
            expected = [_posted_row(t, ctx) for t in posted]
            if not expected:
                left_out.append(f"{name} (nothing posted)")
                continue
        job = await parse_service.prepare(db, doc, decoded, ctx)
        cases.append(
            Case(
                name=name,
                inputs=ExtractorInputs(extractor, job, ctx),
                metadata=ExtractorKey(expected),
            )
        )
    return cases, left_out


async def extract_document(inputs: ExtractorInputs, model_name: str) -> ExtractorRun:
    """Production's extraction, on `model_name`. A failure is counted, not raised."""
    run = ExtractorRun()
    job, ctx = inputs.job, inputs.ctx
    agent = EXTRACTORS[inputs.extractor].agent
    started = time.perf_counter()
    # `override` replaces the model that `parse.extract` passes in.
    with agent.override(model=get_model(model_name)), capture_run_messages() as messages:
        try:
            if inputs.extractor == "schema_mapper":
                txns = await statement_mapper.map_with_agent(
                    *_table(job.decoded), ctx.redact_terms, ctx.aliases
                )
                run.rows = [(t.txn_date, t.amount, t.description) for t in txns]
            else:
                rows = (await parse_service.extract(job, ctx)).rows
                run.rows = [(r.txn_date, r.amount, r.suggested_account_code) for r in rows]
                # A line with an account is flagged only when its paystub doesn't balance.
                run.unbalanced = any(r.is_flagged and r.suggested_account_code for r in rows)
        except Exception:
            logger.exception("%s failed (%s)", inputs.extractor, model_name)
            run.failed = 1
    replies = [m for m in messages if isinstance(m, ModelResponse)]
    run.requests = len(replies)
    run.input_tokens = sum(m.usage.input_tokens for m in replies)
    run.output_tokens = sum(m.usage.output_tokens for m in replies)
    run.seconds = time.perf_counter() - started
    return run


@dataclass
class Diff:
    """One document's rows against its key. Pairs are (expected, got)."""

    right: list[Row] = field(default_factory=list)
    wrong_label: list[tuple[Row, Row]] = field(default_factory=list)  # account or description
    wrong_amount: list[tuple[Row, Row]] = field(default_factory=list)
    missed: list[Row] = field(default_factory=list)
    invented: list[Row] = field(default_factory=list)


def compare(run: ExtractorRun, key: ExtractorKey) -> Diff:
    """Pair off each expected row once: exact matches first, then on date and amount, then on
    date and account. A row under the wrong date is one missed and one invented."""
    diff = Diff()
    want, got = Counter(key.expected), Counter(run.rows)
    diff.right = list((want & got).elements())
    left_want, left_got = list((want - got).elements()), list((got - want).elements())
    for same, pairs in (
        (lambda w, g: w[:2] == g[:2], diff.wrong_label),
        (lambda w, g: (w[0], w[2]) == (g[0], g[2]), diff.wrong_amount),
    ):
        for w in list(left_want):
            g = next((g for g in left_got if same(w, g)), None)
            if g is not None:
                pairs.append((w, g))
                left_want.remove(w)
                left_got.remove(g)
    diff.missed, diff.invented = left_want, left_got
    return diff


@dataclass
class ExtractorCounts:
    docs: int = 0
    docs_right: int = 0  # every row right, and nothing invented
    rows: int = 0
    right: int = 0
    wrong_label: int = 0
    wrong_amount: int = 0
    missed: int = 0
    invented: int = 0
    unbalanced: int = 0
    retried: int = 0

    def __add__(self, other: "ExtractorCounts") -> "ExtractorCounts":
        return ExtractorCounts(
            **{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)}
        )

    @property
    def broken(self) -> int:
        """What rules a model out: a wrong row set costs more review than a wrong account."""
        return self.missed + self.invented + self.wrong_amount + self.unbalanced

    def rates(self) -> dict[str, float]:
        return {
            "rows": self.right / self.rows if self.rows else 0.0,
            "docs": self.docs_right / self.docs if self.docs else 0.0,
        }


def score(run: ExtractorRun, key: ExtractorKey) -> ExtractorCounts:
    d = compare(run, key)
    return ExtractorCounts(
        docs=1,
        docs_right=len(d.right) == len(key.expected) == len(run.rows),
        rows=len(key.expected),
        right=len(d.right),
        wrong_label=len(d.wrong_label),
        wrong_amount=len(d.wrong_amount),
        missed=len(d.missed),
        invented=len(d.invented),
        unbalanced=int(run.unbalanced),
        retried=int(run.requests > 1),
    )


def misses(inputs: ExtractorInputs, run: ExtractorRun, key: ExtractorKey) -> list[dict]:
    """Every row that isn't right, for the misses file. Descriptions are scrubbed."""

    def show(row: Row | None) -> list | None:
        if row is None:
            return None
        when, amount, what = row
        if isinstance(what, str):
            what = scrub.for_llm(
                what,
                "description",
                keep_terms=inputs.ctx.keep_terms,
                redact_terms=inputs.ctx.redact_terms,
            )[0]
        return [when.isoformat(), str(amount), what]

    d = compare(run, key)
    found: list[tuple[str, Row | None, Row | None]] = [
        *(("wrong label", w, g) for w, g in d.wrong_label),
        *(("wrong amount", w, g) for w, g in d.wrong_amount),
        *(("missed", w, None) for w in d.missed),
        *(("invented", None, g) for g in d.invented),
    ]
    month = f"{inputs.job.period_end:%Y-%m}"
    return [
        {"month": month, "problem": p, "expected": show(w), "got": show(g)} for p, w, g in found
    ]
