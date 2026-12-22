"""Changes the assistant proposes: nothing is written until the user approves the card."""

import asyncio
import json
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import AsyncClient
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.models.test import TestModel
from sqlalchemy import select

from app.agents.chat import chat_agent
from app.agents.title import title_agent
from app.models.account import Account
from app.models.term import Term

PET_CARE = {"account_code": 530101, "name": "Pet Care", "account_type": "Expense", "category": "Pets",
            "reason": "Pet costs will repeat every month."}


class Script:
    """A model that gives these replies in order: text, or the arguments of a create_account call.
    `seen` is what reached it, one string per request."""

    def __init__(self) -> None:
        self.replies: list[str | dict | Exception] = []
        self.seen: list[str] = []

    async def stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | dict[int, DeltaToolCall]]:
        self.seen.append(str(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, str):
            yield reply
        else:
            yield "Worth its own line."
            yield {1: DeltaToolCall(name="create_account", json_args=json.dumps(reply),
                                    tool_call_id=f"call-{len(self.seen)}")}


@pytest.fixture
def script():
    s = Script()
    with (
        chat_agent.override(model=FunctionModel(stream_function=s.stream)),
        title_agent.override(model=TestModel(custom_output_text="Pets")),
    ):
        yield s


@pytest_asyncio.fixture
async def url(client: AsyncClient, session_factory) -> str:
    async with session_factory() as db:
        db.add(Account(account_code=520101, account_name="Groceries", account_type="Expense",
                       sub_category="Food", normal_balance="debit"))
        db.add(Term(term="Acme Bank", kind="alias", alias="Bank A", source="user"))
        await db.commit()
    return f"/api/chat/sessions/{(await client.post('/api/chat/sessions')).json()['id']}"


async def post(client: AsyncClient, url: str, **body) -> tuple[str, dict]:
    """The turn's last event: `done` or `error`."""
    response = await client.post(url, json=body)
    assert response.status_code == 200, response.text
    if "decisions" in body:
        assert "event: tool" not in response.text  # it isn't adding anything after a no
    fields = dict(line.split(": ", 1) for line in response.text.strip().split("\n\n")[-1].splitlines())
    return fields["event"], json.loads(fields["data"])


async def propose(client: AsyncClient, url: str, script: Script, args: dict = PET_CARE) -> dict:
    script.replies = [args]
    name, done = await post(client, f"{url}/messages", content="I got a dog")
    assert name == "done"
    [change] = done["assistant"]["changes"]
    assert change["status"] == "pending"
    return change


async def account(session_factory, code: int = 530101) -> Account | None:
    async with session_factory() as db:
        return await db.get(Account, code)


async def statuses(client: AsyncClient, url: str) -> list[str]:
    messages = (await client.get(url)).json()["messages"]
    return [c["status"] for m in messages for c in m["changes"] or []]


async def test_approving_adds_the_account(client, url, script, session_factory):
    change = await propose(client, url, script)
    assert {f["label"]: f["value"] for f in change["fields"]} == {
        "Name": "Pet Care", "Code": "530101", "Type": "Expense", "Category": "Pets",
        "Normal balance": "debit",
    }
    assert change["reason"] == PET_CARE["reason"]
    assert await account(session_factory) is None  # only a card so far

    script.replies = ["Added."]
    name, done = await post(client, f"{url}/decisions", decisions={change["id"]: True})
    assert name == "done" and done["user"] is None and done["assistant"]["content"] == "Added."
    assert done["decided"]["changes"][0]["status"] == "approved"
    added = await account(session_factory)
    assert (added.account_name, added.sub_category, added.normal_balance) == ("Pet Care", "Pets", "debit")
    assert await statuses(client, url) == ["approved"]


async def test_denying_adds_nothing(client, url, script, session_factory):
    change = await propose(client, url, script)
    script.replies = ["Okay."]
    _, done = await post(client, f"{url}/decisions", decisions={change["id"]: False})
    assert done["decided"]["changes"][0]["status"] == "denied"
    assert "The user denied this" in script.seen[-1]
    assert await account(session_factory) is None


async def test_writing_instead_is_a_no(client, url, script, session_factory):
    await propose(client, url, script)
    script.replies = [{**PET_CARE, "name": "Dog"}]
    _, done = await post(client, f"{url}/messages", content="Call it Dog")
    assert done["decided"]["changes"][0]["status"] == "denied"
    assert "wrote the next message instead" in script.seen[-1] and "Call it Dog" in script.seen[-1]
    assert await account(session_factory) is None
    # The new card is its own change, and can be approved.
    script.replies = ["Added."]
    await post(client, f"{url}/decisions", decisions={done["assistant"]["changes"][0]["id"]: True})
    assert (await account(session_factory)).account_name == "Dog"
    assert await statuses(client, url) == ["denied", "approved"]


@pytest.mark.parametrize("pending", [True, False])
async def test_only_the_waiting_change_can_be_approved(client, url, script, session_factory, pending):
    if pending:
        await propose(client, url, script)
    name, data = await post(client, f"{url}/decisions", decisions={"other": True})
    assert name == "error" and "isn't waiting" in data["detail"]
    assert await account(session_factory) is None


async def test_two_clicks_on_approve_run_it_once(client, url, script, session_factory):
    change = await propose(client, url, script)
    script.replies = ["Added.", "Added again."]
    results = await asyncio.gather(
        *(post(client, f"{url}/decisions", decisions={change["id"]: True}) for _ in range(2))
    )
    assert sorted(name for name, _ in results) == ["done", "error"]
    assert script.replies == ["Added again."]


async def test_a_failed_turn_undoes_the_approved_change(client, url, script, session_factory):
    change = await propose(client, url, script)
    script.replies = [RuntimeError("model down")]  # after the account was added
    name, _ = await post(client, f"{url}/decisions", decisions={change["id"]: True})
    assert name == "error"
    assert await account(session_factory) is None
    assert await statuses(client, url) == ["pending"]
    script.replies = ["Added."]  # so it can be tried again
    await post(client, f"{url}/decisions", decisions={change["id"]: True})
    assert await account(session_factory) is not None


async def test_a_code_taken_before_the_approval_is_not_overwritten(client, url, script, session_factory):
    change = await propose(client, url, script)
    async with session_factory() as db:
        db.add(Account(account_code=530101, account_name="Tuition", account_type="Expense",
                       sub_category="Education", normal_balance="debit"))
        await db.commit()
    script.replies = ["That code was just taken."]
    _, done = await post(client, f"{url}/decisions", decisions={change["id"]: True})
    assert done["decided"]["changes"][0]["status"] == "failed"
    assert (await account(session_factory)).account_name == "Tuition"


@pytest.mark.parametrize(
    ("change", "words"),
    [
        ({"account_code": 520101}, "is taken"),
        ({"account_code": 100500}, "isn't a code for Expense"),
        ({"name": "groceries"}, "already in the chart"),
        ({"account_type": "Equity"}, "account_type"),
    ],
)
async def test_what_cannot_be_done_never_becomes_a_card(client, url, script, session_factory, change, words):
    script.replies = [{**PET_CARE, **change}, "Never mind."]
    _, done = await post(client, f"{url}/messages", content="Add it")
    assert done["assistant"]["changes"] is None
    assert words in script.seen[-1]
    async with session_factory() as db:
        assert list(await db.scalars(select(Account.account_code))) == [520101]


async def test_the_card_has_the_real_name_and_the_model_the_alias(client, url, script, session_factory):
    change = await propose(client, url, script, {
        "account_code": 100101, "name": "Savings – Bank A", "account_type": "Asset",
        "category": "Cash & Cash Equivalents", "reason": "Keeps Bank A savings apart.",
    })
    assert change["reason"] == "Keeps Acme Bank savings apart."
    assert change["fields"][0]["value"] == "Savings – Acme Bank"
    script.replies = ["Added."]
    await post(client, f"{url}/decisions", decisions={change["id"]: True})
    assert (await account(session_factory, 100101)).account_name == "Savings – Acme Bank"
    assert not any("Acme" in s for s in script.seen)


async def test_decisions_need_a_signed_in_user(anon_client: AsyncClient):
    response = await anon_client.post(
        "/api/chat/sessions/00000000-0000-0000-0000-000000000000/decisions",
        json={"decisions": {"x": True}},
    )
    assert response.status_code == 401
