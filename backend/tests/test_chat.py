"""The assistant's chats: the /chat/sessions routes, streaming, and saved history."""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelServerError,
    UsageLimitExceeded,
)
from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy import func, select

from app.agents.chat import chat_agent
from app.agents.models import CHAT_MODEL, ModelConfigError
from app.agents.title import title_agent
from app.models.chat import ChatMessage, ChatSession
from app.models.term import Term
from app.services import chat as chat_service
from app.services import period as period_service
from app.services.chat_errors import UNAVAILABLE, UNEXPECTED, classify

REPLY = "Hello from the assistant"


@pytest.fixture(autouse=True)
def scripted():
    with (
        chat_agent.override(model=TestModel(call_tools=[], custom_output_text=REPLY)),
        title_agent.override(model=TestModel(custom_output_text='"Friendly Greeting."')),
    ):
        yield


@pytest_asyncio.fixture
async def url(client: AsyncClient) -> str:
    response = await client.post("/api/chat/sessions")
    assert response.status_code == 201
    return f"/api/chat/sessions/{response.json()['id']}"


async def send(client: AsyncClient, url: str, content: str) -> list[tuple[str, dict]]:
    response = await client.post(f"{url}/messages", json={"content": content})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = []
    for block in response.text.strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if not line.startswith(":"))
        if "event" in fields:
            events.append((fields["event"], json.loads(fields["data"])))
    return events


async def test_a_turn_streams_then_is_saved(client: AsyncClient, url: str, session_factory):
    events = await send(client, url, "Hi there")
    assert [name for name, _ in events[:-1]] == ["delta"] * (len(events) - 1)
    assert "".join(data["text"] for _, data in events[:-1]) == REPLY

    name, done = events[-1]
    assert name == "done"
    assert (done["user"]["content"], done["assistant"]["content"]) == ("Hi there", REPLY)
    assert done["title"] == "Friendly Greeting"  # quotes and the trailing dot stripped

    detail = (await client.get(url)).json()
    assert detail["session"]["title"] == "Friendly Greeting"
    assert detail["messages"] == [done["user"], done["assistant"]]
    async with session_factory() as db:
        models = {m.role: m.model for m in await db.scalars(select(ChatMessage))}
    assert models == {"user": None, "assistant": CHAT_MODEL}


async def test_the_next_turn_sees_the_saved_history(client: AsyncClient, url: str):
    seen: list[list[str]] = []

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        seen.append(
            [
                p.content
                for m in messages
                if isinstance(m, ModelRequest)
                for p in m.parts
                if isinstance(p, UserPromptPart)
            ]
        )
        yield "ok"

    with chat_agent.override(model=FunctionModel(stream_function=stream)):
        await send(client, url, "Remember 42")
        await send(client, url, "What number?")
    assert seen == [["Remember 42"], ["Remember 42", "What number?"]]

    messages = (await client.get(url)).json()["messages"]
    assert [(m["role"], m["content"]) for m in messages] == [
        ("user", "Remember 42"),
        ("assistant", "ok"),
        ("user", "What number?"),
        ("assistant", "ok"),
    ]


def look_up() -> str:
    return "found"


async def test_text_before_a_tool_call_is_saved_too(client: AsyncClient, url: str):
    async def stream(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        if len(messages) == 1:
            yield "Let me check."
            yield {1: DeltaToolCall(name="look_up", json_args="{}", tool_call_id="1")}
        else:
            yield "Done."

    with chat_agent.override(model=FunctionModel(stream_function=stream), tools=[look_up]):
        events = await send(client, url, "Check")
    assert ("tool", {"tool": "look_up"}) in events
    assert events[-1][1]["assistant"]["content"] == "Let me check.\n\nDone."


async def test_names_with_an_alias_never_reach_the_model(client: AsyncClient, url: str, session_factory):
    async with session_factory() as db:
        db.add(Term(term="Acme Bank", kind="alias", alias="Bank A", source="user"))
        await db.commit()
    seen: list[str] = []

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        seen.append(str(messages))
        for piece in ("Your Ba", "nk", " A", " balance, at Bank", " A"):
            yield piece

    title = TestModel(custom_output_text="Bank A Balance")
    with (
        chat_agent.override(model=FunctionModel(stream_function=stream)),
        title_agent.override(model=title),
    ):
        events = await send(client, url, "How much is in Acme Bank?")
        await send(client, url, "Sure?")
    text = "".join(data["text"] for name, data in events if name == "delta")
    done = events[-1][1]
    assert text == done["assistant"]["content"] == "Your Acme Bank balance, at Acme Bank"
    assert done["user"]["content"] == "How much is in Acme Bank?"
    assert done["title"] == "Acme Bank Balance"
    assert "Bank A" in seen[0]
    assert not any("Acme" in s for s in seen)  # nor in the saved history the next turn sends


async def test_the_page_says_what_this_month_means(client: AsyncClient, url: str, session_factory):
    async with session_factory() as db:
        period = await period_service.create_period(db, 2026, 10)
        await db.commit()
    seen: list[str] = []

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        seen.append(info.instructions or "")
        yield "ok"

    with chat_agent.override(model=FunctionModel(stream_function=stream)):
        for period_id in (str(period.period_id), None, str(uuid.uuid4())):
            response = await client.post(
                f"{url}/messages", json={"content": "Hi", "period_id": period_id}
            )
            assert "event: done" in response.text  # a deleted month's id is ignored
    assert ["October 2026 (2026-10)" in s for s in seen] == [True, False, False]


async def test_the_request_cap_is_per_turn(client: AsyncClient, url: str, monkeypatch):
    monkeypatch.setattr(chat_service, "MAX_REQUESTS_PER_TURN", 1)
    # Each turn takes one request, so a cap on the whole chat would stop the second.
    assert (await send(client, url, "One"))[-1][0] == "done"
    assert (await send(client, url, "Two"))[-1][0] == "done"

    async def loop(
        messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[dict[int, DeltaToolCall]]:
        yield {0: DeltaToolCall(name="look_up", json_args="{}", tool_call_id=str(len(messages)))}

    with chat_agent.override(model=FunctionModel(stream_function=loop), tools=[look_up]):
        name, data = (await send(client, url, "Three"))[-1]
    assert name == "error" and "too many steps" in data["detail"]


async def test_the_title_is_written_once(client: AsyncClient, url: str):
    await send(client, url, "First")
    with title_agent.override(model=TestModel(custom_output_text="Other Title")):
        assert (await send(client, url, "Second"))[-1][1]["title"] == "Friendly Greeting"


def failing(exc: Exception) -> Model:
    """A model whose every request fails, after a first piece of text when streaming."""

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        yield "Let me"
        raise exc

    def reply(messages: list[ModelMessage], info: AgentInfo):
        raise exc

    return FunctionModel(reply, stream_function=stream)


async def test_the_title_falls_back_to_the_message(client: AsyncClient, url: str):
    with title_agent.override(model=failing(RuntimeError("no title"))):
        events = await send(client, url, "  What did I   spend? ")
    assert events[-1][1]["title"] == "What did I spend?"


async def test_chats_are_listed_by_last_use(client: AsyncClient):
    ids = [(await client.post("/api/chat/sessions")).json()["id"] for _ in range(2)]
    await send(client, f"/api/chat/sessions/{ids[0]}", "Hi")
    assert [s["id"] for s in (await client.get("/api/chat/sessions")).json()] == ids


async def test_deleting_a_chat_deletes_its_messages(client: AsyncClient, url: str, session_factory):
    await send(client, url, "Hi")
    assert (await client.delete(url)).status_code == 204
    assert (await client.get(url)).status_code == 404
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(ChatMessage)) == 0


async def test_an_unknown_chat_is_a_404(client: AsyncClient):
    missing = f"/api/chat/sessions/{uuid.uuid4()}"
    assert (await client.get(missing)).status_code == 404
    assert (await client.delete(missing)).status_code == 404
    response = await client.post(f"{missing}/messages", json={"content": "Hi"})
    assert response.status_code == 404


async def test_an_empty_message_is_refused(client: AsyncClient, url: str):
    assert (await client.post(f"{url}/messages", json={"content": ""})).status_code == 422


async def test_today_is_the_users_date(client: AsyncClient, url: str):
    seen: list[str] = []

    async def stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        seen.append(info.instructions or "")
        yield "ok"

    # These two zones are 25 hours apart, so they never share a date.
    zones = ("Pacific/Kiritimati", "Pacific/Pago_Pago")
    with chat_agent.override(model=FunctionModel(stream_function=stream)):
        for zone in zones:
            chat = (await client.post("/api/chat/sessions")).json()["id"]
            response = await client.post(
                f"/api/chat/sessions/{chat}/messages", json={"content": "Hi", "timezone": zone}
            )
            assert "event: done" in response.text
    for zone, instructions in zip(zones, seen, strict=True):
        assert f"{datetime.now(ZoneInfo(zone)).date().isoformat()} ({zone})" in instructions


async def test_an_unknown_time_zone_is_refused(client: AsyncClient, url: str):
    body = {"content": "Hi", "timezone": "Mars/Olympus"}
    assert (await client.post(f"{url}/messages", json=body)).status_code == 422


async def test_chats_need_a_signed_in_user(anon_client: AsyncClient):
    missing = f"/api/chat/sessions/{uuid.uuid4()}"
    for response in (
        await anon_client.get("/api/chat/sessions"),
        await anon_client.post("/api/chat/sessions"),
        await anon_client.get(missing),
        await anon_client.delete(missing),
        await anon_client.post(f"{missing}/messages", json={"content": "Hi"}),
    ):
        assert response.status_code == 401


# --- Failed runs ---


def http_error(category: type[ModelAPIError], status: int, body: dict | None = None) -> Exception:
    return ModelHTTPError.for_category(category, status_code=status, model_name="m", body=body)


NO_CREDITS = http_error(ModelQuotaExceededError, 402, {"detail": "No Gateway credits left"})


@pytest.mark.parametrize(
    ("exc", "words"),
    [
        (NO_CREDITS, "isn't available"),
        (http_error(ModelAuthenticationError, 401), "isn't available"),
        (http_error(ModelNotFoundError, 404), "isn't available"),
        (ModelConfigError("no key"), "isn't available"),
        (http_error(ModelRateLimitError, 429), "wait a minute"),
        (http_error(ModelServerError, 500), "having problems"),
        (http_error(ModelContextWindowExceededError, 400), "start a new chat"),
        (ModelConnectionError("m", "refused"), "didn't respond"),
        (ContentFilterError("blocked"), "rewording"),
        (UsageLimitExceeded("too many requests"), "simpler"),
        (RuntimeError("a bug"), "couldn't reply"),
    ],
)
def test_failures_have_a_useful_message(exc: Exception, words: str):
    assert words in classify(exc).detail


@pytest.mark.parametrize(
    ("exc", "failure", "has_traceback"),
    [(NO_CREDITS, UNAVAILABLE, False), (ZeroDivisionError("a bug"), UNEXPECTED, True)],
)
async def test_a_failed_turn_saves_nothing(
    client: AsyncClient, url: str, session_factory, caplog, exc, failure, has_traceback
):
    with (
        chat_agent.override(model=failing(exc)),
        caplog.at_level(logging.WARNING, logger="app"),
    ):
        events = await send(client, url, "Hi")
    assert events[-1] == ("error", {"detail": failure.detail})

    detail = (await client.get(url)).json()
    assert detail["messages"] == [] and detail["session"]["title"] is None
    async with session_factory() as db:
        assert await db.scalar(select(ChatSession.conversation)) is None

    record = next(r for r in caplog.records if "chat turn failed" in r.message)
    assert bool(record.exc_info) == has_traceback
