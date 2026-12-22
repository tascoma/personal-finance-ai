"""Changes to the books, for the chat agent. Every tool here needs the user's approval: a call
pauses the run, and the tool runs only once they approve its card."""

from typing import Annotated

from pydantic import Field
from pydantic_ai import ModelRetry, RunContext, Tool
from pydantic_ai.toolsets import FunctionToolset

from app.agents.deps import ChatDeps
from app.services import account as account_service
from app.services import books, changes
from app.tools.books import AccountCode


async def create_account(
    ctx: RunContext[ChatDeps],
    account_code: AccountCode,
    name: Annotated[str, Field(min_length=2, max_length=60)],
    account_type: books.SuggestedType,
    category: Annotated[str, Field(min_length=2, max_length=60)],
    reason: Annotated[str, Field(min_length=10, max_length=300)],
) -> str:
    """Add an account to the chart. The user sees a card with these values and approves or denies
    it; nothing is added before that. Propose one account at a time.

    Args:
        account_code: The code from suggest_account.
        name: The name from suggest_account.
        account_type: The type from suggest_account.
        category: The category from suggest_account.
        reason: Why the account is worth adding, in one or two plain sentences to the user, with
            any figures you found. Shown on the card.
    """
    try:
        await changes.create_account(ctx.deps.db, account_code, name, account_type, category)
    except (books.BooksError, account_service.AccountExistsError) as exc:
        raise ModelRetry(str(exc)) from exc
    return f"Approved by the user, and added as {account_code}."


async def _check_account(
    ctx: RunContext[ChatDeps],
    account_code: int,
    name: str,
    account_type: books.SuggestedType,
    category: str,
    reason: str,
) -> None:
    """Runs before the card is shown, so the user is never asked to approve what can't be done."""
    try:
        await books.check_account(ctx.deps.db, account_code, name, account_type, category)
    except books.BooksError as exc:
        raise ModelRetry(str(exc)) from exc


# Sequential: the tools share the request's database session (see ChatDeps).
changes_toolset: FunctionToolset[ChatDeps] = FunctionToolset(
    [
        Tool(
            create_account,
            requires_approval=True,
            args_validator=_check_account,
            require_parameter_descriptions=True,
            sequential=True,
        )
    ],
    id="changes",
    sequential=True,
)
