import uuid

from fastapi import APIRouter, Depends, HTTPException, status

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.term import AliasCreate, TermCreate, TermRead
from app.services import term as term_service

router = APIRouter(prefix="/terms", tags=["terms"], dependencies=[Depends(get_current_user_id)])


@router.get("")
async def list_terms(db: DbSession) -> list[TermRead]:
    return [TermRead.from_term(t) for t in await term_service.list_terms(db)]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_term(db: DbSession, body: TermCreate) -> TermRead:
    try:
        term = await term_service.add(db, body.term)
    except term_service.TermRejected as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except term_service.TermExists as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await db.commit()
    return TermRead.from_term(term)


@router.post("/aliases", status_code=status.HTTP_201_CREATED)
async def create_alias(db: DbSession, body: AliasCreate) -> TermRead:
    try:
        term = await term_service.add_alias(db, body.name, body.alias)
    except term_service.TermRejected as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except term_service.TermExists as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await db.commit()
    return TermRead.from_term(term)


@router.delete("/{term_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_term(db: DbSession, term_id: uuid.UUID) -> None:
    if not await term_service.delete(db, term_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Term not found")
    await db.commit()
