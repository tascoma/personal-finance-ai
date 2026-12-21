"""Posting history for the classifier. The docstrings and argument names are what the model sees."""

from typing import Annotated

from pydantic import Field
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from app.agents.deps import ClassifierDeps
from app.services import mask
from app.services.history import PastClassification


async def past_classifications(
    ctx: RunContext[ClassifierDeps],
    merchant: Annotated[str, Field(min_length=2, max_length=80)],
) -> list[PastClassification]:
    """How descriptions containing this merchant were posted in earlier months, newest first.

    Args:
        merchant: The merchant or payee name from the description, without reference
            numbers, store numbers or dates, e.g. "AMAZON MKTPL" or "SHELL OIL".
    """
    return ctx.deps.history.search(mask.restore(merchant, ctx.deps.aliases))


# What an agent registers, with `toolsets=[history_toolset]`. Reads memory, not the database,
# so its calls can run in parallel.
history_toolset: FunctionToolset[ClassifierDeps] = FunctionToolset(
    [past_classifications],
    id="history",
    require_parameter_descriptions=True,
)
