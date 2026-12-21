# Personal Finance AI

A personal double-entry accounting system with an AI-powered document and transaction intelligence backend, a React web frontend, and a native SwiftUI iOS companion app. Upload bank statements, paystubs, and mortgage documents; let AI agents extract and classify transactions; then follow a structured monthly close workflow to maintain an accurate general ledger.

## Stack

### Backend
- **FastAPI** — async web framework with dependency injection
- **Pydantic AI** — structured LLM agent framework (Claude Haiku 5.5 through Pydantic AI Gateway)
- **Pydantic v2** — request/response schemas and settings via `BaseSettings`
- **SQLAlchemy 2.0** — async ORM with asyncpg driver (PostgreSQL / Supabase)
- **Alembic** — database schema migration management
- **Supabase Auth** — sign-in; the backend checks its tokens with **PyJWT**
- **uv** — dependency and virtual environment management

### Frontend
- **React 18** + **TypeScript** — component-based SPA
- **Vite** — dev server and build tool

### iOS app
- **SwiftUI** + **Swift Charts** — UI and dashboard visualisations
- **WidgetKit** — Home Screen widget (net worth + monthly cash flow)
- **LocalAuthentication** — Face ID / Touch ID app lock
- **APNs** — push notification when a month is ready to close
- **supabase-swift** — sign-in (Supabase Auth)
- **XcodeGen** — `ios/project.yml` is the source of truth; the `.xcodeproj` is generated. Min target iOS 17

## Platforms

External services this app depends on:

- **GitHub** (`tascoma/personal-finance-ai`) — source repository. GitHub Actions runs CI on every pull request and every push to `main`.
- **Render** — a native Python backend (no Docker) and a static frontend site per environment, all in `oregon`, declared in [`render.yaml`](render.yaml). See [Deployment](#deployment).
  - **Staging** — backend `personal-finance-ai-backend-stage` at https://personal-finance-ai-backend-stage.onrender.com, frontend `personal-finance-ai-frontend-stage`
  - **Production** — backend `personal-finance-ai-backend-prod` at https://personal-finance-ai-backend-prod.onrender.com, frontend `personal-finance-ai-frontend-prod`
- **Supabase** — managed PostgreSQL accessed via `asyncpg`, and Storage for uploaded documents. Schema is managed by Alembic (not Supabase's UI). Two projects:
  - **Staging project** (`aeuagjidcqhnestjlaxk`) — the Render staging backend's database and bucket. Local development uses its bucket too
  - **Prod project** (`bupibumcqijqpsqisslg`) — the Render prod backend's database and bucket
  - Local development and the tests run on local Postgres 18. Migrations reach staging when `main` deploys there, and prod when that commit is released
- **Pydantic AI Gateway** — every agent under `app/agents/` calls Claude Haiku 5.5 through the gateway; requires `PYDANTIC_AI_GATEWAY_API_KEY`. The model is chosen in `app/agents/models.py`
- **Pydantic Logfire** — traces of agent runs (steps, timing, tokens, cost) when `LOGFIRE_TOKEN` is set. Prompt and reply content is left out
- **PyPI** (via `uv`) and the **npm registry** — package sources used at build time

## Features

- **Authentication** — Supabase Auth, single user; the backend verifies the access token on every route but `/api/health`
- Upload and AI-parse bank/credit card statements, paystubs, and mortgage statements (PDF, CSV, XLSX)
- AI transaction classifier assigns account codes with confidence scores, after matching what history can settle in code; the AI's first suggestion is kept beside your final choice
- Double-entry journal with debit/credit constraints enforced at the DB level
- Six-step monthly close wizard: a month is `open` until you close it; a closed month can't be changed until it's reopened
- Reconciliation engine comparing computed book balances to stated bank balances; investment gaps are proposed as market adjustments for you to approve
- AI reconciliation analyzer surfaces likely gap causes and remediation steps
- Automatic closing entries to zero income/expense accounts and roll equity
- Financial statements: Balance Sheet, Income Statement, Cash Flow Statement
- Dashboard with net worth trends, top expense categories, and a retirement savings rate KPI (retirement contributions ÷ salary + bonus)
- Native iOS app: read-only Dashboard + Statements, Home Screen widget, Face ID lock, a push notification when a month is ready to close
- Per-request `x-request-id` correlation between client and server logs

## Getting started

### 1. Install dependencies

The Python project (`pyproject.toml`, `uv.lock`) lives in `backend/`:

```bash
cd backend
uv sync
```

### 2. Configure environment

```bash
cd backend
cp .env.example .env
```

Fill in `backend/.env`. Local development runs on local Postgres 18, which is the default `DATABASE_URL`:

```env
DATABASE_URL=postgresql://localhost:5432/finance
PYDANTIC_AI_GATEWAY_API_KEY=your-gateway-key
LOGFIRE_TOKEN=                       # optional; blank turns tracing off
SUPABASE_URL=https://<staging-ref>.supabase.co   # uploads go to the staging bucket
STORAGE_BUCKET=workflow-files       # the bucket's name in both Supabase projects
STORAGE_REGION=us-west-2
STORAGE_ACCESS_KEY_ID=               # Supabase → Storage → S3 Connection
STORAGE_SECRET_ACCESS_KEY=
```

Check the storage keys with `uv run python -m scripts.check_storage`. Staging and prod are separate Supabase projects; their variables are set on Render.

### 3. Create the database

```bash
brew install postgresql@18 && brew services start postgresql@18
createdb finance && createdb finance_test
cd backend
uv run alembic upgrade head
uv run python -m scripts.seed_accounts
```

Run `alembic upgrade head` again after pulling any schema changes. The seed script is safe to rerun. Tests use `finance_test` and skip the database tests when Postgres isn't running.

### 4. Run the backend

```bash
cd backend
uv run python -m app.main
```

Or directly with uvicorn:

```bash
cd backend
uv run uvicorn app.main:app --reload
```

The API starts at `http://127.0.0.1:8000`.

### 5. Run the frontend dev server

```bash
cd frontend
npm install   # first time only
npm run dev
```

The UI is served at `http://localhost:5173` and proxies API requests to the backend.

### 6. (Optional) Run the iOS app

The iOS app lives under [`ios/`](ios/) and uses XcodeGen, so the `.xcodeproj` is generated rather than checked in:

```bash
brew install xcodegen
cd ios
xcodegen
open PersonalFinanceAI.xcodeproj
```

Pick a scheme in Xcode to choose which backend to talk to:

| Scheme  | Backend |
| ------- | ------- |
| Debug   | `http://127.0.0.1:8000` (run the backend locally) |
| Staging | https://personal-finance-ai-backend-stage.onrender.com |
| Release | https://personal-finance-ai-backend-prod.onrender.com |

See [`ios/README.md`](ios/README.md) for sign-in with Supabase, the `@DecimalString` property wrappers used to round-trip backend money, widget setup, and push notification configuration.

### 7. Run tests

Tests run on the local `finance_test` Postgres database (or `TEST_DATABASE_URL`); the database tests are skipped when Postgres isn't running:

```bash
cd backend
uv run ruff check .
uv run alembic check   # models and migrations match
uv run pytest -rs

cd ../frontend
npm run lint
npm test
npm run build
```

CI (`.github/workflows/ci.yml`) runs the same commands.

## Deployment

| | Staging | Production |
|---|---|---|
| Deploys | Automatically, after CI passes on `main` | By hand |
| Backend | `personal-finance-ai-backend-stage` (free plan) | `personal-finance-ai-backend-prod` (starter plan) |
| Database | Supabase staging project | Supabase prod project |
| File storage | Staging project's bucket | Prod project's bucket |

Each environment has a native Python backend and a static frontend site. The static site serves the built React app and rewrites `/api/*` to its backend, so the browser stays on one origin. The iOS app calls the backend URLs directly.

### Release a change

1. Open a pull request into `main` and merge it once CI passes.
2. Staging deploys after CI passes again on `main`. Render deploys a service only when files in its folder (`backend/` or `frontend/`) changed.
3. Check the change on staging.
4. In Render, use **Manual Deploy → Deploy a specific commit** on the production services, with the commit you checked. If both changed, deploy the backend first.

Migrations run before the new code is live: in the build command on staging (the free plan has no pre-deploy command) and in the pre-deploy command on production. Keep them compatible with the version that is still running: add a column in one release, and remove the old one in a later release. Rolling back in Render doesn't undo a migration.

### Change Render settings

[`render.yaml`](render.yaml) describes all four services. Change settings there, not in the dashboard, where the next sync would overwrite them. Automatic syncing is off: after merging, review and approve the plan on the Blueprint in Render. Secret values (`sync: false`) are set in Render, never in the file.

## Authentication

Sign-in is Supabase Auth, one user per project: sign-ups are off, and the user is added by hand under Authentication → Users. The web app and iOS sign in with Supabase and send its access token as a Bearer token; the backend checks it against the project's public signing keys (`SUPABASE_URL`). Every route but `/api/health` needs one.

Locally, copy `frontend/.env.example` to `frontend/.env.local` and fill in the staging project's URL and publishable key.

## Monthly close workflow

A period is `open` or `closed`. The close wizard (`/periods/:id/close`) takes an open month from uploaded documents to closed in six steps. The backend's `workflows/close.py` decides which step the month is on and what's blocking it; each step is one click and one call to `/periods/:id/close/...`, which either finishes or changes nothing and says why. Reloading, or opening the month on another device, lands on the same step.

Create the month's period first. Each calendar month can have at most one.

### 1. Documents

Upload bank and credit-card statements, paystubs and mortgage statements (PDF, CSV or XLSX), set each one's source account, and click Parse. The router, the extractors and the classifier stage the transactions (see [AI agents](#ai-agents)). A description you've posted before, always to the same account, gets that account from history (confidence 0.95) without a model call.

### 2. Review

Check the suggested accounts, change any that are wrong, and approve or reject each transaction. Low-confidence suggestions (<0.7) are flagged.

### 3. Post

Post the approved transactions to the general ledger as double-entry journal entries, and add manual entries if needed. Rows that can't post are listed with the reason. To fix a posted row's account, open **Change accounts** on its entry: the entry is posted again with the change (for a paystub, the whole paycheck), or nothing changes and you see why.

### 4. Balances

Enter month-end stated balances. Balances a statement printed (a bank export's running balance, a mortgage statement's outstanding principal) and unchanged balances carried forward from last month arrive filled in.

### 5. Reconcile

Compare book balances with stated balances. A gap on an investment account is proposed as a market adjustment (unrealized gain or loss) under **Market adjustments to review**, and nothing is posted until you approve it. While another account has a gap, the card warns you and selects nothing, because a misplaced row (a contribution posted to the wrong account) shows up in both places: fix it, reconcile again, then approve. Approving again later replaces the month's earlier market entry instead of adding a second one. When a non-investment account has a gap, the AI reconciliation analyzer runs on its own and lists likely causes (missing or unparsed statements, unposted rows, duplicates, timing differences); post adjusting entries where needed and reconcile again.

### 6. Close

Close month posts the closing entries, rolls net income into equity and closes the period, all in one transaction. A closed period can be reopened from its Period page for corrections.

## AI agents

The app uses a small set of focused Pydantic-AI agents (each = instructions + one output schema; services build the prompt and call `agent.run`; see [docs/agents.md](docs/agents.md)). A **Router** agent sits on top of the extraction agents and decides per-document which extractor should run.

| Agent | Role | When it runs |
|---|---|---|
| **Router** | Reads a digest (filename + declared type + a short content peek) for every pending document and returns a routing plan — the resolved type and source account for each document. Code decides whether classification follows | Once per Parse click in the Documents step |
| **Statement Extractor** | Extracts date, description, and signed amount per transaction from bank / credit-card / investment statement PDFs | Per document, when the router routes there |
| **Paystub Extractor** | Extracts payroll line items (earnings, deductions, taxes, net pay) from paystub PDFs | Per document, when the router routes there |
| **Mortgage Extractor** | Extracts principal, interest, escrow, property tax, and insurance amounts from mortgage statement PDFs | Per document, when the router routes there |
| **Schema Mapper** | Names the columns of a CSV/XLSX export whose headers the alias lists don't recognise. Amounts and dates are still read in code | Only for unrecognised headers |
| **Transaction Classifier** | Assigns chart-of-accounts codes with confidence scores for rows history didn't match in code. Looks up how similar merchants were posted before with its `past_classifications` tool and follows the `classify-transaction` skill (history, transfers, refunds, categories) | Once per period after extraction, only if any document required classification |
| **Reconciliation Analyzer** | Reads each gap account's ledger, unposted statement rows and uploaded documents through its tools, follows the `reconcile-gap` skill, and suggests remediation steps. It only advises: nothing it says is posted | After reconcile, when a non-investment account has a gap (and on demand) |

### How they work together

The close workflow's ingest step (`workflows/close.py`) follows a **plan-then-execute** pattern. One LLM call decides routing for the entire batch; deterministic Python then invokes the existing extractors and classifier based on that plan. This keeps the LLM in charge of *delegation* while extraction itself stays in well-tested code paths.

Agents (LLM-backed) are drawn with the double-rectangle `[[ ]]` shape; everything else is deterministic Python.

```mermaid
flowchart TD
    User([User])
    Upload[Upload N documents<br/>multi-file picker]
    Click{{Click Parse}}
    Route["POST /periods/:id/close/ingest"]
    Digest["Build per-document digest<br/>filename, declared type, content peek"]
    Orch[["Router Agent<br/>1 LLM call for whole batch"]]
    Plan["RoutingPlan<br/>resolved_type + source account per doc"]
    Correct["Persist document_type corrections<br/>declared ≠ resolved"]

    Stmt[["Statement Extractor"]]
    Pay[["Paystub Extractor"]]
    Mort[["Mortgage Extractor"]]
    Det["Deterministic CSV/XLSX mapper<br/>no LLM"]

    NeedClass{Any bank or card<br/>statement<br/>parsed?}
    Class[["Transaction Classifier<br/>runs once for the period"]]

    Staged[(Raw transactions<br/>status=staged)]
    Final[(Suggested account codes<br/>+ confidence)]
    Done([Done])

    User --> Upload --> Click --> Route --> Digest --> Orch --> Plan --> Correct
    Correct -->|paystub| Pay
    Correct -->|mortgage_statement| Mort
    Correct -->|bank/credit/investment .pdf| Stmt
    Correct -->|bank/credit/investment .csv or .xlsx| Det

    Pay --> Staged
    Mort --> Staged
    Stmt --> Staged
    Det --> Staged

    Staged --> NeedClass
    NeedClass -->|yes| Class --> Final --> Done
    NeedClass -->|no| Done
```

Walk-through of one "Parse" click:

1. **Digest build** — ingest reads each pending document and extracts a small, scrubbed peek: the first 2,500 characters of a PDF, or the first 15 rows of a CSV/XLSX with identifier columns masked. The full file is never sent to the router.
2. **Single router call** — one LLM call with the batch of digests returns a `RoutingPlan` covering every document. The router is free to *override* the user's declared `document_type` when the content disagrees (e.g. a paystub mistakenly uploaded as a bank statement).
3. **Type correction is persisted** — if the router's `resolved_type` differs from the declared one, the `Document.document_type` column is updated before extraction runs.
4. **Per-document extraction** — each file is downloaded and decoded once. Ingest prepares every document in order (redaction, learning private terms), runs the extractor agents (or the deterministic CSV/XLSX mapper) for all of them concurrently, at most four model calls at a time, then saves their rows in order. A failure on one document does not abort the others.
5. **Optional classification** — decided in code, not by the model: if any bank or credit-card statement parsed successfully, the Transaction Classifier runs once for the period to assign suggested account codes and confidence scores. Rows whose description was always posted to one account in earlier months are matched from history first and skip the model.
6. **Progress** — the endpoint streams server-sent events (`planning`, `planned`, `parsing` and `parsed` per document, `classifying`, `complete` with the counts), and the Documents step shows them as they arrive.

## Documentation

- [docs/architecture.md](docs/architecture.md) — how this app is put together
- [docs/backend.md](docs/backend.md) and [docs/agents.md](docs/agents.md) — the backend and agent code patterns, written so another repo can start from them or be brought into line with them
- [docs/plans/](docs/plans/) — one plan per feature; finished ones are in [docs/plans/completed/](docs/plans/completed/)

## Project structure

```
personal-finance-ai/
├── backend/
│   ├── alembic/                 # Alembic migration environment
│   │   └── versions/            # Migration scripts
│   ├── alembic.ini              # Alembic config
│   ├── app/
│   │   ├── main.py              # FastAPI app instance, router includes, lifespan
│   │   ├── core/                # config, logging, tracing, client + request-id + security-header middleware, money
│   │   ├── databases/           # SQLAlchemy engine and session factory
│   │   ├── dependencies/        # Depends() factories: DbSession, CurrentUserId, ExistingPeriod
│   │   ├── routes/              # APIRouter modules (accounts, close, documents, periods, …)
│   │   ├── workflows/           # Multi-step processes: close.py (the month-end close)
│   │   ├── models/              # SQLAlchemy ORM models (Account, Period, Document, …)
│   │   ├── schemas/             # Pydantic request/response schemas
│   │   ├── agents/              # Pydantic AI agents (router, extractors, schema_mapper, classifier, reconciliation), models.py, deps.py
│   │   ├── tools/               # Toolsets agents call (ledger lookups, posting history)
│   │   ├── skills/              # SKILL.md instructions agents load on demand
│   │   └── services/            # Business logic shared by routes and workflows
│   ├── scripts/                 # seed_accounts, check_storage and other one-offs
│   ├── tests/                   # pytest suite (Postgres finance_test)
│   ├── logs/                    # Runtime logs (gitignored)
│   ├── .env                     # Local secrets (gitignored)
│   ├── .env.example             # Documents required env vars
│   ├── pyproject.toml
│   └── uv.lock
├── frontend/
│   ├── src/
│   │   ├── api/                 # Typed API client
│   │   ├── components/          # Shared React components (incl. ErrorBoundary)
│   │   ├── contexts/            # React contexts (auth, toasts)
│   │   ├── pages/               # Page-level components
│   │   ├── types/               # TypeScript types
│   │   └── utils/
│   ├── index.html
│   └── vite.config.ts
├── ios/
│   ├── project.yml              # XcodeGen spec — generates the .xcodeproj
│   ├── App/                     # @main entry, root view, environment wiring
│   ├── Config/                  # xcconfig per scheme (Debug/Staging/Release)
│   ├── Core/                    # Networking, Auth, Models (Pydantic mirrors)
│   ├── Features/                # Login, Dashboard, Statements, Settings
│   ├── Widget/                  # WidgetKit Home Screen widget
│   ├── Shared/                  # Code shared between app + widget
│   └── README.md                # iOS-specific setup, auth model, conventions
├── docs/                        # architecture.md, backend.md, agents.md, plans/ (completed/ for done plans)
├── .github/workflows/ci.yml     # CI: backend lint, alembic check, tests; frontend lint, tests, build
└── render.yaml                  # Render Blueprint: staging + production
```

## Domain concepts

**Account** — A chart-of-accounts entry with a numeric code, type (Asset / Liability / Equity / Income / Expense / `Memo Asset*`), normal balance (debit or credit), and optional paystub label mapping.

**Period** — A calendar month, `open` or `closed`. Only one period per month is allowed. Which close step it's on is worked out from its data, not stored.

**Document** — An uploaded file linked to a period with a type (statement, paystub, mortgage, manual) and a source account representing where the money flows from.

**Raw Transaction** — An extracted transaction staged for review. Carries a suggested account code, classifier confidence score, the AI's first suggestion (`ai_account_code`, `ai_confidence`, `ai_model`), and a dedup hash for duplicate detection. Status flows: `staged → approved → posted` (or `rejected`).

**Journal Entry / Journal Line** — A double-entry journal entry header with one or more debit/credit lines. The DB enforces that exactly one of `debit_amount` or `credit_amount` is non-zero per line.

**Reconciliation** — A per-account, per-period record comparing the computed book balance (from journal entries) against the user-entered stated balance. Gap = stated − computed. Status: `pending` (gap exists) or `reconciled` (gap = 0).
