"""The router's service: a mortgage statement's source account."""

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


@pytest_asyncio.fixture
async def session_factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Account(account_code=100101, account_name="Checking", account_type="Asset",
                    sub_category="Cash", normal_balance="debit", is_memo=False, is_active=True),
            Account(account_code=210102, account_name="Mortgage Payable", account_type="Liability",
                    sub_category="Loans", normal_balance="credit", is_memo=False, is_active=True),
        ])
        await session.commit()
    yield factory


def _plan(type_: str, code: int | None) -> DocumentPlan:
    return DocumentPlan(document_id=uuid.uuid4(), resolved_type=type_, type_reason="t",
                        resolved_source_account_code=code, source_account_reason="r")


@pytest.mark.parametrize(
    ("type_", "code", "expected"),
    [
        ("mortgage_statement", 210102, 100101),  # the loan: never the paying side
        ("mortgage_statement", None, 100101),  # not named: the account that paid last time
        ("mortgage_statement", 100102, 100102),  # a named asset account stands
        ("credit_card", 200101, 200101),  # other types are left alone
    ],
)
def test_a_mortgage_is_paid_from_an_asset_account(type_, code, expected):
    types = {100101: "Asset", 100102: "Asset", 200101: "Liability", 210102: "Liability"}
    settled = route_service.settle_mortgage_source(_plan(type_, code), types, 100101)
    assert settled.resolved_source_account_code == expected


async def test_the_last_mortgage_payer_comes_from_earlier_periods_only(session_factory):
    async with session_factory() as session:
        december = await period_service.create_period(session, 2025, 12)
        january = await period_service.create_period(session, 2026, 1)
        session.add_all([
            Document(period_id=december.period_id, document_type="mortgage_statement",
                     file_name="m.pdf", source_account_code=100101, parse_status="complete"),
            # This month's, routed to the loan by mistake: neither earlier nor an asset.
            Document(period_id=january.period_id, document_type="mortgage_statement",
                     file_name="m2.pdf", source_account_code=210102, parse_status="pending"),
        ])
        await session.commit()

    async with session_factory() as session:
        assert await route_service.last_mortgage_payer(session, date(2026, 1, 1)) == 100101
        assert await route_service.last_mortgage_payer(session, date(2025, 12, 1)) is None
