"""The model the agents use, and how to turn a model name into a pydantic-ai model.

Every model goes through Pydantic AI Gateway, where one key covers Anthropic, OpenAI,
Google and others. Names look like `gateway/<provider>:<model>`.
"""

import logging
from functools import lru_cache
from typing import Any

from pydantic_ai.models import Model, infer_model
from pydantic_ai.providers import Provider
from pydantic_ai.providers.gateway import gateway_provider

from app.core.config import get_settings

logger = logging.getLogger(__name__)

GATEWAY_PREFIX = "gateway/"

# Every agent uses this model. Change it here to switch; documents record it as `llm_model`.
AGENT_MODEL = "gateway/anthropic:claude-haiku-5-5"

# How many model calls one ingest or classify run has in flight at once, so a month of
# documents doesn't flood the gateway.
MODEL_CONCURRENCY = 4


class ModelConfigError(Exception):
    """The gateway key is missing, or a model name doesn't go through the gateway."""


class AgentError(Exception):
    """A service's agent run failed. Services wrap the cause, so routes catch one narrow type."""


def _provider(name: str) -> Provider[Any]:
    if not name.startswith(GATEWAY_PREFIX):
        raise ModelConfigError(f"Use 'gateway/{name}:<model>' instead of '{name}:<model>'")
    # Passed in explicitly: pydantic-ai would look in os.environ, which doesn't include
    # values from backend/.env.
    settings = get_settings()
    api_key = settings.pydantic_ai_gateway_api_key
    if not api_key or not api_key.get_secret_value():
        raise ModelConfigError("PYDANTIC_AI_GATEWAY_API_KEY is not set")
    provider = name.removeprefix(GATEWAY_PREFIX)
    # Without a route of our own, the gateway uses its default one for the provider.
    route = settings.gateway_routes.get(provider)
    return gateway_provider(provider, api_key=api_key.get_secret_value(), route=route)


@lru_cache
def get_model(name: str) -> Model:
    """The model for a name such as `gateway/anthropic:<model>`. Cached to reuse connections."""
    return infer_model(name, provider_factory=_provider)


def load_default_models() -> None:
    """Build the agents' model at startup. The first use imports the provider's library, which
    takes many seconds on a small server and would hold up the first upload."""
    try:
        get_model(AGENT_MODEL)
    except ModelConfigError as exc:
        logger.warning("models not loaded: %s", exc)
    except Exception:
        logger.exception("models not loaded")  # the app still starts; an upload tries again
    else:
        logger.info("models loaded")
