# ABOUTME: The hosts the remote MCP server may fetch from, read from mcp.toml
# ABOUTME: Also parses arXiv ids out of arxiv.org /abs/ and /pdf/ URLs
# SPDX-License-Identifier: MIT

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlparse

from .exceptions import FetchRefusedError

SourceKind = Literal["arxiv", "generic"]
SOURCE_KINDS: tuple[SourceKind, ...] = ("arxiv", "generic")

# New-style ids (2401.12345) and old-style archive/number ids (hep-th/9901001,
# math.GT/0309136), each with an optional version suffix.
_ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z][a-z\-]*(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?"
# arXiv opened in 1991, so two-digit years from 91 up are the 1990s.
ARXIV_FIRST_YEAR = 1991
_ARXIV_PATH = re.compile(rf"^/(?:abs|pdf)/({_ARXIV_ID})(?:\.pdf)?/?$")


@dataclass(frozen=True)
class Source:
    """One allowed host, how papers from it are named, and its default author."""

    host: str
    kind: SourceKind
    author: str | None


class AllowedSources:
    """The exact hosts fetches may start at and every redirect may land on."""

    def __init__(self, sources: list[Source]) -> None:
        self._by_host = {source.host: source for source in sources}

    @classmethod
    def load(cls, path: Path) -> "AllowedSources":
        """Read [[source]] entries; a missing file allows nothing."""
        if not path.exists():
            return cls([])
        with path.open("rb") as config:
            data = tomllib.load(config)
        return cls([_parse_source(entry, path) for entry in data.get("source", [])])

    def __bool__(self) -> bool:
        return bool(self._by_host)

    def require(self, host: str) -> Source:
        """Return the source for host, or refuse naming the host."""
        source = self._by_host.get(host.lower())
        if source is None:
            raise FetchRefusedError(
                f"host {host!r} is not an allowed source; "
                "add it to ~/.config/paper-organize/mcp.toml to allow it"
            )
        return source


def _parse_source(entry: object, path: Path) -> Source:
    if not isinstance(entry, dict):
        raise TypeError(f"{path}: each [[source]] must be a table")
    host = entry.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"{path}: [[source]] needs a host")
    kind = entry.get("kind")
    if kind not in SOURCE_KINDS:
        raise ValueError(
            f"{path}: source {host!r} has kind {kind!r}; use one of {SOURCE_KINDS}"
        )
    author = entry.get("author")
    if author is not None and not isinstance(author, str):
        raise ValueError(f"{path}: source {host!r} author must be a string")
    return Source(host.strip().lower(), cast("SourceKind", kind), author)


def arxiv_id_year(arxiv_id: str) -> int:
    """The year an arXiv id was given out: both id styles number papers by YYMM."""
    two_digits = int(arxiv_id.rsplit("/", 1)[-1][:2])
    return two_digits + (1900 if two_digits >= ARXIV_FIRST_YEAR % 100 else 2000)


def arxiv_id_from_url(url: str) -> str | None:
    """Return the arXiv id, version kept, from an /abs/ or /pdf/ URL."""
    match = _ARXIV_PATH.match(urlparse(url).path)
    return match.group(1) if match else None
