import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from datetime import UTC

from fastapi import APIRouter, Depends, status
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.dependencies.auth import get_current_user_id
from app.dependencies.chat import ExistingChat
from app.dependencies.db import DbSession
from app.schemas.chat import (
    ChatDecisions,
    ChatMessageCreate,
    ChatMessageRead,
    ChatSessionDetail,
    ChatSessionRead,
    ChatStreamDelta,
    ChatStreamDone,
    ChatStreamError,
    ChatStreamTool,
)
from app.services import chat as chat_service
from app.services.chat_errors import log_failure

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/chat/sessions", tags=["chat"], dependencies=[Depends(get_current_user_id)]
)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_session(db: DbSession) -> ChatSessionRead:
    session = await chat_service.create_session(db)
    await db.commit()
    return ChatSessionRead.model_validate(session)


@router.get("")
async def list_sessions(db: DbSession) -> list[ChatSessionRead]:
    return [ChatSessionRead.model_validate(s) for s in await chat_service.list_sessions(db)]


@router.get("/{session_id}")
async def get_session(db: DbSession, session: ExistingChat) -> ChatSessionDetail:
    messages = await chat_service.list_messages(db, session)
    return ChatSessionDetail(
        session=ChatSessionRead.model_validate(session),
        messages=[ChatMessageRead.model_validate(m) for m in messages],
    )


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(db: DbSession, session: ExistingChat) -> None:
    await chat_service.delete_session(db, session)
    await db.commit()


@router.post("/{session_id}/messages", response_class=EventSourceResponse)
async def send_message(
    db: DbSession, session: ExistingChat, body: ChatMessageCreate
) -> AsyncIterator[ServerSentEvent]:
    """Stream one turn as Server-Sent Events: `delta` and `tool` as they
    happen, then `done`, or `error`. If changes are waiting, writing instead denies them."""
    turn = chat_service.stream_turn(
        db, session, content=body.content, timezone=body.timezone or UTC, period_id=body.period_id
    )
    async for event in _events(db, session.id, turn):
        yield event


@router.post("/{session_id}/decisions", response_class=EventSourceResponse)
async def decide_changes(
    db: DbSession, session: ExistingChat, body: ChatDecisions
) -> AsyncIterator[ServerSentEvent]:
    """Approve or deny the changes that are waiting, and stream the assistant's next turn, with
    the same events as a message. An approved change is saved with the turn, or not at all."""
    turn = chat_service.stream_turn(
        db,
        session,
        decisions=body.decisions,
        timezone=body.timezone or UTC,
        period_id=body.period_id,
    )
    async for event in _events(db, session.id, turn):
        yield event


async def _events(
    db: DbSession,
    session_id: uuid.UUID,  # not the session: a failed commit can leave it unreadable
    turn: AsyncGenerator[chat_service.TurnEvent],
) -> AsyncIterator[ServerSentEvent]:
    try:
        async with aclosing(turn) as stream:
            async for item in stream:
                if isinstance(item, chat_service.TextDelta):
                    yield ServerSentEvent(event="delta", data=ChatStreamDelta(text=item.text))
                elif isinstance(item, chat_service.ToolCall):
                    yield ServerSentEvent(event="tool", data=ChatStreamTool(tool=item.name))
                else:
                    await db.commit()
                    done = ChatStreamDone(
                        user=ChatMessageRead.model_validate(item.user) if item.user else None,
                        assistant=ChatMessageRead.model_validate(item.assistant),
                        decided=ChatMessageRead.model_validate(item.decided)
                        if item.decided
                        else None,
                        title=item.title,
                    )
                    yield ServerSentEvent(event="done", data=done)
    except Exception as exc:
        failure = log_failure(logger, f"chat turn failed for session {session_id}", exc)
        await db.rollback()
        yield ServerSentEvent(event="error", data=ChatStreamError(detail=failure.detail))
