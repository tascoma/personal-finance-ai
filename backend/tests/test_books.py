"""The assistant's lookups in the books, and the tools that offer them to the model."""

from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.chat import chat_agent
from app.agents.deps import ChatDeps
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.term import Term
from app.services import books, dashboard
from app.tools.books import books_toolset

SEP, OCT, NOV, DEC = (date(2026, m, 1) for m in (9, 10, 11, 12))

CHART = [
    (100101, "Checking – Acme Bank", "Asset", "Cash & Cash Equivalents", "debit"),
    (110101, "Brokerage", "Asset", "Investments", "debit"),
    (200101, "Visa", "Liability", "Credit Cards", "credit"),
    (300102, "Prior Period Net Worth", "Equity", "Retained Equity", "credit"),
    (400101, "Salary", "Income", "Earned Income", "credit"),
    (520101, "Groceries", "Expense", "Food", "debit"),
    (520103, "Dining", "Expense", "Food", "debit"),
]


@pytest_asyncio.fixture
async def db(db_engine) -> AsyncIterator[AsyncSession]:
    """September and October closed, November open, December missing."""
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as s:
        s.add_all(
            Account(account_code=c, account_name=n, account_type=t, sub_category=sub, normal_balance=b)
            for c, n, t, sub, b in CHART
        )
        s.add(Term(term="Acme Bank", kind="alias", alias="Bank A", source="user"))
        s.add(Term(term="Jane Doe", kind="name", source="user"))
        periods = {}
        for month, status in ((SEP, "closed"), (OCT, "closed"), (NOV, "open")):
            periods[month] = Period(
                period_start=month, period_end=month.replace(day=28), status=status
            )
        s.add_all(periods.values())
        await s.flush()

        async def post(month, day, description, debit, credit, amount, **entry):
            row = JournalEntry(
                period_id=periods[month].period_id,
                entry_date=month.replace(day=day),
                description=description,
                source_type=entry.pop("source_type", "statement"),
                **entry,
            )
            s.add(row)
            await s.flush()
            amount = Decimal(amount)
            s.add_all([
                JournalLine(entry_id=row.entry_id, account_code=debit, debit_amount=amount),
                JournalLine(entry_id=row.entry_id, account_code=credit, credit_amount=amount),
            ])

        await post(SEP, 1, "Salary", 100101, 400101, "3000.00")
        await post(SEP, 9, "CAFE LUNA", 520103, 200101, "20.00")
        await post(OCT, 1, "Salary", 100101, 400101, "3000.00")
        await post(OCT, 5, "CAFE LUNA 0042", 520103, 200101, "30.50")
        await post(OCT, 6, "Cafe Luna Jane Doe", 520103, 200101, "12.25")
        await post(OCT, 7, "WHOLE FOODS", 520101, 100101, "150.00")
        await post(OCT, 8, "To brokerage", 110101, 100101, "500.00")
        await post(OCT, 9, "Pay Visa from Acme Bank", 200101, 100101, "20.00")
        await post(OCT, 28, "Close dining", 300102, 520103, "42.75",
                   source_type="closing", is_closing=True)
        await post(NOV, 2, "CAFE LUNA", 520103, 200101, "9.00")
        doc = Document(period_id=periods[NOV].period_id, document_type="bank_statement",
                       file_name="bank.csv", source_account_code=100101, parse_status="complete")
        s.add(doc)
        await s.flush()
        for text, status, dup in (("CORNER SHOP Jane Doe", "staged", False),
                                  ("REPEAT", "staged", True), ("OLD", "posted", False)):
            s.add(RawTransaction(
                document_id=doc.document_id, period_id=periods[NOV].period_id, txn_date=NOV,
                description=text, amount=Decimal("-7.00"), suggested_account_code=520101,
                status=status, is_duplicate=dup))
        await s.commit()
        yield s


def amounts(sections: list[books.Section]) -> dict[str, Decimal]:
    return {ln.name: ln.amount for s in sections for ln in s.accounts}


async def test_income_statement_covers_the_range_and_names_open_and_missing_months(db):
    report = await books.income_statement(db, OCT, DEC)
    assert report.months == books.Months(closed=["2026-10"], open=["2026-11"], missing=["2026-12"])
    # Closing entries are left out, or dining would show only November.
    assert amounts(report.expenses) == {"Groceries": Decimal("150.00"), "Dining": Decimal("51.75")}
    assert report.net_income == Decimal("3000.00") - Decimal("201.75")


async def test_balance_sheet_is_cumulative_up_to_the_month(db):
    report = await books.balance_sheet(db, OCT)
    assert amounts(report.assets) == {"Checking – Bank A": Decimal("5330.00"), "Brokerage": Decimal("500.00")}
    assert amounts(report.liabilities) == {"Visa": Decimal("42.75")}
    assert report.net_worth == Decimal("5787.25") and report.is_closed


async def test_net_worth_trend_ends_at_the_latest_closed_month(db):
    trend = await books.net_worth_trend(db, 12)
    assert [(p.month, p.net_worth) for p in trend] == [
        ("2026-09", Decimal("2980.00")), ("2026-10", Decimal("5787.25")),
    ]
    assert len(await books.net_worth_trend(db, 1)) == 1


async def test_cash_flow_adds_up(db):
    report = await books.cash_flow(db, OCT, OCT)
    assert report.beginning_cash == Decimal("3000.00")
    assert report.ending_cash == Decimal("5330.00")
    assert report.operating + report.investing + report.financing == report.net_change
    assert [ln.name for ln in report.investing_accounts] == ["Brokerage"]


async def test_where_net_income_went_adds_up_without_market_gains(db):
    for code, name, kind, sub, normal in (
        (400103, "Stock Pay", "Income", "Equity Compensation", "credit"),
        (410103, "Unrealized Gains", "Income", "Investment Income", "credit"),
        (210102, "Mortgage", "Liability", "Long-Term Debt", "credit"),
        (300101, "Owner's Equity", "Equity", "Contributed Capital", "credit"),
    ):
        db.add(Account(account_code=code, account_name=name, account_type=kind, sub_category=sub,
                       normal_balance=normal))
    october = await books.period_for(db, OCT)
    for text, debit, credit, amount in (
        ("Vesting", 110101, 400103, "200.00"),  # saved, but never in cash
        ("Market adjustment", 110101, 410103, "999.00"),  # not income
        ("Mortgage", 210102, 100101, "100.00"),
        ("Opening cash", 100101, 300101, "50.00"),
    ):
        entry = JournalEntry(period_id=october.period_id, entry_date=OCT, description=text,
                             source_type="manual")
        db.add(entry)
        await db.flush()
        db.add_all([
            JournalLine(entry_id=entry.entry_id, account_code=debit, debit_amount=Decimal(amount)),
            JournalLine(entry_id=entry.entry_id, account_code=credit, credit_amount=Decimal(amount)),
        ])
    await db.flush()

    r = await books.net_income_uses(db, OCT, OCT)
    income = await books.income_statement(db, OCT, OCT)
    assert r.net_income == income.net_income == Decimal("3007.25")
    assert [(u.name, u.from_cash, u.without_cash) for u in r.saved] == [
        ("Brokerage", Decimal("500.00"), Decimal("200.00"))
    ]
    assert (r.total_saved, r.saved_percent) == (Decimal("700.00"), 23)
    assert (r.total_debt_paid_down, r.saved_and_debt_percent) == (Decimal("100.00"), 27)
    assert r.card_balances_increase == Decimal("22.75")
    assert r.cash_change == Decimal("2280.00") and r.added_through_equity == Decimal("50.00")
    assert r.unexplained == 0
    assert r.net_income == (
        r.total_saved + r.total_debt_paid_down - r.card_balances_increase + r.cash_change
        - r.added_through_equity
    )


async def add_entry(db, month, *lines: tuple[int, str]):
    """One entry; a positive amount is a debit."""
    period = await books.period_for(db, month)
    entry = JournalEntry(period_id=period.period_id, entry_date=month, description="x",
                         source_type="adjusting")
    db.add(entry)
    await db.flush()
    for code, amount in lines:
        value = Decimal(amount)
        db.add(JournalLine(entry_id=entry.entry_id, account_code=code,
                           debit_amount=max(value, Decimal(0)), credit_amount=max(-value, Decimal(0))))
    await db.flush()


async def test_opening_balances_are_owned_not_saved(db):
    before = await books.net_income_uses(db, SEP, OCT)
    cash = await books.cash_flow(db, SEP, OCT)
    await add_entry(db, SEP, (100101, "1000"), (110101, "9000"), (200101, "-400"), (300102, "-9600"))

    after = await books.net_income_uses(db, SEP, OCT)
    assert after.opening_balances_left_out and not before.opening_balances_left_out
    assert (after.total_saved, after.cash_change, after.added_through_equity, after.unexplained) == (
        before.total_saved, before.cash_change, 0, 0)

    flow = await books.cash_flow(db, SEP, OCT)
    assert (flow.beginning_cash, flow.net_change) == (Decimal("1000"), cash.net_change)
    assert flow.ending_cash == cash.ending_cash + 1000
    assert (flow.operating, flow.investing, flow.financing) == (
        cash.operating, cash.investing, cash.financing)
    later = await books.cash_flow(db, OCT, OCT)  # its beginning already has them
    assert later.beginning_cash == Decimal("4000.00")

    brokerage = await books.account_activity(db, 110101, SEP, OCT)
    assert (brokerage.opening_balance, brokerage.total_change) == (Decimal("9000"), Decimal("500"))
    assert [(m.change, m.balance) for m in brokerage.by_month] == [(0, 9000), (500, 9500)]
    october = await books.account_activity(db, 110101, OCT, OCT)
    assert (october.opening_balance, october.by_month[0].balance) == (0, Decimal("9500"))


async def test_the_retirement_rate_is_the_dashboards(db):
    for code, name, kind, sub, normal in (
        (111102, "401(k)", "Asset", "Retirement & Tax-Advantaged Accounts", "debit"),
        (400106, "Match", "Income", "Employer Benefits", "credit"),
        (410103, "Unrealized", "Income", "Investment Income", "credit"),
    ):
        db.add(Account(account_code=code, account_name=name, account_type=kind, sub_category=sub,
                       normal_balance=normal))
    await add_entry(db, SEP, (111102, "50000"), (300102, "-50000"))  # opening
    await add_entry(db, OCT, (111102, "600"), (100101, "-600"))
    await add_entry(db, OCT, (111102, "250"), (400106, "-250"))  # match
    await add_entry(db, OCT, (111102, "900"), (410103, "-900"))  # market
    await add_entry(db, NOV, (111102, "70"), (100101, "-70"))  # still open
    r = await books.retirement_savings(db, SEP, NOV)
    assert (r.own_contributions, r.salary_and_bonus, r.employer_match) == (600, 6000, 250)
    assert r.rate_percent == Decimal("10.0")
    data = await dashboard.compute_dashboard(db)
    assert (data.retirement_contributions, data.compensation_income) == (600, 6000)


async def test_no_savings_rate_without_net_income(db):
    r = await books.net_income_uses(db, NOV, NOV)  # only a 9.00 dinner, on the card
    assert (r.net_income, r.saved_percent, r.unexplained) == (Decimal("-9.00"), None, 0)


async def test_account_activity_by_month(db):
    dining = await books.account_activity(db, 520103, SEP, DEC)
    assert [(m.month, m.change, m.balance) for m in dining.by_month] == [
        ("2026-09", Decimal("20.00"), None),
        ("2026-10", Decimal("42.75"), None),
        ("2026-11", Decimal("9.00"), None),
    ]
    assert dining.total_change == Decimal("71.75")
    # The balance counts the months before the range too.
    visa = await books.account_activity(db, 200101, OCT, OCT)
    assert [(m.change, m.balance) for m in visa.by_month] == [(Decimal("22.75"), Decimal("42.75"))]


async def test_search_totals_cover_every_match_and_text_is_private(db, monkeypatch):
    monkeypatch.setattr(books, "SEARCH_LIMIT", 1)
    found = await books.search(db, SEP, NOV, "cafe luna", None)
    assert (found.match_count, len(found.entries), found.not_shown) == (4, 1, 3)
    assert {t.code: t.amount for t in found.totals_by_account} == {
        520103: Decimal("71.75"), 200101: Decimal("71.75"),
    }
    monkeypatch.setattr(books, "SEARCH_LIMIT", 25)
    texts = [e.description for e in (await books.search(db, OCT, OCT, None, 200101)).entries]
    assert len(texts) == 3 and not any("Jane" in t or "Acme" in t for t in texts)


async def test_search_finds_a_name_by_its_alias_and_signs_by_the_account(db):
    found = await books.search(db, OCT, OCT, "Bank A", 200101)
    assert [(e.description, e.amount) for e in found.entries] == [
        ("Pay Visa from Bank A", Decimal("-20.00"))  # paying the card lowers what's owed
    ]
    assert found.entries[0].credited == ["Checking – Bank A"]


async def test_search_takes_wildcards_literally(db):
    assert (await books.search(db, SEP, NOV, "%%", None)).match_count == 0


async def test_pending_rows_leave_out_copies_and_posted(db):
    pending = await books.pending_transactions(db, NOV)
    assert pending.count == 1
    row = pending.rows[0]
    assert row.description.startswith("CORNER SHOP") and "Jane" not in row.description
    assert row.suggested_account == "Groceries"


@pytest.mark.parametrize(
    ("lookup", "words"),
    [
        (lambda db: books.balance_sheet(db, DEC), "isn't in the books"),
        (lambda db: books.account_activity(db, 999998, SEP, OCT), "No account"),
        (lambda db: books.income_statement(db, OCT, SEP), "after the last"),
        (lambda db: books.income_statement(db, date(2000, 1, 1), OCT), "at most 60"),
        (lambda db: books.search(db, SEP, OCT, "  ", None), "Give text"),
    ],
)
async def test_a_bad_question_says_what_to_change(db, lookup, words):
    with pytest.raises(books.BooksError, match=words):
        await lookup(db)


@pytest.mark.parametrize(
    ("kind", "category", "code", "stored_as", "is_new"),
    [
        ("Expense", "food", 520104, "Food", False),  # beside its siblings, spelled like them
        ("Expense", "Pets", 530101, "Pets", True),  # a new block; Suspense (999999) is no guide
        ("Liability", "Credit Cards", 200102, "Credit Cards", False),
    ],
)
async def test_a_suggested_account_fits_the_chart(db, kind, category, code, stored_as, is_new):
    db.add(Account(account_code=999999, account_name="Suspense", account_type="Expense",
                   sub_category="Suspense", normal_balance="debit"))
    await db.flush()
    found = await books.suggest_account(db, "Something New", kind, category)
    assert (found.code, found.category, found.is_new_category) == (code, stored_as, is_new)
    assert found.normal_balance == ("credit" if kind == "Liability" else "debit")
    assert await db.get(Account, code) is None  # only a suggestion


async def test_a_suggested_code_follows_the_block_with_most_of_the_category(db):
    # One stray Food account elsewhere, and another category's account in Food's block.
    for code, name, sub in ((510109, "Snacks", "Food"), (520104, "Supplies", "Housing")):
        db.add(Account(account_code=code, account_name=name, account_type="Expense",
                       sub_category=sub, normal_balance="debit"))
    await db.flush()
    assert (await books.suggest_account(db, "Coffee", "Expense", "Food")).code == 520105


async def test_a_new_category_still_gets_a_code_when_the_groups_run_out(db):
    db.add(Account(account_code=590101, account_name="Pets", account_type="Expense",
                   sub_category="Pets", normal_balance="debit"))
    await db.flush()
    assert (await books.suggest_account(db, "Tuition", "Expense", "Education")).code == 590102


async def test_an_account_that_exists_is_not_suggested_again(db):
    with pytest.raises(books.BooksError, match="already in the chart"):
        await books.suggest_account(db, "dining", "Expense", "Lifestyle")
    # Compared by its real name, reported by its alias.
    with pytest.raises(books.BooksError, match="Checking – Bank A .*already"):
        await books.suggest_account(db, "Checking – Bank A", "Asset", "Cash")
    (await db.get(Account, 520103)).is_active = False
    await db.flush()
    with pytest.raises(books.BooksError, match="archived"):
        await books.suggest_account(db, "Dining", "Expense", "Food")


async def ask(db: AsyncSession, *calls: tuple[str, str]) -> tuple[str, AgentInfo]:
    """Run the agent with scripted tool calls, and return all that reached the model."""
    seen: list[tuple[str, AgentInfo]] = []

    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        seen.append((str(messages), info))
        if len(seen) <= len(calls):
            name, args = calls[len(seen) - 1]
            yield {0: DeltaToolCall(name=name, json_args=args, tool_call_id=str(len(seen)))}
        else:
            yield "Done."

    async with chat_agent.run_stream_events(
        "Q", model=FunctionModel(stream_function=stream), deps=ChatDeps(db=db)
    ) as events:
        async for _ in events:
            pass
    return seen[-1]


async def test_the_agent_can_load_its_skills_and_call_every_tool(db):
    month = '{"from_month": "2026-10", "to_month": "2026-10"}'
    calls = {
        "list_accounts": "{}",
        "suggest_account": '{"name": "Pet Care", "account_type": "Expense", "category": "Pets"}',
        "list_periods": "{}",
        "income_statement": month,
        "balance_sheet": '{"as_of_month": "2026-10"}',
        "cash_flow": month,
        "where_net_income_went": month,
        "retirement_savings_rate": month,
        "net_worth_trend": '{"months": 3}',
        "account_activity": month[:-1] + ', "account_code": 520103}',
        "search_transactions": month[:-1] + ', "text": "luna"}',
        "pending_transactions": '{"month": "2026-11"}',
        "close_status": '{"month": "2026-11"}',
    }
    assert set(calls) == set(books_toolset.tools)  # a new tool belongs in this test
    skills = [
        ("load_capability", f'{{"id": "{name}"}}')
        for name in ("answer-from-the-books", "chart-of-accounts")
    ]
    text, info = await ask(db, *skills, *calls.items())
    assert set(calls) <= {t.name for t in info.function_tools}
    assert "Pick the tool" in text and "is not a new kind of purchase" in text  # the skills' bodies
    assert "530101" in text  # the suggested code
    assert "5787.25" in text and "42.75" in text and "1 transaction to review" in text
    assert "retry-prompt" not in text and "RetryPromptPart" not in text
    assert "Acme" not in text and "Jane" not in text


async def test_a_bad_month_goes_back_to_the_model(db):
    text, _ = await ask(
        db,
        ("balance_sheet", '{"as_of_month": "October"}'),
        ("balance_sheet", '{"as_of_month": "2026-12"}'),
        ("list_periods", "{}"),
    )
    assert "string_pattern_mismatch" in text or "should match pattern" in text
    assert "isn't in the books" in text
