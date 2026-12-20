from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """App settings, read from environment variables and backend/.env."""

    # backend/.env, wherever the app is started from. It also holds values only scripts
    # read (STAGE_DATABASE_URL and the like), so unknown keys are ignored.
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env", extra="ignore"
    )

    app_name: str = "personal-finance-ai"
    log_level: str = "INFO"

    # Used by `python -m app.main`. Port 8000 matches the Vite proxy.
    host: str = "127.0.0.1"
    port: int = 8000
    reload: bool = False  # set RELOAD=true in .env to restart on code changes

    # Local Postgres (Homebrew postgresql@18). Override with DATABASE_URL in .env.
    # A plain postgresql:// URL; app/databases/session.py adds the asyncpg driver.
    database_url: str = "postgresql://localhost:5432/finance"
    db_pool_pre_ping: bool = True
    db_echo: bool = False

    # Equity account used as the offset when posting opening-balance uploads.
    # Defaults to 300102 "Prior Period Net Worth" from the seed Chart of Accounts.
    opening_balance_equity_account_code: int = 300102

    # Pydantic AI Gateway key, for the model in app/agents/models.py.
    pydantic_ai_gateway_api_key: SecretStr | None = None
    # Gateway routes for providers that use our own key (BYOK), as JSON: {"<provider>": "<route>"}.
    # The provider is spelled as in app/agents/models.py. Any other uses the built-in one.
    gateway_routes: dict[str, str] = {}

    # Logfire write token. Traces of agent runs are sent only when this is set.
    logfire_token: SecretStr | None = None
    logfire_environment: str = "development"

    # Supabase project, e.g. https://<ref>.supabase.co. Sign-in (its signing keys) and
    # document storage both use it. Local dev uses the staging project.
    supabase_url: str | None = None
    # Supabase Storage, in the same project as supabase_url. Holds uploaded documents.
    storage_bucket: str = "documents"
    storage_region: str | None = None
    storage_access_key_id: SecretStr | None = None
    storage_secret_access_key: SecretStr | None = None

    # Maximum file upload size in megabytes
    max_upload_size_mb: int = 20

    # Comma-separated literal strings redacted from every prompt before it reaches
    # the LLM (legal name, aliases, street address). The regex rules in
    # app.services.scrub catch structured identifiers — account numbers, SSNs,
    # phones, ZIPs — but a person's name has no structure, so it is matched
    # literally. Empty means pattern rules only.
    pii_identity_terms: str = ""

    # Escape hatch. Set false only to diagnose an extraction regression caused by
    # over-redaction — it sends raw statement text to the model.
    scrub_before_llm: bool = True

    @property
    def pii_identity_term_list(self) -> list[str]:
        return [t.strip() for t in self.pii_identity_terms.split(",") if t.strip()]

    # Apple Push Notification service (APNs). All four key/team/bundle/p8
    # settings must be set for `app.services.apns.notify_user()` to attempt
    # delivery — otherwise it's a graceful no-op. The .p8 value is the file
    # contents (multi-line PEM), provided via env var in a single line with
    # \n escapes for Render's env-var UI.
    apns_auth_key_p8: str = ""
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_bundle_id: str = "com.tascoma.personalfinanceai"
    # True for Debug/Staging builds (registered with APNs sandbox); False for
    # TestFlight/App Store (registered with prod APNs). The simulator's APNs
    # env is the sandbox, so this should be True for local dev too.
    apns_use_sandbox: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
