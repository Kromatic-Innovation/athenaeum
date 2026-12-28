# SPDX-License-Identifier: Apache-2.0
"""Page ``access:`` / ``audience:`` tag parsing and the index-string encoding.

The per-page read filter these tags once fed was removed (reads are decided by
the ``access:`` policy; see ``docs/guides/access-migration.md``). The parsers
remain because the search index still stores each page's tags and
``athenaeum access migrate`` reads them, so their fail-closed parsing is pinned
here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.models import (
    audience_index_string,
    effective_audience,
    parse_audience,
    parse_audience_index_string,
)
from athenaeum.recall_service import recall_search
from tests.store_support import wiki_store

_OPENER = None


@pytest.fixture(autouse=True)
def _real_store_opener(open_test_store):
    """Expose the ``open_test_store`` opener to the module-level helper below."""
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _real_store(root):
    """A real store over *root* (athenaeum#4121); closed at teardown by the opener."""
    return _OPENER(root)


class TestAudienceHelpers:
    def test_parse_audience_clean_list(self) -> None:
        assert parse_audience({"audience": ["Operations", " Voltaire "]}) == [
            "operations",
            "voltaire",
        ]

    def test_parse_audience_missing(self) -> None:
        assert parse_audience({}) == []
        assert parse_audience({"access": "internal"}) == []

    def test_parse_audience_scalar_is_fail_closed(self) -> None:
        # A scalar (not a list) is malformed -> withhold, never raise.
        assert parse_audience({"audience": "operations"}) == []

    def test_parse_audience_bad_entry_voids_list(self) -> None:
        assert parse_audience({"audience": ["ops", 5]}) == []
        assert parse_audience({"audience": ["ops", ""]}) == []

    def test_effective_audience_open_is_public(self) -> None:
        roles, public = effective_audience({"access": "open"})
        assert public is True
        assert roles == set()

    def test_effective_audience_internal_untagged_is_empty(self) -> None:
        roles, public = effective_audience({"access": "internal"})
        assert public is False
        assert roles == set()





    def test_index_string_anchoring(self) -> None:
        # Delimiter anchoring: |ops| must not substring-match |opsadmin|.
        s = audience_index_string({"audience": ["opsadmin"], "access": "internal"})
        assert s == "|opsadmin|"
        assert "|ops|" not in s
        # Public marker is the internal sentinel, never the bare "open" word.
        assert audience_index_string({"access": "open"}) == "|__access_open__|"
        assert audience_index_string({"access": "internal"}) == "|"

    def test_reserved_words_dropped_as_roles(self) -> None:
        # Access-level words + the internal sentinel are not valid role ids.
        assert parse_audience({"audience": ["open"]}) == []
        assert parse_audience({"audience": ["Internal", "personal"]}) == []
        assert parse_audience({"audience": ["__access_open__"]}) == []
        # Real roles survive; a stray reserved word alongside them is dropped.
        assert parse_audience({"audience": ["operations", "open"]}) == ["operations"]

    def test_audience_open_role_is_not_public(self) -> None:
        # SHOULD-1: `audience: [open]` + non-open access must NOT be public —
        # the "open" role is dropped and the page is owner-only.
        meta = {"audience": ["open"], "access": "internal"}
        assert effective_audience(meta) == (set(), False)
        assert audience_index_string(meta) == "|"
        assert "__access_open__" not in audience_index_string(meta)

    def test_parse_audience_index_string_is_the_inverse(self) -> None:
        """``parse_audience_index_string`` (issue athenaeum#1362) round-trips
        every shape ``audience_index_string`` can produce — the inverse-
        parsing helper ``docs/extending/sidecar-adapter-contract.md`` §2.4 calls out
        as missing, for a caller (the sidecar push-telemetry path) that only
        has the stored delimited string, never the original frontmatter."""
        for meta in (
            {"audience": ["opsadmin"], "access": "internal"},
            {"access": "open"},
            {"access": "internal"},
            {"audience": ["opsadmin", "marketing"], "access": "open"},
        ):
            encoded = audience_index_string(meta)
            roles, is_public = parse_audience_index_string(encoded)
            want_roles, want_public = effective_audience(meta)
            assert set(roles) == want_roles
            assert is_public == want_public
            # No duplicate/empty tokens, and roles arrive pre-sorted (same
            # order `delimited_index_string`'s own `sorted({...})` emits).
            assert roles == sorted(set(roles))

    def test_parse_audience_index_string_empty_and_public_only(self) -> None:
        assert parse_audience_index_string("|") == ([], False)
        assert parse_audience_index_string("") == ([], False)
        assert parse_audience_index_string("|__access_open__|") == ([], True)
        assert parse_audience_index_string("|opsadmin|") == (["opsadmin"], False)
        # Anchoring survives the round trip too: "|ops|" must not be produced
        # from "|opsadmin|" (would silently grant a narrower role than stored).
        roles, _ = parse_audience_index_string("|opsadmin|")
        assert "ops" not in roles


# ---------------------------------------------------------------------------
# The tags are not a read filter any more
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend_name", ["keyword", "fts5"])
def test_recall_does_not_filter_on_access_or_audience_tags(
    backend_name: str, tmp_path: Path
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    for slug, tags in (
        ("ops", "audience: [operations]\naccess: internal\n"),
        ("secret", "access: confidential\n"),
        ("home", "access: personal\n"),
        ("open", "access: open\n"),
        ("plain", ""),
    ):
        (wiki / f"{slug}.md").write_text(
            f"---\nname: {slug.title()} Project\n{tags}---\n\nproject body {slug}.\n"
        )
    cache = tmp_path.with_name(tmp_path.name + "-cache")
    if backend_name != "keyword":
        from athenaeum.search import get_backend

        get_backend(backend_name).build_index(_real_store(wiki.parent), cache)
    out = recall_search(
        wiki_store(wiki), "project", 10, search_backend=backend_name, cache_dir=cache
    )
    for slug in ("Ops", "Secret", "Home", "Open", "Plain"):
        assert f"{slug} Project" in out
