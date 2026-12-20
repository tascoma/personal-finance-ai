import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, status

from app.dependencies.db import DbSession
from app.models.period import Period
from app.services import period as period_service


async def existing_period(period_id: uuid.UUID, db: DbSession) -> Period:
    """Look the `{period_id}` up before the handler runs, so a bad id is a plain 404."""
    period = await period_service.get_period(db, period_id)
    if period is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Period not found")
    return period


# Use in a route as: async def handler(period: ExistingPeriod): ...
ExistingPeriod = Annotated[Period, Depends(existing_period)]
