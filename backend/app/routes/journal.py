import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status

from app.agents.models import AgentError
from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import ExistingPeriod, OpenPeriod, open_period
from app.schemas.api_responses import (
    CountResult,
    JournalEntryWithLines,
    JournalPageResponse,
    ManualJournalEntryCreate,
    OperationResult,
)
from app.services import classify as classify_service
from app.services import journal as journal_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/periods/{period_id}", tags=["journal"], dependencies=[Depends(get_current_user_id)])


@router.get("/journal")
async def get_journal_page(
    db: DbSession,
    period_id: uuid.UUID,
    period: ExistingPeriod,
) -> JournalPageResponse:
    return await journal_service.build_page(db, period)


@router.post(
    "/classify",
    dependencies=[Depends(open_period)],
)
async def classify_transactions(
    db: DbSession,
    period_id: uuid.UUID,
) -> CountResult:
    try:
        count = await classify_service.classify_period(db, period_id)
    except AgentError as exc:
        raise HTTPException(status_code=502, detail="Classification failed") from exc
    await db.commit()
    logger.info("Classified %d transactions for period %s", count, period_id)
    return CountResult(count=count)


@router.post("/post")
async def post_transactions(
    db: DbSession,
    period_id: uuid.UUID,
    period: OpenPeriod,
) -> CountResult:
    try:
        count = await journal_service.post_period(db, period.period_id)
    except journal_service.JournalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    logger.info("Posted %d transactions for period %s", count, period_id)
    return CountResult(count=count)


@router.post("/journal/entries", status_code=status.HTTP_201_CREATED)
async def create_manual_journal_entry(
    db: DbSession,
    period_id: uuid.UUID,
    body: ManualJournalEntryCreate,
    period: OpenPeriod,
) -> JournalEntryWithLines:
    try:
        entry = await journal_service.create_entry_from_request(db, period, body)
    except journal_service.JournalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return entry


@router.delete("/journal/entries/{entry_id}")
async def delete_journal_entry(
    db: DbSession,
    period_id: uuid.UUID,
    entry_id: uuid.UUID,
    period: OpenPeriod,
) -> OperationResult:
    try:
        await journal_service.delete_entry(db, entry_id, period_id)
    except journal_service.JournalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    logger.info("Deleted journal entry %s from period %s", entry_id, period_id)
    return OperationResult(ok=True)
