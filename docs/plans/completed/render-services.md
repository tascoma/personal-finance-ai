# Render services

**Status:** done. The services run from the Blueprint, and prod switched to its final settings at the Supabase Auth release (2026-12-19).

## Goal

The app runs on native Python and static Render services, as webapp does, instead of Docker. Staging deploys from `main` after CI passes, and prod is deployed by hand.

## What changed

On 2026-12-19 the Docker services (`personal-finance-ai` and `personal-finance-ai-stage`) were deleted and these were created by hand in the dashboard:

| Service | URL |
|---|---|
| `personal-finance-ai-backend-prod` | https://personal-finance-ai-backend-prod.onrender.com |
| `personal-finance-ai-backend-stage` | https://personal-finance-ai-backend-stage.onrender.com |
| `personal-finance-ai-frontend-prod` | https://personal-finance-ai-frontend-prod.onrender.com |
| `personal-finance-ai-frontend-stage` | https://personal-finance-ai-frontend-stage.onrender.com |

The URLs are new, so the iOS app needs new builds. PR #45 moved the code (no Dockerfile, `backend/` holds the Python project) and pointed the repo at these URLs.

## Decisions

- **Created by hand, then adopted by a Blueprint** (2026-12-19, `exs-dcjj3btbedkc73fqo0c0`, auto-sync off, as in webapp). `render.yaml` is now what Render runs: change settings there, merge, then plan and approve the sync in Render. Don't change them in the dashboard.
- **Prod's settings in `render.yaml` were held at prod's live values** until the Supabase Auth release, because a changed command, health check or variable redeploys `main`. They switched in PR #53.
- **No `SECRET_KEY`, `APP_ENV`, `PII_IDENTITY_TERMS` or APNs variables.** They're removed by the auth and environments plans.

## Steps

1. [x] Create the four services; set `DATABASE_URL`, `PYDANTIC_AI_GATEWAY_API_KEY`, `LOGFIRE_TOKEN`, `LOGFIRE_ENVIRONMENT`, `SUPABASE_URL` and the `STORAGE_*` variables on both backends.
2. [x] Merge PR #45; both backends deploy `main` and `/health` returns 200.
3. [x] **Frontends:** rewrite `/api/*` to `https://personal-finance-ai-backend-<env>.onrender.com/api/*`, then `/*` to `/index.html`. Set the security headers from `render.yaml`.
4. [x] **Backends:** health check path `/health`; pre-deploy command `uv run --no-dev alembic upgrade head`; start command `uv run --no-dev uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`; build command `uv sync --frozen --no-dev`.
   - [x] Prod (2026-12-19): pre-deploy, start command and `/health` set. Build command is still `uv sync --frozen`.
   - [x] Staging (2026-12-19): build command `uv sync --frozen --no-dev && uv run --no-dev alembic upgrade head` (the free plan has no pre-deploy command).
   - [x] Staging: start command `--no-dev` and health check `/api/health` (2026-12-19, Blueprint).
   - [x] Prod, at the Supabase Auth release (PR #53, 2026-12-19): build command `--no-dev`, start command without `--workers 1`, health check `/api/health`. The health check changes in the same sync as the new code: it serves only `/api/health`.
5. [x] **Deploy triggers:** prod backend and frontend off; staging backend and frontend after CI checks pass (2026-12-19, Blueprint).
6. [x] **Prod frontend** build command `npm ci && npm run build` (it's `npm install`), at the Supabase Auth release.
7. [x] **iOS:** install new Staging and Release builds. The Release build is on the iPhone; the Staging build ran on the simulator (2026-12-19).

## Done when

- Both web apps sign in and load data through their own backend.
- A merge to `main` deploys staging only after CI passes, and prod doesn't move.
- The iOS app works against both new backends.
