# How this app builds its backend

A reference for laying out a FastAPI + async SQLAlchemy backend the way this repo and `~/Projects/webapp`
do, so other repos can copy it. It covers both starting from scratch and fixing up an existing repo. Agents
have their own guide: [agents.md](agents.md). Checked against FastAPI 0.168, SQLAlchemy 2.0 and Pydantic 2.

Where this repo and webapp differ, the better way is the rule here, and [Where the repos stand](#where-the-repos-stand)
lists what each one still has to do.

## Layout

| Folder | Holds | Rule |
|---|---|---|
| `app/main.py` | The app, its middleware, the `/api` router, the lifespan | Wiring only. No routes, no logic. |
| `app/core/` | Settings, logging, tracing, middleware, small shared helpers | Knows nothing about routes, models or services. |
| `app/databases/` | The engine and `SessionLocal` | One engine per process. |
| `app/dependencies/` | `Depends()` factories: `DbSession`, `CurrentUserId`, `Existing<Thing>` | Resolve request inputs; turn "missing" into a 404 before the handler runs. |
| `app/routes/` | One `APIRouter` per resource | Thin: one service call, errors to HTTP, rows to schemas. |
| `app/workflows/` | One file per multi-step workflow (`close.py`): its state, the order of its steps, their guards and commits | Everything specific to the workflow lives in its file; services hold only logic other code also uses. |
| `app/services/` | All the logic: queries, writes, maths, running agents | Plain async functions taking `db` first. No FastAPI imports. |
| `app/schemas/` | Pydantic request and response models | The HTTP contract. Never merged with `models/`. |
| `app/models/` | SQLAlchemy ORM classes | Tables only. |
| `app/agents/`, `app/tools/`, `app/skills/` | Pydantic AI agents | See [agents.md](agents.md). |

The flow of one request: middleware → route → dependencies (`DbSession`, `CurrentUserId`,
`ExistingPeriod`) → one service function → ORM rows back → route validates them into a response schema.
A workflow route calls the workflow instead (routes → workflows → services): `routes/close.py` calls one
step of `workflows/close.py`, which commits, then returns `close.get_state`.

## `main.py`

```python
settings = get_settings()
setup_logging(settings.log_level)
setup_tracing(settings)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_default_models()  # before any request: loading in a thread stalled on Render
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
  imports are kept too. `setup_logging` is safe to call twice.
- **Close what you opened in the lifespan**: the engine, HTTP clients, then flush traces.
- **Warm slow things in the lifespan**, such as building the model, so the first request doesn't pay for it.
- **Every route lives under `/api`.** The frontends send `/api/*` to the backend (Vite's proxy locally, a
  Render rewrite when deployed), so the browser only calls its own origin and there is no CORS.
- **Import route modules by name** (`from app.routes import accounts, health, ...`), not with aliases.
- **`telemetry={"exclude": is_health_check, "logs": False}`** (FastAPI 0.168+): FastAPI traces requests
  itself. Skip the health check, which Render calls every few seconds, and leave out FastAPI's logs, whose
  error messages can hold personal details.
- **`if __name__ == "__main__"` runs uvicorn** with `reload=settings.reload`, so `python -m app.main` reloads
  only when `RELOAD=true` is in `.env`. Deploys run `uvicorn app.main:app` directly.

## `core/`

| File | What it does |
|---|---|
| `config.py` | `Settings(BaseSettings)` and a cached `get_settings()` |
| `logging.py` | `setup_logging(level)`: console and a rotating `backend/logs/app.log` |
| `tracing.py` | `setup_tracing`, `is_health_check`, `flush_tracing` (Logfire) |
| `client.py` | `ClientMiddleware`: which app sent the request (`X-Client-Platform`, `X-Client-Version`) |
| `request_id.py` | `RequestIdMiddleware`: an id per request, echoed as `X-Request-Id` |
| `security.py` | `SecurityHeadersMiddleware`: `nosniff`, `DENY` framing, `no-referrer` |
| `money.py` | Domain helpers that several services share (this repo only) |

### Settings

```python
class Settings(BaseSettings):
    """App settings, read from environment variables and backend/.env."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env", extra="ignore"
    )

    app_name: str = "personal-finance-ai"
    log_level: str = "INFO"
    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = False
    database_url: str = "postgresql://localhost:5432/finance"
    pydantic_ai_gateway_api_key: SecretStr | None = None
    ...


@lru_cache
def get_settings() -> Settings:
    return Settings()
```

- **Always `get_settings()`**, never a module-level `settings` imported everywhere. Tests replace it with
  `monkeypatch.setattr(module, "get_settings", ...)` or `Settings(_env_file=None, ...)`.
- **Give `env_file` an absolute path** so the app finds `.env` from any working directory, and
  `extra="ignore"` so script-only keys in the same file don't break it.
- **`SecretStr` for every secret.** A blank `SecretStr("")` is falsy, so `if not settings.x:` covers unset and
  blank alike.
- **Group with a comment per group**: app, server, database, each external service. Say what each value is
  for and what happens when it's unset.
- **Document every key in `.env.example`.**

### Logging

- One format, with the client and the request id on every line:
  `%(asctime)s %(levelname)-8s %(name)s [%(client)s %(request_id)s]: %(message)s`. A filter fills both from
  context variables the middleware sets, so services just call `logging.getLogger(__name__)`.
- The file handler rotates at 10 MB and keeps 5 files. Attach it to uvicorn's loggers too, because they don't
  propagate to the root logger.
- Drop health-check access lines; they drown everything else.

### Tracing

- `setup_tracing` does nothing without `LOGFIRE_TOKEN`, so local runs and tests never send traces.
- Instrument agents with `include_content=False`. Traces show steps, timings and tokens, not what users or
  models said.

### Middleware

- **Write pure ASGI middleware** (a class with `__call__(scope, receive, send)`), not `BaseHTTPMiddleware`.
  It doesn't buffer streaming responses or break context variables. Add response headers by wrapping `send`
  and editing the `http.response.start` message with `MutableHeaders(scope=message)`.
- **Never trust a header for access or behaviour.** The client and request-id headers are checked against a
  short pattern and used only to label logs and traces, so a caller can't forge or break a log line.
- The last `add_middleware` call is the outermost.

## Database

`app/databases/session.py` creates one async engine and `SessionLocal = async_sessionmaker(engine,
expire_on_commit=False)`. `app/dependencies/db.py`:

```python
async def get_db() -> AsyncIterator[AsyncSession]:
    """Yield one session per request. Services flush; the route handler calls `await db.commit()` once to save changes."""
    async with SessionLocal() as session:
        yield session


# Use in a route as: async def handler(db: DbSession): ...
DbSession = Annotated[AsyncSession, Depends(get_db)]
```

- **Every route gets its session from `DbSession`.** Nothing in a request opens `SessionLocal` itself.
- **One request, one transaction.** Services flush; the route commits once, after every service call has
  succeeded. If anything raises, the session closes without committing and nothing is saved. A step that
  has to keep part of its work (ingest saving each document as it goes) commits per unit and uses a
  savepoint (`async with db.begin_nested():`) so a failure undoes only that unit.
- **Remove stored files after the commit.** A service that deletes rows with files behind them returns the
  storage keys; the route commits, then removes the files. A failed commit then never leaves a row pointing
  at a missing file.
- **Open `SessionLocal` only for work that outlives the request**, such as a background task sending push
  notifications, because the request's session is closed by then.
- **Keep `DATABASE_URL` a plain `postgresql://` URL** and add the async driver in code, so `psql` and other
  tools can use the same value.
- **Store timestamps with the timezone**: `DateTime(timezone=True), server_default=func.now()`. (This repo
  still has some columns without it; fixing them needs a migration.)

## Dependencies

`dependencies/__init__.py` stays empty. Each module holds one kind of dependency and exports an `Annotated`
alias, so routes take it as a typed parameter:

```python
# app/dependencies/period.py
async def existing_period(period_id: uuid.UUID, db: DbSession) -> Period:
    """Look the `{period_id}` up before the handler runs, so a bad id is a plain 404."""
    period = await period_service.get_period(db, period_id)
    if period is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Period not found")
    return period


ExistingPeriod = Annotated[Period, Depends(existing_period)]


async def open_period(period: Annotated[Period, Depends(existing_period)]) -> Period:
    """The period, refused with a 400 if it's closed: a closed period can't be changed."""
    if period.status == "closed":
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Period is closed; reopen it to make changes")
    return period


OpenPeriod = Annotated[Period, Depends(open_period)]
```

- **Load a path resource in a dependency** (`ExistingPeriod`, webapp's `ExistingSession`) when several routes
  need it. The 404 then happens before the handler, and before a streaming response starts.
- **Guards are dependencies too.** Every route that changes a period's data takes `OpenPeriod` (or
  `dependencies=[Depends(open_period)]` when it doesn't need the row). Services don't check the status.
- **Auth is a dependency too**: `CurrentUserId` verifies the bearer token. Put it on the router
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
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    await db.commit()
    return AccountRead.model_validate(account)
```

- **One service call per handler.** A handler takes its inputs (`DbSession`, `Existing<Thing>`, the body,
  query parameters), calls one service function, maps the service's exceptions to `HTTPException`, commits
  if it wrote, and returns. No queries, loops or business rules.
- **The return annotation is the response model.** Don't also pass `response_model=`; two declarations
  drift apart. Use `response_model=` only when a handler returns something other than what should be sent.
- **Convert rows in the route**: `AccountRead.model_validate(account)`. The response shape is part of the
  HTTP contract, so it belongs with the route.
- **`prefix=` on the router** when all its routes share a leading path, such as `/accounts` or
  `/periods/{period_id}/reconcile`. Paths in the decorators are then short (`""`, `"/{account_code}"`).
- **A streaming route keeps only the HTTP framing** (the generator that formats events). The work is in a
  service generator.
- **The health check is its own module**, `routes/health.py`, with `include_in_schema=False`. Keep it cheap
  and don't query the database: Render restarts an unhealthy service, and a restart won't fix a database
  outage. If you want to watch the database, add a separate endpoint for monitoring.
- **Endpoints that spend model tokens** (chat turns, parsing, analysis) need a cap once more than one person
  can call them. A usage cap per user per day fits better than per-request rate limiting.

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
    logger.info("Created account %d (%s)", account.account_code, account.account_name)
    return account
```

- **`db: AsyncSession` first**, then the inputs. One module per area (`account.py`, `period.py`), named in
  the singular.
- **Return ORM rows or plain domain objects** (dataclasses), not response schemas. A service then serves a
  route, a script and an agent tool alike. Services may take request schemas as input.
- **The exception: a page built from many queries** (dashboard, statements, a period's detail page). Its
  service may assemble and return the response schema, because the assembly *is* the logic.
- **No FastAPI imports.** Say what went wrong with an exception class defined in the service, and let the
  route choose the status code. Name each one for its case (`AccountExistsError`, `PeriodNotFound`) rather
  than one catch-all per area, so a route can tell a 404 from a 409 by type. (This repo still has some
  catch-alls such as `PeriodError`.) "Not found" may also be a `None` return when the caller expects it.
- **The service flushes, the caller commits.** A write ends with `await db.flush()` (and `db.refresh` when
  the caller needs server defaults), so services compose into one transaction. Only a background task that
  opens its own session (`apns.notify_user_background`) commits in a service. A failure raises and leaves
  recording it to the caller: e.g. `close.ingest` undoes the document's savepoint, calls
  `document.mark_parse_failed`, commits.
- **Agents run here**: the service builds the prompt and calls `agent.run(prompt,
  model=get_model(AGENT_MODEL))`. See [agents.md](agents.md).
- **Avoid import cycles** by keeping lookups that agent tools use in their own service module, apart from the
  service that runs the agent.

## Schemas and models

- `schemas/<area>.py` holds `<Thing>Create`, `<Thing>Update` and `<Thing>Read`. `Read` schemas set
  `model_config = ConfigDict(from_attributes=True)` so routes can `model_validate` an ORM row.
- Money is `Decimal` end to end: `Numeric(15, 2)` columns, `Decimal` in services, a string in JSON.
- Models declare tables only: columns, constraints, indexes, relationships. No methods with business rules.

## Tests

- **Postgres, like prod, but never the dev database.** `conftest.py` sets `DATABASE_URL` to a test database
  (`finance_test`, or `TEST_DATABASE_URL`) before the app is imported, so even the app's own engine can't
  reach local data. The schema is created once per run and every table is emptied after each test. Tests that
  run on the dev database write into it, and pass or fail depending on what's already there.
- **Blank the secrets before the app loads** (`conftest.py` sets `PYDANTIC_AI_GATEWAY_API_KEY` and
  `LOGFIRE_TOKEN` to `""` at the top), so tests never call a model or send traces, whatever `.env` holds.
- **`pydantic_ai.models.ALLOW_MODEL_REQUESTS = False`**, so a test that forgets to stub an agent fails
  instead of calling a provider.
- **Fake external services with autouse fixtures**: an in-memory storage bucket, a `TestModel` for every
  agent service.
- **Route tests use an `AsyncClient`** on the app, with `get_db` and `get_current_user_id` overridden.
- **Test the logic in service tests**; route tests check the HTTP mapping: status codes, details, shapes.
- **A test lists every route from `app.openapi()["paths"]`** and checks each one needs a token. Read routes
  from the schema, not `app.routes`: FastAPI 0.168 keeps included routers nested.

## Tooling

- **Lint with ruff in CI**: `select = ["E", "F", "I", "UP", "B"]`, isort with `known-first-party = ["app"]`,
  and FastAPI's `Depends`, `Query` and the like listed under `flake8-bugbear.extend-immutable-calls` so B008
  doesn't flag them.
- **Format with `ruff format`**, adopted in one formatting-only commit, then turn the line-length rule (E501)
  on. Until then, formatting drifts file by file.
- **Type-check with pyright in CI**, starting in basic mode. The code leans on types (`Annotated`
  dependencies, return types as response models), and a wrong one otherwise only fails at runtime.
- **CI runs** `uv sync --locked`, `alembic upgrade head`, `alembic check` (models and migrations match), the
  linters, then `pytest -rs` against a Postgres service, so a skipped database test is visible.
- **Declare the extras you use**, e.g. `pydantic-ai-harness[skills]` (which brings in `pyyaml`) for
  `Skills`. Don't rely on another package installing a dependency for you.

## Where the repos stand

| Rule | personal-finance-ai | webapp |
|---|---|---|
| Separate test database | Done | Not yet: tests run on the `webapp` dev database |
| `env_file` as an absolute path | Done | Not yet: `env_file=".env"`, so starting outside `backend/` ignores it |
| Request id and security headers | Done | Not yet |
| ruff in CI | Done | Not yet: no ruff config or dependency, no backend lint step |
| `ruff format` | Not yet (E501 ignored) | Not yet |
| pyright | Not yet | Not yet |
| Timezone-aware timestamps | Not yet: some columns lack it | Done |
| Exceptions named for each case | Partly: some catch-alls such as `PeriodError` | Done |
| `pydantic-ai-harness[skills]` declared | Not yet | Done |
| Route skill matches this guide | n/a | Not yet: `add-api-route` allows `response_model` |

## Starting from scratch

1. `core/config.py`, `core/logging.py`, `core/tracing.py`, then `main.py` with the lifespan and `/api` router.
2. `databases/session.py` and `dependencies/db.py`; `routes/health.py`.
3. Alembic, then the first model, schema, service and route, with tests for each.
4. Auth: `services/auth.py` and `dependencies/auth.py` (`CurrentUserId`), and a test that every route needs
   a token.
5. Middleware as needed: client, request id, security headers.
6. Tooling: ruff (lint and format), pyright, and CI running them with the tests and `alembic check`.
7. Agents: follow [agents.md](agents.md).

## Fixing up an existing repo

Do these in order and keep the tests passing after each. Snapshot `app.openapi()` before you start and
compare it after: the paths, parameters, request bodies and responses should not change.

1. **`main.py` and `core/`**: move setup out of the lifespan, add `app_name` and `reload` to settings, swap
   `BaseHTTPMiddleware` classes for pure ASGI ones in `core/`, move the health check to `routes/health.py`.
2. **Dependencies**: empty `dependencies/__init__.py`; give each `get_<thing>_or_404` an `Existing<Thing>`
   alias in its own module.
3. **Thin routes**: move every query, loop and rule into a service. Grep `app/routes/` for `select(`,
   `db.execute` and `db.add`; there should be none left. `db.commit` belongs in routes (see Database).
4. **Rows out of services**: services return rows; routes `model_validate`. Only multi-query page services
   still return schemas.
5. **Route declarations**: drop `response_model=`, add router prefixes.
6. **Agents**: follow [agents.md](agents.md): no base module, services call `agent.run`, tools and skills
   in their own folders.
7. **Tests and tooling**: point the tests at their own database; add ruff, then pyright, to CI.
8. **Later, separately**: exception classes named for each case, and timezone-aware timestamp columns (a
   migration). Adopt `ruff format` in a commit of its own.
