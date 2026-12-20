import re
import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app.main import app
from app.services import auth as auth_service

client = TestClient(app)

URL = "https://example.supabase.co"
KEY = ec.generate_private_key(ec.SECP256R1())
USER = uuid.uuid4()


class FakeJwks:
    def get_signing_key_from_jwt(self, token: str):
        jwt.get_unverified_header(token)  # raises on garbage, like the real client
        return SimpleNamespace(key=KEY.public_key())


@pytest.fixture(autouse=True)
def supabase(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_service, "get_settings", lambda: SimpleNamespace(supabase_url=URL))
    monkeypatch.setattr(auth_service, "_jwks_client", lambda url: FakeJwks())


def make_token(key=KEY, algorithm="ES256", **changes) -> str:
    claims = {
        "sub": str(USER),
        "aud": "authenticated",
        "iss": f"{URL}/auth/v1",
        "exp": int(time.time()) + 60,
    } | changes
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm)


def test_valid_token_returns_user_id():
    assert auth_service.verify_access_token(make_token()) == USER


@pytest.mark.parametrize(
    "token",
    [
        "garbage",
        make_token(exp=int(time.time()) - 60),
        make_token(exp=None),
        make_token(aud="other"),
        make_token(iss="https://other.supabase.co/auth/v1"),
        make_token(sub="not-a-uuid"),
        make_token(is_anonymous=True),
        make_token(key=ec.generate_private_key(ec.SECP256R1())),
        make_token(key="x" * 32, algorithm="HS256"),
    ],
    ids=[
        "garbage", "expired", "no-exp", "audience", "issuer", "subject", "anonymous", "key", "hs256",
    ],
)
def test_bad_tokens_get_401(token: str):
    with pytest.raises(auth_service.InvalidToken):
        auth_service.verify_access_token(token)
    response = client.get("/api/accounts", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


# Every route in the API schema (the health check is left out of it), with each path
# parameter filled in. Read from the schema because FastAPI keeps included routers nested.
PROTECTED = [
    (method.upper(), re.sub(r"{(\w+)}", lambda m: "1" if m[1].endswith("code") else str(uuid.uuid4()), path))
    for path, operations in app.openapi()["paths"].items()
    for method in operations
]


def test_routes_are_found():
    assert len(PROTECTED) > 20


@pytest.mark.parametrize(("method", "path"), PROTECTED, ids=[f"{m} {p}" for m, p in PROTECTED])
def test_every_route_needs_a_token(method: str, path: str):
    response = client.request(method, path)
    assert response.status_code == 401
    assert response.json() == {"detail": "Please sign in"}


def test_health_needs_no_token():
    assert client.get("/api/health").status_code == 200


def test_unset_supabase_url_fails_closed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth_service, "get_settings", lambda: SimpleNamespace(supabase_url=None))
    headers = {"Authorization": f"Bearer {make_token()}"}
    assert client.get("/api/accounts", headers=headers).status_code == 503
