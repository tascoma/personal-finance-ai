---
name: "add-agent"
description: "Add a new Pydantic-AI agent with tools and dependency wiring"
metadata:
  author: agent-webapp-template
  version: 2.0.0
---

Add a new Pydantic-AI agent. The conventions, and why, are in `docs/agents.md`: read it first.

## Design rule
Deterministic logic must not be delegated to the LLM. If a step can be expressed as plain Python (parsing, filtering, math, lookups), put it in a service and let a tool call it. Use the LLM only for language understanding, inference or judgment.

## Steps

### 1. Agent (`backend/app/agents/<name>.py`)
Configuration only: no model, no prompt building, no run function.

```python
from pydantic_ai import Agent

INSTRUCTIONS = "..."

<name>_agent = Agent(name="<name>", output_type=MyOutput, instructions=INSTRUCTIONS)
```

### 2. Service (`backend/app/services/<area>.py`)
The service builds the prompt and runs the agent. If its route reports failures, wrap them:

```python
from app.agents.<name> import <name>_agent
from app.agents.models import AGENT_MODEL, AgentError, get_model

try:
    result = await <name>_agent.run(prompt, model=get_model(AGENT_MODEL))
except Exception as exc:
    logger.exception("<name> failed")
    raise AgentError("<name> failed") from exc
return result.output
```

Add the service module to `AGENT_SERVICES` in `tests/conftest.py`.

### 3. Tools, only if the agent must look things up (`backend/app/tools/<domain>.py`)
Thin functions with an `Args:` docstring that call a service, gathered into one toolset. Read deps from `ctx.deps` (`app/agents/deps.py`), never from tool arguments.

```python
<domain>_toolset: FunctionToolset[PeriodDeps] = FunctionToolset(
    [tool_a, tool_b], id="<domain>", require_parameter_descriptions=True,
    sequential=True,  # when the tools share ctx.deps.db
)
```

Register it with `toolsets=[<domain>_toolset]`, `deps_type=PeriodDeps`, `retries={"tools": 2}`, and pass `deps=` to `agent.run` in the service.

### 4. Skills, only for multi-step procedures (`backend/app/skills/<skill>/SKILL.md`)
Frontmatter `name` and `description` ("what it does. Use when…"), then numbered steps naming the tools. Register with `Skills("skills", include=[...], workspace=LocalWorkspaceBackend(APP_DIR), missing_directories="error")` from `pydantic_ai_harness`.

### 5. Route
Thin: take `db: DbSession` (`get_db`), call the service, map `AgentError` to a 502.

### 6. Tests
- Service tests for the queries and maths the tools call.
- Service and route tests stub the run: `stub_agent(monkeypatch, <name>_agent, AsyncMock(return_value=output))`.
- Wiring test, if it has tools or skills: `with <name>_agent.override(model=FunctionModel(...))`, a model that loads the skill, calls the tools and returns the output; assert the skill body and tool results reached the model. See the end of `tests/test_reconciliation.py`.

## Verification
From `backend/`: `uv run pytest -q && uv run ruff check app tests`.
