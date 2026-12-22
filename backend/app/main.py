import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI

from app.agents.models import load_default_models
from app.core.client import ClientMiddleware
from app.core.config import get_settings
from app.core.logging import setup_logging
from app.core.request_id import RequestIdMiddleware
from app.core.security import SecurityHeadersMiddleware
from app.core.tracing import flush_tracing, is_health_check, setup_tracing
from app.databases.session import engine
from app.routes import (
    accounts,
    chat,
    close,
    dashboard,
    device_tokens,
    documents,
    health,
    journal,
    ledger,
    periods,
    reconciliation,
    search,
    statements,
    terms,
    transactions,
)
from app.services.storage import client as storage_client

settings = get_settings()
setup_logging(settings.log_level)
setup_tracing(settings)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Runs once when the server starts serving, and once when it stops.
    load_default_models()  # before any request: loading in a thread stalled on Render
    logger.info("%s started", settings.app_name)
    yield
    logger.info("%s shutting down", settings.app_name)
    await engine.dispose()
    await storage_client.aclose()
    await flush_tracing(settings)


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    # FastAPI traces requests by itself. Its logs repeat error messages, which can hold
    # personal details, so they stay out of Logfire.
    telemetry={"exclude": is_health_check, "logs": False},
)
# Which app sent each request, and the request's id: both label log lines.
app.add_middleware(ClientMiddleware)
app.add_middleware(RequestIdMiddleware)
app.add_middleware(SecurityHeadersMiddleware)

# Every route lives under /api: the frontends (Vite's proxy locally, a Render rewrite when
# deployed) send /api/* here, so the browser only ever calls its own origin.
api = APIRouter(prefix="/api")
api.include_router(health.router)
api.include_router(device_tokens.router)
api.include_router(dashboard.router)
api.include_router(accounts.router)
api.include_router(terms.router)
api.include_router(ledger.router)
api.include_router(statements.router)
api.include_router(periods.router)
api.include_router(documents.router)
api.include_router(transactions.router)
api.include_router(journal.router)
api.include_router(reconciliation.router)
api.include_router(close.router)
api.include_router(search.router)
api.include_router(chat.router)
app.include_router(api)


if __name__ == "__main__":
    # Lets you start the server with `uv run python -m app.main`.
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
        reload_excludes=["logs/*"],
    )
