"""Read-only lookups in the books, for the chat agent. The docstrings and argument names are
what the model sees."""

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import date
from typing import Annotated

from pydantic import Field
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.toolsets import FunctionToolset

from app.agents.deps import ChatDeps
from app.services import books
from app.workflows import close

AccountCode = Annotated[int, Field(ge=100000, le=999999)]
Month = Annotated[str, Field(pattern=r"^20\d\d-(0[1-9]|1[0-2])$")]


@dataclass(frozen=True)
class CloseStepInfo:
    step: str
    done: bool
    blocked_reason: str | None


@dataclass(frozen=True)
class CloseStatus:
    month: str
    status: str
    current_step: str
    steps: list[CloseStepInfo]


def _day(month: str) -> date:
    return date.fromisoformat(f"{month}-01")


async def _answer[T](lookup: Awaitable[T]) -> T:
    try:
        return await lookup
    except books.BooksError as exc:
        raise ModelRetry(str(exc)) from exc


async def list_accounts(ctx: RunContext[ChatDeps]) -> list[books.AccountInfo]:
    """The chart of accounts: every account's code, name, type and category."""
    return await books.accounts(ctx.deps.db)


async def suggest_account(
    ctx: RunContext[ChatDeps],
    name: Annotated[str, Field(min_length=2, max_length=60)],
    account_type: books.SuggestedType,
    category: Annotated[str, Field(min_length=2, max_length=60)],
) -> books.AccountSuggestion:
    """Work out a new account that fits the chart: a free code, its normal balance, and the
    accounts already in its category. Creates nothing: create_account does, once the user approves.

    Args:
        name: The account's name, in the style of the others, such as "Pet Care".
        account_type: Expense for a kind of purchase.
        category: A category from list_accounts, or a new one if none fits.
    """
    return await _answer(books.suggest_account(ctx.deps.db, name, account_type, category))


async def list_periods(ctx: RunContext[ChatDeps]) -> list[books.PeriodInfo]:
    """Every month in the books, newest first, and whether it's open or closed."""
    return await books.periods(ctx.deps.db)


async def income_statement(
    ctx: RunContext[ChatDeps], from_month: Month, to_month: Month
) -> books.IncomeReport:
    """Income and spending over a range of months, by category and account, with net income.
    The place to look for what was earned, or spent on a category.

    Args:
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM. The same as from_month for one month.
    """
    return await _answer(
        books.income_statement(ctx.deps.db, _day(from_month), _day(to_month))
    )


async def balance_sheet(ctx: RunContext[ChatDeps], as_of_month: Month) -> books.BalanceReport:
    """What is owned and owed at the end of a month: every asset and liability account's
    balance, and net worth. To see why net worth changed, compare two months.

    Args:
        as_of_month: The month, as YYYY-MM.
    """
    return await _answer(books.balance_sheet(ctx.deps.db, _day(as_of_month)))


async def cash_flow(
    ctx: RunContext[ChatDeps], from_month: Month, to_month: Month
) -> books.CashFlowReport:
    """Where cash came from and went over a range of months: operating, investing (moves to and
    from investments and property) and financing (loans), with cash at the start and end.

    Args:
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM.
    """
    return await _answer(books.cash_flow(ctx.deps.db, _day(from_month), _day(to_month)))


async def where_net_income_went(
    ctx: RunContext[ChatDeps], from_month: Month, to_month: Month
) -> books.NetIncomeReport:
    """What became of net income over a range of months: put into investments and other assets,
    used to pay down debt, or left in cash. The parts add up to net income, and market gains are
    left out. The place to look for how much was saved. Opening balances are left out too.

    Args:
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM.
    """
    return await _answer(books.net_income_uses(ctx.deps.db, _day(from_month), _day(to_month)))


async def retirement_savings_rate(
    ctx: RunContext[ChatDeps], from_month: Month, to_month: Month
) -> books.RetirementReport:
    """The retirement savings rate the dashboard shows: the user's own contributions to
    retirement accounts as a share of salary and bonus, over closed months. The employer match is
    given apart.

    Args:
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM.
    """
    return await _answer(books.retirement_savings(ctx.deps.db, _day(from_month), _day(to_month)))


async def net_worth_trend(
    ctx: RunContext[ChatDeps], months: Annotated[int, Field(ge=1, le=60)]
) -> list[books.NetWorthMonth]:
    """Assets, liabilities and net worth at the end of each recent month, oldest first, up to
    the latest closed month.

    Args:
        months: How many months to return.
    """
    return await books.net_worth_trend(ctx.deps.db, months)


async def account_activity(
    ctx: RunContext[ChatDeps], account_code: AccountCode, from_month: Month, to_month: Month
) -> books.AccountActivity:
    """One account month by month: how much it changed, and its balance at each month's end.
    For an expense account the change is the amount spent; for a credit card or loan a
    positive change means more was owed. An opening balance is given apart. Use it for a trend or an average.

    Args:
        account_code: The six-digit code, from list_accounts.
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM.
    """
    return await _answer(
        books.account_activity(ctx.deps.db, account_code, _day(from_month), _day(to_month))
    )


async def search_transactions(
    ctx: RunContext[ChatDeps],
    from_month: Month,
    to_month: Month,
    text: Annotated[str, Field(min_length=2, max_length=80)] | None = None,
    account_code: AccountCode | None = None,
) -> books.SearchResult:
    """Posted transactions by merchant or description, by account, or both, newest first.
    Shows the first 25; match_count and totals_by_account cover every match. With an
    account_code, each entry's amount is that account's change; without, the entry's size.

    Args:
        from_month: The first month, as YYYY-MM.
        to_month: The last month, as YYYY-MM.
        text: Words the description must contain, such as a merchant's name. All must match, so
            use the fewest that identify it.
        account_code: Only transactions that touch this account.
    """
    return await _answer(
        books.search(ctx.deps.db, _day(from_month), _day(to_month), text, account_code)
    )


async def pending_transactions(ctx: RunContext[ChatDeps], month: Month) -> books.PendingRows:
    """Statement rows from a month that aren't in the books yet, because they still need review
    or posting. No report includes them.

    Args:
        month: The month, as YYYY-MM.
    """
    return await _answer(books.pending_transactions(ctx.deps.db, _day(month)))


async def close_status(ctx: RunContext[ChatDeps], month: Month) -> CloseStatus:
    """How far a month's close has got: each step, whether it's done and what blocks it.

    Args:
        month: The month, as YYYY-MM.
    """
    period = await _answer(books.period_for(ctx.deps.db, _day(month)))
    state = await close.get_state(ctx.deps.db, period)
    # The reasons can name accounts and statement rows.
    reasons = await books.safe_texts(ctx.deps.db, [s.blocked_reason or "" for s in state.steps])
    return CloseStatus(
        month=month,
        status=period.status,
        current_step=state.current_step,
        steps=[
            CloseStepInfo(s.key, s.done, reason or None)
            for s, reason in zip(state.steps, reasons, strict=True)
        ],
    )


# Sequential: the tools share the request's database session (see ChatDeps).
books_toolset: FunctionToolset[ChatDeps] = FunctionToolset(
    [
        list_accounts,
        suggest_account,
        list_periods,
        income_statement,
        balance_sheet,
        cash_flow,
        where_net_income_went,
        retirement_savings_rate,
        net_worth_trend,
        account_activity,
        search_transactions,
        pending_transactions,
        close_status,
    ],
    id="books",
    require_parameter_descriptions=True,
    sequential=True,
)
