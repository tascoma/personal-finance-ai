# Plans

One file per feature, written before the work starts. Each plan covers the goal, the decisions and why, the steps, and how we'll know it works. The layout follows `~/Projects/webapp`.

| Plan | Status |
|---|---|
| [Model gateway](model-gateway.md) | On staging (PR #45 merged; agent run not checked yet) |
| [Render services](render-services.md) | In progress (Blueprint adopted; prod settings at the auth release, iOS builds left) |
| [Environments](environments.md) | In progress (code merged in PR #46; `stage` branch left) |
| [Document storage](document-storage.md) | In progress (deployed; staging check left) |
| [Supabase Auth](supabase-auth.md) | In progress (staging done, iOS merged in PR #52, prod user added; the prod release is left) |

Statuses are Planned, Next, In progress, On staging and Done. Update the plan, this table and the checklist below in the same pull request as the work.

Order: environments first, because storage and auth both need a staging project of their own. Storage comes before auth, which is the reverse of webapp's order, because prod is losing files today (see [document storage](document-storage.md)).

## Checklist

Every open item across the plans, in the order we'll do them. Tick it here and in its plan.

**Model gateway** ([plan](model-gateway.md))
- [ ] Parse one statement on staging and see its trace in Logfire

**Render services** ([plan](render-services.md))
- [x] Four native services created: `personal-finance-ai-{backend,frontend}-{prod,stage}`
- [x] Gateway, Logfire, storage and database variables set on both backends
- [x] `main` deployed to both backends; `/health` returns 200
- [x] Repo config points at the new URLs (`render.yaml`, READMEs, iOS xcconfigs)
- [x] Blueprint `exs-dcjj3btbedkc73fqo0c0` adopts all four services (auto-sync off)
- [x] Frontend rewrites: `/api/*` to the backend, `/*` to `/index.html` (both frontends)
- [x] Migrations on deploy: prod pre-deploy command, staging build command
- [x] Staging backend: start command and `/api/health`
- [ ] Prod backend, at the auth release: build `--no-dev`, start without `--workers 1`, `/api/health` (in `render.yaml` on `chore/prod-auth-release`)
- [x] Prod backend and frontend: auto-deploy off
- [x] Staging: deploy after CI passes
- [ ] Prod frontend build command `npm ci && npm run build`, at the auth release (in `render.yaml` on `chore/prod-auth-release`)
- [ ] iOS: new Staging and Release builds against the new URLs

**Environments** ([plan](environments.md))
- [x] Local Postgres 18: `finance` (migrated, seeded) and `finance_test`
- [x] Staging Supabase project `aeuagjidcqhnestjlaxk`: schema at head, RLS on
- [x] Code: `get_settings()`, `extra: "ignore"`, `app/databases/session.py`, `DbSession`, local `DATABASE_URL` default
- [x] Tests on Postgres; drop `aiosqlite`; CI `postgres:18` service with `alembic upgrade head` and `alembic check`
- [x] `scripts/seed_accounts.py`; remove `create_all` and seed from startup
- [x] Tracing reads `LOGFIRE_ENVIRONMENT` instead of `APP_ENV`
- [x] Copy prod's data into the staging project
- [x] Both backends on the session pooler (port 5432); drop `statement_cache_size=0`
- [x] Prod migrated to head (deploy of `4a9ad57`, 2026-12-19)
- [ ] Delete the Supabase `stage` branch and its references

**Document storage** ([plan](document-storage.md))
- [x] Bucket and S3 keys in staging and prod
- [x] `scripts/check_storage.py` (passed on staging)
- [x] Backend: `services/storage.py`, `storage_key` migration, readers take bytes, `FakeStore` tests
- [x] Backfill staging (14 uploaded, 28 missing)
- [x] Backfill prod (14 uploaded, 28 missing)
- [x] Not re-uploading the 28 missing files (originals are in OneDrive, uploaded again only if needed)
- [x] Retire `backend/uploads/` and drop `documents.file_path` (code)
- [x] Deploy the `file_path` migration to staging, then prod
- [ ] Upload a file on staging, redeploy, and parse it

**Supabase Auth** ([plan](supabase-auth.md))
- [x] Staging: sign-ups off, ES256 signing key, one user
- [x] Prod: sign-ups off, one user (signing key already ES256)
- [x] Backend: JWKS check, `CurrentUserId`, `/api` prefix, drop `users`, remove `SECRET_KEY`, `APP_ENV`, `bcrypt`, `python-jose`, `slowapi`
- [x] Web: `supabase-js`, `LoginPage`, `AuthProvider`; add `frontend/.env.example` and `.env.local`
- [x] iOS: `supabase-swift`, `AuthModel`, `/api` paths
- [x] iOS: sign in and load the dashboard (simulator, Debug build: local backend, staging Supabase; 2026-12-19)
- [x] Render staging: `VITE_SUPABASE_*` on the frontend, health check `/api/health`
- [ ] Render prod: `VITE_SUPABASE_*` on the frontend, health check `/api/health`; both backends: drop `--workers 1`
- [ ] Release staging, then prod with a new iOS build

**Not planned yet**
- [ ] Frontend toolchain: Vite 8, Vitest 5, oxlint in place of ESLint (in a local stash)
- [ ] Decide whether `PII_IDENTITY_TERMS` and APNs stay
