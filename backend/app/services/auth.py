"""Verify Supabase Auth access tokens."""

import uuid
from functools import lru_cache

import jwt
from jwt import PyJWKClient

from app.core.config import get_settings

# Asymmetric only. Supabase's legacy shared-secret (HS256) tokens are rejected.
ALGORITHMS = ["ES256", "RS256"]
AUDIENCE = "authenticated"


class InvalidToken(Exception):
    """The token is missing a claim, expired, forged, or from another project."""


class AuthUnavailable(Exception):
    """Tokens can't be checked: SUPABASE_URL isn't set or its keys can't be fetched."""


@lru_cache
def _jwks_client(url: str) -> PyJWKClient:
    # Caches the keys, so Supabase isn't called on every request.
    return PyJWKClient(url, timeout=10)


def verify_access_token(token: str) -> uuid.UUID:
    """Return the id of the user the token belongs to. Blocks while fetching signing keys."""
    supabase_url = get_settings().supabase_url
    if not supabase_url:
        raise AuthUnavailable("SUPABASE_URL is not set")
    issuer = f"{supabase_url.rstrip('/')}/auth/v1"

    try:
        key = _jwks_client(f"{issuer}/.well-known/jwks.json").get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=ALGORITHMS,
            audience=AUDIENCE,
            issuer=issuer,
            options={"require": ["exp", "aud", "iss", "sub"]},
        )
        if claims.get("is_anonymous"):
            raise InvalidToken("anonymous users are not allowed")
        return uuid.UUID(claims["sub"])
    except jwt.PyJWKClientConnectionError as exc:
        raise AuthUnavailable(str(exc)) from exc
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidToken(str(exc)) from exc
