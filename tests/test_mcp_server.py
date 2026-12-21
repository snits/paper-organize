# ABOUTME: End-to-end tests of the remote MCP server over real HTTP on loopback
# ABOUTME: Runs uvicorn with the gate and drives it with the MCP SDK client as Funnel would
# SPDX-License-Identifier: MIT

import asyncio
import json
import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import urllib3
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from paperorganize.mcp_server import build_app, papers_directory
from paperorganize.remote_gate import DEFAULT_ALLOWED_ORIGINS, RemoteConfig

from .pdf_builder import build_pdf
from .test_connector import FakeFetcher, make_connector

TOKEN = "s" * 43
ANTHROPIC = "160.79.106.161"
PUBLIC_HOST = "cantor.example.ts.net"


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[str, FakeFetcher]]:
    fetcher = FakeFetcher()
    connector = make_connector(tmp_path, fetcher)
    config = RemoteConfig(
        token=TOKEN,
        port=0,
        allowed_range="160.79.104.0/21",
        public_host=PUBLIC_HOST,
        allowed_origins=DEFAULT_ALLOWED_ORIGINS,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(connector, config),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            lifespan="on",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}/mcp", fetcher
    server.should_exit = True
    thread.join(10)


def funnel_headers(**overrides: str) -> dict[str, str]:
    """What a request from claude.ai looks like after Funnel forwards it."""
    headers = {
        "Host": f"{PUBLIC_HOST}:8443",
        "Authorization": f"Bearer {TOKEN}",
        "X-Forwarded-For": ANTHROPIC,
    }
    headers.update(overrides)
    return headers


async def session(url: str, coroutine: Any) -> Any:
    async with httpx2.AsyncClient(headers=funnel_headers(), timeout=30) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            return await coroutine(client)


def texts(result: Any) -> list[str]:
    return [block.text for block in result.content]


class TestOverHttp:
    def test_lists_the_two_tools(self, served: tuple[str, FakeFetcher]) -> None:
        url, _ = served

        async def list_names(client: Client) -> list[str]:
            return sorted(tool.name for tool in (await client.list_tools()).tools)

        assert asyncio.run(session(url, list_names)) == ["fetch_paper", "read_paper"]

    def test_fetch_then_read_to_the_end(self, served: tuple[str, FakeFetcher]) -> None:
        url, fetcher = served
        fetcher.bodies.append(
            build_pdf(
                [f"Page {n} " + "w" * 3000 for n in range(1, 46)],
                title="A Long Paper",
                author="Ada Lovelace",
            )
        )

        async def fetch_and_read(client: Client) -> list[Any]:
            first = await client.call_tool(
                "fetch_paper", {"url": "https://papers.example/long.pdf"}
            )
            results = [first]
            meta = json.loads(texts(first)[0])
            while meta["next_page"] is not None:
                part = await client.call_tool(
                    "read_paper",
                    {"name": meta["name"], "start_page": meta["next_page"]},
                )
                results.append(part)
                meta = json.loads(texts(part)[0])
            return results

        results = asyncio.run(session(url, fetch_and_read))

        first_meta = json.loads(texts(results[0])[0])
        assert first_meta["name"] == "Lovelace_2026_A_Long_Paper.pdf"
        assert first_meta["page_count"] == 45
        assert not any(result.is_error for result in results)
        text = "\n".join(texts(result)[1] for result in results)
        assert all(text.count(f"--- page {n} ---") == 1 for n in range(1, 46))

    def test_a_long_page_is_resumed_where_it_was_cut(
        self, served: tuple[str, FakeFetcher]
    ) -> None:
        url, fetcher = served
        fetcher.bodies.append(build_pdf(["a" * 500 + "b" * 500], title="One Page"))

        async def read_in_two(client: Client) -> list[Any]:
            first = await client.call_tool(
                "fetch_paper", {"url": "https://papers.example/one.pdf"}
            )
            name = json.loads(texts(first)[0])["name"]
            cut = await client.call_tool("read_paper", {"name": name, "max_chars": 600})
            meta = json.loads(texts(cut)[0])
            rest = await client.call_tool(
                "read_paper",
                {
                    "name": name,
                    "start_page": meta["next_page"],
                    "start_char": meta["next_char"],
                },
            )
            return [cut, rest]

        cut, rest = asyncio.run(session(url, read_in_two))

        bodies = [texts(part)[1].split("\n", 1)[1] for part in (cut, rest)]
        assert "".join(bodies) == "a" * 500 + "b" * 500
        assert json.loads(texts(rest)[0])["next_page"] is None

    def test_refusal_reaches_the_caller_and_the_log(
        self, served: tuple[str, FakeFetcher], caplog: pytest.LogCaptureFixture
    ) -> None:
        url, _ = served

        async def fetch_unlisted(client: Client) -> Any:
            return await client.call_tool(
                "fetch_paper", {"url": "https://evil.example/x.pdf"}
            )

        with caplog.at_level(logging.INFO, logger="paperorganize"):
            result = asyncio.run(session(url, fetch_unlisted))

        assert result.is_error
        assert "evil.example" in texts(result)[0]
        assert "mcp.toml" in texts(result)[0]
        assert "refused fetch_paper 'https://evil.example/x.pdf'" in caplog.text

    def test_a_newline_in_the_url_cannot_forge_a_log_line(
        self, served: tuple[str, FakeFetcher], caplog: pytest.LogCaptureFixture
    ) -> None:
        url, fetcher = served
        fetcher.bodies.append(build_pdf(["Body"], title="Real"))

        async def fetch_forged(client: Client) -> None:
            for host in ("evil.example", "papers.example"):
                await client.call_tool(
                    "fetch_paper", {"url": f"https://{host}/x.pdf\nsaved forged.pdf"}
                )

        with caplog.at_level(logging.INFO, logger="paperorganize"):
            asyncio.run(session(url, fetch_forged))

        ours = [r for r in caplog.records if r.name.startswith("paperorganize")]
        assert len(ours) == 2
        assert all("forged.pdf" in record.getMessage() for record in ours)
        assert all("\n" not in record.getMessage() for record in ours)


def raw_post(url: str, headers: dict[str, str], query: str = "") -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    response = urllib3.request(
        "POST",
        url + query,
        body=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **headers,
        },
        redirect=False,
        retries=False,
    )
    return response.status


class TestGateOverHttp:
    def test_no_header_is_401(self, served: tuple[str, FakeFetcher]) -> None:
        url, _ = served
        headers = funnel_headers()
        del headers["Authorization"]

        assert raw_post(url, headers) == 401

    def test_wrong_token_is_401(self, served: tuple[str, FakeFetcher]) -> None:
        url, _ = served

        assert raw_post(url, funnel_headers(Authorization="Bearer nope")) == 401

    def test_token_in_query_is_401(self, served: tuple[str, FakeFetcher]) -> None:
        url, _ = served
        headers = funnel_headers()
        del headers["Authorization"]

        assert raw_post(url, headers, f"?token={TOKEN}") == 401

    def test_well_known_without_token_is_401(
        self, served: tuple[str, FakeFetcher]
    ) -> None:
        url, _ = served
        base = url.removesuffix("/mcp")
        status = urllib3.request(
            "GET",
            base + "/.well-known/oauth-protected-resource",
            headers={"Host": PUBLIC_HOST, "X-Forwarded-For": ANTHROPIC},
            retries=False,
        ).status

        assert status == 401

    def test_unexpected_host_is_rejected_even_with_the_token(
        self, served: tuple[str, FakeFetcher]
    ) -> None:
        url, _ = served

        status = raw_post(url, funnel_headers(Host="attacker.example"))

        assert status in {400, 421}


class TestPapersDirectory:
    def test_explicit_directory_wins(self) -> None:
        assert papers_directory({"PAPER_MCP_DIR": "/x/y", "PAPERS_DIR": "/p"}) == Path(
            "/x/y"
        )

    def test_papers_dir_gets_from_claude(self) -> None:
        assert papers_directory({"PAPERS_DIR": "/p"}) == Path("/p/from-claude")

    def test_default_is_home_papers(self) -> None:
        assert papers_directory({}) == Path.home() / "Papers" / "from-claude"
