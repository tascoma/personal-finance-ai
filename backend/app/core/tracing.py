"""Traces of agent runs in Pydantic Logfire: steps, timing, tokens and cost."""

import asyncio

import logfire

from app.core.config import Settings

SERVICE_NAME = "personal-finance-ai"


def setup_tracing(settings: Settings) -> None:
    """Send a trace of every agent run to Logfire. Does nothing without a LOGFIRE_TOKEN."""
    if not settings.logfire_token or not settings.logfire_token.get_secret_value():
        return
    logfire.configure(
        token=settings.logfire_token.get_secret_value(),
        service_name=SERVICE_NAME,
        environment=settings.logfire_environment,
        console=False,
    )
    # Prompts hold statement text, balances and income, so leave out what the app sends
    # and what the model replies. tests/test_tracing.py checks this.
    logfire.instrument_pydantic_ai(include_content=False, include_binary_content=False)


async def flush_tracing(settings: Settings) -> None:
    """Send traces that are still waiting. Call this before the server stops."""
    if settings.logfire_token and settings.logfire_token.get_secret_value():
        await asyncio.to_thread(logfire.force_flush, 3000)
