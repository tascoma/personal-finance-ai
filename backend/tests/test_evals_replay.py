"""Tests for the month replay: rewinding a database copy, ingesting it and scoring the rows."""

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.databases.session import async_database_url
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.services import period as period_service
from evals import replay as rp
from tests.conftest import TEST_DB_URL

D = Decimal
FEB = date(2026, 2, 1)
CSV = (
    "Date,Transaction,Name,Memo,Amount\n"
    "2026-02-03,DEBIT,CORNER SHOP,x,-5.00\n"
    "2026-02-04,DEBIT,NEW CAFE,x,-7.00\n"
    "2026-02-05,DEBIT,DELETED IN REVIEW,x,-9.00\n"
)


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    def account(code, name, kind):
        normal = "credit" if kind == "Liability" else "debit"
        return Account(account_code=code, account_name=name, account_type=kind, sub_category="x",
                       normal_balance=normal, is_memo=False, is_active=True)

    async with factory() as session:
        session.add_all([account(200101, "Card", "Liability"), account(520101, "Groceries", "Expense"),
                         account(520102, "Dining", "Expense")])
        await session.commit()
        for month, rows in {
            1: [("CORNER SHOP", "-4.00", 520101)],
            2: [("CORNER SHOP", "-5.00", 520101), ("NEW CAFE", "-7.00", 520102)],
            3: [("NEW CAFE", "-7.00", 520102)],
        }.items():
            await _month(session, month, rows)
    yield factory


async def _month(session, month, rows):
    period = await period_service.create_period(session, 2026, month)
    period.status = "closed"
    doc = Document(period_id=period.period_id, document_type="credit_card", file_name=f"c{month}.csv",
                   source_account_code=200101, parse_status="complete")
    session.add(doc)
    await session.flush()
    entry = JournalEntry(period_id=period.period_id, entry_date=period.period_start, description="x",
                         source_type="adjusting", source_document_id=doc.document_id)
    session.add(entry)
    await session.flush()
    session.add(JournalLine(entry_id=entry.entry_id, account_code=520101, debit_amount=D("1"),
                            credit_amount=D("0")))
    session.add_all([
        RawTransaction(document_id=doc.document_id, period_id=period.period_id,
                       txn_date=date(2026, month, 3 + i), description=what, amount=D(amount),
                       suggested_account_code=code, classifier_confidence=D("1.000"), status="posted",
                       journal_entry_id=entry.entry_id)
        for i, (what, amount, code) in enumerate(rows)
    ])
    await session.commit()


@pytest.fixture
def originals(tmp_path):
    (tmp_path / "02_February").mkdir()
    (tmp_path / "02_February" / "c2.csv").write_text(CSV)
    return tmp_path


@pytest.fixture
def model(monkeypatch):
    """Routes the card, then puts every row it's asked about on Groceries, confidently."""
    prompts = []

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = str(messages[0].parts[-1].content)
        prompts.append(prompt)
        lines = prompt.splitlines()
        if "document_id: " in prompt:
            ids = [x.removeprefix("document_id: ") for x in lines if x.startswith("document_id: ")]
            output = {"steps": [{"document_id": i, "resolved_type": "credit_card", "type_reason": "t",
                                 "resolved_source_account_code": 200101} for i in ids]}
        else:
            rows = lines[lines.index("id | description | amount | source_account | source_type") + 1:]
            output = {"suggestions": [{"id": r.split(" | ")[0], "account_code": 520101, "confidence": 0.9,
                                       "reasoning": "r"} for r in rows]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    monkeypatch.setattr(rp, "get_model", lambda _name: FunctionModel(reply))
    return prompts


async def _databases():
    engine = create_async_engine(async_database_url(TEST_DB_URL), poolclass=NullPool)
    async with engine.connect() as conn:
        names = set(await conn.scalars(text("SELECT datname FROM pg_database WHERE datname LIKE 'finance_replay_%'")))
    await engine.dispose()
    return names


async def test_rewind_removes_the_month_and_everything_later(session_factory, originals):
    async with session_factory() as session:
        month = await rp.rewind(session, FEB, originals)

    assert month.expected == {"credit_card": [(date(2026, 2, 3), D("-5.00"), 520101),
                                              (date(2026, 2, 4), D("-7.00"), 520102)]}
    async with session_factory() as session:
        periods = (await session.scalars(select(Period).order_by(Period.period_start))).all()
        assert [(p.period_start.month, p.status) for p in periods] == [(1, "closed"), (2, "open")]
        for model_, left in ((RawTransaction, 1), (JournalEntry, 1), (JournalLine, 1), (Document, 2)):
            assert await session.scalar(select(func.count()).select_from(model_)) == left
        [doc] = await session.scalars(select(Document).where(Document.period_id == month.period_id))
        assert (doc.document_type, doc.source_account_code, doc.parse_status) == ("unknown", None, "pending")


async def test_replay_scores_the_rows_ingest_would_post(session_factory, originals, model):
    before = await _databases()
    [result], _, left_out = await rp.replay(TEST_DB_URL, originals, [FEB])

    c = result.total
    assert (c.docs, c.docs_stuck, c.rows, c.right, left_out) == (1, 0, 2, 1, [])
    # NEW CAFE was posted to Dining. March posted it too, but the replay can't see March.
    assert (c.wrong_account, c.silent, c.missed, c.extra) == (1, 1, 0, 1)
    assert {(m["problem"], m["description"], m["flagged"]) for m in result.misses} == {
        ("wrong account", "NEW CAFE", False), ("extra", "DELETED IN REVIEW", False),
    }
    assert "CORNER SHOP" not in model[-1]  # matched from January's history, never sent

    assert await _databases() == before  # the copy is gone
    async with session_factory() as session:  # and the source is untouched
        assert await session.scalar(select(func.count()).select_from(RawTransaction)) == 4
        assert await session.scalar(select(func.count()).select_from(Period)) == 3


async def test_the_copy_is_dropped_when_a_replay_fails(session_factory, originals, monkeypatch):
    before = await _databases()

    async def boom(*_args):
        raise RuntimeError("ingest broke")

    monkeypatch.setattr(rp, "ingest", boom)
    with pytest.raises(RuntimeError, match="ingest broke"):
        await rp.replay(TEST_DB_URL, originals, [FEB])
    assert await _databases() == before


async def test_a_document_without_its_file_is_left_out(session_factory, tmp_path):
    async with session_factory() as session:
        month = await rp.rewind(session, FEB, tmp_path)
    assert (month.files, month.expected) == ({}, {})
    assert month.left_out == ["2026-02 credit_card (no file)"]


async def test_only_a_local_database_is_copied():
    with pytest.raises(SystemExit, match="only copies a local database"):
        async with rp.database_copy("postgresql://u:p@db.example.com:5432/postgres", "finance_replay_x"):
            pass


async def test_latest_months_are_closed_and_oldest_first(session_factory):
    assert await rp.latest_months(TEST_DB_URL, 2) == [FEB, date(2026, 3, 1)]
