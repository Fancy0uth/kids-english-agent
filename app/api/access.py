"""Shared transport boundary for the single-worker HTTP and WebSocket service."""

import base64
import binascii
import re
from hmac import compare_digest
from ipaddress import ip_address

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from app.config import Settings

_LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", re.I)


def _direct_loopback(scope: Scope, host: str) -> bool:
    peer = scope.get("client")
    if not peer or not _LOCAL_HOST.fullmatch(host):
        return False
    try:
        return ip_address(peer[0]).is_loopback
    except ValueError:
        return False


def _credential(headers: Headers, scheme: str) -> str:
    values = headers.getlist("authorization")
    if len(values) != 1:
        return ""
    kind, _, value = values[0].partition(" ")
    return value if kind.lower() == scheme and value.isascii() else ""


def _admin_authorized(headers: Headers, config: Settings) -> bool:
    try:
        supplied = base64.b64decode(_credential(headers, "basic"), validate=True)
    except (ValueError, binascii.Error):
        return False
    return compare_digest(supplied, b"admin:" + config.toy_admin_password.get_secret_value().encode())


def device_authorized(ws: WebSocket, device_id: object) -> bool:
    """Bind the bearer to the ID claimed in hello, before opening any resources."""
    tokens = ws.app.state.config.toy_device_tokens
    if not tokens:
        return True
    token = tokens.get(device_id) if isinstance(device_id, str) else None
    return token is not None and compare_digest(_credential(ws.headers, "bearer"), token.get_secret_value())


class AccessPolicy:
    """Also covers static files, API schema, health checks and audio Range requests."""

    def __init__(self, app: ASGIApp, config: Settings):
        self.app, self.config = app, config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        async def protected_send(message: Message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        headers = Headers(scope=scope)
        secure = scope["scheme"] in {"https", "wss"}
        host = headers.get("host", "")
        origins = headers.getlist("origin")
        protected = bool(self.config.toy_device_tokens)
        expected = ("https://" if secure else "http://") + host
        allowed = (
            host and len(headers.getlist("host")) == 1
            and (not origins or origins == [expected])
            and headers.get("sec-fetch-site") not in {"cross-site", "same-site"}
            and (_direct_loopback(scope, host) or (protected and secure))
        )
        if not allowed:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await JSONResponse({"detail": "Access denied"}, 403)(scope, receive, protected_send)
            return
        if scope["type"] == "http" and protected and not _admin_authorized(headers, self.config):
            response = JSONResponse({"detail": "Administrator authentication required"}, 401,
                                    headers={"WWW-Authenticate": 'Basic realm="English Agent"'})
            await response(scope, receive, protected_send)
            return
        await self.app(scope, receive, protected_send)
