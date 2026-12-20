import logging

from fastapi import APIRouter, Depends, HTTPException

from app.agents.models import AgentError
from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import ExistingPeriod
from app.schemas.api_responses import ReconcilePageResponse, UnrealizedGlRequest
from app.services import reconciliation as recon_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/periods/{period_id}/reconcile", tags=["reconciliation"], dependencies=[Depends(get_current_user_id)])


@router.get("")
async def get_reconcile_page(
    db: DbSession,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    return await recon_service.build_page(db, period)


@router.post("")
async def run_reconciliation(
    db: DbSession,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    try:
        _, balances = await recon_service.run_reconciliation(db, period.period_id)
    except recon_service.ReconciliationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await recon_service.build_page(db, period, balances=balances)


@router.post("/analyze")
async def analyze_reconciliation(
    db: DbSession,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    try:
        analysis = await recon_service.analyze_gaps(db, period)
    except AgentError as exc:
        raise HTTPException(status_code=502, detail="Reconciliation analysis failed") from exc

    return await recon_service.build_page(db, period, analysis=analysis)


@router.post("/post-unrealized")
async def post_unrealized_gl(
    db: DbSession,
    body: UnrealizedGlRequest,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    try:
        await recon_service.post_unrealized_gl_targeted(db, period.period_id, body.account_code)
    except recon_service.ReconciliationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await recon_service.build_page(db, period)


@router.post("/post-closing")
async def post_closing_entries(
    db: DbSession,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    try:
        await recon_service.post_closing_entries(db, period.period_id)
    except recon_service.ReconciliationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await recon_service.build_page(db, period)


@router.post("/post-equity-rollup")
async def post_equity_rollup(
    db: DbSession,
    period: ExistingPeriod,
) -> ReconcilePageResponse:
    try:
        await recon_service.post_equity_rollup(db, period.period_id)
    except recon_service.ReconciliationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await recon_service.build_page(db, period)
