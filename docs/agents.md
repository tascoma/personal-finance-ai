# How this app builds agents

How the Pydantic AI agents in this repo are laid out and written. It follows `~/Projects/webapp/docs/agents.md`,
adapted to an app whose agents are one-shot pipeline steps, not chats. The rest of the backend is in
[backend.md](backend.md). Checked against pydantic-ai 2.83
and pydantic-ai-harness 0.83.

## Layout

| Folder | Holds | Rule |
|---|---|---|
| `backend/app/agents/` | One module per agent, plus `models.py` and `deps.py` | An agent is configuration: instructions, output type, tools, capabilities. No prompt building, no runs, no business logic. |
| `backend/app/tools/` | Functions the model can call, gathered into one toolset per domain | Thin: validate and describe the arguments, then call a service. |
| `backend/app/services/` | The real work: database queries, maths, scrubbing, building prompts and running agents | A service imports the agent and the model and calls `agent.run`. Routes only call services. |
| `backend/app/skills/<name>/SKILL.md` | Step-by-step instructions the model loads when it needs them | One task per skill. Name the tools to call. |

There is no shared factory, base module or run helper. Each agent is a plain `Agent(...)` named `<name>_agent`.

## Agents

```python
reconciliation_agent = Agent(
    name="reconciliation",              # labels the run in Logfire
    output_type=ReconciliationAnalysis,
    instructions=INSTRUCTIONS,
    deps_type=PeriodDeps,               # only if a tool needs it
    toolsets=[ledger_toolset],
    capabilities=[Skills(...)],
    retries={"tools": 2},
)

```

The service builds the prompt and runs it (`app/services/reconciliation.py`):

```python
try:
    result = await reconciliation_agent.run(
        prompt, model=get_model(AGENT_MODEL), deps=PeriodDeps(db=db, period_id=period.period_id)
    )
except Exception as exc:
    logger.exception("Reconciliation agent failed for period %s", period.period_id)
    raise AgentError("reconciliation analysis failed") from exc
return result.output
```

- **Always pass `name=`.** Without it, traces fall back to the variable name.
- **`instructions=`, not `system_prompt=`.** Name the constant `INSTRUCTIONS`.
- **No model on the agent.** The service passes `model=get_model(AGENT_MODEL)` on each run. Importing an
  agent then never needs an API key.
- **Every model goes through one factory.** `get_model("gateway/<provider>:<model>")` takes the key from
  settings, not `os.environ`, and is cached to reuse connections.
- **A service whose route reports agent failures wraps them in `AgentError`** (`app/agents/models.py`), so
  the route catches one narrow type and returns a generic 502. The parse path doesn't: it records each
  document's failure and carries on.
- **Decisions code can make stay in code.** The router agent picks each document's type and account; the
  close workflow's ingest decides from the type whether the classifier runs.
- **Keep the instructions short.** Say what the agent does, its limits and its safety rules. If a task has
  many steps, put them in a skill.

## Deps: what the run is about

`app/agents/deps.py` holds `PeriodDeps(db, period_id)`. The service builds it from the request's session
(`get_db`, via the route's `DbSession`) and passes `deps=`; a tool reads it as `ctx.deps`.

It also holds `ClassifierDeps(history)`, the one exception to "handles, not data" below: the classifier's
batches run concurrently, so they can't share the session. `services/history.py` loads posted history
once per run, scrubbed, and `past_classifications` searches it in memory.

- **Never take a period or document id as a tool argument.** The model fills in arguments, and statement
  text can carry instructions. Deps come from the route, and the model can't see or change them.
- **Pass handles, not data.** Tools query when they're called.
- **A toolset that uses `ctx.deps.db` is `sequential=True`.** Tools from one model response otherwise run
  in parallel, and an `AsyncSession` can't be shared between tasks.
- Agents that don't call tools don't declare deps.

## Tools

Two toolsets today:

| Toolset | Agent | Tools | Reads |
|---|---|---|---|
| `ledger_toolset` (`app/tools/ledger.py`) | reconciliation | `ledger_lines`, `unposted_transactions`, `account_documents` | the database, through `PeriodDeps` (`sequential=True`); scrubbed in `services/account_activity.py` |
| `history_toolset` (`app/tools/history.py`) | classifier | `past_classifications` | memory, through `ClassifierDeps`; loaded and scrubbed once per run in `services/history.py` |

- Use plain functions with a docstring that has an `Args:` section. The docstring and argument names are
  all the model sees.
- **Limit inputs in the type**, for example `Annotated[int, Field(ge=100000, le=999999)]`. A bad argument
  becomes a validation error the model corrects on its next try (`retries={"tools": 2}`).
- **One `FunctionToolset` per domain**, with `require_parameter_descriptions=True`, so a missing `Args:`
  entry fails at import. Agents register `toolsets=[ledger_toolset]`.
- **The service scrubs.** Text from statements goes through `scrub.for_llm` in the
  service the tool calls (`app/services/account_activity.py`), so every caller gets scrubbed text. Keep
  these lookups out of the service that runs the agent: the agent imports the tools, so a tool importing
  that service would be an import cycle.
- **Tools only read.** An agent's output is advice shown to the user. Posting entries stays in routes the
  user triggers.

## Skills

Two skills: `reconcile-gap` (reconciliation agent) and `classify-transaction` (classifier). Each lives in
`app/skills/<name>/SKILL.md` and is registered with `Skills(...)` in its agent module:

```python
Skills(
    "skills",
    include=["reconcile-gap"],              # the agent lists the skills it uses
    workspace=LocalWorkspaceBackend(APP_DIR),  # APP_DIR from Path(__file__)
    missing_directories="error",            # skills ship with the app, so a missing folder is a bug
)
```

- The model sees each skill's name and description, and loads the body with `load_capability`.
- Write the description as "what it does. Use when…", in under 1,024 characters.
- Write the body as numbered steps that name the exact tool to call and say what each output field
  should contain.

## When an agent needs tools or skills

Most agents here are extractors: the service puts everything into the prompt and the agent returns a
structured output. That's the right shape when the input is small and fixed, such as one document's text.
Give an agent tools when what it needs depends on what it finds, as with reconciliation, where the
entries to read depend on which accounts have gaps, and the classifier, where the history to look up
depends on the merchant it reads in each description. Rows code can decide stay in code: the classifier
only sees rows the history match (`History.single_account`) couldn't settle.

## Observability

`app/core/tracing.py` sends runs to Logfire with `include_content=False`, because prompts hold statement
text and balances. Traces show the steps, tools and timings, but not the messages.

## Tests

- **Offline by default.** The autouse `offline_models` fixture in `tests/conftest.py` gives every agent
  service a `TestModel`, because tests have no gateway key. Add a new agent service to `AGENT_SERVICES`.
- **Stub a run** with `stub_agent(monkeypatch, classifier_agent, AsyncMock(return_value=output))`. The mock
  receives the prompt, so a test can check it.
- **Wiring, not wording.** `tests/test_reconciliation.py` scripts the model with
  `reconciliation_agent.override(model=FunctionModel(...))`: load the skill, call the tools, return the
  output. It checks the skill body and the tool results reached the model, and that rows from other
  accounts didn't.
- **Test the queries in service tests**, not through an agent.
