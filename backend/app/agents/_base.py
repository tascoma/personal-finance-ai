"""Shared agent factory + runner.

All Pydantic-AI agents in this package share the same model (`AGENT_MODEL`, through
Pydantic AI Gateway) and the same "log on failure, log on success, re-raise" pattern
around `agent.run`. This module centralizes both so each agent module stays focused on
its prompt and output schema.
"""

import logging
from typing import Any

from pydantic import BaseModel
from pydantic_ai import Agent

from app.agents.models import AGENT_MODEL, get_model

logger = logging.getLogger("app.agents")


class AgentError(Exception):
    """Raised by `run_agent` when the underlying LLM call fails.

    Wraps the original exception so route layers can catch a single, narrow
    type instead of bare `Exception`.
    """


def build_agent[TOutput: BaseModel](
    output_type: type[TOutput], system_prompt: str
) -> Agent[None, TOutput]:
    # No model here: `run_agent` passes it per run, so importing an agent never needs an
    # API key, and tests can swap the model with `agent.override(model=...)`.
    return Agent(output_type=output_type, system_prompt=system_prompt)


async def run_agent[TOutput: BaseModel](
    agent: Agent[None, TOutput],
    name: str,
    prompt: Any,
) -> TOutput:
    logger.debug("Running %s", name)
    try:
        # Inside the try, so a missing gateway key surfaces as an AgentError too.
        result = await agent.run(prompt, model=get_model(AGENT_MODEL))
    except Exception as exc:
        logger.exception("%s failed", name)
        raise AgentError(f"{name} failed: {exc}") from exc
    logger.debug("%s succeeded", name)
    return result.output
