from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.schemas.account import AccountCreate, AccountRead, AccountUpdate
from app.services import account as account_service

router = APIRouter(prefix="/accounts", tags=["accounts"], dependencies=[Depends(get_current_user_id)])


@router.get("")
async def list_accounts(
    db: DbSession,
    include_inactive: bool = Query(
        default=False, description="Include archived (is_active=False) accounts."
    ),
) -> list[AccountRead]:
    accounts = await account_service.list_accounts(db, include_inactive=include_inactive)
    return [AccountRead.model_validate(a) for a in accounts]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_account(
    db: DbSession,
    body: AccountCreate,
) -> AccountRead:
    try:
        account = await account_service.create_account(db, body)
    except account_service.AccountExistsError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await db.commit()
    return AccountRead.model_validate(account)


@router.patch("/{account_code}")
async def update_account(
    db: DbSession,
    account_code: int,
    body: AccountUpdate,
) -> AccountRead:
    try:
        account = await account_service.update_account(db, account_code, body)
    except account_service.AccountHasOpenActivityError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await db.commit()
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    return AccountRead.model_validate(account)
