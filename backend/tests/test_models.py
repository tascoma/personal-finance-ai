from collections.abc import Callable, Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.test import TestModel

from app.agents import models
from app.agents.models import CLAUDE_HAIKU, SCHEMA_MAPPER_MODEL, ModelConfigError, get_model
from app.core.config import Settings
from app.main import app
from app.services import statement_mapper

# The gateway reads its region from the key, so a fake one needs the real shape.
GATEWAY_KEY = SecretStr("pylf_v1_us_test")


@pytest.fixture
def use_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    """Replace the gateway key, ignoring backend/.env and the environment."""

    def set_key(key: SecretStr | None, **settings) -> None:
        replacement = Settings(_env_file=None, pydantic_ai_gateway_api_key=key, **settings)
        monkeypatch.setattr(models, "get_settings", lambda: replacement)

    get_model.cache_clear()
    yield set_key
    get_model.cache_clear()


def test_the_agent_model_goes_through_the_gateway(use_key):
    use_key(GATEWAY_KEY)
    model = get_model(CLAUDE_HAIKU)
    assert isinstance(model, AnthropicModel)
    assert model.model_name == "claude-haiku-5-5"
    assert "gateway-us.pydantic.dev" in model.base_url


@pytest.mark.parametrize("blank", [None, SecretStr("")])
def test_missing_key_is_named(use_key, blank):
    use_key(blank)
    with pytest.raises(ModelConfigError, match="PYDANTIC_AI_GATEWAY_API_KEY"):
        get_model(CLAUDE_HAIKU)


def test_models_must_use_the_gateway(use_key):
    use_key(GATEWAY_KEY)
    with pytest.raises(ModelConfigError, match="gateway/anthropic"):
        get_model("anthropic:claude-haiku-5-5")


def test_a_provider_can_use_its_own_gateway_route(use_key):
    use_key(GATEWAY_KEY, gateway_routes={"anthropic": "my-claude"})
    assert get_model(CLAUDE_HAIKU).base_url.rstrip("/").endswith("/proxy/my-claude")


def test_the_model_is_loaded_before_the_first_request(use_key):
    use_key(GATEWAY_KEY)
    with TestClient(app):
        misses = get_model.cache_info().misses
        get_model(CLAUDE_HAIKU)
        assert get_model.cache_info().misses == misses


def test_server_starts_without_a_gateway_key(use_key):
    use_key(None)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200


def test_server_starts_and_logs_why_if_loading_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    def fail(name: str) -> None:
        raise ImportError("broken library")

    monkeypatch.setattr(models, "get_model", fail)
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
    assert "broken library" in caplog.text


async def test_services_run_agents_on_the_agent_model(monkeypatch: pytest.MonkeyPatch):
    asked_for = []
    columns = {"date_column": "Fecha", "description_columns": ["Concepto"], "amount_column": "Importe"}

    def fake_get_model(name: str) -> TestModel:
        asked_for.append(name)
        return TestModel(custom_output_args=columns)

    monkeypatch.setattr(statement_mapper, "get_model", fake_get_model)
    rows = [{"Fecha": "2026-03-01", "Concepto": "CAFE", "Importe": "-4.50"}]
    txns, used_llm = await statement_mapper.csv_to_transactions_async(rows)
    assert used_llm and txns[0].description == "CAFE"
    assert asked_for == [SCHEMA_MAPPER_MODEL]


async def test_a_missing_key_fails_the_run_and_is_named(use_key, monkeypatch):
    monkeypatch.setattr(statement_mapper, "get_model", get_model)  # the real one
    use_key(None)
    rows = [{"Fecha": "2026-03-01", "Concepto": "CAFE", "Importe": "-4.50"}]
    with pytest.raises(ModelConfigError, match="PYDANTIC_AI_GATEWAY_API_KEY"):
        await statement_mapper.csv_to_transactions_async(rows)


def test_every_agent_runs_on_an_approved_gateway_model():
    from evals.models import APPROVED_PROVIDERS

    for name in models.AGENT_MODELS:
        assert name.startswith("gateway/")
        assert name.removeprefix("gateway/").split(":", 1)[0] in APPROVED_PROVIDERS
