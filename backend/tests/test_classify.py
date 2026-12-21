"""Tests for the Journal phase — classify service + HTTP routes."""

import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.classifier import ClassifierOutput, TxnInput, TxnSuggestion, classifier_agent
from app.agents.models import CLASSIFIER_MODEL
from app.dependencies.auth import get_current_user_id
from app.dependencies.db import get_db
from app.main import app
from app.models.account import Account
from app.models.document import Document
from app.models.raw_transaction import RawTransaction
from app.services import classify as classify_service
from app.services import history as history_service
from app.services import period as period_service
from app.services import term as term_service
from app.services import transaction as transaction_service
from app.services.scrub import PrivateTerm
from tests.conftest import stub_agent

# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Account(account_code=100101, account_name="Checking", account_type="Asset",
                    sub_category="Cash", normal_balance="debit", is_memo=False, is_active=True),
            Account(account_code=200101, account_name="Mastercard", account_type="Liability",
                    sub_category="Credit Cards", normal_balance="credit", is_memo=False, is_active=True),
            Account(account_code=520101, account_name="Groceries", account_type="Expense",
                    sub_category="Food", normal_balance="debit", is_memo=False, is_active=True),
            Account(account_code=400101, account_name="Salary - Regular", account_type="Income",
                    sub_category="Earned", normal_balance="credit", paystub_mapping="REGULAR EARNING",
                    is_memo=False, is_active=True),
        ])
        await session.commit()
    yield factory


@pytest_asyncio.fixture
async def open_period(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
    return period


@pytest_asyncio.fixture
async def journal_period(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
    return period


@pytest_asyncio.fixture
async def statement_doc(session_factory, open_period):
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="bank_statement",
            file_name="bank.csv",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


@pytest_asyncio.fixture
async def paystub_doc(session_factory, open_period):
    async with session_factory() as session:
        doc = Document(
            period_id=open_period.period_id,
            document_type="paystub",
            file_name="paystub.pdf",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)
    return doc


async def _add_staged_txn(
    session_factory,
    doc: Document,
    description: str,
    amount: Decimal,
    confidence: Decimal = Decimal("0"),
    is_duplicate: bool = False,
) -> RawTransaction:
    async with session_factory() as session:
        txn = RawTransaction(
            document_id=doc.document_id,
            period_id=doc.period_id,
            txn_date=date(2026, 1, 10),
            description=description,
            amount=amount,
            classifier_confidence=confidence,
            is_flagged=False,
            is_duplicate=is_duplicate,
            status="staged",
        )
        session.add(txn)
        await session.commit()
        await session.refresh(txn)
    return txn


# ── service-level tests ───────────────────────────────────────────────────────


async def test_classify_updates_suggestion(session_factory, statement_doc, open_period, monkeypatch):
    txn = await _add_staged_txn(session_factory, statement_doc, "GROCERY STORE", Decimal("-45.00"))
    short_id = txn.raw_txn_id.hex[:8]
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=short_id, account_code=520101, confidence=0.95, reasoning="Grocery store"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 1
    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.suggested_account_code == 520101
    assert updated.classifier_confidence == Decimal("0.95")
    assert updated.is_flagged is False


async def test_classify_flags_low_confidence(session_factory, statement_doc, open_period, monkeypatch):
    txn = await _add_staged_txn(session_factory, statement_doc, "MYSTERY CHARGE", Decimal("-10.00"))
    short_id = txn.raw_txn_id.hex[:8]
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=short_id, account_code=520101, confidence=0.5, reasoning="Unclear"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.is_flagged is True


async def test_classify_skips_paystub_txns(session_factory, paystub_doc, open_period, monkeypatch):
    await _add_staged_txn(session_factory, paystub_doc, "REGULAR EARNING", Decimal("3000.00"),
                          confidence=Decimal("1.000"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 0
    mock_run.assert_not_called()


async def test_classify_skips_already_classified(session_factory, statement_doc, open_period, monkeypatch):
    await _add_staged_txn(session_factory, statement_doc, "COFFEE", Decimal("-5.00"),
                          confidence=Decimal("0.90"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 0
    mock_run.assert_not_called()


async def test_classify_skips_duplicates(session_factory, statement_doc, open_period, monkeypatch):
    await _add_staged_txn(session_factory, statement_doc, "DUP CHARGE", Decimal("-5.00"),
                          is_duplicate=True)
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 0


async def test_classify_ignores_unknown_account_code(session_factory, statement_doc, open_period, monkeypatch):
    txn = await _add_staged_txn(session_factory, statement_doc, "UNKNOWN MERCHANT", Decimal("-20.00"))
    short_id = txn.raw_txn_id.hex[:8]
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=short_id, account_code=999999, confidence=0.8, reasoning="?"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 0
    async with session_factory() as session:
        unchanged = await session.get(RawTransaction, txn.raw_txn_id)
    assert unchanged.suggested_account_code is None
    assert unchanged.is_flagged is True


# ── HTTP route tests ──────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def client(session_factory, monkeypatch):
    async def override_db():
        async with session_factory() as session:
            yield session

    stub_agent(monkeypatch, classifier_agent,
        AsyncMock(return_value=ClassifierOutput(suggestions=[])),
    )
    def _mock_user() -> uuid.UUID:
        return uuid.uuid4()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user_id] = _mock_user
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", follow_redirects=True) as c:
        yield c
    app.dependency_overrides.clear()


async def test_journal_page_renders(client, journal_period):
    response = await client.get(f"/api/periods/{journal_period.period_id}/journal")
    assert response.status_code == 200
    data = response.json()
    assert "period" in data
    assert "staged" in data
    assert "approved" in data


async def test_classify_route_returns_count(client, journal_period):
    response = await client.post(f"/api/periods/{journal_period.period_id}/classify")
    assert response.status_code == 200
    assert "count" in response.json()


async def test_classify_route_returns_zero_when_nothing_to_classify(client, open_period):
    response = await client.post(f"/api/periods/{open_period.period_id}/classify")
    assert response.status_code == 200
    assert response.json() == {"count": 0}


async def test_approve_reject_route(client, journal_period, session_factory):
    async with session_factory() as session:
        doc = Document(
            period_id=journal_period.period_id,
            document_type="bank_statement",
            file_name="bank.csv",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    txn = await _add_staged_txn(session_factory, doc, "MARKET", Decimal("-30.00"))

    response = await client.post(
        f"/api/periods/{journal_period.period_id}/transactions/{txn.raw_txn_id}/approve"
    )
    assert response.status_code == 200
    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.status == "approved"

    response = await client.delete(
        f"/api/periods/{journal_period.period_id}/transactions/{txn.raw_txn_id}"
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    async with session_factory() as session:
        remaining = await session.get(RawTransaction, txn.raw_txn_id)
    assert remaining is None


async def test_update_account_route(client, journal_period, session_factory):
    async with session_factory() as session:
        doc = Document(
            period_id=journal_period.period_id,
            document_type="bank_statement",
            file_name="bank.csv",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    txn = await _add_staged_txn(session_factory, doc, "SHOP", Decimal("-12.00"))

    response = await client.patch(
        f"/api/periods/{journal_period.period_id}/transactions/{txn.raw_txn_id}/account",
        json={"account_code": 520101},
    )
    assert response.status_code == 200
    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.suggested_account_code == 520101
    assert updated.is_flagged is False


# ── scrubbing at the classifier boundary ─────────────────────────────────────
#
# This is where transaction descriptions actually reach an LLM, so it is the
# boundary the scrubber exists to protect. The prompt is redacted; the row in the
# database is not — dedup hashes and the audit trail depend on verbatim text.


def _txn_input(description: str) -> TxnInput:
    return TxnInput(
        id="abcd1234",
        description=description,
        amount=Decimal("-160.00"),
        source_account_name="Checking",
        source_account_type="Asset",
    )


def test_classifier_prompt_redacts_a_p2p_counterparty_name():
    prompt = classify_service._format_txn_inputs(
        [_txn_input("XX3178 MT DDA DEBIT VENMO  Zach John New York NY CNP TX 327676")]
    )
    assert "Zach John" not in prompt
    assert "[NAME]" in prompt
    # The rail survives — it is how the classifier recognizes a P2P transfer.
    assert "VENMO" in prompt


def test_classifier_prompt_redacts_account_numbers():
    prompt = classify_service._format_txn_inputs([_txn_input("ACH XFER ACCT 1234567890")])
    assert "1234567890" not in prompt
    assert "••7890" in prompt


def test_classifier_prompt_has_private_terms_removed():
    prompt = classify_service._format_txn_inputs(
        [_txn_input("ZELLE TO JANE DOE 1234567")],
        redact_terms=[PrivateTerm("Jane Doe", "name"), PrivateTerm("1234567", "number")],
    )
    assert "JANE DOE" not in prompt
    assert "1234567" not in prompt
    assert "[ACCT ••4567]" in prompt


def test_classifier_prompt_keeps_merchant_names_and_amounts():
    # Over-redacting here costs the classifier the only signal it has.
    prompt = classify_service._format_txn_inputs([_txn_input("WAL-MART #5837  ROGERS  AR")])
    assert "WAL-MART #5837  ROGERS  AR" in prompt
    assert "-160.00" in prompt
    assert "Checking" in prompt


async def test_classify_scrubs_the_prompt_but_stores_the_verbatim_description(
    session_factory, journal_period, monkeypatch
):
    raw = "XX3178 MT DDA DEBIT VENMO  Zach John New York NY CNP TX 327676"
    async with session_factory() as session:
        doc = Document(
            period_id=journal_period.period_id,
            document_type="bank_statement",
            file_name="bank.csv",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

    txn = await _add_staged_txn(session_factory, doc, raw, Decimal("-160.00"))

    seen = {}

    async def fake_classifier(prompt: str) -> ClassifierOutput:
        seen["prompt"] = prompt
        return ClassifierOutput(
            suggestions=[
                TxnSuggestion(
                    id=txn.raw_txn_id.hex[:8],
                    account_code=520101,
                    confidence=Decimal("0.9"),
                    reasoning="p2p",
                )
            ]
        )

    stub_agent(monkeypatch, classifier_agent, fake_classifier)
    async with session_factory() as session:
        await classify_service.classify_period(session, journal_period.period_id)
        await session.commit()

    assert "Zach John" not in seen["prompt"]
    async with session_factory() as session:
        stored = await session.get(RawTransaction, txn.raw_txn_id)
    # Verbatim in the database — the dedup hash in `parse` is computed from it.
    assert stored.description == raw


async def test_classify_runs_batches_concurrently(session_factory, statement_doc, open_period, monkeypatch):
    import asyncio

    for i in range(60):  # three batches of up to 25
        await _add_staged_txn(session_factory, statement_doc, f"SHOP {i}", Decimal("-1.00"))
    started = 0
    all_started = asyncio.Event()

    async def classifier(prompt):
        nonlocal started
        started += 1
        if started == 3:
            all_started.set()
        # Each batch waits for the others: run one at a time, this would time out.
        await asyncio.wait_for(all_started.wait(), timeout=2)
        ids = [line.split(" | ")[0] for line in prompt.split("Transactions to classify:\n")[1].splitlines()[1:]]
        return ClassifierOutput(suggestions=[
            TxnSuggestion(id=i, account_code=520101, confidence=0.9, reasoning="shop") for i in ids
        ])

    stub_agent(monkeypatch, classifier_agent, classifier)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 60


# ── history match ─────────────────────────────────────────────────────────────


async def _add_posted_history(session_factory, description: str, account_code: int, month: int = 12) -> None:
    """A row posted in an earlier period to `account_code`."""
    async with session_factory() as session:
        period = await period_service.create_period(session, 2025, month)
        doc = Document(period_id=period.period_id, document_type="bank_statement",
                       file_name=f"old-{month}.csv", source_account_code=100101, parse_status="complete")
        session.add(doc)
        await session.flush()
        session.add(RawTransaction(
            document_id=doc.document_id, period_id=period.period_id, txn_date=date(2025, month, 5),
            description=description, amount=Decimal("-20.00"), suggested_account_code=account_code,
            classifier_confidence=Decimal("1.000"), status="posted",
        ))
        await session.commit()


async def test_classify_matches_history_without_the_model(session_factory, statement_doc, open_period, monkeypatch):
    await _add_posted_history(session_factory, "GROCERY  STORE #12", 520101)
    txn = await _add_staged_txn(session_factory, statement_doc, " grocery store #12 ", Decimal("-45.00"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 1
    mock_run.assert_not_called()
    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.suggested_account_code == 520101
    assert updated.classifier_confidence == Decimal("0.950")
    assert updated.is_flagged is False


async def test_classify_sends_split_history_to_the_model(session_factory, statement_doc, open_period, monkeypatch):
    await _add_posted_history(session_factory, "VENMO", 520101, month=11)
    await _add_posted_history(session_factory, "VENMO", 200101, month=12)
    history_hit = await _add_staged_txn(session_factory, statement_doc, "GROCERY STORE", Decimal("-45.00"))
    await _add_posted_history(session_factory, "GROCERY STORE", 520101, month=10)
    split = await _add_staged_txn(session_factory, statement_doc, "VENMO", Decimal("-30.00"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=split.raw_txn_id.hex[:8], account_code=200101, confidence=0.6, reasoning="p2p"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        count = await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    assert count == 2
    prompt = mock_run.call_args.args[0]
    assert "VENMO" in prompt
    assert "GROCERY STORE" not in prompt
    async with session_factory() as session:
        assert (await session.get(RawTransaction, history_hit.raw_txn_id)).classifier_confidence == Decimal("0.950")
        assert (await session.get(RawTransaction, split.raw_txn_id)).classifier_confidence == Decimal("0.600")


async def test_a_split_description_is_flagged_however_sure_the_model_is(
    session_factory, statement_doc, open_period, monkeypatch
):
    # One store, several accounts: the description can't say which, so a person decides.
    await _add_posted_history(session_factory, "BIG BOX STORE #1", 520101, month=11)
    await _add_posted_history(session_factory, "BIG BOX STORE #1", 200101, month=12)
    split = await _add_staged_txn(session_factory, statement_doc, "BIG BOX STORE #1", Decimal("-40.00"))
    fresh = await _add_staged_txn(session_factory, statement_doc, "NEW CAFE", Decimal("-8.00"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=split.raw_txn_id.hex[:8], account_code=520101, confidence=0.95, reasoning="store"),
        TxnSuggestion(id=fresh.raw_txn_id.hex[:8], account_code=520101, confidence=0.95, reasoning="cafe"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    async with session_factory() as session:
        flagged = await session.get(RawTransaction, split.raw_txn_id)
        unflagged = await session.get(RawTransaction, fresh.raw_txn_id)
    assert flagged.suggested_account_code == 520101  # pre-filled for the review
    assert flagged.classifier_confidence == Decimal("0.950")  # the model's, kept as is
    assert flagged.is_flagged is True
    assert unflagged.is_flagged is False


async def test_classify_ignores_unposted_history(session_factory, statement_doc, open_period, monkeypatch):
    # A row staged (not posted) in another period, and one posted in this period, are not history.
    async with session_factory() as session:
        other = await period_service.create_period(session, 2025, 12)
        doc = Document(period_id=other.period_id, document_type="bank_statement",
                       file_name="old.csv", source_account_code=100101, parse_status="complete")
        session.add(doc)
        await session.flush()
        session.add(RawTransaction(
            document_id=doc.document_id, period_id=other.period_id, txn_date=date(2025, 12, 5),
            description="COFFEE", amount=Decimal("-5.00"), suggested_account_code=520101,
            classifier_confidence=Decimal("0.9"), status="staged",
        ))
        session.add(RawTransaction(
            document_id=statement_doc.document_id, period_id=open_period.period_id, txn_date=date(2026, 1, 2),
            description="COFFEE", amount=Decimal("-5.00"), suggested_account_code=520101,
            classifier_confidence=Decimal("1.000"), status="posted",
        ))
        await session.commit()
    txn = await _add_staged_txn(session_factory, statement_doc, "COFFEE", Decimal("-5.00"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=txn.raw_txn_id.hex[:8], account_code=520101, confidence=0.8, reasoning="coffee"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    mock_run.assert_called_once()


# ── history service and the classifier's tool ─────────────────────────────────


async def _post_rows(session_factory, month: int, rows: list[tuple[str, int, int]]) -> None:
    """Rows posted in 2025-`month`: (description, account_code, day)."""
    async with session_factory() as session:
        period = await period_service.create_period(session, 2025, month)
        doc = Document(period_id=period.period_id, document_type="bank_statement",
                       file_name=f"old-{month}.csv", source_account_code=100101, parse_status="complete")
        session.add(doc)
        await session.flush()
        for description, code, day in rows:
            session.add(RawTransaction(
                document_id=doc.document_id, period_id=period.period_id, txn_date=date(2025, month, day),
                description=description, amount=Decimal("-20.00"), suggested_account_code=code,
                classifier_confidence=Decimal("1.000"), status="posted",
            ))
        await session.commit()


async def test_history_groups_and_searches_newest_first(session_factory, open_period):
    await _post_rows(session_factory, 11, [("AMAZON MKTPL*AB12", 520101, 3), ("VENMO", 520101, 4)])
    await _post_rows(session_factory, 12, [("AMAZON MKTPL*CD34", 520101, 9), ("Amazon  Mktpl*AB12", 520101, 1),
                                           ("VENMO", 200101, 5)])
    async with session_factory() as session:
        history = await history_service.load(session, open_period.period_id)

    found = history.search("amazon mktpl")
    # One group per normalized description; any of its raw spellings stands for it.
    assert [" ".join(r.description.upper().split()) for r in found] == ["AMAZON MKTPL*CD34", "AMAZON MKTPL*AB12"]
    assert found[1].times_posted == 2  # case and spacing ignored
    assert found[1].last_posted == date(2025, 12, 1)
    assert found[0].account_name == "Groceries"
    assert history.single_account("amazon mktpl*ab12") == 520101
    assert history.single_account("VENMO") is None  # posted to two accounts
    assert history.search("nothing like it") == []


async def test_history_leaves_out_inactive_accounts_and_this_period(session_factory, open_period, statement_doc):
    await _post_rows(session_factory, 12, [("OLD GYM", 520101, 2)])
    async with session_factory() as session:
        (await session.get(Account, 520101)).is_active = False
        session.add(RawTransaction(
            document_id=statement_doc.document_id, period_id=open_period.period_id, txn_date=date(2026, 1, 2),
            description="NEW GYM", amount=Decimal("-5.00"), suggested_account_code=200101,
            classifier_confidence=Decimal("1.000"), status="posted",
        ))
        await session.commit()
        history = await history_service.load(session, open_period.period_id)

    assert history.search("gym") == []
    assert history.single_account("OLD GYM") is None


async def test_history_scrubs_descriptions(session_factory, open_period):
    await _post_rows(session_factory, 12, [("ZELLE FROM JANE DOE 123456789012", 520101, 2)])
    async with session_factory() as session:
        history = await history_service.load(
            session, open_period.period_id, redact_terms=[PrivateTerm("Jane Doe", "name")]
        )

    [row] = history.search("zelle")
    assert "JANE" not in row.description.upper()
    assert "123456789012" not in row.description


async def test_classifier_loads_the_skill_and_reads_history(session_factory, statement_doc, open_period):
    await _post_rows(session_factory, 12, [("AMAZON MKTPL*AB12", 520101, 3)])
    txn = await _add_staged_txn(session_factory, statement_doc, "AMAZON MKTPL*ZZ99", Decimal("-12.00"))
    short_id = txn.raw_txn_id.hex[:8]
    seen: list[tuple[str, AgentInfo]] = []
    steps = iter([
        [("load_capability", {"id": "classify-transaction"})],
        [("past_classifications", {"merchant": "AMAZON MKTPL"})],
        [(None, {"suggestions": [{"id": short_id, "account_code": 520101, "confidence": 0.9,
                                  "reasoning": "History says groceries."}]})],
    ])

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append((str(messages), info))
        return ModelResponse(parts=[
            ToolCallPart(name or info.output_tools[0].name, args, tool_call_id=f"c{len(seen)}-{i}")
            for i, (name, args) in enumerate(next(steps))
        ])

    with classifier_agent.override(model=FunctionModel(reply)):
        async with session_factory() as session:
            count = await classify_service.classify_period(session, open_period.period_id)
            await session.commit()

    assert count == 1
    assert "past_classifications" in {t.name for t in seen[0][1].function_tools}
    assert "Transfers between your own accounts" in seen[1][0]  # the skill's body reached the model
    assert "AMAZON MKTPL*AB12" in seen[2][0] and "Groceries" in seen[2][0]  # so did the tool result
    async with session_factory() as session:
        assert (await session.get(RawTransaction, txn.raw_txn_id)).suggested_account_code == 520101


# ── the AI's own suggestion ───────────────────────────────────────────────────


async def test_classify_keeps_the_ai_suggestion_after_a_hand_edit(
    session_factory, statement_doc, open_period, monkeypatch
):
    txn = await _add_staged_txn(session_factory, statement_doc, "GROCERY STORE", Decimal("-45.00"))
    mock_run = AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=txn.raw_txn_id.hex[:8], account_code=520101, confidence=0.8, reasoning="food"),
    ]))
    stub_agent(monkeypatch, classifier_agent, mock_run)

    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await transaction_service.update_account(session, open_period.period_id, txn.raw_txn_id, 200101)
        await session.commit()

    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.suggested_account_code == 200101
    assert updated.classifier_confidence == Decimal("1.000")
    assert updated.ai_account_code == 520101
    assert updated.ai_confidence == Decimal("0.800")
    assert updated.ai_model == CLASSIFIER_MODEL


async def test_classify_records_a_history_match_once(session_factory, statement_doc, open_period, monkeypatch):
    await _add_posted_history(session_factory, "GROCERY STORE", 520101)
    txn = await _add_staged_txn(session_factory, statement_doc, "GROCERY STORE", Decimal("-45.00"))
    stub_agent(monkeypatch, classifier_agent, AsyncMock(return_value=ClassifierOutput(suggestions=[])))

    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    # Classified again from scratch, now with the model: the first suggestion stays.
    async with session_factory() as session:
        row = await session.get(RawTransaction, txn.raw_txn_id)
        row.classifier_confidence = Decimal("0")
        row.description = "SOMETHING ELSE"
        await session.commit()
    stub_agent(monkeypatch, classifier_agent, AsyncMock(return_value=ClassifierOutput(suggestions=[
        TxnSuggestion(id=txn.raw_txn_id.hex[:8], account_code=200101, confidence=0.9, reasoning="card"),
    ])))
    async with session_factory() as session:
        await classify_service.classify_period(session, open_period.period_id)
        await session.commit()

    async with session_factory() as session:
        updated = await session.get(RawTransaction, txn.raw_txn_id)
    assert updated.suggested_account_code == 200101
    assert updated.ai_account_code == 520101
    assert updated.ai_confidence == Decimal("0.950")
    assert updated.ai_model == classify_service.HISTORY_MODEL


# ── aliases ───────────────────────────────────────────────────────────────────


async def test_a_classify_run_sends_no_real_institution_names(
    session_factory, statement_doc, open_period, monkeypatch
):
    """With aliases set, the chart of accounts, the rows and the tool results the model sees
    carry aliases, and the history tool still searches the real names."""
    async with session_factory() as session:
        (await session.get(Account, 100101)).account_name = "Checking – Acme Bank"
        await term_service.add_alias(session, "Acme Bank", "Bank A")
        await term_service.add_alias(session, "Globex Brokerage", "Broker A")
        await session.commit()
    await _post_rows(session_factory, 12, [("TRANSFER TO GLOBEX BROKERAGE", 520101, 2)])
    txn = await _add_staged_txn(session_factory, statement_doc, "GLOBEX BROKERAGE XFER", Decimal("-50.00"))
    short_id = txn.raw_txn_id.hex[:8]
    seen: list[str] = []
    steps = iter([
        [("past_classifications", {"merchant": "Broker A"})],
        [(None, {"suggestions": [{"id": short_id, "account_code": 520101, "confidence": 0.9,
                                  "reasoning": "Broker A transfers go here."}]})],
    ])

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(str(messages))
        return ModelResponse(parts=[
            ToolCallPart(name or info.output_tools[0].name, args, tool_call_id=f"c{len(seen)}-{i}")
            for i, (name, args) in enumerate(next(steps))
        ])

    with classifier_agent.override(model=FunctionModel(reply)):
        async with session_factory() as session:
            assert await classify_service.classify_period(session, open_period.period_id) == 1
            await session.commit()

    assert "Checking – Bank A" in seen[0] and "Broker A XFER" in seen[0]
    # The tool searched the real name, found the history row, and it went back aliased.
    assert "TRANSFER TO Broker A" in seen[1]
    for text in seen:
        assert "ACME" not in text.upper() and "GLOBEX" not in text.upper()
    # And the suggestion is saved as usual.
    async with session_factory() as session:
        saved = await session.get(RawTransaction, txn.raw_txn_id)
    assert saved.suggested_account_code == 520101


@pytest.mark.parametrize(
    ("counts", "split"),
    [
        ({520101: 39, 520102: 1}, False),  # one stray posting: still one merchant
        ({520101: 9, 520102: 1}, False),  # exactly 90%
        ({520101: 8, 520102: 1}, True),  # 89%
        ({520101: 3, 520102: 2, 200101: 2}, True),  # a store that sells everything
        ({520101: 5}, False),
    ],
)
def test_a_description_is_split_when_no_account_holds_90_percent(counts, split):
    from app.services.history import History, PastClassification, _Group

    groups = [
        _Group("big box", True, PastClassification("BIG BOX", code, "x", n, date(2025, 12, 1)))
        for code, n in counts.items()
    ]
    assert History(groups).is_split("BIG BOX") is split
