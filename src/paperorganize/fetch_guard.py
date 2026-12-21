# ABOUTME: Downloads one PDF for the remote MCP server from allow-listed public hosts only
# ABOUTME: Checks every redirect hop, resolved and connected addresses, size, time and %PDF- bytes
# SPDX-License-Identifier: MIT

import contextlib
import hashlib
import ipaddress
import logging
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from urllib3 import PoolManager, Timeout
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError as Urllib3Error
from urllib3.response import BaseHTTPResponse

from .exceptions import FetchRefusedError
from .sources import AllowedSources, Source

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_PORTS = frozenset({80, 443})
CONNECT_TIMEOUT_SECONDS = 10.0
# Per recv only: a server sending a byte at a time never trips it, so a
# watchdog shuts the sockets down when TOTAL_SECONDS runs out.
READ_TIMEOUT_SECONDS = 30.0
TOTAL_SECONDS = 120.0
MAX_REDIRECTS = 5
CHUNK_BYTES = 64 * 1024
PDF_MAGIC = b"%PDF-"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
HTTP_OK = 200
# IPv6 forms that wrap an IPv4 address, whose IPv4 part decides.
_WRAPPED_IPV4 = (
    ipaddress.IPv6Network("64:ff9b::/96"),  # NAT64
    ipaddress.IPv6Network("::/96"),  # IPv4-compatible, deprecated
)
# Deprecated site-local, which is_global still calls global.
_SITE_LOCAL = ipaddress.IPv6Network("fec0::/10")

AddressPolicy = Callable[[str], bool]
Resolver = Callable[..., list[tuple[Any, ...]]]


def is_public_address(address: str) -> bool:
    """Whether a connection to this address leaves the host and its private networks.

    is_global alone is not enough: Python calls multicast and IPv6
    site-local global, and IPv4-mapped, IPv4-compatible and NAT64 IPv6
    addresses can wrap loopback or RFC 1918.
    """
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(
        address.split("%", 1)[0]
    )
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _SITE_LOCAL:
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in _WRAPPED_IPV4):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


@dataclass
class FetchedFile:
    """A PDF saved by the guard, and where it came from."""

    path: Path
    source: Source
    source_url: str
    final_url: str
    connected_address: str
    sha256: str
    size: int
    content_disposition_filename: str | None


@dataclass
class _Attempt:
    """What one fetch has done so far, for the log line and the watchdog."""

    url: str
    final_url: str = ""
    peers: list[str] = field(default_factory=list)
    sockets: list[socket.socket] = field(default_factory=list)
    expired: threading.Event = field(default_factory=threading.Event)
    size: int = 0

    def expire(self) -> None:
        """Out of time: unblock any read in progress by shutting its socket."""
        self.expired.set()
        for sock in list(self.sockets):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def hang_up(self) -> None:
        """End every connection made so far; an open handle would keep it alive."""
        for sock in self.sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        self.sockets.clear()


class FetchGuard:
    """Fetches PDFs only from allowed sources, only over the public internet."""

    def __init__(
        self,
        sources: AllowedSources,
        *,
        address_policy: AddressPolicy = is_public_address,
        ports: frozenset[int] = DEFAULT_PORTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        total_seconds: float = TOTAL_SECONDS,
        resolve: Resolver | None = None,
    ) -> None:
        self._sources = sources
        self._address_policy = address_policy
        self._ports = ports
        self._max_bytes = max_bytes
        self._total_seconds = total_seconds
        self._resolve = resolve

    def fetch(self, url: str, destination: Path) -> FetchedFile:
        """Download url to destination, which must not exist yet.

        Raises FetchRefusedError when any check fails; nothing is left at
        destination then.
        """
        attempt = _Attempt(url)
        watchdog = threading.Timer(self._total_seconds, attempt.expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            result = self._fetch(url, destination, attempt)
        except Exception as error:
            if attempt.expired.is_set():
                refusal = FetchRefusedError(self._too_slow())
                self._log(attempt, f"refused: {refusal.message}")
                raise refusal from error
            if isinstance(error, FetchRefusedError):
                self._log(attempt, f"refused: {error.message}")
            else:
                self._log(attempt, f"failed: {error}")
            raise
        finally:
            watchdog.cancel()
            attempt.hang_up()
        self._log(attempt, "ok")
        return result

    def _fetch(self, url: str, destination: Path, attempt: _Attempt) -> FetchedFile:
        source = self._check_url(url)
        pool = self._pool_manager(attempt)
        current = url
        try:
            for hop in range(MAX_REDIRECTS + 1):
                if hop:
                    self._check_url(current)
                attempt.final_url = current
                response = self._request(pool, current)
                if response.status in REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    # Close without reading: a redirect's body is never wanted
                    # and may be endless.
                    response.close()
                    attempt.hang_up()
                    if not location:
                        raise FetchRefusedError(
                            f"redirect from {current} has no Location"
                        )
                    current = urljoin(current, location)
                    continue
                return self._save(response, destination, attempt, source, url, current)
            raise FetchRefusedError(f"more than {MAX_REDIRECTS} redirects from {url}")
        finally:
            pool.clear()

    def _check_url(self, url: str) -> Source:
        """Refuse a URL by shape, by host, then by every address it resolves to."""
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise FetchRefusedError(
                f"scheme {parsed.scheme!r} is not http or https: {url}"
            )
        if parsed.username is not None or parsed.password is not None:
            raise FetchRefusedError(
                f"URLs with a user name or password are refused: {url}"
            )
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as error:
            raise FetchRefusedError(f"bad port in {url}") from error
        if port not in self._ports:
            raise FetchRefusedError(f"port {port} is not 80 or 443: {url}")
        host = parsed.hostname
        if not host:
            raise FetchRefusedError(f"no host in {url}")
        source = self._sources.require(host)
        for address in self._addresses(host, port):
            if not self._address_policy(address):
                raise FetchRefusedError(
                    f"{host} resolves to {address}, not a public address"
                )
        return source

    def _addresses(self, host: str, port: int) -> list[str]:
        resolve = self._resolve or socket.getaddrinfo
        try:
            answers = resolve(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise FetchRefusedError(f"cannot resolve {host}: {error}") from error
        return [str(answer[4][0]) for answer in answers]

    def _pool_manager(self, attempt: _Attempt) -> PoolManager:
        """A pool whose connections refuse a non-public peer before sending a byte."""
        check = self._check_peer
        too_slow = self._too_slow()

        def checked(sock: socket.socket) -> socket.socket:
            try:
                peer = str(sock.getpeername()[0])
                check(peer)
                # A duplicate, because TLS takes the descriptor away from the
                # socket it wraps; shutting either one ends the connection.
                handle = sock.dup()
            except BaseException:
                sock.close()
                raise
            attempt.peers.append(peer)
            # Record first, then look: expire() sets the flag before it walks
            # the list, so a socket opened as time runs out is caught by one
            # side or the other.
            attempt.sockets.append(handle)
            if attempt.expired.is_set():
                sock.close()
                raise FetchRefusedError(too_slow)
            return sock

        class CheckedHTTPConnection(HTTPConnection):
            def _new_conn(self) -> socket.socket:
                return checked(super()._new_conn())

        class CheckedHTTPSConnection(HTTPSConnection):
            def _new_conn(self) -> socket.socket:
                return checked(super()._new_conn())

        class CheckedHTTPPool(HTTPConnectionPool):
            ConnectionCls = CheckedHTTPConnection

        class CheckedHTTPSPool(HTTPSConnectionPool):
            ConnectionCls = CheckedHTTPSConnection

        # urllib3 reads no proxy settings from the environment, so the peer
        # checked here is the paper's host, never a proxy.
        pool = PoolManager(num_pools=2, maxsize=1)
        pool.pool_classes_by_scheme = {
            "http": CheckedHTTPPool,
            "https": CheckedHTTPSPool,
        }
        return pool

    def _check_peer(self, address: str) -> None:
        if not self._address_policy(address):
            raise FetchRefusedError(f"connected to {address}, not a public address")

    def _request(self, pool: PoolManager, url: str) -> BaseHTTPResponse:
        try:
            return pool.request(
                "GET",
                url,
                headers={
                    "Accept": "application/pdf",
                    "Accept-Encoding": "identity",
                    "User-Agent": "paper-organize-mcp",
                },
                redirect=False,
                retries=False,
                preload_content=False,
                timeout=Timeout(
                    connect=CONNECT_TIMEOUT_SECONDS, read=READ_TIMEOUT_SECONDS
                ),
            )
        except Urllib3Error as error:
            raise FetchRefusedError(f"could not fetch {url}: {error}") from error

    def _save(
        self,
        response: BaseHTTPResponse,
        destination: Path,
        attempt: _Attempt,
        source: Source,
        source_url: str,
        final_url: str,
    ) -> FetchedFile:
        try:
            if response.status != HTTP_OK:
                raise FetchRefusedError(f"HTTP {response.status} from {final_url}")
            declared = response.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > self._max_bytes:
                raise FetchRefusedError(self._too_large(final_url))
            digest = self._stream_to(response, destination, attempt)
        finally:
            response.release_conn()
        return FetchedFile(
            path=destination,
            source=source,
            source_url=source_url,
            final_url=final_url,
            connected_address=attempt.peers[-1] if attempt.peers else "",
            sha256=digest,
            size=attempt.size,
            content_disposition_filename=_disposition_filename(
                response.headers.get("Content-Disposition")
            ),
        )

    def _stream_to(
        self,
        response: BaseHTTPResponse,
        destination: Path,
        attempt: _Attempt,
    ) -> str:
        digest = hashlib.sha256()
        head = b""
        try:
            with destination.open("xb") as output:
                try:
                    for chunk in response.stream(CHUNK_BYTES, decode_content=False):
                        attempt.size += len(chunk)
                        if attempt.size > self._max_bytes:
                            raise FetchRefusedError(self._too_large(attempt.final_url))
                        if len(head) < len(PDF_MAGIC):
                            head += chunk[: len(PDF_MAGIC)]
                            if len(head) >= len(PDF_MAGIC):
                                _check_magic(head, attempt.final_url)
                        digest.update(chunk)
                        output.write(chunk)
                except Urllib3Error as error:
                    raise FetchRefusedError(
                        f"download of {attempt.final_url} failed: {error}"
                    ) from error
                # A shut-down socket can read as a clean end of a body that
                # has no Content-Length, so a short file must not pass.
                self._check_in_time(attempt)
                _check_magic(head, attempt.final_url)
        except FileExistsError:
            raise
        except BaseException:
            destination.unlink(missing_ok=True)
            raise
        return digest.hexdigest()

    def _check_in_time(self, attempt: _Attempt) -> None:
        if attempt.expired.is_set():
            raise FetchRefusedError(self._too_slow())

    def _too_slow(self) -> str:
        return f"fetch took longer than {self._total_seconds:.0f} s"

    def _too_large(self, url: str) -> str:
        return f"{url} is larger than {self._max_bytes // (1024 * 1024)} MiB"

    @staticmethod
    def _log(attempt: _Attempt, result: str) -> None:
        # %r, because a URL may hold a newline that would start a forged line.
        logger.info(
            "fetch url=%r final_url=%r connected=%s bytes=%d result=%r",
            attempt.url,
            attempt.final_url or attempt.url,
            attempt.peers[-1] if attempt.peers else "-",
            attempt.size,
            result,
        )


def _check_magic(head: bytes, url: str) -> None:
    if not head.startswith(PDF_MAGIC):
        raise FetchRefusedError(
            f"{url} is not a PDF (it may be a login, paywall or bot-check page)"
        )


def _disposition_filename(header: str | None) -> str | None:
    """The filename parameter of a Content-Disposition header, unsanitised."""
    if not header:
        return None
    message = Message()
    message["Content-Disposition"] = header
    filename = message.get_filename()
    return filename or None
