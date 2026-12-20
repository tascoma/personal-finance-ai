import uuid

from fastapi import HTTPException, status

from app.dependencies.db import DbSession
from app.models.period import Period
from app.services.period import get_period


async def get_period_or_404(
    period_id: uuid.UUID,
    db: DbSession,
) -> Period:
    """Resolve the `{period_id}` path parameter, 404ing if it doesn't exist.

    Nine route handlers opened with the same three-line lookup-and-raise. As a
    dependency it also runs before the handler body, so a request for a missing
    period no longer does any of the handler's other work first.
    """
    period = await get_period(db, period_id)
    if period is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Period not found"
        )
    return period
