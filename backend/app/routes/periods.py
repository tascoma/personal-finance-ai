import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import ExistingPeriod, OpenPeriod
from app.schemas.api_responses import (
    OperationResult,
    PeriodDetailResponse,
    StatedBalanceItem,
)
from app.schemas.period import PeriodCreate, PeriodRead
from app.services import document as document_service
from app.services import period as period_service
from app.services import stated_balance as stated_balance_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/periods", tags=["periods"], dependencies=[Depends(get_current_user_id)])


@router.get("")
async def list_periods(
    db: DbSession,
    limit: int | None = Query(default=None, ge=1, description="Max rows to return; omit for all."),
    offset: int = Query(default=0, ge=0),
) -> list[PeriodRead]:
    periods = await period_service.list_periods(db, limit=limit, offset=offset)
    return [PeriodRead.model_validate(p) for p in periods]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_period(
    db: DbSession,
    body: PeriodCreate,
) -> PeriodRead:
    try:
        period = await period_service.create_period(db, year=body.year, month=body.month)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    logger.info("Created period %s", period.period_id)
    return PeriodRead.model_validate(period)


@router.get("/{period_id}")
async def get_period_detail(
    db: DbSession,
    period_id: uuid.UUID,
    period: ExistingPeriod,
) -> PeriodDetailResponse:
    return await period_service.get_period_detail(db, period)


@router.post("/{period_id}/reopen")
async def reopen_period(
    db: DbSession,
    period_id: uuid.UUID,
) -> PeriodRead:
    try:
        period = await period_service.reopen_period(db, period_id)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    logger.info("Reopened period %s", period_id)
    return PeriodRead.model_validate(period)


@router.delete("/{period_id}")
async def delete_period(
    db: DbSession,
    period_id: uuid.UUID,
) -> OperationResult:
    try:
        storage_keys = await period_service.delete_period(db, period_id)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    await document_service.remove_files(storage_keys)
    logger.info("Deleted period %s", period_id)
    return OperationResult(ok=True)


@router.post("/{period_id}/balances")
async def upsert_balances(
    db: DbSession,
    period_id: uuid.UUID,
    body: list[StatedBalanceItem],
    period: OpenPeriod,
) -> OperationResult:
    try:
        await period_service.upsert_balances(db, period_id, body)
    except (period_service.PeriodError, stated_balance_service.BalanceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return OperationResult(ok=True)
