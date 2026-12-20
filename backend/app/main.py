import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.agents.models import load_default_models
from app.core.config import get_settings
from app.core.logging import configure_logging, request_id_ctx
from app.core.tracing import flush_tracing, setup_tracing
from app.databases.session import engine
from app.routes import (
    accounts as api_accounts,
)
from app.routes import (
    dashboard as api_dashboard,
)
from app.routes import (
    device_tokens as api_device_tokens,
)
from app.routes import (
    documents as api_documents,
)
from app.routes import (
    journal as api_journal,
)
from app.routes import (
    ledger as api_ledger,
)
from app.routes import (
    periods as api_periods,
)
from app.routes import (
    reconciliation as api_reconciliation,
)
from app.routes import (
    search as api_search,
)
from app.routes import (
    statements as api_statements,
)
from app.routes import (
    transactions as api_transactions,
)
from app.services.storage import client as storage_client

settings = get_settings()
setup_tracing(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging()
    load_default_models()  # before any request: loading in a thread stalled on Render
    yield
    await storage_client.aclose()
    await engine.dispose()
    await flush_tracing(settings)


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        token = request_id_ctx.set(rid)
        try:
            response = await call_next(request)
        finally:
            request_id_ctx.reset(token)
        response.headers["x-request-id"] = rid
        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response


app = FastAPI(title="Personal Finance Agent", lifespan=lifespan)

app.add_middleware(RequestIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)


# Every route lives under /api: the frontends (Vite's proxy locally, a Render rewrite when
# deployed) send /api/* here, so the browser only ever calls its own origin.
api_router = APIRouter(prefix="/api")


@api_router.get("/health", include_in_schema=False)
async def health_check() -> dict:
    return {"status": "ok"}


api_router.include_router(api_device_tokens.router)
api_router.include_router(api_dashboard.router)
api_router.include_router(api_accounts.router)
api_router.include_router(api_ledger.router)
api_router.include_router(api_statements.router)
api_router.include_router(api_periods.router)
api_router.include_router(api_documents.router)
api_router.include_router(api_transactions.router)
api_router.include_router(api_journal.router)
api_router.include_router(api_reconciliation.router)
api_router.include_router(api_search.router)
app.include_router(api_router)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=True,
        reload_excludes=["logs/*"],
    )
