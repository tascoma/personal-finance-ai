"""Account service — chart-of-accounts CRUD."""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.schemas.account import AccountCreate, AccountUpdate

logger = logging.getLogger(__name__)


class AccountExistsError(Exception):
    """Raised when creating an account whose code is already taken."""


class AccountHasOpenActivityError(Exception):
    """Raised when archiving an account that has activity in a non-closed period."""


async def list_accounts(db: AsyncSession, *, include_inactive: bool = False) -> list[Account]:
    stmt = select(Account).order_by(Account.account_code)
    if not include_inactive:
        stmt = stmt.where(Account.is_active.is_(True))
    result = await db.scalars(stmt)
    return list(result.all())


async def create_account(db: AsyncSession, body: AccountCreate) -> Account:
    if await db.get(Account, body.account_code) is not None:
        raise AccountExistsError(f"Account code {body.account_code} already exists")
    account = Account(**body.model_dump())
    db.add(account)
    await db.commit()
    await db.refresh(account)
    logger.info("Created account %d (%s)", account.account_code, account.account_name)
    return account


async def update_account(
    db: AsyncSession, account_code: int, body: AccountUpdate
) -> Account | None:
    """Apply a partial update. Returns None if the account doesn't exist."""
    account = await db.get(Account, account_code)
    if account is None:
        return None
    updates = body.model_dump(exclude_unset=True)

    # Archiving an account that still has activity in a non-closed period would
    # leave that balance out of the period close (the close sweep filters on
    # is_active). Block it until the period is closed.
    if updates.get("is_active") is False:
        open_activity = await db.scalar(
            select(JournalLine.account_code)
            .join(JournalEntry, JournalLine.entry_id == JournalEntry.entry_id)
            .join(Period, JournalEntry.period_id == Period.period_id)
            .where(JournalLine.account_code == account_code, Period.status != "closed")
            .limit(1)
        )
        if open_activity is not None:
            raise AccountHasOpenActivityError(
                "Cannot archive an account with activity in an open period; close the period first."
            )

    for field, value in updates.items():
        setattr(account, field, value)
    await db.commit()
    await db.refresh(account)
    logger.info("Updated account %d: %s", account_code, ", ".join(updates) or "(no changes)")
    return account
