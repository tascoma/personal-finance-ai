"""Tests for the Parse phase — service + HTTP routes.

Real LLM calls are stubbed via monkeypatch on the run_* functions. CSV/XLSX paths
exercise the deterministic mapper end-to-end with real files.
"""

from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock

import openpyxl
import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.models import SCHEMA_MAPPER_MODEL
from app.agents.mortgage import ExtractedMortgage, mortgage_agent
from app.agents.paystub import ExtractedPaystub, ExtractedPaystubs, PaystubLine, paystub_agent
from app.agents.schema_mapper import schema_mapper_agent
from app.agents.statement import ExtractedStatement, ExtractedTxn, statement_agent
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.raw_transaction import RawTransaction
from app.models.term import Term
from app.services import file_readers
from app.services import parse as parse_service
from app.services import period as period_service
from app.services.file_readers import (
    ParseError,
    extract_csv_rows,
    extract_pdf_text,
    extract_xlsx_rows,
)
from tests.conftest import stub_agent

# ── fixtures ─────────────────────────────────────────────────────────────────


def _text(contents: str) -> bytes:
    return contents.encode()


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Account(
                    account_code=100101,
                    account_name="Checking",
                    account_type="Asset",
                    sub_category="Cash",
                    normal_balance="debit",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=200101,
                    account_name="Mastercard",
                    account_type="Liability",
                    sub_category="Credit Cards",
                    normal_balance="credit",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=400101,
                    account_name="Salary - Regular",
                    account_type="Income",
                    sub_category="Earned",
                    normal_balance="credit",
                    paystub_mapping="REGULAR EARNING",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=580101,
                    account_name="Health Insurance - Medical",
                    account_type="Expense",
                    sub_category="Benefits",
                    normal_balance="debit",
                    paystub_mapping="INS MED U *",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=110102,
                    account_name="ASPP",
                    account_type="Asset",
                    sub_category="Investments",
                    normal_balance="debit",
                    paystub_mapping="CO STK CONT|STOCK PURCH",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=400104,
                    account_name="Employer Stock Contribution",
                    account_type="Income",
                    sub_category="Equity Compensation",
                    normal_balance="credit",
                    paystub_mapping="CO STK CONT",
                    is_memo=False,
                    is_active=True,
                ),
                Account(
                    account_code=300102,
                    account_name="Prior Period Net Worth",
                    account_type="Equity",
                    sub_category="Retained Equity",
                    normal_balance="credit",
                    is_memo=False,
                    is_active=True,
                ),
                # Accounts the mortgage statement splits a payment into
                # (_MORTGAGE_COMPONENTS in app/services/parse.py).
                *(
                    Account(account_code=code, account_name=name, account_type=kind,
                            sub_category=kind, normal_balance=normal)
                    for code, name, kind, normal in [
                        (210102, "Mortgage Payable", "Liability", "credit"),
                        (510101, "Mortgage Interest", "Expense", "debit"),
                        (100202, "Escrow Account", "Asset", "debit"),
                        (510102, "Property Taxes", "Expense", "debit"),
                        (510103, "Home Insurance", "Expense", "debit"),
                    ]
                ),
            ]
        )
        await session.commit()
    yield factory


@pytest_asyncio.fixture
async def open_period(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
    return period


@pytest_asyncio.fixture
async def csv_document(session_factory, open_period, store):
    """A bank-statement CSV document on disk with three rows."""
    key = f"{open_period.period_id}/bank.csv"
    store.files[key] = _text(
        "Date,Description,ChkRef,Amount,Balance\n"
        "1/2/26,COFFEE SHOP,,($5.00),$995.00\n"
        '1/3/26,DIRECT DEPOSIT,,"$2,000.00","$2,995.00"\n'
        '1/4/26,GROCERY STORE,,($45.50),"$2,949.50"\n',
    )
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="bank.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


@pytest_asyncio.fixture
async def xlsx_document(session_factory, open_period, store):
    """A credit-card XLSX document on disk with two rows."""
    key = f"{open_period.period_id}/card.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Date", "Transaction", "Name", "Memo", "Amount"])
    ws.append([date(2026, 1, 5), "DEBIT", "WALMART", "", -42.10])
    ws.append([date(2026, 1, 6), "CREDIT", "REFUND", "", 17.99])
    buf = BytesIO()
    wb.save(buf)
    store.files[key] = buf.getvalue()

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="credit_card",
            file_name="card.xlsx",
            storage_key=key,
            source_account_code=200101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


@pytest_asyncio.fixture
async def paystub_document(session_factory, open_period, store):
    """A paystub PDF document. The PDF text extractor is monkeypatched."""
    key = f"{open_period.period_id}/paystub.pdf"
    store.files[key] = (b"%PDF-1.4 placeholder")

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="paystub",
            file_name="paystub.pdf",
            storage_key=key,
            source_account_code=None,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


@pytest_asyncio.fixture
async def statement_pdf_document(session_factory, open_period, store):
    """A bank-statement PDF document. The PDF text extractor is monkeypatched."""
    key = f"{open_period.period_id}/statement.pdf"
    store.files[key] = (b"%PDF-1.4 placeholder")

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="statement.pdf",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


# The identity block a real statement carries at the top of page 1.
RAW_STATEMENT_TEXT = (
    "1-234-56789-1234567-123-456-789-012-345\n"
    "ANYTOWN BANK\n"
    "1234 N MAIN ST APT#305\n"
    "SPRINGFIELD, IL 62704-1234\n"
    "Call 555-123-4567\n"
    "AccountNumber 1234567890\n"
    "Checking\n"
    "01/05 COFFEE SHOP 5.00\n"
)


# ── service-level tests ──────────────────────────────────────────────────────


async def test_csv_statement_parses_rows(session_factory, csv_document):
    async with session_factory() as session:
        count = await parse_service.parse_document(session, csv_document.document_id)
        await session.commit()
    assert count == 3

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        doc = await session.get(Document, csv_document.document_id)
    assert len(rows) == 3
    assert all(r.status == "staged" for r in rows)
    by_desc = {r.description: r for r in rows}
    assert by_desc["COFFEE SHOP"].amount == Decimal("-5.00")
    assert by_desc["DIRECT DEPOSIT"].amount == Decimal("2000.00")
    assert by_desc["GROCERY STORE"].amount == Decimal("-45.50")
    assert doc.parse_status == "complete"
    assert doc.llm_model is None  # CSV path doesn't use the LLM
    # Document.parsed_at is TIMESTAMP WITHOUT TIME ZONE — asyncpg rejects tz-aware
    # values on this column, so the service must write a naive UTC datetime.
    assert doc.parsed_at is not None
    assert doc.parsed_at.tzinfo is None


@pytest_asyncio.fixture
async def new_format_csv_document(session_factory, open_period, store):
    """The bank's current export: Debit/Credit split, an account-number column,
    a Status column, and a pending row that must not be posted."""
    key = f"{open_period.period_id}/AccountHistory.csv"
    store.files[key] = _text(
        "Account Number,Post Date,Check,Description,Debit,Credit,Status,Balance\n"
        '"2122902212",7/30/2026,,"WAL-MART ASSOCS. PAYROLL XXXXXX3311",,2541.90,Posted,\n'
        '"2122902212",7/28/2026,,"XX3178 MT DDA DEBIT VENMO  Zach John New York NY",160.00,,Posted,\n'
        '"2122902212",7/27/2026,,"PENDING COFFEE",4.50,,Pending,\n'
    )
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="AccountHistory.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def test_new_bank_format_parses_split_debit_credit(
    session_factory, new_format_csv_document
):
    async with session_factory() as session:
        count = await parse_service.parse_document(
            session, new_format_csv_document.document_id
        )
        await session.commit()
    assert count == 2  # the Pending row is not posted

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        doc = await session.get(Document, new_format_csv_document.document_id)

    by_desc = {r.description: r for r in rows}
    assert by_desc["WAL-MART ASSOCS. PAYROLL XXXXXX3311"].amount == Decimal("2541.90")
    assert by_desc["XX3178 MT DDA DEBIT VENMO  Zach John New York NY"].amount == Decimal("-160.00")
    assert not any("PENDING" in d for d in by_desc)
    # Resolved deterministically — the schema-mapper agent is not consulted.
    assert doc.llm_model is None


async def test_unknown_layout_falls_back_to_the_schema_mapper(
    session_factory, open_period, store, monkeypatch
):
    from app.agents.schema_mapper import ResolvedColumns

    async def fake_schema_mapper(prompt: str) -> ResolvedColumns:
        return ResolvedColumns(
            date_column="Fecha",
            description_columns=["Concepto"],
            debit_column="Cargo",
            credit_column="Abono",
        )

    stub_agent(monkeypatch, schema_mapper_agent, fake_schema_mapper)

    key = f"{open_period.period_id}/foreign.csv"
    store.files[key] = _text(
        "Fecha,Concepto,Cargo,Abono\n"
        "2026-03-01,SUPERMERCADO,54.20,\n"
        "2026-03-02,NOMINA,,1200.00\n"
    )
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="foreign.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        count = await parse_service.parse_document(session, doc.document_id)
        await session.commit()
    assert count == 2

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        parsed = await session.get(Document, doc.document_id)

    by_desc = {r.description: r.amount for r in rows}
    assert by_desc["SUPERMERCADO"] == Decimal("-54.20")
    assert by_desc["NOMINA"] == Decimal("1200.00")
    # The agent resolved the layout, so the document records which model did it.
    assert parsed.llm_model == SCHEMA_MAPPER_MODEL


async def test_xlsx_credit_card_signs_match(session_factory, xlsx_document):
    async with session_factory() as session:
        count = await parse_service.parse_document(session, xlsx_document.document_id)
        await session.commit()
    assert count == 2

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction).order_by(RawTransaction.amount))).all()
    assert rows[0].description == "WALMART"
    assert rows[0].amount == Decimal("-42.10")
    assert rows[1].description == "REFUND"
    assert rows[1].amount == Decimal("17.99")


async def test_paystub_maps_known_labels_and_flags_unknown(
    session_factory, paystub_document, monkeypatch
):
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: "stub paystub text")
    stub_agent(monkeypatch, paystub_agent,
        AsyncMock(return_value=ExtractedPaystubs(
            paystubs=[
                ExtractedPaystub(
                    pay_date=date(2026, 1, 15),
                    lines=[
                        PaystubLine(label="REGULAR EARNING", amount=Decimal("3000"), kind="earning"),
                        PaystubLine(label="INS MED U PT", amount=Decimal("125"), kind="deduction"),
                        PaystubLine(label="SOMETHING WEIRD", amount=Decimal("10"), kind="deduction"),
                        PaystubLine(label="NET PAY", amount=Decimal("2865"), kind="net_pay"),
                    ],
                    gross_pay=Decimal("3000"),
                    net_pay=Decimal("2865"),
                )
            ]
        )),
    )
    async with session_factory() as session:
        count = await parse_service.parse_document(session, paystub_document.document_id)
        await session.commit()
    # net_pay is now included as a transaction line; 3 P&L + 1 net_pay = 4 rows.
    assert count == 4

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        doc = await session.get(Document, paystub_document.document_id)

    by_desc = {r.description: r for r in rows}
    assert by_desc["REGULAR EARNING"].suggested_account_code == 400101
    assert by_desc["REGULAR EARNING"].classifier_confidence == Decimal("1.000")
    assert by_desc["REGULAR EARNING"].is_flagged is False
    assert by_desc["INS MED U PT"].suggested_account_code == 580101
    assert by_desc["INS MED U PT"].amount == Decimal("-125")  # deduction → negative
    assert by_desc["SOMETHING WEIRD"].suggested_account_code is None
    assert by_desc["SOMETHING WEIRD"].is_flagged is True
    assert by_desc["SOMETHING WEIRD"].classifier_confidence == Decimal("0")
    assert doc.llm_model is not None  # paystub path used the LLM


async def test_paystub_with_two_periods_extracts_all_lines(
    session_factory, paystub_document, monkeypatch
):
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: "stub two-period paystub text")
    stub_agent(monkeypatch, paystub_agent,
        AsyncMock(return_value=ExtractedPaystubs(
            paystubs=[
                ExtractedPaystub(
                    pay_date=date(2026, 1, 15),
                    lines=[
                        PaystubLine(label="REGULAR EARNING", amount=Decimal("3000"), kind="earning"),
                        PaystubLine(label="NET PAY", amount=Decimal("2750"), kind="net_pay"),
                    ],
                    gross_pay=Decimal("3000"),
                    net_pay=Decimal("2750"),
                ),
                ExtractedPaystub(
                    pay_date=date(2025, 12, 31),
                    lines=[
                        PaystubLine(label="REGULAR EARNING", amount=Decimal("3000"), kind="earning"),
                        PaystubLine(label="NET PAY", amount=Decimal("2750"), kind="net_pay"),
                    ],
                    gross_pay=Decimal("3000"),
                    net_pay=Decimal("2750"),
                ),
            ]
        )),
    )
    async with session_factory() as session:
        count = await parse_service.parse_document(session, paystub_document.document_id)
        await session.commit()
    # 1 earning + 1 net_pay per period × 2 periods = 4 rows
    assert count == 4

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    dates = {r.txn_date for r in rows}
    assert dates == {date(2026, 1, 15), date(2025, 12, 31)}


def _stock_paystub(*, with_earning: bool = True) -> ExtractedPaystubs:
    """The employer's stock contribution is printed twice: earned, then put into the stock."""
    lines = [
        PaystubLine(label="REGULAR EARNING", amount=Decimal("3000"), kind="earning"),
        PaystubLine(label="CO STK CONT", amount=Decimal("10.50"), kind="earning"),
        PaystubLine(label="CO STK CONT", amount=Decimal("10.50"), kind="deduction"),
        PaystubLine(label="STOCK PURCH", amount=Decimal("70"), kind="deduction"),
        PaystubLine(label="Net Pay", amount=Decimal("2930"), kind="net_pay"),
    ]
    if not with_earning:
        del lines[1]
    return ExtractedPaystubs(paystubs=[ExtractedPaystub(
        pay_date=date(2026, 1, 15), lines=lines, gross_pay=Decimal("3010.50"), net_pay=Decimal("2930"),
    )])


async def _parse_paystub(session_factory, document, monkeypatch, extracted) -> list[RawTransaction]:
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: "stub paystub text")
    stub_agent(monkeypatch, paystub_agent, AsyncMock(return_value=extracted))
    async with session_factory() as session:
        (await session.get(Document, document.document_id)).source_account_code = 100101
        await parse_service.parse_document(session, document.document_id)
        await session.commit()
        return list(await session.scalars(select(RawTransaction)))


async def test_paystub_label_on_both_sides_maps_by_side(session_factory, paystub_document, monkeypatch):
    rows = await _parse_paystub(session_factory, paystub_document, monkeypatch, _stock_paystub())
    stock = {r.amount: r.suggested_account_code for r in rows if r.description == "CO STK CONT"}
    assert stock == {Decimal("10.50"): 400104, Decimal("-10.50"): 110102}
    assert not any(r.is_flagged for r in rows)


@pytest.mark.parametrize(
    ("label", "matches"),
    [("INS MED U *", True), ("INS MED U PT", True), ("INS MED U", True), ("INS MED UX", False)],
)
def test_paystub_wildcard_ending_is_optional(label, matches):
    assert bool(parse_service._wildcard_to_regex("INS MED U *").match(label)) is matches


async def test_unbalanced_paystub_flags_its_net_pay(session_factory, paystub_document, monkeypatch):
    rows = await _parse_paystub(
        session_factory, paystub_document, monkeypatch, _stock_paystub(with_earning=False)
    )
    assert [r.description for r in rows if r.is_flagged] == ["Net Pay"]


@pytest.mark.parametrize("second_try_balances", [True, False])
async def test_paystub_agent_retries_an_unbalanced_paystub(second_try_balances):
    """A dropped line goes back to the model once; still off, it's let through for review."""
    replies = [_stock_paystub(with_earning=False), _stock_paystub(with_earning=second_try_balances)]
    prompts: list[str] = []

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts.append(str(messages[-1]))
        output = replies[len(prompts) - 1].model_dump(mode="json")
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    result = await paystub_agent.run("stub", model=FunctionModel(reply))
    assert len(prompts) == 2
    assert "off by -10.50" in prompts[1]
    assert result.output == replies[1]


# ── PDF statement extraction + scrubbing ─────────────────────────────────────


async def test_pdf_statement_parses_rows_and_scrubs_the_prompt(
    session_factory, statement_pdf_document, monkeypatch
):
    """The full-raw-text path: whatever pdfplumber returns becomes the prompt."""
    async with session_factory() as session:
        session.add(Term(term="Jane Doe", kind="name", source="user"))
        await session.commit()
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: RAW_STATEMENT_TEXT + "JANE DOE\n"
    )
    extractor = AsyncMock(return_value=ExtractedStatement(
        transactions=[
            ExtractedTxn(txn_date=date(2026, 1, 5), description="COFFEE SHOP", amount=-5.00),
        ]
    ))
    stub_agent(monkeypatch, statement_agent, extractor)

    async with session_factory() as session:
        count = await parse_service.parse_document(session, statement_pdf_document.document_id)
        await session.commit()
    assert count == 1

    prompt = extractor.await_args.args[0]
    # Nothing identifying survives.
    assert "1234567890" not in prompt
    assert "555-123-4567" not in prompt
    assert "1234 N MAIN ST" not in prompt
    assert "SPRINGFIELD, IL" not in prompt
    assert "JANE DOE" not in prompt
    # The signals the pipeline depends on do.
    assert "[ACCT ••7890]" in prompt
    assert "Checking" in prompt
    assert "01/05 COFFEE SHOP 5.00" in prompt

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        doc = await session.get(Document, statement_pdf_document.document_id)
    # The DB keeps the extractor's verbatim description; only the prompt is scrubbed.
    assert [r.description for r in rows] == ["COFFEE SHOP"]
    assert doc.llm_model is not None


async def test_pdf_statement_prompt_is_masked_and_rows_are_saved_with_real_names(
    session_factory, statement_pdf_document, monkeypatch
):
    async with session_factory() as session:
        session.add(Term(term="Acme Bank", kind="alias", alias="Bank A", source="user"))
        await session.commit()
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: "ACME BANK STATEMENT\n01/05 ACME BANK FEE 3.00\n"
    )
    extractor = AsyncMock(return_value=ExtractedStatement(
        transactions=[ExtractedTxn(txn_date=date(2026, 1, 5), description="Bank A FEE", amount=-3.00)]
    ))
    stub_agent(monkeypatch, statement_agent, extractor)

    async with session_factory() as session:
        await parse_service.parse_document(session, statement_pdf_document.document_id)
        await session.commit()

    prompt = extractor.await_args.args[0]
    assert "ACME" not in prompt.upper() and "01/05 Bank A FEE 3.00" in prompt
    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    assert [r.description for r in rows] == ["Acme Bank FEE"]


async def test_chart_of_accounts_names_survive_the_scrub(
    session_factory, statement_pdf_document, monkeypatch
):
    """`Checking` is a seeded account name — the orchestrator matches on it."""
    monkeypatch.setattr(
        file_readers,
        "extract_pdf_text",
        lambda data, name: "Checking 1234 N MAIN ST\nAccountNumber 1234567890\n",
    )
    extractor = AsyncMock(return_value=ExtractedStatement(transactions=[]))
    stub_agent(monkeypatch, statement_agent, extractor)

    async with session_factory() as session:
        await parse_service.parse_document(session, statement_pdf_document.document_id)
        await session.commit()

    prompt = extractor.await_args.args[0]
    assert "Checking" in prompt
    assert "1234567890" not in prompt


async def test_parsing_a_document_learns_the_name_above_its_address(
    session_factory, statement_pdf_document, monkeypatch
):
    monkeypatch.setattr(
        file_readers,
        "extract_pdf_text",
        lambda data, name: "JANE Q DOE\n1234 N MAIN ST\nSPRINGFIELD, IL 62704\n" + RAW_STATEMENT_TEXT,
    )
    stub_agent(monkeypatch, statement_agent, AsyncMock(return_value=ExtractedStatement(transactions=[])))

    async with session_factory() as session:
        await parse_service.parse_document(session, statement_pdf_document.document_id)
        await session.commit()

    async with session_factory() as session:
        learned = (await session.scalars(select(Term))).all()
    assert [(t.term, t.kind, t.source) for t in learned] == [("JANE Q DOE", "name", "detected")]


async def test_paystub_prompt_is_scrubbed(session_factory, paystub_document, monkeypatch):
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: "Emp #: 123456789\nREGULAR EARNING 3,000.00\n"
    )
    extractor = AsyncMock(return_value=ExtractedPaystubs(paystubs=[]))
    stub_agent(monkeypatch, paystub_agent, extractor)

    async with session_factory() as session:
        await parse_service.parse_document(session, paystub_document.document_id)
        await session.commit()

    prompt = extractor.await_args.args[0]
    assert "123456789" not in prompt
    # Payroll labels and amounts are the extraction payload — never touched.
    assert "REGULAR EARNING 3,000.00" in prompt


async def test_context_keeps_active_account_names(session_factory):
    async with session_factory() as session:
        ctx = await parse_service.load_context(session)
    assert "Checking" in ctx.keep_terms
    assert "Mastercard" in ctx.keep_terms


async def test_reparse_replaces_prior_rows(session_factory, csv_document):
    async with session_factory() as session:
        await parse_service.parse_document(session, csv_document.document_id)
        await session.commit()

    async with session_factory() as session:
        await parse_service.parse_document(session, csv_document.document_id)
        await session.commit()

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    assert len(rows) == 3  # not 6


async def test_duplicate_documents_flagged_on_second_pass(
    session_factory, csv_document, open_period, store
):
    async with session_factory() as session:
        await parse_service.parse_document(session, csv_document.document_id)
        await session.commit()

    # Upload the same CSV under a different document.
    key = f"{open_period.period_id}/bank-copy.csv"
    store.files[key] = store.files[csv_document.storage_key]

    async with session_factory() as session:
        dup = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="bank-copy.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(dup)
        await session.commit()
        await session.refresh(dup)

    async with session_factory() as session:
        await parse_service.parse_document(session, dup.document_id)
        await session.commit()

    async with session_factory() as session:
        dup_rows = (await session.scalars(
            select(RawTransaction).where(RawTransaction.document_id == dup.document_id)
        )).all()
    assert len(dup_rows) == 3
    assert all(r.is_duplicate for r in dup_rows)


async def test_parse_refuses_unknown_doc_type(
    session_factory, open_period, store
):
    """An 'unknown' doc_type must not silently fall through to the statement extractor."""
    key = f"{open_period.period_id}/mystery.pdf"
    store.files[key] = (b"%PDF-1.4 placeholder")

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="unknown",
            file_name="mystery.pdf",
            storage_key=key,
            source_account_code=None,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        with pytest.raises(ParseError, match="unknown"):
            await parse_service.parse_document(session, doc.document_id)

        # The service leaves marking the failure to its caller: rolled back,
        # the document is untouched.
        await session.rollback()
        refreshed = await session.get(Document, doc.document_id)
        assert refreshed.parse_status == "pending"


# ── HTTP route tests ─────────────────────────────────────────────────────────


async def test_parse_route_returns_document_with_complete_status(
    client: AsyncClient, csv_document, open_period
):
    response = await client.post(
        f"/api/periods/{open_period.period_id}/documents/{csv_document.document_id}/parse"
    )
    assert response.status_code == 200
    assert response.json()["parse_status"] == "complete"


async def test_transactions_list_rows(
    client: AsyncClient, csv_document, open_period
):
    await client.post(
        f"/api/periods/{open_period.period_id}/documents/{csv_document.document_id}/parse"
    )
    response = await client.get(f"/api/periods/{open_period.period_id}/transactions")
    assert response.status_code == 200
    descriptions = [t["description"] for t in response.json()]
    assert any("COFFEE SHOP" in d for d in descriptions)
    assert any("DIRECT DEPOSIT" in d for d in descriptions)


async def test_parse_route_marks_a_failed_parse(
    client: AsyncClient, csv_document, open_period, store, session_factory
):
    store.files.clear()
    response = await client.post(
        f"/api/periods/{open_period.period_id}/documents/{csv_document.document_id}/parse"
    )
    assert response.status_code == 400
    async with session_factory() as session:
        doc = await session.get(Document, csv_document.document_id)
    assert doc.parse_status == "failed"


async def test_parse_route_blocked_for_closed_period(
    client: AsyncClient, csv_document, open_period, session_factory
):
    async with session_factory() as session:
        await period_service.close_period(session, open_period.period_id)
        await session.commit()
    response = await client.post(
        f"/api/periods/{open_period.period_id}/documents/{csv_document.document_id}/parse"
    )
    assert response.status_code == 400
    assert "closed" in response.json()["detail"].lower()


# ── statement balance ────────────────────────────────────────────────────────


async def _csv_doc(session_factory, period, store, contents: str, document_type: str, source: int):
    key = f"{period.period_id}/{document_type}.csv"
    store.files[key] = _text(contents)
    async with session_factory() as session:
        doc = Document(
            period_id=period.period_id,
            document_type=document_type,
            file_name=f"{document_type}.csv",
            storage_key=key,
            source_account_code=source,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def _parse_and_get(session_factory, document_id) -> Document:
    async with session_factory() as session:
        await parse_service.parse_document(session, document_id)
        await session.commit()
    async with session_factory() as session:
        return await session.get(Document, document_id)


async def test_bank_statement_balance_is_the_last_row_in_the_period(
    session_factory, open_period, store
):
    doc = await _csv_doc(
        session_factory, open_period, store,
        "Date,Description,ChkRef,Amount,Balance\n"
        "1/2/26,COFFEE SHOP,,($5.00),$995.00\n"
        "1/30/26,GROCERY STORE,,($45.00),$950.00\n"
        "2/2/26,NEXT MONTH,,($50.00),$900.00\n",  # after period_end (Jan 31)
        "bank_statement", 100101,
    )
    assert (await _parse_and_get(session_factory, doc.document_id)).statement_balance == Decimal("950.00")


async def test_bank_statement_without_a_balance_column_has_no_statement_balance(
    session_factory, open_period, store
):
    doc = await _csv_doc(
        session_factory, open_period, store,
        "Date,Description,Amount\n1/2/26,COFFEE SHOP,($5.00)\n",
        "bank_statement", 100101,
    )
    assert (await _parse_and_get(session_factory, doc.document_id)).statement_balance is None


async def test_credit_card_balance_column_is_not_trusted(session_factory, open_period, store):
    doc = await _csv_doc(
        session_factory, open_period, store,
        "Date,Description,Amount,Balance\n1/2/26,COFFEE SHOP,($5.00),$995.00\n",
        "credit_card", 200101,
    )
    parsed = await _parse_and_get(session_factory, doc.document_id)
    assert parsed.parse_status == "complete"
    assert parsed.statement_balance is None


async def test_reparse_replaces_the_statement_balance(session_factory, open_period, store):
    doc = await _csv_doc(
        session_factory, open_period, store,
        "Date,Description,Amount,Balance\n1/2/26,COFFEE SHOP,($5.00),$995.00\n",
        "bank_statement", 100101,
    )
    assert (await _parse_and_get(session_factory, doc.document_id)).statement_balance == Decimal("995.00")

    store.files[doc_key(open_period, "bank_statement")] = _text(
        "Date,Description,Amount,Balance\n1/2/26,COFFEE SHOP,($5.00),$123.45\n"
    )
    assert (await _parse_and_get(session_factory, doc.document_id)).statement_balance == Decimal("123.45")


def doc_key(period, document_type: str) -> str:
    return f"{period.period_id}/{document_type}.csv"


# ── mortgage statement tests ──────────────────────────────────────────────────


@pytest_asyncio.fixture
async def mortgage_document(session_factory, open_period, store):
    """A mortgage statement PDF document. The PDF text extractor is monkeypatched."""
    key = f"{open_period.period_id}/mortgage.pdf"
    store.files[key] = (b"%PDF-1.4 placeholder")

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="mortgage_statement",
            file_name="mortgage.pdf",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def test_mortgage_statement_monthly_payment(
    session_factory, mortgage_document, monkeypatch
):
    """Regular monthly statement: principal, interest, and an escrow deposit."""
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: "stub mortgage text"
    )
    stub_agent(monkeypatch, mortgage_agent,
        AsyncMock(return_value=ExtractedMortgage(
            payment_date=date(2026, 1, 1),
            principal=Decimal("450.00"),
            interest=Decimal("1200.00"),
            escrow=Decimal("350.00"),
            property_tax=Decimal("0"),
            home_insurance=Decimal("0"),
        )),
    )
    async with session_factory() as session:
        count = await parse_service.parse_document(session, mortgage_document.document_id)
        await session.commit()
    assert count == 3

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        doc = await session.get(Document, mortgage_document.document_id)

    assert len(rows) == 3
    by_desc = {r.description: r for r in rows}
    assert by_desc["Mortgage Principal"].amount == Decimal("-450.00")
    assert by_desc["Mortgage Interest"].amount == Decimal("-1200.00")
    assert by_desc["Escrow Deposit"].amount == Decimal("-350.00")
    assert all(r.status == "staged" for r in rows)
    assert by_desc["Mortgage Principal"].suggested_account_code == 210102
    assert by_desc["Mortgage Interest"].suggested_account_code == 510101
    assert by_desc["Escrow Deposit"].suggested_account_code == 100202
    assert all(r.classifier_confidence == Decimal("1.000") for r in rows)
    assert doc.parse_status == "complete"
    assert doc.llm_model is not None


async def test_mortgage_escrow_disbursement(
    session_factory, mortgage_document, monkeypatch
):
    """Escrow analysis statement: all five components present."""
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: "stub mortgage text"
    )
    stub_agent(monkeypatch, mortgage_agent,
        AsyncMock(return_value=ExtractedMortgage(
            payment_date=date(2026, 1, 1),
            principal=Decimal("450.00"),
            interest=Decimal("1200.00"),
            escrow=Decimal("350.00"),
            property_tax=Decimal("2100.00"),
            home_insurance=Decimal("900.00"),
        )),
    )
    async with session_factory() as session:
        count = await parse_service.parse_document(session, mortgage_document.document_id)
        await session.commit()
    assert count == 5

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()

    by_desc = {r.description: r for r in rows}
    assert by_desc["Escrow Deposit"].suggested_account_code == 100202
    assert by_desc["Property Tax"].suggested_account_code == 510102
    assert by_desc["Home Insurance"].suggested_account_code == 510103


async def test_mortgage_statement_omits_zero_components(
    session_factory, mortgage_document, monkeypatch
):
    """Components with zero amount are skipped (e.g. no escrow on some loans)."""
    monkeypatch.setattr(
        file_readers, "extract_pdf_text", lambda data, name: "stub mortgage text"
    )
    stub_agent(monkeypatch, mortgage_agent,
        AsyncMock(return_value=ExtractedMortgage(
            payment_date=date(2026, 1, 1),
            principal=Decimal("500.00"),
            interest=Decimal("1100.00"),
            escrow=Decimal("0"),
            property_tax=Decimal("0"),
            home_insurance=Decimal("0"),
        )),
    )
    async with session_factory() as session:
        count = await parse_service.parse_document(session, mortgage_document.document_id)
        await session.commit()
    assert count == 2

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    descriptions = {r.description for r in rows}
    assert descriptions == {"Mortgage Principal", "Mortgage Interest"}


async def test_mortgage_must_be_pdf(
    session_factory, open_period, store, monkeypatch
):
    key = f"{open_period.period_id}/mortgage.csv"
    store.files[key] = _text("not,a,pdf\n")

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="mortgage_statement",
            file_name="mortgage.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        with pytest.raises(ParseError, match="must be .pdf"):
            await parse_service.parse_document(session, doc.document_id)


# ── opening-balance tests ────────────────────────────────────────────────────


def _opening_balances_xlsx(rows: list[tuple[int, float]]) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["account_code", "balance"])
    for code, bal in rows:
        ws.append([code, bal])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


@pytest_asyncio.fixture
async def opening_balances_document(session_factory, open_period, store):
    key = f"{open_period.period_id}/opening.xlsx"
    store.files[key] = _opening_balances_xlsx([
            (100101, 5200.00),    # Checking — Asset, debit-normal, positive
            (110102, 18000.00),   # ASPP — Asset
            (200101, -1400.00),   # Mastercard — Liability, credit-normal, negative
        ],
    )

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="opening_balances",
            file_name="opening.xlsx",
            storage_key=key,
            source_account_code=None,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def test_opening_balances_creates_balanced_journal_entry(
    session_factory, opening_balances_document
):
    async with session_factory() as session:
        line_count = await parse_service.parse_document(session, opening_balances_document.document_id)
        await session.commit()

    # 3 input rows + 1 equity offset
    assert line_count == 4

    async with session_factory() as session:
        # No RawTransactions written
        raw = (await session.scalars(select(RawTransaction))).all()
        assert raw == []

        entries = (await session.scalars(select(JournalEntry))).all()
        assert len(entries) == 1
        entry = entries[0]
        assert entry.source_type == "adjusting"
        assert entry.is_adjusting is True
        assert entry.created_by == "python"
        assert entry.source_document_id == opening_balances_document.document_id

        lines = (await session.scalars(
            select(JournalLine).where(JournalLine.entry_id == entry.entry_id)
        )).all()

    by_account = {line.account_code: line for line in lines}
    assert by_account[100101].debit_amount == Decimal("5200.00")
    assert by_account[100101].credit_amount == Decimal("0")
    assert by_account[110102].debit_amount == Decimal("18000.00")
    assert by_account[200101].credit_amount == Decimal("1400.00")
    assert by_account[200101].debit_amount == Decimal("0")
    # Equity offset balances the entry: debits 23200, credits 1400 → 21800 credit
    assert by_account[300102].credit_amount == Decimal("21800.00")

    total_debits = sum(line.debit_amount for line in lines)
    total_credits = sum(line.credit_amount for line in lines)
    assert total_debits == total_credits


async def test_opening_balances_reparse_replaces_the_entry(
    session_factory, opening_balances_document
):
    """Parsing opening balances twice leaves one entry, never a double count."""
    for _ in range(2):
        async with session_factory() as session:
            await parse_service.parse_document(session, opening_balances_document.document_id)
            await session.commit()

    async with session_factory() as session:
        entries = (await session.scalars(select(JournalEntry))).all()
        lines = (await session.scalars(select(JournalLine))).all()
    assert len(entries) == 1
    assert len(lines) == 4


async def test_opening_balances_rejects_wrong_sign(
    session_factory, open_period, store
):
    key = f"{open_period.period_id}/bad-signs.xlsx"
    # Liability given as a positive number — should be negative.
    store.files[key] = _opening_balances_xlsx([(200101, 1500.00)])

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="opening_balances",
            file_name="bad-signs.xlsx",
            storage_key=key,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        with pytest.raises(ParseError, match="negative number"):
            await parse_service.parse_document(session, doc.document_id)


async def test_opening_balances_skips_zero_rows(
    session_factory, open_period, store
):
    key = f"{open_period.period_id}/zeros.xlsx"
    store.files[key] = _opening_balances_xlsx([
            (100101, 1000.00),
            (110102, 0),  # skip
            (200101, -500.00),
        ],
    )

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="opening_balances",
            file_name="zeros.xlsx",
            storage_key=key,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        line_count = await parse_service.parse_document(session, doc.document_id)
        await session.commit()
    # 2 non-zero + 1 offset
    assert line_count == 3


# ── file readers: encoding + error-message hygiene ───────────────────────────


def test_cp1252_csv_is_read_rather_than_rejected():
    # Banks still ship Windows-encoded exports; the 0x92 curly apostrophe in
    # "MCDONALD'S" is not valid UTF-8 and used to fail the whole document.
    data = b"Date,Description,Amount\n1/2/26,MCDONALD\x92S CAF\xc9,-5.00\n"
    rows = extract_csv_rows(data, "windows.csv")
    assert rows[0]["Description"] == "MCDONALD’S CAFÉ"


def test_utf8_csv_still_wins_over_the_cp1252_fallback():
    data = "Date,Description,Amount\n1/2/26,CAFÉ MØLLER,-5.00\n".encode()
    assert extract_csv_rows(data, "utf8.csv")[0]["Description"] == "CAFÉ MØLLER"


@pytest.mark.parametrize(
    "name,contents",
    [
        ("statement.csv", b""),
        ("statement.pdf", b"not a pdf"),
        ("statement.xlsx", b"not a workbook"),
    ],
)
def test_read_errors_name_the_file(name, contents):
    # The message reaches the orchestrator prompt via the digest peek; it may
    # carry the file name (which the digest scrubs). The readers are not given
    # the storage key, so the period UUID cannot appear.
    reader = {
        ".csv": extract_csv_rows,
        ".pdf": extract_pdf_text,
        ".xlsx": extract_xlsx_rows,
    }[name[name.rindex("."):]]

    with pytest.raises(ParseError) as exc:
        reader(contents, name)
    assert name in str(exc.value)


# ── missing stored file ──────────────────────────────────────────────────────


async def test_parse_fails_when_document_has_no_storage_key(session_factory, open_period):
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="gone.csv",
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    async with session_factory() as session:
        with pytest.raises(ParseError, match="gone.csv is missing"):
            await parse_service.parse_document(session, doc.document_id)
        # The service leaves marking the failure to its caller: rolled back,
        # the document is untouched.
        await session.rollback()
        refreshed = await session.get(Document, doc.document_id)
        assert refreshed.parse_status == "pending"


async def test_parse_fails_when_file_is_missing_from_store(
    session_factory, csv_document, store
):
    store.files.clear()

    async with session_factory() as session:
        with pytest.raises(ParseError, match="bank.csv is missing"):
            await parse_service.parse_document(session, csv_document.document_id)
        # The service leaves marking the failure to its caller: rolled back,
        # the document is untouched.
        await session.rollback()
        refreshed = await session.get(Document, csv_document.document_id)
        assert refreshed.parse_status == "pending"


@pytest.mark.parametrize("principal_balance, expected", [(Decimal("250000.00"), Decimal("250000.00")), (None, None)])
async def test_mortgage_statement_balance_is_its_principal_balance(
    session_factory, mortgage_document, monkeypatch, principal_balance, expected
):
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: "stub mortgage text")
    stub_agent(monkeypatch, mortgage_agent,
        AsyncMock(return_value=ExtractedMortgage(
            payment_date=date(2026, 1, 1),
            principal=Decimal("450.00"),
            interest=Decimal("1200.00"),
            escrow=Decimal("350.00"),
            property_tax=Decimal("0"),
            home_insurance=Decimal("0"),
            principal_balance=principal_balance,
        )),
    )
    parsed = await _parse_and_get(session_factory, mortgage_document.document_id)
    assert parsed.statement_balance == expected
