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


async def open_period(period: Annotated[Period, Depends(existing_period)]) -> Period:
    """The period, refused with a 400 if it's closed: a closed period can't be changed."""
    if period.status == "closed":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Period is closed; reopen it to make changes")
    return period


# Use in a route as: async def handler(period: ExistingPeriod): ...
ExistingPeriod = Annotated[Period, Depends(existing_period)]
# For routes that change a period's data: async def handler(period: OpenPeriod): ...
OpenPeriod = Annotated[Period, Depends(open_period)]
