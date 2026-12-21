# ABOUTME: What fetch_paper and read_paper do, independent of the MCP transport
# ABOUTME: Names papers by source kind, dedupes, pages text and limits fetch load
# SPDX-License-Identifier: MIT

import datetime
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Protocol
from urllib.parse import unquote, urlparse

from .exceptions import FetchRefusedError
from .fetch_guard import FetchedFile
from .metadata import extract_embedded_metadata, generate_filename
from .metadata_extraction.api_clients import ArxivClient
from .models import PaperMetadata
from .paper_shelf import (
    SAFE_NAME,
    PaperRecord,
    PaperShelf,
    page_summary,
    read_pages,
)
from .sources import AllowedSources, Source, arxiv_id_from_url, arxiv_id_year

logger = logging.getLogger(__name__)

# About 15,000 tokens: under Claude Code's 25,000-token default for one MCP
# result. What claude.ai accepts is untested; tune after the first real run.
MAX_TEXT_CHARS = 60_000
DEFAULT_FETCHES_PER_HOUR = 30
HOUR_SECONDS = 3600.0
# The arxiv library sets no network timeout, so the lookup runs in a thread
# that is abandoned after this long. ArxivClient waits up to 3 s between
# requests, and 10 s is the request timeout the CrossRef client already uses.
METADATA_LOOKUP_SECONDS = 15.0

ArxivLookup = Callable[[str], dict[str, Any] | None]
MetadataExtractor = Callable[[str], PaperMetadata]


class PaperFetcher(Protocol):
    def fetch(self, url: str, destination: Path) -> FetchedFile: ...


class PaperConnector:
    """fetch_paper and read_paper over an allow-list, a fetcher and a shelf."""

    def __init__(
        self,
        sources: AllowedSources,
        fetcher: PaperFetcher,
        shelf: PaperShelf,
        *,
        arxiv_metadata: ArxivLookup | None = None,
        extract_metadata: MetadataExtractor = extract_embedded_metadata,
        today: Callable[[], datetime.date] | None = None,
        fetches_per_hour: int = DEFAULT_FETCHES_PER_HOUR,
        clock: Callable[[], float] = time.monotonic,
        metadata_seconds: float = METADATA_LOOKUP_SECONDS,
    ) -> None:
        self._sources = sources
        self._fetcher = fetcher
        self._shelf = shelf
        self._arxiv_metadata = arxiv_metadata or ArxivClient().get_metadata
        self._extract_metadata = extract_metadata
        self._today = today or (lambda: datetime.datetime.now(tz=datetime.UTC).date())
        self._fetches_per_hour = fetches_per_hour
        self._clock = clock
        self._metadata_seconds = metadata_seconds
        self._recent_fetches: deque[float] = deque()
        self._fetching = threading.Lock()
        shelf.directory.mkdir(parents=True, exist_ok=True)
        shelf.clear_incoming()

    def fetch_paper(self, url: str, name: str | None = None) -> dict[str, Any]:
        """Fetch, name and index a paper; return its metadata and first pages."""
        host = urlparse(url).hostname or ""
        source = self._sources.require(host)
        fetch_url, arxiv_id = self._fetch_url(url, source)
        if not self._fetching.acquire(blocking=False):
            message = "another fetch is running; try again when it finishes"
            raise FetchRefusedError(message)
        try:
            self._count_fetch()
            record, already_saved = self._fetch_and_shelve(
                url, fetch_url, source, arxiv_id, name
            )
        finally:
            self._fetching.release()
        pages = read_pages(self._shelf.directory / record.name, 1, MAX_TEXT_CHARS)
        return {
            **_describe(record),
            "already_saved": already_saved,
            "start_page": pages.start_page,
            "end_page": pages.end_page,
            "next_page": pages.next_page,
            "next_char": pages.next_char,
            "truncated": pages.truncated,
            "text": pages.text,
        }

    def read_paper(
        self,
        name: str,
        start_page: int = 1,
        max_chars: int = MAX_TEXT_CHARS,
        start_char: int = 0,
    ) -> dict[str, Any]:
        """More text of a saved paper, from start_char in start_page on."""
        path = self._shelf.path_of(name)
        limit = max(1, min(max_chars, MAX_TEXT_CHARS))
        pages = read_pages(path, start_page, limit, start_char)
        return {
            "name": name,
            "page_count": pages.page_count,
            "start_page": pages.start_page,
            "end_page": pages.end_page,
            "next_page": pages.next_page,
            "next_char": pages.next_char,
            "truncated": pages.truncated,
            "text": pages.text,
        }

    def _fetch_url(self, url: str, source: Source) -> tuple[str, str | None]:
        if source.kind != "arxiv":
            return url, None
        arxiv_id = arxiv_id_from_url(url)
        if arxiv_id is None:
            message = f"no arXiv id in {url}; use an /abs/<id> or /pdf/<id> link"
            raise FetchRefusedError(message)
        return f"https://{source.host}/pdf/{arxiv_id}", arxiv_id

    def _count_fetch(self) -> None:
        now = self._clock()
        while self._recent_fetches and now - self._recent_fetches[0] >= HOUR_SECONDS:
            self._recent_fetches.popleft()
        if len(self._recent_fetches) >= self._fetches_per_hour:
            wait_minutes = int(
                (HOUR_SECONDS - (now - self._recent_fetches[0])) // 60 + 1
            )
            message = (
                f"limit of {self._fetches_per_hour} fetches per hour reached; "
                f"try again in about {wait_minutes} min"
            )
            raise FetchRefusedError(message)
        self._recent_fetches.append(now)

    def _fetch_and_shelve(
        self,
        url: str,
        fetch_url: str,
        source: Source,
        arxiv_id: str | None,
        name: str | None,
    ) -> tuple[PaperRecord, bool]:
        part = self._shelf.new_incoming_path()
        fetched = self._fetcher.fetch(fetch_url, part)
        try:
            existing = self._shelf.find_by_sha256(fetched.sha256)
            if existing is not None:
                part.unlink()
                return existing, True
            page_count, text_layer = _readable_summary(part, fetched.final_url)
            metadata = self._metadata(fetched, source, arxiv_id, name)
            filename = self._filename(metadata, fetched)
            saved_name = self._shelf.place(part, filename)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        record = PaperRecord(
            name=saved_name,
            sha256=fetched.sha256,
            source_url=url,
            final_url=fetched.final_url,
            fetched_at=datetime.datetime.now(tz=datetime.UTC).isoformat(
                timespec="seconds"
            ),
            bytes=fetched.size,
            page_count=page_count,
            text_layer=text_layer,
            title=metadata.title,
            authors=list(metadata.authors or []),
            year=metadata.year,
            arxiv_id=metadata.arxiv_id,
        )
        try:
            self._shelf.record(record)
        except BaseException:
            # Unindexed, the paper could never be read or deduped.
            (self._shelf.directory / saved_name).unlink(missing_ok=True)
            raise
        logger.info("saved %s sha256=%s from %r", saved_name, fetched.sha256, url)
        return record, False

    def _metadata(
        self,
        fetched: FetchedFile,
        source: Source,
        arxiv_id: str | None,
        name: str | None,
    ) -> PaperMetadata:
        if arxiv_id is not None:
            found = self._lookup_arxiv(arxiv_id)
            if found and found.get("title"):
                return PaperMetadata(
                    title=found["title"],
                    authors=list(found.get("authors") or []),
                    year=found.get("year") or arxiv_id_year(arxiv_id),
                    arxiv_id=arxiv_id,
                )
        metadata = self._pdf_metadata(fetched.path)
        if arxiv_id is not None:
            metadata.arxiv_id = arxiv_id
            # Not the PDF's date: arXiv may have built the file years later.
            metadata.year = arxiv_id_year(arxiv_id)
        if name and arxiv_id is None:
            metadata.title = name
        if not metadata.authors and source.author:
            metadata.authors = [source.author]
        if not metadata.title:
            metadata.title = _download_title(fetched)
        if not metadata.year:
            metadata.year = self._today().year
        return metadata

    def _lookup_arxiv(self, arxiv_id: str) -> dict[str, Any] | None:
        """The arXiv API's metadata, or None if it fails or takes too long."""
        found: list[dict[str, Any] | None] = []

        def lookup() -> None:
            try:
                found.append(self._arxiv_metadata(arxiv_id))
            except Exception:
                logger.warning("arXiv lookup failed for %s", arxiv_id, exc_info=True)

        worker = threading.Thread(target=lookup, name="arxiv-lookup", daemon=True)
        worker.start()
        worker.join(self._metadata_seconds)
        if worker.is_alive():
            logger.warning(
                "arXiv lookup for %s took longer than %.0f s; using PDF metadata",
                arxiv_id,
                self._metadata_seconds,
            )
            return None
        return found[0] if found else None

    def _pdf_metadata(self, path: Path) -> PaperMetadata:
        try:
            return self._extract_metadata(str(path))
        except Exception:
            logger.warning("metadata extraction failed for %s", path, exc_info=True)
            return PaperMetadata()

    @staticmethod
    def _filename(metadata: PaperMetadata, fetched: FetchedFile) -> str:
        fallback = f"paper_{fetched.sha256[:12]}.pdf"
        filename = generate_filename(metadata, fallback)
        return filename if SAFE_NAME.match(filename) else fallback


def _readable_summary(path: Path, url: str) -> tuple[int, str]:
    """page_summary, refusing a file pdfplumber cannot open."""
    try:
        return page_summary(path)
    except Exception as error:
        message = f"{url} is not a readable PDF"
        raise FetchRefusedError(message) from error


def _download_title(fetched: FetchedFile) -> str | None:
    """A title from the Content-Disposition file name, else the URL's last part."""
    for candidate in (
        fetched.content_disposition_filename,
        PurePosixPath(unquote(urlparse(fetched.final_url).path)).name,
    ):
        if candidate:
            stem = PurePosixPath(candidate.replace("\\", "/")).name
            stem = stem.removesuffix(".pdf").removesuffix(".PDF")
            if stem.strip(". "):
                return stem
    return None


def _describe(record: PaperRecord) -> dict[str, Any]:
    return {
        "name": record.name,
        "title": record.title,
        "authors": record.authors,
        "year": record.year,
        "arxiv_id": record.arxiv_id,
        "source_url": record.source_url,
        "final_url": record.final_url,
        "sha256": record.sha256,
        "bytes": record.bytes,
        "page_count": record.page_count,
        "text_layer": record.text_layer,
    }
