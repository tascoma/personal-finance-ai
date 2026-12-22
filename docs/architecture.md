# Architecture

Personal finance app with a double-entry bookkeeping core, an LLM pipeline that
turns uploaded statements into journal entries, and three clients: a React web
app, a native iOS app, and the FastAPI docs UI (non-prod only).

## System overview

```
┌─────────────┐   ┌──────────────┐
│  React SPA  │   │  iOS (Swift) │
└──────┬──────┘   └──────┬───────┘
       │  HTTPS / JSON           │
       └────────────┬────────────┘
                     ▼
            ┌──────────────────┐
            │   FastAPI app     │   Render web service (native Python)
            │ routes/workflows/ │   stage: main, after CI passes
            │  services         │
            │  agents (Pydantic-│   prod: deployed by hand
            │  AI + Claude)     │
            └─────────┬─────────┘
                       │ asyncpg
                       ▼
            ┌──────────────────┐        ┌────────────────┐
            │ Supabase Postgres │        │ Claude Haiku    │
            │ (schema owned by  │        │ (via Pydantic   │
            │  Alembic)         │        │  AI Gateway)    │
            └──────────────────┘        └────────────────┘
```

The React SPA is a separate Render static site per environment. It rewrites
`/api/*` to that environment's backend, so the browser talks to a single
origin; the iOS app calls the backend URL directly.

## Backend (`backend/`)

Layering is strict and one-directional: **routes → workflows → services → models / agents**.
The patterns behind it, written to be reused in other repos, are in
[backend.md](backend.md) and [agents.md](agents.md).

- `routes/` — one `APIRouter` per resource (`accounts`, `chat`, `close`, `dashboard`,
  `device_tokens`, `documents`, `health`, `journal`, `ledger`, `periods`,
  `reconciliation`, `search`, `statements`, `terms`, `transactions`). Routes only translate HTTP ↔ Pydantic schemas
  and map `AuthError`/`AgentError` to status codes — no business logic.
- `services/` — the actual business logic (`journal.py`, `period.py`,
  `reconciliation.py`, `classify.py`, `parse.py`, `apns.py`,
  etc.), operating on SQLAlchemy models via an injected `AsyncSession`.
- `workflows/` — one file per multi-step workflow. `close.py` takes a month
  from uploaded documents to closed: `get_state` works out the current step
  and what's blocking it from the data, and one function per step (ingest,
  post, balances, reconcile, market adjustments, finish) owns its guards and
  commit. Routes in `routes/close.py` under `/periods/{id}/close`; each returns
  the new `CloseState`.
- `models/` — SQLAlchemy 2.0 ORM classes: `Account`, `Period`, `Document`,
  `RawTransaction`, `JournalEntry`/`JournalLine`, `StatedBalance`,
  `Reconciliation`, `Term`, `DeviceToken`, `ChatSession`/`ChatMessage`.
- `schemas/` — Pydantic v2 request/response models. Never merged with `models/`.
- `dependencies/` — `Depends()` factories: `db.py` (`DbSession`), `auth.py`
  (`CurrentUserId`), `period.py` (`ExistingPeriod`, a 404 for an unknown period;
  `OpenPeriod`, a 400 for a closed one), `chat.py` (`ExistingChat`).
- `core/` — laid out like `~/Projects/webapp`: `config.py` (env-driven
  `Settings`), `logging.py` (`setup_logging()`, called when `main.py` loads),
  `tracing.py` (Logfire), `client.py` (which app sent the request),
  `request_id.py`, `security.py` (response headers), plus `money.py`.
- Routes are thin: one service call, service exceptions mapped to HTTP errors.
  Services return ORM rows or domain objects, and routes turn them into
  response schemas with `model_validate`; pages built from many queries are
  the exception, built by the service. Return annotations, not
  `response_model=`, declare the response.

### Request pipeline

`SecurityHeadersMiddleware` → `RequestIdMiddleware` → `ClientMiddleware` →
routed handler (pure ASGI middlewares, so streaming responses pass through
untouched). Every route is under `/api`; the browser calls its own origin
(Vite's proxy locally, a Render rewrite when deployed), so there's no CORS.
Every request gets an `x-request-id` (client-supplied if it's a short
alphanumeric id, otherwise minted), stored in a `ContextVar` and included in
every log line for that request, then echoed back in the response header. Log
lines also carry the client (`X-Client-Platform` / `X-Client-Version`, as in
webapp), or `-` when a client doesn't send them. FastAPI's own request tracing
skips `/api/health`.

### Auth

Supabase Auth. The web app (`supabase-js`) and iOS (`supabase-swift`) sign in
with Supabase and send its access token as `Authorization: Bearer`. The backend
only checks it: `services/auth.py` verifies the signature against the project's
public keys (JWKS, ES256/RS256 only) plus `aud`, `iss`, `exp` and `sub`, and
`CurrentUserId` / `get_current_user_id` (in `dependencies/auth.py`) protects
every route but `/api/health`. No passwords or tokens are issued or stored here.

**Single-user model.** Sign-ups are off in each Supabase project and the one
user is added by hand (Authentication → Users). Resource tables have no `user_id` and the
backend connects with full DB privileges (no Postgres RLS) — everything is
implicitly owned by that one account. This is deliberate, not an oversight:
adding real multi-user support requires retrofitting `user_id` + ownership
filters (ideally RLS-backed) on every resource table *before* registration is
ever opened up, or it's an IDOR waiting to happen.

## Data model (double-entry accounting)

- **`accounts`** — chart of accounts (`account_code`, `account_type` ∈
  Asset/Liability/Equity/Income/Expense/Memo Asset*, `normal_balance`).
- **`periods`** — a month-like accounting period, `open` or `closed` (a
  closed period can't be changed until it's reopened), the unit that documents/transactions/entries
  belong to and that the close wizard operates on.
- **`documents`** — an uploaded statement/paystub, tied to a period and a
  `source_account_code`, with a `parse_status`. The file itself is in the
  project's private Storage bucket under `storage_key`
  (`{period_id}/{document_id}{ext}`, see `app/services/storage.py`); manual
  documents have none.
- **`raw_transactions`** — line items extracted from a document before
  posting, carrying a classifier-suggested account + confidence.
- **`journal_entries` / `journal_lines`** — the posted, balanced double-entry
  records. Every entry's lines must net to zero.
- **`stated_balances`** — the balance an account *should* have per an external
  statement, used as the reconciliation target.
- **`reconciliation`** — computed vs. stated balance comparison per
  account/period, drives the close workflow.
- **`terms`** — private names and account numbers removed from every prompt
  (see "Scrubbing" below). Numbers are stored as digits; card numbers are
  refused.
- **`chat_sessions` / `chat_messages`** — the assistant's chats. A session keeps
  the agent's whole pydantic-ai conversation as JSON, reloaded each turn; the
  messages are what the user sees. Deleting a session deletes its messages.
- **`device_tokens`** — APNs push registration. Users live in Supabase Auth,
  not in this schema.

Deleting a period cascades through the period's rows (documents → raw
transactions → journal entries/lines → stated balances → reconciliation); see `services/period.delete_period` and its regression test in
`backend/tests/test_periods.py`.

### Posting rules

- `paystub` and `mortgage_statement` documents post as **one balanced journal
  entry per document** (debit each component line, credit the source account
  for the total).
- `bank_statement`, `credit_card`, and `investment` documents post **one
  2-line entry per transaction**.
- The grouping logic lives in `journal.post_period`; new "compound" document
  types are added there.

## Agent pipeline (`app/agents/`)

Each agent module declares only a plain `Agent(name=..., output_type=...,
instructions=...)` named `<name>_agent`, plus deps, toolsets and skills for
the agents that use them: classifier, reconciliation and chat (conventions in
`docs/agents.md`).
Services build the prompt and call `agent.run(prompt,
model=get_model(AGENT_MODEL))` themselves (the router, which only the close
uses, runs from `workflows/close.py`); routes never run agents. Toolsets
live in `app/tools/` and skills in `app/skills/`. Agents are built without a
model, so every agent uses the same model (`gateway/anthropic:claude-haiku-5-5`)
through Pydantic AI Gateway, and importing an agent never needs a key. The
model is built once at startup (`load_default_models()`). Agent runs are
traced to Logfire when `LOGFIRE_TOKEN` is set, without prompt or reply
content (`app/core/tracing.py`).
Services whose routes report agent failures (classify, the close workflow,
reconciliation) wrap them as `AgentError`, so route handlers catch that one
narrow type instead of bare `Exception` — internal exception text never
reaches clients (mapped to a generic 502).

Flow, run by `close.ingest` in `workflows/close.py`:

1. **`router`** — given a batch of pending documents (filename,
   extension, short content peek) and the chart of accounts, resolves each
   document's type (`paystub` / `bank_statement` / `credit_card` /
   `investment` / `mortgage_statement` / `opening_balances`) and, where
   confidently identifiable, its `source_account_code`. Returns `null` rather
   than guessing.
2. **Type-specific extractors** — `statement.py` (bank/credit card/
   investment), `paystub.py`, `mortgage.py` — pull structured line items out
   of the document content. CSV/XLSX exports are mapped in code by header
   aliases; `schema_mapper` only names the columns when the headers aren't
   recognised, and never reads amounts.
3. **`classifier`** — assigns a suggested expense/income account + confidence
   to each extracted raw transaction. Before it runs, code matches history: a
   row whose description (whitespace and case ignored) was posted in other
   periods, always to one account, gets that account at confidence 0.95 and
   never reaches the model. For the rest, the `past_classifications` tool
   (`app/tools/history.py`) shows how similar descriptions were posted before
   (history loaded and scrubbed once per run by `services/history.py`), and
   the `classify-transaction` skill gives the order to decide in: history,
   transfers between your own accounts, refunds, then categories.
   The first suggestion a row gets, from history or the model, is also kept
   in `ai_account_code`, `ai_confidence` and `ai_model` (`history` or the
   model name) and never overwritten, so editing the account doesn't erase
   what the AI said. Posted rows where `ai_account_code` equals the posted
   account give the classifier's live accuracy.
4. **`reconciliation`** agent — assists reconciling computed vs. stated
   balances during period close. Its tools: `app/tools/ledger.py`
   reads each gap account's journal lines, unposted statement rows and the
   documents uploaded for it (scrubbed, read-only, scoped to the period by
   deps), and the `reconcile-gap` skill in `app/skills/` lists the causes to
   check, a missing or unparsed statement first. `close.reconcile` runs it
   when a non-investment account has a gap and returns the analysis with
   the new state. A gap on an investment account is not analysed or posted:
   it's proposed as a market adjustment in `CloseState.market_review`, and
   `POST /close/market-adjustments` posts only the accounts the user approves.
   Nothing an agent produces is posted without the user's approval.

The **`chat`** agent (the assistant, `docs/plans/assistant.md`) is separate from
this flow. `services/chat.py` streams one turn at a time and
`POST /api/chat/sessions/{id}/messages` sends it as server-sent events:
`delta`s and `tool`s (the lookup it's making), then `done` with the saved turn,
or `error`, in which case nothing is saved. `chat_errors.py` turns a failed run
into a message for the user. Its read tools (`app/tools/books.py`)
return small results from `services/books.py`, which takes its figures from the
same functions as the Statements page and scrubs and masks every text, and the
`answer-from-the-books` skill says which tool answers what. With the `chart-of-accounts`
skill it can propose a new account (`suggest_account` works out the code). Its one
write, `create_account` (`app/tools/changes.py`), needs approval: the run pauses, the
reply carries a card (`chat_messages.changes`), and `POST /api/chat/sessions/{id}/decisions`
resumes the run. The change is committed with the reply, or not at all. Names with an alias
are masked in the user's message too, and restored in the reply as it streams. A small `title` agent names each chat from its first message.

Statements also fill in balances: a bank export's running balance on its last
row in the period, and a mortgage statement's outstanding principal, are saved
as `documents.statement_balance`, and the Balances step suggests them (ahead
of last month's balance carried forward). The bank's exports leave their
`Balance` column empty, so in practice the mortgage is the only statement that
supplies one.

Untrusted text (statement/paystub content, transaction descriptions) flows
into these prompts, but outputs stay structured Pydantic, and any value that
gets acted on (e.g. an account code) is validated against the DB before use —
see `services/classify.py`.

### Scrubbing

Every piece of text bound for a model goes through `scrub.for_llm(text, kind)`
(`app/services/scrub.py`): document text, router peeks, table samples,
descriptions and filenames. There is no switch to turn it off. The database
keeps the original text; only the prompt is scrubbed.

- **Detection first.** Deterministic rules, no model: card numbers (Luhn),
  SSNs, labelled and long account numbers, emails, phones, addresses, names
  after P2P rails or person labels (`Borrower:`…), the name on the line above
  a mailing address, and broken mail-merge fields. Account names are passed
  as `keep_terms` so the router can still match institutions; the last 4 of a
  number is kept for the same reason.
- **Private terms second.** The `terms` table, edited on the Accounts page,
  is passed in as `redact_terms`. Values the rules were sure of (a labelled
  name, the name above an address, a short labelled account number) are
  saved there as `detected` during parsing, so they're caught everywhere
  afterwards. `scrub.py` itself has no database access.
- **Checking coverage.** `scripts/check_scrub.py PATH…` runs real documents
  through `for_llm` and lists what survived that could be personal. It prints
  to the terminal only.

## Frontend (`frontend/`)

React 18 + TypeScript + Vite. `src/api/` holds one typed client module per
resource (mirroring the backend routers), `src/pages/` holds page-level
components (`DashboardPage`, `PeriodsListPage`/`PeriodDetailPage`,
`CloseWizardPage`, `LedgerPage`, `StatementsPage`, `AccountsPage`,
`LoginPage`). The close wizard's step panels live in `components/close/`; the
wizard renders whatever `CloseState` the backend returns. `components/`,
`contexts/` (auth, toasts), `hooks/` and `utils/` are shared across pages. The
built app (`frontend/dist`) is a Render static site per environment that
rewrites `/api/*` to its backend.

## iOS (`ios/`)

SwiftUI + WidgetKit native client, Swift Charts for visualizations (no
third-party chart libs), URLSession networking. Its one package is
`supabase-swift`, for sign-in: `Core/Auth/AuthModel` follows the SDK's auth
events (the SDK keeps the session in the Keychain and refreshes it), and
`Core/Auth` also holds the biometric app lock and push registration.
`@DecimalString`/`@OptionalDecimalString` property wrappers
(`Core/Networking/JSONCoding.swift`) round-trip the backend's string-encoded
`Decimal` values — conversion to `Double` happens only at the chart boundary,
never in the models. Schemes select the backend and Supabase project per build
(Debug → local backend + staging Supabase, Staging → Render staging, Release →
Render prod). `project.yml` is the XcodeGen source of truth; the `.xcodeproj`
is generated and gitignored.

## Deployment topology

- **GitHub** (`tascoma/personal-finance-ai`) is the source of truth. CI
  (`.github/workflows/ci.yml`) runs on every pull request and push to `main`.
- **Render** runs four services in `oregon`, managed by the Blueprint in
  `render.yaml` (auto-sync off: approve each sync in Render; change settings in
  the file, not the dashboard). No Docker:
  - Backends use the native Python runtime with `rootDir: backend/`, built with
    `uv sync` and started with a single uvicorn worker. `personal-finance-ai-backend-stage`
    (free) deploys from `main` once CI passes and runs migrations in its build
    command; `personal-finance-ai-backend-prod` (starter) is deployed by hand and
    runs migrations in its `preDeployCommand`. Both health-check `/api/health`.
  - Frontends are static sites with `rootDir: frontend/` that rewrite `/api/*`
    to their backend. Staging deploys after CI; production by hand.
- **Postgres**, accessed via `asyncpg`. Schema is owned entirely by Alembic —
  never edit tables through the Supabase UI.
  - **Local** — Postgres 18 (Homebrew): `finance` for development,
    `finance_test` for the tests.
  - **Staging** — its own Supabase project (`aeuagjidcqhnestjlaxk`), used by
    the staging backend.
  - **Prod** — Supabase project `bupibumcqijqpsqisslg`, used by the prod
    backend.
  - Render's `DATABASE_URL`s are each project's session pooler URI (port 5432).
- **Supabase Storage** — uploaded documents, in a private bucket per project
  (`STORAGE_BUCKET`), reached only by the backend with S3 keys. Local
  development uses the staging bucket. `uv run python -m scripts.check_storage`
  tests the keys.
- **Pydantic AI Gateway** — every agent calls Claude Haiku 5.5 through it;
  requires `PYDANTIC_AI_GATEWAY_API_KEY`. Change the model in
  `app/agents/models.py`.
- **Pydantic Logfire** — agent-run traces when `LOGFIRE_TOKEN` is set.

## Security notes

- Security headers (`X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`) are applied to every response via
  `SecurityHeadersMiddleware`. HSTS comes from the prod frontend.
- API docs (`/docs`, `/openapi.json`) are served on the backend's own URL, as in
  webapp. They sit outside `/api`, so the frontends don't pass them on.
