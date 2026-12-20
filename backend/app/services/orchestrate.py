"""Orchestration service — plan-then-execute parse for a batch of documents.

The flow:
  1. Load every `parse_status="pending"` document for the period, and the
     user's active chart of accounts.
  2. Build a short digest per document (filename, extension, small content
     peek) — never the full file.
  3. Run the router agent once with the digests and account list to get a
     `RoutingPlan` covering the batch.
  4. For each step in the plan, persist any `document_type` correction and any
     matched `source_account_code`, then call `parse_service.parse_document`.
     If the router could not match a source account, the document is left
     as `pending` and the step is reported with `status="needs_review"` instead
     of being parsed.
  5. If any successfully parsed document is a bank or card statement, run
     `classify_service.classify_period` once for the period at the end.

Per-step failures are caught so a single bad file doesn't abort the rest.

`orchestrate_parse_stream` is the canonical implementation — an async generator
that yields SSE-compatible progress dicts throughout execution.
`orchestrate_parse` is a thin wrapper that collects the final result.
"""

import logging
import uuid
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models import AGENT_MODEL, AgentError, get_model
from app.agents.router import AccountChoice, DocumentDigest, RoutingPlan, router_agent
from app.models.account import Account
from app.models.document import Document
from app.schemas.orchestrate import OrchestrationResult
from app.services import classify as classify_service
from app.services import parse as parse_service
from app.services import scrub
from app.services import term as term_service
from app.services.document import read_file
from app.services.file_readers import (
    ParseError,
    extract_csv_rows,
    extract_pdf_text,
    extract_xlsx_rows,
)
from app.services.scrub import PrivateTerm, redact_columns

logger = logging.getLogger(__name__)

# Only these types carry transactions for the classifier to categorize.
CLASSIFIED_TYPES = frozenset({"bank_statement", "credit_card"})

PDF_PEEK_CHARS = 2500
TABULAR_PEEK_ROWS = 15


async def _build_digest(
    document: Document,
    keep_terms: Sequence[str] = (),
    redact_terms: Sequence[PrivateTerm] = (),
) -> DocumentDigest:
    """Read a small content peek from storage for the router's routing decision.

    The peek is the highest-PII payload in the pipeline — the top of a statement
    is exactly where the account holder's name, mailing address, and full account
    number sit — so it is redacted before it leaves. `keep_terms` protects the
    institution and product names the router matches on.
    """
    name = document.file_name
    extension = Path(name).suffix.lower()
    peek = ""
    read_failed = False
    try:
        data = await read_file(document) if extension in (".pdf", ".csv", ".xlsx") else b""
        if extension == ".pdf":
            text = extract_pdf_text(data, name)
            peek = text[:PDF_PEEK_CHARS]
        elif extension == ".csv":
            rows = extract_csv_rows(data, name)
            headers = list(rows[0].keys())
            # Identifier columns are masked by header name before the peek is even
            # rendered. The pattern rules that run later need 9+ digits to fire, so a
            # 7- or 8-digit account number would otherwise reach the prompt in full.
            cells, _ = redact_columns(
                headers, [[r.get(h) for h in headers] for r in rows[:TABULAR_PEEK_ROWS]]
            )
            peek = "\n".join(
                ", ".join(f"{h}={v}" for h, v in zip(headers, row, strict=False))
                for row in cells
            )
        elif extension == ".xlsx":
            rows_x = extract_xlsx_rows(data, name)
            headers_x = [str(c) if c is not None else "" for c in rows_x[0]]
            cells_x, _ = redact_columns(headers_x, rows_x[1:TABULAR_PEEK_ROWS])
            peek = "\n".join(
                [" | ".join(headers_x)] + [" | ".join(row) for row in cells_x]
            )
        else:
            peek = f"(unsupported extension: {extension})"
            read_failed = True
    except ParseError as exc:
        logger.warning(
            "ParseError reading digest peek for document %s (%s): %s",
            document.document_id,
            document.file_name,
            exc,
        )
        peek = f"(could not read file: {exc})"
        read_failed = True
    except Exception as exc:
        logger.exception(
            "Unexpected error reading digest peek for document %s (%s)",
            document.document_id,
            document.file_name,
        )
        peek = f"(error reading file: {exc})"
        read_failed = True

    if not read_failed and not peek.strip():
        logger.warning(
            "Digest peek for document %s (%s) is empty — router will only see the filename",
            document.document_id,
            document.file_name,
        )
    elif not read_failed:
        logger.info(
            "Built digest for document %s (%s): %d chars of content peek",
            document.document_id,
            document.file_name,
            len(peek),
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
        "Scrubbed digest peek for document %s: %s",
        document.document_id,
        report.summary(),
    )

    return DocumentDigest(
        document_id=document.document_id,
        file_name=file_name,
        file_extension=extension,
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


async def orchestrate_parse_stream(
    db: AsyncSession,
    period_id: uuid.UUID,
) -> AsyncGenerator[dict, None]:
    """Async generator that runs orchestration and yields SSE-compatible progress dicts.

    Events emitted (in order):
      {"event": "planning"}
      {"event": "planned", "doc_count": N}
      {"event": "parsing",  "file_name": str, "index": int, "total": int}  — once per doc
      {"event": "parsed",   "file_name": str, "index": int, "total": int,
                             "status": "complete"|"failed"|"needs_review",
                             "txn_count": int}   — txn_count only on complete
      {"event": "classifying"}   — only if classifier runs
      {"event": "complete", "parsed": int, "failed": int, "needs_review": int,
                             "classifier_ran": bool, "classifier_updated": int}
      {"event": "error",    "message": str}   — emitted before re-raising on fatal errors
    """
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
    keep_terms = [c.account_name for c in account_choices]
    redact_terms = await term_service.load(db)
    digests = [await _build_digest(d, keep_terms, redact_terms) for d in pending]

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
        prompt = _routing_prompt(digests, account_choices)
        plan: RoutingPlan = (await router_agent.run(prompt, model=get_model(AGENT_MODEL))).output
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

    total_planned = len(plan.steps)
    for i, step in enumerate(plan.steps):
        doc = docs_by_id.get(step.document_id)
        if doc is None:
            logger.warning(
                "Router returned unknown document_id %s — skipping", step.document_id
            )
            continue

        doc_id = doc.document_id
        file_name = doc.file_name

        yield {
            "event": "parsing",
            "file_name": file_name,
            "index": i + 1,
            "total": total_planned,
        }

        if step.resolved_type != doc.document_type:
            logger.info(
                "Router reclassified document %s: %s → %s (reason: %s)",
                doc.document_id,
                doc.document_type,
                step.resolved_type,
                step.type_reason,
            )
            doc.document_type = step.resolved_type

        resolved_code: int | None = step.resolved_source_account_code
        if resolved_code is not None:
            account = accounts_by_code.get(resolved_code)
            if account is None:
                logger.warning(
                    "Router returned unknown account_code %s for document %s — treating as unresolved",
                    resolved_code,
                    doc.document_id,
                )
                resolved_code = None
            else:
                if doc.source_account_code != account.account_code:
                    logger.info(
                        "Router set source_account_code=%s on document %s (reason: %s)",
                        account.account_code,
                        doc.document_id,
                        step.source_account_reason,
                    )
                    doc.source_account_code = account.account_code

        await db.commit()

        if resolved_code is None and step.resolved_type != "opening_balances":
            needs_review += 1
            logger.warning(
                "Document %s (%s) needs review: orchestrator could not resolve a source account "
                "(resolved_type=%s, source_account_reason=%r)",
                doc.document_id,
                doc.file_name,
                step.resolved_type,
                step.source_account_reason,
            )
            yield {
                "event": "parsed",
                "file_name": file_name,
                "index": i + 1,
                "total": total_planned,
                "status": "needs_review",
            }
            continue

        if step.resolved_type in CLASSIFIED_TYPES:
            any_classifier_requested = True

        try:
            txn_count = await parse_service.parse_document(db, doc_id)
            parsed += 1
            yield {
                "event": "parsed",
                "file_name": file_name,
                "index": i + 1,
                "total": total_planned,
                "status": "complete",
                "txn_count": txn_count,
            }
        except ParseError as exc:
            logger.warning(
                "ParseError parsing document %s (%s) as %s: %s",
                doc_id,
                file_name,
                step.resolved_type,
                exc,
            )
            failed += 1
            yield {
                "event": "parsed",
                "file_name": file_name,
                "index": i + 1,
                "total": total_planned,
                "status": "failed",
            }
        except Exception:
            logger.exception(
                "Unexpected error parsing document %s (%s) as %s",
                doc_id,
                file_name,
                step.resolved_type,
            )
            try:
                await db.rollback()
            except Exception:
                logger.exception("Failed to roll back session after parse error for document %s", doc_id)
            failed += 1
            yield {
                "event": "parsed",
                "file_name": file_name,
                "index": i + 1,
                "total": total_planned,
                "status": "failed",
            }

    classifier_updated = 0
    if any_classifier_requested and parsed > 0:
        yield {"event": "classifying"}
        try:
            classifier_updated = await classify_service.classify_period(db, period_id)
            logger.info(
                "Classifier updated %d transactions for period %s after orchestration",
                classifier_updated,
                period_id,
            )
        except Exception:
            logger.exception(
                "Classifier failed after orchestration for period %s — continuing", period_id
            )

    yield {
        "event": "complete",
        "parsed": parsed,
        "failed": failed,
        "needs_review": needs_review,
        "classifier_ran": any_classifier_requested and parsed > 0,
        "classifier_updated": classifier_updated,
    }


async def orchestrate_parse(
    db: AsyncSession,
    period_id: uuid.UUID,
) -> OrchestrationResult:
    """Non-streaming wrapper around orchestrate_parse_stream.

    Runs the generator to completion and returns the final OrchestrationResult.
    Any exception raised inside the generator propagates to the caller.
    """
    complete_event: dict = {}
    async for event in orchestrate_parse_stream(db, period_id):
        if event["event"] == "complete":
            complete_event = event
    return OrchestrationResult(
        period_id=period_id,
        parsed=complete_event.get("parsed", 0),
        failed=complete_event.get("failed", 0),
        needs_review=complete_event.get("needs_review", 0),
        classifier_ran=complete_event.get("classifier_ran", False),
        classifier_updated=complete_event.get("classifier_updated", 0),
    )
