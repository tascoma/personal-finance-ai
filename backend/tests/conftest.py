"""Shared test scaffolding.

Tests run on Postgres, like prod: the `finance_test` database by default, or
TEST_DATABASE_URL. The schema is created once per run, and every table is
emptied after each test. Without a reachable Postgres the database tests are
skipped.

Every route test needs the same three things: a session factory on that
database, an `AsyncClient` bound to the app, and the two dependency overrides
that supply a session and a signed-in user id. Modules that need seeded reference
data override `session_factory` locally, built on the `db_engine` fixture.
"""

import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any

# Tests never call a real model or send traces, whatever backend/.env holds.
# Environment variables win over the .env file.
os.environ["PYDANTIC_AI_GATEWAY_API_KEY"] = ""
os.environ["LOGFIRE_TOKEN"] = ""

# The app's own engine (used outside requests, e.g. by APNs tasks) must never
# reach the development database either.
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://localhost:5432/finance_test")
os.environ["DATABASE_URL"] = TEST_DB_URL

import asyncio  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402 — must follow the env defaults above
from httpx import ASGITransport, AsyncClient  # noqa: E402
from pydantic_ai import models as pydantic_ai_models  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool  # noqa: E402

import app.models  # noqa: E402,F401 — registers every table on Base.metadata
from app.databases.session import async_database_url  # noqa: E402
from app.dependencies.auth import get_current_user_id  # noqa: E402
from app.dependencies.db import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.base import Base  # noqa: E402
from app.services import (  # noqa: E402
    chat,
    classify,
    parse,
    reconciliation,
    statement_mapper,
    storage,
)
from app.workflows import close  # noqa: E402

SessionFactory = async_sessionmaker[AsyncSession]

# A test that forgets to replace the model fails instead of calling a real one.
pydantic_ai_models.ALLOW_MODEL_REQUESTS = False


class FakeStore:
    """The documents bucket, in memory. `files` maps storage key to bytes."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def write(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.files[key] = data

    async def read(self, key: str) -> bytes:
        try:
            return self.files[key]
        except KeyError:
            raise FileNotFoundError(key) from None

    async def remove(self, key: str) -> None:
        self.files.pop(key, None)


@pytest.fixture(autouse=True)
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    """Never touch the real bucket in tests. Put a document's file in with
    `store.files[key] = data` and set the document's `storage_key` to `key`."""
    fake = FakeStore()
    monkeypatch.setattr(storage, "get_store", lambda: fake)
    return fake


# The modules that run an agent. Each calls `get_model(<AGENT>_MODEL)` before `agent.run`.
AGENT_SERVICES = (chat, classify, close, parse, reconciliation, statement_mapper)


@pytest.fixture(autouse=True)
def offline_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests have no gateway key, so services get a `TestModel` and never reach a provider.
    Script a reply with `stub_agent` or `agent.override(model=FunctionModel(...))`."""
    for service in AGENT_SERVICES:
        monkeypatch.setattr(service, "get_model", lambda _name: TestModel())


TEST_USER_ID = uuid.uuid4()


def make_test_user() -> uuid.UUID:
    """The signed-in user's id, for `get_current_user_id` overrides."""
    return TEST_USER_ID


def _make_engine() -> AsyncEngine:
    # NullPool: each test runs in its own event loop, so connections can't be reused.
    return create_async_engine(async_database_url(TEST_DB_URL), poolclass=NullPool)


@pytest.fixture(scope="session")
def _schema() -> None:
    """Create every table once per run, from the models (migrations are checked in CI)."""

    async def create() -> None:
        eng = _make_engine()
        try:
            async with eng.begin() as conn:
                # Start from an empty schema: `drop_all` only knows today's models, so a
                # table whose model was deleted would survive it and block the drops.
                await conn.execute(text("DROP SCHEMA public CASCADE"))
                await conn.execute(text("CREATE SCHEMA public"))
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await eng.dispose()

    try:
        asyncio.run(create())
    except OSError as exc:  # Postgres isn't running locally
        pytest.skip(f"Postgres not reachable: {exc}")


@pytest_asyncio.fixture
async def db_engine(_schema: None) -> AsyncIterator[AsyncEngine]:
    """An engine on the test database. Every table is emptied after the test."""
    eng = _make_engine()
    yield eng
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with eng.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(db_engine: AsyncEngine) -> AsyncIterator[SessionFactory]:
    """Sessions on the test database, with no data.

    Override this in a module that needs seeded reference data (see
    test_statements.py and test_ledger.py, which seed a chart of accounts).
    """
    yield async_sessionmaker(db_engine, expire_on_commit=False)


def _override_db(session_factory: SessionFactory) -> Callable[[], AsyncIterator[AsyncSession]]:
    async def _dep() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    return _dep


@pytest_asyncio.fixture
async def client(session_factory: SessionFactory) -> AsyncIterator[AsyncClient]:
    """Authenticated client. `get_current_user_id` returns `TEST_USER_ID`."""
    app.dependency_overrides[get_db] = _override_db(session_factory)
    app.dependency_overrides[get_current_user_id] = make_test_user
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", follow_redirects=True
    ) as c:
        yield c
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def anon_client(session_factory: SessionFactory) -> AsyncIterator[AsyncClient]:
    """Client with the session override only, so real auth still applies.

    Used by tests that check requests without a valid token are refused.
    """
    app.dependency_overrides[get_db] = _override_db(session_factory)
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", follow_redirects=True
    ) as c:
        yield c
    app.dependency_overrides.clear()


def stub_agent(
    monkeypatch: pytest.MonkeyPatch, agent: Any, fake: Callable[[Any], Awaitable[Any]]
) -> None:
    """Replace `agent.run` for one test. `fake(prompt)` returns the run's output, or raises.

    Services call `agent.run(prompt, model=..., deps=...)` and read `.output`; a mock such as
    `AsyncMock(return_value=output)` keeps its call records, so tests can check the prompt.
    """

    async def run(prompt: Any, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(output=await fake(prompt))

    monkeypatch.setattr(agent, "run", run)
