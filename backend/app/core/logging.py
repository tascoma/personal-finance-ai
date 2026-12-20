import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.core.client import current_client
from app.core.request_id import current_request_id

# backend/app/core/logging.py -> backend/logs/
LOG_DIR = Path(__file__).resolve().parents[2] / "logs"
LOG_FILE = LOG_DIR / "app.log"

# `client` is the app that sent the request (see app/core/client.py), or `-`.
# `request_id` is the request's id (see app/core/request_id.py), or `-`.
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s [%(client)s %(request_id)s]: %(message)s"

# Uvicorn's loggers don't pass messages up to the root logger, so they need
# the file handler attached directly to end up in the log file too.
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")

_file_handler: RotatingFileHandler | None = None


class RequestFilter(logging.Filter):
    """Adds the requesting app and the request id to each log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.client = current_client().label
        record.request_id = current_request_id()
        return True


class NoHealthCheck(logging.Filter):
    """Render checks /api/health every few seconds; those access lines are noise."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/api/health" not in record.getMessage()


def setup_logging(level: str = "INFO") -> None:
    """Send app logs to the console and to backend/logs/app.log.

    The file rotates at 10 MB and keeps the 5 most recent files
    (app.log, app.log.1, ... app.log.5). Safe to call more than once.
    """
    global _file_handler
    root = logging.getLogger()
    root.setLevel(level.upper())

    if _file_handler is None:
        LOG_DIR.mkdir(exist_ok=True)
        formatter = logging.Formatter(LOG_FORMAT)

        _file_handler = RotatingFileHandler(
            LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        _file_handler.setFormatter(formatter)
        _file_handler.addFilter(RequestFilter())

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler.addFilter(RequestFilter())

        root.addHandler(_file_handler)
        root.addHandler(console_handler)
        logging.getLogger("uvicorn.access").addFilter(NoHealthCheck())

    # Uvicorn may reset its loggers after we first ran, so check every time.
    # It already prints to the console itself, so only add the file.
    for name in UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        if not logger.propagate and _file_handler not in logger.handlers:
            logger.addHandler(_file_handler)
