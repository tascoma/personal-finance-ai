"""Transfers: bank rows matched to the paystub, mortgage or card row that already books them."""

from datetime import date
from decimal import Decimal

import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.account import Account
from app.models.document import Document
from app.models.raw_transaction import RawTransaction
from app.services import period as period_service
from app.services import transaction as transaction_service
from app.services import transfers

CHECKING, SAVINGS, CARD, LOAN, ESCROW, INTEREST, SALARY, TAX = (
    100101, 100102, 200101, 210102, 100202, 510101, 400101, 530101,
)
ACCOUNTS = {
    CHECKING: "Asset", SAVINGS: "Asset", ESCROW: "Asset", CARD: "Liability", LOAN: "Liability",
    INTEREST: "Expense", SALARY: "Income", TAX: "Expense",
}


@pytest_asyncio.fixture
async def factory(db_engine):
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Account(account_code=code, account_name=str(code), account_type=type_, sub_category="x",
                    normal_balance="debit" if type_ in ("Asset", "Expense") else "credit",
                    is_memo=False, is_active=True)
            for code, type_ in ACCOUNTS.items()
        ])
        await session.commit()
    yield factory


@pytest_asyncio.fixture
async def period(factory):
    async with factory() as session:
        p = await period_service.create_period(session, 2026, 11)
        await session.commit()
        return p


async def _document(factory, period, type_, source, rows) -> Document:
    """A parsed document and its rows: (day, description, amount, suggested account)."""
    async with factory() as session:
        doc = Document(period_id=period.period_id, document_type=type_, file_name=f"{type_}.csv",
                       source_account_code=source, parse_status="complete")
        session.add(doc)
        await session.flush()
        session.add_all([
            RawTransaction(document_id=doc.document_id, period_id=period.period_id,
                           txn_date=date(2026, 11, day), description=desc, amount=Decimal(amount),
                           suggested_account_code=account,
                           classifier_confidence=Decimal("1") if account else Decimal("0"))
            for day, desc, amount, account in rows
        ])
        await session.commit()
        return doc


def _paystub(factory, period, day=5, net="2784.77", source=CHECKING):
    return _document(factory, period, "paystub", source, [
        (day, "Regular", "3500.00", SALARY),
        (day, "Federal tax", f"-{Decimal('3500.00') - Decimal(net)}", TAX),
        (day, "Net Pay", net, source),
    ])


async def _match(factory, period) -> int:
    async with factory() as session:
        n = await transfers.match_period(session, period.period_id)
        await session.commit()
        return n


async def _matches(factory, period) -> dict[str, str | None]:
    """Each bank row's description, and the description of the row it matched."""
    async with factory() as session:
        rows = {r.raw_txn_id: r for r in await session.scalars(
            select(RawTransaction).where(RawTransaction.period_id == period.period_id))}
        bank = [r for r in rows.values() if r.description.startswith("BANK")]
        return {r.description: rows[r.matched_txn_id].description if r.matched_txn_id else None
                for r in bank}


async def test_each_kind_of_transfer_is_matched_and_the_rest_are_not(factory, period):
    await _paystub(factory, period)
    await _document(factory, period, "mortgage_statement", CHECKING, [
        (4, "Mortgage Principal", "-277.12", LOAN),
        (4, "Mortgage Interest", "-1713.47", INTEREST),
        (4, "Escrow Deposit", "-322.97", ESCROW),
    ])
    await _document(factory, period, "credit_card", CARD, [
        (5, "INTERNET PAYMENT THANK YOU", "1265.63", None),
        (8, "COFFEE", "-4.50", None),
    ])
    await _document(factory, period, "bank_statement", CHECKING, [
        (5, "BANK payroll", "2784.77", None),
        (3, "BANK newrez", "-2313.56", None),
        (6, "BANK card payment", "-1265.63", None),
        (9, "BANK electricity", "-88.10", None),
        (10, "BANK venmo", "2784.77", None),  # the paycheck's amount, but it's taken
    ])

    assert await _match(factory, period) == 3
    assert await _matches(factory, period) == {
        "BANK payroll": "Net Pay",
        "BANK newrez": "Mortgage Principal",  # the mortgage's first line stands for the whole payment
        "BANK card payment": "INTERNET PAYMENT THANK YOU",
        "BANK electricity": None,
        "BANK venmo": None,
    }


async def test_two_equal_paychecks_each_get_their_own_deposit(factory, period):
    await _paystub(factory, period, day=5)
    await _paystub(factory, period, day=19)
    await _document(factory, period, "bank_statement", CHECKING, [
        (20, "BANK payroll 2", "2784.77", None),
        (5, "BANK payroll 1", "2784.77", None),
    ])

    assert await _match(factory, period) == 2
    async with factory() as session:
        rows = {r.raw_txn_id: r for r in await session.scalars(select(RawTransaction))}
    pairs = {(r.txn_date.day, rows[r.matched_txn_id].txn_date.day)
             for r in rows.values() if r.matched_txn_id}
    assert pairs == {(5, 5), (20, 19)}


async def test_the_window_is_five_days_and_amounts_match_to_the_cent(factory, period):
    await _paystub(factory, period, day=1)
    await _document(factory, period, "credit_card", CARD, [(10, "PAYMENT", "500.00", None)])
    await _document(factory, period, "bank_statement", CHECKING, [
        (7, "BANK payroll late", "2784.77", None),  # 6 days
        (15, "BANK card", "-500.00", None),  # 5 days
        (15, "BANK card penny", "-500.01", None),
    ])

    assert await _match(factory, period) == 1
    assert await _matches(factory, period) == {
        "BANK payroll late": None, "BANK card": "PAYMENT", "BANK card penny": None,
    }


async def test_only_the_account_the_other_document_names(factory, period):
    await _paystub(factory, period, source=SAVINGS)  # net pay goes to savings
    await _document(factory, period, "credit_card", CARD, [(5, "PAYMENT", "100.00", SAVINGS)])
    await _document(factory, period, "bank_statement", CHECKING, [
        (5, "BANK payroll", "2784.77", None),
        (5, "BANK card", "-100.00", None),
    ])

    assert await _match(factory, period) == 0


async def test_upload_order_doesnt_matter_and_matching_is_idempotent(factory, period):
    await _document(factory, period, "bank_statement", CHECKING, [(5, "BANK payroll", "2784.77", None)])
    assert await _match(factory, period) == 0  # nothing to match yet

    await _paystub(factory, period)
    assert await _match(factory, period) == 1
    assert await _match(factory, period) == 0
    assert await _matches(factory, period) == {"BANK payroll": "Net Pay"}


async def test_a_declined_or_posted_row_is_left_alone(factory, period):
    await _paystub(factory, period, day=5)
    await _paystub(factory, period, day=19)
    bank = await _document(factory, period, "bank_statement", CHECKING, [
        (5, "BANK declined", "2784.77", None),
        (19, "BANK posted", "2784.77", None),
    ])
    async with factory() as session:
        for r in await session.scalars(select(RawTransaction).where(
                RawTransaction.document_id == bank.document_id)):
            if r.description == "BANK declined":
                r.match_declined = True
            else:
                r.status = "posted"
        await session.commit()

    assert await _match(factory, period) == 0


async def test_a_reparsed_document_frees_its_match_and_it_is_matched_again(factory, period):
    stub = await _paystub(factory, period)
    await _document(factory, period, "bank_statement", CHECKING, [(5, "BANK payroll", "2784.77", None)])
    assert await _match(factory, period) == 1

    # A reparse deletes the document's rows and writes them again.
    async with factory() as session:
        await session.execute(delete(RawTransaction).where(RawTransaction.document_id == stub.document_id))
        await session.commit()
    assert await _matches(factory, period) == {"BANK payroll": None}

    await _paystub(factory, period)
    assert await _match(factory, period) == 1


async def test_a_matched_row_counts_as_a_copy(factory, period):
    await _paystub(factory, period)
    await _document(factory, period, "bank_statement", CHECKING, [(5, "BANK payroll", "2784.77", None)])
    await _match(factory, period)

    async with factory() as session:
        free = (await session.scalars(select(RawTransaction.description).where(
            RawTransaction.is_copy.is_(False), RawTransaction.description.startswith("BANK")))).all()
        row = await session.scalar(select(RawTransaction).where(RawTransaction.description == "BANK payroll"))
    assert free == []
    assert row.is_copy


async def test_review_lists_each_match_with_what_it_matched(factory, period, client):
    await _paystub(factory, period)
    await _document(factory, period, "credit_card", CARD, [(5, "PAYMENT", "100.00", None)])
    await _document(factory, period, "bank_statement", CHECKING, [
        (5, "BANK payroll", "2784.77", None),
        (6, "BANK card", "-100.00", None),
        (9, "BANK electricity", "-88.10", None),
    ])
    await _match(factory, period)

    page = (await client.get(f"/api/periods/{period.period_id}/journal")).json()

    assert [(m["description"], m["matched_with"]) for m in page["matched"]] == [
        ("BANK payroll", "paystub net pay, Nov 5"),
        ("BANK card", "card payment, Nov 5"),
    ]
    assert "BANK payroll" not in {t["description"] for t in page["staged"]}
    assert "BANK electricity" in {t["description"] for t in page["staged"]}


async def test_an_unmatched_row_is_reviewed_like_any_other_and_never_matched_again(factory, period, client):
    await _paystub(factory, period)
    await _document(factory, period, "bank_statement", CHECKING, [(5, "BANK payroll", "2784.77", None)])
    await _match(factory, period)
    page = (await client.get(f"/api/periods/{period.period_id}/journal")).json()
    row_id = page["matched"][0]["raw_txn_id"]

    r = await client.post(f"/api/periods/{period.period_id}/transactions/{row_id}/unmatch")
    assert r.status_code == 200
    assert r.json()["matched_txn_id"] is None

    assert await _match(factory, period) == 0
    page = (await client.get(f"/api/periods/{period.period_id}/journal")).json()
    assert page["matched"] == []
    assert "BANK payroll" in {t["description"] for t in page["staged"]}
    assert page["has_unclassified"]  # ready for the classifier

    again = await client.post(f"/api/periods/{period.period_id}/transactions/{row_id}/unmatch")
    assert again.status_code == 404  # not a matched row any more


async def test_a_matched_row_doesnt_hold_up_review(factory, period, client):
    """Approving every row on the review tab finishes the step: matched rows aren't on it."""
    await _paystub(factory, period)
    await _document(factory, period, "bank_statement", CHECKING, [(5, "BANK payroll", "2784.77", None)])
    await _match(factory, period)
    url = f"/api/periods/{period.period_id}"

    staged = (await client.get(f"{url}/journal")).json()["staged"]
    assert (await client.get(url)).json()["staged_count"] == len(staged) == 3
    for row in staged:
        assert (await client.post(f"{url}/transactions/{row['raw_txn_id']}/approve")).status_code == 200

    steps = {step["key"]: step for step in (await client.get(f"{url}/close")).json()["steps"]}
    assert steps["review"]["done"]


async def test_reject_all_keeps_matched_rows(factory, period):
    await _document(factory, period, "bank_statement", CHECKING, [
        (5, "BANK payroll", "2784.77", None), (9, "BANK electricity", "-88.10", None),
    ])
    await _paystub(factory, period)
    await _match(factory, period)
    async with factory() as session:
        # The paystub is approved already, so only the bank's rows are to review.
        for row in await session.scalars(select(RawTransaction)):
            if not row.description.startswith("BANK"):
                row.status = "approved"
        await session.flush()
        assert await transaction_service.reject_all_staged(session, period.period_id) == 1
        await session.commit()
    assert await _matches(factory, period) == {"BANK payroll": "Net Pay"}
