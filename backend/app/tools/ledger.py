"""Ledger lookups for the reconciliation agent. The docstrings and argument names are what the model sees."""

from typing import Annotated

from pydantic import Field
from pydantic_ai import RunContext
from pydantic_ai.toolsets import FunctionToolset

from app.agents.deps import PeriodDeps
from app.services import account_activity
from app.services.account_activity import AccountDocument, LedgerLine, UnpostedTransaction

AccountCode = Annotated[int, Field(ge=100000, le=999999)]


async def ledger_lines(ctx: RunContext[PeriodDeps], account_code: AccountCode) -> list[LedgerLine]:
    """Every journal line posted to an account this period, oldest first.

    Args:
        account_code: The six-digit account code from the gap.
    """
    return await account_activity.account_ledger_lines(ctx.deps.db, ctx.deps.period_id, account_code)


async def unposted_transactions(
    ctx: RunContext[PeriodDeps], account_code: AccountCode
) -> list[UnpostedTransaction]:
    """Statement rows for an account this period that were never posted to the ledger:
    still staged, approved but not posted, or rejected. Amounts are signed: positive is money in.

    Args:
        account_code: The six-digit account code from the gap.
    """
    return await account_activity.account_unposted_transactions(
        ctx.deps.db, ctx.deps.period_id, account_code
    )


async def account_documents(
    ctx: RunContext[PeriodDeps], account_code: AccountCode
) -> list[AccountDocument]:
    """The documents uploaded for an account this period: type, parse status, how many rows
    each produced and their net amount, and the balance the statement printed, if any.
    No documents, or one that isn't `complete`, can mean a statement is missing.

    Args:
        account_code: The six-digit account code from the gap.
    """
    return await account_activity.account_documents(ctx.deps.db, ctx.deps.period_id, account_code)


# What an agent registers, with `toolsets=[ledger_toolset]`. Add a new lookup here only.
# Sequential: the tools share the request's database session (see PeriodDeps).
ledger_toolset: FunctionToolset[PeriodDeps] = FunctionToolset(
    [ledger_lines, unposted_transactions, account_documents],
    id="ledger",
    require_parameter_descriptions=True,
    sequential=True,
)
