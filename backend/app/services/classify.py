import asyncio
import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.classifier import TxnInput, classifier_agent
from app.agents.models import AGENT_MODEL, MODEL_CONCURRENCY, AgentError, get_model
from app.models.account import Account
from app.models.document import Document
from app.models.raw_transaction import RawTransaction
from app.services import scrub
from app.services import term as term_service
from app.services.parse import normalize_description
from app.services.scrub import PrivateTerm

logger = logging.getLogger(__name__)

CONFIDENCE_FLAG_THRESHOLD = Decimal("0.7")
# Above the flag threshold, below the 1.000 a person's own edit writes.
HISTORY_CONFIDENCE = Decimal("0.95")


async def classify_period(
    db: AsyncSession,
    period_id: uuid.UUID,
) -> int:
    """Assign suggested account codes to unclassified statement transactions.

    Skips paystub-derived rows (already classified in Parse phase), rows with
    classifier_confidence > 0, and duplicates. A row whose description was
    posted in other periods, always to one account, gets that account from
    history; the rest go to the model. Idempotent. Returns count updated.
    """
    txns_result = await db.scalars(
        select(RawTransaction).where(
            RawTransaction.period_id == period_id,
            RawTransaction.status == "staged",
            RawTransaction.classifier_confidence == Decimal("0"),
            RawTransaction.is_duplicate.is_(False),
        )
    )
    candidates: Sequence[RawTransaction] = txns_result.all()
    if not candidates:
        return 0

    doc_ids = {t.document_id for t in candidates}
    docs_result = await db.scalars(
        select(Document).where(Document.document_id.in_(doc_ids))
    )
    docs_by_id: dict[uuid.UUID, Document] = {d.document_id: d for d in docs_result.all()}

    accounts_result = await db.scalars(
        select(Account).where(Account.is_active.is_(True)).order_by(Account.account_code)
    )
    all_accounts: Sequence[Account] = accounts_result.all()
    accounts_by_code: dict[int, Account] = {a.account_code: a for a in all_accounts}

    statement_txns = [
        t for t in candidates
        if t.document_id in docs_by_id and docs_by_id[t.document_id].document_type != "paystub"
    ]
    history = await _history_matches(db, period_id, statement_txns, set(accounts_by_code))

    matched = 0
    txn_inputs: list[TxnInput] = []
    eligible: list[RawTransaction] = []
    for txn in statement_txns:
        code = history.get(normalize_description(txn.description))
        if code is not None:
            txn.suggested_account_code = code
            txn.classifier_confidence = HISTORY_CONFIDENCE
            txn.is_flagged = False
            matched += 1
            continue
        doc = docs_by_id[txn.document_id]
        source = accounts_by_code.get(doc.source_account_code) if doc.source_account_code else None
        txn_inputs.append(
            TxnInput(
                id=txn.raw_txn_id.hex[:8],
                description=txn.description,
                amount=txn.amount,
                source_account_name=source.account_name if source else "Unknown",
                source_account_type=source.account_type if source else "Asset",
            )
        )
        eligible.append(txn)

    if matched:
        logger.info("Matched %d transactions from history in period %s", matched, period_id)
    if not eligible:
        await db.flush()
        return matched

    coa_table = _build_coa_table(all_accounts)
    keep_terms = [a.account_name for a in all_accounts if a.account_name]
    redact_terms = await term_service.load(db)
    eligible_by_short_id: dict[str, RawTransaction] = {
        t.raw_txn_id.hex[:8]: t for t in eligible
    }
    valid_codes: set[int] = {a.account_code for a in all_accounts}

    batch_size = 25
    batches = [txn_inputs[i : i + batch_size] for i in range(0, len(txn_inputs), batch_size)]
    limit = asyncio.Semaphore(MODEL_CONCURRENCY)

    async def run_batch(batch_num: int, batch: list[TxnInput]) -> list:
        # txn descriptions are untrusted (lifted verbatim from uploaded statements),
        # so they can carry prompt-injection text. The blast radius is bounded: the
        # agent returns a structured ClassifierOutput and any account_code it picks is
        # validated against valid_codes below — an out-of-range code is flagged, not posted.
        # `_format_txn_inputs` also redacts identifiers out of each description; the
        # round trip is keyed on `id`, never on the description text.
        user_prompt = (
            f"Chart of accounts:\n{coa_table}\n\n"
            f"Transactions to classify:\n{_format_txn_inputs(batch, keep_terms, redact_terms)}"
        )
        async with limit:
            logger.info(
                "Classifying batch %d/%d (%d txns) for period %s",
                batch_num,
                len(batches),
                len(batch),
                period_id,
            )
            try:
                result = await classifier_agent.run(user_prompt, model=get_model(AGENT_MODEL))
            except Exception as exc:
                logger.exception(
                    "Classifier agent call failed for period %s (batch %d/%d)",
                    period_id,
                    batch_num,
                    len(batches),
                )
                raise AgentError("classifier failed") from exc
        suggestions = result.output.suggestions
        logger.info("Batch %d/%d returned %d suggestions", batch_num, len(batches), len(suggestions))
        return suggestions

    # Batches run concurrently, capped; the results are applied below, in order, on the session.
    results = await asyncio.gather(*(run_batch(n, b) for n, b in enumerate(batches, start=1)))
    all_suggestions = [s for batch_suggestions in results for s in batch_suggestions]

    updated = matched
    for suggestion in all_suggestions:
        txn = eligible_by_short_id.get(suggestion.id)
        if txn is None:
            logger.warning("Classifier returned unknown id %r — skipping", suggestion.id)
            continue
        if suggestion.account_code not in valid_codes:
            logger.warning(
                "Classifier returned unknown account_code %d for txn %s — flagging",
                suggestion.account_code,
                txn.raw_txn_id,
            )
            txn.is_flagged = True
            continue
        confidence = Decimal(str(suggestion.confidence))
        txn.suggested_account_code = suggestion.account_code
        txn.classifier_confidence = confidence
        txn.is_flagged = confidence < CONFIDENCE_FLAG_THRESHOLD
        updated += 1

    await db.flush()
    logger.info("Classified %d transactions in period %s", updated, period_id)
    return updated


async def _history_matches(
    db: AsyncSession,
    period_id: uuid.UUID,
    txns: Sequence[RawTransaction],
    valid_codes: set[int],
) -> dict[str, int]:
    """Normalized description → account, for descriptions posted in other periods
    always to the same account. A description posted to two accounts is left out.
    """
    wanted = {normalize_description(t.description) for t in txns}
    if not wanted:
        return {}
    # The SQL twin of `parse.normalize_description`: collapse whitespace, trim, lowercase.
    normalized = func.lower(
        func.trim(func.regexp_replace(RawTransaction.description, r"\s+", " ", "g"))
    )
    rows = await db.execute(
        select(normalized, func.min(RawTransaction.suggested_account_code))
        .where(
            RawTransaction.status == "posted",
            RawTransaction.period_id != period_id,
            RawTransaction.suggested_account_code.is_not(None),
            normalized.in_(wanted),
        )
        .group_by(normalized)
        .having(func.count(func.distinct(RawTransaction.suggested_account_code)) == 1)
    )
    return {desc: code for desc, code in rows.all() if code in valid_codes}


def _build_coa_table(accounts: Sequence[Account]) -> str:
    lines = ["code | name | type | sub_category"]
    for a in accounts:
        if not a.is_memo and a.is_active:
            lines.append(f"{a.account_code} | {a.account_name} | {a.account_type} | {a.sub_category}")
    return "\n".join(lines)


def _format_txn_inputs(
    inputs: list[TxnInput],
    keep_terms: Sequence[str] = (),
    redact_terms: Sequence[PrivateTerm] = (),
) -> str:
    """Render the batch as a pipe table, redacting each description on the way out.

    Only the prompt is redacted — `raw_transactions.description` keeps the
    verbatim statement text, so dedup hashes and the audit trail are unaffected.
    `source_account_name` comes from the chart of accounts and is never scrubbed.
    """
    lines = ["id | description | amount | source_account | source_type"]
    for t in inputs:
        description, _ = scrub.for_llm(
            t.description, "description", keep_terms=keep_terms, redact_terms=redact_terms
        )
        lines.append(
            f"{t.id} | {description} | {t.amount} | {t.source_account_name} | {t.source_account_type}"
        )
    return "\n".join(lines)
