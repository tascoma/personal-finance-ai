from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.test import TestModel

from app.agents import _base, classifier, models
from app.agents._base import AgentError
from app.agents.models import AGENT_MODEL, ModelConfigError, get_model
from app.core import config
from app.core.config import Settings
from app.main import app

# The gateway reads its region from the key, so a fake one needs the real shape.
GATEWAY_KEY = SecretStr("pylf_v1_us_test")


@pytest.fixture
def use_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Replace the gateway key, ignoring backend/.env and the environment."""

    def set_key(key: SecretStr | None, **settings) -> None:
        replacement = Settings(_env_file=None, pydantic_ai_gateway_api_key=key, **settings)
        monkeypatch.setattr(config, "settings", replacement)

    get_model.cache_clear()
    yield set_key
    get_model.cache_clear()


def test_the_agent_model_goes_through_the_gateway(use_key):
    use_key(GATEWAY_KEY)
    model = get_model(AGENT_MODEL)
    assert isinstance(model, AnthropicModel)
    assert model.model_name == "claude-haiku-5-5"
    assert "gateway-us.pydantic.dev" in model.base_url


@pytest.mark.parametrize("blank", [None, SecretStr("")])
def test_missing_key_is_named(use_key, blank):
    use_key(blank)
    with pytest.raises(ModelConfigError, match="PYDANTIC_AI_GATEWAY_API_KEY"):
        get_model(AGENT_MODEL)


def test_models_must_use_the_gateway(use_key):
    use_key(GATEWAY_KEY)
    with pytest.raises(ModelConfigError, match="gateway/anthropic"):
        get_model("anthropic:claude-haiku-5-5")


def test_a_provider_can_use_its_own_gateway_route(use_key):
    use_key(GATEWAY_KEY, gateway_routes={"anthropic": "my-claude"})
    assert get_model(AGENT_MODEL).base_url.rstrip("/").endswith("/proxy/my-claude")


def test_the_model_is_loaded_before_the_first_request(use_key):
    use_key(GATEWAY_KEY)
    with TestClient(app):
        misses = get_model.cache_info().misses
        get_model(AGENT_MODEL)
        assert get_model.cache_info().misses == misses


def test_server_starts_without_a_gateway_key(use_key):
    use_key(None)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200


def test_server_starts_and_logs_why_if_loading_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    def fail(name: str) -> None:
        raise ImportError("broken library")

    monkeypatch.setattr(models, "get_model", fail)
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert "broken library" in caplog.text


async def test_agents_run_on_the_agent_model(monkeypatch: pytest.MonkeyPatch):
    asked_for = []

    def fake_get_model(name: str) -> TestModel:
        asked_for.append(name)
        return TestModel()

    monkeypatch.setattr(_base, "get_model", fake_get_model)
    output = await classifier.run_classifier("Coffee shop, $4.50")
    assert isinstance(output, classifier.ClassifierOutput)
    assert asked_for == [AGENT_MODEL]


async def test_a_missing_key_fails_the_run_as_an_agent_error(use_key):
    use_key(None)
    with pytest.raises(AgentError, match="PYDANTIC_AI_GATEWAY_API_KEY"):
        await classifier.run_classifier("Coffee shop, $4.50")
