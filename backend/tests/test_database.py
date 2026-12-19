from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.databases.session import async_database_url
from app.models import (
    Account,
    JournalEntry,
    JournalLine,
    Period,
    StatedBalance,
)
from scripts.seed_accounts import ACCOUNTS, seed_accounts


@pytest_asyncio.fixture
async def session(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as s:
        yield s


def test_async_database_url_adds_asyncpg_driver():
    assert (
        async_database_url("postgresql://user:p%40ss@localhost:5432/finance")
        == "postgresql+asyncpg://user:p%40ss@localhost:5432/finance"
    )
    assert async_database_url("postgresql+asyncpg://localhost/finance") == (
        "postgresql+asyncpg://localhost/finance"
    )


async def test_seed_accounts_loads_the_chart_once(session: AsyncSession):
    assert await seed_accounts(session) == len(ACCOUNTS) == 69
    assert await seed_accounts(session) == 0  # running it again adds nothing
    count = await session.scalar(select(func.count()).select_from(Account))
    assert count == 69


async def test_period_create(session: AsyncSession):
    period = Period(
        period_start=date(2024, 1, 1),
        period_end=date(2024, 1, 31),
        status="open",
    )
    session.add(period)
    await session.commit()
    await session.refresh(period)

    result = await session.get(Period, period.period_id)
    assert result is not None
    assert result.period_start == date(2024, 1, 1)
    assert result.status == "open"


async def test_journal_entry_balanced(session: AsyncSession):
    # Seed two minimal accounts so FKs resolve
    checking = Account(
        account_code=100101,
        account_name="Checking",
        account_type="Asset",
        sub_category="Cash",
        normal_balance="debit",
    )
    salary = Account(
        account_code=400101,
        account_name="Salary",
        account_type="Income",
        sub_category="Earned Income",
        normal_balance="credit",
    )
    period = Period(
        period_start=date(2024, 1, 1),
        period_end=date(2024, 1, 31),
        status="open",
    )
    session.add_all([checking, salary, period])
    await session.commit()

    entry = JournalEntry(
        period_id=period.period_id,
        entry_date=date(2024, 1, 15),
        description="Payroll",
        source_type="paystub",
        created_by="python",
    )
    session.add(entry)
    await session.flush()

    debit_line = JournalLine(
        entry_id=entry.entry_id,
        account_code=100101,
        debit_amount=Decimal("100.00"),
        credit_amount=Decimal("0.00"),
    )
    credit_line = JournalLine(
        entry_id=entry.entry_id,
        account_code=400101,
        debit_amount=Decimal("0.00"),
        credit_amount=Decimal("100.00"),
    )
    session.add_all([debit_line, credit_line])
    await session.commit()

    lines = (await session.scalars(
        select(JournalLine).where(JournalLine.entry_id == entry.entry_id)
    )).all()
    assert len(lines) == 2
    net = sum(ln.debit_amount - ln.credit_amount for ln in lines)
    assert net == Decimal("0.00")


async def test_journal_line_check_constraint(session: AsyncSession):
    checking = Account(
        account_code=100101,
        account_name="Checking",
        account_type="Asset",
        sub_category="Cash",
        normal_balance="debit",
    )
    period = Period(
        period_start=date(2024, 2, 1),
        period_end=date(2024, 2, 29),
        status="open",
    )
    session.add_all([checking, period])
    await session.commit()

    entry = JournalEntry(
        period_id=period.period_id,
        entry_date=date(2024, 2, 1),
        description="Bad entry",
        source_type="manual",
        created_by="python",
    )
    session.add(entry)
    await session.flush()

    bad_line = JournalLine(
        entry_id=entry.entry_id,
        account_code=100101,
        debit_amount=Decimal("50.00"),
        credit_amount=Decimal("50.00"),
    )
    session.add(bad_line)
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_stated_balance_unique(session: AsyncSession):
    checking = Account(
        account_code=100101,
        account_name="Checking",
        account_type="Asset",
        sub_category="Cash",
        normal_balance="debit",
    )
    period = Period(
        period_start=date(2024, 3, 1),
        period_end=date(2024, 3, 31),
        status="open",
    )
    session.add_all([checking, period])
    await session.commit()

    b1 = StatedBalance(
        period_id=period.period_id,
        account_code=100101,
        stated_balance=Decimal("1000.00"),
    )
    session.add(b1)
    await session.commit()

    b2 = StatedBalance(
        period_id=period.period_id,
        account_code=100101,
        stated_balance=Decimal("2000.00"),
    )
    session.add(b2)
    with pytest.raises(IntegrityError):
        await session.commit()


async def test_every_model_module_is_exported_from_app_models():
    """Every model class on disk must be re-exported by `app.models`.

    Alembic's autogenerate and the tests' `create_all` both diff against
    `Base.metadata`, which is populated purely as an import side effect. A model
    that exists on disk but is not imported by `app/models/__init__.py` is
    invisible to both: `create_all` silently skips the table, and the next
    `alembic revision --autogenerate` emits a `drop_table` for it. That is
    exactly what happened to `device_tokens`.

    Note this asserts on the package's *exported attributes*, not on
    `Base.metadata` — importing a module to discover its models would itself
    register them and make the assertion vacuous.
    """
    import importlib
    import pkgutil

    import app.models

    missing: list[str] = []
    for mod in pkgutil.iter_modules(app.models.__path__):
        module = importlib.import_module(f"app.models.{mod.name}")
        for name, obj in vars(module).items():
            if not isinstance(getattr(obj, "__tablename__", None), str):
                continue
            if getattr(obj, "__module__", "") != module.__name__:
                continue  # imported into the module, not defined there
            if getattr(app.models, name, None) is not obj:
                missing.append(f"{mod.name}.{name}")

    assert not missing, (
        f"model(s) not exported from app.models: {sorted(missing)} — add to "
        "app/models/__init__.py so Base.metadata registration is guaranteed"
    )
