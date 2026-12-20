"""Traces of agent runs in Pydantic Logfire: steps, timing, tokens and cost."""

import asyncio
from collections.abc import MutableMapping
from typing import Any

import logfire

from app.core.config import Settings


def setup_tracing(settings: Settings) -> None:
    """Send a trace of every agent run to Logfire. Does nothing without a LOGFIRE_TOKEN."""
    if not settings.logfire_token:  # unset or blank
        return
    logfire.configure(
        token=settings.logfire_token.get_secret_value(),
        service_name=settings.app_name,
        environment=settings.logfire_environment,
        console=False,
    )
    # Prompts hold statement text, balances and income, so leave out what the app sends
    # and what the model replies. tests/test_tracing.py checks this.
    logfire.instrument_pydantic_ai(include_content=False, include_binary_content=False)


def is_health_check(scope: MutableMapping[str, Any]) -> bool:
    """Tell FastAPI's built-in tracing to skip health checks. Render sends one every 5 seconds."""
    return scope.get("path") == "/api/health"


async def flush_tracing(settings: Settings) -> None:
    """Send traces that are still waiting. Call this before the server stops."""
    if settings.logfire_token:
        await asyncio.to_thread(logfire.force_flush, 3000)
