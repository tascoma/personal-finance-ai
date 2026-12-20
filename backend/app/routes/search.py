from fastapi import APIRouter, Depends, Query

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.search import SearchResponse
from app.services import search as search_service

router = APIRouter(tags=["search"], dependencies=[Depends(get_current_user_id)])


@router.get("/search")
async def global_search(
    db: DbSession,
    q: str = Query(min_length=1, max_length=100),
    limit_per_type: int = Query(default=6, ge=1, le=20),
) -> SearchResponse:
    return await search_service.global_search(db, q, limit_per_type)
