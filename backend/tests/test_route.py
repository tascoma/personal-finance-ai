"""The router's service: a document's source account."""

import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.router import DocumentPlan
from app.models.account import Account
from app.models.document import Document
from app.services import period as period_service
from app.services import route as route_service

TYPES = {100101: "Asset", 100102: "Asset", 200101: "Liability", 200102: "Liability", 210102: "Liability"}


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Account(account_code=code, account_name=str(code), account_type=type_,
                    sub_category="x", normal_balance="debit" if type_ == "Asset" else "credit",
                    is_memo=False, is_active=True)
            for code, type_ in TYPES.items()
        ])
        await session.commit()
    yield factory


def _plan(type_: str, code: int | None) -> DocumentPlan:
    return DocumentPlan(document_id=uuid.uuid4(), resolved_type=type_, type_reason="t",
                        resolved_source_account_code=code, source_account_reason="r")


BOOKS = {"mortgage_statement": 100101, "credit_card": 200101}


@pytest.mark.parametrize(
    ("type_", "code", "expected"),
    [
        ("mortgage_statement", 210102, 100101),  # the books answer, whatever the router said
        ("mortgage_statement", None, 100101),  # router left it blank: the books still answer
        ("credit_card", 200102, 200101),  # the books win over another card
        ("bank_statement", 100102, 100102),  # no history for the type: the router's answer
        ("bank_statement", None, None),  # neither: blank, for review
        ("bank_statement", 200101, None),  # a bank statement on a liability: blank, not a guess
        ("paystub", 210102, None),  # net pay into the loan: blank
        ("investment", 210102, 210102),  # a type with no guard is taken as named
    ],
)
def test_the_source_account_comes_from_the_books_then_the_router(type_, code, expected):
    settled = route_service.settle_source(_plan(type_, code), TYPES, BOOKS)
    assert settled.resolved_source_account_code == expected


def test_a_wrong_kind_of_account_in_the_books_is_still_refused():
    settled = route_service.settle_source(_plan("credit_card", None), TYPES, {"credit_card": 100101})
    assert settled.resolved_source_account_code is None
    assert "liability" in settled.source_account_reason


def test_an_unchanged_answer_keeps_the_routers_reason():
    step = _plan("bank_statement", 100101)
    assert route_service.settle_source(step, TYPES, {}) is step


async def test_the_books_answer_only_from_earlier_periods_with_one_account(session_factory):
    async with session_factory() as session:
        nov = await period_service.create_period(session, 2025, 11)
        dec = await period_service.create_period(session, 2025, 12)
        jan = await period_service.create_period(session, 2026, 1)
        def doc(period, type_, code):
            return Document(period_id=period.period_id, document_type=type_, file_name="f",
                            source_account_code=code, parse_status="complete")
        session.add_all([
            doc(nov, "mortgage_statement", 100101),
            doc(dec, "mortgage_statement", 100101),
            doc(nov, "credit_card", 200101),
            doc(dec, "credit_card", 200102),  # two cards: no single answer
            doc(dec, "paystub", None),  # never resolved: doesn't count
            # This month's, routed to the loan by mistake: not earlier, so it can't vouch for itself.
            doc(jan, "mortgage_statement", 210102),
            doc(jan, "bank_statement", 100101),
        ])
        await session.commit()

    async with session_factory() as session:
        assert await route_service.sources_from_books(session, date(2026, 1, 1)) == {
            "mortgage_statement": 100101
        }
        assert await route_service.sources_from_books(session, date(2025, 12, 1)) == {
            "mortgage_statement": 100101, "credit_card": 200101
        }
        assert await route_service.sources_from_books(session, date(2025, 11, 1)) == {}
