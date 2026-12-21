# How to build the backend

The code patterns for a FastAPI + async SQLAlchemy backend. Use it to start a new repo, or to bring an
existing one into line: [Starting from scratch](#starting-from-scratch) and
[Fixing up an existing repo](#fixing-up-an-existing-repo) are the two checklists. Agents have their own
guide: [agents.md](agents.md). Checked against FastAPI 0.168, SQLAlchemy 2.0 and Pydantic 2.

Examples come from this repo (a bookkeeping app: accounts, periods, a month-end close). The names change from
app to app; the shapes don't.

## Layout

| Folder | Holds | Rule |
|---|---|---|
| `app/main.py` | The app, its middleware, the `/api` router, the lifespan | Wiring only. No routes, no logic. |
| `app/core/` | Settings, logging, tracing, middleware, small shared helpers | Knows nothing about routes, models or services. |
| `app/databases/` | The engine and `SessionLocal` | One engine per process. |
| `app/dependencies/` | `Depends()` factories: `DbSession`, `CurrentUserId`, `Existing<Thing>`, guards | Resolve request inputs; turn "missing" or "not allowed" into an error before the handler runs. |
| `app/routes/` | One `APIRouter` per resource or workflow | Thin: one call, errors to HTTP, rows to schemas. |
| `app/workflows/` | One file per multi-step process: its state, step order, guards and commits | Everything specific to the process lives in its file. |
| `app/services/` | All the reusable logic: queries, writes, maths, running agents | Plain async functions taking `db` first. No FastAPI imports. |
| `app/schemas/` | Pydantic request and response models | The HTTP contract. Never merged with `models/`. |
| `app/models/` | SQLAlchemy ORM classes | Tables only. |
| `app/agents/`, `app/tools/`, `app/skills/` | Pydantic AI agents | See [agents.md](agents.md). |

Imports go one way: **routes → workflows → services → models / agents**. Nothing imports a route; services
never import a workflow; models import nothing of the app's but the declarative base.

The flow of one request: middleware → route → dependencies (`DbSession`, `CurrentUserId`, `ExistingPeriod`)
→ one service or workflow call → ORM rows back → the route validates them into a response schema.

## `main.py`

```python
settings = get_settings()
setup_logging(settings.log_level)
setup_tracing(settings)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_default_models()  # warm slow imports before the first request
    logger.info("%s started", settings.app_name)
    yield
    logger.info("%s shutting down", settings.app_name)
    await engine.dispose()
    await storage_client.aclose()
    await flush_tracing(settings)


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    telemetry={"exclude": is_health_check, "logs": False},
)
app.add_middleware(ClientMiddleware)
app.add_middleware(RequestIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

api = APIRouter(prefix="/api")
api.include_router(health.router)
api.include_router(accounts.router)
...
app.include_router(api)
```

- **Set up logging and tracing when the module loads**, not in the lifespan, so lines logged while the app
  imports are kept. `setup_logging` must be safe to call twice.
- **Close what you opened** in the lifespan: the engine, HTTP clients, then flush traces.
- **Warm slow things in the lifespan** (building the model, importing a provider SDK), so the first request
  doesn't pay for them.
- **Every route lives under `/api`.** Frontends send `/api/*` to the backend (Vite's proxy locally, a rewrite
  rule when deployed), so the browser only calls its own origin and there is no CORS to configure.
- **Import route modules by name** (`from app.routes import accounts, health`), not with aliases.
- **`telemetry={"exclude": is_health_check, "logs": False}`** (FastAPI 0.168+): FastAPI traces requests
  itself. Skip the health check, which the host calls every few seconds, and leave out FastAPI's logs, whose
  error messages can hold personal details.
- **`if __name__ == "__main__"` runs uvicorn** with `reload=settings.reload`, so `python -m app.main`
  reloads only when `RELOAD=true` is in `.env`. Deploys run `uvicorn app.main:app` directly.

## `core/`

| File | What it does |
|---|---|
| `config.py` | `Settings(BaseSettings)` and a cached `get_settings()` |
| `logging.py` | `setup_logging(level)`: console plus a rotating `backend/logs/app.log` |
| `tracing.py` | `setup_tracing`, `is_health_check`, `flush_tracing` (Logfire) |
| `client.py` | `ClientMiddleware`: which app sent the request (`X-Client-Platform`, `X-Client-Version`) |
| `request_id.py` | `RequestIdMiddleware`: an id per request, echoed as `X-Request-Id` |
| `security.py` | `SecurityHeadersMiddleware`: `nosniff`, `DENY` framing, `no-referrer` |
| `<domain>.py` | Small pure helpers several services share (here `money.py`) |

### Settings

```python
class Settings(BaseSettings):
    """App settings, read from environment variables and backend/.env."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env", extra="ignore"
    )

    # App
    app_name: str = "my-app"
    log_level: str = "INFO"
    # Server
    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = False
    # Database: a plain postgresql:// URL; the async driver is added in code
    database_url: str = "postgresql://localhost:5432/my_app"
    # Models: unset means agents can't run (tests stub them)
    pydantic_ai_gateway_api_key: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

- **Always call `get_settings()`**, never import a module-level `settings` everywhere. Tests replace it with
  `monkeypatch.setattr(module, "get_settings", ...)` or build `Settings(_env_file=None, ...)`.
- **Give `env_file` an absolute path** so `.env` is found from any working directory, and `extra="ignore"` so
  script-only keys in the same file don't break startup.
- **`SecretStr` for every secret.** A blank `SecretStr("")` is falsy, so `if not settings.x:` covers unset and
  blank alike.
- **Group with a comment per group** (app, server, database, each external service). Say what each value is
  for and what happens when it's unset.
- **Document every key in `.env.example`.**

### Logging

- One format, with the client and request id on every line:
  `%(asctime)s %(levelname)-8s %(name)s [%(client)s %(request_id)s]: %(message)s`. A filter fills both from
  context variables the middleware sets, so code just calls `logging.getLogger(__name__)`.
- The file handler rotates at 10 MB and keeps 5 files. Attach it to uvicorn's loggers too, because they don't
  propagate to the root logger.
- Drop health-check access lines; they drown everything else.
- Log ids and counts, not content. Never log a request body, a document's text or a model's output.

### Tracing

- `setup_tracing` does nothing without `LOGFIRE_TOKEN`, so local runs and tests never send traces.
- Instrument agents with `include_content=False`: traces show steps, timings and tokens, not what users or
  models said.

### Middleware

- **Write pure ASGI middleware** (a class with `__call__(scope, receive, send)`), not `BaseHTTPMiddleware`,
  which buffers streaming responses and breaks context variables. Add response headers by wrapping `send` and
  editing the `http.response.start` message with `MutableHeaders(scope=message)`.
- **Never trust a header for access or behaviour.** The client and request-id headers are checked against a
  short pattern and only label logs and traces, so a caller can't forge or break a log line.
- The last `add_middleware` call is the outermost.

## Database

`app/databases/session.py` creates one async engine and
`SessionLocal = async_sessionmaker(engine, expire_on_commit=False)`. `app/dependencies/db.py`:

```python
async def get_db() -> AsyncIterator[AsyncSession]:
    """One session per request. Services flush; the route (or workflow) commits."""
    async with SessionLocal() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db)]
```

- **Every route gets its session from `DbSession`.** Nothing in a request opens `SessionLocal` itself.
- **One request, one transaction.** Services flush; the caller commits once, after every service call has
  succeeded. If anything raises, the session closes without committing and nothing is saved.
- **Who commits:** a plain CRUD route commits itself. A workflow step commits inside the workflow, because the
  step decides its own transaction boundaries (see [Workflows](#workflows)); its route doesn't commit again.
- **Partial progress on purpose:** a step that must keep finished units when a later one fails (ingesting
  several files) commits per unit and wraps each in a savepoint (`async with db.begin_nested():`), so a failure
  undoes only that unit.
- **Remove stored files after the commit.** A service that deletes rows with files behind them returns the
  storage keys; the caller commits, then removes the files. A failed commit never leaves a row pointing at a
  missing file.
- **Open `SessionLocal` only for work that outlives the request** (a background task sending push
  notifications), because the request's session is closed by then.
- **An `AsyncSession` belongs to one task.** Never share it across `asyncio.gather`. Do the database work in
  order, commit, then run concurrent work (model calls, downloads) that holds no session.
- **Keep `DATABASE_URL` a plain `postgresql://` URL** and add `+asyncpg` in code, so `psql`, Alembic and
  scripts use the same value.
- **Timestamps with the timezone**: `DateTime(timezone=True), server_default=func.now()`.
- **Alembic owns the schema.** Never `create_all` outside tests. CI runs `alembic check` so models and
  migrations can't drift.

## Dependencies

`dependencies/__init__.py` stays empty. Each module holds one kind of dependency and exports an `Annotated`
alias, so routes take it as a typed parameter:

```python
# app/dependencies/period.py
async def existing_period(period_id: uuid.UUID, db: DbSession) -> Period:
    """Look `{period_id}` up before the handler runs, so a bad id is a plain 404."""
    period = await period_service.get_period(db, period_id)
    if period is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Period not found")
    return period


ExistingPeriod = Annotated[Period, Depends(existing_period)]


async def open_period(period: ExistingPeriod) -> Period:
    """The period, refused with a 400 if it's closed."""
    if period.status == "closed":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Period is closed; reopen it to make changes")
    return period


OpenPeriod = Annotated[Period, Depends(open_period)]
```

- **Load a path resource in a dependency** (`Existing<Thing>`) when several routes need it. The 404 then
  happens before the handler, and before a streaming response starts.
- **Guards are dependencies.** Every route that changes a period's data takes `OpenPeriod` (or
  `dependencies=[Depends(open_period)]` when it doesn't need the row). Services don't re-check it.
- **Auth is a dependency.** `CurrentUserId` verifies the bearer token. Put it on the router
  (`dependencies=[Depends(get_current_user_id)]`) when every route needs it, or take `user_id: CurrentUserId`
  when the handler uses the id.

## Routes

```python
router = APIRouter(prefix="/accounts", tags=["accounts"], dependencies=[Depends(get_current_user_id)])


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_account(db: DbSession, body: AccountCreate) -> AccountRead:
    try:
        account = await account_service.create_account(db, body)
    except account_service.AccountExistsError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await db.commit()
    return AccountRead.model_validate(account)
```

- **One call per handler.** A handler takes its inputs (`DbSession`, `Existing<Thing>`, the body, query
  parameters), calls one service or workflow function, maps its exceptions to `HTTPException`, commits if it
  wrote (CRUD only), and returns. No queries, loops or business rules.
- **The return annotation is the response model.** Don't also pass `response_model=`; two declarations drift
  apart. Use `response_model=` only when the handler returns something other than what should be sent.
- **Convert rows in the route**: `AccountRead.model_validate(account)`. The response shape is part of the HTTP
  contract, so it belongs with the route.
- **`prefix=` on the router** when its routes share a leading path (`/accounts`,
  `/periods/{period_id}/close`). Decorator paths are then short (`""`, `"/{account_code}"`, `"/post"`).
- **A streaming route keeps only the HTTP framing** (the generator that formats SSE lines). The work is an
  async generator in a service or workflow. Validate everything you can *before* returning the
  `StreamingResponse`, so a bad request is a plain 400, not an error event mid-stream.
- **The health check is its own module**, `routes/health.py`, with `include_in_schema=False`. Keep it cheap and
  don't query the database: the host restarts an unhealthy service, and a restart won't fix a database outage.
- **Endpoints that spend model tokens** need a cap once more than one person can call them; a usage cap per
  user per day fits better than per-request rate limiting.

## Services

```python
class AccountExistsError(Exception):
    """Raised when creating an account whose code is already taken."""


async def create_account(db: AsyncSession, body: AccountCreate) -> Account:
    if await db.get(Account, body.account_code) is not None:
        raise AccountExistsError(f"Account code {body.account_code} already exists")
    account = Account(**body.model_dump())
    db.add(account)
    await db.flush()
    await db.refresh(account)
    logger.info("Created account %d", account.account_code)
    return account
```

- **`db: AsyncSession` first**, then the inputs. One module per area (`account.py`, `period.py`), named in
  the singular.
- **Return ORM rows or plain domain objects** (dataclasses), not response schemas, so one service serves a
  route, a workflow, a script and an agent tool alike. Services may take request schemas as input.
- **Exception: a page built from many queries** (a dashboard, a statement). Its service may assemble and
  return the response schema, because the assembly *is* the logic.
- **No FastAPI imports.** Signal failure with an exception class defined in the service, named for its case
  (`AccountExistsError`, `PeriodNotFound`), so the caller picks the status code by type. "Not found" may be a
  `None` return when the caller expects it.
- **The service flushes, the caller commits.** A write ends with `await db.flush()` (plus `db.refresh` when
  the caller needs server defaults), so services compose into one transaction. Only a background task that
  opens its own session commits inside a service.
- **A failure raises; recording it is the caller's job** (e.g. the caller rolls back the unit's savepoint,
  marks the document failed, commits).
- **Agents run in services**: the service builds the prompt and calls `agent.run(...)`. See
  [agents.md](agents.md).
- **Avoid import cycles**: lookups that agent tools call live in their own service module, apart from the
  service that runs the agent.
- **Shared code only.** If a function is used by just one workflow, it belongs in that workflow's file.

## Workflows

A workflow is a multi-step process the user moves through over time (a month-end close, an onboarding, an
order's fulfilment). Each step has preconditions, may run agents, and changes data. Put it in
`app/workflows/<name>.py`, one file per workflow, with its routes in `app/routes/<name>.py`.

Use a workflow when there are ordered steps with guards between them. A single action, however big, is a
service.

### State is derived, not stored

```python
async def get_state(db: AsyncSession, period: Period) -> CloseState:
    """Which step the month is on and what is in the way, worked out from its data."""
    steps = [
        await _ingest_step(db, period),   # done when no document is pending
        await _review_step(db, period),   # done when no row awaits approval
        await _post_step(db, period),
        await _balances_step(db, period),
        await _reconcile_step(db, period),
    ]
    first_open = next((s for s in steps if not s.done), None)
    steps.append(_step("close", first_open and f"Finish {first_open.key} first", done=False))
    return CloseState(current_step=next((s.key for s in steps if not s.done), "close"), steps=steps, ...)
```

- **Don't store "current step".** Work it out from the data each time. A stored step drifts the moment
  someone edits data through another route; a derived one can't.
- **Each step reports `done` and `blocked_reason`** (a sentence the user can act on: "3 transactions still
  need review"). The UI renders the state; it never decides progress itself.
- **The response of every step route is the new state.** The client replaces what it has, with no second fetch.
- **Proposals live in the state too.** Anything the system suggests but hasn't applied (an adjustment, a
  suggested balance) is computed into the state for the user to approve.

### One function per step

```python
class CloseError(Exception):
    """A step refused: an earlier step isn't done, or the request doesn't fit the data."""


async def reconcile(db: AsyncSession, period: Period) -> ReconciliationAnalysis | None:
    balances = await _balances_step(db, period)
    if not balances.done:
        raise CloseError(balances.blocked_reason)
    try:
        rows = await recon_service.run_reconciliation(db, period.period_id)
    except recon_service.ReconciliationError as exc:
        await db.rollback()
        raise CloseError(str(exc)) from exc
    await db.commit()
    ...
```

- **The step checks its own guard** by calling the same `_<step>_step` helper `get_state` uses, so the rule
  that greys out a button and the rule that refuses the call are one rule.
- **The step owns its transaction**: it calls services (which flush), commits once on success, and rolls
  back on failure. It's all or nothing unless the step is explicitly per-unit (savepoints, as in Database).
- **One exception type for the workflow** (`CloseError`), carrying a user-facing message. The step wraps
  service exceptions in it; the route maps it to a 400. Unexpected exceptions roll back and propagate.
- **Steps are idempotent.** Running a step twice, or after the user goes back and fixes something, gives
  the same result: delete what the step posted before and post it again, never stack a second copy. Skip
  what's already done ("closing entries already posted").
- **Side effects after the commit.** Notifications and file deletes go in `BackgroundTasks` or run after
  `db.commit()`, so a rollback never leaves a message sent for work that didn't happen.
- **Code decides what code can decide.** An agent picks a document's type; the workflow decides from that
  type whether the classifier runs.
- **Automated output that changes the books is a proposal.** The step that computes it shows it in the state;
  a separate step the user calls (`post_market_adjustments(account_codes)`) applies exactly what they
  approved, after validating it against the current proposal. Users fix upstream mistakes before an
  automatic entry can hide them.
- **Model calls never hold the session.** A step that runs many agent calls first does all its database
  work in order and commits, then runs the calls concurrently under an `asyncio.Semaphore`, then saves the
  results in order.
- **Long steps stream.** A step that takes more than a few seconds is an async generator yielding progress
  dicts (document its event shapes in the docstring); the route wraps them as SSE.

The routes stay one line of work each:

```python
router = APIRouter(prefix="/periods/{period_id}/close", tags=["close"],
                   dependencies=[Depends(get_current_user_id)])


@router.get("")
async def get_close_state(db: DbSession, period: ExistingPeriod) -> CloseState:
    return await close.get_state(db, period)


@router.post("/reconcile")
async def reconcile(db: DbSession, period: OpenPeriod) -> CloseState:
    try:
        await close.reconcile(db, period)
    except close.CloseError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return await close.get_state(db, period)
```

Put a module docstring at the top of the workflow file listing every step in order, what it does, and where
it commits. It's the map the next reader needs.

## Schemas and models

- `schemas/<area>.py` holds `<Thing>Create`, `<Thing>Update` and `<Thing>Read`. `Read` schemas set
  `model_config = ConfigDict(from_attributes=True)` so routes can `model_validate` an ORM row.
- Money is `Decimal` end to end: `Numeric(15, 2)` columns, `Decimal` in code, a string in JSON. Never float.
- Models declare tables only: columns, constraints, indexes, relationships. No business methods.
- **Keep the machine's answer next to the human's.** Where a model suggests a value the user may change,
  store the first suggestion in its own columns (`ai_account_code`, `ai_confidence`, `ai_model`), written
  once and never overwritten, apart from the live value. That's what you measure the model against later.

## Tests

- **Postgres, like prod, but never the dev database.** `conftest.py` points `DATABASE_URL` at a test database
  (`TEST_DATABASE_URL`) before the app is imported, so even the app's own engine can't reach real data.
  Create the schema once per run and empty every table after each test.
- **Blank the secrets before the app loads** (`conftest.py` sets the model key and `LOGFIRE_TOKEN` to `""` at
  the top), so tests never call a model or send traces whatever `.env` holds.
- **`pydantic_ai.models.ALLOW_MODEL_REQUESTS = False`**, so a test that forgets to stub an agent fails
  instead of calling a provider.
- **Fake external services with autouse fixtures**: an in-memory storage bucket, a `TestModel` for every
  agent service.
- **Route tests use an `AsyncClient`** on the app, with `get_db` and `get_current_user_id` overridden.
- **Logic in service tests; HTTP mapping in route tests** (status codes, details, shapes).
- **Workflow tests walk the steps**: each step refuses when its guard fails, `get_state` moves on when it
  succeeds, and running a step twice changes nothing the second time.
- **A test lists every route from `app.openapi()["paths"]`** and checks each needs a token. Read the schema,
  not `app.routes`: FastAPI 0.168 keeps included routers nested.

## Tooling

- **ruff in CI**: `select = ["E", "F", "I", "UP", "B"]`, isort with `known-first-party = ["app"]`, and
  `Depends`, `Query` and the like under `flake8-bugbear.extend-immutable-calls` so B008 doesn't flag them.
- **`ruff format`**, adopted in one formatting-only commit; then turn on E501.
- **pyright in CI**, starting in basic mode. The code leans on types (`Annotated` dependencies, return types as
  response models), and a wrong one otherwise only fails at runtime.
- **CI runs** `uv sync --locked`, `alembic upgrade head`, `alembic check`, the linters, then `pytest -rs`
  against a Postgres service, so a skipped database test is visible.
- **Declare the extras you use** (e.g. `pydantic-ai-harness[skills]`). Don't rely on another package
  installing a dependency for you.

## Starting from scratch

1. `core/config.py`, `core/logging.py`, `core/tracing.py`, then `main.py` with the lifespan and `/api` router.
2. `databases/session.py`, `dependencies/db.py`, `routes/health.py`.
3. Alembic, a test database and `conftest.py`, then the first model, schema, service and route, with tests.
4. Auth: `services/auth.py`, `dependencies/auth.py` (`CurrentUserId`), and the every-route-needs-a-token test.
5. Middleware: client, request id, security headers.
6. Tooling: ruff (lint and format), pyright, and CI running them with the tests and `alembic check`.
7. Workflows when a process has ordered steps; agents following [agents.md](agents.md).

## Fixing up an existing repo

Do these in order and keep the tests passing after each. Snapshot `app.openapi()` first and compare after
every step: paths, parameters, bodies and responses should not change.

1. **Tests first.** Point them at their own database, blank the secrets, block model requests. A refactor
   without a safety net is a rewrite.
2. **`main.py` and `core/`**: setup at import time, `get_settings()` everywhere, pure ASGI middleware, health
   check in its own module, every route under `/api`.
3. **Dependencies**: empty `dependencies/__init__.py`; one `Existing<Thing>` alias per path resource; guards
   as dependencies.
4. **Thin routes**: move every query, loop and rule into a service. Grep `app/routes/` for `select(`,
   `db.execute`, `db.add` and `for `; there should be none left.
5. **Transactions**: services flush and never commit; one commit per request. Grep `app/services/` for
   `commit(`.
6. **Rows out of services**: services return rows; routes `model_validate`. Drop `response_model=`; add router
   prefixes.
7. **Workflows**: find logic that tracks "which step are we on" (status columns, flags, frontend-only rules).
   Move it into `workflows/<name>.py` with a derived `get_state`, one function per step, and guards shared
   between the state and the step. Remove the stored step once nothing reads it.
8. **Agents**: follow [agents.md](agents.md).
9. **Tooling**: ruff, then pyright, then `alembic check`, in CI.
10. **Separately, later**: exception classes named per case, timezone-aware timestamps (a migration),
    `ruff format` in a commit of its own.

### Smells to grep for

| Smell | Where it belongs |
|---|---|
| `select(` / `db.execute` in a route | A service |
| `db.commit()` in a service | The route or workflow step |
| `from fastapi` in a service | Raise a service exception; the route maps it |
| `HTTPException` in a dependency-free helper | A service exception |
| `response_model=` beside a return annotation | Just the annotation |
| `BaseHTTPMiddleware` | Pure ASGI middleware |
| A module-level `settings = Settings()` | `get_settings()` |
| A `current_step` / `stage` column | A derived `get_state` |
| `asyncio.gather` over calls that take `db` | Sequential DB work, then concurrent work without a session |
| `float` for money | `Decimal` |
