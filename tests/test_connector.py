# ABOUTME: Tests for fetch_paper / read_paper behaviour behind the remote MCP server
# ABOUTME: Covers naming by source kind, dedupe, no-overwrite, paged text and load limits
# SPDX-License-Identifier: MIT

import datetime
import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from pdfplumber.page import Page

from paperorganize.connector import (
    DEFAULT_FETCHES_PER_HOUR,
    MAX_TEXT_CHARS,
    PaperConnector,
)
from paperorganize.exceptions import FetchRefusedError
from paperorganize.fetch_guard import FetchedFile
from paperorganize.metadata_extraction.api_clients import ArxivClient, CrossRefClient
from paperorganize.models import PaperMetadata
from paperorganize.paper_shelf import PaperRecord, PaperShelf
from paperorganize.sources import AllowedSources, Source

from .pdf_builder import build_pdf

TODAY = datetime.date(2026, 12, 20)
SOURCES = AllowedSources(
    [
        Source("arxiv.org", "arxiv", None),
        Source("assets.claude.com", "generic", "Anthropic"),
        Source("papers.example", "generic", None),
    ]
)
ATTENTION = {
    "title": "Attention Is All You Need",
    "authors": ["Ashish Vaswani", "Noam Shazeer"],
    "year": 2017,
}


class FakeFetcher:
    """Stands in for FetchGuard: writes the next queued PDF to the destination."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.urls: list[str] = []
        self.disposition: str | None = None
        self.release: threading.Event | None = None
        self.started = threading.Event()

    def fetch(self, url: str, destination: Path) -> FetchedFile:
        self.urls.append(url)
        self.started.set()
        if self.release is not None:
            self.release.wait(5)
        body = self.bodies.pop(0)
        with destination.open("xb") as output:
            output.write(body)
        return FetchedFile(
            path=destination,
            source=SOURCES.require(url.split("/")[2]),
            source_url=url,
            final_url=url,
            connected_address="203.0.113.7",
            sha256=hashlib.sha256(body).hexdigest(),
            size=len(body),
            content_disposition_filename=self.disposition,
        )


def no_arxiv(arxiv_id: str) -> dict[str, Any] | None:
    return None


def make_connector(
    tmp_path: Path,
    fetcher: FakeFetcher,
    arxiv_metadata: Any = no_arxiv,
    **kwargs: Any,
) -> PaperConnector:
    return PaperConnector(
        SOURCES,
        fetcher,
        PaperShelf(tmp_path / "from-claude"),
        arxiv_metadata=arxiv_metadata,
        today=lambda: TODAY,
        **kwargs,
    )


def pdf_files(tmp_path: Path) -> list[str]:
    return sorted(path.name for path in (tmp_path / "from-claude").glob("*.pdf"))


def incoming_files(tmp_path: Path) -> list[str]:
    incoming = tmp_path / "from-claude" / ".incoming"
    return sorted(path.name for path in incoming.glob("*")) if incoming.exists() else []


class TestArxivNaming:
    def test_stalled_arxiv_lookup_falls_back_to_pdf_metadata(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(
            build_pdf(["Attention text"], title="Attention Is All You Need")
        )
        stalled = threading.Event()

        def hanging_arxiv(arxiv_id: str) -> dict[str, Any] | None:
            stalled.wait(10)
            return ATTENTION

        connector = make_connector(
            tmp_path, fetcher, hanging_arxiv, metadata_seconds=0.2
        )
        started = time.monotonic()
        try:
            result = connector.fetch_paper("https://arxiv.org/abs/1706.03762")
        finally:
            stalled.set()

        assert time.monotonic() - started < 5
        assert result["title"] == "Attention Is All You Need"
        assert result["arxiv_id"] == "1706.03762"

    def test_failing_arxiv_lookup_falls_back_to_pdf_metadata(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Text"], title="From The PDF"))

        def broken_arxiv(arxiv_id: str) -> dict[str, Any] | None:
            message = "export.arxiv.org said 503"
            raise RuntimeError(message)

        result = make_connector(tmp_path, fetcher, broken_arxiv).fetch_paper(
            "https://arxiv.org/abs/1706.03762"
        )

        assert result["title"] == "From The PDF"

    def test_fallback_after_a_failed_lookup_asks_no_api_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[str] = []
        monkeypatch.setattr(
            ArxivClient, "get_metadata", lambda _self, paper_id: asked.append(paper_id)
        )
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["arXiv:1706.03762v7"], title="From The PDF"))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://arxiv.org/abs/1706.03762"
        )

        assert result["title"] == "From The PDF"
        assert asked == []

    def test_abs_url_fetches_pdf_by_id_and_names_from_api(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Attention text"]))
        asked: list[str] = []

        def arxiv(arxiv_id: str) -> dict[str, Any]:
            asked.append(arxiv_id)
            return ATTENTION

        result = make_connector(tmp_path, fetcher, arxiv).fetch_paper(
            "https://arxiv.org/abs/1706.03762?context=cs"
        )

        assert fetcher.urls == ["https://arxiv.org/pdf/1706.03762"]
        assert asked == ["1706.03762"]
        assert result["name"] == "Vaswani_2017_Attention_Is_All_You_Need.pdf"
        assert result["arxiv_id"] == "1706.03762"
        assert result["authors"] == ["Ashish Vaswani", "Noam Shazeer"]
        assert result["source_url"] == "https://arxiv.org/abs/1706.03762?context=cs"
        assert pdf_files(tmp_path) == ["Vaswani_2017_Attention_Is_All_You_Need.pdf"]

    def test_versioned_pdf_url_keeps_the_version(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Attention text"]))

        result = make_connector(tmp_path, fetcher, lambda _id: ATTENTION).fetch_paper(
            "https://arxiv.org/pdf/1706.03762v7"
        )

        assert fetcher.urls == ["https://arxiv.org/pdf/1706.03762v7"]
        assert result["arxiv_id"] == "1706.03762v7"
        assert result["name"] == "Vaswani_2017_Attention_Is_All_You_Need.pdf"

    def test_arxiv_url_without_an_id_is_refused(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()

        with pytest.raises(FetchRefusedError, match="arXiv id"):
            make_connector(tmp_path, fetcher).fetch_paper(
                "https://arxiv.org/list/cs.AI/recent"
            )
        assert fetcher.urls == []

    def test_falls_back_to_pdf_metadata_when_api_fails(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(
            build_pdf(["text"], title="Offline Title", author="Grace Hopper")
        )

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://arxiv.org/abs/2401.12345"
        )

        assert result["name"] == "Hopper_2024_Offline_Title.pdf"
        assert result["year"] == 2024
        assert result["arxiv_id"] == "2401.12345"


class TestGenericNaming:
    def test_uses_pdf_metadata_and_fetch_year(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(
            build_pdf(["Body"], title="A Study of Things", author="Ada Lovelace")
        )

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/download/x.pdf"
        )

        assert result["name"] == "Lovelace_2026_A_Study_of_Things.pdf"
        assert result["year"] == 2026

    def test_name_argument_replaces_the_title(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(
            build_pdf(["Body"], title="untitled.dvi", author="Ada Lovelace")
        )

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/x.pdf", name="Notes on the Analytical Engine"
        )

        assert result["name"] == "Lovelace_2026_Notes_on_the_Analytical_Engine.pdf"
        assert result["title"] == "Notes on the Analytical Engine"

    def test_source_author_and_disposition_name_when_pdf_names_nothing(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"]))
        fetcher.disposition = "Claude System Card.pdf"

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://assets.claude.com/m/abc123/original.pdf"
        )

        assert result["name"] == "Anthropic_2026_Claude_System_Card.pdf"
        assert result["authors"] == ["Anthropic"]

    def test_a_cited_paper_does_not_name_the_paper_citing_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ArxivClient, "get_metadata", lambda *_args: ATTENTION)
        monkeypatch.setattr(CrossRefClient, "get_metadata", lambda *_args: ATTENTION)
        fetcher = FakeFetcher()
        fetcher.bodies.append(
            build_pdf(
                ["We build on arXiv:1706.03762 and doi:10.1234/cited.5678"],
                title="System Card",
            )
        )

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://assets.claude.com/card.pdf"
        )

        assert result["name"] == "Anthropic_2026_System_Card.pdf"
        assert result["authors"] == ["Anthropic"]
        assert result["arxiv_id"] is None

    def test_source_author_and_url_name_without_disposition(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"]))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://assets.claude.com/m/abc/model-card%20v2.pdf"
        )

        assert result["name"] == "Anthropic_2026_model-card_v2.pdf"

    def test_name_argument_with_source_author(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"]))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://assets.claude.com/m/abc/original.pdf", name="Responsible Scaling"
        )

        assert result["name"] == "Anthropic_2026_Responsible_Scaling.pdf"

    def test_no_author_anywhere_gives_year_and_title(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"]))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/files/survey.pdf"
        )

        assert result["name"] == "2026_survey.pdf"

    def test_hostile_disposition_name_stays_inside_the_directory(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"]))
        fetcher.disposition = "../../.bashrc"

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/x"
        )

        assert "/" not in result["name"]
        assert not result["name"].startswith(".")
        assert result["name"].endswith(".pdf")
        assert (tmp_path / "from-claude" / result["name"]).is_file()
        assert not (tmp_path / ".bashrc").exists()

    def test_metadata_failure_still_saves_under_a_fallback_name(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        body = build_pdf(["Body"])
        fetcher.bodies.append(body)

        def broken(path: str) -> PaperMetadata:
            message = "extraction exploded"
            raise RuntimeError(message)

        connector = make_connector(tmp_path, fetcher, extract_metadata=broken)
        result = connector.fetch_paper("https://papers.example/files/survey.pdf")

        assert result["name"] == "2026_survey.pdf"


class TestFiles:
    def test_same_bytes_return_the_existing_name(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        body = build_pdf(["Body"], title="Same Paper", author="Ada Lovelace")
        fetcher.bodies.extend([body, body])
        connector = make_connector(tmp_path, fetcher)

        first = connector.fetch_paper("https://papers.example/a.pdf")
        second = connector.fetch_paper("https://papers.example/mirror/a.pdf")

        assert first["already_saved"] is False
        assert second["already_saved"] is True
        assert second["name"] == first["name"]
        assert pdf_files(tmp_path) == [first["name"]]
        assert list((tmp_path / "from-claude" / ".incoming").iterdir()) == []

    def test_name_clash_never_overwrites(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["One"], title="Clash", author="A Lovelace"))
        fetcher.bodies.append(build_pdf(["Two"], title="Clash", author="A Lovelace"))
        connector = make_connector(tmp_path, fetcher)

        first = connector.fetch_paper("https://papers.example/1.pdf")
        second = connector.fetch_paper("https://papers.example/2.pdf")

        assert first["name"] == "Lovelace_2026_Clash.pdf"
        assert second["name"] == "Lovelace_2026_Clash_1.pdf"
        assert "One" in connector.read_paper(first["name"])["text"]
        assert "Two" in connector.read_paper(second["name"])["text"]

    def test_reused_name_never_returns_the_deleted_paper_as_saved(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        one = build_pdf(["One"], title="Clash", author="A Lovelace")
        two = build_pdf(["Two"], title="Clash", author="A Lovelace")
        fetcher.bodies.extend([one, two, one])
        connector = make_connector(tmp_path, fetcher)

        first = connector.fetch_paper("https://papers.example/1.pdf")
        (tmp_path / "from-claude" / first["name"]).unlink()
        second = connector.fetch_paper("https://papers.example/2.pdf")
        again = connector.fetch_paper("https://papers.example/1.pdf")

        assert second["name"] == first["name"]
        assert again["already_saved"] is False
        assert again["name"] == "Lovelace_2026_Clash_1.pdf"
        assert "One" in again["text"]

    def test_index_records_sha_name_source_and_time(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        body = build_pdf(["Body"], title="Indexed", author="Ada Lovelace")
        fetcher.bodies.append(body)

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/i.pdf"
        )

        index = json.loads((tmp_path / "from-claude" / "index.json").read_text())
        entry = index["papers"][hashlib.sha256(body).hexdigest()]
        assert entry["name"] == result["name"]
        assert entry["source_url"] == "https://papers.example/i.pdf"
        assert entry["fetched_at"].startswith("20")

    def test_failure_after_download_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"], title="Doomed"))

        def full_disk(self: PaperShelf, part: Path, filename: str) -> str:
            message = "No space left on device"
            raise OSError(message)

        monkeypatch.setattr(PaperShelf, "place", full_disk)

        with pytest.raises(OSError, match="No space"):
            make_connector(tmp_path, fetcher).fetch_paper(
                "https://papers.example/x.pdf"
            )
        assert fetcher.urls, "the download happened before the failure"
        assert incoming_files(tmp_path) == []
        assert pdf_files(tmp_path) == []

    def test_unreadable_pdf_is_refused_and_leaves_nothing(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(b"%PDF-1.4\nthis is not really a PDF\n")

        with pytest.raises(FetchRefusedError, match="not a readable PDF"):
            make_connector(tmp_path, fetcher).fetch_paper(
                "https://papers.example/broken.pdf"
            )
        assert pdf_files(tmp_path) == []
        assert incoming_files(tmp_path) == []
        assert not (tmp_path / "from-claude" / "index.json").exists()

    def test_failed_index_write_leaves_no_unindexed_paper(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Body"], title="Unindexed"))

        def failing_record(self: PaperShelf, record: PaperRecord) -> None:
            message = "index write failed"
            raise OSError(message)

        monkeypatch.setattr(PaperShelf, "record", failing_record)

        with pytest.raises(OSError, match="index write failed"):
            make_connector(tmp_path, fetcher).fetch_paper(
                "https://papers.example/u.pdf"
            )
        assert pdf_files(tmp_path) == []
        assert incoming_files(tmp_path) == []

    def test_downloads_left_by_a_killed_server_are_swept_at_start(
        self, tmp_path: Path
    ) -> None:
        incoming = tmp_path / "from-claude" / ".incoming"
        incoming.mkdir(parents=True)
        (incoming / "0123abcd.part").write_bytes(b"%PDF-half a download")

        make_connector(tmp_path, FakeFetcher())

        assert incoming_files(tmp_path) == []

    def test_unlisted_host_is_refused_before_fetching(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()

        with pytest.raises(FetchRefusedError, match=r"evil\.example"):
            make_connector(tmp_path, fetcher).fetch_paper("https://evil.example/x.pdf")
        assert fetcher.urls == []


def long_paper(page_count: int, chars_per_page: int) -> bytes:
    return build_pdf(
        [f"Page {n} " + "w" * chars_per_page for n in range(1, page_count + 1)]
    )


class TestText:
    def test_short_paper_returns_everything_with_markers(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Alpha", "Beta"]))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/s.pdf"
        )

        assert result["text"] == "--- page 1 ---\nAlpha\n\n--- page 2 ---\nBeta"
        assert result["page_count"] == 2
        assert result["text_layer"] == "ok"
        assert result["next_page"] is None

    def test_long_paper_is_read_to_the_end_in_parts(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(long_paper(45, 3000))
        connector = make_connector(tmp_path, fetcher)

        result = connector.fetch_paper("https://papers.example/long.pdf")
        assert len(result["text"]) <= MAX_TEXT_CHARS
        assert result["next_page"] is not None
        seen = [result["text"]]
        next_page = result["next_page"]
        while next_page is not None:
            part = connector.read_paper(result["name"], start_page=next_page)
            assert part["start_page"] == next_page
            seen.append(part["text"])
            next_page = part["next_page"]

        text = "\n".join(seen)
        for n in range(1, 46):
            assert text.count(f"--- page {n} ---") == 1
        assert part["end_page"] == 45

    def test_max_chars_limits_a_read(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(long_paper(5, 500))
        connector = make_connector(tmp_path, fetcher)
        name = connector.fetch_paper("https://papers.example/m.pdf")["name"]

        part = connector.read_paper(name, start_page=2, max_chars=1200)

        assert part["start_page"] == 2
        assert part["end_page"] == 3
        assert part["next_page"] == 4
        assert len(part["text"]) <= 1200

    @pytest.mark.parametrize("max_chars", [1, 700, 1000])
    def test_page_longer_than_max_chars_is_read_in_parts_without_loss(
        self, tmp_path: Path, max_chars: int
    ) -> None:
        pages = [
            "".join(chr(97 + (n * 7 + i * i) % 26) for i in range(size))
            for n, size in enumerate((30, 6, 4) if max_chars == 1 else (900, 60, 1500))
        ]
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(pages, title="Long Pages"))
        connector = make_connector(tmp_path, fetcher)
        name = connector.fetch_paper("https://papers.example/m.pdf")["name"]

        read = dict.fromkeys(range(1, 4), "")
        at: dict[str, Any] = {"next_page": 1, "next_char": 0}
        for _ in range(50):
            at = connector.read_paper(
                name,
                start_page=at["next_page"],
                start_char=at["next_char"],
                max_chars=max_chars,
            )
            assert max_chars == 1 or len(at["text"]) <= max_chars
            assert at["truncated"] is (at["next_char"] > 0)
            for piece in at["text"].split("\n\n"):
                marker, _, text = piece.partition("\n")
                read[int(marker.split()[2])] += text
            if at["next_page"] is None:
                break

        assert at["next_page"] is None
        assert at["next_char"] == 0
        assert list(read.values()) == pages

    def test_start_char_past_the_end_of_the_page_is_refused(
        self, tmp_path: Path
    ) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Short"], title="Short"))
        connector = make_connector(tmp_path, fetcher)
        name = connector.fetch_paper("https://papers.example/s.pdf")["name"]

        for start_char in (-1, 6):
            with pytest.raises(FetchRefusedError, match="start_char"):
                connector.read_paper(name, start_char=start_char)

    def test_max_chars_is_capped(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(long_paper(45, 3000))
        connector = make_connector(tmp_path, fetcher)
        name = connector.fetch_paper("https://papers.example/l.pdf")["name"]

        part = connector.read_paper(name, max_chars=10_000_000)

        assert len(part["text"]) <= MAX_TEXT_CHARS

    def test_tightly_set_words_keep_their_spaces(self, tmp_path: Path) -> None:
        sentence = "The first is a multi-head self-attention mechanism"
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf([sentence], word_gap=250))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/tight.pdf"
        )

        assert sentence in result["text"]

    def test_scanned_paper_reports_empty_text_layer(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["", ""]))

        result = make_connector(tmp_path, fetcher).fetch_paper(
            "https://papers.example/scan.pdf"
        )

        assert result["text_layer"] == "empty"
        assert pdf_files(tmp_path) == [result["name"]]

    def test_only_one_page_is_held_in_memory_at_a_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parsed: list[int] = []
        held: list[int] = []
        parse = Page.parse_objects

        def counting_parse(page: Page) -> Any:
            parsed.append(page.page_number)
            held.append(sum(hasattr(other, "_objects") for other in page.pdf.pages))
            return parse(page)

        monkeypatch.setattr(Page, "parse_objects", counting_parse)
        fetcher = FakeFetcher()
        # Pages with no text make the text-layer check walk the whole paper.
        fetcher.bodies.append(build_pdf(["", "", "", "Text"]))

        make_connector(tmp_path, fetcher).fetch_paper("https://papers.example/x.pdf")

        assert parsed == [1, 2, 3, 4, 1, 2, 3, 4]
        assert set(held) == {0}

    def test_start_page_past_the_end_is_refused(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["Only"]))
        connector = make_connector(tmp_path, fetcher)
        name = connector.fetch_paper("https://papers.example/o.pdf")["name"]

        with pytest.raises(FetchRefusedError, match="page"):
            connector.read_paper(name, start_page=2)


class TestReadOnlyIndexedNames:
    def test_unknown_name_is_refused(self, tmp_path: Path) -> None:
        connector = make_connector(tmp_path, FakeFetcher())

        with pytest.raises(FetchRefusedError, match="fetch_paper"):
            connector.read_paper("Nobody_2020_Nothing.pdf")

    def test_pdf_in_the_directory_but_not_the_index_is_refused(
        self, tmp_path: Path
    ) -> None:
        connector = make_connector(tmp_path, FakeFetcher())
        (tmp_path / "from-claude" / "private.pdf").write_bytes(build_pdf(["secret"]))

        with pytest.raises(FetchRefusedError):
            connector.read_paper("private.pdf")

    @pytest.mark.parametrize(
        "name", ["../secret.pdf", "/etc/passwd", "sub/dir.pdf", "index.json"]
    )
    def test_path_like_names_are_refused_even_if_indexed(
        self, tmp_path: Path, name: str
    ) -> None:
        connector = make_connector(tmp_path, FakeFetcher())
        shelf = PaperShelf(tmp_path / "from-claude")
        (tmp_path / "secret.pdf").write_bytes(build_pdf(["secret"]))
        (tmp_path / "from-claude" / "sub").mkdir()
        (tmp_path / "from-claude" / "sub" / "dir.pdf").write_bytes(build_pdf(["x"]))
        # A hand-edited or corrupted index must not turn into a path.
        shelf.record(
            PaperRecord(
                name=name,
                sha256="0" * 64,
                source_url="https://papers.example/p.pdf",
                final_url="https://papers.example/p.pdf",
                fetched_at="2026-12-20T00:00:00+00:00",
                bytes=1,
                page_count=1,
                text_layer="ok",
            )
        )
        target = (
            Path(name) if Path(name).is_absolute() else tmp_path / "from-claude" / name
        )
        assert target.is_file(), "the name must point at a real file"

        with pytest.raises(FetchRefusedError):
            connector.read_paper(name)

    def test_dot_dot_is_refused(self, tmp_path: Path) -> None:
        connector = make_connector(tmp_path, FakeFetcher())

        with pytest.raises(FetchRefusedError):
            connector.read_paper("..")


class TestLoad:
    def test_default_hourly_limit_is_30(self) -> None:
        assert DEFAULT_FETCHES_PER_HOUR == 30

    def test_fetches_over_the_hourly_limit_are_refused(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.extend([build_pdf(["a"]), build_pdf(["b"]), build_pdf(["c"])])
        now = [1000.0]
        connector = make_connector(
            tmp_path, fetcher, fetches_per_hour=2, clock=lambda: now[0]
        )

        connector.fetch_paper("https://papers.example/1.pdf")
        connector.fetch_paper("https://papers.example/2.pdf")
        with pytest.raises(FetchRefusedError, match="per hour"):
            connector.fetch_paper("https://papers.example/3.pdf")

        now[0] += 3601
        connector.fetch_paper("https://papers.example/3.pdf")
        assert len(fetcher.urls) == 3

    def test_a_second_fetch_while_one_runs_is_refused(self, tmp_path: Path) -> None:
        fetcher = FakeFetcher()
        fetcher.bodies.append(build_pdf(["slow"]))
        fetcher.release = threading.Event()
        connector = make_connector(tmp_path, fetcher)
        outcome: list[Any] = []
        first = threading.Thread(
            target=lambda: outcome.append(
                connector.fetch_paper("https://papers.example/slow.pdf")
            )
        )
        first.start()
        assert fetcher.started.wait(5)

        with pytest.raises(FetchRefusedError, match="another fetch"):
            connector.fetch_paper("https://papers.example/other.pdf")

        fetcher.release.set()
        first.join(5)
        assert outcome and outcome[0]["name"]
        assert fetcher.urls == ["https://papers.example/slow.pdf"]
