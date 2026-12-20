"""What the app passes to an agent run. Tools read it as `ctx.deps`.

The model never sees these values and can't change them, so anything that decides which data a
tool touches belongs here, not in a tool's arguments.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class PeriodDeps:
    # The request's session. An `AsyncSession` can't be shared between tasks, so a toolset
    # that uses it is `sequential=True`: tools from one model response then run one at a time.
    db: AsyncSession
    # The period being worked on. Filter every query a tool makes by it.
    period_id: uuid.UUID
