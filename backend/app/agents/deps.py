"""What the app passes to an agent run. Tools read it as `ctx.deps`.

The model never sees these values and can't change them, so anything that decides which data a
tool touches belongs here, not in a tool's arguments.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.history import History
from app.services.mask import Aliases


@dataclass(frozen=True)
class PeriodDeps:
    # The request's session. An `AsyncSession` can't be shared between tasks, so a toolset
    # that uses it is `sequential=True`: tools from one model response then run one at a time.
    db: AsyncSession
    # The period being worked on. Filter every query a tool makes by it.
    period_id: uuid.UUID


@dataclass(frozen=True)
class ChatDeps:
    # The request's session, shared by sequential tools, as in `PeriodDeps`.
    db: AsyncSession
    # The month of the page the chat was opened on, if it's a month's page. The assistant
    # answers about any month, so this only says what "this month" means.
    page_month: date | None = None


@dataclass(frozen=True)
class ClassifierDeps:
    # Posted history, loaded and scrubbed once per run. Data, not a session: the classifier's
    # batches run concurrently, and an `AsyncSession` can't be shared between tasks.
    history: History
    # The tool masks nothing itself (`history` is masked when loaded); it restores the merchant
    # the model asks for, so the search runs on real descriptions.
    aliases: Aliases = ()
