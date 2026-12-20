import json
import logging
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from app.agents.models import AgentError
from app.dependencies.auth import CurrentUserId, get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import ExistingPeriod
from app.schemas.api_responses import (
    OperationResult,
    ParseResult,
    PeriodDetailResponse,
    StatedBalanceItem,
    StatusUpdateRequest,
)
from app.schemas.orchestrate import OrchestrationResult
from app.schemas.period import PeriodCreate, PeriodRead
from app.services import apns as apns_service
from app.services import orchestrate as orchestrate_service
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
    logger.info("Created period %s", period.period_id)
    return PeriodRead.model_validate(period)


@router.get("/{period_id}")
async def get_period_detail(
    db: DbSession,
    period_id: uuid.UUID,
    period: ExistingPeriod,
) -> PeriodDetailResponse:
    return await period_service.get_period_detail(db, period)


@router.post("/{period_id}/status")
async def update_period_status(
    db: DbSession,
    period_id: uuid.UUID,
    body: StatusUpdateRequest,
    background_tasks: BackgroundTasks,
    user_id: CurrentUserId,
) -> PeriodRead:
    try:
        period = await period_service.update_status(db, period_id, body.new_status)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("Updated period %s status to %s", period_id, body.new_status)

    # When the user advances the workflow to pending_close, push a reminder to
    # their other devices. Background-scheduled so the HTTP response doesn't
    # wait on APNs latency.
    if body.new_status == "pending_close":
        background_tasks.add_task(
            apns_service.notify_user_background,
            user_id,
            title="Ready to close",
            body=f"Period {period.period_start:%b %Y} is ready to close.",
            extra={"period_id": str(period_id), "kind": "period_pending_close"},
        )

    return PeriodRead.model_validate(period)


@router.post("/{period_id}/step-back")
async def step_back_period(
    db: DbSession,
    period_id: uuid.UUID,
) -> PeriodRead:
    try:
        period = await period_service.step_back(db, period_id)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("Stepped back period %s to %s", period_id, period.status)
    return PeriodRead.model_validate(period)


@router.post("/{period_id}/reopen")
async def reopen_period(
    db: DbSession,
    period_id: uuid.UUID,
) -> PeriodRead:
    try:
        period = await period_service.reopen_period(db, period_id)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("Reopened period %s", period_id)
    return PeriodRead.model_validate(period)


@router.delete("/{period_id}")
async def delete_period(
    db: DbSession,
    period_id: uuid.UUID,
) -> OperationResult:
    try:
        await period_service.delete_period(db, period_id)
    except period_service.PeriodError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    logger.info("Deleted period %s", period_id)
    return OperationResult(ok=True)


@router.post("/{period_id}/parse")
async def parse_all_documents(
    db: DbSession,
    period_id: uuid.UUID,
) -> ParseResult:
    return await period_service.parse_all_documents(db, period_id)


@router.post("/{period_id}/orchestrate-parse")
async def orchestrate_parse_documents(
    db: DbSession,
    period_id: uuid.UUID,
) -> OrchestrationResult:
    try:
        result = await orchestrate_service.orchestrate_parse(db, period_id)
    except AgentError as exc:
        logger.exception("Orchestrator agent failed for period %s", period_id)
        raise HTTPException(status_code=502, detail="Orchestration agent failed") from exc
    except Exception as exc:
        logger.exception("Unexpected error orchestrating period %s", period_id)
        raise HTTPException(
            status_code=500, detail="Unexpected error during orchestration"
        ) from exc
    logger.info(
        "Orchestrated parse for period %s: %d parsed, %d failed, %d need review, classifier_ran=%s",
        period_id,
        result.parsed,
        result.failed,
        result.needs_review,
        result.classifier_ran,
    )
    return result


@router.post("/{period_id}/orchestrate-parse/stream")
async def orchestrate_parse_stream(
    db: DbSession,
    period_id: uuid.UUID,
) -> StreamingResponse:
    """SSE endpoint that streams orchestration progress as newline-delimited JSON events."""
    async def event_generator() -> object:
        try:
            async for event in orchestrate_service.orchestrate_parse_stream(db, period_id):
                yield f"data: {json.dumps(event)}\n\n"
        except Exception:
            logger.exception("Error in orchestration stream for period %s", period_id)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/{period_id}/balances")
async def upsert_balances(
    db: DbSession,
    period_id: uuid.UUID,
    body: list[StatedBalanceItem],
) -> OperationResult:
    try:
        await period_service.upsert_balances(db, period_id, body)
    except (period_service.PeriodError, stated_balance_service.BalanceError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return OperationResult(ok=True)
