"""Device token service — APNs token registration."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.device_token import DeviceToken
from app.schemas.device_token import DeviceTokenRegister


async def register_device_token(
    db: AsyncSession, body: DeviceTokenRegister, user_id: uuid.UUID
) -> DeviceToken:
    """Register or refresh an APNs token for the calling user.

    The same physical device can re-register the same token (after app upgrade
    or relaunch); we upsert and re-bind to the current user if needed, and
    bump `last_seen_at`.
    """
    now = datetime.now(UTC)
    existing = (
        await db.execute(select(DeviceToken).where(DeviceToken.apns_token == body.apns_token))
    ).scalar_one_or_none()
    if existing is not None:
        existing.user_id = user_id
        existing.bundle_id = body.bundle_id
        existing.last_seen_at = now
        await db.commit()
        await db.refresh(existing)
        return existing

    token = DeviceToken(user_id=user_id, apns_token=body.apns_token, bundle_id=body.bundle_id)
    db.add(token)
    await db.commit()
    await db.refresh(token)
    return token


async def delete_device_token(db: AsyncSession, apns_token: str, user_id: uuid.UUID) -> None:
    """Drop a token (called by the iOS app on sign-out). Idempotent: succeeds
    silently if the token isn't on file or belongs to another user."""
    await db.execute(
        delete(DeviceToken).where(
            DeviceToken.apns_token == apns_token, DeviceToken.user_id == user_id
        )
    )
    await db.commit()
