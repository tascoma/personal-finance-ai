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
from pydantic_evals import Case, Dataset

from app.agents.classifier import classifier_agent
from app.agents.deps import ClassifierDeps
from app.core import config
from app.core.config import Settings
from app.core.tracing import setup_tracing
from app.services.history import History
from evals import run as evals_run

SECRET = "98765"
DEPS = ClassifierDeps(history=History())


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


def spans_text(traces: InMemorySpanExporter) -> str:
    return "".join(s.to_json() for s in traces.get_finished_spans())


async def test_traces_show_the_run_but_not_the_content(traces):
    await classifier_agent.run(f"Account ending {SECRET}, coffee $4.50", model=TestModel(call_tools=[]), deps=DEPS)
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
async def test_failed_runs_leave_out_the_content_too(traces, reply):
    with pytest.raises(Exception):  # noqa: B017 — either failure will do
        await classifier_agent.run(f"Account ending {SECRET}", model=FunctionModel(reply), deps=DEPS)
    spans = traces.get_finished_spans()
    assert any(event.name == "exception" for s in spans for event in s.events)
    assert SECRET not in spans_text(traces)


def test_tracing_is_off_without_a_token(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(logfire, "configure", lambda **_: pytest.fail("tracing was turned on"))
    setup_tracing(Settings(_env_file=None, logfire_token=None))
    setup_tracing(Settings(_env_file=None, logfire_token=SecretStr("")))
    assert not config.get_settings().logfire_token  # tests never send traces, whatever is in .env


async def test_eval_runs_trace_the_agent_but_not_the_case(traces, monkeypatch):
    """pydantic_evals puts each case's inputs on its spans, and ours hold raw rows."""
    monkeypatch.setattr(evals_run, "setup_tracing", lambda _settings: None)  # `traces` did it
    evals_run.trace_agents_only()

    async def task(prompt: str) -> str:
        await classifier_agent.run(prompt, model=TestModel(call_tools=[]), deps=DEPS)
        return prompt

    dataset = Dataset(name="t", cases=[Case(name="c", inputs=SECRET, metadata=SECRET)])
    await dataset.evaluate(task, progress=False)

    assert any(s.name.startswith("invoke_agent") for s in traces.get_finished_spans())
    assert SECRET not in spans_text(traces)
