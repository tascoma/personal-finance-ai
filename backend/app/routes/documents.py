import logging
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import open_period
from app.models.document import Document
from app.schemas.api_responses import CountResult, OperationResult, SourceAccountRequest
from app.schemas.document import DocumentRead
from app.services import document as document_service
from app.services import journal as journal_service
from app.services.file_readers import ParseError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/periods/{period_id}/documents", tags=["documents"], dependencies=[Depends(get_current_user_id)])


def _found(doc: Document | None) -> DocumentRead:
    if doc is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return DocumentRead.model_validate(doc)


@router.post("", status_code=status.HTTP_201_CREATED, dependencies=[Depends(open_period)])
async def upload_document(
    db: DbSession,
    period_id: uuid.UUID,
    file: UploadFile = File(...),
    document_type: str = Form("unknown"),
    source_account_code: int | None = Form(None),
) -> DocumentRead:
    try:
        doc = await document_service.save_upload(
            db,
            period_id=period_id,
            upload=file,
            document_type=document_type,
            source_account_code=source_account_code,
        )
    except document_service.DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        await db.commit()
    except Exception:
        await document_service.remove_files([doc.storage_key])
        raise
    return DocumentRead.model_validate(doc)


@router.delete("/{document_id}", dependencies=[Depends(open_period)])
async def delete_document(
    db: DbSession,
    period_id: uuid.UUID,
    document_id: uuid.UUID,
) -> OperationResult:
    try:
        storage_keys = await document_service.delete_document(db, document_id)
    except document_service.DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    await document_service.remove_files(storage_keys)
    logger.info("Deleted document %s from period %s", document_id, period_id)
    return OperationResult(ok=True)


@router.post("/{document_id}/parse", dependencies=[Depends(open_period)])
async def parse_document(
    db: DbSession,
    period_id: uuid.UUID,
    document_id: uuid.UUID,
) -> DocumentRead:
    try:
        doc = await document_service.parse_and_classify(db, period_id, document_id)
    except ParseError as exc:
        logger.info("Parse refused for document %s: %s", document_id, exc)
        await _mark_failed(db, document_id)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("Parse failed for document %s: %s", document_id, exc, exc_info=True)
        await _mark_failed(db, document_id)
        raise HTTPException(status_code=500, detail="Document parsing failed") from exc
    await db.commit()
    return _found(doc)


async def _mark_failed(db: DbSession, document_id: uuid.UUID) -> None:
    """Undo the failed parse's writes, then record the failure."""
    await db.rollback()
    await document_service.mark_parse_failed(db, document_id)
    await db.commit()


@router.post("/{document_id}/unpost", dependencies=[Depends(open_period)])
async def unpost_document(
    db: DbSession,
    period_id: uuid.UUID,
    document_id: uuid.UUID,
) -> CountResult:
    unposted = await journal_service.unpost_document(db, document_id, period_id)
    await db.commit()
    logger.info("Unposted %d transactions for document %s in period %s", unposted, document_id, period_id)
    return CountResult(count=unposted)


@router.patch("/{document_id}/source-account", dependencies=[Depends(open_period)])
async def set_source_account(
    db: DbSession,
    period_id: uuid.UUID,
    document_id: uuid.UUID,
    body: SourceAccountRequest,
) -> DocumentRead:
    try:
        doc = await document_service.set_source_account(db, period_id, document_id, body.source_account_code)
    except document_service.DocumentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return _found(doc)
