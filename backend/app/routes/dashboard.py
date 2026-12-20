import logging
import uuid

from fastapi import APIRouter, Depends, Query

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.api_responses import DashboardResponse
from app.services import dashboard as dashboard_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["dashboard"], dependencies=[Depends(get_current_user_id)])


@router.get("/dashboard")
async def get_dashboard(
    db: DbSession,
    year: int | None = Query(None),
    period_id: uuid.UUID | None = Query(None),
    from_period_id: uuid.UUID | None = Query(None),
    to_period_id: uuid.UUID | None = Query(None),
) -> DashboardResponse:
    return await dashboard_service.build_dashboard(
        db,
        year=year,
        period_id=period_id,
        from_period_id=from_period_id,
        to_period_id=to_period_id,
    )
