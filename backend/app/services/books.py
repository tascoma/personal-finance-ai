"""The books, as the assistant reads them: accounts, reports, transactions and closes, by month.

Read by the chat agent's tools (`app/tools/books.py`). Figures come from the same functions as
the app's own pages. Results are small, and every text in them is scrubbed and masked here, so
any caller gets text that is safe to send to a model.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.account import Account
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.schemas.account import AccountCreate
from app.services import account as account_service
from app.services import dashboard, mask, scrub, statements
from app.services import period as period_service
from app.services import term as term_service

SEARCH_LIMIT = 25
PENDING_LIMIT = 50
MAX_MONTHS = 60
_ZERO = Decimal("0")

# The types the assistant may suggest an account for, and the first digit of their codes.
# Equity and memo accounts are the app's own plumbing.
SuggestedType = Literal["Asset", "Liability", "Income", "Expense"]
_FIRST_DIGIT: dict[SuggestedType, int] = {"Asset": 1, "Liability": 2, "Income": 4, "Expense": 5}


class BooksError(ValueError):
    """The question can't be answered as asked; the message tells the model what to change."""


@dataclass(frozen=True)
class AccountInfo:
    code: int
    name: str
    type: str
    category: str
    is_active: bool


@dataclass(frozen=True)
class AccountSuggestion:
    """A new account that would fit the chart. Nothing is created."""

    code: int
    name: str
    type: str
    category: str
    is_new_category: bool
    normal_balance: str
    same_category: list[AccountInfo]  # what is there already, to check for an overlap


@dataclass(frozen=True)
class Months:
    """The months a result covers."""

    closed: list[str]
    open: list[str]  # not closed yet, so their figures can still change
    missing: list[str]  # asked for, but not in the books


@dataclass(frozen=True)
class Line:
    code: int
    name: str
    amount: Decimal


@dataclass(frozen=True)
class Section:
    category: str
    total: Decimal
    accounts: list[Line]


@dataclass(frozen=True)
class IncomeReport:
    months: Months
    total_income: Decimal
    total_expenses: Decimal
    net_income: Decimal
    unrealized_gains: Decimal  # market movement, not part of net income
    income: list[Section]
    expenses: list[Section]


@dataclass(frozen=True)
class BalanceReport:
    as_of: str
    is_closed: bool
    total_assets: Decimal
    total_liabilities: Decimal
    net_worth: Decimal
    assets: list[Section]
    liabilities: list[Section]


@dataclass(frozen=True)
class CashFlowReport:
    months: Months
    beginning_cash: Decimal
    operating: Decimal
    investing: Decimal
    financing: Decimal
    net_change: Decimal
    ending_cash: Decimal
    investing_accounts: list[Line]
    financing_accounts: list[Line]


@dataclass(frozen=True)
class Use:
    code: int
    name: str
    category: str
    amount: Decimal
    from_cash: Decimal
    without_cash: Decimal  # never passed through cash, like vested stock or an employer match


@dataclass(frozen=True)
class NetIncomeReport:
    """net_income = total_saved + total_debt_paid_down - card_balances_increase + cash_change
    - added_through_equity + unexplained"""

    months: Months
    net_income: Decimal
    total_saved: Decimal
    saved_percent: int | None  # of net income; None when there was none to save
    total_debt_paid_down: Decimal
    saved_and_debt_percent: int | None  # can pass 100: cash or cards covered the rest
    card_balances_increase: Decimal  # spending not paid for yet; negative if cards were paid down
    cash_change: Decimal
    added_through_equity: Decimal  # money recorded straight into equity, not income
    unexplained: Decimal
    opening_balances_left_out: bool  # the range has the month the books started with them
    saved: list[Use]
    debt_paid_down: list[Line]
    cards: list[Line]  # negative: more is owed than before


@dataclass(frozen=True)
class RetirementReport:
    """rate_percent = own_contributions / salary_and_bonus, as on the dashboard"""

    months: Months  # open months are left out
    rate_percent: Decimal | None
    own_contributions: Decimal
    salary_and_bonus: Decimal
    employer_match: Decimal  # not in the rate
    by_account: list[Line]


@dataclass(frozen=True)
class NetWorthMonth:
    month: str
    assets: Decimal
    liabilities: Decimal
    net_worth: Decimal


@dataclass(frozen=True)
class ActivityMonth:
    month: str
    change: Decimal
    balance: Decimal | None  # at the month's end; None for income and expenses


@dataclass(frozen=True)
class AccountActivity:
    account: AccountInfo
    months: Months
    opening_balance: Decimal  # brought in when the books started; in balances, not in changes
    total_change: Decimal
    by_month: list[ActivityMonth]


@dataclass(frozen=True)
class FoundEntry:
    date: date
    description: str
    amount: Decimal
    debited: list[str]
    credited: list[str]


@dataclass(frozen=True)
class SearchResult:
    months: Months
    match_count: int
    totals_by_account: list[Line]  # over every match, not only the entries shown
    entries: list[FoundEntry]
    not_shown: int


@dataclass(frozen=True)
class PendingRow:
    date: date
    description: str
    amount: Decimal  # signed: positive = money in, negative = money out
    status: str  # staged or approved
    suggested_account: str | None


@dataclass(frozen=True)
class PendingRows:
    month: str
    count: int
    rows: list[PendingRow]
    not_shown: int


@dataclass(frozen=True)
class PeriodInfo:
    month: str
    status: str  # open or closed


# ── months and masking ───────────────────────────────────────────────────────


def _label(day: date) -> str:
    return f"{day:%Y-%m}"


async def _months(db: AsyncSession, first: date, last: date) -> tuple[Months, list[Period]]:
    """The periods from one month to another, and which of the months are open or missing."""
    count = (last.year - first.year) * 12 + last.month - first.month + 1
    if count < 1:
        raise BooksError("The first month is after the last one.")
    if count > MAX_MONTHS:
        raise BooksError(f"Ask for at most {MAX_MONTHS} months.")
    wanted = [
        date(first.year + (first.month - 1 + i) // 12, (first.month - 1 + i) % 12 + 1, 1)
        for i in range(count)
    ]
    periods = list(
        await db.scalars(
            select(Period).where(Period.period_start.in_(wanted)).order_by(Period.period_start)
        )
    )
    have = {p.period_start for p in periods}
    return (
        Months(
            closed=[_label(p.period_start) for p in periods if p.status == "closed"],
            open=[_label(p.period_start) for p in periods if p.status != "closed"],
            missing=[_label(m) for m in wanted if m not in have],
        ),
        periods,
    )


async def period_for(db: AsyncSession, month: date) -> Period:
    period = await db.scalar(select(Period).where(Period.period_start == month))
    if period is None:
        raise BooksError(f"{_label(month)} isn't in the books. Call list_periods for the months that are.")
    return period


class _Private:
    """Makes text safe for a model. Account names come from the user's chart, so they're only
    masked; descriptions derive from statements and are scrubbed too."""

    def __init__(
        self, names: Sequence[str], terms: list[scrub.PrivateTerm], aliases: mask.Aliases
    ) -> None:
        self._keep, self._terms, self._aliases = names, terms, aliases

    def name(self, text: str) -> str:
        return mask.for_llm(text, self._aliases)

    def text(self, text: str) -> str:
        scrubbed, _ = scrub.for_llm(
            text, "description", keep_terms=self._keep, redact_terms=self._terms
        )
        return self.name(scrubbed)

    def restore(self, text: str) -> str:
        return mask.restore(text, self._aliases)

    def info(self, account: Account) -> AccountInfo:
        return AccountInfo(
            account.account_code,
            self.name(account.account_name),
            account.account_type,
            account.sub_category,
            account.is_active,
        )

    def lines(self, lines: Sequence[statements.StatementLine]) -> list[Line]:
        return [Line(ln.account_code, self.name(ln.account_name), ln.amount) for ln in lines]

    def sections(self, sections: Sequence[statements.StatementSection]) -> list[Section]:
        return [Section(s.label, s.subtotal, self.lines(s.lines)) for s in sections]


async def _private(db: AsyncSession) -> _Private:
    names = list(await db.scalars(select(Account.account_name)))
    return _Private(names, await term_service.load(db), await term_service.load_aliases(db))


async def _account(db: AsyncSession, code: int) -> Account:
    account = await db.get(Account, code)
    if account is None:
        raise BooksError(f"No account has the code {code}. Call list_accounts for the codes.")
    return account


# ── lookups ──────────────────────────────────────────────────────────────────


async def accounts(db: AsyncSession) -> list[AccountInfo]:
    private = await _private(db)
    return [private.info(a) for a in await account_service.list_accounts(db, include_inactive=True)]


def _next_code(chart: Sequence[Account], kind: SuggestedType, category: str) -> int:
    """The next free code beside the category's other accounts, or at the start of a new block.

    Codes run 5 20 1 01: type, group, block, number. A category can have a stray account in
    another block, so the block that holds most of it wins.
    """
    first = _FIRST_DIGIT[kind] * 100_000
    taken = {a.account_code for a in chart if first <= a.account_code < first + 100_000}
    siblings = [
        a.account_code for a in chart if a.sub_category == category and a.account_code in taken
    ]
    if siblings:
        block = Counter(c // 100 for c in siblings).most_common(1)[0][0]
        code = max(c for c in taken if c // 100 == block) + 1
    else:
        code = (max(taken, default=first) // 10_000 + 1) * 10_000 + 101
    if code >= first + 100_000:  # no group left for a new category
        code = max(taken) + 1
    while code in taken:
        code += 1
    if code >= first + 100_000:
        raise BooksError(f"There are no free codes left for {kind} accounts.")
    return code


def _fit(
    chart: Sequence[Account], private: _Private, name: str, kind: SuggestedType, category: str
) -> tuple[str, str, list[Account]]:
    """A new account's name and category as they'd be saved, and the category's accounts."""
    name = " ".join(private.restore(name).split())
    category = " ".join(private.restore(category).split())
    if not name or not category:
        raise BooksError("Give a name and a category.")
    for a in chart:
        if a.account_name.casefold() == name.casefold():
            state = "is already in the chart" if a.is_active else "is archived and can be restored"
            raise BooksError(f"{private.name(a.account_name)} ({a.account_code}) {state}.")
    # Reports group by the exact text, so "food" must not become a second "Food".
    same = [
        a
        for a in chart
        if a.account_type == kind and a.sub_category.casefold() == category.casefold()
    ]
    return name, same[0].sub_category if same else category, same


def _normal_balance(kind: SuggestedType) -> Literal["debit", "credit"]:
    return "debit" if kind in ("Asset", "Expense") else "credit"


async def check_account(
    db: AsyncSession, code: int, name: str, kind: SuggestedType, category: str
) -> AccountCreate:
    """The account to create, with real names, or a `BooksError` if it doesn't fit the chart."""
    chart = await account_service.list_accounts(db, include_inactive=True)
    name, category, _ = _fit(chart, await _private(db), name, kind, category)
    if code // 100_000 != _FIRST_DIGIT[kind]:
        raise BooksError(f"{code} isn't a code for {kind} accounts. Call suggest_account for one.")
    if any(a.account_code == code for a in chart):
        raise BooksError(f"The code {code} is taken. Call suggest_account for a free one.")
    return AccountCreate(
        account_code=code,
        account_name=name,
        account_type=kind,
        sub_category=category,
        normal_balance=_normal_balance(kind),
    )


async def suggest_account(
    db: AsyncSession, name: str, kind: SuggestedType, category: str
) -> AccountSuggestion:
    """Where a new account would go in the chart: its code, category and normal balance."""
    private = await _private(db)
    chart = await account_service.list_accounts(db, include_inactive=True)
    name, category, same = _fit(chart, private, name, kind, category)
    return AccountSuggestion(
        code=_next_code(chart, kind, category),
        name=private.name(name),
        type=kind,
        category=category,
        is_new_category=not same,
        normal_balance=_normal_balance(kind),
        same_category=[private.info(a) for a in same],
    )


async def income_statement(db: AsyncSession, first: date, last: date) -> IncomeReport:
    months, periods = await _months(db, first, last)
    private = await _private(db)
    report = await statements.compute_income_statement(db, [p.period_id for p in periods], "")
    return IncomeReport(
        months=months,
        total_income=report.total_income,
        total_expenses=report.total_expenses,
        net_income=report.net_income,
        unrealized_gains=report.total_oci,
        income=private.sections(report.income),
        expenses=private.sections(report.expenses),
    )


async def balance_sheet(db: AsyncSession, as_of: date) -> BalanceReport:
    period = await period_for(db, as_of)
    through = await db.scalars(select(Period.period_id).where(Period.period_start <= as_of))
    private = await _private(db)
    report = await statements.compute_balance_sheet(db, list(through), "")
    return BalanceReport(
        as_of=_label(as_of),
        is_closed=period.status == "closed",
        total_assets=report.total_assets,
        total_liabilities=report.total_liabilities,
        net_worth=report.total_assets - report.total_liabilities,
        assets=private.sections(report.assets),
        liabilities=private.sections(report.liabilities),
    )


async def cash_flow(db: AsyncSession, first: date, last: date) -> CashFlowReport:
    months, periods = await _months(db, first, last)
    private = await _private(db)
    report = await statements.compute_cashflow(
        db, [p.period_id for p in periods], "", opening_as_beginning=True
    )
    return CashFlowReport(
        months=months,
        beginning_cash=report.beginning_cash,
        operating=report.operating_total,
        investing=report.investing_total,
        financing=report.financing_total,
        net_change=report.net_change_in_cash,
        ending_cash=report.ending_cash,
        investing_accounts=private.lines(report.investing),
        financing_accounts=private.lines(report.financing),
    )


async def net_income_uses(db: AsyncSession, first: date, last: date) -> NetIncomeReport:
    """Where the net income of these months went: savings, debt, cards and cash."""
    months, periods = await _months(db, first, last)
    private = await _private(db)
    found = await statements.compute_net_income_uses(db, [p.period_id for p in periods])

    def uses(rows: list[statements.NetIncomeUse]) -> list[Use]:
        return [
            Use(
                u.account.account_code,
                private.name(u.account.account_name),
                u.account.sub_category,
                u.amount,
                u.from_cash,
                u.amount - u.from_cash,
            )
            for u in rows
        ]

    def lines(rows: list[statements.NetIncomeUse]) -> list[Line]:
        return [
            Line(u.account.account_code, private.name(u.account.account_name), u.amount)
            for u in rows
        ]

    def total(rows: list[statements.NetIncomeUse]) -> Decimal:
        return sum((u.amount for u in rows), _ZERO)

    def percent(amount: Decimal) -> int | None:
        return round(100 * amount / found.net_income) if found.net_income > 0 else None

    saved, debt = total(found.saved), total(found.debt)
    return NetIncomeReport(
        months=months,
        net_income=found.net_income,
        total_saved=saved,
        saved_percent=percent(saved),
        total_debt_paid_down=debt,
        saved_and_debt_percent=percent(saved + debt),
        card_balances_increase=-total(found.cards),
        cash_change=found.cash_change,
        added_through_equity=found.equity_added,
        unexplained=found.unexplained,
        opening_balances_left_out=found.has_opening_balances,
        saved=uses(found.saved),
        debt_paid_down=lines(found.debt),
        cards=lines(found.cards),
    )


async def retirement_savings(db: AsyncSession, first: date, last: date) -> RetirementReport:
    """The dashboard's Retirement Savings Rate, over closed months only, as there."""
    months, periods = await _months(db, first, last)
    private = await _private(db)
    found = await dashboard.retirement_savings(
        db, [p.period_id for p in periods if p.status == "closed"]
    )
    pay = found.salary_and_bonus
    return RetirementReport(
        months=months,
        rate_percent=round(100 * found.total / pay, 1) if pay > 0 else None,
        own_contributions=found.total,
        salary_and_bonus=pay,
        employer_match=found.employer_match,
        by_account=[
            Line(a.account_code, private.name(a.account_name), amount)
            for a, amount in found.contributions
        ],
    )


async def net_worth_trend(db: AsyncSession, months: int) -> list[NetWorthMonth]:
    """The last `months` months, up to the latest closed one, oldest first."""
    pivot = await statements.compute_balance_sheet_pivot(db)
    points = [
        NetWorthMonth(_label(p.period_start), assets, liabilities, assets - liabilities)
        for p, assets, liabilities in zip(
            pivot.periods, pivot.total_assets, pivot.total_liabilities, strict=True
        )
    ]
    return points[-months:]


async def account_activity(
    db: AsyncSession, code: int, first: date, last: date
) -> AccountActivity:
    """An account's change in each month, signed by its normal balance: an expense account
    goes up when you spend, a credit card goes up when you charge to it."""
    account = await _account(db, code)
    months, periods = await _months(db, first, last)
    private = await _private(db)
    # Closing entries empty the income and expense accounts, which would hide the month.
    is_temporary = account.account_type in ("Income", "Expense")
    opening_entries = select(JournalLine.entry_id).where(
        JournalLine.account_code == get_settings().opening_balance_equity_account_code
    )
    is_opening = JournalEntry.is_closing.is_(False) & JournalEntry.entry_id.in_(opening_entries)
    query = (
        select(
            Period.period_start,
            is_opening,
            func.sum(JournalLine.debit_amount),
            func.sum(JournalLine.credit_amount),
        )
        .join(JournalEntry, JournalEntry.entry_id == JournalLine.entry_id)
        .join(Period, Period.period_id == JournalEntry.period_id)
        .where(JournalLine.account_code == code, Period.period_start <= last)
        .group_by(Period.period_start, is_opening)
    )
    if is_temporary:
        query = query.where(JournalEntry.is_closing.is_(False))
    changes: dict[date, Decimal] = {}
    opening: dict[date, Decimal] = {}
    for start, opens, debit, credit in (await db.execute(query)).all():
        (opening if opens else changes)[start] = statements.account_balance(account, debit, credit)
    balance = sum(
        (c for part in (changes, opening) for start, c in part.items() if start < first), _ZERO
    )
    by_month = []
    for period in periods:
        change = changes.get(period.period_start, _ZERO)
        balance += change + opening.get(period.period_start, _ZERO)
        by_month.append(
            ActivityMonth(_label(period.period_start), change, None if is_temporary else balance)
        )
    return AccountActivity(
        account=private.info(account),
        months=months,
        opening_balance=sum((c for start, c in opening.items() if start >= first), _ZERO),
        total_change=sum((m.change for m in by_month), _ZERO),
        by_month=by_month,
    )


async def search(
    db: AsyncSession, first: date, last: date, text: str | None, code: int | None
) -> SearchResult:
    """Posted entries whose description or a line's memo has every word of `text`, that touch
    account `code`, or both; newest first."""
    words = text.split() if text else []
    if not words and code is None:
        raise BooksError("Give text, an account code, or both.")
    if code is not None:
        await _account(db, code)
    months, periods = await _months(db, first, last)
    private = await _private(db)
    filters = [
        JournalEntry.period_id.in_([p.period_id for p in periods]),
        JournalEntry.is_closing.is_(False),
    ]
    for word in private.restore(" ".join(words)).split():
        filters.append(
            JournalEntry.description.icontains(word, autoescape=True)
            | JournalEntry.entry_id.in_(
                select(JournalLine.entry_id).where(JournalLine.memo.icontains(word, autoescape=True))
            )
        )
    if code is not None:
        filters.append(
            JournalEntry.entry_id.in_(
                select(JournalLine.entry_id).where(JournalLine.account_code == code)
            )
        )
    rows = (
        await db.execute(
            select(JournalEntry, JournalLine, Account)
            .join(JournalLine, JournalLine.entry_id == JournalEntry.entry_id)
            .join(Account, Account.account_code == JournalLine.account_code)
            .where(*filters)
            .order_by(
                JournalEntry.entry_date.desc(),
                JournalEntry.created_at.desc(),
                JournalEntry.entry_id,
                JournalLine.account_code,
            )
        )
    ).all()

    entries: dict = {}
    totals: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    names: dict[int, str] = {}
    for entry, line, account in rows:
        entries.setdefault(entry.entry_id, (entry, []))[1].append((line, account))
        names[account.account_code] = account.account_name
        totals[account.account_code] += statements.account_balance(
            account, line.debit_amount, line.credit_amount
        )

    def found(entry: JournalEntry, lines: list[tuple[JournalLine, Account]]) -> FoundEntry:
        if code is None:
            amount = sum((ln.debit_amount for ln, _ in lines), _ZERO)
        else:
            amount = sum(
                (
                    statements.account_balance(a, ln.debit_amount, ln.credit_amount)
                    for ln, a in lines
                    if a.account_code == code
                ),
                _ZERO,
            )
        return FoundEntry(
            date=entry.entry_date,
            description=private.text(entry.description),
            amount=amount,
            debited=[private.name(a.account_name) for ln, a in lines if ln.debit_amount],
            credited=[private.name(a.account_name) for ln, a in lines if ln.credit_amount],
        )

    shown = list(entries.values())[:SEARCH_LIMIT]
    return SearchResult(
        months=months,
        match_count=len(entries),
        totals_by_account=[
            Line(c, private.name(names[c]), amount) for c, amount in sorted(totals.items())
        ],
        entries=[found(entry, lines) for entry, lines in shown],
        not_shown=len(entries) - len(shown),
    )


async def pending_transactions(db: AsyncSession, month: date) -> PendingRows:
    """Statement rows not in the books yet: staged (to review) or approved (to post)."""
    period = await period_for(db, month)
    private = await _private(db)
    rows = (
        await db.execute(
            select(RawTransaction, Account.account_name)
            .outerjoin(Account, Account.account_code == RawTransaction.suggested_account_code)
            .where(
                RawTransaction.period_id == period.period_id,
                RawTransaction.status.in_(("staged", "approved")),
                RawTransaction.is_copy.is_(False),
            )
            .order_by(RawTransaction.txn_date, RawTransaction.created_at)
        )
    ).all()
    shown = rows[:PENDING_LIMIT]
    return PendingRows(
        month=_label(month),
        count=len(rows),
        rows=[
            PendingRow(
                r.txn_date, private.text(r.description), r.amount, r.status, name and private.name(name)
            )
            for r, name in shown
        ],
        not_shown=len(rows) - len(shown),
    )


async def periods(db: AsyncSession) -> list[PeriodInfo]:
    """Every month in the books, newest first."""
    return [
        PeriodInfo(_label(p.period_start), p.status) for p in await period_service.list_periods(db)
    ]


async def safe_texts(db: AsyncSession, texts: Sequence[str]) -> list[str]:
    """Statement-derived texts, scrubbed and masked for a model."""
    private = await _private(db)
    return [private.text(t) for t in texts]
