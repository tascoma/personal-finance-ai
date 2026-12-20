import logging
import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.services.auth import AuthUnavailable, InvalidToken, verify_access_token

logger = logging.getLogger(__name__)

bearer = HTTPBearer(auto_error=False)


# A plain `def`: FastAPI runs it in a thread, because fetching signing keys blocks.
def get_current_user_id(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> uuid.UUID:
    """The signed-in user's Supabase id, from the `Authorization: Bearer` header."""
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Please sign in",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if credentials is None:
        raise unauthorized
    try:
        return verify_access_token(credentials.credentials)
    except InvalidToken as exc:
        logger.info("rejected access token: %s", exc)
        raise unauthorized from None
    except AuthUnavailable as exc:
        logger.error("can't verify access tokens: %s", exc)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Sign-in is unavailable right now"
        ) from None


# Use in a route as: async def handler(user_id: CurrentUserId): ...
CurrentUserId = Annotated[uuid.UUID, Depends(get_current_user_id)]
