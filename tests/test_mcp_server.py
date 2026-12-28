"""Tests for the MCP memory server module."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from athenaeum import mcp_server, recall_service
from athenaeum.mcp_server import remember_write
from athenaeum.recall_service import _recall_metadata_lines, _snippet, recall_search
from athenaeum.search import score_keyword_page, tokenize_keyword_query
from athenaeum.storage import facade_for
from tests.store_support import wiki_store

_OPENER = None


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


def _store_over(root: Path):
    """A real store over *root*, opened once per test."""
    return _OPENER(root)


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


class TestTokenizeQuery:
    def test_basic_split(self) -> None:
        assert tokenize_keyword_query("hello world") == ["hello", "world"]

    def test_filters_short_tokens(self) -> None:
        assert tokenize_keyword_query("a is the go") == ["is", "the", "go"]

    def test_lowercases(self) -> None:
        assert tokenize_keyword_query("Acme Corp") == ["acme", "corp"]

    def test_splits_on_punctuation(self) -> None:
        assert tokenize_keyword_query("foo-bar/baz") == ["foo", "bar", "baz"]

    def test_empty_string(self) -> None:
        assert tokenize_keyword_query("") == []


# ---------------------------------------------------------------------------
# Score page
# ---------------------------------------------------------------------------


class TestScorePage:
    def test_frontmatter_match_weighted(self) -> None:
        score = score_keyword_page(
            ["acme"], {"name": "Acme Corp", "tags": ["fintech"]}, "Some body text"
        )
        assert score >= 3.0  # frontmatter hit

    def test_body_only_match(self) -> None:
        score = score_keyword_page(["pipeline"], {}, "The pipeline processes raw files")
        assert score == 1.0

    def test_both_match(self) -> None:
        score = score_keyword_page(["acme"], {"name": "Acme Corp"}, "Acme is a company")
        assert score == 4.0  # 3 (frontmatter) + 1 (body)

    def test_no_match(self) -> None:
        score = score_keyword_page(["xyz"], {"name": "Acme"}, "No match here")
        assert score == 0.0

    def test_empty_tokens(self) -> None:
        assert score_keyword_page([], {"name": "Acme"}, "body") == 0.0

    def test_list_tags_scored(self) -> None:
        score = score_keyword_page(["fintech"], {"tags": ["fintech", "client"]}, "body")
        assert score >= 3.0


# ---------------------------------------------------------------------------
# Snippet
# ---------------------------------------------------------------------------


class TestSnippet:
    def test_returns_context_around_match(self) -> None:
        body = "x" * 200 + " KEYWORD " + "y" * 200
        snip = _snippet(body, ["keyword"], max_chars=100)
        assert "keyword" in snip.lower()

    def test_returns_start_when_no_match(self) -> None:
        body = "abcdef" * 50
        snip = _snippet(body, ["zzz"], max_chars=20)
        assert snip.startswith("abcdef")

    def test_short_body(self) -> None:
        snip = _snippet("short", ["short"])
        assert snip == "short"

    def test_match_near_start_trims_tail(self) -> None:
        # Match is early in the body; snippet should keep the match and
        # append an ellipsis for the trimmed tail, not drop the match.
        body = "The KEYWORD appears here. " + "tail " * 200
        snip = _snippet(body, ["keyword"], max_chars=60)
        assert "keyword" in snip.lower()
        assert snip.endswith("…") or len(snip) <= 63

    def test_match_near_end_prefixes_ellipsis(self) -> None:
        # Match is at the end; snippet should prefix an ellipsis so the
        # reader sees the match, not the irrelevant prefix. Uses a
        # realistic max_chars (>=80) so the window can reach the match —
        # the snippet algorithm centers ~80 chars before best_pos, so a
        # smaller max_chars would clip the window before the match.
        body = "lead " * 200 + " KEYWORD tail."
        snip = _snippet(body, ["keyword"], max_chars=200)
        assert "keyword" in snip.lower()
        assert snip.startswith("…")


# ---------------------------------------------------------------------------
# Recall
# ---------------------------------------------------------------------------


class TestRecall:
    def test_recall_finds_matching_page(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme")
        assert "Acme Corp" in result
        assert "score:" in result

    def test_recall_no_match(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "xyznonexistent")
        assert "No wiki pages matched" in result

    def test_recall_missing_dir(self, tmp_path: Path) -> None:
        result = recall_search(wiki_store(tmp_path / "nonexistent" / "wiki"), "test")
        assert "not found" in result

    def test_recall_short_query(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "a")
        assert "too short" in result.lower()

    def test_recall_skips_underscore_files(self, wiki_dir: Path) -> None:
        # The fixture contains _index.md which must be skipped by the
        # backend's `startswith("_")` guard. Direct assertion — previous
        # form was `"score:" not in result or "_index" not in result`,
        # which passes trivially when "No wiki pages matched" is returned
        # (the `a or b` shape masked the actual behavior being tested).
        # MEMORY.md is intentionally not skipped by the search backend —
        # only underscore-prefixed files are filtered. EntityIndex (a
        # different consumer) skips MEMORY.md separately.
        result = recall_search(wiki_store(wiki_dir), "Index")
        assert "_index.md" not in result

    def test_recall_top_k(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "knowledge architecture", top_k=1)
        # After the v0.2.1 backend unification the keyword path no longer
        # reports total-matched; top_k is enforced via a single result block.
        assert result.count("### ") == 1
        assert "Found 1 matching pages" in result

    def test_recall_shows_tags(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme fintech")
        assert "fintech" in result

    def test_recall_top_k_capped(self, wiki_dir: Path) -> None:
        # top_k > _MAX_TOP_K should be silently capped
        result = recall_search(wiki_store(wiki_dir), "Acme", top_k=1_000_000)
        assert "Acme Corp" in result


# ---------------------------------------------------------------------------
# Recall type filter (issue athenaeum#964)
# ---------------------------------------------------------------------------


class TestRecallTypeFilter:
    def test_no_filter_is_byte_identical(self, wiki_dir: Path) -> None:
        before = recall_search(wiki_store(wiki_dir), "Acme fintech")
        after = recall_search(wiki_store(wiki_dir), "Acme fintech", type_filter=None)
        assert before == after

    def test_matching_type_filters_in(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme fintech", type_filter="company")
        assert "Acme Corp" in result

    def test_non_matching_type_filters_out(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme fintech", type_filter="person")
        assert "Acme Corp" not in result

    def test_unrecognized_type_names_known_classes_not_silent(
        self, wiki_dir: Path
    ) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme fintech", type_filter="no-such-class")
        assert "No wiki pages matched" in result
        assert "not a recognized entity class" in result
        # The deployment's real classes (company/feedback, from the wiki_dir
        # fixture) are named so a typo is diagnosable from the response alone.
        assert "company" in result

    def test_unrecognized_type_is_not_an_error(self, wiki_dir: Path) -> None:
        # Must return a string result, never raise.
        result = recall_search(wiki_store(wiki_dir), "Acme fintech", type_filter="bogus")
        assert isinstance(result, str)

    def test_hit_includes_uid_and_type(self, wiki_dir: Path) -> None:
        result = recall_search(wiki_store(wiki_dir), "Acme fintech")
        assert "**Uid:** a1b2c3d4" in result
        assert "**Type:** company" in result

    def test_hit_includes_outbound_links_when_present(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: person\nname: Alice\n---\n\n"
            "Alice knows [[bob-page]] and cites [[carol-page|Carol]].\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert "**Links:** bob-page, carol-page" in result

    def test_hit_omits_links_line_when_none(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: person\nname: Alice\n---\n\nNo links here.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert "**Links:**" not in result


# ---------------------------------------------------------------------------
# Outbound links render as `uid — Name` (issue athenaeum#1845)
# ---------------------------------------------------------------------------


def _links_line(result: str) -> str:
    """The single ``**Links:**`` line in a rendered recall result, or ``""``."""
    for line in result.splitlines():
        if line.startswith("**Links:**"):
            return line
    return ""


def _ranked_hits(result: str) -> list[str]:
    """The hit identity + score lines of a rendered recall result, in order.

    Everything this issue is forbidden to change: which pages came back, in
    what order, with what scores. Deliberately excludes the ``**Links:**``
    line, which is the one thing it IS allowed to change.
    """
    return [
        line
        for line in result.splitlines()
        if line.startswith(("### ", "**Uid:**", "**Path:**")) or "(score:" in line
    ]


class TestOutboundLinkNames:
    """Issue athenaeum#1845: a hit's outbound links render as ``uid — Name``,
    the name resolved from the TARGET page's own frontmatter."""

    def test_resolvable_target_renders_uid_and_name(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice works with [[person-bob]].\n"
        )
        (wiki / "person-bob.md").write_text(
            "---\nuid: person-bob\ntype: person\nname: Bob Stone\n---\n\n"
            "Bob runs the retainer desk.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert _links_line(result) == "**Links:** person-bob — Bob Stone"

    def test_name_is_read_from_the_target_not_the_source(self, tmp_path: Path) -> None:
        """The rendered name must come from the LINKED page's frontmatter --
        a regression that echoed the source hit's own name would still
        produce a well-formed ``uid — Name`` line."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice works with [[person-bob]].\n"
        )
        (wiki / "person-bob.md").write_text(
            "---\nuid: person-bob\ntype: person\nname: Bob Stone\n---\n\n"
            "Bob runs the retainer desk.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert "Bob Stone" in _links_line(result)
        assert "Alice" not in _links_line(result)

    def test_uid_slug_filename_resolves(self, tmp_path: Path) -> None:
        """Real wiki pages are written ``<uid>-<slug>.md``
        (``WikiEntity.filename``); the eval corpora write a flat
        ``<uid>.md``. Both must resolve."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice reports to [[c1d2]].\n"
        )
        (wiki / "c1d2-carol-vance.md").write_text(
            "---\nuid: c1d2\ntype: person\nname: Carol Vance\n---\n\n"
            "Carol chairs the board.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert _links_line(result) == "**Links:** c1d2 — Carol Vance"

    def test_prefix_candidate_with_a_different_uid_is_not_accepted(
        self, tmp_path: Path
    ) -> None:
        """``person-dara`` prefixes ``person-dara-holt.md``, whose uid is
        ``person-dara-holt`` -- a different entity. The page's own
        frontmatter uid settles it, so the unrelated target falls back to the
        bare uid rather than borrowing a wrong name."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice mentions [[person-dara]].\n"
        )
        (wiki / "person-dara-holt.md").write_text(
            "---\nuid: person-dara-holt\ntype: person\nname: Dara Holt\n---\n\n"
            "Dara leads engagements.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert _links_line(result) == "**Links:** person-dara"

    def test_unresolvable_target_renders_the_bare_uid(self, tmp_path: Path) -> None:
        """AC: never an empty dash, never a dropped link."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice cites [[person-bob]] and [[no-such-page]].\n"
        )
        (wiki / "person-bob.md").write_text(
            "---\nuid: person-bob\ntype: person\nname: Bob Stone\n---\n\n"
            "Bob runs the retainer desk.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert (
            _links_line(result)
            == "**Links:** person-bob — Bob Stone, no-such-page"
        )

    def test_target_without_a_name_renders_the_bare_uid(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice cites [[thing-nameless]].\n"
        )
        (wiki / "thing-nameless.md").write_text(
            "---\nuid: thing-nameless\ntype: note\n---\n\nNo name field here.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert _links_line(result) == "**Links:** thing-nameless"
        assert "—" not in _links_line(result)

    def test_page_with_no_outbound_links_renders_no_links_line(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice has no outbound links at all.\n"
        )
        (wiki / "person-bob.md").write_text(
            "---\nuid: person-bob\ntype: person\nname: Bob Stone\n---\n\n"
            "Bob runs the retainer desk.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert "**Links:**" not in result

    def test_alias_half_of_a_piped_wikilink_is_not_the_target(
        self, tmp_path: Path
    ) -> None:
        """``[[slug|alias]]``'s alias is display text; the uid rendered is
        still the slug, now carrying the TARGET's real name rather than the
        author's alias."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "person-alice.md").write_text(
            "---\nuid: person-alice\ntype: person\nname: Alice\n---\n\n"
            "Alice cites [[person-bob|her colleague]].\n"
        )
        (wiki / "person-bob.md").write_text(
            "---\nuid: person-bob\ntype: person\nname: Bob Stone\n---\n\n"
            "Bob runs the retainer desk.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice")
        assert _links_line(result) == "**Links:** person-bob — Bob Stone"


class TestOutboundLinkNamesDoNotAffectRanking:
    """AC: ``must_not_rank`` and relevance-floor behaviour unchanged -- this
    issue changes how a hit is SPELLED, never which hits are returned or in
    what order.

    The proof is an A/B over the one variable this issue introduces: whether
    the link targets resolve to a name. Everything else -- corpus text,
    query, backend -- is held identical, so any difference in the ranked-hit
    lines would be attributable to this change alone.
    """

    @staticmethod
    def _build(root: Path, *, resolvable: bool) -> Path:
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "client-fenwick.md").write_text(
            "---\nuid: client-fenwick\ntype: client\nname: Fenwick Systems\n---\n\n"
            "Fenwick Systems is a retainer client. See [[person-dara]].\n"
        )
        (wiki / "client-corvale.md").write_text(
            "---\nuid: client-corvale\ntype: client\nname: Corvale Holdings\n---\n\n"
            "Corvale Holdings is a retainer client too. See [[person-milo]].\n"
        )
        # The link TARGETS, named so they are lexically unreachable from the
        # query -- they must never enter the ranking on their own, resolvable
        # or not.
        target_stem = "person-dara" if resolvable else "zzz-unlinked-one"
        other_stem = "person-milo" if resolvable else "zzz-unlinked-two"
        (wiki / f"{target_stem}.md").write_text(
            f"---\nuid: {target_stem}\ntype: person\nname: Dara Holt\n---\n\n"
            "Quillbrook.\n"
        )
        (wiki / f"{other_stem}.md").write_text(
            f"---\nuid: {other_stem}\ntype: person\nname: Milo Ashby\n---\n\n"
            "Marrowfen.\n"
        )
        return wiki

    def test_ranked_hits_are_identical_whether_or_not_links_resolve(
        self, tmp_path: Path
    ) -> None:
        resolvable = recall_search(
            wiki_store(self._build(tmp_path / "a", resolvable=True)), "retainer client"
        )
        unresolvable = recall_search(
            wiki_store(self._build(tmp_path / "b", resolvable=False)), "retainer client"
        )
        assert _ranked_hits(resolvable) == _ranked_hits(unresolvable)
        assert _ranked_hits(resolvable) != []

    def test_only_the_links_line_differs(self, tmp_path: Path) -> None:
        resolvable = recall_search(
            wiki_store(self._build(tmp_path / "a", resolvable=True)), "retainer client"
        )
        unresolvable = recall_search(
            wiki_store(self._build(tmp_path / "b", resolvable=False)), "retainer client"
        )
        assert resolvable != unresolvable
        differing = [
            (left, right)
            for left, right in zip(
                resolvable.splitlines(), unresolvable.splitlines(), strict=True
            )
            if left != right
        ]
        assert differing
        assert all(left.startswith("**Links:**") for left, _ in differing)

    def test_a_resolvable_link_target_does_not_enter_the_result_set(
        self, tmp_path: Path
    ) -> None:
        """Resolving a target's NAME must not make that target rank -- the
        ``must_not_rank`` half of the invariant."""
        result = recall_search(
            wiki_store(self._build(tmp_path / "a", resolvable=True)), "retainer client"
        )
        assert "**Uid:** person-dara" not in result
        assert "**Uid:** person-milo" not in result


# ---------------------------------------------------------------------------
# Recall provenance/context header (issue athenaeum#325)
# ---------------------------------------------------------------------------


class TestRecallMetadataLines:
    """Unit tests for the per-hit metadata header builder."""

    def test_full_header_single_line(self) -> None:
        lines = _recall_metadata_lines(
            {
                "source_type": "user-stated",
                "source_ref": "user-stated:2026-04-10",
                "updated": "2026-06-30",
                "valid_from": "2026-04-01",
            }
        )
        assert lines == [
            "**Source:** user-stated (2026-04-10) · "
            "**Updated:** 2026-06-30 · **Valid:** 2026-04-01 → open"
        ]

    def test_valid_until_only_uses_open_lower_bound(self) -> None:
        # (a) a page with valid_until shows its window, open on the missing bound.
        lines = _recall_metadata_lines({"valid_until": "2026-05-01"})
        assert lines == ["**Valid:** open → 2026-05-01"]

    def test_source_from_created_when_ref_dateless(self) -> None:
        # (d) source_type + created date renders the Source line.
        lines = _recall_metadata_lines(
            {"source_type": "document", "created": "2026-02-14T09:00:00"}
        )
        assert lines == ["**Source:** document (2026-02-14)"]

    def test_inferred_source_omitted(self) -> None:
        # Default source_type ("inferred") must not render a Source segment.
        lines = _recall_metadata_lines({"source_type": "inferred"})
        assert lines == []

    def test_no_fields_yields_no_lines(self) -> None:
        assert _recall_metadata_lines({}) == []

    def test_contradiction_flagged_status(self) -> None:
        # (b) a contradiction-flagged page shows the Status line.
        lines = _recall_metadata_lines({"status": "contradiction-flagged"})
        assert lines == [
            "**Status:** contradiction-flagged (see _pending_questions.md)"
        ]

    def test_contradictions_detected_flag_triggers_status(self) -> None:
        lines = _recall_metadata_lines({"contradictions_detected": True})
        assert lines == [
            "**Status:** contradiction-flagged (see _pending_questions.md)"
        ]

    def test_status_capped_at_two_lines(self) -> None:
        lines = _recall_metadata_lines(
            {
                "source_type": "external",
                "source_ref": "https://example.com",
                "updated": "2026-06-30",
                "valid_from": "2026-01-01",
                "valid_until": "2026-12-31",
                "status": "contradiction-flagged",
            }
        )
        assert len(lines) == 2
        assert lines[1].startswith("**Status:**")

    def test_out_of_vocab_source_type_omitted(self) -> None:
        # A typo'd / out-of-vocabulary source_type is not in SOURCE_TYPES and
        # must omit the Source segment, same as the "inferred" default. Pins
        # the "absent/typo'd -> omit" contract the PR body claims.
        assert _recall_metadata_lines({"source_type": "usr-stated"}) == []
        assert _recall_metadata_lines(
            {"source_type": "usr-stated", "source_ref": "usr-stated:2026-04-10"}
        ) == []


class TestRecallHeaderRendering:
    """Integration tests exercising the rendered recall output (athenaeum#325)."""

    def _wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        return wiki

    def test_valid_until_window_rendered(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "deploy_target.md").write_text(
            "---\n"
            "name: Deploy target\n"
            "tags:\n  - infra\n"
            "valid_from: '2026-04-01'\n"
            "valid_until: '2026-12-31'\n"
            "---\n\n"
            "The deploy target is the staging cluster.\n"
        )
        result = recall_search(wiki_store(wiki), "deploy target")
        assert "**Valid:** 2026-04-01 → 2026-12-31" in result

    def test_contradiction_flagged_status_rendered(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "disputed_fact.md").write_text(
            "---\n"
            "name: Disputed fact\n"
            "tags:\n  - contested\n"
            "status: contradiction-flagged\n"
            "---\n\n"
            "This disputed fact has two conflicting sides.\n"
        )
        result = recall_search(wiki_store(wiki), "disputed fact")
        assert "**Status:** contradiction-flagged (see _pending_questions.md)" in result

    def test_plain_page_no_spurious_metadata(self, tmp_path: Path) -> None:
        # (c) a plain page renders at most one extra metadata line and no
        # spurious blank Source:/Valid: segments.
        wiki = self._wiki(tmp_path)
        (wiki / "plain_note.md").write_text(
            "---\n"
            "name: Plain note\n"
            "tags:\n  - misc\n"
            "updated: '2024-04-06'\n"
            "---\n\n"
            "A plain note about the widget pipeline.\n"
        )
        result = recall_search(wiki_store(wiki), "widget pipeline")
        assert "**Updated:** 2024-04-06" in result
        assert "**Source:**" not in result
        assert "**Valid:**" not in result
        assert "**Status:**" not in result

    def test_source_line_rendered(self, tmp_path: Path) -> None:
        # (d) a page with source_type + created shows the Source line.
        wiki = self._wiki(tmp_path)
        (wiki / "sourced_fact.md").write_text(
            "---\n"
            "name: Sourced fact\n"
            "tags:\n  - traced\n"
            "source_type: user-stated\n"
            "source_ref: 'user-stated:2026-04-10'\n"
            "---\n\n"
            "A user-stated fact about the roadmap.\n"
        )
        result = recall_search(wiki_store(wiki), "roadmap fact")
        assert "**Source:** user-stated (2026-04-10)" in result

    def test_bare_page_matches_pre_325_shape(self, tmp_path: Path) -> None:
        # A page with none of source/updated/valid/status renders the original
        # Tags-then-blank-then-snippet shape (no blank athenaeum#325 metadata line
        # inserted) -- with the issue athenaeum#964 Uid/Type lines (always
        # rendered, unlike the omit-at-default athenaeum#325 header) directly
        # after Tags. Issue athenaeum#718's always-rendered Tier line used to
        # follow Type; issue athenaeum#1514 removed it with the tier
        # vocabulary, so Type is now the last header on a bare page (the
        # Scope segment that shared its line stays omit-at-default).
        wiki = self._wiki(tmp_path)
        (wiki / "terse.md").write_text(
            "---\n"
            "name: Terse page\n"
            "tags:\n  - plain\n"
            "---\n\n"
            "A terse page about migrations.\n"
        )
        result = recall_search(wiki_store(wiki), "migrations terse")
        assert "**Tags:** plain\n**Uid:** —\n**Type:** —\n\n" in result
        assert "**Tier:**" not in result



# ---------------------------------------------------------------------------
# Tier + push budget (issue athenaeum#718)
# ---------------------------------------------------------------------------


class TestRecallTierAndPushBudget:
    def _wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        return wiki

    def test_no_tier_segment_for_a_guideline(self, tmp_path: Path) -> None:
        """Issue athenaeum#718 rendered `**Tier:** hot` on a guideline-class
        page; issue athenaeum#1514 retired the vocabulary, so the segment is
        gone. Both former values are asserted absent (here and below) rather
        than just one, because the removal must not leave the header
        rendering one tier and suppressing the other.
        """
        wiki = self._wiki(tmp_path)
        (wiki / "rule.md").write_text(
            "---\nname: A rule\ntype: principle\nmemory_class: guideline\n---\n\n"
            "Always validate input.\n"
        )
        result = recall_search(wiki_store(wiki), "validate input")
        assert "A rule" in result, "the page must still be found"
        assert "**Tier:**" not in result

    def test_no_tier_segment_for_an_entity(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "p.md").write_text(
            "---\nuid: u1\nname: Alice\ntype: person\n---\n\nAlice works here.\n"
        )
        result = recall_search(wiki_store(wiki), "Alice works")
        assert "Alice" in result, "the page must still be found"
        assert "**Tier:**" not in result

    def test_scope_segment_appears_only_with_session_scope(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "p.md").write_text(
            "---\nname: Scoped note\ntype: feedback\nclaimed_scope: org/team\n---\n\n"
            "A scoped note about the rollout.\n"
        )
        without = recall_search(wiki_store(wiki), "scoped rollout")
        assert "**Scope:**" not in without

        withit = recall_search(wiki_store(wiki), "scoped rollout", session_scope="org/team")
        assert "**Scope:** equal" in withit

    def test_unprompted_default_false_is_byte_identical(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "p.md").write_text(
            "---\nname: Plain\ntype: feedback\n---\n\nA plain note about widgets.\n"
        )
        default_call = recall_search(wiki_store(wiki), "plain widgets")
        explicit_false = recall_search(wiki_store(wiki), "plain widgets", unprompted=False)
        assert default_call == explicit_false

    def test_unprompted_includes_warm_tier(self, tmp_path: Path) -> None:
        """Issue athenaeum#1353: `unprompted=True` no longer restricts to the
        `hot` retrieval-cost tier -- the tier-weighted `push_score` formula
        that enforced that gate had no production caller and was deleted.
        A `warm`-by-class-default page (an `entity`) is now included on
        `unprompted=True` exactly as it is on an explicit `recall` call,
        the opposite of this test's pre-athenaeum#1353 assertion."""
        wiki = self._wiki(tmp_path)
        # entity -> warm by class default.
        (wiki / "p.md").write_text(
            "---\nuid: u1\nname: Alice\ntype: person\n---\n\nAlice knows about widgets.\n"
        )
        prompted = recall_search(wiki_store(wiki), "Alice widgets")
        assert "Alice" in prompted

        unprompted = recall_search(wiki_store(wiki), "Alice widgets", unprompted=True)
        assert "Alice" in unprompted

    def test_unprompted_includes_hot_tier(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        (wiki / "rule.md").write_text(
            "---\nname: A rule\ntype: principle\nmemory_class: guideline\n---\n\n"
            "Always validate widgets on input.\n"
        )
        result = recall_search(wiki_store(wiki), "validate widgets", unprompted=True)
        assert "A rule" in result

    @staticmethod
    def _extract_single_block(result: str) -> str:
        """Extract the rendered block for the (only) hit in a 1-result
        `recall_search` output -- the EXACT text a caller's context budget
        actually pays for. This must be the quantity any boundary assertion
        measures against; measuring a sub-component (e.g. just the snippet)
        can pass while the real emitted content overruns the budget."""
        prefix = "Found 1 matching pages:\n\n### 1. "
        assert result.startswith(prefix), result
        return result[len(prefix) :]

    def test_unprompted_enforces_token_budget_at_the_boundary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.push_metrics import estimate_tokens

        wiki = self._wiki(tmp_path)
        query = "validate widgets shipping"
        body = "Always validate widgets thoroughly before shipping any release.\n"
        (wiki / "rule1.md").write_text(
            "---\nname: Rule widget one\ntype: principle\nmemory_class: guideline\n---\n\n"
            + body
        )
        # A generous budget admits the one hot hit.
        monkeypatch.delenv("ATHENAEUM_PUSH_TOKEN_BUDGET", raising=False)
        admitted = recall_search(wiki_store(wiki), query, unprompted=True)
        assert "Rule widget one" in admitted

        # Compute the EXACT token cost of the FULLY RENDERED block --
        # path/tags/uid/type/meta/tier-scope/links headers plus the snippet,
        # the same quantity the greedy budget-pack in `_recall_via_backend`
        # must budget against (issue athenaeum#718: metering only the
        # snippet undercounts and lets the budget be consistently
        # overrun -- see
        # `test_unprompted_budget_meters_full_block_not_just_snippet` below
        # for the regression case that would have caught it).
        actual_block = self._extract_single_block(admitted)
        block_tokens = estimate_tokens(actual_block)
        assert block_tokens > 0

        # Exactly at the rendered block's token cost: still admitted (`<=` budget).
        monkeypatch.setenv("ATHENAEUM_PUSH_TOKEN_BUDGET", str(block_tokens))
        at_boundary = recall_search(wiki_store(wiki), query, unprompted=True)
        assert "Rule widget one" in at_boundary

        # One token under: excluded -- the boundary itself.
        monkeypatch.setenv("ATHENAEUM_PUSH_TOKEN_BUDGET", str(block_tokens - 1))
        under_boundary = recall_search(wiki_store(wiki), query, unprompted=True)
        assert "No wiki pages matched" in under_boundary

    def test_unprompted_budget_meters_full_block_not_just_snippet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression test for the metering bug: a page with a SHORT snippet
        but a LONG rendered header (many tags, a claimed_scope, source
        provenance) must have its header overhead counted against the
        budget. A `tokens=estimate_tokens(snip)`-only implementation would
        underestimate this item's cost and let it through at a budget too
        small for what is actually emitted -- this test sets the budget to
        exactly the snippet-only estimate (too small for the real block) and
        asserts the hit is EXCLUDED, which only holds when the full
        rendered block is what gets metered.
        """
        from athenaeum.push_metrics import estimate_tokens

        wiki = self._wiki(tmp_path)
        query = "widgets"
        body = "Widgets ship.\n"  # deliberately tiny snippet
        many_tags = ", ".join(f"tag-{i}" for i in range(30))  # heavy header overhead
        (wiki / "heavy.md").write_text(
            "---\n"
            "name: Heavy header widget page\n"
            "type: principle\n"
            "memory_class: guideline\n"
            f"tags: [{many_tags}]\n"
            "claimed_scope: org/team/project/subproject\n"
            "source_type: user-stated\n"
            "source_ref: 'user-stated:2026-04-10'\n"
            "---\n\n" + body
        )
        monkeypatch.delenv("ATHENAEUM_PUSH_TOKEN_BUDGET", raising=False)
        admitted = recall_search(
            wiki_store(wiki), query, unprompted=True, session_scope="org/team/project/subproject"
        )
        assert "Heavy header widget page" in admitted

        actual_block = self._extract_single_block(admitted)
        block_tokens = estimate_tokens(actual_block)
        snippet_only_tokens = estimate_tokens(_snippet(body, tokenize_keyword_query(query)))

        # The header overhead this page carries (tags/scope/source/tier)
        # must dwarf the snippet alone -- if this assertion ever fails, the
        # page fixture no longer exercises the bug this test guards against.
        assert block_tokens > snippet_only_tokens * 2

        # Budget set to the snippet-only figure: too small for the real
        # block. Correct behavior is EXCLUSION -- if the implementation
        # regresses to metering `snip` alone, this would incorrectly admit
        # the hit (snippet-only cost fits the budget) even though the real
        # emitted content is more than double that.
        monkeypatch.setenv("ATHENAEUM_PUSH_TOKEN_BUDGET", str(snippet_only_tokens))
        under_real_cost = recall_search(
            wiki_store(wiki), query, unprompted=True, session_scope="org/team/project/subproject"
        )
        assert "No wiki pages matched" in under_real_cost


# ---------------------------------------------------------------------------
# Remember
# ---------------------------------------------------------------------------


class TestRemember:
    def test_writes_raw_file(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "Test observation about Acme")
        assert result.startswith("Saved to")
        # Verify file exists and has content. With no `sources` kwarg
        # the server stamps a default-inferred-source frontmatter
        # block (issue athenaeum#90) and the original body lands underneath.
        files = list((raw / "claude-session").glob("*.md"))
        assert len(files) == 1
        text = files[0].read_text()
        assert "source: claude:inferred" in text
        assert "Test observation about Acme" in text

    def test_custom_source(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "content", source="manual")
        assert "Saved to" in result
        assert (raw / "manual").is_dir()

    def test_filename_format(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        remember_write(facade_for(raw.parent), "content")
        files = list((raw / "claude-session").glob("*.md"))
        # filename: 20260416T123456Z-abcd1234.md
        import re

        assert re.match(r"\d{8}T\d{6}Z-[0-9a-f]{8}\.md", files[0].name)

    def test_rejects_empty_source(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "content", source="!!!")
        assert "Error" in result

    def test_sanitizes_path_traversal(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        # "../../../etc" is sanitized to "etc" (dots and slashes stripped),
        # so it writes safely to raw/etc/ — the sanitization IS the defense
        result = remember_write(facade_for(raw.parent), "content", source="../../../etc")
        assert "Saved" in result
        assert (raw / "etc").is_dir()

    def test_sanitizes_wiki_traversal(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        # "../wiki" is sanitized to "wiki", writing to raw/wiki/ (not the
        # actual wiki root) — safely contained inside raw/
        result = remember_write(facade_for(wiki.parent), "content", source="../wiki")
        assert "Saved" in result
        assert (raw / "wiki").is_dir()

    def test_creates_source_dir(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        remember_write(facade_for(raw.parent), "content", source="new-source")
        assert (raw / "new-source").is_dir()

    def test_append_only(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        r1 = remember_write(facade_for(raw.parent), "first")
        r2 = remember_write(facade_for(raw.parent), "second")
        assert "Saved" in r1
        assert "Saved" in r2
        files = list((raw / "claude-session").glob("*.md"))
        assert len(files) == 2

    def test_rejects_oversized_content(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        huge = "x" * (11 * 1024 * 1024)  # 11 MB
        result = remember_write(facade_for(raw.parent), huge)
        assert "Error" in result
        assert "limit" in result.lower()


class TestRememberSources:
    """Per-claim provenance (issue athenaeum#90) on ``remember_write``."""

    def test_default_inferred_source_warns(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        with caplog.at_level("WARNING", logger="athenaeum.mcp_server"):
            result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "source: claude:inferred" in text
        # Warning surfaces on the server logger, NOT on stdout / MCP wire.
        assert any("no `sources` supplied" in r.getMessage() for r in caplog.records)

    def test_scalar_sources_propagates(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(
            facade_for(raw.parent),
            "Some claim",
            sources="claude:session-2026-05-08",
        )
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "source: claude:session-2026-05-08" in text
        assert "claude:inferred" not in text

    def test_field_sources_wrapper_propagates(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(
            facade_for(raw.parent),
            "Some claim",
            sources={"_field_sources": {"emails": "api:apollo:2026-05-07"}},
        )
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "field_sources:" in text
        assert "emails: api:apollo:2026-05-07" in text

    def test_source_wrapper_structured(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(
            facade_for(raw.parent),
            "Some claim",
            sources={"_source": {"type": "api", "ref": "apollo", "confidence": 0.9}},
        )
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "source:" in text
        assert "type: api" in text
        assert "confidence: 0.9" in text

    def test_bare_dict_without_wrappers_rejected(self, tmp_path: Path) -> None:
        # Per design-lock §4: bare dict (no wrapper keys) is no longer
        # accepted. Caller must use _source / _field_sources.
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(
            facade_for(raw.parent), "Some claim", sources={"emails": "api:apollo:2026-05-07"}
        )
        assert "Error" in result
        assert "_field_sources" in result

    def test_pathological_type_ref_fields(self, tmp_path: Path) -> None:
        # The locked pathological case: a wiki with frontmatter fields
        # literally named ``type`` and ``ref``. Pre-athenaeum#96 this was
        # misclassified as a structured single-source dict; now it must
        # be passed via ``_field_sources`` and round-trip intact.
        raw = tmp_path / "raw"
        raw.mkdir()

        # Bare form is rejected with a wrapper hint.
        bad = remember_write(
            facade_for(raw.parent),
            "Some claim",
            sources={"type": "api:x", "ref": "linkedin:y"},
        )
        assert "Error" in bad
        assert "_field_sources" in bad

        # Wrapped form succeeds and writes the per-field map intact.
        good = remember_write(
            facade_for(raw.parent),
            "Some claim",
            sources={
                "_field_sources": {
                    "type": "api:x",
                    "ref": "linkedin:y",
                }
            },
        )
        assert "Saved to" in good
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "field_sources:" in text
        assert "type: api:x" in text
        assert "ref: linkedin:y" in text

    def test_malformed_scalar_rejected(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        # "Has-Uppercase" matches neither typed nor legacy form.
        result = remember_write(facade_for(raw.parent), "Some claim", sources="Has-Uppercase")
        assert "Error" in result
        assert "invalid `sources`" in result

    def test_merges_with_existing_frontmatter(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        raw.mkdir()
        body = (
            "---\n"
            "uid: deadbeef\n"
            "type: person\n"
            "name: Already Structured\n"
            "---\n"
            "\n"
            "# Body\n"
        )
        result = remember_write(facade_for(raw.parent), body, sources="manual:vcard-import")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        # Existing keys preserved; source merged in.
        assert "uid: deadbeef" in text
        assert "name: Already Structured" in text
        assert "source: manual:vcard-import" in text


# ---------------------------------------------------------------------------
# Default-inferred model + session stamping (issue athenaeum#2148)
# ---------------------------------------------------------------------------


class TestDefaultInferredModelAndSession:
    """``remember()`` with no ``sources`` now also stamps `model:` /
    `originSessionId:` next to the defaulted `claude:inferred` scalar."""

    def test_defaulted_scalar_matches_repair_sentinel_exactly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: the scalar `repair._DEFAULTED_INFERRED_SOURCE` matches is
        byte-identical after this change -- an exact-string regression test,
        not a substring check, so a future edit to the literal is caught
        here rather than only at `repair --backfill-sources` runtime."""
        from athenaeum.repair import _DEFAULTED_INFERRED_SOURCE

        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert f"source: {_DEFAULTED_INFERRED_SOURCE}" in text
        assert _DEFAULTED_INFERRED_SOURCE == "claude:inferred"

    def test_stamps_model_from_anthropic_model_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-7")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-env-1")
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "model: claude-opus-4-7" in text
        assert "originSessionId: sess-env-1" in text

    def test_no_session_env_stamps_no_session_but_still_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3: no `CLAUDE_CODE_SESSION_ID` -> no session stamped, write OK."""
        monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-7")
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        raw = tmp_path / "raw"
        raw.mkdir()
        result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "originSessionId" not in text
        assert "model: claude-opus-4-7" in text

    def test_never_overrides_caller_supplied_model_or_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: a caller-supplied `_model`/`originSessionId` (pre-stamped
        directly into the markdown frontmatter) is never overwritten."""
        monkeypatch.setenv("ANTHROPIC_MODEL", "claude-opus-4-7")
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-env-1")
        raw = tmp_path / "raw"
        raw.mkdir()
        body = (
            "---\n"
            "name: pre-stamped\n"
            "model: caller-declared-model\n"
            "originSessionId: caller-declared-session\n"
            "---\n"
            "Body text.\n"
        )
        result = remember_write(facade_for(raw.parent), body)
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "model: caller-declared-model" in text
        assert "originSessionId: caller-declared-session" in text
        assert "claude-opus-4-7" not in text
        assert "sess-env-1" not in text

    def test_model_falls_back_to_unknown_with_no_env_and_no_transcript(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-no-transcript")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-claude-home"))
        # beside the store: a machine-local transcript folder may not sit inside it
        raw = tmp_path / "kb" / "raw"
        raw.mkdir(parents=True)
        result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "model: unknown" in text

    def test_model_falls_back_to_newest_assistant_record_in_transcript(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rung 2: a capped tail read of the session's own transcript picks
        the NEWEST assistant record's `message.model`, not the first, when
        the model changed mid-session."""
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        session_id = "sess-tail-read"
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session_id)
        claude_home = tmp_path / "claude-home"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
        scope_dir = claude_home / "projects" / "-some-scope"
        scope_dir.mkdir(parents=True)
        records = [
            {"type": "user", "message": {"role": "user", "content": "hi"}},
            {
                "type": "assistant",
                "message": {"role": "assistant", "model": "claude-opus-4-7", "content": []},
            },
            {
                "type": "assistant",
                "message": {"role": "assistant", "model": "claude-haiku-4-5", "content": []},
            },
        ]
        (scope_dir / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n",
            encoding="utf-8",
        )
        # beside the store: a machine-local transcript folder may not sit inside it
        raw = tmp_path / "kb" / "raw"
        raw.mkdir(parents=True)
        result = remember_write(facade_for(raw.parent), "Some claim")
        assert "Saved to" in result
        text = list((raw / "claude-session").glob("*.md"))[0].read_text()
        assert "model: claude-haiku-4-5" in text


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------


class TestCreateServer:
    def test_creates_server_instance(self, tmp_path: Path) -> None:
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        server = create_server(facade_for(wiki.parent))
        assert server is not None

    def test_import_error_without_fastmcp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib
        import sys

        # Temporarily hide fastmcp
        saved = sys.modules.get("fastmcp")
        monkeypatch.setitem(sys.modules, "fastmcp", None)
        try:
            # Re-import to trigger the ImportError path
            import athenaeum.mcp_server as mod

            importlib.reload(mod)  # force fresh import of the function

            with pytest.raises(ImportError, match="FastMCP is required"):
                mod.create_server(
                    facade_for(tmp_path)
                )
        finally:
            if saved is not None:
                monkeypatch.setitem(sys.modules, "fastmcp", saved)
            else:
                monkeypatch.delitem(sys.modules, "fastmcp", raising=False)


# ---------------------------------------------------------------------------
# entity_schema tool + config-derived recall schema (issue athenaeum#964)
# ---------------------------------------------------------------------------


class TestEntitySchemaToolAndConfigDerivedSchema:
    def _build(self, tmp_path: Path):
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        return create_server(facade_for(wiki.parent)), wiki

    def _get_fn(self, server, name: str):
        import asyncio

        async def _run():
            tool = await server.get_tool(name)
            return tool.fn

        return asyncio.run(_run())

    def test_registers_entity_schema_tool(self, tmp_path: Path) -> None:
        import asyncio

        server, _wiki = self._build(tmp_path)

        async def _run() -> set[str]:
            return {t.name for t in await server.list_tools()}

        names = asyncio.run(_run())
        assert "entity_schema" in names

    def test_recall_schema_names_a_declared_type_absent_from_source(
        self, tmp_path: Path
    ) -> None:
        # Issue athenaeum#964: the recall tool schema is COMPUTED from this
        # deployment's own types.md, not a literal enum in the source.
        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        (wiki / "_schema").mkdir()
        (wiki / "_schema" / "types.md").write_text(
            "| Type |\n|---|\n| zzz-deployment-only-type |\n"
        )
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        server = create_server(facade_for(wiki.parent))
        recall_fn = self._get_fn(server, "recall")
        assert "zzz-deployment-only-type" in recall_fn.__doc__

    def test_missing_types_md_does_not_prevent_registration(
        self, tmp_path: Path
    ) -> None:
        # No `_schema/` directory at all -- must degrade gracefully, never
        # hard-fail server construction.
        server, _wiki = self._build(tmp_path)
        recall_fn = self._get_fn(server, "recall")
        assert recall_fn is not None

    def test_empty_types_md_does_not_prevent_registration(self, tmp_path: Path) -> None:
        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        (wiki / "_schema").mkdir()
        (wiki / "_schema" / "types.md").write_text("")
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        server = create_server(facade_for(wiki.parent))
        recall_fn = self._get_fn(server, "recall")
        assert recall_fn is not None

    def test_entity_schema_tool_reports_declared_observed_and_queryable(
        self, tmp_path: Path
    ) -> None:
        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        (wiki / "_schema").mkdir()
        (wiki / "_schema" / "types.md").write_text("| Type |\n|---|\n| person |\n")
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: auto-memory\nname: Memory\n---\n\nBody.\n"
        )
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        server = create_server(facade_for(wiki.parent))
        schema_fn = self._get_fn(server, "entity_schema")
        result = schema_fn()

        assert result["queryable_fields"] == ["type"]
        by_name = {c["name"]: c for c in result["classes"]}
        assert by_name["person"]["declared"] is True
        assert by_name["person"]["observed"] is False
        assert by_name["auto-memory"]["declared"] is False
        assert by_name["auto-memory"]["observed"] is True
        assert by_name["auto-memory"]["count"] == 1

    def test_observed_undeclared_type_is_schema_visible_and_recall_accepts_it(
        self, tmp_path: Path
    ) -> None:
        # Issue athenaeum#964 AC amendment 3 end-to-end: a corpus type absent
        # from types.md is BOTH (a) listed by entity_schema as
        # observed-undeclared and (b) directly usable as a recall(type=...)
        # value -- the schema-authority decision rule is the live corpus,
        # not the declared registry alone.
        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        (wiki / "_schema").mkdir()
        (wiki / "_schema" / "types.md").write_text("| Type |\n|---|\n| person |\n")
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: auto-memory\nname: Auto Memory Page\n---\n\n"
            "Some auto-memory content about widgets.\n"
        )
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server
        from athenaeum.recall_service import recall_search

        server = create_server(facade_for(wiki.parent))
        schema_fn = self._get_fn(server, "entity_schema")
        schema_result = schema_fn()
        by_name = {c["name"]: c for c in schema_result["classes"]}
        assert by_name["auto-memory"]["declared"] is False
        assert by_name["auto-memory"]["observed"] is True

        recall_result = recall_search(wiki_store(wiki), "widgets", type_filter="auto-memory")
        assert "Auto Memory Page" in recall_result


    def test_instructions_mention_entity_schema(self, tmp_path: Path) -> None:
        server, _wiki = self._build(tmp_path)
        assert "entity_schema" in (server.instructions or "")


# ---------------------------------------------------------------------------
# Pending-questions tools (issue athenaeum#61)
# ---------------------------------------------------------------------------


def _seed_pending_wiki(tmp_path: Path, *, answered: bool = False) -> Path:
    """Build a tmp knowledge dir with a seeded `_pending_questions.md`."""
    raw = tmp_path / "raw"
    wiki = tmp_path / "wiki"
    raw.mkdir()
    wiki.mkdir()
    checkbox = "[x]" if answered else "[ ]"
    pending = wiki / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-04-20] Entity: "Acme Corp" (from sessions/test.md)\n'
        f"- {checkbox} Is Acme Series A or Series B after 2026?\n"
        "**Conflict type**: principled\n"
        "**Description**: Prior wiki says Series A; new raw implies Series B.\n"
    )
    return tmp_path


class TestPendingQuestionMCPTools:
    """The two tools registered in `create_server` for issue athenaeum#61.

    We exercise the underlying module helpers (same semantics as the tools)
    and verify the tools themselves are registered on the FastMCP server.
    """

    def test_list_and_resolve_happy_path(self, tmp_path: Path) -> None:
        from athenaeum.answers import list_unanswered, resolve_by_id

        root = _seed_pending_wiki(tmp_path)
        pending_path = root / "wiki" / "_pending_questions.md"

        items = list_unanswered(pending_path)
        assert len(items) == 1
        item = items[0]
        assert set(item.keys()) >= {
            "id",
            "entity",
            "source",
            "question",
            "conflict_type",
            "description",
            "created_at",
        }
        assert item["entity"] == "Acme Corp"

        result = resolve_by_id(pending_path, item["id"], "Series B, closed March 2026.")
        assert result["ok"] is True

        # After resolve, list_unanswered no longer returns this item.
        assert list_unanswered(pending_path) == []

    def test_resolve_not_found(self, tmp_path: Path) -> None:
        from athenaeum.answers import resolve_by_id

        root = _seed_pending_wiki(tmp_path)
        pending_path = root / "wiki" / "_pending_questions.md"
        result = resolve_by_id(pending_path, "nope", "answer")
        assert result["ok"] is False
        assert result["error_code"] == "id_not_found"
        assert "not found" in result["message"]

    def test_list_empty_when_file_missing(self, tmp_path: Path) -> None:
        from athenaeum.answers import list_unanswered

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        assert list_unanswered(wiki / "_pending_questions.md") == []

    def test_tools_registered_on_server(self, tmp_path: Path) -> None:
        """Both `list_pending_questions` + `resolve_question` must be exposed."""
        pytest.importorskip("fastmcp")
        import asyncio

        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        server = create_server(facade_for(wiki.parent))

        # FastMCP exposes tools via `get_tool(name)` (async). We only care
        # that both names resolve without raising.
        async def _lookup() -> tuple[object, object]:
            lpq = await server.get_tool("list_pending_questions")
            rq = await server.get_tool("resolve_question")
            return lpq, rq

        lpq, rq = asyncio.run(_lookup())
        assert lpq is not None
        assert rq is not None

    def test_list_pending_decisions_tool(self, tmp_path: Path) -> None:
        """`list_pending_decisions` unifies questions + merges (issue athenaeum#401)."""
        pytest.importorskip("fastmcp")
        import asyncio

        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        src = wiki / "aa11bb22-lean.md"
        src.write_text("---\nname: Lean Startup\n---\nBML loop.\n", encoding="utf-8")
        (wiki / "_pending_merges.md").write_text(
            "# Pending Merges\n\n"
            '## [2026-06-20] Merge: "startup"\n'
            "- [ ] Approve? Sources: aa11bb22-lean.md\n**Rationale**: r\n"
            f"**Sources**:\n- {src}\n**Confidence**: 0.8\n"
            "**Draft**:\n```markdown\nx\n```\n",
            encoding="utf-8",
        )
        (wiki / "_pending_questions.md").write_text(
            "# Pending Questions\n\n"
            '## [2026-07-01] Entity: "Acme" (from sessions/x.md)\n'
            "- [ ] Still Series A?\n**Conflict type**: principled\n"
            "**Description**: d\n",
            encoding="utf-8",
        )
        server = create_server(facade_for(wiki.parent))

        async def _run() -> dict:
            tool = await server.get_tool("list_pending_decisions")
            return tool.fn()

        result = asyncio.run(_run())
        # Issue athenaeum#1431: the tool now returns a bounded envelope, not a bare
        # list — assert the paging fields alongside the existing item checks.
        assert result["total"] == 2
        assert result["next_offset"] is None
        types = [d["type"] for d in result["items"]]
        assert types == ["merge", "question"]  # oldest (merge) first
        merge = result["items"][0]
        assert merge["payload"]["sources"][0]["title"] == "Lean Startup"
        assert "Lean Startup" in merge["summary"]


# ---------------------------------------------------------------------------
# recall_search extra-roots integration
# ---------------------------------------------------------------------------


class TestRecallSearchExtraRoots:
    """End-to-end: recall must render auto-memory hits with their real
    on-disk path, not a fabricated ``wiki/<auto-memory>/...`` label that
    would 404 for a reader following the link.
    """

    def test_renders_auto_memory_hit_with_root_prefix(self, tmp_path: Path) -> None:
        from athenaeum.search import FTS5Backend

        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "unrelated.md").write_text(
            "---\nname: Unrelated\n---\n\nnothing relevant\n"
        )
        auto_memory = knowledge / "raw" / "auto-memory"
        scope = auto_memory / "-Users-tristankromer-Code"
        scope.mkdir(parents=True)
        (scope / "feedback_develop_first_flow.md").write_text(
            "---\nname: develop-first flow\ntags: [workflow]\n---\n\n"
            "Ship to develop first, promote after CI is green.\n"
        )

        cache = tmp_path / "cache"
        FTS5Backend().build_index(_store_over(wiki.parent), cache, indexed_roots=[auto_memory])

        result = recall_search(
            wiki_store(wiki),
            "develop first flow",
            top_k=3,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=[auto_memory],
        )
        assert "develop-first flow" in result
        # The rendered path must match the indexed ``<root_name>/<relpath>``
        # shape so a downstream agent can reopen the file.
        assert (
            "auto-memory/-Users-tristankromer-Code/" "feedback_develop_first_flow.md"
        ) in result
        # And must NOT hallucinate a ``wiki/`` prefix for extra-root hits.
        assert "wiki/auto-memory" not in result


# ---------------------------------------------------------------------------
# Uncompiled raw notes in recall, no LLM call before first compile
# (issue athenaeum#2313)
# ---------------------------------------------------------------------------


class TestRecallUncompiledClaudeSessionNotes:
    """``remember``-saved notes (``raw/claude-session``) surface in `recall`
    before any compile has run, labelled ``[uncompiled]`` and ranked below
    the compiled wiki -- AC3-AC8.
    """

    def _init_knowledge(self, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
        from athenaeum.init import init_knowledge_dir

        knowledge = tmp_path / "knowledge"
        init_knowledge_dir(knowledge)
        return knowledge, knowledge / "wiki", knowledge / "raw", tmp_path / "cache"

    @pytest.mark.parametrize("search_backend", ["fts5", "vector"])
    def test_remember_then_recall_same_session_no_model_call(
        self, tmp_path: Path, search_backend: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2/AC4: a fact saved via ``remember`` is returned by `recall` for
        a matching query in the SAME session, on an empty ``wiki/``, with no
        LLM credentials in the environment and no model call -- holds for
        both indexed backends once ``remember`` refreshes their index
        (:func:`athenaeum.mcp_server._refresh_extra_root_index`).
        """
        from athenaeum.config import resolve_extra_intake_roots
        from athenaeum.mcp_server import _refresh_extra_root_index

        if search_backend == "vector":
            pytest.importorskip("chromadb")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        result = remember_write(
            facade_for(raw.parent),
            "The launch code for Project Zephyr is ZX-9942.",
            sources="user-stated:test",
        )
        assert result.startswith("Saved to")

        _refresh_extra_root_index(
            search_backend,
            store=_store_over(wiki.parent),
            cache_dir=cache,
            config=None,
        )
        indexed_roots = resolve_extra_intake_roots(knowledge)
        out = recall_search(
            wiki_store(wiki),
            "Zephyr launch code",
            top_k=5,
            search_backend=search_backend,
            cache_dir=cache,
            indexed_roots=indexed_roots,
        )
        assert "ZX-9942" in out
        assert "[uncompiled]" in out

    @pytest.mark.parametrize("transport", [None, "http"])
    def test_remember_tool_with_manual_source_is_recallable_uncompiled(
        self, tmp_path: Path, transport: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#2764: a model that passes ``source="manual"`` to the
        ``remember`` TOOL (what the old description suggested) must still get a
        note that a pre-compile `recall` returns, labelled ``[uncompiled]``.
        """
        import asyncio

        from athenaeum.config import resolve_extra_intake_roots
        from athenaeum.mcp_server import create_server

        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        server = create_server(
            facade_for(wiki.parent),
            search_backend="fts5",
            cache_dir=cache,
            transport=transport,
        )

        async def _remember() -> str:
            return (await server.get_tool("remember")).fn(
                content="The launch code for Project Zephyr is ZX-9942.",
                source="manual",
                sources="user-stated:test",
            )

        assert asyncio.run(_remember()).startswith("Saved to")
        assert not (raw / "manual").exists()
        out = recall_search(
            wiki_store(wiki),
            "Zephyr launch code",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=resolve_extra_intake_roots(knowledge),
        )
        assert "ZX-9942" in out
        assert "[uncompiled]" in out

    @pytest.mark.parametrize("search_backend", ["fts5", "vector"])
    def test_remember_indexes_its_note_without_listing_the_store(
        self, tmp_path: Path, search_backend: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write costs one file, not a listing of every indexed folder."""
        import asyncio

        from athenaeum.config import resolve_extra_intake_roots
        from athenaeum.mcp_server import create_server
        from athenaeum.storage.filestore import FilesystemStore

        if search_backend == "vector":
            pytest.importorskip("chromadb")
        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        (wiki / "older.md").write_text(
            "---\nname: Older\n---\n\nThe older page about Quillon.\n", encoding="utf-8"
        )
        server = create_server(
            facade_for(wiki.parent), search_backend=search_backend, cache_dir=cache
        )
        remember = asyncio.run(server.get_tool("remember")).fn
        remember(content="The launch code for Project Zephyr is ZX-9942.")

        def listing(*args: object, **kwargs: object) -> None:
            raise AssertionError("a folder was listed")

        with monkeypatch.context() as patch:
            patch.setattr(FilesystemStore, "iter_meta", listing)
            remember(content="The second code, for Project Borealis, is BX-1138.")

        for query, found in (
            ("Borealis code", "BX-1138"),
            ("Zephyr launch code", "ZX-9942"),
            ("Quillon", "older.md"),
        ):
            out = recall_search(
                wiki_store(wiki),
                query,
                top_k=5,
                search_backend=search_backend,
                cache_dir=cache,
                indexed_roots=resolve_extra_intake_roots(knowledge),
            )
            assert found in out

    def test_remember_tool_description_does_not_advertise_a_session_dir(
        self, tmp_path: Path
    ) -> None:
        import asyncio

        from athenaeum.mcp_server import create_server

        _k, wiki, raw, _c = self._init_knowledge(tmp_path)
        server = create_server(facade_for(wiki.parent))
        tool = asyncio.run(server.get_tool("remember"))
        desc = (tool.description or "") + json.dumps(tool.parameters)
        assert "manual" not in desc
        assert "raw/<session>" not in desc
        assert "Leave this out" in desc

    def test_keyword_backend_cannot_see_indexed_roots_preexisting_gap(
        self, tmp_path: Path
    ) -> None:
        """AC2: the keyword backend's ``query()`` has no ``indexed_roots``
        parameter and never scans them (``src/athenaeum/search.py``'s
        ``KeywordBackend``) -- a PRE-EXISTING gap (``raw/auto-memory`` has
        never been reachable via ``keyword`` either), not something this
        issue introduces or is asked to fix. Documented here rather than
        silently assumed.
        """
        from athenaeum.config import resolve_extra_intake_roots

        knowledge, wiki, raw, _cache = self._init_knowledge(tmp_path)
        remember_write(facade_for(raw.parent), "Zephyr status note.", sources="user-stated:test")
        indexed_roots = resolve_extra_intake_roots(knowledge)
        out = recall_search(
            wiki_store(wiki),
            "Zephyr status",
            top_k=5,
            search_backend="keyword",
            indexed_roots=indexed_roots,
        )
        assert "No wiki pages matched" in out

    def test_labelled_and_ranked_below_wiki_even_when_more_relevant(
        self, tmp_path: Path
    ) -> None:
        """AC5: a raw/claude-session hit that would OUTSCORE a wiki page on
        pure relevance still ranks below it, and carries the ``[uncompiled]``
        marker -- proves the demotion actually fires rather than passing
        vacuously because the wiki page already won on relevance.
        """
        from athenaeum.config import resolve_extra_intake_roots
        from athenaeum.mcp_server import _refresh_extra_root_index
        from athenaeum.search import FTS5Backend

        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        filler = " ".join(["lorem ipsum filler text about unrelated topics"] * 40)
        (wiki / "project-page.md").write_text(
            f"---\nname: Project Overview\n---\n\n{filler} Somewhere in here the "
            "zephyr launch code is mentioned once.\n"
        )
        remember_write(
            facade_for(raw.parent),
            "zephyr launch code zephyr launch code. zephyr launch code confirmed.",
            sources="user-stated:test",
        )
        _refresh_extra_root_index(
            "fts5", store=_store_over(wiki.parent), cache_dir=cache, config=None
        )
        indexed_roots = resolve_extra_intake_roots(knowledge)

        # Confirm the raw note really does outscore the wiki page on pure
        # relevance, so the demotion asserted below is proven, not vacuous.
        raw_hits = FTS5Backend().query(
            "zephyr launch code", cache, n=5, wiki_store=_store_over(wiki.parent)
        )
        assert raw_hits[0][1] != "Project Overview"

        out = recall_search(
            wiki_store(wiki),
            "zephyr launch code",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=indexed_roots,
        )
        assert "[uncompiled]" in out
        assert out.index("Project Overview") < out.index("[uncompiled]")

    def test_compiled_note_cannot_reappear_as_uncompiled(self, tmp_path: Path) -> None:
        """AC6: once a raw/claude-session note is compiled (the raw file
        deleted and a wiki page written in its place -- the same
        ``raw.path.unlink()`` the librarian's entity-write tier performs on
        every compiled raw file, ``src/athenaeum/librarian.py``), a
        subsequent `recall` surfaces only the compiled wiki page, never the
        stale uncompiled hit.
        """
        from athenaeum.config import resolve_extra_intake_roots
        from athenaeum.mcp_server import _refresh_extra_root_index
        from athenaeum.search import FTS5Backend

        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        result = remember_write(
            facade_for(raw.parent), "Zilch widget approved for launch.", sources="user-stated:test"
        )
        raw_path = Path(result.split("Saved to ")[1])

        _refresh_extra_root_index(
            "fts5", store=_store_over(wiki.parent), cache_dir=cache, config=None
        )
        indexed_roots = resolve_extra_intake_roots(knowledge)
        before = recall_search(
            wiki_store(wiki),
            "Zilch widget launch",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=indexed_roots,
        )
        assert "[uncompiled]" in before

        # Simulate compile.
        raw_path.unlink()
        (wiki / "zilch-widget.md").write_text(
            "---\nname: Zilch Widget\n---\n\nZilch widget approved for launch.\n"
        )
        FTS5Backend().build_index(
            _store_over(wiki.parent), cache, indexed_roots=indexed_roots, incremental=True
        )

        after = recall_search(
            wiki_store(wiki),
            "Zilch widget launch",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=indexed_roots,
        )
        assert "[uncompiled]" not in after
        assert "Zilch Widget" in after

    def test_extra_intake_roots_empty_behaves_as_today(self, tmp_path: Path) -> None:
        """AC7: with ``extra_intake_roots: []``, a raw/claude-session note
        (even one that exists on disk and matches the query) never appears
        -- recall behaves exactly as it did before this issue.
        """
        from athenaeum.search import FTS5Backend

        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        (wiki / "page.md").write_text("---\nname: Page\n---\n\nzephyr content\n")
        remember_write(facade_for(raw.parent), "zephyr raw note", sources="user-stated:test")

        FTS5Backend().build_index(_store_over(wiki.parent), cache, indexed_roots=[])
        out = recall_search(
            wiki_store(wiki),
            "zephyr",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=[],
        )
        assert "Page" in out
        assert "[uncompiled]" not in out
        assert "claude-session" not in out


    def test_remember_refresh_does_not_trigger_periodic_full_rehash(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2321 review finding 2: `remember`'s index refresh must stay a
        one-file incremental cost even when the manifest's periodic
        full-rehash backstop (issue athenaeum#373, `_full_rehash_due`) is
        overdue -- otherwise an interactive `remember` call would
        periodically inherit a synchronous full-corpus re-hash inside the
        MCP tool call.

        Pins the fix via the manifest's own ``last_full_rehash_at`` stamp:
        on a build that takes the real incremental path, the prior
        ``last_full_rehash_at`` value is PRESERVED unchanged
        (``FTS5Backend.build_index``'s ``rehash_at = ... else last_rehash``);
        a build that escalates to a full re-hash stamps a FRESH one. If
        ``_refresh_extra_root_index`` let the default (7-day) backstop apply
        to an already-30-days-stale manifest, this stamp would move forward
        -- it must not.
        """
        import json

        from athenaeum.mcp_server import _refresh_extra_root_index
        from athenaeum.search import FTS5Backend

        knowledge, wiki, raw, cache = self._init_knowledge(tmp_path)
        (wiki / "page.md").write_text("---\nname: Page\n---\n\nsome content\n")
        FTS5Backend().build_index(
            _store_over(wiki.parent), cache, indexed_roots=[raw / "claude-session"]
        )

        manifest_path = cache / "fts5-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        stale_timestamp = manifest["last_full_rehash_at"] - 30 * 86400.0
        manifest["last_full_rehash_at"] = stale_timestamp
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        remember_write(facade_for(raw.parent), "A new note.", sources="user-stated:test")
        _refresh_extra_root_index(
            "fts5", store=_store_over(wiki.parent), cache_dir=cache, config=None
        )

        after = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert after["last_full_rehash_at"] == stale_timestamp, (
            "refresh escalated to a full periodic re-hash instead of staying "
            "incremental -- it must preserve the stale timestamp, not bump it"
        )
        # The new note must still have been picked up by the incremental delta.
        assert any(name.startswith("claude-session/") for name in after["hashes"])

    def _get_fn(self, server, name: str):
        import asyncio

        async def _run():
            tool = await server.get_tool(name)
            return tool.fn

        return asyncio.run(_run())

    def test_preexisting_install_upgrade_same_session_remember_then_recall(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2321 review finding 1: a PRE-EXISTING install upgrading to
        this version -- one whose `raw/claude-session` directory does not
        exist yet, because it was `athenaeum init`'d before this version's
        `init.py` change -- must NOT need a server restart between its
        first `remember` and the `recall` that follows it in the SAME
        session.

        Deliberately does NOT use `init_knowledge_dir` (that already covers
        the FRESH-install case via the `init.py` change). Instead this
        mirrors `athenaeum._cmd_serve`'s real startup sequence by hand: call
        `resolve_extra_intake_roots` BEFORE `raw/claude-session` exists (as
        a pre-upgrade install's `athenaeum serve` would), pass that
        stale/missing-claude-session list into `create_server` exactly as
        `_cmd_serve.py` does, then drive the REAL registered `remember` and
        `recall` tool functions (not `recall_search` directly, since the
        bug lives in how the `recall` tool closure uses its
        server-startup-resolved `indexed_roots`).
        """
        from athenaeum.config import resolve_extra_intake_roots

        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        raw = knowledge / "raw"
        wiki.mkdir(parents=True)
        raw.mkdir(parents=True)
        cache = tmp_path / "cache"

        # Startup-time resolution, BEFORE raw/claude-session exists -- same
        # call `_cmd_serve.py` makes before `create_server`.
        startup_indexed_roots = resolve_extra_intake_roots(knowledge)
        assert not any(r.name == "claude-session" for r in startup_indexed_roots), (
            "test setup bug: raw/claude-session must not exist yet"
        )

        server = create_server(
            facade_for(wiki.parent),
            search_backend="fts5",
            cache_dir=cache,
            indexed_roots=startup_indexed_roots,
            config=None,
        )
        remember_fn = self._get_fn(server, "remember")
        recall_fn = self._get_fn(server, "recall")

        result = remember_fn("The pre-existing install note is XQ-7781.")
        assert result.startswith("Saved to")

        out = recall_fn("pre-existing install note XQ-7781")
        assert "XQ-7781" in out
        assert "[uncompiled]" in out


# ---------------------------------------------------------------------------
# Push-metrics instrumentation on the recall path (issue athenaeum#711)
# ---------------------------------------------------------------------------


class TestRecallPushMetricsInstrumentation:
    """recall_search is the single point recall assembles a push payload into
    a session (_recall_via_backend's ``blocks`` loop). Instrumentation hooked
    there must record a push AND must never alter what recall renders.

    The search is read through the real store over ``tmp_path`` (athenaeum#3919), so the
    machine-local cache goes beside it (``tmp_path.parent``): a cache inside a store
    location is refused, and the push record with it.
    """

    def test_instrumentation_writes_a_record_from_the_real_env_var(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # THE test that would have caught athenaeum#734: with only the variable
        # Claude Code actually exports (CLAUDE_CODE_SESSION_ID) set, and the old
        # name explicitly DELETED, a recall push writes exactly one record
        # carrying that id. The pre-fix code read CLAUDE_SESSION_ID — a name
        # nothing exports — so this would have written nothing.
        from athenaeum import push_metrics

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "test-session-734")
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
        cache_dir = tmp_path.parent / "cache"

        recall_search(wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_dir)

        # Issue athenaeum#980 AC4: record_push's production call site now passes
        # wiki_root=, so the record lands behind the seam, not in cache_dir —
        # the read must match with the same wiki_root= to find it.
        rows = push_metrics.read_push_records(cache_dir=cache_dir)
        assert len(rows) == 1
        assert rows[0]["session_id"] == "test-session-734"
        assert rows[0]["pushed_count"] >= 1
        # The opaque uid is recorded, never a raw filename/name.
        ids = [item["id"] for item in rows[0]["items"]]
        assert "a1b2c3d4" in ids
        # Records still carry NO claim content and NO personal data — ids,
        # tiers, scopes, counts only (athenaeum#711's criterion, unchanged).
        # athenaeum#1345 AC7's additive `memory_tier` was retired by issue
        # athenaeum#1514 and is no longer written; `tier` here is the
        # unrelated ACCESS tier.
        for item in rows[0]["items"]:
            assert set(item) <= {"id", "tier", "scope", "token_cost"}

    def test_code_session_id_wins_over_legacy(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Precedence: when BOTH are set, CLAUDE_CODE_SESSION_ID wins.
        from athenaeum import push_metrics

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "win-code")
        monkeypatch.setenv("CLAUDE_SESSION_ID", "lose-legacy")
        monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
        cache_dir = tmp_path.parent / "cache"

        recall_search(wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_dir)

        rows = push_metrics.read_push_records(cache_dir=cache_dir)
        assert len(rows) == 1
        assert rows[0]["session_id"] == "win-code"

    def test_falls_back_to_legacy_session_id_var(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Fallback: an environment that exports only the OLD name still works.
        from athenaeum import push_metrics

        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.setenv("CLAUDE_SESSION_ID", "legacy-fallback")
        monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
        cache_dir = tmp_path.parent / "cache"

        recall_search(wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_dir)

        rows = push_metrics.read_push_records(cache_dir=cache_dir)
        assert len(rows) == 1
        assert rows[0]["session_id"] == "legacy-fallback"

    def test_instrumentation_never_changes_recall_output(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-compare")
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)

        # Issue athenaeum#980 AC4: record_push's production call site now writes
        # BEHIND THE SEAM (wiki_root=), not under cache_dir — so the two
        # sub-runs below can no longer be ledger-isolated by cache_dir alone
        # (both share the one `wiki_dir` fixture). Run the DISABLED case
        # first and assert its empty ledger before the ENABLED case writes
        # anything into that shared wiki_root.
        cache_off = tmp_path.parent / "cache_off"
        monkeypatch.setenv("ATHENAEUM_PUSH_METRICS_ENABLED", "0")
        out_off = recall_search(
            wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_off
        )
        assert push_metrics.read_push_records(cache_dir=cache_off) == []

        cache_on = tmp_path.parent / "cache_on"
        monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)
        out_on = recall_search(
            wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_on
        )

        assert out_on == out_off
        assert push_metrics.read_push_records(cache_dir=cache_on) != []

    def test_no_push_record_when_no_session_id(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With NEITHER name set, the behaviour is the existing clean no-op:
        # no record, recall output unaffected.
        from athenaeum import push_metrics

        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        cache_dir = tmp_path.parent / "cache"
        recall_search(wiki_store(wiki_dir), "Acme", search_backend="keyword", cache_dir=cache_dir)
        assert push_metrics.read_push_records(cache_dir=cache_dir) == []

    def test_no_push_record_on_no_hits(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-nohits")
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        cache_dir = tmp_path.parent / "cache"
        recall_search(
            wiki_store(wiki_dir),
            "xyznonexistentquery",
            search_backend="keyword",
            cache_dir=cache_dir,
        )
        assert push_metrics.read_push_records(cache_dir=cache_dir) == []

    def test_push_metrics_failure_never_breaks_recall(
        self, wiki_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import push_metrics

        monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-broken")

        def _boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("ledger unavailable")

        monkeypatch.setattr(push_metrics, "record_push", _boom)
        # Must not raise despite the instrumentation call failing internally.
        result = recall_search(
            wiki_store(wiki_dir),
            "Acme",
            search_backend="keyword",
            cache_dir=tmp_path.parent / "cache",
        )
        assert "Acme Corp" in result

    # -------------------------------------------------------------------
    # Issue athenaeum#1567: the ledger token_cost must meter the FULLY
    # RENDERED recall block (the same `_RecallRow.tokens` the push-token
    # budget already used, per athenaeum#718) -- not the 400-char `_snippet`
    # clamp, which saturated every sufficiently long page at exactly
    # `estimate_tokens` of 400 chars (100 tokens).
    # -------------------------------------------------------------------

    def test_ledger_token_cost_is_the_full_block_estimate_not_the_snippet(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Counter-example fixture (issue athenaeum#1567's plan step 3): one
        page under the 400-char snippet clamp and one page well over 2000
        chars, each recalled through `recall_search`. Before this fix, the
        long page's ledger `token_cost` was pinned at exactly 100 (the
        400-char snippet's `estimate_tokens`), regardless of the page's real
        rendered size -- this assertion set fails on that code (the `> 100`
        check below never holds, and it never differs from the ceiling other
        long pages would also hit). After the fix each ledger `token_cost`
        must equal `estimate_tokens` of the ACTUAL rendered block
        `recall_search` returned (the same quantity
        `test_unprompted_enforces_token_budget_at_the_boundary` pins for the
        budget path), so the short and long page's costs differ and the long
        one exceeds the old snippet-only ceiling.
        """
        from athenaeum import push_metrics
        from athenaeum.push_metrics import estimate_tokens

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "test-session-1567")
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        monkeypatch.delenv("ATHENAEUM_PUSH_METRICS_ENABLED", raising=False)

        # The store is opened over ``kb-1567``; the caches sit beside it (athenaeum#3919).
        wiki = tmp_path / "kb-1567" / "wiki"
        wiki.mkdir(parents=True)
        short_body = "Widgetronic1567short is a brief note about a widget.\n"
        long_body = "Widgetronic1567long " + (
            "padding prose to blow well past the four hundred character "
            "snippet clamp so the old snippet-only ceiling would bite. " * 25
        )
        assert len(short_body) < 400
        assert len(long_body) > 2000

        (wiki / "aaaa1111-short-page.md").write_text(
            f"---\nuid: aaaa1111\nname: Short widgetronic1567short page\ntype: concept\n"
            f"---\n\n{short_body}\n"
        )
        (wiki / "bbbb2222-long-page.md").write_text(
            f"---\nuid: bbbb2222\nname: Long widgetronic1567long page\ntype: concept\n"
            f"---\n\n{long_body}\n"
        )

        cache_short = tmp_path / "cache-short"
        short_result = recall_search(
            wiki_store(wiki),
            "widgetronic1567short",
            search_backend="keyword",
            cache_dir=cache_short,
        )
        cache_long = tmp_path / "cache-long"
        long_result = recall_search(
            wiki_store(wiki), "widgetronic1567long", search_backend="keyword", cache_dir=cache_long
        )

        short_block = TestRecallTierAndPushBudget._extract_single_block(short_result)
        long_block = TestRecallTierAndPushBudget._extract_single_block(long_result)
        expected_short_tokens = estimate_tokens(short_block)
        expected_long_tokens = estimate_tokens(long_block)

        short_rows = push_metrics.read_push_records(cache_dir=cache_short)
        long_rows = push_metrics.read_push_records(cache_dir=cache_long)
        assert len(short_rows) == 1
        assert len(long_rows) == 1
        short_cost = short_rows[0]["items"][0]["token_cost"]
        long_cost = long_rows[0]["items"][0]["token_cost"]

        # AC1: the ledger's token_cost is EXACTLY `estimate_tokens(block)` for
        # the fully rendered block -- the same quantity the budget path uses
        # -- never a re-estimate of the snippet alone.
        assert short_cost == expected_short_tokens
        assert long_cost == expected_long_tokens

        # Counter-example: the long page must exceed the 400-char snippet's
        # 100-token ceiling, and the short page's cost must be lower than the
        # long page's -- both fail under the pre-fix
        # `token_cost=estimate_tokens(snippet_text)` behaviour, which pins
        # the long page at exactly 100.
        assert long_cost > 100
        assert short_cost < long_cost

    def test_ledger_token_cost_no_longer_derived_from_snippet_text(self) -> None:
        """AC2 (grep-verifiable): `build_push_record` must not call
        `estimate_tokens` on hit-supplied text at all -- the caller now
        supplies the token count directly. A regression that reintroduced
        `estimate_tokens(snippet_text)` inside the function body would
        silently reproduce the athenaeum#1567 bug even if every other test
        here still passed with a fixture whose snippet happens to match the
        real block size.
        """
        import inspect

        from athenaeum import push_metrics

        source = inspect.getsource(push_metrics.build_push_record)
        assert "token_cost=estimate_tokens(" not in source
        assert "token_cost=tokens" in source


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


class TestCLIServe:
    def test_serve_missing_dir(self, tmp_path: Path) -> None:
        from athenaeum.cli import main

        code = main(["serve", "--path", str(tmp_path / "nonexistent")])
        assert code == 1


# ---------------------------------------------------------------------------
# M22 (issue athenaeum#554): every registered MCP tool WRAPPER is invoked via tool.fn().
# Before this, only 2 of the 11 registered tool bodies were ever exercised; the
# 9 untested wrappers included every write path (remember, resolve_question,
# resolve_merge, review_audit_item). Argument marshalling and error-to-string
# conversion were unverified on the live production surface.
# ---------------------------------------------------------------------------


class TestAllMcpToolWrappers:
    """Invoke all 15 registered MCP tool wrappers through ``tool.fn()``."""

    # One valid-args invocation per registered tool. Read tools take no args;
    # the write tools are called with a nonexistent id so a single call
    # exercises BOTH the wrapper's argument marshalling and its error-to-string
    # path without a seeded queue. ``remember`` is the one write tool with a
    # trivial success, so it gets real content. ``read_entity`` (issue
    # athenaeum#886) is called with an unknown uid against an empty wiki — a
    # JSON-string not-found message, exercising marshalling without a seeded
    # entity page. (The person-shaped ``read_person`` tool, issue athenaeum#864,
    # was invoked the same way here before its removal in athenaeum#888.)
    _INVOKE = {
        "recall": lambda fn: fn("anything at all"),
        "remember": lambda fn: fn("a note worth remembering", source="test-session"),
        "list_pending_questions": lambda fn: fn(),
        "resolve_question": lambda fn: fn("no-such-id", "an answer body"),
        "raise_decision": lambda fn: fn("a question worth asking", "standalone context"),
        "list_pending_merges": lambda fn: fn(),
        "list_pending_decisions": lambda fn: fn(),
        "queue_digest": lambda fn: fn(),
        "list_axiom_audit": lambda fn: fn(),
        "scan_retraction_cascade": lambda fn: fn(),
        "calibration_summary": lambda fn: fn(),
        "review_audit_item": lambda fn: fn("no-such-id", "confirm"),
        "resolve_merge": lambda fn: fn("no-such-id", "reject"),
        "read_entity": lambda fn: fn("no-such-uid", "person"),
        "entity_schema": lambda fn: fn(),
        "relevance_policy": lambda fn: fn(),
        "set_capture_rule": lambda fn: fn("always", tag="personal/travel"),
        "enumerate_entities": lambda fn: fn("no-such-type"),
    }
    _EXPECTED_TYPE = {
        "recall": str,
        "remember": str,
        # Issue athenaeum#1431: both now return a bounded {"items", "total",
        # "offset", "limit", "next_offset"} envelope, not a bare list.
        "list_pending_questions": dict,
        "list_pending_merges": list,
        "list_pending_decisions": dict,
        "queue_digest": dict,
        "list_axiom_audit": list,
        "resolve_question": dict,
        "raise_decision": dict,
        "resolve_merge": dict,
        "review_audit_item": dict,
        "scan_retraction_cascade": dict,
        "calibration_summary": dict,
        "read_entity": str,
        "entity_schema": dict,
        "relevance_policy": dict,
        "set_capture_rule": dict,
        "enumerate_entities": dict,
    }

    def _server(self, tmp_path: Path, *, cache_dir: Path | None = None):
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir(exist_ok=True)
        wiki.mkdir(exist_ok=True)
        return create_server(facade_for(wiki.parent), cache_dir=cache_dir)

    def _registered_names(self, server) -> list[str]:
        import asyncio

        async def _run() -> list[str]:
            return [t.name for t in await server.list_tools()]

        return asyncio.run(_run())

    def _call(self, server, name: str, caller):
        import asyncio

        async def _run():
            tool = await server.get_tool(name)
            return caller(tool.fn)

        return asyncio.run(_run())

    def test_invocation_map_covers_every_registered_tool(self, tmp_path: Path) -> None:
        # The set of registered tools must exactly equal the invocation map —
        # so a newly-registered tool forces a new invocation entry (and thus
        # wrapper coverage) instead of silently going untested.
        server = self._server(tmp_path)
        registered = set(self._registered_names(server))
        assert registered == set(self._INVOKE), (
            "MCP tool set drifted from the invocation map (issue athenaeum#554 M22): "
            f"registered-only={registered - set(self._INVOKE)}, "
            f"map-only={set(self._INVOKE) - registered}"
        )
        # Issue athenaeum#964: +1 for `entity_schema`, the ONE new schema-query tool
        # that issue adds. Issue athenaeum#965 adds one more: `enumerate_entities`,
        # the generalized ENUMERATION primitive (a distinct code path from
        # `recall` — no query text, never routed through ranking). Issue
        # athenaeum#888 removes one: the person-shaped `read_person` tool, once
        # every known consumer had migrated to `read_entity`. Bumping this
        # number is exactly the tripwire this test exists for. Issue
        # athenaeum#2643 adds `relevance_policy` (read-only policy read-back);
        # athenaeum#2529 adds `queue_digest` (read-only decision-queue digest);
        # athenaeum#2649 adds `set_capture_rule` (policy write / proposal).
        assert len(registered) == 18

    @pytest.mark.parametrize("name", sorted(_INVOKE))
    def test_wrapper_marshals_args_and_returns_declared_type(
        self, tmp_path: Path, name: str
    ) -> None:
        # Invoking every wrapper with valid args must not raise, and the return
        # value must marshal to the wrapper's declared type — the write tools'
        # error-to-string path (a nonexistent id) returns a value, never raises.
        server = self._server(tmp_path)
        result = self._call(server, name, self._INVOKE[name])
        assert isinstance(result, self._EXPECTED_TYPE[name]), (
            f"{name} returned {type(result).__name__}, "
            f"expected {self._EXPECTED_TYPE[name].__name__}"
        )

    # --- the four WRITE wrappers: marshalling + error-to-string --------------

    def test_remember_marshalling_and_error_to_string(
        self, tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
    ) -> None:
        # The cache sits outside the knowledge root (``tmp_path``), as a deployment's
        # does (athenaeum#3271): the local face refuses a machine-local kind, the kill
        # switch included, inside a store location.
        cache = tmp_path_factory.mktemp("cache")
        server = self._server(tmp_path, cache_dir=cache)
        # Argument marshalling: a valid call returns the "Saved to" confirmation.
        ok = self._call(server, "remember", lambda fn: fn("hi there", source="s"))
        assert isinstance(ok, str)
        assert ok.startswith("Saved to")
        # Error-to-string: with capture disabled (kill switch), the wrapper
        # returns a message string rather than raising or writing.
        from athenaeum import killswitch

        killswitch.disable(cache_dir=cache)
        blocked = self._call(server, "remember", lambda fn: fn("nope", source="s"))
        assert isinstance(blocked, str)
        assert not blocked.startswith("Saved to")

    def test_resolve_question_marshalling_and_error_to_string(
        self, tmp_path: Path
    ) -> None:
        server = self._server(tmp_path)
        res = self._call(
            server, "resolve_question", lambda fn: fn("no-such-id", "ans")
        )
        # Marshalling: structured keys present.
        assert isinstance(res, dict)
        assert set(res) >= {"ok", "error_code", "message"}
        # Error-to-string: the unknown id is reported, not raised.
        assert res["ok"] is False
        assert res["error_code"]
        assert res["message"]

    def test_resolve_merge_marshalling_and_error_to_string(
        self, tmp_path: Path
    ) -> None:
        server = self._server(tmp_path)
        res = self._call(server, "resolve_merge", lambda fn: fn("no-such-id", "reject"))
        assert isinstance(res, dict)
        assert res["ok"] is False
        assert res.get("error_code")
        # Marshalling: an invalid decision is validated and reported, not raised.
        bad = self._call(server, "resolve_merge", lambda fn: fn("x", "bogus-decision"))
        assert bad["ok"] is False
        assert bad["error_code"] == "invalid_decision"

    def test_raise_decision_marshalling_and_error_to_string(
        self, tmp_path: Path
    ) -> None:
        """Issue athenaeum#912: valid raise succeeds; invalid input reports, not raises."""
        server = self._server(tmp_path)
        # Marshalling: a valid call returns a decision_id and structured keys.
        ok = self._call(
            server,
            "raise_decision",
            lambda fn: fn("Did you mean the stricter reading?", "standalone context"),
        )
        assert isinstance(ok, dict)
        assert set(ok) >= {"ok", "error_code", "message", "decision_id"}
        assert ok["ok"] is True
        assert ok["decision_id"]
        # Error-to-string: an empty question is validated and reported, not raised.
        bad_q = self._call(server, "raise_decision", lambda fn: fn("   ", "context"))
        assert bad_q["ok"] is False
        assert bad_q["error_code"] == "invalid_question"
        # Error-to-string: missing context is validated and reported, not raised.
        bad_ctx = self._call(server, "raise_decision", lambda fn: fn("a question", "  "))
        assert bad_ctx["ok"] is False
        assert bad_ctx["error_code"] == "missing_context"

    def test_review_audit_item_marshalling_and_error_to_string(
        self, tmp_path: Path
    ) -> None:
        server = self._server(tmp_path)
        res = self._call(
            server, "review_audit_item", lambda fn: fn("no-such-id", "confirm")
        )
        assert isinstance(res, dict)
        # Error-to-string: the ValueError for an unknown id becomes a structured
        # error dict, not a raised exception.
        assert res.get("ok") is False
        # Tier auditing isn't enabled on this server, so this hits the
        # "not enabled" refusal (``{"ok": False, "enabled": False, "error":
        # ...}``) rather than the preflight id_not_found path -- a
        # standalone, single-field shape unrelated to the legacy
        # block/error/resolved_block aliases removed in athenaeum#2460 (those
        # duplicated a `message` field this shape never had).
        assert res.get("error")


# ---------------------------------------------------------------------------
# Tool annotations (issue athenaeum#2381)
# ---------------------------------------------------------------------------


class TestToolAnnotations:
    """``readOnlyHint``/``destructiveHint``/``openWorldHint``/``idempotentHint``
    on every tool registered by a REAL ``create_server(...)`` instance."""

    # Bound to the live tool set (asserted in
    # ``test_readonly_mapping_membership_is_bound_to_live_tool_set`` below) so
    # adding or removing a registered tool without updating this mapping
    # fails loudly, rather than silently leaving a new tool unchecked. See
    # ``docs/modules/mcp.md``'s annotation table for the per-tool rationale,
    # including why `scan_retraction_cascade` is NOT `True` here despite
    # being named among the issue's candidate read-only tools: the code-level
    # side-effect check that AC requires found a durable, user-visible write
    # (a new review item in the decision queue), not a cache/telemetry
    # side-channel, and reclassified it accordingly.
    _EXPECTED_READ_ONLY = {
        "recall": True,
        "entity_schema": True,
        "relevance_policy": True,
        "set_capture_rule": False,
        "enumerate_entities": True,
        "read_entity": True,
        "list_pending_questions": True,
        "list_pending_merges": True,
        "list_pending_decisions": True,
        "queue_digest": True,
        "list_axiom_audit": True,
        "calibration_summary": True,
        "remember": False,
        "raise_decision": False,
        "scan_retraction_cascade": False,
        "resolve_question": False,
        "resolve_merge": False,
        "review_audit_item": False,
    }

    #: The three tools that adjudicate the human-decision queue — the only
    #: ones the issue calls for `destructiveHint: true` on.
    _EXPECTED_DESTRUCTIVE = {"resolve_question", "resolve_merge", "review_audit_item"}

    def _server(self, tmp_path: Path):
        pytest.importorskip("fastmcp")
        from athenaeum.mcp_server import create_server

        raw = tmp_path / "raw"
        wiki = tmp_path / "wiki"
        raw.mkdir()
        wiki.mkdir()
        return create_server(facade_for(wiki.parent))

    def _tools_by_name(self, server) -> dict:
        import asyncio

        async def _run():
            return {t.name: t for t in await server.list_tools()}

        return asyncio.run(_run())

    def test_every_registered_tool_has_annotations(self, tmp_path: Path) -> None:
        tools = self._tools_by_name(self._server(tmp_path))
        missing = [
            name
            for name, tool in tools.items()
            if tool.annotations is None or tool.annotations.read_only_hint is None
        ]
        assert not missing, f"tool(s) registered with no readOnlyHint: {missing}"

    def test_counter_example_unannotated_tool_fails_the_coverage_check(
        self, tmp_path: Path
    ) -> None:
        """Proves the check above actually bites: a newly-registered tool
        with NO ``annotations=`` on a real server fails it, so the previous
        test cannot be vacuously true (e.g. from an empty tool list or a
        check that never runs)."""
        server = self._server(tmp_path)

        @server.tool()
        def unannotated_probe(x: str) -> str:  # pragma: no cover - never called
            return x

        tools = self._tools_by_name(server)
        assert "unannotated_probe" in tools
        missing = [
            name
            for name, tool in tools.items()
            if tool.annotations is None or tool.annotations.read_only_hint is None
        ]
        assert missing == ["unannotated_probe"]

    def test_readonly_mapping_membership_is_bound_to_live_tool_set(
        self, tmp_path: Path
    ) -> None:
        registered = set(self._tools_by_name(self._server(tmp_path)))
        assert registered == set(self._EXPECTED_READ_ONLY), (
            "MCP tool set drifted from the readOnlyHint mapping -- add or remove "
            f"the matching entry: registered-only={registered - set(self._EXPECTED_READ_ONLY)}, "
            f"mapping-only={set(self._EXPECTED_READ_ONLY) - registered}"
        )

    @pytest.mark.parametrize("name", sorted(_EXPECTED_READ_ONLY))
    def test_readonly_hint_matches_mapping(self, tmp_path: Path, name: str) -> None:
        tools = self._tools_by_name(self._server(tmp_path))
        assert tools[name].annotations is not None
        assert tools[name].annotations.read_only_hint is self._EXPECTED_READ_ONLY[name], (
            f"{name}.readOnlyHint={tools[name].annotations.read_only_hint!r}, "
            f"expected {self._EXPECTED_READ_ONLY[name]!r}"
        )

    def test_every_tool_has_open_world_hint_false(self, tmp_path: Path) -> None:
        tools = self._tools_by_name(self._server(tmp_path))
        for name, tool in tools.items():
            assert tool.annotations is not None
            assert tool.annotations.open_world_hint is False, (
                f"{name}.openWorldHint={tool.annotations.open_world_hint!r}, expected False"
            )

    def test_remember_and_raise_decision_are_append_only(self, tmp_path: Path) -> None:
        tools = self._tools_by_name(self._server(tmp_path))
        for name in ("remember", "raise_decision"):
            ann = tools[name].annotations
            assert ann.read_only_hint is False
            assert ann.destructive_hint is False

    def test_adjudication_tools_are_destructive_and_idempotent(
        self, tmp_path: Path
    ) -> None:
        tools = self._tools_by_name(self._server(tmp_path))
        for name in self._EXPECTED_DESTRUCTIVE:
            ann = tools[name].annotations
            assert ann.read_only_hint is False
            assert ann.destructive_hint is True
            assert ann.idempotent_hint is True

    def test_scan_retraction_cascade_is_nondestructive_and_idempotent(
        self, tmp_path: Path
    ) -> None:
        """Reclassified out of the read-only group (see the mapping's
        docstring above) but still non-destructive and explicitly
        idempotent, matching the tool's own docstring guarantee."""
        tools = self._tools_by_name(self._server(tmp_path))
        ann = tools["scan_retraction_cascade"].annotations
        assert ann.read_only_hint is False
        assert ann.destructive_hint is False
        assert ann.idempotent_hint is True

    def test_resolve_merge_description_does_not_claim_source_deletion(
        self, tmp_path: Path
    ) -> None:
        """issue athenaeum#2543: approving a `fold-into-existing` merge
        TOMBSTONES the source wiki files (`status: folded`, `folded_into:`
        set, file kept via `git add` -- see
        `athenaeum.pending_merges.stamp_tombstone` callers) -- it never
        deletes them. Guards the PUBLISHED tool description (what a caller
        actually reads via `list_tools()`), not just the source docstring,
        against this wording regressing."""
        tools = self._tools_by_name(self._server(tmp_path))
        description = tools["resolve_merge"].description
        assert description is not None
        lowered = description.lower()
        assert "deletes the old source" not in lowered
        assert "source deletes" not in lowered

    def test_enumerate_entities_description_states_past_valid_until_listed(
        self, tmp_path: Path
    ) -> None:
        """issue athenaeum#3321: the PUBLISHED `enumerate_entities`
        description says a page with a past `valid_until` is listed by
        default (an ended relationship is still an entity), so a caller is
        never left guessing why an ended client is or is not returned."""
        tools = self._tools_by_name(self._server(tmp_path))
        description = tools["enumerate_entities"].description
        assert description is not None
        assert "Pages with a past `valid_until` ARE listed" in description
        assert "ended-relationship page is still" in description


# ---------------------------------------------------------------------------
# README <-> registered-tool parity (issue athenaeum#1380)
#
# Derives BOTH sides at runtime -- the registered tool names (and their
# read/write classification, from the module's own `_MUTATING_TOOLS`-style
# knowledge -- see below) from the live `create_server()` instance, and the
# documented names/classification from README.md's own table -- and hard-
# codes neither list, so registering a new tool without adding (or removing)
# a matching README row fails this test.
# ---------------------------------------------------------------------------


def _registered_tool_names(tmp_path: Path) -> set[str]:
    import asyncio

    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    raw = tmp_path / "raw"
    wiki = tmp_path / "wiki"
    raw.mkdir()
    wiki.mkdir()
    server = create_server(facade_for(wiki.parent))

    async def _run() -> set[str]:
        return {t.name for t in await server.list_tools()}

    return asyncio.run(_run())


def _readme_mcp_section() -> str:
    """The documented MCP surface.

    Lives in ``docs/modules/mcp.md``, not the README: the tool table moved out
    when the README became a marketing document. The parity guarantee is
    unchanged -- a tool registered in ``create_server()`` without a matching
    documented row still fails this test.
    """
    doc = Path(__file__).resolve().parent.parent / "docs" / "modules" / "mcp.md"
    return doc.read_text()


def _readme_tool_rows() -> dict[str, str]:
    """Parse ``{tool_name: "READ"|"WRITE"}`` out of the documented table.

    Matches ``| `tool_name` | READ | ... |`` / ``| `tool_name` | WRITE | ... |``
    rows -- the same shape every existing row already uses.
    """
    section = _readme_mcp_section()
    rows: dict[str, str] = {}
    for line in section.splitlines():
        m = re.match(r"\|\s*`([a-zA-Z_][a-zA-Z0-9_]*)`\s*\|\s*(READ|WRITE)\s*\|", line)
        if m:
            rows[m.group(1)] = m.group(2)
    return rows


def _readme_stated_counts() -> tuple[int, int, int]:
    """Parse ``(total, read_only, mutating)`` out of the section's prose."""
    section = _readme_mcp_section()
    total_m = re.search(r"exposing \*\*(\d+) tools\*\*", section)
    split_m = re.search(r"(\d+) read-only, (\d+) that mutate", section)
    assert total_m and split_m, (
        "docs/modules/mcp.md prose did not match the expected pattern"
    )
    return int(total_m.group(1)), int(split_m.group(1)), int(split_m.group(2))


class TestReadmeToolTableMatchesRegisteredTools:
    def test_documented_names_equal_registered_names(self, tmp_path: Path) -> None:
        registered = _registered_tool_names(tmp_path)
        documented = set(_readme_tool_rows())
        assert documented == registered, (
            f"README table and create_server() have drifted -- "
            f"documented only: {documented - registered}, "
            f"registered only: {registered - documented}"
        )

    def test_stated_total_equals_registered_count(self, tmp_path: Path) -> None:
        registered = _registered_tool_names(tmp_path)
        total, _read_only, _mutating = _readme_stated_counts()
        assert total == len(registered)

    def test_stated_split_equals_table_rw_counts(self) -> None:
        rows = _readme_tool_rows()
        _total, stated_read, stated_write = _readme_stated_counts()
        assert stated_read == sum(1 for v in rows.values() if v == "READ")
        assert stated_write == sum(1 for v in rows.values() if v == "WRITE")

    def test_table_has_no_duplicate_or_unrecognized_rw_value(self) -> None:
        section = _readme_mcp_section()
        names = []
        for line in section.splitlines():
            m = re.match(r"\|\s*`([a-zA-Z_][a-zA-Z0-9_]*)`\s*\|\s*(\S+)\s*\|", line)
            if m:
                names.append(m.group(1))
                assert m.group(2) in {"READ", "WRITE"}, (
                    f"row for `{m.group(1)}` has an unrecognized R/W value: {m.group(2)!r}"
                )
        assert len(names) == len(set(names)), "README table has a duplicate tool row"


# ---------------------------------------------------------------------------
# Hybrid rank fusion, vector dispatch (issue athenaeum#1792)
# ---------------------------------------------------------------------------


def _hybrid_test_wiki(tmp_path: Path) -> Path:
    """A tiny wiki with pages varied enough that fts5 and vector rank them
    differently -- exercising fusion rather than a single-page corpus where
    both backends trivially agree."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "acme-corp.md").write_text(
        "---\nname: Acme Corp\ntags: [client]\n---\n\nAcme Corp is a client.\n"
    )
    (wiki / "widget-works.md").write_text(
        "---\nname: Widget Works\ntags: [client]\n---\n\nWidget Works builds widgets.\n"
    )
    (wiki / "unrelated.md").write_text(
        "---\nname: Unrelated\n---\n\nNothing relevant here.\n"
    )
    return wiki


class TestRecallSearchFts5ByteIdentical:
    """AC (issue athenaeum#1792): FTS5-only callers must be byte-identical --
    the hybrid block only ever runs for ``search_backend='vector'``, so a
    plain fts5 call must render identically whether ``recall.hybrid`` is on
    (the vector-only default) or explicitly off."""

    def test_fts5_output_unaffected_by_recall_hybrid_config(self, tmp_path: Path) -> None:
        from athenaeum.search import FTS5Backend

        wiki = _hybrid_test_wiki(tmp_path)
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        FTS5Backend().build_index(_store_over(wiki.parent), cache)

        hybrid_on = recall_search(
            wiki_store(wiki), "Acme", top_k=5, search_backend="fts5", cache_dir=cache, config=None
        )
        hybrid_off = recall_search(
            wiki_store(wiki),
            "Acme",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            config={"recall": {"hybrid": False}},
        )
        assert hybrid_on == hybrid_off

    def test_fts5_output_unaffected_when_no_fts5_index_check_would_matter(
        self, tmp_path: Path
    ) -> None:
        """Even a config that WOULD trip the vector path's
        ``fts5_index_available`` warning must not touch the fts5 dispatch
        -- that check lives entirely inside the ``backend_name == 'vector'``
        branch."""
        from athenaeum.search import FTS5Backend

        wiki = _hybrid_test_wiki(tmp_path)
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        FTS5Backend().build_index(_store_over(wiki.parent), cache)

        before = recall_search(
            wiki_store(wiki), "Acme", top_k=5, search_backend="fts5", cache_dir=cache
        )
        after = recall_search(
            wiki_store(wiki),
            "Acme",
            top_k=5,
            search_backend="fts5",
            cache_dir=cache,
            config={"recall": {"hybrid": True}},
        )
        assert before == after


class TestRecallSearchHybridFloorBeforeFusion:
    """Regression test (issue athenaeum#1792 review): the relevance floor
    must be applied to each input list BEFORE fusion, never to the fused
    score itself. Backend ``query`` methods are monkeypatched to return
    fixed, known scores so the test pins exact numeric behavior rather
    than depending on the embedding stub's incidental rankings."""

    def test_per_list_floor_independence_and_no_post_fusion_floor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("chromadb")
        from athenaeum.search import FTS5Backend, VectorBackend

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "page-a.md").write_text("---\nname: Page A\n---\n\nbody\n")
        (wiki / "page-b.md").write_text("---\nname: Page B\n---\n\nbody\n")

        cache = tmp_path.with_name(tmp_path.name + "-cache")
        FTS5Backend().build_index(_store_over(wiki.parent), cache)
        VectorBackend().build_index(_store_over(wiki.parent), cache)

        # page-a: raw vector score 1.0 PASSES a vector floor of 1.7 (lower
        # is better: 1.0 <= 1.7); raw fts5 score -1.0 FAILS an fts5 floor
        # of -5.0 (-1.0 is not <= -5.0). If per-list filtering runs before
        # fusion (correct), page-a is dropped from the fts5 list but
        # SURVIVES via the vector list alone, and still appears in the
        # final fused result -- proving failing ONE backend's floor does
        # not disqualify a hit globally.
        #
        # page-b: raw vector score 1.9 FAILS the same vector floor (1.9 is
        # not <= 1.7); its raw fts5 score -1.0 also FAILS the fts5 floor.
        # page-b is filtered out of BOTH lists before fusion runs at all,
        # so it must be ABSENT from the final result. This is the case
        # that would leak through if a floor were (incorrectly) compared
        # against the FUSED score instead of each raw per-list score: a
        # fused score is always a small number (~0.01-0.03, one or two
        # terms of `1/(k+rank)` with `k=60`), so `fused_score <= 1.7`
        # would trivially be True for ANY hit under vector's own
        # lower-is-better direction -- a post-fusion check using that
        # direction could never reject page-b, so page-b's absence here
        # can only be explained by pre-fusion, per-list filtering.
        def fake_vector_query(self, query, cache_dir, *, n=5, **kwargs):
            del query, cache_dir, n, kwargs
            return [("page-a.md", "Page A", 1.0), ("page-b.md", "Page B", 1.9)]

        def fake_fts5_query(self, query, cache_dir, *, n=5, **kwargs):
            del query, cache_dir, n, kwargs
            return [("page-a.md", "Page A", -1.0), ("page-b.md", "Page B", -1.0)]

        monkeypatch.setattr(VectorBackend, "query", fake_vector_query)
        monkeypatch.setattr(FTS5Backend, "query", fake_fts5_query)

        result = recall_search(
            wiki_store(wiki),
            "irrelevant query text",
            top_k=5,
            search_backend="vector",
            cache_dir=cache,
            config={
                "recall": {
                    "hybrid": True,
                    "relevance_floor": {"vector": 1.7, "fts5": -5.0},
                }
            },
        )

        assert "Page A" in result, (
            "page-a passes the vector floor and must survive via the "
            "vector list alone, even though it fails the fts5 floor -- "
            "per-list floors are independent, not a global AND"
        )
        assert "Page B" not in result, (
            "page-b fails BOTH per-list floors and must never reach "
            "fusion at all -- its absence can only be explained by "
            "pre-fusion filtering, since a fused score is always far "
            "too small (~0.01-0.03) for a post-fusion comparison against "
            "either configured floor (1.7, -5.0) to ever reject it"
        )
        # The rendered score is the FUSED score (small, `k=60` reciprocal
        # rank terms), not either raw input score (1.0 / -1.0) -- direct
        # evidence the surviving hit's displayed score already went
        # through fusion, not a floor comparison against a raw score.
        assert "(score: 1.0)" not in result
        assert "(score: -1.0)" not in result

    def test_hybrid_off_ignores_relevance_floor_hybrid_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sanity companion: with ``recall.hybrid`` off, the same strict
        vector floor is applied the ORDINARY (non-hybrid) way, directly to
        the raw vector score -- page-b (1.9) still fails it, but page-a
        (1.0) passes on the vector list alone with no fts5 involvement."""
        pytest.importorskip("chromadb")
        from athenaeum.search import FTS5Backend, VectorBackend

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "page-a.md").write_text("---\nname: Page A\n---\n\nbody\n")
        (wiki / "page-b.md").write_text("---\nname: Page B\n---\n\nbody\n")

        cache = tmp_path.with_name(tmp_path.name + "-cache")
        FTS5Backend().build_index(_store_over(wiki.parent), cache)
        VectorBackend().build_index(_store_over(wiki.parent), cache)

        def fake_vector_query(self, query, cache_dir, *, n=5, **kwargs):
            del query, cache_dir, n, kwargs
            return [("page-a.md", "Page A", 1.0), ("page-b.md", "Page B", 1.9)]

        monkeypatch.setattr(VectorBackend, "query", fake_vector_query)

        result = recall_search(
            wiki_store(wiki),
            "irrelevant query text",
            top_k=5,
            search_backend="vector",
            cache_dir=cache,
            config={
                "recall": {
                    "hybrid": False,
                    "relevance_floor": {"vector": 1.7},
                }
            },
        )
        assert "Page A" in result
        assert "Page B" not in result
        assert "(score: 1.0)" in result


class TestRecallSearchHybridOffCorpusInteraction:
    """issue athenaeum#1792 review (Should 1): off_corpus federation and the
    hybrid dispatch's widened vector-only requery don't compose (the
    widened requery doesn't carry off-corpus hits). Hybrid must SKIP with a
    logged warning whenever this call actually federated an off-corpus
    root, falling back to the already off-corpus-federated ``hits`` --
    never silently discard the federated off-corpus hits by overwriting
    them with a fused, off-corpus-blind list."""

    def test_hybrid_skips_and_warns_when_off_corpus_federated(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        from athenaeum import off_corpus
        from athenaeum.search import VectorBackend, build_fts5_index, build_vector_index
        from tests.conftest import init_git_repo

        pytest.importorskip("chromadb")

        knowledge_root = tmp_path / "knowledge"
        wiki_root = knowledge_root / "wiki"
        wiki_root.mkdir(parents=True)
        (wiki_root / "ordinary.md").write_text(
            "---\nname: Ordinary Topic\n---\n\nan ordinary corpus claim\n"
        )
        init_git_repo(knowledge_root)

        off_corpus_dir = tmp_path / "off-corpus-store"
        off_corpus_dir.mkdir()
        (off_corpus_dir / "erasure-claim-one.md").write_text(
            "---\nname: Zephyrwidgets Erasure Claim\ntype: erasure-claim\n"
            "---\n\na very specific off-corpus fact\n"
        )
        config = {
            "off_corpus": {"enabled": True, "adapter": "off-corpus-test"},
            "storage": {
                "adapters": {
                    "off-corpus-test": {
                        "backing_store": "markdown",
                        "surface_root": str(off_corpus_dir),
                        "corpus_policy": {
                            "embedded": False,
                            "recallable": True,
                            "merge_eligible": False,
                        },
                    },
                },
                "mapping": {"erasure-claim": "off-corpus-test"},
            },
            "recall": {"hybrid": True},
        }
        cache_dir = tmp_path / "cache"

        # athenaeum#3919: the off-corpus surface is a location of the store, so the store
        # is opened with the configuration that enables it, as a command opens it.
        from athenaeum.storage import close_facade
        from athenaeum.storage.facade import open_store

        assert wiki_root.parent == knowledge_root
        kstore = open_store(config, knowledge_root)
        try:
            build_fts5_index(kstore, cache_dir, config=config)
            VectorBackend().build_index(kstore, cache_dir)
            counts = off_corpus.build_off_corpus_index(
                config,
                kstore,
                cache_dir,
                build_fts5_index=build_fts5_index,
                build_vector_index=build_vector_index,
            )
            assert counts is not None and counts["fts5"] == 1

            with caplog.at_level(logging.WARNING, logger="athenaeum.recall_service"):
                result = recall_search(
                    kstore,
                    "Zephyrwidgets",
                    search_backend="vector",
                    cache_dir=cache_dir,
                    config=config,
                )
        finally:
            close_facade(kstore)

        assert "Zephyrwidgets Erasure Claim" in result, (
            "the off-corpus hit must survive hybrid's skip-fallback, not "
            "be silently dropped by an overwriting fused list"
        )
        assert any(
            "hybrid ranking skipped" in record.message for record in caplog.records
        ), [record.message for record in caplog.records]


class TestRecallSearchVectorHybridDispatch:
    """The vector dispatch path's hybrid block itself -- guarded on
    chromadb exactly like every other vector-backed test in this repo."""

    def test_hybrid_disabled_by_config_skips_fusion(self, tmp_path: Path) -> None:
        """``recall.hybrid: false`` must reach the dispatch, not just the
        resolver -- ``test_config_resolver_parity_generic`` only proves
        ``resolve_recall_hybrid`` itself reads the key, not that
        ``recall_search`` honors it. With fusion off, no FTS5 index is ever
        touched even when one exists at the SAME cache_dir -- proven here by
        pointing ``cache_dir`` at a directory with ONLY a vector index (no
        FTS5 db at all), which would make the hybrid-on path warn-and-fall-
        back but must make the hybrid-off path succeed silently."""
        pytest.importorskip("chromadb")
        from athenaeum.search import VectorBackend

        wiki = _hybrid_test_wiki(tmp_path)
        cache = tmp_path.with_name(tmp_path.name + "-vector-only-cache")
        VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert not (cache / "wiki-index.db").is_file()  # no FTS5 index here

        result = recall_search(
            wiki_store(wiki),
            "Acme",
            top_k=5,
            search_backend="vector",
            cache_dir=cache,
            config={"recall": {"hybrid": False}},
        )
        assert "Acme Corp" in result

    def test_missing_fts5_index_falls_back_to_vector_only_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The issue's FTS5-index-availability choice: a vector-only
        deployment (no FTS5 index ever built at this cache_dir) degrades to
        vector-only ranking with a logged warning, never a raise and never
        a lazily-built index on this read path."""
        pytest.importorskip("chromadb")
        import logging

        from athenaeum.search import VectorBackend

        wiki = _hybrid_test_wiki(tmp_path)
        cache = tmp_path.with_name(tmp_path.name + "-vector-only-cache")
        VectorBackend().build_index(_store_over(wiki.parent), cache)
        assert not (cache / "wiki-index.db").is_file()

        with caplog.at_level(logging.WARNING, logger="athenaeum.recall_service"):
            result = recall_search(
                wiki_store(wiki), "Acme", top_k=5, search_backend="vector", cache_dir=cache
            )
        assert "Acme Corp" in result
        assert any(
            "no FTS5 index exists" in record.message for record in caplog.records
        )

    def test_hybrid_surfaces_an_fts5_only_hit_vector_alone_would_miss(
        self, tmp_path: Path
    ) -> None:
        """The mechanism end to end, WITH a hybrid-off control (issue
        athenaeum#1792 review): a page that ranks well in fts5 (an exact
        lexical hit on its one rare, discriminating token) but is pushed
        out of a small ``top_k`` by several distractor pages that share
        MORE of the query's common terms -- so a small ``top_k`` vector-
        only ranking genuinely misses it -- still surfaces once hybrid
        fusion runs. The control (hybrid off, same query, same index) must
        show the page ABSENT; without it, vector alone might already rank
        the page first on a trivially small corpus and the "surfaces via
        fusion" claim would be unproven."""
        pytest.importorskip("chromadb")
        from athenaeum.search import FTS5Backend, VectorBackend

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # FTS5 indexes name/tags/aliases/description ONLY -- never the
        # body (see ``FTS5Backend._CREATE_SQL``) -- while the vector
        # backend embeds the whole file (frontmatter and body both), so
        # the distinguishing text goes in ``description:`` where BOTH
        # backends can see it, and each distractor's ``description:``
        # shares every COMMON query term but not the rare one. Their
        # combined bag-of-words overlap with the query out-scores the
        # (single-rare-term) target page under the test suite's offline
        # hashing-bow embedding stub (tests/offline_embeddings.py), even
        # though the target is the only page whose description contains
        # "Zylofoobar" at all -- verified below by the hybrid-off control.
        query = "Zylofoobar annual review process meeting schedule budget"
        for i in range(6):
            (wiki / f"distractor-{i}.md").write_text(
                f"---\nname: Distractor {i}\ndescription: annual review "
                "process meeting schedule budget planning operations "
                "quarterly summary logistics vendor contract\n---\n\n"
                f"filler{i} filler{i}b filler{i}c body text here.\n"
            )
        (wiki / "target.md").write_text(
            "---\nname: Target Page\ndescription: Zylofoobar annual "
            "review.\n---\n\nShort target body.\n"
        )

        cache = tmp_path.with_name(tmp_path.name + "-cache")
        FTS5Backend().build_index(_store_over(wiki.parent), cache)
        VectorBackend().build_index(_store_over(wiki.parent), cache)

        vector_only = recall_search(
            wiki_store(wiki),
            query,
            top_k=5,
            search_backend="vector",
            cache_dir=cache,
            config={"recall": {"hybrid": False}},
        )
        assert "Target Page" not in vector_only, (
            "fixture no longer demonstrates the failure mode -- vector "
            "alone already ranks the target page inside top_k; widen the "
            "distractor overlap or shrink top_k further"
        )

        hybrid_result = recall_search(
            wiki_store(wiki),
            query,
            top_k=5,
            search_backend="vector",
            cache_dir=cache,
            config={"recall": {"hybrid": True}},
        )
        assert "Target Page" in hybrid_result


# ---------------------------------------------------------------------------
# Default install without chromadb (issue athenaeum#1825)
# ---------------------------------------------------------------------------


class TestRecallSearchChromadbMissing:
    """``search_backend`` now defaults to ``"vector"``, so a default install
    that never ran ``pip install athenaeum[vector]`` must still answer a
    recall through the real ``recall_search`` MCP tool entry point -- not
    just at the ``VectorBackend.query`` unit level ``tests/test_search.py``
    already covers. This specifically exercises the hybrid dispatch path
    (``recall.hybrid`` on by default for ``search_backend="vector"``),
    where ``backend.query()`` is called TWICE on the SAME backend instance
    (the primary query, then the widened re-query for RRF fusion) -- the AC
    is ONE warning per recall, not one per internal query() call, which a
    unit test calling ``VectorBackend.query`` directly cannot observe."""

    def test_recall_search_falls_back_to_fts5_with_one_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging
        import sys

        from athenaeum.search import FTS5Backend

        wiki = _hybrid_test_wiki(tmp_path)
        cache = tmp_path.with_name(tmp_path.name + "-cache")
        # FTS5 is built unconditionally by session-start-recall.sh in every
        # real deployment regardless of search_backend -- reproduce that.
        FTS5Backend().build_index(_store_over(wiki.parent), cache)
        assert not (cache / "wiki-vectors").is_dir()  # no vector index either

        monkeypatch.setitem(sys.modules, "chromadb", None)

        with caplog.at_level(logging.WARNING, logger="athenaeum.search"):
            result = recall_search(
                wiki_store(wiki), "Acme", top_k=5, search_backend="vector", cache_dir=cache
            )

        assert "Acme Corp" in result
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1, warnings
        assert "chromadb" in warnings[0].message


# ---------------------------------------------------------------------------
# Parent/Sub-pages relation lines (issue athenaeum#2538)
# ---------------------------------------------------------------------------


def _relation_line(result: str, label: str) -> str:
    """The single ``**<label>:**`` line in a rendered recall result, or
    ``""``."""
    for line in result.splitlines():
        if line.startswith(f"**{label}:**"):
            return line
    return ""


def _write_parent_and_children(
    wiki: Path,
    *,
    parent_uid: str = "company-acme",
    parent_name: str = "Acme Corp",
    children: list[tuple[str, str, str | None]] = (),  # (uid, name, audience)
) -> None:
    """Write one parent page and N child pages, new-shape relation, each
    child optionally carrying an ``audience:`` grant (issue athenaeum#2538
    AC3's test fixture shape)."""
    related_lines = "\n".join(
        f"  - uid: {uid}\n    role: child\n    via: attach" for uid, _name, _aud in children
    )
    related_block = f"related:\n{related_lines}\n" if children else ""
    (wiki / f"{parent_uid}.md").write_text(
        f"---\nuid: {parent_uid}\ntype: company\nname: {parent_name}\n"
        f"{related_block}---\n\n{parent_name} is a company.\n"
    )
    for uid, name, audience in children:
        audience_line = f"audience: [{audience}]\n" if audience else ""
        (wiki / f"{uid}.md").write_text(
            f"---\nuid: {uid}\ntype: company\nname: {name}\nparent: {parent_uid}\n"
            f"{audience_line}---\n\n{name} is a sub-page.\n"
        )


class TestParentAndSubPagesLines:
    """AC1/AC2/AC4: a child hit names its parent; a parent hit names its
    sub-pages (capped, with a remainder count); a uid on either line is not
    repeated on ``**Links:**``."""

    def test_child_hit_renders_parent_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_parent_and_children(
            wiki, children=[("company-acme-finance", "Acme Finance", None)]
        )
        result = recall_search(wiki_store(wiki), "Acme Finance sub-page")
        assert (
            _relation_line(result, "Parent")
            == "**Parent:** company-acme — Acme Corp"
        )

    def test_parent_hit_renders_sub_pages_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_parent_and_children(
            wiki,
            children=[
                ("company-acme-finance", "Acme Finance", None),
                ("company-acme-ops", "Acme Ops", None),
            ],
        )
        result = recall_search(wiki_store(wiki), "Acme Corp company")
        line = _relation_line(result, "Sub-pages")
        assert "company-acme-finance — Acme Finance" in line
        assert "company-acme-ops — Acme Ops" in line
        assert "more)" not in line  # both within the default cap

    def test_sub_pages_line_capped_with_remainder_count(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        children = [
            (f"company-acme-child{i}", f"Acme Child {i}", None) for i in range(3)
        ]
        _write_parent_and_children(wiki, children=children)
        result = recall_search(
            wiki_store(wiki), "Acme Corp company", config={"recall": {"sub_pages_cap": 2}}
        )
        line = _relation_line(result, "Sub-pages")
        assert "(+1 more)" in line
        # Exactly 2 names shown, matching the cap.
        assert line.count(" — Acme Child") == 2

    def test_page_with_no_relation_renders_neither_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "lonely.md").write_text(
            "---\nuid: lonely\ntype: company\nname: Lonely Co\n---\n\n"
            "Lonely Co has no relation at all.\n"
        )
        result = recall_search(wiki_store(wiki), "Lonely Co")
        assert "**Parent:**" not in result
        assert "**Sub-pages:**" not in result

    def test_relation_uids_are_not_repeated_on_links_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_parent_and_children(
            wiki, children=[("company-acme-finance", "Acme Finance", None)]
        )
        # The parent ALSO links to its child via an ordinary wikilink in
        # body -- the uid must appear on Sub-pages, never a second time on
        # Links.
        (wiki / "company-acme.md").write_text(
            "---\nuid: company-acme\ntype: company\nname: Acme Corp\n"
            "related:\n  - uid: company-acme-finance\n    role: child\n    via: attach\n"
            "---\n\nAcme Corp is a company. See [[company-acme-finance]] and "
            "[[other-page]].\n"
        )
        (wiki / "other-page.md").write_text(
            "---\nuid: other-page\ntype: reference\nname: Other Page\n---\n\nOther.\n"
        )
        result = recall_search(wiki_store(wiki), "Acme Corp company")
        sub_pages_line = _relation_line(result, "Sub-pages")
        links_line = _links_line(result)
        assert "company-acme-finance" in sub_pages_line
        assert "company-acme-finance" not in links_line
        assert "other-page" in links_line


class TestParentSubPagesOwnerView:
    """AC3: both lines pass through the SAME audience/policy filter as the
    hit. A sub-page the caller may not see is neither named nor counted --
    the remainder count is computed AFTER filtering, never before."""

    def _wiki(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_parent_and_children(
            wiki,
            parent_name="Acme Corp",
            children=[
                ("company-acme-visible", "Acme Visible", "secondary"),
                ("company-acme-restricted", "Acme Restricted", "other-role"),
            ],
        )
        # Parent itself is public so both audiences see the hit at all.
        (wiki / "company-acme.md").write_text(
            "---\nuid: company-acme\ntype: company\nname: Acme Corp\naccess: open\n"
            "related:\n"
            "  - uid: company-acme-visible\n    role: child\n    via: attach\n"
            "  - uid: company-acme-restricted\n    role: child\n    via: attach\n"
            "---\n\nAcme Corp is a company.\n"
        )
        return wiki

    def test_owner_sees_both_children(self, tmp_path: Path) -> None:
        wiki = self._wiki(tmp_path)
        result = recall_search(wiki_store(wiki), "Acme Corp company")
        line = _relation_line(result, "Sub-pages")
        assert "Acme Visible" in line
        assert "Acme Restricted" in line
        assert "more)" not in line




class TestParentSubPagesRankingUnchanged:
    """AC5: ranking and the hit set are unchanged by this slice -- the
    ordered hit list is identical whether or not a relation is present;
    only the rendered relation lines differ."""

    @staticmethod
    def _build(root: Path, *, with_relation: bool) -> Path:
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        related_block = (
            "related:\n  - uid: company-acme-finance\n    role: child\n    via: attach\n"
            if with_relation
            else ""
        )
        parent_block = "parent: company-acme\n" if with_relation else ""
        (wiki / "company-acme.md").write_text(
            f"---\nuid: company-acme\ntype: company\nname: Acme Corp\n{related_block}"
            "---\n\nAcme Corp is a retainer client of note.\n"
        )
        (wiki / "company-acme-finance.md").write_text(
            f"---\nuid: company-acme-finance\ntype: company\nname: Acme Finance\n"
            f"{parent_block}---\n\nAcme Finance handles the retainer billing.\n"
        )
        (wiki / "company-other.md").write_text(
            "---\nuid: company-other\ntype: company\nname: Other Retainer\n---\n\n"
            "Other Retainer is also a retainer client of note.\n"
        )
        return wiki

    def test_ranked_hits_identical_with_and_without_relation(
        self, tmp_path: Path
    ) -> None:
        without_relation = recall_search(
            wiki_store(self._build(tmp_path / "a", with_relation=False)), "retainer client"
        )
        with_relation = recall_search(
            wiki_store(self._build(tmp_path / "b", with_relation=True)), "retainer client"
        )
        assert _ranked_hits(without_relation) == _ranked_hits(with_relation)
        assert _ranked_hits(without_relation) != []

    @staticmethod
    def _ordered_uids(result: str) -> list[str]:
        """The ``**Uid:**`` value off each hit, in RENDER order -- a plain
        ``list[str]``, so a test comparing two of these with ``==`` would
        actually fail on a reorder (a ``set`` comparison would not)."""
        return [
            line.removeprefix("**Uid:** ").strip()
            for line in result.splitlines()
            if line.startswith("**Uid:**")
        ]

    def test_ordered_uid_sequence_is_identical_with_and_without_relation(
        self, tmp_path: Path
    ) -> None:
        """AC5, stated as the exact discriminator the issue names: "the
        ordered hit list for a fixture query is identical before and
        after." Asserted on the ordered uid LIST (would fail under a
        reorder), never a set (which would not)."""
        without_relation = recall_search(
            wiki_store(self._build(tmp_path / "a", with_relation=False)), "retainer client"
        )
        with_relation = recall_search(
            wiki_store(self._build(tmp_path / "b", with_relation=True)), "retainer client"
        )
        without_uids = self._ordered_uids(without_relation)
        with_uids = self._ordered_uids(with_relation)
        # Sanity: a real, non-trivial 3-hit ordering exists to compare (not
        # a degenerate single-hit fixture that would pass trivially).
        assert without_uids == ["company-other", "company-acme", "company-acme-finance"]
        assert without_uids == with_uids

    @staticmethod
    def _without_relation_lines(text: str) -> str:
        return "\n".join(
            line
            for line in text.splitlines()
            if not line.startswith(("**Parent:**", "**Sub-pages:**"))
        )

    def test_only_relation_lines_differ(self, tmp_path: Path) -> None:
        # A relation line is an ADDED line (not a same-position rewrite like
        # the Links line is), so the two renderings have different line
        # counts -- strip the relation lines from both and compare what's
        # left, rather than a positional zip.
        without_relation = recall_search(
            wiki_store(self._build(tmp_path / "a", with_relation=False)), "retainer client"
        )
        with_relation = recall_search(
            wiki_store(self._build(tmp_path / "b", with_relation=True)), "retainer client"
        )
        assert without_relation != with_relation
        assert self._without_relation_lines(without_relation) == self._without_relation_lines(
            with_relation
        )
        assert not any(
            line.startswith(("**Parent:**", "**Sub-pages:**"))
            for line in without_relation.splitlines()
        )
        assert any(
            line.startswith(("**Parent:**", "**Sub-pages:**"))
            for line in with_relation.splitlines()
        )


class TestParentSubPagesLaziness:
    """AC6: a recall whose hits carry no relation makes no extra file reads
    -- matching the laziness of ``_LinkNameIndex``. Proven by spying on the
    exact resolution primitive both the Links line and the relation lines
    share (``_LinkNameIndex.meta_for``), never by an output-shape
    assertion alone."""

    def test_no_relation_resolution_calls_when_no_hit_carries_a_relation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "lonely.md").write_text(
            "---\nuid: lonely\ntype: company\nname: Lonely Co\n---\n\n"
            "Lonely Co has no relation and no outbound links at all.\n"
        )
        calls: list[str] = []
        original = recall_service._LinkNameIndex.meta_for

        def _spy(self: "recall_service._LinkNameIndex", uid: str) -> object:
            calls.append(uid)
            return original(self, uid)

        monkeypatch.setattr(recall_service._LinkNameIndex, "meta_for", _spy)
        result = recall_search(wiki_store(wiki), "Lonely Co")
        assert "Lonely Co" in result
        assert calls == []

    def test_relation_resolution_only_fires_for_a_hit_that_carries_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Negative control on the spy itself: a hit that DOES carry a
        relation must trigger at least one resolution call, proving the
        zero-call result above is laziness, not a broken spy."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        _write_parent_and_children(
            wiki, children=[("company-acme-finance", "Acme Finance", None)]
        )
        calls: list[str] = []
        original = recall_service._LinkNameIndex.meta_for

        def _spy(self: "recall_service._LinkNameIndex", uid: str) -> object:
            calls.append(uid)
            return original(self, uid)

        monkeypatch.setattr(recall_service._LinkNameIndex, "meta_for", _spy)
        recall_search(wiki_store(wiki), "Acme Finance sub-page")
        assert calls  # the child hit's Parent line resolved at least one uid


class TestRememberWriteOpensTheConfiguredStore:
    """athenaeum#3247: ``remember_write`` opens the configured store on demand, so a
    memory-backed store is written in memory and raw intake never reaches the disk."""

    @pytest.mark.skipif(
        not hasattr(__import__("athenaeum.storage.routing", fromlist=["x"]), "_facade_raw_target"),
        reason="needs the raw-intake store routing of athenaeum#3555 (runs once it merges)",
    )
    def test_memory_config_writes_no_file(self, tmp_path: Path) -> None:
        from athenaeum import storage

        root = tmp_path / "knowledge"
        (root / "raw").mkdir(parents=True)
        (root / "wiki").mkdir()
        config = {"storage": {"history": "none", "backend": "memory"}}
        with storage.acting_as(storage.Caller.system("cli")):
            result = mcp_server.remember_write(
                facade_for(root, config),
                "Riley prefers terse status updates.",
                config=config,
            )
        assert result.startswith("Saved to ")
        assert [p for p in (root / "raw").rglob("*") if p.is_file()] == []


class TestNewestAssistantModelThroughHostDir:
    """The transcript lookup goes through the Claude projects host directory."""

    @staticmethod
    def _transcript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        config_dir = tmp_path / "claude"
        scope = config_dir / "projects" / "-scope"
        scope.mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        lines = [
            {"type": "assistant", "message": {"model": "model-old"}},
            {"type": "user", "message": {"content": "hi"}},
            {"type": "assistant", "message": {"model": "model-new"}},
        ]
        path = scope / "sess-1.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        return path

    def test_returns_the_newest_assistant_model(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._transcript(tmp_path, monkeypatch)
        assert mcp_server._newest_assistant_model("sess-1") == "model-new"

    def test_reads_only_the_tail_of_a_large_transcript(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = self._transcript(tmp_path, monkeypatch)
        head = json.dumps({"type": "assistant", "message": {"model": "model-head"}}) + "\n"
        filler = "x" * (mcp_server._INFERRED_MODEL_TAIL_READ_BYTES + 10) + "\n"
        path.write_text(head + filler, encoding="utf-8")
        assert mcp_server._newest_assistant_model("sess-1") == ""

    @pytest.mark.parametrize("session_id", ["", "nope", "../sess-1", "a/b"])
    def test_unknown_or_unsafe_session_ids_name_no_transcript(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str
    ) -> None:
        self._transcript(tmp_path, monkeypatch)
        assert mcp_server._newest_assistant_model(session_id) == ""
