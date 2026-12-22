# Plans

One file per feature, written before the work starts. Each plan covers the goal, the decisions and why, the steps, and how we'll know it works. The layout follows `~/Projects/webapp`.

| Plan | Status |
|---|---|
| [Model gateway](completed/model-gateway.md) | Done (staging parse traced in Logfire, 2026-12-19) |
| [Render services](completed/render-services.md) | Done (prod switched at the auth release, 2026-12-19) |
| [Environments](completed/environments.md) | Done (`stage` branch deleted 2026-12-19) |
| [Document storage](completed/document-storage.md) | Done (staging upload and parse checked, 2026-12-19) |
| [Supabase Auth](completed/supabase-auth.md) | Done (released to prod 2026-12-19) |
| [Close workflow](completed/close-workflow.md) | Done (on prod 2026-12-20) |
| [Aliases](completed/aliases.md) | Done (on prod 2026-12-21) |
| [Source accounts and transfers](completed/source-accounts-and-transfers.md) | Done (on prod 2026-12-21) |
| [Agent evals](agent-evals.md) | In progress (steps 0–2 and the router eval done; extractor evals next) |
| [Assistant](assistant.md) | In progress (steps 1–3, chat, panel and read tools, built; forecast next) |
| [Plaid](plaid.md) | Planned (production access to decide) |

Statuses are Backlog, Planned, Next, In progress, On staging and Done. Update the plan, this table and the checklist below in the same pull request as the work. When a plan is done, move it to [`completed/`](completed/) in that pull request and point its links there.

Order now: the extractor evals (agent evals step 3), then the assistant, whose model choice and eval (assistant step 6) reuse the harness and the per-agent model map. Plaid last, unless you decide early that production access is worth it: then apply to Plaid while the assistant is built, and do Plaid's sandbox steps whenever there's a gap.

Earlier order: environments first, because storage and auth both need a staging project of their own. Storage comes before auth, which is the reverse of webapp's order, because prod is losing files today (see [document storage](completed/document-storage.md)).

## Checklist

Every open item across the plans, in the order we'll do them. Tick it here and in its plan.

**Model gateway** ([plan](completed/model-gateway.md))
- [x] Parse one statement on staging and see its trace in Logfire

**Render services** ([plan](completed/render-services.md))
- [x] Four native services created: `personal-finance-ai-{backend,frontend}-{prod,stage}`
- [x] Gateway, Logfire, storage and database variables set on both backends
- [x] `main` deployed to both backends; `/health` returns 200
- [x] Repo config points at the new URLs (`render.yaml`, READMEs, iOS xcconfigs)
- [x] Blueprint `exs-dcjj3btbedkc73fqo0c0` adopts all four services (auto-sync off)
- [x] Frontend rewrites: `/api/*` to the backend, `/*` to `/index.html` (both frontends)
- [x] Migrations on deploy: prod pre-deploy command, staging build command
- [x] Staging backend: start command and `/api/health`
- [x] Prod backend, at the auth release: build `--no-dev`, start without `--workers 1`, `/api/health` (PR #53)
- [x] Prod backend and frontend: auto-deploy off
- [x] Staging: deploy after CI passes
- [x] Prod frontend build command `npm ci && npm run build`, at the auth release (PR #53)
- [x] iOS: new Staging and Release builds against the new URLs (Release on the phone, Staging on the simulator)

**Environments** ([plan](completed/environments.md))
- [x] Local Postgres 18: `finance` (migrated, seeded) and `finance_test`
- [x] Staging Supabase project `aeuagjidcqhnestjlaxk`: schema at head, RLS on
- [x] Code: `get_settings()`, `extra: "ignore"`, `app/databases/session.py`, `DbSession`, local `DATABASE_URL` default
- [x] Tests on Postgres; drop `aiosqlite`; CI `postgres:18` service with `alembic upgrade head` and `alembic check`
- [x] `scripts/seed_accounts.py`; remove `create_all` and seed from startup
- [x] Tracing reads `LOGFIRE_ENVIRONMENT` instead of `APP_ENV`
- [x] Copy prod's data into the staging project
- [x] Both backends on the session pooler (port 5432); drop `statement_cache_size=0`
- [x] Prod migrated to head (deploy of `4a9ad57`, 2026-12-19)
- [x] Delete the Supabase `stage` branch and its references (2026-12-19)

**Document storage** ([plan](completed/document-storage.md))
- [x] Bucket and S3 keys in staging and prod
- [x] `scripts/check_storage.py` (passed on staging)
- [x] Backend: `services/storage.py`, `storage_key` migration, readers take bytes, `FakeStore` tests
- [x] Backfill staging (14 uploaded, 28 missing)
- [x] Backfill prod (14 uploaded, 28 missing)
- [x] Not re-uploading the 28 missing files (originals are in OneDrive, uploaded again only if needed)
- [x] Retire `backend/uploads/` and drop `documents.file_path` (code)
- [x] Deploy the `file_path` migration to staging, then prod
- [x] Upload a file on staging and parse it (the redeploy step was not run; see the plan)

**Supabase Auth** ([plan](completed/supabase-auth.md))
- [x] Staging: sign-ups off, ES256 signing key, one user
- [x] Prod: sign-ups off, one user (signing key already ES256)
- [x] Backend: JWKS check, `CurrentUserId`, `/api` prefix, drop `users`, remove `SECRET_KEY`, `APP_ENV`, `bcrypt`, `python-jose`, `slowapi`
- [x] Web: `supabase-js`, `LoginPage`, `AuthProvider`; add `frontend/.env.example` and `.env.local`
- [x] iOS: `supabase-swift`, `AuthModel`, `/api` paths
- [x] iOS: sign in and load the dashboard (simulator, Debug build: local backend, staging Supabase; 2026-12-19)
- [x] Render staging: `VITE_SUPABASE_*` on the frontend, health check `/api/health`
- [x] Render prod: `VITE_SUPABASE_*` on the frontend, health check `/api/health`; both backends: drop `--workers 1`
- [x] Release staging, then prod with a new iOS build (2026-12-19)

**Frontend upkeep**
- [x] Toolchain: Vite 8, Vitest 5, oxlint in place of ESLint
- [x] Clear oxlint's React warnings
- [x] react-router 6 → 7 (fixes a high-severity advisory)

## Backlog

Not scheduled.

- Decide whether APNs stays.
- Delete the ignored `SCRUB_BEFORE_LLM` variable from both Render backends (dashboard only: the Render MCP can't remove one variable).

**Close workflow** ([plan](completed/close-workflow.md))
- [x] 0a. Detection rules, coverage check clean on real documents (#61, prod 2026-12-20)
- [x] 0b. Private terms table and learning, on staging and prod (#62, #64; prod 2026-12-20)
- [x] 1. Dead code (#63, staging and prod 2026-12-20)
- [x] 2. Two statuses (#66, staging and prod 2026-12-20)
- [x] 3. Services flush, callers commit (#67, 2026-12-20)
- [x] 4a. The workflow (#68, #69, staging 2026-12-20)
- [x] 4b. Ingest efficiency (#70, staging 2026-12-20; checked: one read per document, 52.5 s → 45.8 s)
- [x] 5a. History match in code (#71, staging 2026-12-20; 36 of 74 rows matched, 2 changed by hand)
- [x] 5b. Classifier with history tools and skill (#72, staging 2026-12-20; 27% of rows changed by hand, down from 36%)
- [x] 5c. Statement balances, `account_documents`, automatic analysis (#73, staging 2026-12-20; 1 balance from statements: the bank export's balance column is empty)
- [x] 6. One close interface (#74, staging 2026-12-20; closed November in the browser)
- [x] 7. Docs (#75), a month closed on staging, prod (2026-12-20)

**Agent evals** ([plan](agent-evals.md))
- [x] 0. Keep the AI's suggestion (migration `fa29f98b9ed4`)
- [x] 1. Harness and classifier eval
- [x] 2. Classifier model sweep, per-agent model map (#84, #85: classifier on GPT-6.1 Terra)
- [ ] 3. Router and extractor evals, month replay (router eval done 2026-12-21)
- [ ] 4. `improve-agents` skill (edit, add, delete agents, skills, tools)
- [ ] 5. Reconciliation analyzer eval (optional)

**Aliases** ([plan](completed/aliases.md))
- [x] 1–4. Alias terms, `mask.py`, the Accounts page, tests (#83)
- [x] 5a. Aliases and the card rename on staging, eval with and without
- [x] 5b. Aliases and the card rename on prod

**Source accounts and transfers** ([plan](completed/source-accounts-and-transfers.md))
- [x] 1. Source accounts from the books (per-type lookup, account-type guard) (#87)
- [x] 2. Transfer matching (paystub, mortgage, card payment against the bank) (#88)
- [x] 3. Review: matched group and unmatch
- [x] 4a. December checked on local (paystub fix: #89)
- [x] 4b. Checked on staging with an unedited bank export
- [x] HSA mapping moved to HSA – Investments on staging and prod

**Prod release 2026-12-21** (`22643e2`)
- [x] Everything since the last one (#81–#90): aliases, evals and Terra, source accounts, transfers, the paystub fix
- [ ] First parse on prod (December) reaches OpenAI for the classifier

**Assistant** ([plan](assistant.md)), after agent evals step 2
- [x] 1. Chat plumbing: tables, service, streaming routes
- [x] 2. Floating button and chat panel
- [x] 3. Read tools and `answer-from-the-books` skill
- [ ] 4. Forecast service, tools and skill
- [ ] 5. Writes with approval (approval cards and `create_account` built; `update_account` and `recategorize_transaction` left)
- [ ] 6. Chat eval and model choice

**Plaid** ([plan](plaid.md))
- [ ] 0. Decide on production access and check institution support
- [ ] 1. Linking (sandbox)
- [ ] 2. Balances suggested in the Balances step
- [ ] 3. Transaction sync into the close
- [ ] 4. Modified and removed transactions
- [ ] 5. Production keys and a month closed from Plaid
