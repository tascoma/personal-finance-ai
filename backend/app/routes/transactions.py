import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies.auth import get_current_user_id
from app.dependencies.db import DbSession
from app.dependencies.period import OpenPeriod, open_period
from app.models.raw_transaction import RawTransaction
from app.schemas.api_responses import (
    AccountCodeRequest,
    CountResult,
    ManualTransactionBatch,
    OperationResult,
)
from app.schemas.raw_transaction import RawTransactionRead
from app.services import transaction as transaction_service
from app.services import transfers as transfers_service

router = APIRouter(prefix="/periods/{period_id}/transactions", tags=["transactions"], dependencies=[Depends(get_current_user_id)])


def _found(txn: RawTransaction | None) -> RawTransactionRead:
    if txn is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return RawTransactionRead.model_validate(txn)


@router.get("")
async def list_transactions(
    db: DbSession,
    period_id: uuid.UUID,
    limit: int | None = Query(default=None, ge=1, description="Max rows to return; omit for all."),
    offset: int = Query(default=0, ge=0),
) -> list[RawTransactionRead]:
    txns = await transaction_service.list_transactions(db, period_id, limit, offset)
    return [RawTransactionRead.model_validate(t) for t in txns]


@router.post("", status_code=status.HTTP_201_CREATED)
async def add_manual_transactions(
    db: DbSession,
    period_id: uuid.UUID,
    body: ManualTransactionBatch,
    period: OpenPeriod,
) -> list[RawTransactionRead]:
    try:
        txns = await transaction_service.add_manual_transactions(db, period, body)
    except transaction_service.TransactionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return [RawTransactionRead.model_validate(t) for t in txns]


@router.post("/{txn_id}/approve", dependencies=[Depends(open_period)])
async def approve_transaction(
    db: DbSession,
    period_id: uuid.UUID,
    txn_id: uuid.UUID,
) -> RawTransactionRead:
    txn = await transaction_service.set_status(db, period_id, txn_id, "approved")
    await db.commit()
    return _found(txn)


@router.post("/{txn_id}/unapprove", dependencies=[Depends(open_period)])
async def unapprove_transaction(
    db: DbSession,
    period_id: uuid.UUID,
    txn_id: uuid.UUID,
) -> RawTransactionRead:
    txn = await transaction_service.set_status(db, period_id, txn_id, "staged")
    await db.commit()
    return _found(txn)


@router.post("/{txn_id}/unmatch", dependencies=[Depends(open_period)])
async def unmatch_transaction(
    db: DbSession,
    period_id: uuid.UUID,
    txn_id: uuid.UUID,
) -> RawTransactionRead:
    """Undo a transfer match: the bank row is then classified and posted like any other."""
    txn = await transfers_service.unmatch(db, period_id, txn_id)
    if txn is None:
        raise HTTPException(status_code=404, detail="Matched transaction not found")
    await db.commit()
    return RawTransactionRead.model_validate(txn)


@router.delete("/{txn_id}", dependencies=[Depends(open_period)])
async def reject_transaction(
    db: DbSession,
    period_id: uuid.UUID,
    txn_id: uuid.UUID,
) -> OperationResult:
    if not await transaction_service.reject_transaction(db, period_id, txn_id):
        raise HTTPException(status_code=404, detail="Transaction not found")
    await db.commit()
    return OperationResult(ok=True)


@router.post("/approve-all-staged", dependencies=[Depends(open_period)])
async def approve_all_staged(
    db: DbSession,
    period_id: uuid.UUID,
) -> CountResult:
    count = await transaction_service.approve_all_staged(db, period_id)
    await db.commit()
    return CountResult(count=count)


@router.post("/unapprove-all", dependencies=[Depends(open_period)])
async def unapprove_all(
    db: DbSession,
    period_id: uuid.UUID,
) -> CountResult:
    count = await transaction_service.unapprove_all(db, period_id)
    await db.commit()
    return CountResult(count=count)


@router.post("/reject-all-staged", dependencies=[Depends(open_period)])
async def reject_all_staged(
    db: DbSession,
    period_id: uuid.UUID,
) -> CountResult:
    count = await transaction_service.reject_all_staged(db, period_id)
    await db.commit()
    return CountResult(count=count)


@router.post("/clear-all", dependencies=[Depends(open_period)])
async def clear_all_transactions(
    db: DbSession,
    period_id: uuid.UUID,
) -> CountResult:
    count = await transaction_service.clear_all_transactions(db, period_id)
    await db.commit()
    return CountResult(count=count)


@router.patch("/{txn_id}/account", dependencies=[Depends(open_period)])
async def update_transaction_account(
    db: DbSession,
    period_id: uuid.UUID,
    txn_id: uuid.UUID,
    body: AccountCodeRequest,
) -> RawTransactionRead:
    try:
        txn = await transaction_service.update_account(db, period_id, txn_id, body.account_code)
    except transaction_service.TransactionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await db.commit()
    return _found(txn)
