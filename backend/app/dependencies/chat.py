import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, status

from app.dependencies.db import DbSession
from app.models.chat import ChatSession
from app.services import chat as chat_service


async def existing_chat(session_id: uuid.UUID, db: DbSession) -> ChatSession:
    """Look the `{session_id}` up before a stream starts, so a bad id is a plain 404."""
    session = await chat_service.get_session(db, session_id)
    if session is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat not found")
    return session


# Use in a route as: async def handler(session: ExistingChat): ...
ExistingChat = Annotated[ChatSession, Depends(existing_chat)]
