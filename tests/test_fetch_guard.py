# ABOUTME: Tests for the remote server's guarded PDF fetcher
# ABOUTME: Covers allow-listed redirects, private addresses, DNS rebinding, size and content checks
# SPDX-License-Identifier: MIT

import datetime
import ipaddress
import logging
import socket
import ssl
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pytest_httpserver import HTTPServer
from werkzeug import Response

from paperorganize.exceptions import FetchRefusedError
from paperorganize.fetch_guard import (
    DEFAULT_MAX_BYTES,
    FetchGuard,
    is_public_address,
)
from paperorganize.sources import AllowedSources, Source

PDF_BYTES = b"%PDF-1.4\n" + b"x" * 2000 + b"\n%%EOF\n"


def allow_any_address(address: str) -> bool:
    return True


def local_guard(
    server: HTTPServer, hosts: tuple[str, ...] = ("localhost",), **kwargs: Any
) -> FetchGuard:
    """A guard that may reach the local test server: loopback and its port allowed."""
    sources = AllowedSources([Source(host, "generic", None) for host in hosts])
    kwargs.setdefault("address_policy", allow_any_address)
    return FetchGuard(sources, ports=frozenset({80, 443, server.port}), **kwargs)


def local_url(server: HTTPServer, path: str, host: str = "localhost") -> str:
    return f"http://{host}:{server.port}{path}"


@pytest.fixture
def incoming(tmp_path: Path) -> Path:
    directory = tmp_path / "incoming"
    directory.mkdir()
    return directory


@pytest.fixture
def https_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[HTTPServer]:
    """A TLS server on localhost whose throwaway certificate the guard trusts."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    loopback = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), loopback]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "localhost.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + certificate.public_bytes(serialization.Encoding.PEM)
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    with HTTPServer(host="localhost", port=0, ssl_context=context) as server:
        yield server


class TestPublicAddress:
    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",  # loopback
            "::1",
            "10.1.2.3",  # RFC 1918
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",  # link-local, cloud metadata
            "100.64.0.1",  # shared address space: the tailnet
            "100.101.102.103",
            "fd00::1",  # IPv6 unique-local
            "fe80::1%eth0",  # IPv6 link-local with a scope
            "224.0.0.1",  # multicast, which is_global calls global
            "239.1.1.1",
            "ff02::1",
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "::ffff:10.0.0.1",
            "64:ff9b::7f00:1",  # NAT64 wrapping 127.0.0.1
            "::7f00:1",  # IPv4-compatible 127.0.0.1, which is_global calls global
            "::a00:1",  # IPv4-compatible 10.0.0.1
            "fec0::1",  # deprecated site-local, which is_global calls global
            "0.0.0.0",
        ],
    )
    def test_refuses_non_public(self, address: str) -> None:
        assert not is_public_address(address)

    @pytest.mark.parametrize(
        "address", ["8.8.8.8", "151.101.1.140", "2606:4700::1111", "::ffff:8.8.8.8"]
    )
    def test_allows_public(self, address: str) -> None:
        assert is_public_address(address)


class TestUrlShape:
    @pytest.mark.parametrize(
        ("url", "reason"),
        [
            ("ftp://arxiv.org/pdf/1", "scheme"),
            ("file:///etc/passwd", "scheme"),
            ("https://arxiv.org:8443/pdf/1", "port"),
            ("https://user:pw@arxiv.org/pdf/1", "user"),
            ("https://user@arxiv.org/pdf/1", "user"),
        ],
    )
    def test_refuses_bad_url_before_any_lookup(
        self, url: str, reason: str, incoming: Path
    ) -> None:
        sources = AllowedSources([Source("arxiv.org", "arxiv", None)])

        def no_lookup(*args: Any, **kwargs: Any) -> Any:
            message = "resolved a refused URL"
            raise AssertionError(message)

        guard = FetchGuard(sources, resolve=no_lookup)
        with pytest.raises(FetchRefusedError, match=reason):
            guard.fetch(url, incoming / "paper.part")

    def test_default_ports_are_80_and_443(self, incoming: Path) -> None:
        guard = FetchGuard(AllowedSources([Source("arxiv.org", "arxiv", None)]))
        with pytest.raises(FetchRefusedError, match="port"):
            guard.fetch("http://arxiv.org:8080/pdf/1", incoming / "paper.part")

    def test_default_size_cap_is_50_mib(self) -> None:
        assert DEFAULT_MAX_BYTES == 50 * 1024 * 1024


class TestAllowList:
    def test_fetches_a_pdf_from_a_listed_host(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/paper.pdf").respond_with_data(
            PDF_BYTES,
            content_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="Some Paper.pdf"'},
        )

        result = local_guard(httpserver).fetch(
            local_url(httpserver, "/paper.pdf"), incoming / "paper.part"
        )

        assert result.path.read_bytes() == PDF_BYTES
        assert result.size == len(PDF_BYTES)
        assert result.final_url == local_url(httpserver, "/paper.pdf")
        assert result.connected_address in {"127.0.0.1", "::1"}
        assert result.content_disposition_filename == "Some Paper.pdf"
        assert len(result.sha256) == 64

    def test_unlisted_host_is_refused_without_a_request(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        guard = local_guard(httpserver, hosts=("localhost",))

        with pytest.raises(FetchRefusedError, match=r"127\.0\.0\.1"):
            guard.fetch(
                local_url(httpserver, "/paper.pdf", host="127.0.0.1"),
                incoming / "paper.part",
            )
        assert httpserver.log == []

    def test_redirect_to_unlisted_host_is_refused(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        target = local_url(httpserver, "/elsewhere.pdf", host="127.0.0.1")
        httpserver.expect_request("/start").respond_with_data(
            "", status=302, headers={"Location": target}
        )
        httpserver.expect_request("/elsewhere.pdf").respond_with_data(PDF_BYTES)

        with pytest.raises(FetchRefusedError, match=r"127\.0\.0\.1"):
            local_guard(httpserver).fetch(
                local_url(httpserver, "/start"), incoming / "paper.part"
            )
        assert [request.path for request, _ in httpserver.log] == ["/start"]
        assert not (incoming / "paper.part").exists()

    def test_follows_relative_redirect_on_listed_host(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/abs/1").respond_with_data(
            "", status=301, headers={"Location": "/pdf/1"}
        )
        httpserver.expect_request("/pdf/1").respond_with_data(PDF_BYTES)

        result = local_guard(httpserver).fetch(
            local_url(httpserver, "/abs/1"), incoming / "paper.part"
        )

        assert result.source_url == local_url(httpserver, "/abs/1")
        assert result.final_url == local_url(httpserver, "/pdf/1")

    def test_stops_after_five_redirects(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        for hop in range(7):
            httpserver.expect_request(f"/hop{hop}").respond_with_data(
                "", status=302, headers={"Location": f"/hop{hop + 1}"}
            )

        with pytest.raises(FetchRefusedError, match="redirect"):
            local_guard(httpserver).fetch(
                local_url(httpserver, "/hop0"), incoming / "paper.part"
            )
        assert len(httpserver.log) == 6

    def test_http_error_is_refused_with_status(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/gone.pdf").respond_with_data("no", status=404)

        with pytest.raises(FetchRefusedError, match="404"):
            local_guard(httpserver).fetch(
                local_url(httpserver, "/gone.pdf"), incoming / "paper.part"
            )


class TestContent:
    def test_html_is_refused_and_deleted(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/paper.pdf").respond_with_data(
            "<html>bot check</html>", content_type="text/html"
        )

        with pytest.raises(FetchRefusedError, match="not a PDF"):
            local_guard(httpserver).fetch(
                local_url(httpserver, "/paper.pdf"), incoming / "paper.part"
            )
        assert list(incoming.iterdir()) == []

    def test_declared_oversize_is_refused(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/big.pdf").respond_with_data(PDF_BYTES)

        with pytest.raises(FetchRefusedError, match="larger than"):
            local_guard(httpserver, max_bytes=1000).fetch(
                local_url(httpserver, "/big.pdf"), incoming / "paper.part"
            )
        assert list(incoming.iterdir()) == []

    def test_undeclared_oversize_aborts_mid_stream(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        sent: list[int] = []

        def endless() -> Iterator[bytes]:
            yield b"%PDF-1.4\n"
            for _ in range(10_000):
                sent.append(1)
                yield b"x" * 1024

        # A generator body goes out chunked, with no Content-Length to trust.
        httpserver.expect_request("/stream.pdf").respond_with_response(
            Response(endless(), content_type="application/pdf")
        )

        with pytest.raises(FetchRefusedError, match="larger than"):
            local_guard(httpserver, max_bytes=64 * 1024).fetch(
                local_url(httpserver, "/stream.pdf"), incoming / "paper.part"
            )
        assert list(incoming.iterdir()) == []
        assert len(sent) < 10_000

    def test_redirect_body_is_not_read(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        sent: list[int] = []

        def endless() -> Iterator[bytes]:
            for _ in range(10_000):
                sent.append(1)
                yield b"x" * 1024

        httpserver.expect_request("/start").respond_with_response(
            Response(endless(), status=302, headers={"Location": "/paper.pdf"})
        )
        httpserver.expect_request("/paper.pdf").respond_with_data(PDF_BYTES)

        result = local_guard(httpserver).fetch(
            local_url(httpserver, "/start"), incoming / "paper.part"
        )

        assert result.size == len(PDF_BYTES)
        assert len(sent) < 10_000

    def test_trickling_body_is_cut_off_at_the_deadline(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        def trickle() -> Iterator[bytes]:
            yield b"%PDF-1.4\n"
            for _ in range(40):
                time.sleep(0.2)
                yield b"x"

        # A declared length keeps the body unchunked, so a single read waits
        # for all of it while each byte arrives well inside the read timeout.
        httpserver.expect_request("/slow.pdf").respond_with_response(
            Response(trickle(), headers={"Content-Length": str(9 + 40)})
        )
        started = time.monotonic()

        with pytest.raises(FetchRefusedError, match="longer than"):
            local_guard(httpserver, total_seconds=1.0).fetch(
                local_url(httpserver, "/slow.pdf"), incoming / "paper.part"
            )
        assert time.monotonic() - started < 4
        assert list(incoming.iterdir()) == []

    def test_a_newline_in_the_url_cannot_forge_a_log_line(
        self, incoming: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        guard = FetchGuard(AllowedSources([]))

        caplog.set_level(logging.INFO, logger="paperorganize")
        with pytest.raises(FetchRefusedError):
            guard.fetch("ftp://x.example/\nfetch url=forged", incoming / "p")

        (record,) = caplog.records
        assert "forged" in record.getMessage()
        assert "\n" not in record.getMessage()

    def test_https_download_succeeds(
        self, https_server: HTTPServer, incoming: Path
    ) -> None:
        https_server.expect_request("/paper.pdf").respond_with_data(PDF_BYTES)

        result = local_guard(https_server).fetch(
            f"https://localhost:{https_server.port}/paper.pdf", incoming / "paper.part"
        )

        assert result.path.read_bytes() == PDF_BYTES

    def test_trickling_https_body_is_cut_off_at_the_deadline(
        self, https_server: HTTPServer, incoming: Path
    ) -> None:
        def trickle() -> Iterator[bytes]:
            yield b"%PDF-1.4\n"
            for _ in range(40):
                time.sleep(0.2)
                yield b"x"

        # TLS wraps the connection in a new socket after it is opened, so the
        # deadline has to reach that one too.
        https_server.expect_request("/slow.pdf").respond_with_response(
            Response(trickle(), headers={"Content-Length": str(9 + 40)})
        )
        started = time.monotonic()

        with pytest.raises(FetchRefusedError, match="longer than"):
            local_guard(https_server, total_seconds=1.0).fetch(
                f"https://localhost:{https_server.port}/slow.pdf",
                incoming / "paper.part",
            )
        assert time.monotonic() - started < 4
        assert list(incoming.iterdir()) == []

    def test_connection_opened_after_the_deadline_is_cut_off(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        def trickle() -> Iterator[bytes]:
            yield b"%PDF-1.4\n"
            for _ in range(40):
                time.sleep(0.2)
                yield b"x"

        def slow_resolve(host: str, port: int, **kwargs: Any) -> Any:
            # The deadline passes while resolving, before any socket exists.
            time.sleep(1.5)
            return socket.getaddrinfo(host, port, **kwargs)

        httpserver.expect_request("/slow.pdf").respond_with_response(
            Response(trickle(), headers={"Content-Length": str(9 + 40)})
        )
        started = time.monotonic()

        with pytest.raises(FetchRefusedError, match="longer than"):
            local_guard(httpserver, total_seconds=1.0, resolve=slow_resolve).fetch(
                local_url(httpserver, "/slow.pdf"), incoming / "paper.part"
            )
        assert time.monotonic() - started < 4
        assert list(incoming.iterdir()) == []

    def test_never_overwrites_the_destination(
        self, httpserver: HTTPServer, incoming: Path
    ) -> None:
        httpserver.expect_request("/paper.pdf").respond_with_data(PDF_BYTES)
        existing = incoming / "paper.part"
        existing.write_bytes(b"keep me")

        with pytest.raises(FileExistsError):
            local_guard(httpserver).fetch(local_url(httpserver, "/paper.pdf"), existing)
        assert existing.read_bytes() == b"keep me"


def fake_resolver(
    answers: dict[str, list[str]],
) -> Callable[..., list[tuple[Any, ...]]]:
    """getaddrinfo stand-in: each call for a host pops its next answer."""
    real = socket.getaddrinfo

    def resolve(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in answers:
            return real(host, port, *args, **kwargs)
        address = answers[host].pop(0) if len(answers[host]) > 1 else answers[host][0]
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, int(port)))]

    return resolve


class TestPrivateAddresses:
    @pytest.mark.parametrize(
        "address",
        ["10.0.0.5", "127.0.0.1", "100.100.1.1", "169.254.169.254", "fd12::1"],
    )
    def test_listed_host_resolving_private_is_refused(
        self, address: str, incoming: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            socket, "getaddrinfo", fake_resolver({"papers.example": [address]})
        )
        guard = FetchGuard(AllowedSources([Source("papers.example", "generic", None)]))

        with pytest.raises(FetchRefusedError, match="not a public address"):
            guard.fetch("https://papers.example/p.pdf", incoming / "paper.part")

    def test_any_private_answer_refuses_the_host(
        self, incoming: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def mixed(host: str, port: Any, *args: Any, **kwargs: Any) -> Any:
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443)),
            ]

        monkeypatch.setattr(socket, "getaddrinfo", mixed)
        guard = FetchGuard(AllowedSources([Source("papers.example", "generic", None)]))

        with pytest.raises(FetchRefusedError, match=r"10\.0\.0\.1"):
            guard.fetch("https://papers.example/p.pdf", incoming / "paper.part")

    def test_dns_rebinding_is_caught_at_connect(
        self,
        httpserver_ipv4: HTTPServer,
        incoming: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The check sees a public answer; the connection then goes to loopback."""
        server = httpserver_ipv4
        server.expect_request("/p.pdf").respond_with_data(PDF_BYTES)
        monkeypatch.setattr(
            socket,
            "getaddrinfo",
            fake_resolver({"rebind.example": ["93.184.216.34", "127.0.0.1"]}),
        )
        guard = FetchGuard(
            AllowedSources([Source("rebind.example", "generic", None)]),
            ports=frozenset({80, 443, server.port}),
        )

        with pytest.raises(FetchRefusedError, match=r"connected to 127\.0\.0\.1"):
            guard.fetch(f"http://rebind.example:{server.port}/p.pdf", incoming / "p")
        assert server.log == []
        assert list(incoming.iterdir()) == []
