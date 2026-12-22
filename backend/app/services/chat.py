"""Chats with the assistant: create, list, read, delete, and stream one turn.

A turn that proposes changes ends with cards waiting for an answer. The next turn answers them:
with the user's decisions, or with a new message, which counts as a no.
"""

import asyncio
import logging
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

from pydantic_ai import (
    AgentRunResult,
    AgentRunResultEvent,
    DeferredToolRequests,
    DeferredToolResults,
    PartDeltaEvent,
    PartStartEvent,
    ToolDenied,
)
from pydantic_ai.conversation import Conversation, ConversationTypeAdapter
from pydantic_ai.messages import (
    FunctionToolCallEvent,
    FunctionToolResultEvent,
    TextPart,
    TextPartDelta,
    ToolReturnPart,
)
from pydantic_ai.usage import UsageLimits
from pydantic_ai_harness import AnnounceCurrentTime
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.agents.chat import chat_agent
from app.agents.deps import ChatDeps
from app.agents.models import CHAT_MODEL, TITLE_MODEL, get_model
from app.agents.title import title_agent
from app.models.chat import ChatMessage, ChatSession
from app.schemas.chat import ProposedChange
from app.services import changes as changes_service
from app.services import mask
from app.services import period as period_service
from app.services import term as term_service
from app.services.chat_errors import AlreadyDecidedError, log_failure

logger = logging.getLogger(__name__)

TITLE_LENGTH = 60
# Stops a runaway tool loop. Loading a skill or calling tools each take a request.
MAX_REQUESTS_PER_TURN = 15


async def create_session(db: AsyncSession) -> ChatSession:
    session = ChatSession()
    db.add(session)
    await db.flush()
    await db.refresh(session)
    return session


async def list_sessions(db: AsyncSession) -> list[ChatSession]:
    """Every chat, most recently used first, without the (large) saved conversations."""
    query = (
        select(ChatSession)
        .options(defer(ChatSession.conversation))
        .order_by(ChatSession.updated_at.desc())
    )
    return list(await db.scalars(query))


async def get_session(db: AsyncSession, session_id: uuid.UUID) -> ChatSession | None:
    return await db.get(ChatSession, session_id)


async def list_messages(db: AsyncSession, session: ChatSession) -> list[ChatMessage]:
    query = (
        select(ChatMessage)
        .where(ChatMessage.session_id == session.id)
        .order_by(ChatMessage.created_at)
    )
    return list(await db.scalars(query))


async def delete_session(db: AsyncSession, session: ChatSession) -> None:
    await db.delete(session)
    await db.flush()


@dataclass(frozen=True)
class TextDelta:
    """A piece of the reply, as the model produces it."""

    text: str


@dataclass(frozen=True)
class ToolCall:
    """The assistant is calling this tool."""

    name: str


@dataclass(frozen=True)
class TurnComplete:
    """The whole turn, flushed and ready to commit."""

    user: ChatMessage | None  # None when the turn is the user's decisions
    assistant: ChatMessage
    decided: ChatMessage | None  # the earlier message whose changes this turn answered
    title: str | None


TurnEvent = TextDelta | ToolCall | TurnComplete


def _answers(
    conversation: Conversation | None, decisions: Mapping[str, bool] | None
) -> DeferredToolResults | None:
    """The answers to the changes the conversation is waiting on, if there are any."""
    waiting = conversation.deferred_tool_requests if conversation else None
    asked = {call.tool_call_id for call in waiting.approvals} if waiting else set()
    if decisions is not None and (not asked or set(decisions) != asked):
        raise AlreadyDecidedError(f"asked about {sorted(asked)}, answered {sorted(decisions)}")
    if waiting is None:
        return None
    if decisions is None:
        denied = ToolDenied("The user didn't approve this. They wrote the next message instead.")
        return waiting.build_results(approvals=dict.fromkeys(asked, denied))
    return waiting.build_results(
        approvals={
            call_id: True if approved else ToolDenied("The user denied this. Nothing was changed.")
            for call_id, approved in decisions.items()
        }
    )


async def _record_outcomes(
    db: AsyncSession, session: ChatSession, outcomes: Mapping[str, str]
) -> ChatMessage | None:
    """Set the statuses on the message that proposed the changes, always the latest one."""
    message = await db.scalar(
        select(ChatMessage)
        .where(ChatMessage.session_id == session.id, ChatMessage.changes.is_not(None))
        .order_by(ChatMessage.created_at.desc())
        .limit(1)
    )
    if message is None or message.changes is None:
        return None
    message.changes = [{**c, "status": outcomes.get(c["id"], c["status"])} for c in message.changes]
    return message


async def stream_turn(
    db: AsyncSession,
    session: ChatSession,
    content: str | None = None,
    decisions: Mapping[str, bool] | None = None,
    timezone: tzinfo = UTC,
    period_id: uuid.UUID | None = None,
) -> AsyncGenerator[TurnEvent]:
    """Run one agent turn: `TextDelta`s and `ToolCall`s as they happen, then one `TurnComplete`.

    The turn is either a message (`content`) or answers to every waiting change (`decisions`).
    `period_id` is the month whose page the user is on. Names with an alias are masked in what
    the model gets, and so in the saved conversation; the reply and the messages have them back.

    The caller commits on `TurnComplete`, so a run that fails or a client that goes away
    mid-stream saves nothing, an approved change included.
    """
    # One turn at a time: a second click on Approve waits here, then finds nothing to approve.
    await db.refresh(session, with_for_update=True)
    # Timestamp in Python: Postgres now() is per transaction, so both rows would tie.
    asked_at = datetime.now(UTC)
    conversation = (
        ConversationTypeAdapter.validate_python(session.conversation)
        if session.conversation is not None
        else None
    )
    answers = _answers(conversation, decisions)
    # A saved conversation carries its usage, so add this turn's allowance to what is used.
    # A fixed limit would end long chats for good.
    requests_used = conversation.usage.requests if conversation else 0
    # A page for a month that has since been deleted is no reason to refuse the question.
    period = await period_service.get_period(db, period_id) if period_id else None
    aliases = await term_service.load_aliases(db)
    prompt = mask.for_llm(content, aliases) if content is not None else None
    restorer = mask.StreamRestorer(aliases)
    # The title only needs the first message, so write it while the reply streams.
    title_task = (
        asyncio.create_task(generate_title(content, aliases))
        if session.title is None and content is not None
        else None
    )
    try:
        result: AgentRunResult[str | DeferredToolRequests] | None = None
        outcomes: dict[str, str] = {}  # what became of each answered change
        # Everything the user sees. `result.output` leaves out text written before a tool call.
        reply: list[str] = []
        spoke = tool_called = False
        async with chat_agent.run_stream_events(
            prompt,
            deps=ChatDeps(db=db, page_month=period.period_start if period else None),
            conversation=conversation,
            deferred_tool_results=answers,
            conversation_id=None if conversation else str(session.id),
            model=get_model(CHAT_MODEL),
            capabilities=[AnnounceCurrentTime(timezone=timezone)],
            usage_limits=UsageLimits(request_limit=requests_used + MAX_REQUESTS_PER_TURN),
        ) as events:
            async for event in events:
                text = ""
                if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                    text = event.part.content
                elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                    text = event.delta.content_delta
                elif isinstance(event, FunctionToolResultEvent):
                    if answers and event.part.tool_call_id in answers.approvals:
                        outcomes[event.part.tool_call_id] = _status(event.part)
                elif isinstance(event, FunctionToolCallEvent):
                    tool_called = True
                    # An answered change comes by again here, a denied one too.
                    if not answers or event.part.tool_call_id not in answers.approvals:
                        yield ToolCall(event.part.tool_name)
                elif isinstance(event, AgentRunResultEvent):
                    result = event.result
                if text:
                    if tool_called and spoke:
                        text = "\n\n" + text  # a new paragraph after the tool ran
                    spoke, tool_called = True, False
                    if text := restorer.feed(text):
                        reply.append(text)
                        yield TextDelta(text)
        if result is None:
            raise RuntimeError("agent run ended without a result")
        if text := restorer.flush():
            reply.append(text)
            yield TextDelta(text)

        proposed: list[ProposedChange] = []
        if isinstance(result.output, DeferredToolRequests):
            for call in result.output.approvals:
                args = result.output.validated_args[call.tool_call_id]
                proposed.append(
                    await changes_service.card(db, call.tool_call_id, call.tool_name, args)
                )
        decided = await _record_outcomes(db, session, outcomes) if outcomes else None
        user = (
            ChatMessage(session_id=session.id, role="user", content=content, created_at=asked_at)
            if content is not None
            else None
        )
        assistant = ChatMessage(
            session_id=session.id,
            role="assistant",
            content="".join(reply),
            changes=[c.model_dump(mode="json") for c in proposed] or None,
            model=CHAT_MODEL,
            created_at=datetime.now(UTC),
        )
        db.add_all([m for m in (user, assistant) if m is not None])
        session.conversation = ConversationTypeAdapter.dump_python(
            result.conversation, mode="json"
        )
        if title_task is not None:
            session.title = await title_task
        title = session.title
        await db.flush()
    finally:
        if title_task is not None and not title_task.done():
            title_task.cancel()

    yield TurnComplete(user=user, assistant=assistant, decided=decided, title=title)


def _status(result: object) -> str:
    if not isinstance(result, ToolReturnPart):
        return "failed"  # sent back to the model to correct
    return {"success": "approved", "denied": "denied"}.get(result.outcome, "failed")


async def generate_title(content: str, aliases: mask.Aliases) -> str:
    """A short title from the model, or the start of the message if that fails."""
    try:
        result = await title_agent.run(
            mask.for_llm(content[:2000], aliases), model=get_model(TITLE_MODEL)
        )
        title = " ".join(mask.restore(result.output, aliases).split()).strip("\"'`*#. ")
        if title:
            return title[:TITLE_LENGTH]
    except Exception as exc:
        log_failure(logger, "title generation failed; using the first message instead", exc)
    return " ".join(content.split())[:TITLE_LENGTH]
