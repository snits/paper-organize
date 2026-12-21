# ABOUTME: The remote MCP server's directory of fetched papers and its index.json
# ABOUTME: Places files without overwriting, dedupes by sha256 and reads text page by page
# SPDX-License-Identifier: MIT

import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pdfplumber

from .exceptions import FetchRefusedError

INDEX_NAME = "index.json"
INCOMING_NAME = ".incoming"
# What generate_filename produces after sanitising, and nothing that could
# leave the directory or hide in it.
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]*\.pdf$")
MAX_CLASH_SUFFIX = 1000
# Gap between characters, as a share of their font size, above which they are
# separate words. pdfplumber's default (3 points) runs most words together in
# justified LaTeX; on arXiv 1706.03762 it left 514 run-together tokens of 18+
# letters, and 0.15 left none, with no words split apart (the extra one-letter
# tokens were maths variables).
WORD_GAP_RATIO = 0.15


@dataclass
class PaperRecord:
    """One fetched paper as index.json keeps it, keyed by sha256."""

    name: str
    sha256: str
    source_url: str
    final_url: str
    fetched_at: str
    bytes: int
    page_count: int
    text_layer: str
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    arxiv_id: str | None = None


@dataclass
class PageText:
    """A run of pages, each after a '--- page N ---' marker."""

    text: str
    start_page: int
    end_page: int
    page_count: int
    next_page: int | None
    # Where in next_page to go on: 0 unless its text was cut part-way.
    next_char: int
    truncated: bool


class PaperShelf:
    """The only directory the server writes to, and the only papers it will read."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._incoming = directory / INCOMING_NAME
        self._index_path = directory / INDEX_NAME

    def clear_incoming(self) -> None:
        """Remove downloads a stopped server left half-written.

        Call only while no fetch can be running: at start-up.
        """
        if self._incoming.is_dir():
            for leftover in self._incoming.glob("*.part"):
                leftover.unlink(missing_ok=True)

    def new_incoming_path(self) -> Path:
        """A fresh path in .incoming for a download in progress."""
        self._incoming.mkdir(parents=True, exist_ok=True)
        return self._incoming / f"{uuid.uuid4().hex}.part"

    def find_by_sha256(self, sha256: str) -> PaperRecord | None:
        """The saved paper with these bytes, if its file is still there."""
        record = self._load_index().get(sha256)
        if record is None or not (self.directory / record.name).is_file():
            return None
        return record

    def place(self, part: Path, filename: str) -> str:
        """Move a finished download to filename, adding _1, _2... on a clash.

        A hard link fails rather than replace an existing file, so nothing
        is ever overwritten.
        """
        if not SAFE_NAME.match(filename):
            message = f"unsafe file name {filename!r}"
            raise ValueError(message)
        stem = filename.removesuffix(".pdf")
        for clash in range(MAX_CLASH_SUFFIX):
            candidate = filename if clash == 0 else f"{stem}_{clash}.pdf"
            try:
                os.link(part, self.directory / candidate)
            except FileExistsError:
                continue
            part.unlink()
            return candidate
        message = f"too many papers named {filename}"
        raise FetchRefusedError(message)

    def record(self, record: PaperRecord) -> None:
        """Add or replace the index entry for record.sha256.

        A name belongs to one paper: an older entry with this name describes
        a file that has since been deleted, so it goes.
        """
        records = {
            sha: entry
            for sha, entry in self._load_index().items()
            if entry.name != record.name
        }
        records[record.sha256] = record
        payload = {"papers": {sha: asdict(entry) for sha, entry in records.items()}}
        temporary = self._index_path.with_name(f".{INDEX_NAME}.{uuid.uuid4().hex}")
        temporary.write_text(json.dumps(payload, indent=2, sort_keys=True))
        temporary.replace(self._index_path)

    def path_of(self, name: str) -> Path:
        """The file for a name in the index; anything else is refused."""
        if SAFE_NAME.match(name):
            for record in self._load_index().values():
                if record.name == name:
                    path = self.directory / name
                    if path.is_file():
                        return path
        message = (
            f"no paper named {name!r} was fetched through this connector; "
            "use the name fetch_paper returned"
        )
        raise FetchRefusedError(message)

    def _load_index(self) -> dict[str, PaperRecord]:
        if not self._index_path.exists():
            return {}
        data: dict[str, Any] = json.loads(self._index_path.read_text())
        return {
            sha: PaperRecord(**entry) for sha, entry in data.get("papers", {}).items()
        }


def page_summary(path: Path) -> tuple[int, str]:
    """Page count, and 'ok' if any page has a text layer, else 'empty'."""
    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
        for page in pdf.pages:
            if page.chars:
                return page_count, "ok"
            page.close()
    return page_count, "empty"


def read_pages(
    path: Path, start_page: int, max_chars: int, start_char: int = 0
) -> PageText:
    """Whole pages from start_page while they fit in max_chars.

    A first page that does not fit is cut, and next_page and next_char say
    where to go on. start_char skips that much of start_page's text. Each call
    returns at least one character of a cut page, so reading always moves on.
    """
    parts: list[str] = []
    used = 0
    next_char = 0
    with pdfplumber.open(path) as pdf:
        page_count = len(pdf.pages)
        if not 1 <= start_page <= page_count:
            message = f"start_page {start_page} is outside pages 1-{page_count}"
            raise FetchRefusedError(message)
        end_page = start_page - 1
        for number in range(start_page, page_count + 1):
            page = pdf.pages[number - 1]
            text = page.extract_text(x_tolerance_ratio=WORD_GAP_RATIO) or ""
            # pdfplumber keeps every parsed page until told otherwise, and a
            # page of dense vector figures takes tens of megabytes.
            page.close()
            marker = f"--- page {number} ---\n"
            if number == start_page:
                if not 0 <= start_char <= len(text):
                    message = (
                        f"start_char {start_char} is outside page {number}, "
                        f"which has {len(text)} characters"
                    )
                    raise FetchRefusedError(message)
                text = text[start_char:]
            separator = 2 if parts else 0
            if used + separator + len(marker) + len(text) > max_chars:
                if parts:
                    break
                room = max(1, max_chars - len(marker))
                if len(text) > room:
                    text = text[:room]
                    next_char = start_char + room
            parts.append(marker + text)
            used += separator + len(marker) + len(text)
            end_page = number
            if next_char:
                break
    if next_char:
        next_page: int | None = end_page
    else:
        next_page = end_page + 1 if end_page < page_count else None
    return PageText(
        text="\n\n".join(parts),
        start_page=start_page,
        end_page=end_page,
        page_count=page_count,
        next_page=next_page,
        next_char=next_char,
        truncated=next_char > 0,
    )
