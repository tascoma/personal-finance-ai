"""Tests for the Period resource — service + HTTP routes."""

from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.models.account import Account
from app.models.document import Document
from app.models.journal import JournalEntry, JournalLine
from app.models.period import Period
from app.models.raw_transaction import RawTransaction
from app.models.reconciliation import Reconciliation
from app.models.stated_balance import StatedBalance
from app.services import period as period_service

# ── Service-level tests ──────────────────────────────────────────────────────


async def test_month_bounds_handles_leap_year():
    start, end = period_service.month_bounds(2024, 2)
    assert start == date(2024, 2, 1)
    assert end == date(2024, 2, 29)


async def test_create_period_service(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
    assert period.period_start == date(2026, 1, 1)
    assert period.period_end == date(2026, 1, 31)
    assert period.status == "open"


async def test_service_flushes_but_does_not_commit(session_factory):
    async with session_factory() as session:
        await period_service.create_period(session, 2026, 1)
        await session.rollback()
    async with session_factory() as session:
        assert (await session.scalar(select(func.count()).select_from(Period))) == 0


async def test_failed_request_rolls_back_the_flushed_write(
    client: AsyncClient, session_factory, monkeypatch
):
    """A route's write is one transaction: if the request dies after the service
    flushed, nothing is saved."""
    real_create = period_service.create_period

    async def create_then_fail(*args, **kwargs):
        await real_create(*args, **kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(period_service, "create_period", create_then_fail)
    with pytest.raises(RuntimeError):
        await client.post("/api/periods", json={"year": 2026, "month": 1})
    async with session_factory() as session:
        assert (await session.scalar(select(func.count()).select_from(Period))) == 0


async def test_create_period_duplicate_rejected(session_factory):
    async with session_factory() as session:
        await period_service.create_period(session, 2026, 1)
        await session.commit()
        with pytest.raises(period_service.PeriodError):
            await period_service.create_period(session, 2026, 1)


async def test_close_period(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id
        await period_service.close_period(session, pid)
        await session.commit()

        refreshed = await session.get(Period, pid)
        assert refreshed.status == "closed"
        assert refreshed.closed_at is not None


async def test_close_already_closed_period_rejected(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        await period_service.close_period(session, period.period_id)
        await session.commit()
        with pytest.raises(period_service.PeriodError):
            await period_service.close_period(session, period.period_id)


async def test_delete_any_status(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id
        await period_service.close_period(session, pid)
        await session.commit()
        await period_service.delete_period(session, pid)
        await session.commit()
        remaining = await session.scalar(select(Period).where(Period.period_id == pid))
        assert remaining is None


async def test_delete_open_succeeds(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id
        await period_service.delete_period(session, pid)
        await session.commit()

        remaining = await session.scalar(select(Period).where(Period.period_id == pid))
        assert remaining is None


async def test_delete_period_removes_all_children(session_factory):
    """Regression test for the pre-102e2de bug where delete_period left
    orphaned rows in documents/raw_transactions/stated_balances (and others)
    behind because it deleted the period without touching its children."""
    async with session_factory() as session:
        session.add_all([
            Account(account_code=100101, account_name="Checking", account_type="Asset",
                    sub_category="Cash", normal_balance="debit"),
            Account(account_code=520101, account_name="Groceries", account_type="Expense",
                    sub_category="Food", normal_balance="debit"),
        ])
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id

        doc = Document(
            period_id=pid,
            document_type="bank_statement",
            file_name="test.csv",
            source_account_code=100101,
            parse_status="complete",
        )
        session.add(doc)
        await session.commit()
        await session.refresh(doc)

        txn = RawTransaction(
            document_id=doc.document_id,
            period_id=pid,
            txn_date=date(2026, 1, 10),
            description="GROCERY STORE",
            amount=Decimal("-45.00"),
            suggested_account_code=520101,
            classifier_confidence=Decimal("0.95"),
            is_flagged=False,
            is_duplicate=False,
            status="staged",
        )
        session.add(txn)
        await session.commit()
        await session.refresh(txn)

        entry = JournalEntry(
            period_id=pid,
            entry_date=date(2026, 1, 10),
            description="GROCERY STORE",
            source_type="statement",
            source_document_id=doc.document_id,
        )
        session.add(entry)
        await session.commit()
        await session.refresh(entry)

        line1 = JournalLine(
            entry_id=entry.entry_id, account_code=520101,
            debit_amount=Decimal("45.00"), credit_amount=Decimal("0"),
        )
        line2 = JournalLine(
            entry_id=entry.entry_id, account_code=100101,
            debit_amount=Decimal("0"), credit_amount=Decimal("45.00"),
        )
        session.add_all([line1, line2])

        sb = StatedBalance(period_id=pid, account_code=100101, stated_balance=Decimal("1000.00"))
        session.add(sb)

        recon = Reconciliation(
            period_id=pid, account_code=100101,
            computed_balance=Decimal("1000.00"), stated_balance=Decimal("1000.00"),
            status="reconciled",
        )
        session.add(recon)
        await session.commit()

        await period_service.delete_period(session, pid)
        await session.commit()

    async with session_factory() as session:
        assert await session.scalar(select(Period).where(Period.period_id == pid)) is None
        assert await session.scalar(select(func.count()).select_from(Document).where(Document.period_id == pid)) == 0
        assert await session.scalar(select(func.count()).select_from(RawTransaction).where(RawTransaction.period_id == pid)) == 0
        assert await session.scalar(select(func.count()).select_from(JournalEntry).where(JournalEntry.period_id == pid)) == 0
        assert await session.scalar(select(func.count()).select_from(JournalLine).where(JournalLine.entry_id == entry.entry_id)) == 0
        assert await session.scalar(select(func.count()).select_from(StatedBalance).where(StatedBalance.period_id == pid)) == 0
        assert await session.scalar(select(func.count()).select_from(Reconciliation).where(Reconciliation.period_id == pid)) == 0


async def test_reopen_period_service(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id
        await period_service.close_period(session, pid)
        await session.commit()
        reopened = await period_service.reopen_period(session, pid)
        await session.commit()
        assert reopened.status == "open"
        assert reopened.closed_at is None


async def test_reopen_non_closed_period_rejected(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        with pytest.raises(period_service.PeriodError):
            await period_service.reopen_period(session, period.period_id)


# ── HTTP route tests ─────────────────────────────────────────────────────────


async def test_list_periods_empty(client: AsyncClient):
    response = await client.get("/api/periods")
    assert response.status_code == 200
    assert response.json() == []


async def test_list_periods_pagination(client: AsyncClient):
    # Three periods, returned newest-first by period_start.
    for month in (1, 2, 3):
        await client.post("/api/periods", json={"year": 2026, "month": month})

    page1 = await client.get("/api/periods?limit=2")
    assert [p["period_start"] for p in page1.json()] == ["2026-03-01", "2026-02-01"]
    page2 = await client.get("/api/periods?limit=2&offset=2")
    assert [p["period_start"] for p in page2.json()] == ["2026-01-01"]
    # Omitting limit returns all rows (unchanged default behavior).
    assert len((await client.get("/api/periods")).json()) == 3


async def test_create_period_via_api(client: AsyncClient):
    response = await client.post("/api/periods", json={"year": 2026, "month": 4})
    assert response.status_code == 201
    data = response.json()
    assert data["period_start"] == "2026-04-01"
    assert data["status"] == "open"


async def test_create_duplicate_period_returns_400(client: AsyncClient):
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    response = await client.post("/api/periods", json={"year": 2026, "month": 4})
    assert response.status_code == 400
    assert "already exists" in response.json()["detail"]


async def test_period_detail_404(client: AsyncClient):
    response = await client.get("/api/periods/00000000-0000-0000-0000-000000000000")
    assert response.status_code == 404


async def _start(session_factory, period_id) -> None:
    """Give the month a parsed document: a month with nothing in it can't close."""
    async with session_factory() as session:
        session.add(Document(period_id=period_id, document_type="bank_statement", file_name="bank.csv",
                             parse_status="complete"))
        await session.commit()


async def test_close_period_via_api(client: AsyncClient, session_factory):
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    async with session_factory() as session:
        period = await session.scalar(select(Period))

    # A month with nothing to post or reconcile closes straight away.
    await _start(session_factory, period.period_id)
    response = await client.post(f"/api/periods/{period.period_id}/close/finish")
    assert response.status_code == 200
    assert response.json()["period"]["status"] == "closed"
    assert response.json()["current_step"] == "close"

    again = await client.post(f"/api/periods/{period.period_id}/close/finish")
    assert again.status_code == 400


async def test_closed_period_refuses_edits(client: AsyncClient, session_factory):
    """OpenPeriod guards: every edit route answers 400 on a closed period."""
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    async with session_factory() as session:
        period = await session.scalar(select(Period))
    pid = period.period_id
    await _start(session_factory, pid)
    await client.post(f"/api/periods/{pid}/close/finish")

    any_id = "00000000-0000-0000-0000-000000000000"
    edits = [
        ("post", f"/api/periods/{pid}/classify"),
        ("post", f"/api/periods/{pid}/close/ingest"),
        ("post", f"/api/periods/{pid}/close/post"),
        ("post", f"/api/periods/{pid}/close/balances"),
        ("post", f"/api/periods/{pid}/close/reconcile"),
        ("post", f"/api/periods/{pid}/close/finish"),
        ("post", f"/api/periods/{pid}/transactions/approve-all-staged"),
        ("post", f"/api/periods/{pid}/transactions/clear-all"),
        ("post", f"/api/periods/{pid}/transactions/{any_id}/approve"),
        ("delete", f"/api/periods/{pid}/transactions/{any_id}"),
        ("delete", f"/api/periods/{pid}/journal/entries/{any_id}"),
        ("delete", f"/api/periods/{pid}/documents/{any_id}"),
        ("post", f"/api/periods/{pid}/documents/{any_id}/unpost"),
    ]
    for method, url in edits:
        response = await client.request(method, url)
        assert response.status_code == 400, url
        assert "closed" in response.json()["detail"].lower(), url

    # Reading still works.
    assert (await client.get(f"/api/periods/{pid}/journal")).status_code == 200


async def test_delete_period_removes_stored_files(session_factory, store):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 1)
        await session.commit()
        pid = period.period_id
        other = await period_service.create_period(session, 2026, 2)
        await session.commit()
        keys = []
        for i in range(2):
            key = f"{pid}/doc{i}.csv"
            store.files[key] = b"a,b\n"
            keys.append(key)
            session.add(Document(
                period_id=pid, document_type="manual", file_name=f"doc{i}.csv",
                storage_key=key, parse_status="pending",
            ))
        other_key = f"{other.period_id}/keep.csv"
        store.files[other_key] = b"a,b\n"
        session.add(Document(
            period_id=other.period_id, document_type="manual", file_name="keep.csv",
            storage_key=other_key, parse_status="pending",
        ))
        await session.commit()

        removed = await period_service.delete_period(session, pid)
        await session.commit()

    assert sorted(removed) == sorted(keys)
    assert other_key in store.files


async def test_delete_period_via_api(client: AsyncClient, session_factory):
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    async with session_factory() as session:
        period = await session.scalar(select(Period))
    pid = period.period_id

    response = await client.delete(f"/api/periods/{pid}")
    assert response.status_code == 200
    assert response.json() == {"ok": True}

    async with session_factory() as session:
        remaining = await session.scalar(select(Period))
    assert remaining is None


async def test_reopen_period_via_api(client: AsyncClient, session_factory):
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    async with session_factory() as session:
        period = await session.scalar(select(Period))
    pid = period.period_id
    await _start(session_factory, pid)

    await client.post(f"/api/periods/{pid}/close/finish")

    response = await client.post(f"/api/periods/{pid}/reopen")
    assert response.status_code == 200
    assert response.json()["status"] == "open"


async def test_dashboard_empty_state(client: AsyncClient):
    response = await client.get("/api/dashboard")
    assert response.status_code == 200
    data = response.json()
    assert data["active_period"] is None
    assert data["has_data"] is False


async def test_dashboard_surfaces_current_open_period(client: AsyncClient):
    await client.post("/api/periods", json={"year": 2026, "month": 4})
    response = await client.get("/api/dashboard")
    assert response.status_code == 200
    data = response.json()
    assert data["active_period"] is not None
    assert data["active_period"]["period_start"] == "2026-04-01"
