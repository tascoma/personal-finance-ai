"""The close workflow's routes: one call per step, each returning the new `CloseState`."""

import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import StreamingResponse

from app.dependencies.auth import CurrentUserId, get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import ExistingPeriod, OpenPeriod
from app.schemas.api_responses import ReconciliationAnalysisSchema, StatedBalanceItem
from app.schemas.close import (
    CloseState,
    IngestRequest,
    MarketAdjustmentsRequest,
    RecategorizeRequest,
)
from app.workflows import close

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/periods/{period_id}/close", tags=["close"], dependencies=[Depends(get_current_user_id)]
)


@router.get("")
async def get_close_state(db: DbSession, period: ExistingPeriod) -> CloseState:
    return await close.get_state(db, period)


@router.post("/ingest")
async def ingest(db: DbSession, period: OpenPeriod, body: IngestRequest | None = None) -> StreamingResponse:
    """Stream ingest progress as server-sent events (see `close.ingest` for the shapes)."""
    document_id = body.document_id if body else None
    if document_id is not None:
        # Refuse before the stream starts, so the client gets a plain 400.
        try:
            await close.reparse_target(db, period, document_id)
        except close.CloseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def events() -> object:
        try:
            async for event in close.ingest(db, period, document_id):
                yield f"data: {json.dumps(event)}\n\n"
        except Exception:
            logger.exception("Error in ingest stream for period %s", period.period_id)

    return StreamingResponse(events(), media_type="text/event-stream")


@router.post("/post")
async def post(db: DbSession, period: OpenPeriod) -> CloseState:
    await close.post(db, period)
    return await close.get_state(db, period)


@router.post("/recategorize")
async def recategorize(db: DbSession, period: OpenPeriod, body: RecategorizeRequest) -> CloseState:
    """Move a posted row to another account: its entry is posted again with the change."""
    try:
        await close.recategorize(db, period, body.raw_txn_id, body.account_code)
    except close.CloseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await close.get_state(db, period)


@router.post("/balances")
async def save_balances(db: DbSession, period: OpenPeriod, body: list[StatedBalanceItem]) -> CloseState:
    try:
        await close.save_balances(db, period, body)
    except close.CloseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await close.get_state(db, period)


@router.post("/reconcile")
async def reconcile(
    db: DbSession, period: OpenPeriod, background_tasks: BackgroundTasks, user_id: CurrentUserId
) -> CloseState:
    try:
        analysis = await close.reconcile(db, period, background_tasks, user_id)
    except close.CloseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    state = await close.get_state(db, period)
    if analysis is not None:
        state.analysis = ReconciliationAnalysisSchema.model_validate(analysis.model_dump())
    return state


@router.post("/market-adjustments")
async def post_market_adjustments(
    db: DbSession,
    period: OpenPeriod,
    body: MarketAdjustmentsRequest,
    background_tasks: BackgroundTasks,
    user_id: CurrentUserId,
) -> CloseState:
    """Post the market adjustments the user approved (see `close.post_market_adjustments`)."""
    try:
        await close.post_market_adjustments(db, period, body.account_codes, background_tasks, user_id)
    except close.CloseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await close.get_state(db, period)


@router.post("/finish")
async def finish(db: DbSession, period: OpenPeriod) -> CloseState:
    try:
        await close.finish(db, period)
    except close.CloseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await close.get_state(db, period)
