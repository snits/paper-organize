# ABOUTME: Decides from request headers alone whether a remote request reaches the MCP app
# ABOUTME: Order is token, then client range, then path, so unauthenticated callers learn nothing
# SPDX-License-Identifier: MIT

"""A port of mnemosyne's src/remote-gate.ts to an ASGI wrapper.

Without the bearer token every request gets 401, whatever its path, OAuth
discovery paths included. A valid token from outside Anthropic's egress
range gets 403, and a valid token on any path but /mcp gets 404.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

MCP_PATH = "/mcp"
DEFAULT_PORT = 8791
# Anthropic's published egress range; see
# https://platform.claude.com/docs/en/api/ip-addresses
DEFAULT_ALLOWED_RANGE = "160.79.104.0/21"
DEFAULT_ALLOWED_ORIGINS = ("https://claude.ai",)
MINIMUM_TOKEN_LENGTH = 32
HTTP_UNAUTHORIZED = 401

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


@dataclass(frozen=True)
class RemoteConfig:
    """Settings for the public listener, read from remote.env."""

    token: str
    port: int
    allowed_range: str
    public_host: str
    allowed_origins: tuple[str, ...]


def load_remote_config(env: Mapping[str, str]) -> RemoteConfig:
    """Read PAPER_MCP_* settings; the token and public host are required."""
    token = env.get("PAPER_MCP_REMOTE_TOKEN", "")
    if len(token) < MINIMUM_TOKEN_LENGTH:
        message = (
            f"PAPER_MCP_REMOTE_TOKEN must be set to at least "
            f"{MINIMUM_TOKEN_LENGTH} characters"
        )
        raise ValueError(message)
    public_host = env.get("PAPER_MCP_PUBLIC_HOST", "").strip()
    if not public_host:
        message = (
            "PAPER_MCP_PUBLIC_HOST must name the Funnel host, "
            "such as cantor.example.ts.net"
        )
        raise ValueError(message)
    origins = env.get("PAPER_MCP_ALLOWED_ORIGINS")
    return RemoteConfig(
        token=token,
        port=int(env.get("PAPER_MCP_PORT", DEFAULT_PORT)),
        allowed_range=env.get("PAPER_MCP_ALLOWED_RANGE", DEFAULT_ALLOWED_RANGE),
        public_host=public_host,
        allowed_origins=tuple(
            origin.strip() for origin in origins.split(",") if origin.strip()
        )
        if origins
        else DEFAULT_ALLOWED_ORIGINS,
    )


def _digest(value: bytes) -> bytes:
    return hashlib.sha256(value).digest()


class RemoteGate:
    """ASGI wrapper that lets only authenticated, in-range /mcp requests through."""

    def __init__(self, app: ASGIApp, *, token: str, allowed_range: str) -> None:
        self._app = app
        self._expected = _digest(f"Bearer {token}".encode())
        try:
            self._range = ipaddress.ip_network(allowed_range, strict=True)
        except ValueError as error:
            message = f"invalid allowed range: {allowed_range!r}"
            raise ValueError(message) from error

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        status = self._decide(scope)
        if status is None:
            await self._app(scope, receive, send)
        else:
            await _reject(send, status)

    def _decide(self, scope: Scope) -> int | None:
        headers = _headers(scope)
        client = _connecting_client(headers.get(b"x-forwarded-for"))
        authorization = headers.get(b"authorization")
        if authorization is None:
            return HTTP_UNAUTHORIZED
        if not hmac.compare_digest(_digest(authorization), self._expected):
            logger.info("remote: wrong token from %r", client)
            return HTTP_UNAUTHORIZED
        if not self._in_range(client):
            logger.info(
                "remote: valid token from outside the allowed range: %r", client
            )
            return 403
        if scope.get("path") != MCP_PATH:
            return 404
        return None

    def _in_range(self, client: str | None) -> bool:
        if not client:
            return False
        try:
            return ipaddress.ip_address(client) in self._range
        except ValueError:
            return False


def _headers(scope: Scope) -> dict[bytes, bytes]:
    """Headers by lowercase name; repeated headers are joined with commas."""
    joined: dict[bytes, bytes] = {}
    for name, value in scope.get("headers", []):
        key = bytes(name).lower()
        joined[key] = (
            joined[key] + b", " + bytes(value) if key in joined else bytes(value)
        )
    return joined


def _connecting_client(forwarded_for: bytes | None) -> str | None:
    """Rightmost X-Forwarded-For entry: earlier ones may come from the client."""
    if not forwarded_for:
        return None
    return forwarded_for.decode("latin-1").split(",")[-1].strip() or None


async def _reject(send: Send, status: int) -> None:
    headers = [(b"content-type", b"application/json"), (b"connection", b"close")]
    if status == HTTP_UNAUTHORIZED:
        headers.append((b"www-authenticate", b"Bearer"))
    error = "unauthorized" if status == HTTP_UNAUTHORIZED else "rejected"
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send(
        {"type": "http.response.body", "body": json.dumps({"error": error}).encode()}
    )
