import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class ChatMessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=20_000)
    # The user's time zone, e.g. "Europe/Amsterdam", so "today" and "last month" are theirs.
    # The server's clock is UTC, which is a day off for part of every day.
    timezone: ZoneInfo | None = None
    # The month whose page the user is on, so "this month" means that one.
    period_id: uuid.UUID | None = None


class ChatDecisions(BaseModel):
    """The user's answer to every change that is waiting: its id, and whether they approve."""

    decisions: dict[str, StrictBool] = Field(min_length=1)
    timezone: ZoneInfo | None = None
    period_id: uuid.UUID | None = None


class ChangeField(BaseModel):
    label: str
    value: str


class ProposedChange(BaseModel):
    """A change the assistant wants to make, shown as a card with Approve and Deny."""

    id: str  # the tool call's id
    title: str
    reason: str | None = None  # why, in the assistant's words; the fields are what gets written
    fields: list[ChangeField]
    # failed: approved, but it could no longer be done, so nothing was written.
    status: Literal["pending", "approved", "denied", "failed"]


class ChatMessageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: Literal["user", "assistant"]
    content: str
    changes: list[ProposedChange] | None
    created_at: datetime


class ChatSessionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str | None
    created_at: datetime
    updated_at: datetime


class ChatSessionDetail(BaseModel):
    session: ChatSessionRead
    messages: list[ChatMessageRead]


class ChatStreamDelta(BaseModel):
    """SSE `delta` event: the next piece of the reply."""

    text: str


class ChatStreamTool(BaseModel):
    """SSE `tool` event: the assistant is looking something up with this tool."""

    tool: str


class ChatStreamDone(BaseModel):
    """SSE `done` event: the saved turn, and the chat's title (written on the first turn)."""

    user: ChatMessageRead | None  # None when the turn answers a proposed change
    # The earlier message whose changes this turn decided, with their new statuses.
    decided: ChatMessageRead | None
    assistant: ChatMessageRead
    title: str | None


class ChatStreamError(BaseModel):
    """SSE `error` event: the turn failed and nothing was saved."""

    detail: str
