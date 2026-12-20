# ABOUTME: Tests for the bearer-token, client-range and path gate in front of the MCP app
# ABOUTME: Mirrors mnemosyne's remote gate: 401 without the token on every path, then 403, then 404
# SPDX-License-Identifier: MIT

import asyncio
import logging
from collections.abc import MutableMapping
from typing import Any

import pytest

from paperorganize.remote_gate import (
    DEFAULT_ALLOWED_RANGE,
    RemoteConfig,
    RemoteGate,
    load_remote_config,
)

TOKEN = "t" * 40
ANTHROPIC = "160.79.106.161"


class RecordingApp:
    """The app behind the gate: records what reaches it."""

    def __init__(self) -> None:
        self.scopes: list[MutableMapping[str, Any]] = []

    async def __call__(
        self, scope: MutableMapping[str, Any], receive: Any, send: Any
    ) -> None:
        self.scopes.append(scope)
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"inner"})


def call(
    gate: RemoteGate,
    path: str = "/mcp",
    *,
    headers: dict[str, str] | None = None,
    query: str = "",
) -> tuple[int, dict[str, str], bytes]:
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": query.encode(),
        "headers": [
            (name.lower().encode(), value.encode())
            for name, value in (headers or {}).items()
        ],
    }
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    asyncio.run(gate(scope, receive, send))
    start = sent[0]
    response_headers = {
        name.decode().lower(): value.decode() for name, value in start["headers"]
    }
    body = b"".join(message.get("body", b"") for message in sent[1:])
    return start["status"], response_headers, body


def make_gate() -> tuple[RemoteGate, RecordingApp]:
    app = RecordingApp()
    return RemoteGate(app, token=TOKEN, allowed_range=DEFAULT_ALLOWED_RANGE), app


def good(forwarded_for: str = ANTHROPIC) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}", "X-Forwarded-For": forwarded_for}


class TestUnauthenticated:
    @pytest.mark.parametrize(
        "path",
        [
            "/mcp",
            "/",
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/register",
        ],
    )
    def test_no_header_is_401_on_every_path(self, path: str) -> None:
        gate, app = make_gate()

        status, headers, _ = call(gate, path, headers={"X-Forwarded-For": ANTHROPIC})

        assert status == 401
        assert headers["www-authenticate"] == "Bearer"
        assert app.scopes == []

    def test_wrong_token_is_401(self, caplog: pytest.LogCaptureFixture) -> None:
        gate, app = make_gate()

        with caplog.at_level(logging.INFO):
            status, _, _ = call(
                gate,
                headers={"Authorization": "Bearer wrong", "X-Forwarded-For": ANTHROPIC},
            )

        assert status == 401
        assert app.scopes == []
        assert "wrong token" in caplog.text
        assert TOKEN not in caplog.text

    def test_token_in_query_string_is_401(self) -> None:
        gate, app = make_gate()

        for query in (
            f"token={TOKEN}",
            f"access_token={TOKEN}",
            f"auth=Bearer%20{TOKEN}",
        ):
            status, _, _ = call(
                gate, query=query, headers={"X-Forwarded-For": ANTHROPIC}
            )
            assert status == 401
        assert app.scopes == []

    def test_token_without_bearer_prefix_is_401(self) -> None:
        gate, app = make_gate()

        status, _, _ = call(
            gate, headers={"Authorization": TOKEN, "X-Forwarded-For": ANTHROPIC}
        )

        assert status == 401


class TestAuthenticated:
    def test_valid_token_from_anthropic_reaches_the_app(self) -> None:
        gate, app = make_gate()

        status, _, body = call(gate, headers=good())

        assert status == 200
        assert body == b"inner"
        assert len(app.scopes) == 1

    def test_valid_token_outside_the_range_is_403(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        gate, app = make_gate()

        with caplog.at_level(logging.INFO):
            status, _, _ = call(gate, headers=good("203.0.113.9"))

        assert status == 403
        assert app.scopes == []
        assert "outside the allowed range" in caplog.text

    def test_without_forwarded_for_is_403(self) -> None:
        gate, _ = make_gate()

        status, _, _ = call(gate, headers={"Authorization": f"Bearer {TOKEN}"})

        assert status == 403

    def test_rightmost_forwarded_address_is_the_client(self) -> None:
        gate, _ = make_gate()

        spoofed, _, _ = call(gate, headers=good(f"{ANTHROPIC}, 203.0.113.9"))
        appended, _, _ = call(gate, headers=good(f"203.0.113.9, {ANTHROPIC}"))

        assert spoofed == 403
        assert appended == 200

    def test_valid_token_on_another_path_is_404(self) -> None:
        gate, app = make_gate()

        status, _, _ = call(
            gate, "/.well-known/oauth-protected-resource", headers=good()
        )

        assert status == 404
        assert app.scopes == []


class TestOtherScopes:
    def test_lifespan_passes_through(self) -> None:
        gate, app = make_gate()

        async def receive() -> dict[str, Any]:
            return {"type": "lifespan.startup"}

        async def send(message: MutableMapping[str, Any]) -> None:
            return None

        asyncio.run(gate({"type": "lifespan"}, receive, send))

        assert app.scopes == [{"type": "lifespan"}]

    def test_websocket_is_closed_without_reaching_the_app(self) -> None:
        gate, app = make_gate()
        sent: list[MutableMapping[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "websocket.connect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            sent.append(message)

        asyncio.run(
            gate({"type": "websocket", "path": "/mcp", "headers": []}, receive, send)
        )

        assert app.scopes == []
        assert sent == [{"type": "websocket.close", "code": 1008}]


class TestConfig:
    def test_reads_token_port_range_and_public_host(self) -> None:
        config = load_remote_config(
            {
                "PAPER_MCP_REMOTE_TOKEN": TOKEN,
                "PAPER_MCP_PUBLIC_HOST": "cantor.example.ts.net",
            }
        )

        assert config == RemoteConfig(
            token=TOKEN,
            port=8791,
            allowed_range="160.79.104.0/21",
            public_host="cantor.example.ts.net",
            allowed_origins=("https://claude.ai",),
        )

    def test_overrides(self) -> None:
        config = load_remote_config(
            {
                "PAPER_MCP_REMOTE_TOKEN": TOKEN,
                "PAPER_MCP_PUBLIC_HOST": "h.example",
                "PAPER_MCP_PORT": "9000",
                "PAPER_MCP_ALLOWED_RANGE": "160.79.0.0/16",
                "PAPER_MCP_ALLOWED_ORIGINS": "https://claude.ai, https://claude.com",
            }
        )

        assert config.port == 9000
        assert config.allowed_range == "160.79.0.0/16"
        assert config.allowed_origins == ("https://claude.ai", "https://claude.com")

    @pytest.mark.parametrize("token", [None, "", "short"])
    def test_short_or_missing_token_is_refused(self, token: str | None) -> None:
        env = {"PAPER_MCP_PUBLIC_HOST": "h.example"}
        if token is not None:
            env["PAPER_MCP_REMOTE_TOKEN"] = token

        with pytest.raises(ValueError, match="at least 32"):
            load_remote_config(env)

    def test_missing_public_host_is_refused(self) -> None:
        with pytest.raises(ValueError, match="PAPER_MCP_PUBLIC_HOST"):
            load_remote_config({"PAPER_MCP_REMOTE_TOKEN": TOKEN})

    def test_bad_range_is_refused(self) -> None:
        with pytest.raises(ValueError, match="range"):
            RemoteGate(RecordingApp(), token=TOKEN, allowed_range="not-a-range")
