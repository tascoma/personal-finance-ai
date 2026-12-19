from collections.abc import Iterator

import logfire
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from app.agents import _base, classifier
from app.agents._base import AgentError
from app.core import config
from app.core.config import Settings
from app.core.tracing import setup_tracing

SECRET = "98765"


@pytest.fixture
def traces(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    """Turn tracing on as the app does, but keep the traces in memory."""
    exporter = InMemorySpanExporter()
    configure = logfire.configure

    def configure_locally(**options) -> None:
        options |= {"token": None, "send_to_logfire": False}
        configure(**options, additional_span_processors=[SimpleSpanProcessor(exporter)])

    monkeypatch.setattr(logfire, "configure", configure_locally)
    setup_tracing(Settings(_env_file=None, logfire_token=SecretStr("test")))
    yield exporter
    Agent.instrument_all(False)
    configure(send_to_logfire=False, console=False)


def use_model(monkeypatch: pytest.MonkeyPatch, model) -> None:
    monkeypatch.setattr(_base, "get_model", lambda _name: model)


def spans_text(traces: InMemorySpanExporter) -> str:
    return "".join(s.to_json() for s in traces.get_finished_spans())


async def test_traces_show_the_run_but_not_the_content(traces, monkeypatch):
    use_model(monkeypatch, TestModel())
    await classifier.run_classifier(f"Account ending {SECRET}, coffee $4.50")
    names = [s.name for s in traces.get_finished_spans()]
    assert any(n.startswith("invoke_agent") for n in names)
    assert any(n.startswith("chat ") for n in names)  # the model request
    assert SECRET not in spans_text(traces)


def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    raise RuntimeError(f"the provider repeated {SECRET}")


def bad_output(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Output that never matches the schema, so the run fails once retries run out."""
    tool = info.output_tools[0].name
    return ModelResponse(parts=[ToolCallPart(tool, {"suggestions": f"not a list {SECRET}"})])


@pytest.mark.parametrize("reply", [fail, bad_output])
async def test_failed_runs_leave_out_the_content_too(traces, monkeypatch, reply):
    use_model(monkeypatch, FunctionModel(reply))
    with pytest.raises(AgentError):
        await classifier.run_classifier(f"Account ending {SECRET}")
    spans = traces.get_finished_spans()
    assert any(event.name == "exception" for s in spans for event in s.events)
    assert SECRET not in spans_text(traces)


def test_tracing_is_off_without_a_token(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(logfire, "configure", lambda **_: pytest.fail("tracing was turned on"))
    setup_tracing(Settings(_env_file=None, logfire_token=None))
    setup_tracing(Settings(_env_file=None, logfire_token=SecretStr("")))
    assert not config.get_settings().logfire_token  # tests never send traces, whatever is in .env
