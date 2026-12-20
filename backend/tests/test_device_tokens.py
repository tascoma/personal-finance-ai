"""Tests for /device-tokens routes and apns.notify_user no-op behavior."""

import uuid

from httpx import AsyncClient
from sqlalchemy import select

from app.models.device_token import DeviceToken
from app.services import apns as apns_service


async def test_register_device_token_creates_row(client: AsyncClient, session_factory):
    payload = {
        "apns_token": "a" * 64,
        "bundle_id": "com.tascoma.personalfinanceai",
    }
    resp = await client.post("/api/device-tokens", json=payload)
    assert resp.status_code == 201
    data = resp.json()
    assert data["bundle_id"] == payload["bundle_id"]
    assert "id" in data and "created_at" in data and "last_seen_at" in data

    async with session_factory() as session:
        rows = (await session.execute(select(DeviceToken))).scalars().all()
    assert len(rows) == 1
    assert rows[0].apns_token == payload["apns_token"]


async def test_register_device_token_upserts_existing(client: AsyncClient, session_factory):
    token = "b" * 64
    await client.post(
        "/api/device-tokens",
        json={"apns_token": token, "bundle_id": "com.tascoma.personalfinanceai"},
    )
    # Re-registering with a new bundle id (e.g. after a TestFlight install)
    # should reuse the row, not create a duplicate.
    await client.post(
        "/api/device-tokens",
        json={"apns_token": token, "bundle_id": "com.tascoma.personalfinanceai.beta"},
    )
    async with session_factory() as session:
        rows = (await session.execute(select(DeviceToken))).scalars().all()
    assert len(rows) == 1
    assert rows[0].bundle_id == "com.tascoma.personalfinanceai.beta"


async def test_register_device_token_requires_auth(anon_client: AsyncClient):
    resp = await anon_client.post(
        "/api/device-tokens",
        json={"apns_token": "z" * 64, "bundle_id": "com.tascoma.personalfinanceai"},
    )
    assert resp.status_code == 401


async def test_delete_device_token(client: AsyncClient, session_factory):
    token = "c" * 64
    await client.post(
        "/api/device-tokens",
        json={"apns_token": token, "bundle_id": "com.tascoma.personalfinanceai"},
    )
    resp = await client.delete(f"/api/device-tokens/{token}")
    assert resp.status_code == 204

    async with session_factory() as session:
        rows = (await session.execute(select(DeviceToken))).scalars().all()
    assert rows == []


async def test_delete_unknown_token_is_idempotent(client: AsyncClient):
    resp = await client.delete("/api/device-tokens/" + "d" * 64)
    assert resp.status_code == 204


async def test_apns_noop_without_credentials(session_factory):
    """notify_user() returns 0 and writes nothing when APNs creds are unset."""
    async with session_factory() as session:
        result = await apns_service.notify_user(
            session,
            uuid.uuid4(),
            title="Test",
            body="Body",
        )
    assert result == 0
