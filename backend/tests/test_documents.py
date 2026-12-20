"""Tests for the Document resource — service + HTTP routes."""

from io import BytesIO

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from app.models.document import Document
from app.services import period as period_service


@pytest_asyncio.fixture
async def open_period(session_factory):
    async with session_factory() as session:
        period = await period_service.create_period(session, 2026, 4)
    return period


# ── HTTP route tests ─────────────────────────────────────────────────────────


async def test_upload_pdf_success(client: AsyncClient, session_factory, open_period, store):
    files = {"file": ("statement.pdf", BytesIO(b"%PDF-1.4 dummy"), "application/pdf")}
    data = {"document_type": "bank_statement"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 201
    body = response.json()
    assert body["parse_status"] == "pending"
    assert body["file_name"] == "statement.pdf"
    assert body["storage_key"].startswith(str(open_period.period_id))
    assert "file_path" not in body

    async with session_factory() as session:
        doc = await session.scalar(select(Document))
    assert doc is not None
    assert doc.storage_key == body["storage_key"]
    assert store.files[doc.storage_key] == b"%PDF-1.4 dummy"
    assert doc.file_path is None


async def test_upload_without_document_type_defaults_to_unknown(
    client: AsyncClient, session_factory, open_period
):
    """When the client omits document_type, the upload should still succeed
    with document_type='unknown' so the orchestrator can classify it later."""
    files = {"file": ("statement.pdf", BytesIO(b"%PDF-1.4 dummy"), "application/pdf")}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        files=files,
    )
    assert response.status_code == 201
    body = response.json()
    assert body["document_type"] == "unknown"
    assert body["source_account_code"] is None
    assert body["parse_status"] == "pending"


async def test_upload_rejects_oversized_file_without_storing_anything(
    client: AsyncClient, session_factory, open_period, store, monkeypatch
):
    from app.core.config import get_settings

    settings = get_settings()

    monkeypatch.setattr(settings, "max_upload_size_mb", 1)
    oversized = b"%PDF-1.4 " + b"x" * (2 * 1024 * 1024)  # 2 MB > 1 MB limit
    files = {"file": ("big.pdf", BytesIO(oversized), "application/pdf")}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data={"document_type": "bank_statement"},
        files=files,
    )
    assert response.status_code == 400
    assert "maximum upload size" in response.json()["detail"]

    # No DB row and nothing written to the store.
    async with session_factory() as session:
        assert await session.scalar(select(Document)) is None
    assert store.files == {}


async def test_upload_mortgage_statement(client: AsyncClient, session_factory, open_period):
    files = {"file": ("mortgage.pdf", BytesIO(b"%PDF-1.4 dummy"), "application/pdf")}
    data = {"document_type": "mortgage_statement"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 201
    assert response.json()["document_type"] == "mortgage_statement"


async def test_upload_rejects_invalid_extension(
    client: AsyncClient, session_factory, open_period
):
    files = {"file": ("notes.txt", BytesIO(b"hello"), "text/plain")}
    data = {"document_type": "manual"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 400
    assert "Unsupported file extension" in response.json()["detail"]

    async with session_factory() as session:
        count = await session.scalar(select(Document))
    assert count is None


async def test_upload_rejects_invalid_document_type(
    client: AsyncClient, session_factory, open_period
):
    files = {"file": ("statement.pdf", BytesIO(b"%PDF"), "application/pdf")}
    data = {"document_type": "not_a_type"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 400
    assert "Invalid document_type" in response.json()["detail"]


async def test_upload_duplicate_filename_gets_distinct_keys(
    client: AsyncClient, session_factory, open_period, store
):
    data = {"document_type": "manual"}
    for _ in range(2):
        files = {"file": ("file.csv", BytesIO(b"a,b\n1,2\n"), "text/csv")}
        response = await client.post(
            f"/api/v1/periods/{open_period.period_id}/documents",
            data=data,
            files=files,
        )
        assert response.status_code == 201

    async with session_factory() as session:
        result = await session.scalars(select(Document))
        docs = result.all()
    assert len(docs) == 2
    keys = {d.storage_key for d in docs}
    assert len(keys) == 2  # distinct storage keys
    assert set(store.files) == keys


async def test_upload_filename_with_path_traversal_is_contained(
    client: AsyncClient, session_factory, open_period
):
    """A crafted filename must not leak into the storage key, and the stored
    file_name must be reduced to a bare basename."""
    files = {"file": ("../../../evil.pdf", BytesIO(b"%PDF"), "application/pdf")}
    data = {"document_type": "bank_statement"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 201
    assert response.json()["file_name"] == "evil.pdf"

    async with session_factory() as session:
        doc = await session.scalar(select(Document))
    assert doc is not None
    assert ".." not in doc.storage_key
    assert doc.storage_key.startswith(f"{open_period.period_id}/")
    assert doc.storage_key.count("/") == 1


async def test_upload_blocked_when_period_not_open(
    client: AsyncClient, session_factory, open_period
):
    async with session_factory() as session:
        await period_service.update_status(
            session, open_period.period_id, "pending_review"
        )

    files = {"file": ("statement.pdf", BytesIO(b"%PDF"), "application/pdf")}
    data = {"document_type": "bank_statement"}
    response = await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents",
        data=data,
        files=files,
    )
    assert response.status_code == 400
    assert "open period" in response.json()["detail"]


async def test_delete_document(client: AsyncClient, session_factory, open_period, store):
    files = {"file": ("statement.pdf", BytesIO(b"%PDF"), "application/pdf")}
    data = {"document_type": "bank_statement"}
    await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents", data=data, files=files
    )

    async with session_factory() as session:
        doc = await session.scalar(select(Document))
    assert doc is not None
    key = doc.storage_key
    assert key in store.files

    response = await client.delete(
        f"/api/v1/periods/{open_period.period_id}/documents/{doc.document_id}"
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}

    async with session_factory() as session:
        remaining = await session.scalar(select(Document))
    assert remaining is None
    assert key not in store.files


async def test_delete_document_cascades_to_parsed_data(
    client: AsyncClient, session_factory, open_period
):
    """Deleting a parsed (and posted) document must cascade through
    raw_transactions, review_queue entries, and journal_entries/lines."""
    import uuid
    from datetime import date
    from decimal import Decimal

    from app.models.account import Account
    from app.models.journal import JournalEntry, JournalLine
    from app.models.raw_transaction import RawTransaction
    from app.models.review_queue import ReviewQueue

    files = {"file": ("statement.pdf", BytesIO(b"%PDF"), "application/pdf")}
    data = {"document_type": "bank_statement"}
    await client.post(
        f"/api/v1/periods/{open_period.period_id}/documents", data=data, files=files
    )

    async with session_factory() as session:
        doc = await session.scalar(select(Document))
        assert doc is not None
        doc_id = doc.document_id
        period_id = doc.period_id

        session.add_all([
            Account(account_code=1000, account_name="Cash", account_type="Asset",
                    sub_category="Cash", normal_balance="debit"),
            Account(account_code=2000, account_name="Card", account_type="Liability",
                    sub_category="Credit Cards", normal_balance="credit"),
        ])
        await session.flush()  # no ORM relationships, so parents go first
        entry_id = uuid.uuid4()
        session.add(JournalEntry(
            entry_id=entry_id,
            period_id=period_id,
            entry_date=date(2026, 4, 1),
            description="test",
            source_type="statement",
            source_document_id=doc_id,
            created_by="python",
        ))
        await session.flush()
        session.add(JournalLine(
            entry_id=entry_id, account_code=1000,
            debit_amount=Decimal("10"), credit_amount=Decimal("0"),
        ))
        session.add(JournalLine(
            entry_id=entry_id, account_code=2000,
            debit_amount=Decimal("0"), credit_amount=Decimal("10"),
        ))

        raw_id = uuid.uuid4()
        session.add(RawTransaction(
            raw_txn_id=raw_id,
            document_id=doc_id,
            period_id=period_id,
            txn_date=date(2026, 4, 1),
            description="test txn",
            amount=Decimal("10"),
            status="posted",
            journal_entry_id=entry_id,
        ))
        await session.flush()
        session.add(ReviewQueue(
            period_id=period_id,
            raw_txn_id=raw_id,
            review_type="unclassified",
        ))
        await session.commit()

    response = await client.delete(
        f"/api/v1/periods/{period_id}/documents/{doc_id}"
    )
    assert response.status_code == 200

    async with session_factory() as session:
        assert await session.scalar(select(Document)) is None
        assert await session.scalar(select(RawTransaction)) is None
        assert await session.scalar(select(ReviewQueue)) is None
        assert await session.scalar(select(JournalEntry)) is None
        assert await session.scalar(select(JournalLine)) is None
