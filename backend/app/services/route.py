"""The router's service: what it is shown and what its answer is checked against.

The close workflow routes each month's pending documents with these, and the router eval
(`evals/router.py`) replays past months through the same functions, so both see exactly what
production sends.
"""

import logging
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.router import AccountChoice, DocumentDigest, DocumentPlan
from app.models.account import Account
from app.models.document import Document
from app.models.period import Period
from app.services import scrub
from app.services.file_readers import Decoded, ParseError
from app.services.scrub import PrivateTerm, redact_columns

logger = logging.getLogger(__name__)

PDF_PEEK_CHARS = 2500
TABULAR_PEEK_ROWS = 15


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


def build_digest(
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


async def load_account_choices(db: AsyncSession) -> tuple[list[AccountChoice], dict[int, Account]]:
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


def routing_prompt(digests: list[DocumentDigest], accounts: list[AccountChoice]) -> str:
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


# The kind of account each document type's source account must be. A type not listed
# (investment, opening balances) is taken as the router names it.
SOURCE_ACCOUNT_TYPE = {
    "bank_statement": "Asset",
    "paystub": "Asset",
    "mortgage_statement": "Asset",
    "credit_card": "Liability",
}


async def sources_from_books(db: AsyncSession, before: date) -> dict[str, int]:
    """Each document type whose every earlier document used one source account, and that account.

    Only periods starting before `before` count, so a wrong account this month can't vouch for
    itself, and the router eval can replay a month without seeing later ones.
    """
    rows = await db.execute(
        select(Document.document_type, Document.source_account_code)
        .join(Period, Period.period_id == Document.period_id)
        .where(Document.source_account_code.is_not(None), Period.period_start < before)
        .distinct()
    )
    seen: dict[str, set[int]] = {}
    for document_type, code in rows:
        seen.setdefault(document_type, set()).add(code)
    return {t: next(iter(codes)) for t, codes in seen.items() if len(codes) == 1}


def settle_source(
    step: DocumentPlan, account_types: dict[int, str], from_books: dict[str, int]
) -> DocumentPlan:
    """The source account: the books' answer for the type if they have one, else the router's.

    Either way it must be the right kind of account for the type (a card statement on a
    liability, the others on an asset); otherwise it is left blank for review, never guessed.
    """
    code, reason = step.resolved_source_account_code, step.source_account_reason
    if step.resolved_type in from_books:
        code = from_books[step.resolved_type]
        reason = f"every earlier {step.resolved_type} used this account"
    expected = SOURCE_ACCOUNT_TYPE.get(step.resolved_type)
    if code is not None and expected and account_types.get(code) != expected:
        article = "an" if expected == "Asset" else "a"
        reason = f"{code} is not {article} {expected.lower()} account, which a {step.resolved_type} needs"
        code = None
    if (code, reason) == (step.resolved_source_account_code, step.source_account_reason):
        return step
    return step.model_copy(update={"resolved_source_account_code": code, "source_account_reason": reason})
