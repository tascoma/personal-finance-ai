"""The close workflow: takes a month from uploaded documents to closed.

Everything specific to the close lives here; services hold only logic other code
also uses. The workflow owns the order of steps, their guards and the commits.

`get_state` works out from the data which step a month is on and what is in the
way, so nothing about the close's progress is stored. Each step is one function:

  ingest     route pending documents with the router agent, parse each, classify once
  review     no function: the user edits through the transaction endpoints
  post       post approved transactions to the journal
  balances   save stated balances (`save_balances`)
  reconcile  run reconciliation; investment gaps are proposed as market adjustments,
             posted only once the user approves them (`post_market_adjustments`)
  close      closing entries, equity rollup and `closed`, in one transaction (`finish`)

Ingest commits per document, so one bad file doesn't undo the others; every other
step is one transaction that either finishes or changes nothing.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from fastapi import BackgroundTasks
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models import MODEL_CONCURRENCY, ROUTER_MODEL, AgentError, get_model
from app.agents.reconciliation import ReconciliationAnalysis
from app.agents.router import AccountChoice, DocumentDigest, DocumentPlan, RoutingPlan, router_agent
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.reconciliation import Reconciliation
from app.models.stated_balance import StatedBalance
from app.schemas.api_responses import StatedBalanceItem
from app.schemas.close import (
    CloseState,
    CloseStep,
    MarketAdjustment,
    MarketReview,
    StepKey,
    SuggestedBalance,
)
from app.schemas.period import PeriodRead
from app.services import apns as apns_service
from app.services import classify as classify_service
from app.services import document as document_service
from app.services import journal as journal_service
from app.services import mask, scrub
from app.services import parse as parse_service
from app.services import period as period_service
from app.services import reconciliation as recon_service
from app.services import stated_balance as stated_balance_service
from app.services import transaction as transaction_service
from app.services.document import mark_parse_failed, read_file
from app.services.file_readers import Decoded, ParseError, decode
from app.services.scrub import PrivateTerm, redact_columns

logger = logging.getLogger(__name__)


class CloseError(Exception):
    """A step refused: an earlier step isn't done, or the request doesn't fit the data."""


# Only these types carry transactions for the classifier to categorize.
CLASSIFIED_TYPES = frozenset({"bank_statement", "credit_card"})

PDF_PEEK_CHARS = 2500
TABULAR_PEEK_ROWS = 15


async def _read(document: Document) -> Decoded | ParseError:
    """Download and decode a file once: the router's peek and the parse both use the result.

    A file that can't be read comes back as its ParseError, for the peek to quote
    and the parse to fail with.
    """
    try:
        return decode(await read_file(document), document.file_name)
    except ParseError as exc:
        logger.warning(
            "Could not read document %s (%s): %s", document.document_id, document.file_name, exc
        )
        return exc
    except Exception as exc:
        logger.exception("Unexpected error reading document %s (%s)", document.document_id, document.file_name)
        return ParseError(f"error reading file: {exc}")


def _peek(decoded: Decoded) -> str:
    """The start of a decoded file, with identifier columns masked by header name.

    Masking by header happens before the peek is even rendered: the pattern rules
    that run later need 9+ digits to fire, so a 7- or 8-digit account number would
    otherwise reach the prompt in full.
    """
    if decoded.pdf_text is not None:
        return decoded.pdf_text[:PDF_PEEK_CHARS]
    if decoded.csv_rows is not None:
        rows = decoded.csv_rows
        headers = list(rows[0].keys())
        cells, _ = redact_columns(headers, [[r.get(h) for h in headers] for r in rows[:TABULAR_PEEK_ROWS]])
        return "\n".join(
            ", ".join(f"{h}={v}" for h, v in zip(headers, row, strict=False)) for row in cells
        )
    rows_x = decoded.xlsx_rows or [[]]
    headers_x = [str(c) if c is not None else "" for c in rows_x[0]]
    cells_x, _ = redact_columns(headers_x, rows_x[1:TABULAR_PEEK_ROWS])
    return "\n".join([" | ".join(headers_x)] + [" | ".join(row) for row in cells_x])


def _build_digest(
    document: Document,
    decoded: Decoded | ParseError,
    keep_terms: Sequence[str] = (),
    redact_terms: Sequence[PrivateTerm] = (),
) -> DocumentDigest:
    """A small, redacted peek at the file for the router's routing decision.

    The peek is the highest-PII payload in the pipeline — the top of a statement
    is exactly where the account holder's name, mailing address, and full account
    number sit — so it is redacted before it leaves. `keep_terms` protects the
    institution and product names the router matches on.
    """
    if isinstance(decoded, ParseError):
        peek = f"(could not read file: {decoded})"
    else:
        peek = _peek(decoded)
        if not peek.strip():
            logger.warning(
                "Digest peek for document %s (%s) is empty — router will only see the filename",
                document.document_id,
                document.file_name,
            )

    # Scrub after the peek is already sliced so the regex work stays bounded
    # by PDF_PEEK_CHARS rather than running over the whole document.
    # The read-failure path is scrubbed too: a ParseError message quotes the
    # file name, and an upload called "Jane Doe Statement 1234567890.pdf"
    # would otherwise reach the prompt twice over.
    peek, report = scrub.for_llm(peek, "document", keep_terms=keep_terms, redact_terms=redact_terms)
    # A filename like "Jane Doe Statement.pdf" leaks through the digest too,
    # while "Credit Card - 6120_04-01-2026.csv" keeps its useful last-4.
    file_name, _ = scrub.for_llm(
        document.file_name, "description", keep_terms=keep_terms, redact_terms=redact_terms
    )
    logger.info(
        "Built digest for document %s: %d chars, %s", document.document_id, len(peek), report.summary()
    )
    return DocumentDigest(
        document_id=document.document_id,
        file_name=file_name,
        file_extension=Path(document.file_name).suffix.lower(),
        content_peek=peek,
    )


async def _load_account_choices(db: AsyncSession) -> tuple[list[AccountChoice], dict[int, Account]]:
    result = await db.scalars(
        select(Account).where(Account.is_active.is_(True)).order_by(Account.account_code)
    )
    accounts = result.all()
    by_code = {a.account_code: a for a in accounts}
    choices = [
        AccountChoice(
            account_code=a.account_code,
            account_name=a.account_name,
            account_type=a.account_type,
            sub_category=a.sub_category,
        )
        for a in accounts
    ]
    return choices, by_code


def _format_accounts(accounts: list[AccountChoice]) -> str:
    if not accounts:
        return "(no accounts configured)"
    lines = []
    for a in accounts:
        sub = f" · {a.sub_category}" if a.sub_category else ""
        lines.append(f"  - {a.account_code}: {a.account_name} ({a.account_type}{sub})")
    return "\n".join(lines)


def _routing_prompt(digests: list[DocumentDigest], accounts: list[AccountChoice]) -> str:
    blocks = [
        "Chart of accounts (use these account_code values for resolved_source_account_code):\n"
        + _format_accounts(accounts)
    ]
    for d in digests:
        blocks.append(
            f"document_id: {d.document_id}\n"
            f"file_name: {d.file_name}\n"
            f"file_extension: {d.file_extension}\n"
            f"content_peek:\n{d.content_peek}"
        )
    return "\n\n---\n\n".join(blocks)


async def _record_parse_failure(db: AsyncSession, document_id: uuid.UUID) -> None:
    """Mark the document failed and commit. Its savepoint already undid the parse's rows."""
    try:
        await mark_parse_failed(db, document_id)
        await db.commit()
    except Exception:
        logger.exception("Could not mark document %s failed", document_id)
        await db.rollback()


async def _parse_one(
    db: AsyncSession,
    document_id: uuid.UUID,
    file_name: str,
    document_type: str,
    work: Awaitable[int],
) -> dict:
    """Run one document's parse writes and commit, or mark it failed. Returns the `parsed` event's fields.

    A savepoint per document: a failure undoes only this document's rows, and the
    other pending documents stay loaded in the session. A refused input's message
    goes in `error`, for the user; an unexpected failure is only logged.
    """
    try:
        async with db.begin_nested():
            txn_count = await work
        await db.commit()
        return {"status": "complete", "txn_count": txn_count}
    except ParseError as exc:
        logger.warning(
            "ParseError parsing document %s (%s) as %s: %s", document_id, file_name, document_type, exc
        )
        await _record_parse_failure(db, document_id)
        return {"status": "failed", "error": str(exc)}
    except Exception:
        logger.exception(
            "Unexpected error parsing document %s (%s) as %s", document_id, file_name, document_type
        )
        await _record_parse_failure(db, document_id)
        return {"status": "failed"}


async def _prepare(
    db: AsyncSession, doc: Document, file: Decoded | ParseError, ctx: parse_service.ParseContext
) -> parse_service.Job | dict:
    """`parse.prepare` in a savepoint. Returns the job, or the failed `parsed` event's fields."""
    try:
        if isinstance(file, ParseError):
            raise file
        async with db.begin_nested():
            return await parse_service.prepare(db, doc, file, ctx)
    except ParseError as exc:
        logger.warning("Document %s (%s) can't be parsed: %s", doc.document_id, doc.file_name, exc)
        await mark_parse_failed(db, doc.document_id)
        return {"status": "failed", "error": str(exc)}
    except Exception:
        logger.exception("Unexpected error preparing document %s (%s)", doc.document_id, doc.file_name)
        await mark_parse_failed(db, doc.document_id)
        return {"status": "failed"}


async def _save(
    db: AsyncSession, job: parse_service.Job, extraction: Awaitable[parse_service.Extraction]
) -> int:
    try:
        result = await extraction
    except ParseError:
        raise
    except Exception as exc:
        logger.error("Extraction failed for document %s", job.document_id, exc_info=True)
        raise ParseError(f"Unexpected parse failure: {exc}") from exc
    return await parse_service.save(db, job, result)


async def _classify(db: AsyncSession, period_id: uuid.UUID) -> int:
    """Classify the period's unclassified statement rows and commit. A failure is logged, not raised."""
    try:
        updated = await classify_service.classify_period(db, period_id)
        await db.commit()
    except Exception:
        logger.exception("Classifier failed for period %s — continuing", period_id)
        await db.rollback()
        return 0
    logger.info("Classifier updated %d transactions for period %s", updated, period_id)
    return updated


async def ingest(
    db: AsyncSession,
    period: Period,
    document_id: uuid.UUID | None = None,
) -> AsyncGenerator[dict, None]:
    """Parse the period's pending documents, yielding SSE-compatible progress dicts.

    With `document_id`, parse that one document again instead (see `reparse`).

    Events emitted (in order):
      {"event": "planning"}
      {"event": "planned", "doc_count": N}
      {"event": "parsing",  "file_name": str, "index": int, "total": int}  — once per doc
      {"event": "parsed",   "file_name": str, "index": int, "total": int,
                             "status": "complete"|"failed"|"needs_review",
                             "txn_count": int,   — only on complete
                             "error": str}       — only on a refused input
      {"event": "classifying"}   — only if classifier runs
      {"event": "complete", "parsed": int, "failed": int, "needs_review": int,
                             "classifier_ran": bool, "classifier_updated": int}
      {"event": "error",    "message": str}   — emitted before re-raising on fatal errors
    """
    if document_id is not None:
        async for event in _ingest_one(db, period, document_id):
            yield event
        return

    period_id = period.period_id
    docs_result = await db.scalars(
        select(Document).where(
            Document.period_id == period_id,
            Document.parse_status == "pending",
        )
    )
    pending: Sequence[Document] = docs_result.all()
    if not pending:
        yield {
            "event": "complete",
            "parsed": 0,
            "failed": 0,
            "needs_review": 0,
            "classifier_ran": False,
            "classifier_updated": 0,
        }
        return

    docs_by_id: dict[uuid.UUID, Document] = {d.document_id: d for d in pending}
    # Accounts load first: their names are the scrubber's keep_terms, so an
    # institution or product name is never redacted out of a digest peek.
    account_choices, accounts_by_code = await _load_account_choices(db)
    ctx = await parse_service.load_context(db)
    # Every file is downloaded and decoded once, here; the parse reuses it.
    files = dict(zip(docs_by_id, await asyncio.gather(*(_read(d) for d in pending)), strict=True))
    digests = [
        _build_digest(d, files[d.document_id], ctx.keep_terms, ctx.redact_terms) for d in pending
    ]

    logger.info(
        "Calling router for period %s with %d pending docs and %d active accounts",
        period_id,
        len(pending),
        len(account_choices),
    )
    if not account_choices:
        logger.warning(
            "No active accounts found — router cannot resolve any source_account_code for period %s",
            period_id,
        )

    yield {"event": "planning"}

    try:
        prompt = mask.for_llm(_routing_prompt(digests, account_choices), ctx.aliases)
        plan: RoutingPlan = mask.restore(
            (await router_agent.run(prompt, model=get_model(ROUTER_MODEL))).output, ctx.aliases
        )
    except Exception as exc:
        logger.exception("Router agent failed for period %s", period_id)
        yield {"event": "error", "message": "Orchestration agent failed"}
        raise AgentError("router failed") from exc

    logger.info(
        "Router planned %d steps for period %s (from %d pending docs)",
        len(plan.steps),
        period_id,
        len(pending),
    )
    for step in plan.steps:
        logger.info(
            "Plan for document %s: resolved_type=%s, resolved_source_account_code=%s, "
            "type_reason=%r, source_account_reason=%r",
            step.document_id,
            step.resolved_type,
            step.resolved_source_account_code,
            step.type_reason,
            step.source_account_reason,
        )

    yield {"event": "planned", "doc_count": len(plan.steps)}

    any_classifier_requested = False
    parsed = 0
    failed = 0
    needs_review = 0

    planned_ids = {step.document_id for step in plan.steps}
    missing = [d for d in pending if d.document_id not in planned_ids]
    for d in missing:
        logger.warning("Router skipped document %s — recording as failed", d.document_id)
        yield {"event": "parsed", "file_name": d.file_name, "status": "failed"}
        failed += 1

    # First, in order on the session: apply the router's decisions and prepare each
    # document. Preparing redacts what the model will read and learns new private
    # terms, so it stays sequential: a term found in one document is redacted from
    # the next before any model sees either.
    outcomes: list[tuple[Document, str, parse_service.Job | dict]] = []
    for step in plan.steps:
        doc = docs_by_id.get(step.document_id)
        if doc is None:
            logger.warning("Router returned unknown document_id %s — skipping", step.document_id)
            continue
        if not _apply_routing(doc, step, accounts_by_code) and step.resolved_type != "opening_balances":
            logger.warning(
                "Document %s (%s) needs review: orchestrator could not resolve a source account "
                "(resolved_type=%s, source_account_reason=%r)",
                doc.document_id,
                doc.file_name,
                step.resolved_type,
                step.source_account_reason,
            )
            outcomes.append((doc, step.resolved_type, {"status": "needs_review"}))
            continue
        if step.resolved_type in CLASSIFIED_TYPES:
            any_classifier_requested = True
        outcomes.append((doc, step.resolved_type, await _prepare(db, doc, files[doc.document_id], ctx)))
    await db.commit()

    # Then the model calls, concurrently and capped; they hold no session.
    limit = asyncio.Semaphore(MODEL_CONCURRENCY)

    async def extract(job: parse_service.Job) -> parse_service.Extraction:
        async with limit:
            return await parse_service.extract(job, ctx)

    tasks = {
        job.document_id: asyncio.create_task(extract(job))
        for _, _, job in outcomes
        if isinstance(job, parse_service.Job)
    }

    # Last, in order on the session again: save each document as its extraction lands.
    total_planned = len(outcomes)
    try:
        for i, (doc, document_type, outcome) in enumerate(outcomes):
            file_name = doc.file_name
            yield {"event": "parsing", "file_name": file_name, "index": i + 1, "total": total_planned}
            if isinstance(outcome, parse_service.Job):
                work = _save(db, outcome, tasks[outcome.document_id])
                outcome = await _parse_one(db, outcome.document_id, file_name, document_type, work)
            if outcome["status"] == "complete":
                parsed += 1
            elif outcome["status"] == "needs_review":
                needs_review += 1
            else:
                failed += 1
            yield {"event": "parsed", "file_name": file_name, "index": i + 1, "total": total_planned, **outcome}
    finally:
        # The client went away mid-stream: don't leave model calls running.
        for task in tasks.values():
            task.cancel()

    classifier_updated = 0
    if any_classifier_requested and parsed > 0:
        yield {"event": "classifying"}
        classifier_updated = await _classify(db, period_id)

    yield {
        "event": "complete",
        "parsed": parsed,
        "failed": failed,
        "needs_review": needs_review,
        "classifier_ran": any_classifier_requested and parsed > 0,
        "classifier_updated": classifier_updated,
    }


def _apply_routing(doc: Document, step: DocumentPlan, accounts_by_code: dict[int, Account]) -> bool:
    """Set the router's type and source account on the document. False if no account resolved."""
    if step.resolved_type != doc.document_type:
        logger.info(
            "Router reclassified document %s: %s → %s (reason: %s)",
            doc.document_id,
            doc.document_type,
            step.resolved_type,
            step.type_reason,
        )
        doc.document_type = step.resolved_type

    code = step.resolved_source_account_code
    if code is None:
        return False
    account = accounts_by_code.get(code)
    if account is None:
        logger.warning(
            "Router returned unknown account_code %s for document %s — treating as unresolved",
            code,
            doc.document_id,
        )
        return False
    if doc.source_account_code != account.account_code:
        logger.info(
            "Router set source_account_code=%s on document %s (reason: %s)",
            account.account_code,
            doc.document_id,
            step.source_account_reason,
        )
        doc.source_account_code = account.account_code
    return True


# ── one document ─────────────────────────────────────────────────────────────


async def reparse_target(db: AsyncSession, period: Period, document_id: uuid.UUID) -> Document:
    """The document to parse again, or CloseError: a reparse must never double-count."""
    doc = await document_service.get_in_period(db, period.period_id, document_id)
    if doc is None:
        raise CloseError("Document not found")
    if doc.document_type == "manual":
        raise CloseError("Manual entries aren't parsed")
    posted = await db.scalar(
        select(func.count()).select_from(RawTransaction).where(
            RawTransaction.document_id == document_id, RawTransaction.status == "posted"
        )
    )
    if posted:
        raise CloseError(f"{doc.file_name} has posted transactions; unpost it first")
    return doc


async def _ingest_one(
    db: AsyncSession, period: Period, document_id: uuid.UUID
) -> AsyncGenerator[dict, None]:
    """Parse one document again with its current type and source account, skipping the router."""
    doc = await reparse_target(db, period, document_id)
    # Read before parsing: a failed parse rolls back and expires the object.
    file_name, document_type = doc.file_name, doc.document_type
    yield {"event": "planned", "doc_count": 1}
    yield {"event": "parsing", "file_name": file_name, "index": 1, "total": 1}
    result = await _parse_one(
        db, document_id, file_name, document_type,
        parse_service.parse_document(db, document_id),
    )
    yield {"event": "parsed", "file_name": file_name, "index": 1, "total": 1, **result}

    complete = result["status"] == "complete"
    classifier_ran = complete and document_type in CLASSIFIED_TYPES
    classifier_updated = 0
    if classifier_ran:
        yield {"event": "classifying"}
        classifier_updated = await _classify(db, period.period_id)
    yield {
        "event": "complete",
        "parsed": int(complete),
        "failed": int(not complete),
        "needs_review": 0,
        "classifier_ran": classifier_ran,
        "classifier_updated": classifier_updated,
    }


async def reparse(db: AsyncSession, period: Period, document_id: uuid.UUID) -> Document:
    """`ingest(document_id=…)` without the stream. Returns the parsed document.

    Raises CloseError when the document can't be reparsed, and ParseError when the
    parse fails (the document is then marked failed and committed).
    """
    parsed: dict = {}
    async for event in _ingest_one(db, period, document_id):
        if event["event"] == "parsed":
            parsed = event
    if parsed["status"] != "complete":
        raise ParseError(parsed.get("error", "Document parsing failed"))
    doc = await db.get(Document, document_id)
    assert doc is not None
    await db.refresh(doc)
    return doc


# ── state ────────────────────────────────────────────────────────────────────

STEP_NAMES: dict[StepKey, str] = {
    "ingest": "Ingest",
    "review": "Review",
    "post": "Post",
    "balances": "Balances",
    "reconcile": "Reconcile",
    "close": "Close",
}


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def _step(key: StepKey, blocked_reason: str | None, done: bool) -> CloseStep:
    return CloseStep(key=key, done=done, blocked_reason=None if done else blocked_reason)


async def _ingest_step(db: AsyncSession, period: Period) -> CloseStep:
    statuses = list(
        await db.scalars(select(Document.parse_status).where(Document.period_id == period.period_id))
    )
    to_parse = sum(1 for s in statuses if s in ("pending", "in_progress"))
    failed = statuses.count("failed")
    # A month with no documents and no entries hasn't started: it opens here, not on
    # a later step, and can't be closed by mistake. Entries alone (a month kept by
    # hand) are enough to go on.
    started = bool(statuses) or await db.scalar(
        select(exists().where(JournalEntry.period_id == period.period_id))
    )
    if not started:
        reason = "Upload this month's statements"
    elif failed:
        reason = f"{_count(failed, 'document')} failed to parse: fix the type or account and reparse, or delete"
    else:
        reason = None
    return _step("ingest", reason, done=bool(started) and not to_parse and not failed)


async def _review_step(db: AsyncSession, period: Period) -> CloseStep:
    staged = (await transaction_service.count_by_status(db, period.period_id)).staged
    return _step("review", f"{_count(staged, 'transaction')} to review", done=staged == 0)


async def _post_step(db: AsyncSession, period: Period) -> CloseStep:
    postable, problems = await journal_service.posting_status(db, period.period_id)
    reason = None
    if problems:
        shown = "; ".join(problems[:3]) + ("; …" if len(problems) > 3 else "")
        reason = f"{_count(len(problems), 'entry', 'entries')} can't post: {shown}"
    return _step("post", reason, done=not postable and not problems)


async def _reconciled_accounts(db: AsyncSession) -> list:
    """The accounts reconciliation checks: active, non-memo Assets and Liabilities."""
    return [a for a in await stated_balance_service.list_balance_accounts(db) if not a.is_memo]


async def _balances_step(db: AsyncSession, period: Period) -> CloseStep:
    stated = {b.account_code for b in await stated_balance_service.list_balances(db, period.period_id)}
    missing = [a for a in await _reconciled_accounts(db) if a.account_code not in stated]
    reason = f"{_count(len(missing), 'account')} need{'s' if len(missing) == 1 else ''} a stated balance"
    return _step("balances", reason, done=not missing)


async def _reconcile_step(
    db: AsyncSession, period: Period, balances_done: bool
) -> tuple[CloseStep, MarketReview | None]:
    """The reconcile step, and the market adjustments waiting for approval, if any."""
    if not balances_done:
        return _step("reconcile", "Enter every stated balance first", done=False), None
    live = await recon_service.compute_account_balances(db, period)
    rows = list(
        await db.scalars(select(Reconciliation).where(Reconciliation.period_id == period.period_id))
    )
    if not rows:
        # No balance accounts at all means nothing to reconcile.
        return _step("reconcile", None, done=not live), None
    # Compare the last run with the data now: a run is only current if nothing it
    # checked has changed since, deletions included.
    current = {r.account_code for r in rows} == set(live) and all(
        r.computed_balance == live[r.account_code]["computed_balance"]
        and r.stated_balance == live[r.account_code]["stated_balance"]
        for r in rows
    )
    if not current:
        return _step("reconcile", None, done=False), None
    gaps = [r for r in rows if r.status != "reconciled"]
    market = [r for r in gaps if live[r.account_code]["is_investment"]]
    others = [f"{live[r.account_code]['account_name']} ({r.account_code})" for r in gaps if r not in market]
    parts = [f"Gaps on {', '.join(others)}"] if others else []
    if market:
        parts.append(f"{'review' if others else 'Review'} {_count(len(market), 'market adjustment')}")
    step = _step("reconcile", "; ".join(parts), done=not gaps)
    return step, await _market_review(db, period, market, others, live) if market else None


async def _market_review(
    db: AsyncSession, period: Period, market: list[Reconciliation], others: list[str], live: dict
) -> MarketReview:
    """Each investment gap as the month's whole market movement: the gap plus whatever
    market adjustment is already posted, which approving replaces."""
    posted = await recon_service.market_entries(db, period.period_id, [r.account_code for r in market])
    adjustments = []
    for r in market:
        already = sum((amount for _, amount in posted.get(r.account_code, [])), Decimal("0"))
        adjustments.append(MarketAdjustment(
            account_code=r.account_code,
            account_name=live[r.account_code]["account_name"],
            amount=r.gap + already,
            already_posted=already,
        ))
    return MarketReview(adjustments=adjustments, other_gaps=others)


async def _statement_balances(db: AsyncSession, period: Period) -> dict[int, SuggestedBalance]:
    """What this month's statements printed, by the account it's the balance of.

    A bank export's balance is its source account's; a mortgage statement's is the
    loan's. When two statements cover one account, the one parsed last wins.
    """
    docs = await db.scalars(
        select(Document)
        .where(
            Document.period_id == period.period_id,
            Document.parse_status == "complete",
            Document.statement_balance.is_not(None),
        )
        .order_by(Document.parsed_at)
    )
    found: dict[int, SuggestedBalance] = {}
    for doc in docs:
        code = (
            parse_service.MORTGAGE_LOAN_ACCOUNT
            if doc.document_type == "mortgage_statement"
            else doc.source_account_code
        )
        if code is not None:
            found[code] = SuggestedBalance(
                account_code=code, stated_balance=doc.statement_balance, source="statement"
            )
    return found


async def _suggested_balances(db: AsyncSession, period: Period) -> list[SuggestedBalance]:
    """A balance for each account with none stated yet: what a statement printed, or
    else last month's stated balance when the account had no activity this month.

    Carrying forward leaves out investment and retirement accounts, whose value moves
    with the market whether or not anything was posted, and memo accounts (a snapshot).
    """
    stated = {b.account_code for b in await stated_balance_service.list_balances(db, period.period_id)}
    unstated = [a for a in await _reconciled_accounts(db) if a.account_code not in stated]
    from_statements = await _statement_balances(db, period)
    suggestions = [from_statements[a.account_code] for a in unstated if a.account_code in from_statements]
    codes = [
        a.account_code
        for a in unstated
        if a.account_code not in from_statements
        and a.sub_category not in recon_service.INVESTMENT_SUBCATEGORIES
    ]
    if not codes:
        return suggestions
    last_month = (period.period_start - timedelta(days=1)).replace(day=1)
    previous = dict(
        (
            await db.execute(
                select(StatedBalance.account_code, StatedBalance.stated_balance)
                .join(Period, Period.period_id == StatedBalance.period_id)
                .where(Period.period_start == last_month, StatedBalance.account_code.in_(codes))
            )
        ).tuples().all()
    )
    active = set(
        await db.scalars(
            select(JournalLine.account_code)
            .join(JournalEntry, JournalEntry.entry_id == JournalLine.entry_id)
            .where(JournalEntry.period_id == period.period_id, JournalLine.account_code.in_(codes))
            .distinct()
        )
    )
    return suggestions + [
        SuggestedBalance(account_code=code, stated_balance=previous[code], source="carried_forward")
        for code in codes
        if code in previous and code not in active
    ]


async def get_state(db: AsyncSession, period: Period) -> CloseState:
    """Which step the month is on and what is in the way, worked out from its data."""
    closed = period.status == "closed"
    market_review = None
    if closed:
        steps = [_step(key, None, done=True) for key in STEP_NAMES]
    else:
        balances = await _balances_step(db, period)
        reconcile_step, market_review = await _reconcile_step(db, period, balances.done)
        steps = [
            await _ingest_step(db, period),
            await _review_step(db, period),
            await _post_step(db, period),
            balances,
            reconcile_step,
        ]
        first_open = next((s for s in steps if not s.done), None)
        steps.append(
            _step("close", first_open and f"Finish {STEP_NAMES[first_open.key].lower()} first", done=False)
        )
    return CloseState(
        period=PeriodRead.model_validate(period),
        current_step=next((s.key for s in steps if not s.done), "close"),
        steps=steps,
        suggested_balances=[] if closed else await _suggested_balances(db, period),
        market_review=market_review,
    )


# ── steps ────────────────────────────────────────────────────────────────────


async def post(db: AsyncSession, period: Period) -> None:
    """Post approved transactions. A row that can't post stays approved; `get_state` says why."""
    await journal_service.post_period(db, period.period_id)
    await db.commit()


async def recategorize(db: AsyncSession, period: Period, raw_txn_id: uuid.UUID, account_code: int) -> None:
    """Move a posted row to another account, from the Post step.

    The row's entry is unposted, the row gets the new account, and the entry's rows
    are posted again: all of them, or nothing changes. For a paystub that rebuilds
    the whole paycheck's entry, as the Post step would.
    """
    txn = await db.get(RawTransaction, raw_txn_id)
    if txn is None or txn.period_id != period.period_id:
        raise CloseError("Transaction not found")
    if txn.status != "posted" or txn.journal_entry_id is None:
        raise CloseError("Only a posted transaction can be changed here; change it in Review")
    if txn.suggested_account_code == account_code:
        return
    entry_id = txn.journal_entry_id
    rows = set(await db.scalars(select(RawTransaction.raw_txn_id).where(RawTransaction.journal_entry_id == entry_id)))
    try:
        await journal_service.delete_entry(db, entry_id, period.period_id)
        await transaction_service.update_account(db, period.period_id, raw_txn_id, account_code)
        await journal_service.post_period(db, period.period_id, only=rows)
        unposted = await db.scalar(
            select(func.count()).where(RawTransaction.raw_txn_id.in_(rows), RawTransaction.status != "posted")
        )
        if unposted:
            _, problems = await journal_service.posting_status(db, period.period_id, only=rows)
            raise CloseError(f"Can't post with that account: {'; '.join(problems) or 'the entry would not post'}")
    except (CloseError, transaction_service.TransactionError, journal_service.JournalError) as exc:
        await db.rollback()
        raise CloseError(str(exc)) from exc
    await db.commit()


async def save_balances(db: AsyncSession, period: Period, items: list[StatedBalanceItem]) -> None:
    try:
        await period_service.upsert_balances(db, period.period_id, items)
    except (period_service.PeriodError, stated_balance_service.BalanceError) as exc:
        raise CloseError(str(exc)) from exc
    await db.commit()


async def reconcile(
    db: AsyncSession,
    period: Period,
    background_tasks: BackgroundTasks | None = None,
    user_id: uuid.UUID | None = None,
) -> ReconciliationAnalysis | None:
    """Reconcile, and save the run.

    A gap on an investment or retirement account is most likely market movement, but
    nothing is posted for it here: `get_state` proposes it as a market adjustment and
    the user approves it (`post_market_adjustments`), after fixing any misplaced row
    that the gap might really be. When every account ties out, the user's devices are
    told the month can close; when other accounts have gaps, the reconciliation agent
    explains them. Returns its analysis, or None when there's nothing to explain or it failed.
    """
    balances_step = await _balances_step(db, period)
    if not balances_step.done:
        raise CloseError(balances_step.blocked_reason)
    try:
        rows, balances = await recon_service.run_reconciliation(db, period.period_id)
    except recon_service.ReconciliationError as exc:
        await db.rollback()
        raise CloseError(str(exc)) from exc
    await db.commit()
    gaps = [r for r in rows if r.status != "reconciled"]

    if any(not balances[r.account_code]["is_investment"] for r in gaps):
        try:
            return await recon_service.analyze_gaps(db, period)
        except AgentError:
            # The reconciliation is saved; the user can run the analysis again.
            logger.warning("Analysis after reconcile failed for period %s", period.period_id)
            return None
    if not gaps:
        _notify_ready(period, background_tasks, user_id)
    return None


async def post_market_adjustments(
    db: AsyncSession,
    period: Period,
    account_codes: list[int],
    background_tasks: BackgroundTasks | None = None,
    user_id: uuid.UUID | None = None,
) -> None:
    """Post the market adjustments the user approved, in one transaction.

    Each approved account gets one unrealized G/L entry for the month's whole market
    movement: any market adjustment already posted on it this month is removed first,
    so fixing a row and approving again corrects the amount instead of stacking a
    second entry.
    """
    _, review = await _reconcile_step(db, period, (await _balances_step(db, period)).done)
    if review is None:
        raise CloseError("No market adjustments to approve: reconcile first")
    proposed = {a.account_code for a in review.adjustments}
    unknown = sorted(set(account_codes) - proposed)
    if not account_codes or unknown:
        raise CloseError(f"No market adjustment proposed for {', '.join(map(str, unknown)) or 'any account'}")
    try:
        for entries in (await recon_service.market_entries(db, period.period_id, account_codes)).values():
            for entry_id, _ in entries:
                await journal_service.delete_entry(db, entry_id, period.period_id)
        rows, _ = await recon_service.run_reconciliation(db, period.period_id)
        for row in rows:
            if row.account_code in account_codes and row.status != "reconciled":
                await recon_service.post_unrealized_gl(db, period, row)
    except (recon_service.ReconciliationError, journal_service.JournalError) as exc:
        await db.rollback()
        raise CloseError(str(exc)) from exc
    await db.commit()
    if all(r.status == "reconciled" for r in rows):
        _notify_ready(period, background_tasks, user_id)


def _notify_ready(period: Period, background_tasks: BackgroundTasks | None, user_id: uuid.UUID | None) -> None:
    """Tell the user's devices the month can close, without the response waiting on APNs."""
    if background_tasks is not None and user_id is not None:
        background_tasks.add_task(
            apns_service.notify_user_background,
            user_id,
            title="Ready to close",
            body=f"Period {period.period_start:%b %Y} is ready to close.",
            extra={"period_id": str(period.period_id), "kind": "period_ready_to_close"},
        )


async def finish(db: AsyncSession, period: Period) -> None:
    """Closing entries, the equity rollup and `closed`, in one transaction.

    Refuses unless every earlier step is done, naming what's left (for reconcile,
    the accounts with gaps). Entries already posted, in a month reopened after
    closing, are not posted twice.
    """
    state = await get_state(db, period)
    for step in state.steps[:-1]:
        if not step.done:
            raise CloseError(f"{STEP_NAMES[step.key]} isn't done: {step.blocked_reason or 'run it first'}")
    try:
        closing = await recon_service.compute_temp_account_preview(db, period)
        if not closing.closing_posted and (closing.income_accounts or closing.expense_accounts):
            await recon_service.post_closing_entries(db, period.period_id)
        rollup = await recon_service.compute_equity_rollup_preview(db, period)
        if not rollup.rollup_posted and rollup.net_income_balance != 0:
            await recon_service.post_equity_rollup(db, period.period_id)
        await period_service.close_period(db, period.period_id)
    except (
        recon_service.ReconciliationError,
        journal_service.JournalError,
        period_service.PeriodError,
    ) as exc:
        await db.rollback()
        raise CloseError(str(exc)) from exc
    except Exception:
        await db.rollback()
        raise
    await db.commit()
    logger.info("Closed period %s", period.period_id)
