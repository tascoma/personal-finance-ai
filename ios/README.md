# Personal Finance AI — iOS

Native SwiftUI companion app for the [personal-finance-ai](../) backend. Lives in the monorepo so backend and iOS changes can land atomically.

Min target: **iOS 17**. One SPM dependency: the `Auth` product of [supabase-swift](https://github.com/supabase/supabase-swift), for sign-in only. Data goes through URLSession to our own `/api`.

## Bootstrap

The Xcode project is generated from [project.yml](project.yml) via [XcodeGen](https://github.com/yonaskolb/XcodeGen) — the `.xcodeproj` is gitignored.

```bash
brew install xcodegen
cd ios
xcodegen
open PersonalFinanceAI.xcodeproj
```

In Xcode, pick a scheme from the toolbar:

| Configuration | Backend                                                  | Supabase Auth |
| ------------- | -------------------------------------------------------- | ------------- |
| Debug         | `http://127.0.0.1:8000` (run the backend locally)        | staging project |
| Staging       | `https://personal-finance-ai-backend-stage.onrender.com` | staging project |
| Release       | `https://personal-finance-ai-backend-prod.onrender.com`  | prod project |

Set your Apple developer team in Xcode → target → Signing & Capabilities. The xcconfig leaves `DEVELOPMENT_TEAM` blank so this file stays portable.

## Project layout

```
App/          @main entry, root view, environment wiring
Config/       xcconfig per build configuration
Core/
  Networking/ APIClient, Endpoint, JSON coding (Decimal-as-string)
  Auth/       AuthModel (Supabase sign-in), Face ID lock, push, Keychain
  Models/     Swift mirrors of backend Pydantic schemas
Features/
  Login/      Email+password sign-in
  Home/       Phase 1 placeholder (replaced by Dashboard in Phase 2)
Shared/       Code shared with the widget extension (Phase 5)
```

## Phase status

- [x] **Phase 1** — Scaffold + login. Cookie-backed refresh on relaunch.
- [ ] **Phase 2** — Dashboard (4 tabs, 5 charts via SwiftUI Charts).
- [ ] **Phase 3** — Statements (Balance Sheet, Income, Cash Flow) with period picker.
- [ ] **Phase 4** — Face ID / Touch ID app lock.
- [ ] **Phase 5** — Home Screen widget (WidgetKit).
- [ ] **Phase 6** — Push notifications (backend + iOS, period status change).

See [`../.claude/plans/plan-a-feature-for-sequential-gizmo.md`](../) for the full plan.

## Auth model

- Sign-in is Supabase Auth (`signInWithPassword`) against the project in the configuration's xcconfig (`SUPABASE_URL`, `SUPABASE_PUBLISHABLE_KEY`; both public).
- The Supabase SDK stores the session in the Keychain and refreshes it. `AuthModel` follows its auth events, so a restored session skips the login screen.
- `APIClient` sends the current access token to `/api/...`. A 401 signs out locally, which returns the app to the login screen.
- Face ID app lock sits in front of all of this and is unchanged.

## Monetary precision

The backend serializes all `Decimal` values as JSON **strings**. Swift models use the `@DecimalString` / `@OptionalDecimalString` property wrappers from [`Core/Networking/JSONCoding.swift`](Core/Networking/JSONCoding.swift). Convert to `Double` only at the chart boundary — never store doubles in models.

## Local dev against `127.0.0.1`

`Debug.xcconfig` sets `API_BASE_URL=http://127.0.0.1:8000` and the Info.plist enables `NSAppTransportSecurity > NSAllowsLocalNetworking`. The simulator can reach the host's loopback at this address; for a physical device, swap in your Mac's LAN IP.

Backend must be running:

```bash
cd ../backend
uv run python -m app.main
```

## Adding a file

Sources are picked up by directory globs in `project.yml`. After adding a file in `App/`, `Core/`, `Features/`, or `Shared/`, rerun `xcodegen` to refresh the Xcode project.

## Without XcodeGen

If you'd rather manage the Xcode project by hand, create a SwiftUI iOS app target, drag the four source folders into Xcode, and apply the xcconfigs via Project → Info → Configurations. Add `API_BASE_URL` (string, value `$(API_BASE_URL)`), `APNS_SANDBOX` (string, value `$(APNS_SANDBOX)`), and `NSAppTransportSecurity > NSAllowsLocalNetworking = YES` to the Info.plist. Committing the `.xcodeproj` requires removing it from `.gitignore`.
