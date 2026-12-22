"""What to tell the user, and what to log, when a chat's agent run fails."""

import logging
from dataclasses import dataclass

from pydantic_ai.exceptions import (
    ContentFilterError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelContextWindowExceededError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelServerError,
    ModelUnavailableError,
    UsageLimitExceeded,
)

from app.agents.models import ModelConfigError


class AlreadyDecidedError(Exception):
    """The decisions don't match the changes that are waiting, e.g. another tab answered first."""


@dataclass(frozen=True)
class ChatFailure:
    detail: str
    log_level: int = logging.WARNING  # ERROR means someone has to fix it


UNAVAILABLE = ChatFailure(
    "The assistant isn't available right now. Please try again later.", logging.ERROR
)
UNEXPECTED = ChatFailure("The assistant couldn't reply. Please try again.", logging.ERROR)

# The first match wins.
_FAILURES: list[tuple[tuple[type[Exception], ...], ChatFailure]] = [
    # No credits, a missing or rejected key, or a wrong model name. Trying again won't help.
    (
        (ModelQuotaExceededError, ModelAuthenticationError, ModelConfigError, ModelNotFoundError),
        UNAVAILABLE,
    ),
    (
        (AlreadyDecidedError,),
        ChatFailure("That change isn't waiting for an answer. Open the chat again to see it."),
    ),
    (
        (ModelRateLimitError,),
        ChatFailure("The assistant is busy. Please wait a minute and try again."),
    ),
    (
        (ModelConnectionError, ModelRequestTimeout),
        ChatFailure("The model didn't respond. Please try again."),
    ),
    (
        (ModelUnavailableError, ModelServerError),
        ChatFailure("The model is having problems. Please try again in a few minutes."),
    ),
    (
        (ModelContextWindowExceededError,),
        ChatFailure("This chat is too long for the model. Please start a new chat."),
    ),
    (
        (ContentFilterError,),
        ChatFailure("The model declined to answer. Please try rewording your message."),
    ),
    (
        (UsageLimitExceeded,),
        ChatFailure("That took too many steps. Please try a simpler request."),
    ),
]


def classify(exc: Exception) -> ChatFailure:
    return next((failure for types, failure in _FAILURES if isinstance(exc, types)), UNEXPECTED)


def log_failure(logger: logging.Logger, what: str, exc: Exception) -> ChatFailure:
    """Log a failed run: one line if we know the cause, or the traceback if we don't."""
    failure = classify(exc)
    if failure is UNEXPECTED:
        logger.error("%s", what, exc_info=exc)
    else:
        reason = " ".join(str(exc).split())
        logger.log(failure.log_level, "%s: %s: %s", what, type(exc).__name__, reason)
    return failure
