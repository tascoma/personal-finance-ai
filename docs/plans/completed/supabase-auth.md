# Supabase Auth

**Status:** done. Released to staging (PR #50, iOS PR #52) and to prod on 2026-12-19 (PR #53 and the Blueprint sync of `6d22c18`).

## Goal

Users sign in through Supabase Auth on the web and on iOS, as in webapp. The backend only checks the access token. Our own passwords, tokens and refresh cookie are removed.

## Decisions

- **Still one user.** There are no `user_id` columns on accounts, periods and the rest: any signed-in user of the project sees everything. That's safe only while each project has exactly one user. Turn off new sign-ups in both projects and add the one user by hand under Authentication → Users. Opening it to more users needs ownership on every table first.
- **The backend checks tokens like webapp's:** `services/auth.py` reads the project's public signing keys (`/auth/v1/.well-known/jwks.json`, cached by `PyJWKClient`), accepts ES256 and RS256 only, and checks `aud=authenticated`, `iss`, `exp` and `sub`, and rejects anonymous users. Each project's JWT signing key must be ECC (P-256) or RSA, not the legacy shared secret.
- **`CurrentUserId`** (`app/dependencies/auth.py`) replaces `get_current_user`. It returns 401 for a bad token and 503 when `SUPABASE_URL` is unset or the keys can't be fetched. In tests, override `get_current_user_id`.
- **Removed:** `POST /auth/register`, `/login`, `/refresh`, `/logout`, `GET /auth/me`, the `users` table, `scripts/create_user.py`, `SECRET_KEY`, `APP_ENV` (its last uses are the refresh cookie and HSTS, which the frontends now send), `ALLOW_REGISTRATION`, `bcrypt`, `python-jose` and `slowapi` (it only limited the login routes; Supabase rate-limits sign-in itself). With it goes the one-worker limit in `render.yaml`.
- **`device_tokens.user_id`** keeps the Supabase user id, with no foreign key: `auth.users` lives in another schema that Alembic doesn't own. The migration deletes the existing tokens (they hold the old user ids); iOS registers again after signing in. The routes move from `/auth/device-tokens` to `/api/device-tokens`.
- **Routes move from `/api/v1` to `/api`, and health to `/api/health`**, to match webapp. It's done here because iOS has to ship a new build for sign-in anyway.
- **Web:** `src/api/supabase.ts` (sign-in only, never tables). The existing `LoginPage` calls `signInWithPassword`, and the existing `AuthProvider` follows `onAuthStateChange` (kept in place of webapp's `Login` and `AuthGate`, so the pages and `ProtectedRoute` don't change). The client reads the token from `supabase.auth.getSession()` for each request and signs out locally on a 401. `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` are needed at build time.
- **CORS goes away.** The browser calls the same origin (the Vite proxy locally, the Render rewrite when deployed), and iOS doesn't use CORS.
- **iOS:** the `supabase-swift` package, an `AuthModel` for sign-in only, and `APIClient` reading the current session's token. `TokenRefresher` and the refresh-token Keychain items are removed; the Supabase SDK refreshes and stores the session itself. Face ID app-lock stays. The Supabase URL and publishable key come from the xcconfig per scheme (Debug and Staging use the staging project, Release uses prod).

## Steps

1. [x] **Supabase (by hand), staging first:** turn off sign-ups, check the signing key type, and add the user. Both projects already sign with ES256 (P-256), checked on their JWKS 2026-12-19. Staging done 2026-12-19 (sign-ups off, user added; signing in locally against it worked); prod done 2026-12-19 (sign-ups off, user added). Note the project URL and publishable key.
2. [x] **Backend:** `services/auth.py`, `dependencies/auth.py`, every route on `CurrentUserId`, the `/api` prefix, a migration that drops `users` and the `device_tokens` foreign key, and the removals above. Tests sign tokens with a test ES256 key, as in webapp's `test_auth.py`.
3. [x] **Web:** `@supabase/supabase-js`, `Login`, `AuthGate`, the client change, and Vitest tests with `src/api/supabase.ts` mocked. Add `frontend/.env.example` (copied from webapp's) and a local `frontend/.env.local`, which `*.local` already keeps out of git.
4. [x] **iOS:** package, `AuthModel`, `APIClient`, the xcconfig values, and `/api` paths. `xcodebuild test` passes (2026-12-19, with new `EndpointTests` for the `/api` paths); the Staging build launches to the login screen. `AuthStore`, `TokenRefresher`, `TokenResponse` and `User` are gone. `AuthModel` lives in `Core/Auth` and also carries the Face ID opt-in flag and the email for the menu. Signing in and loading the dashboard worked in the simulator (Debug build: local backend, staging Supabase; 2026-12-19).
5. [x] **Render:** `SUPABASE_URL` on both backends, `VITE_SUPABASE_*` on both frontends, and remove `SECRET_KEY`, `ALLOWED_ORIGINS`. Update the frontends' `/api/*` rewrite and `healthCheckPath`. `render.yaml` already has these (and no `--workers 1`). On staging, `VITE_SUPABASE_*` and the `/api/health` check are set (2026-12-19); prod's `VITE_SUPABASE_*` were saved before the release, and the rest switched in PR #53.
6. [x] **Release:** staging first, with a new TestFlight/Staging build. Then prod: backend, frontend, then the iOS Release build. The old iOS build stops working when the prod backend changes, so ship them together.
   - Prod's settings switch in `render.yaml` (branch `chore/prod-auth-release`): build `--no-dev`, start without `--workers 1`, health check `/api/health`, `npm ci` for the frontend, and the four plain variables. Merging and approving the Blueprint sync deploys `main` to both prod services. The health check moves in the same sync, not after: the new code serves only `/api/health`, so a deploy checked on `/health` would fail.
   - Before the sync: `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` saved on the prod frontend without a deploy (they're read at build time). Prod backend already has `SUPABASE_URL` and no `SECRET_KEY` or `ALLOWED_ORIGINS`.
   - The pre-deploy migration `b8f5f7e74f0d` drops `users` and clears `device_tokens`; the iOS app registers again after signing in.
   - Done 2026-12-19: both prod services live on `6d22c18` about 90 seconds after approval; `/api/health` 200, `/api/*` without a token 401, the web build carries the prod project, prod at `b8f5f7e74f0d`. Signing in worked on the prod web app and on the iPhone Release build.

## Done when

- Signing in works on web and iOS against staging, then prod.
- A token from the other project, an expired one and an HS256 one all get 401. These have tests.
- Nothing in the code issues or stores passwords or JWTs.
