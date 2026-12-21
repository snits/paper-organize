# ABOUTME: Tests for the remote server's allowed-source list and arXiv id parsing
# ABOUTME: Covers mcp.toml loading, refusal of unlisted hosts and arXiv URL forms
# SPDX-License-Identifier: MIT

from pathlib import Path

import pytest

from paperorganize.exceptions import FetchRefusedError
from paperorganize.sources import (
    AllowedSources,
    Source,
    arxiv_id_from_url,
    arxiv_id_year,
)

EXAMPLE_TOML = """
[[source]]
host = "arxiv.org"
kind = "arxiv"

[[source]]
host = "Assets.Claude.com"
kind = "generic"
author = "Anthropic"
"""


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "mcp.toml"
    path.write_text(text)
    return path


class TestLoading:
    def test_reads_sources_and_lowercases_hosts(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(write_config(tmp_path, EXAMPLE_TOML))

        assert sources.require("arxiv.org") == Source("arxiv.org", "arxiv", None)
        assert sources.require("assets.claude.com") == Source(
            "assets.claude.com", "generic", "Anthropic"
        )

    def test_missing_file_refuses_every_host(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(tmp_path / "absent.toml")

        assert not sources
        with pytest.raises(FetchRefusedError, match=r"arxiv\.org"):
            sources.require("arxiv.org")

    def test_empty_list_refuses_every_host(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(write_config(tmp_path, ""))

        assert not sources
        with pytest.raises(FetchRefusedError):
            sources.require("arxiv.org")

    def test_unknown_kind_is_a_config_error(self, tmp_path: Path) -> None:
        path = write_config(tmp_path, '[[source]]\nhost = "x.org"\nkind = "ftp"\n')

        with pytest.raises(ValueError, match="kind"):
            AllowedSources.load(path)

    def test_missing_host_is_a_config_error(self, tmp_path: Path) -> None:
        path = write_config(tmp_path, '[[source]]\nkind = "generic"\n')

        with pytest.raises(ValueError, match="host"):
            AllowedSources.load(path)


class TestHostMatching:
    def test_unlisted_host_is_refused_by_name(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(write_config(tmp_path, EXAMPLE_TOML))

        with pytest.raises(FetchRefusedError, match=r"evil\.example"):
            sources.require("evil.example")

    def test_match_is_exact_not_suffix(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(write_config(tmp_path, EXAMPLE_TOML))

        for host in ("export.arxiv.org", "arxiv.org.evil.example", "xarxiv.org"):
            with pytest.raises(FetchRefusedError):
                sources.require(host)

    def test_host_match_ignores_case(self, tmp_path: Path) -> None:
        sources = AllowedSources.load(write_config(tmp_path, EXAMPLE_TOML))

        assert sources.require("ARXIV.ORG").kind == "arxiv"


class TestArxivIdFromUrl:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://arxiv.org/abs/2401.12345", "2401.12345"),
            ("https://arxiv.org/abs/2401.12345v2", "2401.12345v2"),
            ("https://arxiv.org/pdf/2401.12345v3", "2401.12345v3"),
            ("https://arxiv.org/pdf/2401.12345v3.pdf", "2401.12345v3"),
            ("https://arxiv.org/abs/1706.03762?context=cs", "1706.03762"),
            ("https://arxiv.org/abs/cs/0112017", "cs/0112017"),
            ("https://arxiv.org/pdf/hep-th/9901001v1", "hep-th/9901001v1"),
            ("https://arxiv.org/abs/math.GT/0309136", "math.GT/0309136"),
        ],
    )
    def test_extracts_id_and_keeps_version(self, url: str, expected: str) -> None:
        assert arxiv_id_from_url(url) == expected

    @pytest.mark.parametrize(
        "url",
        [
            "https://arxiv.org/list/cs.AI/recent",
            "https://arxiv.org/abs/",
            "https://arxiv.org/abs/not-an-id",
            "https://arxiv.org/abs/2401.12345/../../etc",
        ],
    )
    def test_rejects_urls_without_an_id(self, url: str) -> None:
        assert arxiv_id_from_url(url) is None


class TestArxivIdYear:
    @pytest.mark.parametrize(
        ("arxiv_id", "year"),
        [
            ("2506.06040", 2025),
            ("1706.03762v7", 2017),
            ("0704.0001", 2007),
            ("hep-th/9108001", 1991),
            ("math.GT/0309136", 2003),
            ("cs/0001001v2", 2000),
        ],
    )
    def test_reads_the_year_from_the_id(self, arxiv_id: str, year: int) -> None:
        assert arxiv_id_year(arxiv_id) == year
