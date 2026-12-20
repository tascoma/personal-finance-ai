from fastapi import APIRouter, Depends

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.api_responses import LedgerResponse
from app.services import ledger as ledger_service

router = APIRouter(tags=["ledger"], dependencies=[Depends(get_current_user_id)])


@router.get("/ledger")
async def get_ledger(
    db: DbSession,
) -> LedgerResponse:
    return await ledger_service.get_ledger(db)
