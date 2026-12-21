"""Tests for the close workflow: ingest, get_state and each step, service and HTTP route.

The router agent is stubbed with `stub_agent`;
sub-agents (statement/paystub/mortgage) and the classifier are stubbed where
needed so tests run without network or real Anthropic calls.
"""

import json
import uuid
from datetime import date
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import openpyxl
import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.paystub import paystub_agent
from app.agents.reconciliation import AccountAnalysis, ReconciliationAnalysis, reconciliation_agent
from app.agents.router import DocumentPlan, RoutingPlan, router_agent
from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.reconciliation import Reconciliation
from app.services import apns as apns_service
from app.services import classify as classify_service
from app.services import parse as parse_service
from app.services import period as period_service
from app.services import route as route_service
from app.services import term as term_service
from app.services.scrub import PrivateTerm
from app.workflows import close
from tests.conftest import stub_agent

# ── fixtures ─────────────────────────────────────────────────────────────────


async def _run(session, period_id) -> SimpleNamespace:
    """Run the orchestration stream to the end and return its `complete` event."""
    complete: dict = {}
    async for event in close.ingest(session, await session.get(Period, period_id)):
        if event["event"] == "complete":
            complete = event
    return SimpleNamespace(**complete)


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
                # The rest are for the step tests: an investment account, the
                # accounts closing and unrealized G/L post to, and two categories.
                Account(account_code=110101, account_name="Brokerage", account_type="Asset",
                        sub_category="Investments", normal_balance="debit"),
                Account(account_code=400101, account_name="Salary", account_type="Income",
                        sub_category="Earned Income", normal_balance="credit"),
                Account(account_code=410103, account_name="Unrealized Market Gain/Loss",
                        account_type="Income", sub_category="Investment Income", normal_balance="credit"),
                Account(account_code=520101, account_name="Groceries", account_type="Expense",
                        sub_category="Food", normal_balance="debit"),
                Account(account_code=300103, account_name="Current Period Net Income",
                        account_type="Equity", sub_category="Retained Equity", normal_balance="credit"),
                Account(account_code=300102, account_name="Prior Period Net Worth",
                        account_type="Equity", sub_category="Retained Equity", normal_balance="credit"),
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
async def csv_bank_doc(session_factory, open_period, store):
    key = f"{open_period.period_id}/bank.csv"
    store.files[key] = (
        b"Date,Description,ChkRef,Amount,Balance\n"
        b"1/2/26,COFFEE SHOP,,($5.00),$995.00\n"
        b'1/3/26,DIRECT DEPOSIT,,"$2,000.00","$2,995.00"\n'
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
async def xlsx_card_doc(session_factory, open_period, store):
    key = f"{open_period.period_id}/card.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Date", "Transaction", "Name", "Memo", "Amount"])
    ws.append([date(2026, 1, 5), "DEBIT", "WALMART", "", -42.10])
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
async def mislabeled_csv_doc(session_factory, open_period, store):
    """A CSV uploaded with the wrong declared type (credit_card) — actually a bank statement."""
    key = f"{open_period.period_id}/mislabeled.csv"
    store.files[key] = (
        b"Date,Description,ChkRef,Amount,Balance\n"
        b"1/4/26,RENT CHECK,,($1500.00),$1000.00\n"
    )
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="credit_card",  # WRONG — orchestrator should correct this
            file_name="mislabeled.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


# ── service-level tests ──────────────────────────────────────────────────────


async def test_orchestrate_parses_all_pending_documents(
    session_factory, csv_bank_doc, xlsx_card_doc, open_period, monkeypatch
):
    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=csv_bank_doc.document_id,
                resolved_type="bank_statement",
                type_reason="Bank checking activity.",
                resolved_source_account_code=100101,
                source_account_reason="Checking account on statement.",
            ),
            DocumentPlan(
                document_id=xlsx_card_doc.document_id,
                resolved_type="credit_card",
                type_reason="Credit card transactions.",
                resolved_source_account_code=200101,
                source_account_reason="Mastercard activity.",
            ),
        ])),
    )
    # Stub the classifier so we don't make real LLM calls.
    monkeypatch.setattr(
        classify_service,
        "classify_period",
        AsyncMock(return_value=0),
    )

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 2
    assert result.failed == 0
    assert result.classifier_ran is True

    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
        docs = (await session.scalars(select(Document))).all()
    assert len(rows) == 3  # 2 from bank, 1 from card
    assert all(d.parse_status == "complete" for d in docs)


async def test_orchestrate_corrects_wrong_document_type(
    session_factory, mislabeled_csv_doc, open_period, monkeypatch
):
    """When the user uploads a CSV under the wrong document_type, the
    orchestrator's resolved_type should override and the document_type column
    should be updated before parse runs."""
    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=mislabeled_csv_doc.document_id,
                resolved_type="bank_statement",  # correction
                type_reason="Header shows Balance column typical of a checking account.",
                resolved_source_account_code=100101,
                source_account_reason="Checking account.",
            ),
        ])),
    )
    monkeypatch.setattr(
        classify_service,
        "classify_period",
        AsyncMock(return_value=0),
    )

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 1

    async with session_factory() as session:
        doc = await session.get(Document, mislabeled_csv_doc.document_id)
    assert doc.document_type == "bank_statement"
    assert doc.parse_status == "complete"


async def test_orchestrate_skips_classifier_when_no_bank_or_credit(
    session_factory, open_period, store, monkeypatch
):
    """When the plan has only non-classifiable documents (e.g. paystub), the
    classifier should NOT be invoked."""
    key = f"{open_period.period_id}/paystub.pdf"
    store.files[key] = b"%PDF-1.4 placeholder"

    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="paystub",
            file_name="paystub.pdf",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=doc.document_id,
                resolved_type="paystub",
                type_reason="Paystub format.",
                resolved_source_account_code=100101,
                source_account_reason="Net pay deposited to checking.",
            ),
        ])),
    )
    classifier_mock = AsyncMock(return_value=0)
    monkeypatch.setattr(classify_service, "classify_period", classifier_mock)
    # Also stub the paystub extractor — parse path will try to run it.
    from app.agents.paystub import ExtractedPaystub, ExtractedPaystubs, PaystubLine
    monkeypatch.setattr(
        "app.services.file_readers.extract_pdf_text", lambda data, name: "stub paystub text"
    )
    stub_agent(monkeypatch, paystub_agent,
        AsyncMock(return_value=ExtractedPaystubs(paystubs=[
            ExtractedPaystub(
                pay_date=date(2026, 1, 15),
                lines=[PaystubLine(label="NET PAY", amount=Decimal("100"), kind="net_pay")],
                gross_pay=Decimal("100"),
                net_pay=Decimal("100"),
            )
        ])),
    )

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 1
    assert result.classifier_ran is False
    classifier_mock.assert_not_awaited()


async def test_orchestrate_one_failure_does_not_block_others(
    session_factory, csv_bank_doc, open_period, store, monkeypatch
):
    """A document the orchestrator routes to an unsupported shape (here: paystub
    with a .csv extension) should fail per-doc without stopping the rest."""
    key = f"{open_period.period_id}/bad.csv"
    store.files[key] = b"garbage,here\nfoo,bar\n"

    async with session_factory() as session:
        bad = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="bad.csv",
            storage_key=key,
            source_account_code=100101,
            parse_status="pending",
        )
        session.add(bad)
        await session.commit()
        await session.refresh(bad)

    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=bad.document_id,
                # Force a path that mismatches the file: paystub requires .pdf
                resolved_type="paystub",
                type_reason="(forced bad route to trigger failure)",
                resolved_source_account_code=100101,
                source_account_reason="Checking account.",
            ),
            DocumentPlan(
                document_id=csv_bank_doc.document_id,
                resolved_type="bank_statement",
                type_reason="ok",
                resolved_source_account_code=100101,
                source_account_reason="Checking account.",
            ),
        ])),
    )

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 1
    assert result.failed == 1

    # The failure is recorded, and the document after it still parsed and saved.
    async with session_factory() as session:
        assert (await session.get(Document, bad.document_id)).parse_status == "failed"
        assert (await session.get(Document, csv_bank_doc.document_id)).parse_status == "complete"
        rows = (await session.scalars(
            select(RawTransaction).where(RawTransaction.document_id == csv_bank_doc.document_id)
        )).all()
    assert rows


async def test_orchestrate_unresolved_source_account_is_needs_review(
    session_factory, csv_bank_doc, open_period, monkeypatch
):
    """When the orchestrator can't match a source account, the step should be
    reported as needs_review and the document should remain at parse_status=pending
    so the user can assign an account and click Parse on that row."""
    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=csv_bank_doc.document_id,
                resolved_type="bank_statement",
                type_reason="ok",
                resolved_source_account_code=None,
                source_account_reason="No account name or last-4 found in content.",
            ),
        ])),
    )
    classifier_mock = AsyncMock(return_value=0)
    monkeypatch.setattr(classify_service, "classify_period", classifier_mock)

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 0
    assert result.failed == 0
    assert result.needs_review == 1
    assert result.classifier_ran is False
    classifier_mock.assert_not_awaited()

    async with session_factory() as session:
        doc = await session.get(Document, csv_bank_doc.document_id)
    assert doc.parse_status == "pending"


async def test_orchestrate_no_pending_documents_is_noop(
    session_factory, open_period, monkeypatch
):
    called = AsyncMock()
    stub_agent(monkeypatch, router_agent, called)

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 0
    assert result.failed == 0
    called.assert_not_awaited()


# ── ingest efficiency ────────────────────────────────────────────────────────
#
# Each file is read and decoded once, the model calls run concurrently (capped),
# and the account queries don't grow with the documents' lines.


async def _pdf_docs(session_factory, period, store, names, document_type="bank_statement"):
    docs = []
    async with session_factory() as session:
        for name in names:
            key = f"{period.period_id}/{name}"
            store.files[key] = b"%PDF-1.4 placeholder"
            doc = Document(
                period_id=period.period_id,
                document_type=document_type,
                file_name=name,
                storage_key=key,
                source_account_code=100101,
                parse_status="pending",
            )
            session.add(doc)
            docs.append(doc)
        await session.commit()
    return docs


def _route_all(monkeypatch, docs, resolved_type="bank_statement"):
    stub_agent(monkeypatch, router_agent, AsyncMock(return_value=RoutingPlan(steps=[
        DocumentPlan(
            document_id=d.document_id,
            resolved_type=resolved_type,
            type_reason="ok",
            resolved_source_account_code=100101,
            source_account_reason="Checking account.",
        )
        for d in docs
    ])))


async def test_ingest_reads_and_decodes_each_file_once(
    session_factory, open_period, store, monkeypatch
):
    from app.agents.statement import ExtractedStatement, statement_agent
    from app.services import file_readers

    docs = await _pdf_docs(session_factory, open_period, store, ["a.pdf", "b.pdf"])
    reads, decodes = [], []
    real_read = store.read

    async def counting_read(key):
        reads.append(key)
        return await real_read(key)

    def counting_decode(data, name):
        decodes.append(name)
        return "01/05 COFFEE 5.00"

    monkeypatch.setattr(store, "read", counting_read)
    monkeypatch.setattr(file_readers, "extract_pdf_text", counting_decode)
    _route_all(monkeypatch, docs)
    stub_agent(monkeypatch, statement_agent, AsyncMock(return_value=ExtractedStatement(transactions=[])))
    monkeypatch.setattr(classify_service, "classify_period", AsyncMock(return_value=0))

    async with session_factory() as session:
        result = await _run(session, open_period.period_id)

    assert result.parsed == 2
    assert sorted(reads) == sorted(d.storage_key for d in docs)
    assert sorted(decodes) == ["a.pdf", "b.pdf"]


async def test_ingest_runs_extractions_concurrently_and_saves_in_order(
    session_factory, open_period, store, monkeypatch
):
    import asyncio

    from app.agents.statement import ExtractedStatement, ExtractedTxn, statement_agent
    from app.services import file_readers

    names = ["a.pdf", "b.pdf", "c.pdf"]
    docs = await _pdf_docs(session_factory, open_period, store, names)
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: f"FILE {name}")
    _route_all(monkeypatch, docs)
    monkeypatch.setattr(classify_service, "classify_period", AsyncMock(return_value=0))

    in_flight = 0
    peak = 0
    all_started = asyncio.Event()
    started = 0

    async def extractor(prompt):
        nonlocal in_flight, peak, started
        in_flight += 1
        started += 1
        peak = max(peak, in_flight)
        if started == len(names):
            all_started.set()
        # Each call waits for the others: run one at a time, this would time out.
        await asyncio.wait_for(all_started.wait(), timeout=2)
        in_flight -= 1
        return ExtractedStatement(transactions=[
            ExtractedTxn(txn_date=date(2026, 1, 5), description=prompt, amount=Decimal("-1.00"))
        ])

    stub_agent(monkeypatch, statement_agent, extractor)

    events = []
    async with session_factory() as session:
        async for event in close.ingest(session, await session.get(Period, open_period.period_id)):
            events.append(event)

    assert peak == len(names)
    assert [e["file_name"] for e in events if e["event"] == "parsed"] == names
    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    assert len(rows) == len(names)


async def test_a_term_learned_from_one_document_is_redacted_from_the_next(
    session_factory, open_period, store, monkeypatch
):
    from app.agents.statement import ExtractedStatement, statement_agent
    from app.services import file_readers

    docs = await _pdf_docs(session_factory, open_period, store, ["first.pdf", "second.pdf"])
    texts = {
        # The name above an address is what the rules learn.
        "first.pdf": "JANE Q DOE\n1234 N MAIN ST\nSPRINGFIELD, IL 62704\n01/05 COFFEE 5.00\n",
        # An unlabelled mention the rules alone wouldn't catch.
        "second.pdf": "01/09 ZELLE FROM JANE Q DOE 40.00\n",
    }
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: texts[name])
    _route_all(monkeypatch, docs)
    extractor = AsyncMock(return_value=ExtractedStatement(transactions=[]))
    stub_agent(monkeypatch, statement_agent, extractor)
    monkeypatch.setattr(classify_service, "classify_period", AsyncMock(return_value=0))

    async with session_factory() as session:
        await _run(session, open_period.period_id)

    prompts = [c.args[0] for c in extractor.await_args_list]
    assert len(prompts) == 2
    assert all("JANE Q DOE" not in p for p in prompts)
    assert any("ZELLE FROM" in p for p in prompts)


async def test_account_queries_do_not_grow_with_paystub_lines(
    session_factory, db_engine, open_period, store, monkeypatch
):
    from sqlalchemy import event

    from app.agents.paystub import ExtractedPaystub, ExtractedPaystubs, PaystubLine
    from app.services import file_readers

    async with session_factory() as session:
        session.add(Account(account_code=500101, account_name="Medical", account_type="Expense",
                            sub_category="Health", normal_balance="debit", paystub_mapping="INS MED *"))
        await session.commit()
    docs = await _pdf_docs(session_factory, open_period, store, ["paystub.pdf"], "paystub")
    monkeypatch.setattr(file_readers, "extract_pdf_text", lambda data, name: "stub paystub text")
    _route_all(monkeypatch, docs, "paystub")
    lines = [PaystubLine(label=f"INS MED {i}", amount=Decimal("10"), kind="deduction") for i in range(30)]
    stub_agent(monkeypatch, paystub_agent, AsyncMock(return_value=ExtractedPaystubs(paystubs=[
        ExtractedPaystub(pay_date=date(2026, 1, 15), lines=lines,
                         gross_pay=Decimal("300"), net_pay=Decimal("0")),
    ])))

    account_queries = []

    def count(conn, cursor, statement, *args):
        if "FROM accounts" in statement:
            account_queries.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", count)
    try:
        async with session_factory() as session:
            result = await _run(session, open_period.period_id)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", count)

    assert result.parsed == 1
    # The router's chart of accounts and the parse context: two, however many lines.
    assert len(account_queries) == 2
    async with session_factory() as session:
        rows = (await session.scalars(select(RawTransaction))).all()
    assert {r.suggested_account_code for r in rows} == {500101}


# ── digest scrubbing ─────────────────────────────────────────────────────────
#
# The 2500-char peek is the highest-PII payload in the pipeline: the top of a
# statement is exactly where the holder's name, address, and full account number
# sit. These tests need no DB — the digest only reads the file from the store.


async def _digest_for(store, name: str, contents: str, keep_terms=(), redact_terms=()):
    key = f"{uuid.uuid4()}/{name}"
    store.files[key] = contents.encode()
    doc = Document(
        document_id=uuid.uuid4(),
        period_id=uuid.uuid4(),
        document_type="unknown",
        file_name=name,
        storage_key=key,
        parse_status="pending",
    )
    return route_service.build_digest(doc, await close._read(doc), keep_terms, redact_terms)


async def test_csv_digest_peek_is_scrubbed(store):
    digest = await _digest_for(
        store,
        "bank.csv",
        "Date,Description,ChkRef,Amount\n"
        "1/2/26,COFFEE SHOP 88293847192830429,,($5.00)\n",
    )
    assert "88293847192830429" not in digest.content_peek
    assert "[NUM ••0429]" in digest.content_peek
    # The merchant, date, and amount all still route the document.
    assert "COFFEE SHOP" in digest.content_peek
    assert "($5.00)" in digest.content_peek


async def test_csv_digest_keeps_institution_name_via_keep_terms(store):
    digest = await _digest_for(
        store,
        "bank.csv",
        "Date,Description,Amount\n1/2/26,Bank OZK Checking transfer,($5.00)\n",
        keep_terms=["Bank OZK Checking"],
    )
    assert "Bank OZK Checking" in digest.content_peek


async def test_digest_file_name_is_scrubbed_but_keeps_its_last4(store):
    digest = await _digest_for(
        store,
        "Jane Doe Credit Card - 6120.csv",
        "Date,Description,Amount\n1/2/26,X,1\n",
        redact_terms=[PrivateTerm("Jane Doe", "name")],
    )
    assert "Jane Doe" not in digest.file_name
    # "6120" is the account last-4 the orchestrator matches on.
    assert "6120" in digest.file_name


NEW_FORMAT_CSV = (
    "Account Number,Post Date,Check,Description,Debit,Credit,Status,Balance\n"
    '"{acct}",7/30/2026,1042,"WAL-MART ASSOCS. PAYROLL",,2541.90,Posted,\n'
)


@pytest.mark.parametrize("acct", ["2122902212", "21229022", "2122902"])
async def test_identifier_columns_are_masked_in_the_digest_at_any_length(store, acct):
    # The generic digit-run rule needs 9+ digits, so before `redact_columns` the
    # 7- and 8-digit cases reached the orchestrator prompt in full.
    digest = await _digest_for(store, "bank.csv", NEW_FORMAT_CSV.format(acct=acct))
    assert acct not in digest.content_peek
    assert f"••{acct[-4:]}" in digest.content_peek
    # The last 4 is what the orchestrator matches a statement to its account on.


async def test_check_number_column_is_masked_in_the_digest(store):
    digest = await _digest_for(store, "bank.csv", NEW_FORMAT_CSV.format(acct="2122902212"))
    assert "Check=••1042" in digest.content_peek


async def test_digest_keeps_the_columns_the_orchestrator_routes_on(store):
    digest = await _digest_for(store, "bank.csv", NEW_FORMAT_CSV.format(acct="2122902212"))
    assert "WAL-MART ASSOCS. PAYROLL" in digest.content_peek
    assert "2541.90" in digest.content_peek
    assert "Post Date=7/30/2026" in digest.content_peek


async def test_unreadable_file_error_is_scrubbed_but_stays_diagnostic(store):
    # The read-failure peek quotes the file name, so it carries exactly the PII the
    # rest of the digest is scrubbed for. It is redacted like anything else — while
    # staying readable enough to diagnose the failure.
    digest = await _digest_for(store, "Jane Doe Statement 1234567890.csv", "")
    assert "could not read file" in digest.content_peek
    assert "1234567890" not in digest.content_peek
    assert "1234567890" not in digest.file_name


# ── HTTP route tests ─────────────────────────────────────────────────────────


async def test_stream_route_reports_the_result(
    client: AsyncClient, csv_bank_doc, open_period, monkeypatch
):
    stub_agent(monkeypatch, router_agent,
        AsyncMock(return_value=RoutingPlan(steps=[
            DocumentPlan(
                document_id=csv_bank_doc.document_id,
                resolved_type="bank_statement",
                type_reason="ok",
                resolved_source_account_code=100101,
                source_account_reason="Checking account.",
            ),
        ])),
    )

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/ingest"
    )
    assert response.status_code == 200
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    complete = next(e for e in events if e["event"] == "complete")
    assert complete["parsed"] == 1
    assert complete["failed"] == 0


# ── state and steps ──────────────────────────────────────────────────────────

BALANCE_CODES = (100101, 200101, 110101)


async def _doc(factory, period, *, source=100101, name="bank.csv", parse_status="complete") -> Document:
    async with factory() as session:
        doc = Document(
            period_id=period.period_id,
            document_type="bank_statement",
            file_name=name,
            source_account_code=source,
            parse_status=parse_status,
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def _txn(factory, period, doc, *, status, account=520101, amount="-5.00", desc="COFFEE") -> None:
    async with factory() as session:
        session.add(RawTransaction(
            document_id=doc.document_id,
            period_id=period.period_id,
            txn_date=date(2026, 1, 2),
            description=desc,
            amount=Decimal(amount),
            suggested_account_code=account,
            classifier_confidence=Decimal("0.9"),
            status=status,
        ))
        await session.commit()


async def _state(factory, period_id):
    async with factory() as session:
        return await close.get_state(session, await session.get(Period, period_id))


def _steps(state) -> dict:
    return {s.key: s for s in state.steps}


async def _balances(client, period, values: dict[int, str]):
    return await client.post(
        f"/api/periods/{period.period_id}/close/balances",
        json=[{"account_code": c, "stated_balance": v} for c, v in values.items()],
    )


async def test_state_starts_on_ingest_and_moves_through_review_and_post(
    session_factory, open_period, csv_bank_doc
):
    state = await _state(session_factory, open_period.period_id)
    assert state.current_step == "ingest"
    assert _steps(state)["ingest"].blocked_reason is None  # one click parses it

    async with session_factory() as session:
        doc = await session.get(Document, csv_bank_doc.document_id)
        doc.parse_status = "complete"
        await session.commit()
    await _txn(session_factory, open_period, csv_bank_doc, status="staged")
    state = await _state(session_factory, open_period.period_id)
    assert state.current_step == "review"
    assert _steps(state)["review"].blocked_reason == "1 transaction to review"
    assert _steps(state)["close"].blocked_reason == "Finish review first"


async def test_a_month_with_no_documents_starts_on_ingest(session_factory, open_period):
    state = await _state(session_factory, open_period.period_id)
    assert state.current_step == "ingest"
    assert not _steps(state)["ingest"].done
    assert _steps(state)["ingest"].blocked_reason == "Upload this month's statements"


async def test_failed_document_blocks_ingest(session_factory, open_period):
    await _doc(session_factory, open_period, parse_status="failed")
    steps = _steps(await _state(session_factory, open_period.period_id))
    assert not steps["ingest"].done
    assert steps["ingest"].blocked_reason.startswith("1 document failed to parse")


async def test_post_reports_rows_it_cannot_post_and_leaves_them(
    client, session_factory, open_period
):
    good = await _doc(session_factory, open_period)
    orphan = await _doc(session_factory, open_period, source=None, name="no-account.csv")
    await _txn(session_factory, open_period, good, status="approved")
    await _txn(session_factory, open_period, orphan, status="approved")

    response = await client.post(f"/api/periods/{open_period.period_id}/close/post")
    assert response.status_code == 200
    post = next(s for s in response.json()["steps"] if s["key"] == "post")
    assert post["done"] is False
    assert "no-account.csv has no source account" in post["blocked_reason"]

    async with session_factory() as session:
        statuses = {
            t.document_id: t.status for t in (await session.scalars(select(RawTransaction))).all()
        }
    assert statuses == {good.document_id: "posted", orphan.document_id: "approved"}


async def test_balances_suggest_last_month_only_for_quiet_non_investment_accounts(
    session_factory, open_period
):
    async with session_factory() as session:
        december = await period_service.create_period(session, 2025, 12)
        await session.commit()
    async with session_factory() as session:
        await period_service.upsert_balances(session, december.period_id, [
            close.StatedBalanceItem(account_code=100101, stated_balance="100.00"),
            close.StatedBalanceItem(account_code=200101, stated_balance="50.00"),
            close.StatedBalanceItem(account_code=110101, stated_balance="9000.00"),
        ])
        await session.commit()
    # The card has activity this month, so last month's balance isn't a guess worth making.
    card = await _doc(session_factory, open_period, source=200101, name="card.csv")
    await _txn(session_factory, open_period, card, status="approved")
    async with session_factory() as session:
        await close.post(session, await session.get(Period, open_period.period_id))

    state = await _state(session_factory, open_period.period_id)
    assert [(s.account_code, s.stated_balance, s.source) for s in state.suggested_balances] == [
        (100101, Decimal("100.00"), "carried_forward"),
    ]
    assert _steps(state)["balances"].blocked_reason == "3 accounts need a stated balance"


async def _statement_doc(
    factory, period, *, balance, source=100101, document_type="bank_statement", parse_status="complete",
    name="stmt.csv",
) -> Document:
    async with factory() as session:
        doc = Document(
            period_id=period.period_id,
            document_type=document_type,
            file_name=name,
            source_account_code=source,
            parse_status=parse_status,
            statement_balance=Decimal(balance),
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def _add_mortgage_account(factory) -> None:
    async with factory() as session:
        session.add(Account(
            account_code=parse_service.MORTGAGE_LOAN_ACCOUNT, account_name="Mortgage Payable",
            account_type="Liability", sub_category="Loans", normal_balance="credit",
            is_memo=False, is_active=True,
        ))
        await session.commit()


def _suggestions(state) -> dict:
    return {s.account_code: (s.stated_balance, s.source) for s in state.suggested_balances}


async def test_balances_suggest_a_bank_statements_balance_for_its_account(session_factory, open_period):
    await _statement_doc(session_factory, open_period, balance="321.00")
    state = await _state(session_factory, open_period.period_id)
    assert _suggestions(state)[100101] == (Decimal("321.00"), "statement")


async def test_balances_suggest_a_mortgage_statements_balance_for_the_loan(session_factory, open_period):
    await _add_mortgage_account(session_factory)
    await _statement_doc(
        session_factory, open_period, balance="250000.00", document_type="mortgage_statement",
    )  # its source account is checking
    state = await _state(session_factory, open_period.period_id)
    suggestions = _suggestions(state)
    assert suggestions[parse_service.MORTGAGE_LOAN_ACCOUNT] == (Decimal("250000.00"), "statement")
    assert 100101 not in suggestions


async def test_a_statement_suggestion_wins_over_a_carried_forward_one(session_factory, open_period):
    async with session_factory() as session:
        december = await period_service.create_period(session, 2025, 12)
        await session.commit()
    async with session_factory() as session:
        await period_service.upsert_balances(session, december.period_id, [
            close.StatedBalanceItem(account_code=100101, stated_balance="100.00"),
        ])
        await session.commit()
    await _statement_doc(session_factory, open_period, balance="321.00")
    state = await _state(session_factory, open_period.period_id)
    assert _suggestions(state)[100101] == (Decimal("321.00"), "statement")
    assert [s.account_code for s in state.suggested_balances].count(100101) == 1


async def test_an_account_with_a_stated_balance_gets_no_statement_suggestion(
    client, session_factory, open_period
):
    await _statement_doc(session_factory, open_period, balance="321.00")
    await _balances(client, open_period, {100101: "5.00"})
    state = await _state(session_factory, open_period.period_id)
    assert 100101 not in _suggestions(state)


@pytest.mark.parametrize("status", ["pending", "in_progress", "failed"])
async def test_a_statement_that_has_not_parsed_is_not_suggested(session_factory, open_period, status):
    await _statement_doc(session_factory, open_period, balance="321.00", parse_status=status)
    state = await _state(session_factory, open_period.period_id)
    assert 100101 not in _suggestions(state)


async def test_reconcile_refuses_until_every_balance_is_stated(client, session_factory, open_period):
    await _balances(client, open_period, {100101: "0"})
    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    assert response.status_code == 400
    assert "2 accounts need a stated balance" in response.json()["detail"]
    async with session_factory() as session:
        assert (await session.scalars(select(Reconciliation))).all() == []


def _capture_pushes(monkeypatch) -> list[dict]:
    sent: list[dict] = []

    async def fake_notify(user_id, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(apns_service, "notify_user_background", fake_notify)
    return sent


async def _market_lines(factory) -> set[tuple]:
    async with factory() as session:
        lines = (await session.scalars(select(JournalLine))).all()
    return {(line.account_code, line.debit_amount, line.credit_amount) for line in lines}


async def test_reconcile_proposes_market_adjustments_and_posts_nothing(
    client, session_factory, open_period, monkeypatch
):
    sent = _capture_pushes(monkeypatch)
    agent = AsyncMock(return_value=ANALYSIS)
    stub_agent(monkeypatch, reconciliation_agent, agent)
    await _doc(session_factory, open_period)  # a month with nothing in it can't close
    await _balances(client, open_period, {100101: "0", 200101: "0", 110101: "250.00"})

    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")

    assert response.status_code == 200
    body = response.json()
    reconcile = next(s for s in body["steps"] if s["key"] == "reconcile")
    assert reconcile["done"] is False
    assert reconcile["blocked_reason"] == "Review 1 market adjustment"
    assert body["market_review"] == {
        "adjustments": [{"account_code": 110101, "account_name": "Brokerage", "amount": "250.00", "already_posted": "0"}],
        "other_gaps": [],
    }
    assert await _market_lines(session_factory) == set()
    assert sent == []
    agent.assert_not_awaited()  # market movement alone needs no explaining


async def test_approving_a_market_adjustment_posts_it_and_pushes_when_clean(
    client, session_factory, open_period, monkeypatch
):
    sent = _capture_pushes(monkeypatch)
    await _doc(session_factory, open_period)
    await _balances(client, open_period, {100101: "0", 200101: "0", 110101: "250.00"})
    await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/market-adjustments", json={"account_codes": [110101]}
    )

    assert response.status_code == 200
    assert response.json()["current_step"] == "close"
    assert response.json()["market_review"] is None
    assert await _market_lines(session_factory) == {
        (110101, Decimal("250.00"), Decimal("0")),
        (410103, Decimal("0"), Decimal("250.00")),
    }
    assert [p["extra"]["kind"] for p in sent] == ["period_ready_to_close"]


async def test_market_adjustments_wait_while_another_account_has_a_gap(
    client, session_factory, open_period, monkeypatch
):
    stub_agent(monkeypatch, reconciliation_agent, AsyncMock(return_value=ANALYSIS))
    await _doc(session_factory, open_period)
    # The HSA case: a contribution on the cash account instead of the investment one.
    await _balances(client, open_period, {100101: "-147.00", 200101: "0", 110101: "147.00"})

    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")

    reconcile = next(s for s in response.json()["steps"] if s["key"] == "reconcile")
    assert reconcile["blocked_reason"] == "Gaps on Checking (100101); review 1 market adjustment"
    assert response.json()["market_review"]["other_gaps"] == ["Checking (100101)"]
    assert response.json()["analysis"] is not None
    assert await _market_lines(session_factory) == set()


async def _entries(factory) -> list[JournalEntry]:
    async with factory() as session:
        return list((await session.scalars(select(JournalEntry))).all())


async def test_approving_again_replaces_the_earlier_market_adjustment(client, session_factory, open_period):
    await _doc(session_factory, open_period)
    await _balances(client, open_period, {100101: "0", 200101: "0", 110101: "250.00"})
    await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    await client.post(f"/api/periods/{open_period.period_id}/close/market-adjustments", json={"account_codes": [110101]})

    # The stated balance was wrong (or a row was fixed): the month's movement is 400.
    await _balances(client, open_period, {110101: "400.00"})
    state = (await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")).json()
    assert state["market_review"]["adjustments"][0]["amount"] == "400.00"
    assert state["market_review"]["adjustments"][0]["already_posted"] == "250.00"

    await client.post(f"/api/periods/{open_period.period_id}/close/market-adjustments", json={"account_codes": [110101]})

    assert await _market_lines(session_factory) == {
        (110101, Decimal("400.00"), Decimal("0")),
        (410103, Decimal("0"), Decimal("400.00")),
    }
    assert len(await _entries(session_factory)) == 1


async def test_market_adjustments_refuse_an_account_not_proposed(client, session_factory, open_period):
    await _doc(session_factory, open_period)
    await _balances(client, open_period, {100101: "0", 200101: "0", 110101: "250.00"})
    await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/market-adjustments", json={"account_codes": [100101]}
    )

    assert response.status_code == 400
    assert "No market adjustment proposed for 100101" in response.json()["detail"]
    assert await _market_lines(session_factory) == set()


async def test_reconcile_gap_names_the_account_and_sends_no_push(
    client, session_factory, open_period, monkeypatch
):
    sent: list[dict] = []

    async def fake_notify(user_id, **kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(apns_service, "notify_user_background", fake_notify)
    await _doc(session_factory, open_period)  # a month with nothing in it can't close
    await _balances(client, open_period, {100101: "12.00", 200101: "0", 110101: "0"})

    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    reconcile = next(s for s in response.json()["steps"] if s["key"] == "reconcile")
    assert reconcile["blocked_reason"] == "Gaps on Checking (100101)"
    assert sent == []

    finish = await client.post(f"/api/periods/{open_period.period_id}/close/finish")
    assert finish.status_code == 400
    assert "Checking (100101)" in finish.json()["detail"]


async def test_a_change_after_reconciling_means_reconcile_again(client, session_factory, open_period):
    await _balances(client, open_period, {100101: "0", 200101: "0", 110101: "0"})
    await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    assert _steps(await _state(session_factory, open_period.period_id))["reconcile"].done

    await _balances(client, open_period, {100101: "7.00"})
    reconcile = _steps(await _state(session_factory, open_period.period_id))["reconcile"]
    assert not reconcile.done
    assert reconcile.blocked_reason is None  # running it again is the fix


async def _ready_to_close(client, session_factory, period) -> None:
    """A month with income, an expense and every balance tying out."""
    doc = await _doc(session_factory, period)
    await _txn(session_factory, period, doc, status="approved", account=400101, amount="100.00", desc="PAY")
    await _txn(session_factory, period, doc, status="approved", account=520101, amount="-30.00")
    await client.post(f"/api/periods/{period.period_id}/close/post")
    await _balances(client, period, {100101: "70.00", 200101: "0", 110101: "0"})
    await client.post(f"/api/periods/{period.period_id}/close/reconcile")


async def test_finish_posts_closing_entries_and_rollup_then_closes(client, session_factory, open_period):
    await _ready_to_close(client, session_factory, open_period)

    response = await client.post(f"/api/periods/{open_period.period_id}/close/finish")
    assert response.status_code == 200, response.text
    assert response.json()["period"]["status"] == "closed"
    assert all(s["done"] for s in response.json()["steps"])

    async with session_factory() as session:
        closing = (await session.scalars(select(JournalEntry).where(JournalEntry.is_closing.is_(True)))).all()
    assert len(closing) == 2  # closing entries, then the rollup to 300102


async def test_finish_failing_partway_changes_nothing(
    client, session_factory, open_period, monkeypatch
):
    await _ready_to_close(client, session_factory, open_period)

    async def broken_rollup(db, period_id):
        raise RuntimeError("rollup failed")

    monkeypatch.setattr(close.recon_service, "post_equity_rollup", broken_rollup)
    async with session_factory() as session:
        period = await session.get(Period, open_period.period_id)
        with pytest.raises(RuntimeError):
            await close.finish(session, period)

    async with session_factory() as session:
        assert (await session.get(Period, open_period.period_id)).status == "open"
        closing = (await session.scalars(select(JournalEntry).where(JournalEntry.is_closing.is_(True)))).all()
    assert closing == []


async def test_ingest_one_document_skips_the_router(
    client, session_factory, open_period, csv_bank_doc, monkeypatch
):
    stub_agent(monkeypatch, router_agent, AsyncMock(side_effect=AssertionError("router ran")))
    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/ingest",
        json={"document_id": str(csv_bank_doc.document_id)},
    )
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    complete = next(e for e in events if e["event"] == "complete")
    assert (complete["parsed"], complete["failed"]) == (1, 0)


async def test_reparse_refuses_a_document_with_posted_rows(
    client, session_factory, open_period, csv_bank_doc
):
    await _txn(session_factory, open_period, csv_bank_doc, status="posted")
    for url, body in (
        (f"/api/periods/{open_period.period_id}/close/ingest", {"document_id": str(csv_bank_doc.document_id)}),
        (f"/api/periods/{open_period.period_id}/documents/{csv_bank_doc.document_id}/parse", None),
    ):
        response = await client.post(url, json=body)
        assert response.status_code == 400, url
        assert "unpost it first" in response.json()["detail"]
    async with session_factory() as session:
        assert len((await session.scalars(select(RawTransaction))).all()) == 1


# ── reconcile's analysis ─────────────────────────────────────────────────────

ANALYSIS = ReconciliationAnalysis(
    accounts=[AccountAnalysis(
        account_code=100101, likely_causes=["Unposted row"], suggested_actions=["Post it"], severity="low",
    )],
    overall_summary="One unposted row explains it.",
)


async def _state_balances(factory, period, values: dict[int, str]) -> None:
    async with factory() as session:
        await period_service.upsert_balances(session, period.period_id, [
            close.StatedBalanceItem(account_code=c, stated_balance=v) for c, v in values.items()
        ])
        await session.commit()


async def test_reconcile_returns_the_analysis_when_a_gap_remains(session_factory, open_period, monkeypatch):
    agent = AsyncMock(return_value=ANALYSIS)
    stub_agent(monkeypatch, reconciliation_agent, agent)
    await _state_balances(session_factory, open_period, {100101: "12.00", 200101: "0", 110101: "0"})
    async with session_factory() as session:
        result = await close.reconcile(session, await session.get(Period, open_period.period_id))
    assert result == ANALYSIS
    agent.assert_awaited_once()


async def test_reconcile_route_carries_the_analysis(client, session_factory, open_period, monkeypatch):
    stub_agent(monkeypatch, reconciliation_agent, AsyncMock(return_value=ANALYSIS))
    await _balances(client, open_period, {100101: "12.00", 200101: "0", 110101: "0"})
    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    assert response.status_code == 200
    assert response.json()["analysis"]["overall_summary"] == "One unposted row explains it."
    assert response.json()["analysis"]["accounts"][0]["account_code"] == 100101


async def test_reconcile_with_no_gap_skips_the_agent(client, session_factory, open_period, monkeypatch):
    agent = AsyncMock(return_value=ANALYSIS)
    stub_agent(monkeypatch, reconciliation_agent, agent)
    await _state_balances(session_factory, open_period, {100101: "0", 200101: "0", 110101: "0"})
    async with session_factory() as session:
        assert await close.reconcile(session, await session.get(Period, open_period.period_id)) is None
    agent.assert_not_awaited()

    response = await client.post(f"/api/periods/{open_period.period_id}/close/reconcile")
    assert response.status_code == 200
    assert response.json()["analysis"] is None
    agent.assert_not_awaited()


async def test_reconcile_keeps_its_rows_when_the_agent_fails(session_factory, open_period, monkeypatch):
    stub_agent(monkeypatch, reconciliation_agent, AsyncMock(side_effect=RuntimeError("model down")))
    await _state_balances(session_factory, open_period, {100101: "12.00", 200101: "0", 110101: "0"})
    async with session_factory() as session:
        result = await close.reconcile(session, await session.get(Period, open_period.period_id))
    assert result is None
    async with session_factory() as session:
        rows = (await session.scalars(select(Reconciliation))).all()
    assert {r.account_code: r.status for r in rows}[100101] != "reconciled"
    assert len(rows) >= 3


# ── changing a posted row's account from the Post step ───────────────────────


async def _paycheck(factory, period) -> tuple[Document, list[uuid.UUID]]:
    """A paystub with an earning and a deduction on one pay date, approved."""
    async with factory() as session:
        doc = Document(period_id=period.period_id, document_type="paystub", file_name="stub.pdf",
                       source_account_code=100101, parse_status="complete")
        session.add(doc)
        await session.flush()
        rows = [
            RawTransaction(document_id=doc.document_id, period_id=period.period_id, txn_date=date(2026, 1, 15),
                           description=desc, amount=Decimal(amount), suggested_account_code=code,
                           classifier_confidence=Decimal("1.000"), status="approved")
            for desc, amount, code in [("REGULAR EARNING", "100.00", 400101), ("HSA CONTR", "-20.00", 520101)]
        ]
        session.add_all(rows)
        await session.commit()
        return doc, [r.raw_txn_id for r in rows]


async def _entries(factory) -> list[JournalEntry]:
    async with factory() as session:
        return list((await session.scalars(select(JournalEntry))).all())


async def test_recategorize_reposts_the_whole_paycheck(client, session_factory, open_period):
    _, (earning, hsa) = await _paycheck(session_factory, open_period)
    await client.post(f"/api/periods/{open_period.period_id}/close/post")
    [before] = await _entries(session_factory)

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/recategorize",
        json={"raw_txn_id": str(hsa), "account_code": 110101},
    )

    assert response.status_code == 200
    assert next(s for s in response.json()["steps"] if s["key"] == "post")["done"] is True
    [after] = await _entries(session_factory)
    assert after.entry_id != before.entry_id
    async with session_factory() as session:
        rows = {t.raw_txn_id: t for t in (await session.scalars(select(RawTransaction))).all()}
        lines = {ln.account_code: ln for ln in (await session.scalars(select(JournalLine))).all()}
    assert {t.status for t in rows.values()} == {"posted"}
    assert {t.journal_entry_id for t in rows.values()} == {after.entry_id}
    assert rows[hsa].suggested_account_code == 110101
    assert rows[hsa].classifier_confidence == Decimal("1.000")
    assert set(lines) == {400101, 110101, 100101}
    assert lines[110101].debit_amount == Decimal("20.00")
    assert lines[100101].debit_amount == Decimal("80.00")


async def test_recategorize_refuses_an_unknown_account_and_changes_nothing(client, session_factory, open_period):
    _, (_, hsa) = await _paycheck(session_factory, open_period)
    await client.post(f"/api/periods/{open_period.period_id}/close/post")
    [before] = await _entries(session_factory)

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/recategorize",
        json={"raw_txn_id": str(hsa), "account_code": 999999},
    )

    assert response.status_code == 400
    assert "Unknown account 999999" in response.json()["detail"]
    [after] = await _entries(session_factory)
    assert after.entry_id == before.entry_id
    async with session_factory() as session:
        row = await session.get(RawTransaction, hsa)
    assert (row.status, row.suggested_account_code, row.journal_entry_id) == ("posted", 520101, before.entry_id)


async def test_recategorize_refuses_a_row_that_is_not_posted(client, session_factory, open_period):
    doc = await _doc(session_factory, open_period)
    await _txn(session_factory, open_period, doc, status="approved")
    async with session_factory() as session:
        txn = await session.scalar(select(RawTransaction))

    response = await client.post(
        f"/api/periods/{open_period.period_id}/close/recategorize",
        json={"raw_txn_id": str(txn.raw_txn_id), "account_code": 110101},
    )

    assert response.status_code == 400
    assert "change it in Review" in response.json()["detail"]


async def test_journal_page_lists_each_entrys_rows(client, session_factory, open_period):
    _, (earning, hsa) = await _paycheck(session_factory, open_period)
    await client.post(f"/api/periods/{open_period.period_id}/close/post")

    response = await client.get(f"/api/periods/{open_period.period_id}/journal")

    [entry] = response.json()["entries"]
    assert {t["raw_txn_id"] for t in entry["transactions"]} == {str(earning), str(hsa)}


# ── aliases ──────────────────────────────────────────────────────────────────


async def test_the_router_sees_aliases_and_still_picks_the_account(
    session_factory, open_period, store, monkeypatch
):
    """The digest and the account list both say "Bank A", so the router can still match them,
    and neither carries the real institution name."""
    key = f"{open_period.period_id}/acme.csv"
    store.files[key] = b"Date,Description,Amount\n1/2/26,ACME BANK ATM FEE,-3.00\n"
    async with session_factory() as session:
        (await session.get(Account, 100101)).account_name = "Checking – Acme Bank"
        await term_service.add_alias(session, "Acme Bank", "Bank A")
        # A file name carries the short form, so it needs an alias of its own.
        await term_service.add_alias(session, "Acme", "Bank A")
        doc = Document(period_id=open_period.period_id, document_type="bank_statement",
                       file_name="acme.csv", storage_key=key, parse_status="pending")
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    seen: list[str] = []

    def reply(messages, info):
        seen.append(str(messages))
        plan = {"steps": [{"document_id": str(doc.document_id), "resolved_type": "bank_statement",
                           "type_reason": "Bank A checking.", "resolved_source_account_code": 100101,
                           "source_account_reason": "Matches Checking – Bank A."}]}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, plan)])

    monkeypatch.setattr(classify_service, "classify_period", AsyncMock(return_value=0))
    with router_agent.override(model=FunctionModel(reply)):
        async with session_factory() as session:
            result = await _run(session, open_period.period_id)

    assert result.parsed == 1
    [prompt] = seen
    assert "Checking – Bank A" in prompt and "Bank A ATM FEE" in prompt
    assert "Bank A.csv" in prompt
    assert "ACME" not in prompt.upper()
    async with session_factory() as session:
        saved = await session.get(Document, doc.document_id)
    assert saved.source_account_code == 100101
