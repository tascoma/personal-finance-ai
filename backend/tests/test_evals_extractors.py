"""Tests for the extractor evals: case building, production's extraction, and scoring."""

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.account import Account
from app.models.document import Document
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.term import Term
from app.services import file_readers
from app.services import period as period_service
from evals import extractors as ev

PAY_DATE = date(2026, 1, 15)
D = Decimal


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)

    def account(code, name, kind, mapping=None):
        normal = "credit" if kind in ("Income", "Liability") else "debit"
        return Account(account_code=code, account_name=name, account_type=kind, sub_category="x",
                       normal_balance=normal, is_memo=False, is_active=True, paystub_mapping=mapping)

    async with factory() as session:
        session.add_all([
            account(100101, "Checking", "Asset"),
            account(100201, "Old HSA", "Asset"),
            account(111103, "New HSA", "Asset", "HSA CONTR *"),
            account(400101, "Salary", "Income", "REGULAR EARNING"),
            account(210102, "Mortgage Payable", "Liability"),
            account(510101, "Mortgage Interest", "Expense"),
            account(100202, "Escrow", "Asset"),
        ])
        await session.commit()
    yield factory


async def _document(session_factory, folder, doc_type, file_name, rows, content="x", write=True):
    """One closed January document, its posted rows, and its file in the originals folder."""
    async with session_factory() as session:
        period = await session.scalar(select(Period).where(Period.period_start == date(2026, 1, 1)))
        period = period or await period_service.create_period(session, 2026, 1)
        period.status = "closed"
        doc = Document(period_id=period.period_id, document_type=doc_type, file_name=file_name,
                       source_account_code=100101, parse_status="complete")
        session.add(doc)
        await session.flush()
        session.add_all([
            RawTransaction(document_id=doc.document_id, period_id=period.period_id, txn_date=when,
                           description=what, amount=D(amount), suggested_account_code=code,
                           classifier_confidence=D("1.000"), status="posted")
            for when, what, amount, code in rows
        ])
        await session.commit()
    if write:
        (folder / "01_January").mkdir(exist_ok=True)
        (folder / "01_January" / file_name).write_text(content)


PAYSTUB_ROWS = [
    (PAY_DATE, "REGULAR EARNING", "100.00", 400101),
    (PAY_DATE, "HSA CONTR *", "-10.00", 100201),  # posted before the mapping moved to 111103
    (PAY_DATE, "Net Pay", "90.00", 100101),
]


async def _cases(session_factory, extractor, folder):
    async with session_factory() as session:
        return await ev.extractor_cases(session, extractor, folder)


def _reply(monkeypatch, *outputs):
    """The model the eval picks answers with each output in turn, then repeats the last."""
    calls = []

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        output = outputs[min(len(calls), len(outputs) - 1)]
        calls.append(messages)
        if isinstance(output, Exception):
            raise output
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    monkeypatch.setattr(ev, "get_model", lambda _name: FunctionModel(reply))
    return calls


def _paystub(hsa="10.00", net="90.00"):
    lines = [("REGULAR EARNING", "100.00", "earning"), ("HSA CONTR", hsa, "deduction"),
             ("Net Pay", net, "net_pay")]
    return {"paystubs": [{
        "pay_date": "2026-01-15", "gross_pay": "100.00", "net_pay": net,
        "lines": [{"label": a, "amount": b, "kind": c} for a, b, c in lines],
    }]}


# ── paystub and mortgage ──────────────────────────────────────────────────────


@pytest.fixture
def pdf_text(monkeypatch):
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: data.decode())


async def test_paystub_key_uses_todays_mapping_and_scores_a_right_extraction(
    session_factory, tmp_path, pdf_text, monkeypatch
):
    await _document(session_factory, tmp_path, "paystub", "p.pdf", PAYSTUB_ROWS)
    [case], left_out = await _cases(session_factory, "paystub", tmp_path)

    assert (case.name, left_out) == ("2026-01 paystub", [])
    assert set(case.metadata.expected) == {
        (PAY_DATE, D("100.00"), 400101), (PAY_DATE, D("-10.00"), 111103), (PAY_DATE, D("90.00"), 100101),
    }

    _reply(monkeypatch, _paystub())
    run = await ev.extract_document(case.inputs, "m")
    c = ev.score(run, case.metadata)

    assert (c.docs_right, c.right, c.broken, c.retried) == (1, 3, 0, 0)
    assert run.requests == 1 and run.input_tokens > 0 and run.output_tokens > 0


async def test_a_paystub_sent_back_once_counts_as_retried(session_factory, tmp_path, pdf_text, monkeypatch):
    await _document(session_factory, tmp_path, "paystub", "p.pdf", PAYSTUB_ROWS)
    [case], _ = await _cases(session_factory, "paystub", tmp_path)

    calls = _reply(monkeypatch, _paystub(hsa="1.00"), _paystub())
    c = ev.score(await ev.extract_document(case.inputs, "m"), case.metadata)

    assert len(calls) == 2
    assert (c.docs_right, c.retried) == (1, 1)


async def test_a_paystub_that_never_balances_is_broken(session_factory, tmp_path, pdf_text, monkeypatch):
    await _document(session_factory, tmp_path, "paystub", "p.pdf", PAYSTUB_ROWS)
    [case], _ = await _cases(session_factory, "paystub", tmp_path)

    _reply(monkeypatch, _paystub(hsa="1.00"))
    c = ev.score(await ev.extract_document(case.inputs, "m"), case.metadata)

    assert (c.docs_right, c.wrong_amount, c.unbalanced) == (0, 1, 1)
    assert c.broken == 2


async def test_mortgage_runs_through_production_and_a_failure_is_counted(
    session_factory, tmp_path, pdf_text, monkeypatch
):
    await _document(session_factory, tmp_path, "mortgage_statement", "m.pdf", [
        (PAY_DATE, "Mortgage Principal", "-20.00", 210102),
        (PAY_DATE, "Mortgage Interest", "-70.00", 510101),
    ])
    [case], _ = await _cases(session_factory, "mortgage", tmp_path)

    _reply(monkeypatch, {"payment_date": "2026-01-15", "principal": "20.00", "interest": "70.00",
                         "escrow": "0", "property_tax": "0", "home_insurance": "0"})
    assert ev.score(await ev.extract_document(case.inputs, "m"), case.metadata).docs_right == 1

    _reply(monkeypatch, RuntimeError("provider down"))
    run = await ev.extract_document(case.inputs, "m")
    assert (run.failed, run.rows) == (1, [])


async def test_documents_without_a_file_or_posted_rows_are_left_out(session_factory, tmp_path, pdf_text):
    await _document(session_factory, tmp_path, "paystub", "gone.pdf", PAYSTUB_ROWS, write=False)
    await _document(session_factory, tmp_path, "mortgage_statement", "empty.pdf", [])

    assert await _cases(session_factory, "paystub", tmp_path) == ([], ["2026-01 paystub (no file)"])
    assert await _cases(session_factory, "mortgage", tmp_path) == (
        [], ["2026-01 mortgage_statement (nothing posted)"],
    )


async def test_building_cases_saves_nothing_once_rolled_back(session_factory, tmp_path, pdf_text):
    text = "Jane Doe\n123 Main Street\nSpringfield, IL 62704\n"
    await _document(session_factory, tmp_path, "paystub", "p.pdf", PAYSTUB_ROWS, content=text)
    async with session_factory() as session:
        [case], _ = await ev.extractor_cases(session, "paystub", tmp_path)
        await session.rollback()
        assert await session.scalar(select(func.count()).select_from(Term)) == 0
    assert "Jane Doe" not in case.inputs.job.llm_text  # what the model is sent


# ── schema mapper ─────────────────────────────────────────────────────────────

CSV = "Date,Transaction,Name,Memo,Amount\n2026-01-03,DEBIT,CORNER SHOP,x,-5.00\n2026-01-04,CREDIT,REFUND,y,7.50\n"


async def test_schema_mapper_is_asked_and_checked_against_the_alias_lists(
    session_factory, tmp_path, monkeypatch
):
    await _document(session_factory, tmp_path, "credit_card", "c.csv", [], content=CSV)
    [case], _ = await _cases(session_factory, "schema_mapper", tmp_path)
    assert len(case.metadata.expected) == 2

    calls = _reply(monkeypatch, {"date_column": "Date", "description_columns": ["Name"], "amount_column": "Amount"})
    run = await ev.extract_document(case.inputs, "m")
    assert len(calls) == 1  # the alias lists know this header, but the model was asked anyway
    assert ev.score(run, case.metadata).docs_right == 1

    _reply(monkeypatch, {"date_column": "Date", "description_columns": ["Transaction"], "amount_column": "Amount"})
    c = ev.score(await ev.extract_document(case.inputs, "m"), case.metadata)
    assert (c.wrong_label, c.broken) == (2, 0)

    _reply(monkeypatch, {"date_column": "Date", "description_columns": ["Nope"], "amount_column": "Amount"})
    assert (await ev.extract_document(case.inputs, "m")).failed == 1


async def test_misses_scrub_descriptions(session_factory, tmp_path):
    await _document(session_factory, tmp_path, "credit_card", "c.csv", [], content=CSV)
    [case], _ = await _cases(session_factory, "schema_mapper", tmp_path)
    key = ev.ExtractorKey([(PAY_DATE, D("-5.00"), "PAY 4111111111111111")])

    [miss] = ev.misses(case.inputs, ev.ExtractorRun(), key)

    assert (miss["month"], miss["problem"], miss["got"]) == ("2026-01", "missed", None)
    assert "4111111111111111" not in str(miss)


# ── scoring ───────────────────────────────────────────────────────────────────


def test_compare_pairs_each_row_once():
    a, b = date(2026, 1, 1), date(2026, 1, 2)
    key = ev.ExtractorKey([(a, D(1), 1), (a, D(1), 1), (a, D(2), 2), (a, D(3), 3), (b, D(4), 4)])
    run = ev.ExtractorRun(rows=[
        (a, D(1), 1),  # right; its twin is missing
        (a, D(2), 9),  # wrong account
        (a, D(30), 3),  # wrong amount
        (a, D(4), 4),  # wrong date: one missed, one invented
    ])

    d = ev.compare(run, key)
    c = ev.score(run, key)

    assert d.wrong_label == [((a, D(2), 2), (a, D(2), 9))]
    assert d.wrong_amount == [((a, D(3), 3), (a, D(30), 3))]
    assert sorted(d.missed) == [(a, D(1), 1), (b, D(4), 4)]
    assert d.invented == [(a, D(4), 4)]
    assert (c.rows, c.right, c.missed, c.invented, c.docs_right) == (5, 1, 2, 1, 0)
    assert c.broken == 4  # a wrong account alone doesn't rule a model out
    assert c.rates() == {"rows": 1 / 5, "docs": 0.0}
