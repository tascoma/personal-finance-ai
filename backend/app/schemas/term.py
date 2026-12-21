import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.models.term import Term
from app.services.scrub import last4


class TermCreate(BaseModel):
    term: str


class AliasCreate(BaseModel):
    name: str
    alias: str


class TermRead(BaseModel):
    id: uuid.UUID
    kind: Literal["name", "number", "alias"]
    # Numbers are shown masked ("••1234"): the full value never leaves the server.
    display: str
    # What models see instead of the name; only for aliases.
    alias: str | None = None
    source: Literal["user", "detected"]
    created_at: datetime

    @classmethod
    def from_term(cls, term: Term) -> "TermRead":
        return cls(
            id=term.id,
            kind=term.kind,
            display=last4(term.term) if term.kind == "number" else term.term,
            alias=term.alias,
            source=term.source,
            created_at=term.created_at,
        )
