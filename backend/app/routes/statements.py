import logging
import uuid

from fastapi import APIRouter, Depends, Query

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.api_responses import (
    BalanceSheetPivotResponse,
    CashflowStatementResponse,
    IncomeStatementResponse,
)
from app.services import statements as stmt_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/statements", tags=["statements"], dependencies=[Depends(get_current_user_id)])


@router.get("/balance-sheet")
async def get_balance_sheet_pivot(
    db: DbSession,
) -> BalanceSheetPivotResponse:
    return await stmt_service.build_balance_sheet_pivot(db)


@router.get("/income")
async def get_income_statement(
    db: DbSession,
    period_id: uuid.UUID | None = Query(None),
    year: int | None = Query(None),
) -> IncomeStatementResponse:
    return await stmt_service.build_income_statement(db, period_id, year)


@router.get("/cashflow")
async def get_cashflow_statement(
    db: DbSession,
    period_id: uuid.UUID | None = Query(None),
    year: int | None = Query(None),
) -> CashflowStatementResponse:
    return await stmt_service.build_cashflow(db, period_id, year)
