from fastapi import APIRouter, status

from app.dependencies.auth import CurrentUserId
from app.dependencies.db import DbSession
from app.schemas.device_token import DeviceTokenRead, DeviceTokenRegister
from app.services import device_token as device_token_service

router = APIRouter(prefix="/device-tokens", tags=["device-tokens"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def register_device_token(
    db: DbSession, body: DeviceTokenRegister, user_id: CurrentUserId
) -> DeviceTokenRead:
    """Register or refresh an APNs token for the calling user."""
    token = await device_token_service.register_device_token(db, body, user_id)
    await db.commit()
    return DeviceTokenRead.model_validate(token)


@router.delete("/{apns_token}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device_token(db: DbSession, apns_token: str, user_id: CurrentUserId) -> None:
    """Drop a token (called by the iOS app on sign-out). Idempotent."""
    await device_token_service.delete_device_token(db, apns_token, user_id)
    await db.commit()
