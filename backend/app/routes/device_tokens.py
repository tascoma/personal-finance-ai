from datetime import UTC, datetime

from fastapi import APIRouter, status
from sqlalchemy import delete, select

from app.dependencies.auth import CurrentUserId
from app.dependencies.db import DbSession
from app.models.device_token import DeviceToken
from app.schemas.device_token import DeviceTokenRead, DeviceTokenRegister

router = APIRouter(prefix="/device-tokens", tags=["device-tokens"])


@router.post("", response_model=DeviceTokenRead, status_code=status.HTTP_201_CREATED)
async def register_device_token(
    db: DbSession, body: DeviceTokenRegister, user_id: CurrentUserId
) -> DeviceTokenRead:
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
        return DeviceTokenRead.model_validate(existing)

    token = DeviceToken(user_id=user_id, apns_token=body.apns_token, bundle_id=body.bundle_id)
    db.add(token)
    await db.commit()
    await db.refresh(token)
    return DeviceTokenRead.model_validate(token)


@router.delete("/{apns_token}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device_token(db: DbSession, apns_token: str, user_id: CurrentUserId) -> None:
    """Drop a token (called by the iOS app on sign-out). Idempotent: succeeds
    silently if the token isn't on file or belongs to another user."""
    await db.execute(
        delete(DeviceToken).where(
            DeviceToken.apns_token == apns_token, DeviceToken.user_id == user_id
        )
    )
    await db.commit()
