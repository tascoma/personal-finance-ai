"""Document service — uploaded source files for a period.

Owns the stored files (see app.services.storage) and DB rows for documents. No LLM calls live here;
parsing happens later in the Parse phase. Documents always start at
`parse_status = "pending"`.
"""

import logging
import uuid
from collections.abc import Sequence
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import classify as classify_service
from app.services import storage
from app.services.file_readers import ParseError

logger = logging.getLogger(__name__)

ALLOWED_DOCUMENT_TYPES: frozenset[str] = frozenset(
    {"paystub", "bank_statement", "credit_card", "investment", "mortgage_statement", "manual", "opening_balances", "unknown"}
)
ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".csv", ".xlsx"})


class DocumentError(Exception):
    """Raised for invalid document operations (bad input, missing rows, closed periods)."""


async def read_file(document: Document) -> bytes:
    """The document's uploaded file, from storage."""
    if document.storage_key is None:
        raise ParseError(
            f"The file for {document.file_name} is missing. Delete the document and upload it again."
        )
    try:
        return await storage.get_store().read(document.storage_key)
    except FileNotFoundError:
        raise ParseError(
            f"The file for {document.file_name} is missing. Delete the document and upload it again."
        ) from None


async def remove_files(keys: Sequence[str | None]) -> None:
    """Delete files from storage, after their rows are gone.

    A file left behind is only a leak, so a failure here is logged, not raised.
    """
    for key in keys:
        if key is None:
            continue
        try:
            await storage.get_store().remove(key)
        except Exception:
            logger.exception("Could not delete %s from storage", key)


async def save_upload(
    db: AsyncSession,
    period_id: uuid.UUID,
    upload: UploadFile,
    document_type: str = "unknown",
    source_account_code: int | None = None,
) -> Document:
    if document_type not in ALLOWED_DOCUMENT_TYPES:
        raise DocumentError(f"Invalid document_type: {document_type}")

    # Keep only the basename of the client-supplied filename: it is shown in the UI,
    # and an untrusted multipart name like "../../foo.pdf" means nothing here.
    file_name = Path(upload.filename or "").name
    extension = Path(file_name).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise DocumentError(
            f"Unsupported file extension: {extension or '(none)'}"
        )

    period = await db.get(Period, period_id)
    if period is None:
        raise DocumentError("Period not found")

    # Read in chunks and stop the moment the size limit is exceeded, so a large upload
    # is never fully buffered before being rejected.
    max_bytes = get_settings().max_upload_size_mb * 1024 * 1024
    data = bytearray()
    while chunk := await upload.read(1024 * 1024):
        data += chunk
        if len(data) > max_bytes:
            raise DocumentError(
                f"File exceeds maximum upload size of {get_settings().max_upload_size_mb} MB"
            )

    document = Document(
        document_id=uuid.uuid4(),
        period_id=period_id,
        document_type=document_type,
        file_name=file_name,
        source_account_code=source_account_code,
        parse_status="pending",
    )
    document.storage_key = storage.document_key(period_id, document.document_id, extension)
    await storage.get_store().write(document.storage_key, bytes(data), upload.content_type)
    db.add(document)
    try:
        await db.flush()
    except Exception:
        await remove_files([document.storage_key])
        raise
    await db.refresh(document)
    logger.info(
        "Uploaded document %s (%s) for period %s",
        document.document_id,
        document_type,
        period_id,
    )
    return document


async def list_documents(
    db: AsyncSession, period_id: uuid.UUID
) -> Sequence[Document]:
    result = await db.scalars(
        select(Document)
        .where(Document.period_id == period_id)
        .order_by(Document.created_at)
    )
    return result.all()


async def get_or_create_manual_document(
    db: AsyncSession,
    period_id: uuid.UUID,
) -> Document:
    """Return the single shared manual document for the period, creating it if needed."""
    result = await db.scalars(
        select(Document).where(
            Document.period_id == period_id,
            Document.document_type == "manual",
        )
    )
    doc = result.first()
    if doc is not None:
        return doc

    doc = Document(
        period_id=period_id,
        document_type="manual",
        file_name="manual-entries",
        source_account_code=None,
        parse_status="complete",
    )
    db.add(doc)
    await db.flush()
    await db.refresh(doc)
    logger.info("Created manual document for period %s", period_id)
    return doc


async def update_source_account(
    db: AsyncSession,
    document_id: uuid.UUID,
    source_account_code: int | None,
) -> Document:
    document = await db.get(Document, document_id)
    if document is None:
        raise DocumentError("Document not found")
    document.source_account_code = source_account_code
    await db.flush()
    await db.refresh(document)
    logger.info("Updated source account for document %s to %s", document_id, source_account_code)
    return document


async def delete_document(db: AsyncSession, document_id: uuid.UUID) -> list[str]:
    """Delete the document and everything parsed or posted from it.

    Returns its storage key: the caller removes the file after committing, so a
    failed commit never leaves a row pointing at a missing file.
    """
    document = await db.get(Document, document_id)
    if document is None:
        raise DocumentError("Document not found")

    entry_subq = select(JournalEntry.entry_id).where(
        JournalEntry.source_document_id == document_id
    )

    # Children first: raw_transactions.journal_entry_id points at the entries.
    await db.execute(delete(RawTransaction).where(RawTransaction.document_id == document_id))
    await db.execute(delete(JournalLine).where(JournalLine.entry_id.in_(entry_subq)))
    await db.execute(delete(JournalEntry).where(JournalEntry.source_document_id == document_id))
    await db.execute(delete(Document).where(Document.document_id == document_id))
    await db.flush()
    logger.info("Deleted document %s", document_id)
    return [document.storage_key]


async def mark_parse_failed(db: AsyncSession, document_id: uuid.UUID) -> None:
    """Record a failed parse. Call after rolling back the parse's own writes."""
    document = await db.get(Document, document_id)
    if document is not None:
        document.parse_status = "failed"
        await db.flush()


async def get_in_period(db: AsyncSession, period_id: uuid.UUID, document_id: uuid.UUID) -> Document | None:
    """The document, or None when it does not exist or belongs to another period."""
    doc = await db.get(Document, document_id)
    if doc is None or doc.period_id != period_id:
        return None
    return doc


async def parse_and_classify(db: AsyncSession, period_id: uuid.UUID, document_id: uuid.UUID) -> Document | None:
    """Parse a document, then auto-classify the period if it holds statement transactions.

    None if the document is not in the period. ParseError (refused input) and other parse failures propagate.
    """
    # Local import: parse imports read_file from this module.
    from app.services import parse as parse_service

    doc = await get_in_period(db, period_id, document_id)
    if doc is None:
        return None
    await parse_service.parse_document(db, document_id=document_id)
    await db.refresh(doc)

    if doc.document_type in ("bank_statement", "credit_card"):
        try:
            updated = await classify_service.classify_period(db, period_id)
            logger.info("Auto-classified %d transactions after parsing document %s", updated, document_id)
        except Exception:
            logger.exception("Auto-classification failed after parsing document %s — continuing", document_id)
    return doc


async def set_source_account(
    db: AsyncSession, period_id: uuid.UUID, document_id: uuid.UUID, source_account_code: int | None
) -> Document | None:
    """Update the source account. None if the document is not in the period."""
    if await get_in_period(db, period_id, document_id) is None:
        return None
    return await update_source_account(db, document_id, source_account_code)
