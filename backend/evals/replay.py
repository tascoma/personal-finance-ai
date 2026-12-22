"""The month replay: a past month through the real `close.ingest`, scored on the rows it would post.

Each month gets its own copy of the local database, rewound to the day its documents were
uploaded: that month's rows and entries and every later period are gone, and its documents are
pending again, with no type or source account. Then production's ingest runs on the original
files: routing, extraction, transfer matching and classification. The database itself is only
read, and the copies are dropped at the end.

This is the check for structural changes (adding, deleting, merging or splitting an agent):
run it on `main` and on the branch, and compare. An agent's own eval is enough for a change
inside that agent.
"""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

from pydantic_ai.messages import ModelResponse
from pydantic_ai.models.wrapper import WrapperModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.agents.models import get_model
from app.databases.session import async_database_url
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.reconciliation import Reconciliation
from app.models.stated_balance import StatedBalance
from app.services import classify, parse, scrub, statement_mapper
from app.workflows import close
from evals import models as catalog
from evals.build import original_path
from evals.extractors import ExtractorKey, ExtractorRun, Row, compare, posted_row
from evals.router import NOT_ROUTED

logger = logging.getLogger(__name__)

HELD_OUT_MONTHS = 3
MONTHS_AT_ONCE = 3
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


# ── the database copy ─────────────────────────────────────────────────────────


@asynccontextmanager
async def database_copy(url: str, name: str) -> AsyncIterator[str]:
    """A copy of a local database, dropped on exit. Yields its URL.

    CREATE DATABASE refuses a name that exists, so only a copy made here is ever dropped.
    """
    source = make_url(url)
    if source.host not in LOCAL_HOSTS:
        raise SystemExit(f"The replay only copies a local database, not one on {source.host}.")
    admin = create_async_engine(
        async_database_url(source.set(database="postgres").render_as_string(hide_password=False)),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
    )
    try:
        async with admin.connect() as conn:
            try:
                await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{source.database}"'))
            except Exception as exc:
                if "being accessed by other users" in str(exc):
                    raise SystemExit(
                        f"Can't copy {source.database} while it's in use. Stop the dev server and try again."
                    ) from exc
                raise
        try:
            yield source.set(database=name).render_as_string(hide_password=False)
        finally:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        await admin.dispose()


@dataclass
class Month:
    """A rewound month: what to ingest, and what was posted from it."""

    period_id: Any
    start: date
    files: dict[Any, Path]  # document id -> original file
    types: dict[Any, str]  # document id -> the type it ended up with
    expected: dict[str, list[Row]]  # document type -> posted rows
    left_out: list[str]


async def rewind(db: AsyncSession, start: date, folder: Path) -> Month:
    """Take the database back to when this month's documents had just been uploaded.

    Deletes the month's rows and everything later. Only ever call it on a copy.
    """
    period = await db.scalar(select(Period).where(Period.period_start == start))
    if period is None or period.status != "closed":
        raise SystemExit(f"{start:%Y-%m} isn't a closed period.")
    ctx = await parse.load_context(db)
    month = Month(period.period_id, start, {}, {}, {}, [])
    docs = (
        await db.scalars(
            select(Document)
            .where(Document.period_id == period.period_id, Document.document_type.not_in(NOT_ROUTED))
            .order_by(Document.created_at)
        )
    ).all()
    for doc in docs:
        path = original_path(folder, start, doc.file_name)
        if path is None:
            month.left_out.append(f"{start:%Y-%m} {doc.document_type} (no file)")
            continue
        month.files[doc.document_id] = path
        month.types[doc.document_id] = doc.document_type
        posted = await db.scalars(
            select(RawTransaction).where(
                RawTransaction.document_id == doc.document_id, RawTransaction.status == "posted"
            )
        )
        rows = month.expected.setdefault(doc.document_type, [])
        for t in posted:
            is_stub = doc.document_type == "paystub"
            rows.append(posted_row(t, ctx) if is_stub else (t.txn_date, t.amount, t.suggested_account_code))

    gone = select(Period.period_id).where(Period.period_start >= start)
    entries = select(JournalEntry.entry_id).where(JournalEntry.period_id.in_(gone))
    await db.execute(delete(RawTransaction).where(RawTransaction.period_id.in_(gone)))
    await db.execute(delete(JournalLine).where(JournalLine.entry_id.in_(entries)))
    for table in (JournalEntry, Reconciliation, StatedBalance):
        await db.execute(delete(table).where(table.period_id.in_(gone)))
    await db.execute(
        delete(Document).where(Document.period_id.in_(gone), Document.document_id.not_in(month.files))
    )
    await db.execute(delete(Period).where(Period.period_start > start))
    period.status = "open"
    for doc in docs:
        if doc.document_id in month.files:
            doc.document_type, doc.source_account_code = "unknown", None
            doc.parse_status, doc.parsed_at = "pending", None
            doc.llm_model, doc.statement_balance = None, None
    await db.commit()
    db.expire_all()
    return month


# ── the run ───────────────────────────────────────────────────────────────────


@dataclass
class ReplayCounts:
    months: int = 0
    docs: int = 0
    docs_stuck: int = 0  # failed, or with no source account
    rows: int = 0
    right: int = 0
    wrong_account: int = 0
    silent: int = 0  # of those, not flagged: they'd post unless you spot them
    wrong_amount: int = 0
    missed: int = 0
    extra: int = 0
    flagged: int = 0
    matched: int = 0  # bank rows matched to another document, so never posted

    def __add__(self, other: "ReplayCounts") -> "ReplayCounts":
        return ReplayCounts(**{f.name: getattr(self, f.name) + getattr(other, f.name) for f in fields(self)})


@dataclass
class ReplayResult:
    start: date
    by_type: dict[str, ReplayCounts] = field(default_factory=dict)
    misses: list[dict] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def total(self) -> ReplayCounts:
        return sum(self.by_type.values(), ReplayCounts(months=1))


async def ingest(db: AsyncSession, month: Month) -> None:
    period = await db.get(Period, month.period_id)
    assert period is not None
    async for _ in close.ingest(db, period):
        pass


async def score(db: AsyncSession, month: Month) -> ReplayResult:
    """The rows ingest would post, against the rows that were posted, per document type."""
    ctx = await parse.load_context(db)
    db.expire_all()
    docs = (await db.scalars(select(Document).where(Document.document_id.in_(month.files)))).all()
    txns = (
        await db.scalars(select(RawTransaction).where(RawTransaction.document_id.in_(month.files)))
    ).all()
    result = ReplayResult(month.start)
    for doc_type, expected in month.expected.items():
        mine = [t for t in txns if month.types[t.document_id] == doc_type]
        to_post = [t for t in mine if not t.is_copy]

        def row(t: RawTransaction) -> Row:
            return (t.txn_date, t.amount, t.suggested_account_code)

        d = compare(ExtractorRun(rows=[row(t) for t in to_post]), ExtractorKey(expected))
        unflagged = Counter(row(t) for t in to_post if not t.is_flagged)
        type_docs = [x for x in docs if month.types[x.document_id] == doc_type]
        result.by_type[doc_type] = ReplayCounts(
            docs=len(type_docs),
            docs_stuck=sum(x.parse_status != "complete" for x in type_docs),
            rows=len(expected),
            right=len(d.right),
            wrong_account=len(d.wrong_label),
            silent=sum(unflagged[got] > 0 for _, got in d.wrong_label),
            wrong_amount=len(d.wrong_amount),
            missed=len(d.missed),
            extra=len(d.invented),
            flagged=sum(t.is_flagged for t in to_post),
            matched=sum(t.matched_txn_id is not None for t in mine),
        )
        # For the misses file only, scrubbed. A row that was never extracted has none.
        text_of = {
            (t.txn_date, t.amount): scrub.for_llm(
                t.description, "description", keep_terms=ctx.keep_terms, redact_terms=ctx.redact_terms
            )[0]
            for t in mine
        }
        found: list[tuple[str, Row | None, Row | None]] = [
            *(("wrong account", w, g) for w, g in d.wrong_label),
            *(("wrong amount", w, g) for w, g in d.wrong_amount),
            *(("missed", w, None) for w in d.missed),
            *(("extra", None, g) for g in d.invented),
        ]
        for problem, want, got in found:
            when, amount, _ = got or want  # type: ignore[misc]
            result.misses.append({
                "month": f"{month.start:%Y-%m}", "document": doc_type, "problem": problem,
                "date": when.isoformat(), "amount": str(amount),
                "description": text_of.get((when, amount)),
                "expected": want and want[2], "got": got and got[2],
                "flagged": got is not None and not unflagged[got],
            })
    return result


class _Metered(WrapperModel):
    """Adds up the tokens each model uses."""

    def __init__(self, name: str, tally: Counter[tuple[str, str]]) -> None:
        super().__init__(get_model(name))
        self._name, self._tally = name, tally

    async def request(self, *args: Any, **kwargs: Any) -> ModelResponse:
        response = await super().request(*args, **kwargs)
        self._tally[self._name, "in"] += response.usage.input_tokens
        self._tally[self._name, "out"] += response.usage.output_tokens
        return response


def spent(tally: Counter[tuple[str, str]]) -> Decimal | None:
    """The run's cost at the catalog's prices. None if a model isn't in the catalog."""
    costs = [catalog.cost(m, tally[m, "in"], tally[m, "out"]) for m in {m for m, _ in tally}]
    return None if None in costs else sum((c for c in costs if c is not None), Decimal("0"))


async def latest_months(url: str, n: int = HELD_OUT_MONTHS) -> list[date]:
    """The latest closed periods with documents to replay, oldest first."""
    engine = create_async_engine(async_database_url(url), poolclass=NullPool)
    try:
        async with AsyncSession(engine) as db:
            starts = await db.scalars(
                select(Period.period_start)
                .join(Document, Document.period_id == Period.period_id)
                .where(Period.status == "closed", Document.document_type.not_in(NOT_ROUTED))
                .group_by(Period.period_start)
                .having(func.count() > 0)
                .order_by(Period.period_start.desc())
                .limit(n)
            )
            return sorted(starts)
    finally:
        await engine.dispose()


async def replay(
    url: str, folder: Path, months: Sequence[date]
) -> tuple[list[ReplayResult], Decimal | None, list[str]]:
    """Replay the months, a few at once. Returns their results, the cost and what was left out."""
    tally: Counter[tuple[str, str]] = Counter()
    files: dict[Any, Path] = {}
    left_out: list[str] = []
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    copying = asyncio.Lock()  # Postgres copies a database only while nothing else is connected to it
    slots = asyncio.Semaphore(MONTHS_AT_ONCE)

    async def read_original(document: Document) -> bytes:
        return files[document.document_id].read_bytes()

    async def one(start: date) -> ReplayResult:
        async with slots:
            copy = database_copy(url, f"finance_replay_{stamp}_{start:%Y%m}")
            async with copying:
                copy_url = await copy.__aenter__()
            engine = create_async_engine(async_database_url(copy_url), poolclass=NullPool)
            started = time.perf_counter()
            try:
                async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                    month = await rewind(db, start, folder)
                    files.update(month.files)
                    left_out.extend(month.left_out)
                    await ingest(db, month)
                    result = await score(db, month)
                result.seconds = time.perf_counter() - started
                return result
            finally:
                await engine.dispose()
                await copy.__aexit__(None, None, None)

    def metered(name: str) -> _Metered:
        return _Metered(name, tally)

    with (
        mock.patch.object(close, "read_file", read_original),
        mock.patch.object(close, "get_model", metered),
        mock.patch.object(parse, "get_model", metered),
        mock.patch.object(classify, "get_model", metered),
        mock.patch.object(statement_mapper, "get_model", metered),
    ):
        # Every copy is dropped before a failure is raised.
        done = await asyncio.gather(*(one(m) for m in months), return_exceptions=True)
    for r in done:
        if isinstance(r, BaseException):
            raise r
    return [r for r in done if isinstance(r, ReplayResult)], spent(tally), left_out
