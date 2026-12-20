"""Which app sent a request: the web app or the iPhone app, and its version.

The apps send `X-Client-Platform` and `X-Client-Version`. Anyone can send any header,
so the values are checked and used for insight only (logs, traces and saved messages),
never for access or behaviour.
"""

import re
from contextvars import ContextVar
from dataclasses import dataclass

import logfire
from starlette.types import ASGIApp, Receive, Scope, Send

PLATFORMS = {"web", "ios"}
OTHER = "other"
# Letters, digits, spaces and .-_()+ only, so a value can't forge or break a log line.
_VERSION = re.compile(r"^[A-Za-z0-9 ._()+-]{1,32}$")


@dataclass(frozen=True)
class ClientInfo:
    platform: str | None = None  # "web", "ios", "other", or None when not sent
    version: str | None = None

    @property
    def label(self) -> str:
        """For log lines: `ios 1.0 (7)`, `web`, or `-` when unknown."""
        return " ".join(v for v in (self.platform, self.version) if v) or "-"


UNKNOWN = ClientInfo()

_current: ContextVar[ClientInfo] = ContextVar("client_info", default=UNKNOWN)


def current_client() -> ClientInfo:
    """The client of the request being handled. Unknown outside a request."""
    return _current.get()


def parse_client(platform: str | None, version: str | None) -> ClientInfo:
    platform = (platform or "").strip().lower()
    version = (version or "").strip()
    return ClientInfo(
        platform=(platform if platform in PLATFORMS else OTHER) if platform else None,
        version=version if _VERSION.fullmatch(version) else None,
    )


class ClientMiddleware:
    """Reads the client headers once per request, for log lines, traces and saved messages."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1"): v.decode("latin-1")
            for k, v in scope["headers"]
            if k in (b"x-client-platform", b"x-client-version")
        }
        client = parse_client(headers.get("x-client-platform"), headers.get("x-client-version"))
        token = _current.set(client)
        try:
            # Baggage becomes attributes on every span in the request, agent runs included.
            values = {"client.platform": client.platform, "client.version": client.version}
            baggage = {k: v for k, v in values.items() if v}
            with logfire.set_baggage(**baggage):
                await self.app(scope, receive, send)
        finally:
            _current.reset(token)
