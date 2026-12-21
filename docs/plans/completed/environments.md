# Environments

**Status:** done. Local Postgres, the separate staging project and the code (PR #46) are in place, and the old Supabase `stage` branch was deleted on 2026-12-19.

## Goal

Run three environments the way webapp does:

| | Local | Staging | Production |
|---|---|---|---|
| Database | Local Postgres 18 (Homebrew), database `finance` | Its own Supabase project, `aeuagjidcqhnestjlaxk` | Supabase project `bupibumcqijqpsqisslg` |
| Auth and Storage | The staging project | The staging project | The prod project |
| Backend | `uv run python -m app.main` | Render `personal-finance-ai-backend-stage`, deploys after CI passes on `main` | Render `personal-finance-ai-backend-prod`, deployed by hand |

The old Supabase `stage` branch (`fkolwbrvxvmmcukkxvgy`) was deleted on 2026-12-19.

## Decisions

- **A separate staging project, not a branch.** It matches webapp, and staging's auth users, buckets and keys can't be mixed up with prod's. Schema still comes only from Alembic, in both projects.
- **Local development uses local Postgres, not Supabase.** Only sign-in and file storage reach the staging project.
- **Tests run on Postgres, not SQLite.** They use a local `finance_test` database, and CI gets a `postgres:18` service, as in webapp. Prod is Postgres, and SQLite treats types, constraints and some SQL differently, so a passing test there proves less. About ten test modules build their own SQLite engine and need moving to the shared fixture. The database tests are skipped when Postgres isn't running. `aiosqlite` is removed.
- **Session pooler (port 5432) on Render**, as in webapp, instead of the transaction pooler (6543). The `statement_cache_size=0` workaround (in `session.py` and `alembic/env.py`) goes away after both backends switch.
- **Settings come from `get_settings()`** (`lru_cache`), not a module-level `settings` object, so tests can change them. `DATABASE_URL` stays a plain `postgresql://` URL, and the asyncpg driver is added in `app/databases/session.py` (`async_database_url`), which webapp's `alembic/env.py` also uses.
- **The startup `create_all` and seed in `init_db()` stay out.** Alembic owns the schema. The chart of accounts moves to an idempotent `scripts/seed_accounts.py` (`uv run python -m scripts.seed_accounts`).
- **The empty `users` migration was filled in.** `7fceefecdbfb` was a `pass`, so a fresh database failed at the next migration. It now creates `users`; prod, staging and local are past it and never run it again.

## Steps

1. [x] **Local Postgres:** `finance` (migrated to head, 69 accounts seeded) and `finance_test`, on port 5432.
2. [x] **Code:**
   - [x] `get_settings()` (`lru_cache`) with `extra: "ignore"`, and `DATABASE_URL=postgresql://localhost:5432/finance` as the default in `config.py` and `.env.example`.
   - [x] `app/databases/session.py` (`async_database_url`), `app/dependencies/db.py` (`DbSession`), `app/models/base.py`.
   - [x] Tests on Postgres in `conftest.py`; move the ten SQLite test modules to the shared fixture; remove `aiosqlite`.
   - [x] CI: a `postgres:18` service, `alembic upgrade head` and `alembic check`.
   - [x] `scripts/seed_accounts.py`; remove `create_all` and the seed from `init_db()`.
   - [x] Tracing reads `LOGFIRE_ENVIRONMENT` (already set on Render), not `APP_ENV`.
3. [ ] **Staging project:**
   - [x] Created in us-west-2, schema at head, RLS on, `anon` and `authenticated` revoked.
   - [x] Copy prod's data in (done 2026-12-19; local `finance` too, all tables md5-identical).
4. [x] **Render:** both backends' `DATABASE_URL` is their project's session pooler URL (confirmed 2026-12-19); `statement_cache_size=0` removed on `feat/document-storage`.
5. [x] **Prod:** migrated to head by the pre-deploy command when `4a9ad57` was deployed (2026-12-19).
6. [x] **Retire the stage branch** (`fkolwbrvxvmmcukkxvgy`): deleted 2026-12-19. It was persistent, so it had to be switched to a preview branch in the dashboard first (the MCP refuses to delete a persistent branch). Nothing in `render.yaml`, the env files or the code referred to it.

## Done when

- `uv run pytest` passes against local Postgres, and CI runs the migrations and `alembic check`.
- Staging runs on its own project, and the `stage` branch is deleted.
- A fresh clone sets up with `createdb`, `alembic upgrade head` and the seed script.

## Found on the way

- Postgres enforces foreign keys, and SQLite in the tests didn't. Deleting a document that had been posted failed on prod: `delete_document` removed journal entries before the raw transactions that point at them. Fixed in the same branch. Nine tests also had invalid data (missing accounts, child rows inserted before parents).
