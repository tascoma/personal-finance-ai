"""Tests for the classifier eval: case building, the month runner and scoring."""

import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.classifier import TxnInput, classifier_agent
from app.agents.models import CLASSIFIER_MODEL
from app.agents.router import router_agent
from app.models.account import Account
from app.models.document import Document
from app.models.raw_transaction import RawTransaction
from app.services import history as history_service
from app.services import period as period_service
from evals import classifier as eval_classifier
from evals import models as catalog
from evals import router as router_eval
from evals import run as run_module
from evals.build import AnswerKey, ClassifierInputs, classifier_cases
from evals.classifier import ClassifierRun, Counts, Suggestion, classify_month, misses, score

# ── fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def offline_eval_model(monkeypatch):
    """conftest's `offline_models` covers the app's services, not the evals' modules, whose
    `get_model` would raise here for want of a gateway key. The agent's override replaces it."""
    monkeypatch.setattr(eval_classifier, "get_model", lambda _name: TestModel())
    monkeypatch.setattr(router_eval, "get_model", lambda _name: TestModel())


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
            Account(account_code=520102, account_name="Dining", account_type="Expense",
                    sub_category="Food", normal_balance="debit", is_memo=False, is_active=True),
            Account(account_code=520199, account_name="Retired", account_type="Expense",
                    sub_category="Food", normal_balance="debit", is_memo=False, is_active=True),
        ])
        await session.commit()
    yield factory


async def _post(
    session_factory,
    year: int,
    month: int,
    rows: list[tuple],
    doc_type: str = "bank_statement",
    source_code: int = 100101,
):
    """One period with one document. rows: (description, account_code[, status[, is_duplicate]]).
    Returns the period and the rows' raw_txn_ids, in order."""
    async with session_factory() as session:
        period = await period_service.create_period(session, year, month)
        doc = Document(period_id=period.period_id, document_type=doc_type,
                       file_name=f"{doc_type}-{month}.csv", source_account_code=source_code,
                       parse_status="complete")
        session.add(doc)
        await session.flush()
        txns = []
        for i, (description, code, *rest) in enumerate(rows, start=1):
            status = rest[0] if rest else "posted"
            txns.append(RawTransaction(
                document_id=doc.document_id, period_id=period.period_id,
                txn_date=date(year, month, i), description=description, amount=Decimal("-20.00"),
                suggested_account_code=code, classifier_confidence=Decimal("1.000"),
                status=status, is_duplicate=bool(rest[1]) if len(rest) > 1 else False,
            ))
        session.add_all(txns)
        await session.commit()
    return period, [t.raw_txn_id for t in txns]


# ── history `before` ──────────────────────────────────────────────────────────


async def test_history_before_keeps_only_earlier_periods(session_factory):
    await _post(session_factory, 2026, 1, [("JAN SHOP", 520101)])
    feb, _ = await _post(session_factory, 2026, 2, [])
    await _post(session_factory, 2026, 3, [("MAR SHOP", 520101)])

    async with session_factory() as session:
        everything = await history_service.load(session, feb.period_id)
        replay = await history_service.load(session, feb.period_id, before=date(2026, 2, 1))

    assert everything.single_account("JAN SHOP") == 520101
    assert everything.single_account("MAR SHOP") == 520101
    assert replay.single_account("JAN SHOP") == 520101
    assert replay.single_account("MAR SHOP") is None


# ── classifier_cases ──────────────────────────────────────────────────────────


async def test_cases_are_one_per_period_oldest_first(session_factory):
    await _post(session_factory, 2026, 3, [("MAR ITEM", 520101)])
    await _post(session_factory, 2026, 1, [("JAN ITEM", 520101)])

    async with session_factory() as session:
        cases, inactive = await classifier_cases(session)

    assert [c.name for c in cases] == ["2026-01", "2026-03"]
    assert inactive == 0


async def test_cases_include_only_posted_non_duplicate_statement_rows(session_factory):
    _, ids = await _post(session_factory, 2026, 1, [
        ("KEPT", 520101),
        ("STAGED", 520101, "staged"),
        ("DUPE", 520101, "posted", True),
    ])
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 2)
        stub = Document(period_id=period.period_id, document_type="paystub", file_name="p.pdf",
                        source_account_code=100101, parse_status="complete")
        session.add(stub)
        await session.flush()
        session.add(RawTransaction(
            document_id=stub.document_id, period_id=period.period_id, txn_date=date(2026, 2, 1),
            description="PAYROLL", amount=Decimal("100.00"), suggested_account_code=520101,
            classifier_confidence=Decimal("1.000"), status="posted"))
        await session.commit()

    async with session_factory() as session:
        cases, _ = await classifier_cases(session)

    [case] = cases  # February has only a paystub row, so it has no case
    assert case.name == "2026-01"
    assert case.metadata.expected == {ids[0].hex[:8]: 520101}


async def test_cases_split_history_matches_from_model_rows(session_factory):
    await _post(session_factory, 2026, 1, [("COFFEE HUT", 520102)])
    _, ids = await _post(
        session_factory, 2026, 2, [("coffee  hut", 520102), ("NEW PLACE", 520101)],
        doc_type="credit_card", source_code=200101,
    )

    async with session_factory() as session:
        cases, _ = await classifier_cases(session)

    jan, feb = (c.inputs for c in cases)
    assert jan.matched == {}  # no history before the first month
    assert [r.description for r in jan.rows] == ["COFFEE HUT"]
    assert feb.matched == {ids[0].hex[:8]: 520102}
    [row] = feb.rows
    assert row == TxnInput(id=ids[1].hex[:8], description="NEW PLACE", amount=Decimal("-20.00"),
                           source_account_name="Mastercard", source_account_type="Liability")
    assert cases[1].metadata.expected == {ids[0].hex[:8]: 520102, ids[1].hex[:8]: 520101}
    assert feb.valid_codes == {100101, 200101, 520101, 520102, 520199}


async def test_cases_months_filter(session_factory):
    await _post(session_factory, 2026, 1, [("A", 520101)])
    await _post(session_factory, 2026, 2, [("B", 520101)])

    async with session_factory() as session:
        cases, _ = await classifier_cases(session, months=[date(2026, 2, 1)])

    assert [c.name for c in cases] == ["2026-02"]


async def test_cases_leave_out_rows_posted_to_an_inactive_account(session_factory):
    _, ids = await _post(session_factory, 2026, 1, [("OLD THING", 520199), ("FINE", 520101)])
    async with session_factory() as session:
        (await session.get(Account, 520199)).is_active = False
        await session.commit()

    async with session_factory() as session:
        cases, inactive = await classifier_cases(session)

    [case] = cases
    assert inactive == 1
    assert case.metadata.expected == {ids[1].hex[:8]: 520101}
    assert [r.description for r in case.inputs.rows] == ["FINE"]


# ── classify_month ────────────────────────────────────────────────────────────


def _inputs(rows: list[TxnInput], matched: dict[str, int] | None = None) -> ClassifierInputs:
    return ClassifierInputs(
        period_start=date(2026, 1, 1), coa_table="code | name", history=history_service.History(),
        rows=rows, matched=matched or {}, valid_codes={520101, 520102},
        descriptions={r.id: r.description for r in rows},
    )


def _txn(txn_id: str, description: str = "SHOP") -> TxnInput:
    return TxnInput(id=txn_id, description=description, amount=Decimal("-5.00"),
                    source_account_name="Checking", source_account_type="Asset")


async def test_classify_month_returns_suggestions_keyed_by_id():
    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"suggestions": [
            {"id": "aaaa1111", "account_code": 520101, "confidence": 0.9, "reasoning": "food"},
            {"id": "bbbb2222", "account_code": 520102, "confidence": 0.4, "reasoning": "meal"},
        ]})])

    with classifier_agent.override(model=FunctionModel(reply)):
        run = await classify_month(
            _inputs([_txn("aaaa1111"), _txn("bbbb2222")]), CLASSIFIER_MODEL, asyncio.Semaphore(4)
        )

    assert run.suggestions == {
        "aaaa1111": Suggestion(520101, 0.9),
        "bbbb2222": Suggestion(520102, 0.4),
    }
    assert run.failed_batches == 0
    assert run.requests == 1


async def test_classify_month_counts_a_failed_batch_instead_of_raising():
    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("provider down")

    with classifier_agent.override(model=FunctionModel(reply)):
        run = await classify_month(_inputs([_txn("aaaa1111")]), CLASSIFIER_MODEL, asyncio.Semaphore(4))

    assert run.failed_batches == 1
    assert run.suggestions == {}


# ── score and misses ──────────────────────────────────────────────────────────


def _scored() -> tuple[ClassifierInputs, ClassifierRun, AnswerKey]:
    """Two history rows (one right, one wrong) and four model rows: confident and right, unsure
    and wrong, no suggestion, and an account that is not in the chart."""
    inputs = _inputs(
        [_txn("m_right", "RIGHT SHOP"), _txn("m_wrong", "WRONG SHOP"),
         _txn("m_none", "NONE SHOP"), _txn("m_bad", "BAD SHOP")],
        matched={"h_right": 520101, "h_wrong": 520101},
    )
    inputs.descriptions.update({"h_right": "HIST RIGHT", "h_wrong": "HIST WRONG"})
    run = ClassifierRun(suggestions={
        "m_right": Suggestion(520101, 0.9),
        "m_wrong": Suggestion(520101, 0.5),  # below the 0.7 flag threshold
        "m_bad": Suggestion(999999, 0.95),
    })
    key = AnswerKey({"h_right": 520101, "h_wrong": 520102, "m_right": 520101,
                     "m_wrong": 520102, "m_none": 520101, "m_bad": 520101})
    return inputs, run, key


def test_score_counts_each_outcome():
    c = score(*_scored())

    assert c == Counts(rows=6, correct=2, model_rows=4, model_correct=1, history_rows=2,
                       history_correct=1, confident=1, confident_correct=1, missing=2)


def test_rates_from_counts():
    rates = score(*_scored()).rates()

    assert rates == {
        "accuracy": 2 / 6,
        "model_accuracy": 1 / 4,
        "history_accuracy": 1 / 2,
        "confident_accuracy": 1.0,
        "flagged": 3 / 4,
    }


def test_rates_are_zero_without_rows_and_counts_add():
    assert set(Counts().rates().values()) == {0.0}
    total = Counts(rows=1, correct=1) + Counts(rows=2, correct=1, missing=1)
    assert (total.rows, total.correct, total.missing) == (3, 2, 1)


def test_misses_lists_wrong_rows_with_scrubbed_description():
    inputs, run, key = _scored()

    out = misses(inputs, run, key)

    assert {m["description"] for m in out} == {"HIST WRONG", "WRONG SHOP", "NONE SHOP", "BAD SHOP"}
    by_desc = {m["description"]: m for m in out}
    assert by_desc["HIST WRONG"] == {"month": "2026-01", "description": "HIST WRONG",
                                     "expected": 520102, "got": 520101, "confidence": None,
                                     "by": "history"}
    assert by_desc["WRONG SHOP"]["got"] == 520101
    assert by_desc["WRONG SHOP"]["expected"] == 520102
    assert by_desc["WRONG SHOP"]["confidence"] == 0.5
    assert by_desc["WRONG SHOP"]["by"] == "model"
    assert by_desc["NONE SHOP"]["got"] is None  # no suggestion
    assert by_desc["BAD SHOP"]["got"] == 999999


# ── the sweep: catalog, approval and the pick ─────────────────────────────────


def test_every_catalog_model_is_from_an_approved_provider():
    assert {c.provider for c in catalog.CATALOG} <= catalog.APPROVED_PROVIDERS
    catalog.check_approved([c.name for c in catalog.CATALOG])


def test_a_model_from_an_unapproved_provider_is_refused():
    with pytest.raises(SystemExit, match="isn't an approved provider"):
        catalog.check_approved(["gateway/groq:llama-4"])


def test_cost_uses_the_catalog_price_per_million_tokens():
    name = catalog.CATALOG[0].name
    c = catalog.CATALOG[0]
    assert catalog.cost(name, 1_000_000, 2_000_000) == c.input_per_m + 2 * c.output_per_m
    assert catalog.cost("gateway/anthropic:not-in-catalog", 1, 1) is None


def _row(model, passes, cost, failed=0):
    return (model, Counts(), cost, 0.0, failed, passes)


def test_pick_is_the_cheapest_model_within_noise_of_the_best():
    summary = [
        _row("best", [0.70, 0.72, 0.68], 1.00),
        _row("close-and-cheap", [0.69, 0.66, 0.70], 0.10),
        _row("cheaper-but-worse", [0.55, 0.56, 0.54], 0.01),
    ]
    out = run_module.pick(summary)
    assert "Pick: close-and-cheap" in out
    assert "cheaper-but-worse (" not in out


def test_a_model_with_failed_batches_never_meets_the_bar():
    summary = [
        _row("best", [0.70, 0.71], 1.00),
        _row("cheap-but-flaky", [0.70, 0.71], 0.01, failed=1),
    ]
    assert "Pick: best" in run_module.pick(summary)


def test_a_split_description_never_counts_as_confident():
    """Production flags a description that history posted to several accounts, so the eval does."""
    from app.services.history import History, PastClassification, _Group

    def group(code: int) -> _Group:
        row = PastClassification("BIG BOX", code, "x", 1, date(2025, 12, 1))
        return _Group(key="big box", is_active=True, row=row)

    inputs = _inputs([_txn("m_split", "BIG BOX"), _txn("m_plain", "CAFE")])
    inputs.history = History([group(520101), group(520102)])
    run = ClassifierRun(suggestions={"m_split": Suggestion(520101, 0.95), "m_plain": Suggestion(520101, 0.95)})

    c = score(inputs, run, AnswerKey({"m_split": 520101, "m_plain": 520101}))

    assert inputs.history.is_split(" Big  Box ")
    assert (c.model_correct, c.confident, c.confident_correct) == (2, 1, 1)


# ── router ────────────────────────────────────────────────────────────────────


def _router_inputs() -> router_eval.RouterInputs:
    return router_eval.RouterInputs(
        period_start=date(2026, 3, 1), prompt="docs", from_books={"mortgage_statement": 100101},
        account_types={100101: "Asset", 200101: "Liability", 210102: "Liability"},
    )


async def test_route_month_settles_a_mortgage_on_the_paying_account():
    card, mortgage = uuid.uuid4(), uuid.uuid4()

    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"steps": [
            {"document_id": str(card), "resolved_type": "credit_card", "type_reason": "t",
             "resolved_source_account_code": 200101},
            {"document_id": str(mortgage), "resolved_type": "mortgage_statement", "type_reason": "t",
             "resolved_source_account_code": 210102},  # the loan: the books name the payer
        ]})])

    with router_agent.override(model=FunctionModel(reply)):
        run = await router_eval.route_month(_router_inputs(), CLASSIFIER_MODEL)

    assert run.plans == {str(card): ("credit_card", 200101), str(mortgage): ("mortgage_statement", 100101)}
    assert run.failed == 0


async def test_route_month_counts_a_failure_instead_of_raising():
    def reply(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise RuntimeError("provider down")

    with router_agent.override(model=FunctionModel(reply)):
        run = await router_eval.route_month(_router_inputs(), CLASSIFIER_MODEL)

    assert (run.failed, run.plans) == (1, {})


def test_router_score_and_misses():
    key = router_eval.RouterKey({"a": ("credit_card", 200101), "b": ("paystub", 100101),
                                 "c": ("bank_statement", 100101), "d": ("mortgage_statement", 100101)})
    run = router_eval.RouterRun(plans={
        "a": ("credit_card", 200101),  # right
        "b": ("paystub", None),  # type right, no account
        "c": ("credit_card", 100101),  # account right, wrong type
    })  # "d" left out

    c = router_eval.score(run, key)

    assert c == router_eval.RouterCounts(docs=4, type_right=2, source_right=2, both_right=1, missing=1)
    assert c.rates() == {"type": 0.5, "source": 0.5, "both": 0.25}
    assert {m["got"] and tuple(m["got"]) for m in router_eval.misses(_router_inputs(), run, key)} == {
        ("paystub", None), ("credit_card", 100101), None,
    }
