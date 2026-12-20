from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.databases.session import SessionLocal


async def get_db() -> AsyncIterator[AsyncSession]:
    """Yield one session per request. Services flush; the route handler calls `await db.commit()` once to save changes."""
    async with SessionLocal() as session:
        yield session


# Use in a route as: async def handler(db: DbSession): ...
DbSession = Annotated[AsyncSession, Depends(get_db)]
