"""Tests for auto-memory ingest path (C1, issue athenaeum#195).

Covers :func:`athenaeum.librarian.discover_auto_memory_files` and the
:class:`athenaeum.models.AutoMemoryFile` record schema. The ingest path
is a parallel sibling to :func:`discover_raw_files` — these tests verify
prefix matching, exclusion contracts, scope preservation, and
entity-schema isolation (no collision with ``RAW_FILE_RE``).

Clustering (C2) and merge (C3) are out of scope for this file.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.storage import facade_for
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)


@pytest.fixture(autouse=True)
def _isolated_live_session_guard_projects_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue athenaeum#1728: keep this suite's retire tests off the REAL ``~/.claude/projects``.

    This file's fixtures (``retire_root``, ``_build_two_member_root``) reuse
    a scope name shaped like a real Claude Code project's path-hash
    directory — which, run on the machine that scope name actually names,
    collides with a real transcript directory the live-session guard added
    in athenaeum#1728 now actively checks for recent activity. Without this,
    a run_retire_pass() call in this file observes that OPERATOR'S actual
    live session and wrongly holds a file these tests expect moved. Point
    the guard's ``projects_root`` default at an empty synthetic dir for
    every test in this module instead; ``tests/test_retire_live_session_guard.py``
    exercises the guard itself with a scope name that cannot collide.
    """
    monkeypatch.setattr(
        "athenaeum.retire.default_projects_root",
        lambda: tmp_path / "_no_such_projects_root",
    )
    # Same isolation for the guard's session-end-marker cache dir -- a real
    # ``~/.cache/athenaeum`` marker for one of these scope names would be an
    # equally real (if less likely) hermeticity leak in the other direction.
    monkeypatch.setattr(
        "athenaeum.retire.resolve_cache_dir",
        lambda *a, **k: tmp_path / "_no_such_cache_dir",
    )


@pytest.fixture
def mock_anthropic(monkeypatch: pytest.MonkeyPatch):
    """Patch anthropic.Anthropic + a fake key so run()'s startup gate passes.

    Mirrors tests/test_session_end.py's own fixture of the same name --
    needed here (issue athenaeum#1728 Quine follow-up) for the non-``merge_only``
    ``run()`` tests, which go through the same ``ANTHROPIC_API_KEY``-required
    startup gate a ``merge_only``/``dry_run`` call never reaches.
    """
    from unittest.mock import MagicMock

    import anthropic as anthropic_mod

    client = MagicMock()
    # A real (if minimal) JSON-object response text -- several phases (e.g.
    # claim-kind classification) parse `.content[0].text` as JSON via
    # `athenaeum.json_utils.extract_json_object`, which requires an actual
    # string; a bare MagicMock reaches a regex call and raises TypeError.
    client.messages.create.return_value = MagicMock(content=[MagicMock(text="{}")])
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: client)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
    return client


# ---------------------------------------------------------------------------
# Synthetic tree fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def auto_memory_root(tmp_path: Path) -> Path:
    """Build a synthetic ``knowledge/raw/auto-memory/`` tree for tests.

    Mirrors the production layout exactly: scope directories are named
    after the path-hash identifier (``-Users-tristankromer-Code-voltaire``
    style), ``_unscoped/`` is a real scope dir, ``MEMORY.md`` sits in each
    scope, and ``_migration-log.jsonl`` lives at the auto-memory root.
    Returns the ``knowledge_root`` (parent of ``raw/``) — tests pass this
    straight to :func:`discover_auto_memory_files`.
    """
    knowledge_root = tmp_path / "knowledge"
    auto = knowledge_root / "raw" / "auto-memory"
    auto.mkdir(parents=True)

    # Write a config that opts into raw/auto-memory as an extra intake
    # root (matches the shipped default, but we declare it explicitly so
    # the test doesn't depend on defaults drifting).
    (knowledge_root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )

    # Scope 1: voltaire — 5 project_* + 1 typo clone
    voltaire = auto / "-Users-tristankromer-Code-voltaire"
    voltaire.mkdir()
    for i in range(5):
        (voltaire / f"project_voltaire_part{i}.md").write_text(
            "---\n"
            f"name: Voltaire component {i}\n"
            f"description: Description {i}\n"
            "type: project\n"
            "originSessionId: abc123\n"
            "---\n"
            f"Body for part {i}.\n",
            encoding="utf-8",
        )
    # Typo clone — prefix strict, body tolerant
    (voltaire / "project_voltair_nanoclaw.md").write_text(
        "---\nname: Voltair typo\ntype: project\n---\nTypo body.\n",
        encoding="utf-8",
    )
    # MEMORY.md — MUST be excluded
    (voltaire / "MEMORY.md").write_text(
        "---\nname: MEMORY\n---\nTable of contents.\n",
        encoding="utf-8",
    )

    # Scope 2: _unscoped — has originSessionId even though scope=null
    unscoped = auto / "_unscoped"
    unscoped.mkdir()
    (unscoped / "feedback_unscoped_rule_a.md").write_text(
        "---\n"
        "name: Unscoped feedback A\n"
        "type: feedback\n"
        "originSessionId: ffff1111\n"
        "---\nUnscoped body A.\n",
        encoding="utf-8",
    )
    (unscoped / "feedback_unscoped_rule_b.md").write_text(
        "---\n"
        "name: Unscoped feedback B\n"
        "type: feedback\n"
        "originSessionId: ffff2222\n"
        "---\nUnscoped body B.\n",
        encoding="utf-8",
    )

    # Scope 3: some-scope — user + reference + Recall_ (capital R)
    some = auto / "some-scope"
    some.mkdir()
    (some / "user_tristan_profile.md").write_text(
        "---\nname: Tristan profile\ntype: user\n---\nProfile body.\n",
        encoding="utf-8",
    )
    (some / "reference_sentry_projects.md").write_text(
        "---\nname: Sentry projects\ntype: reference\nsources:\n  - sentry.io\n---\nRef body.\n",
        encoding="utf-8",
    )
    (some / "Recall_architecture.md").write_text(
        "---\nname: Recall arch\ntype: reference\n---\nRecall body.\n",
        encoding="utf-8",
    )

    # Sibling file at auto-memory root — MUST be excluded by
    # directory-only iteration. If the scanner mistakenly descended into
    # non-directories we'd pick this up as a file (but it's not .md
    # anyway — belt and suspenders).
    (auto / "_migration-log.jsonl").write_text(
        '{"ts": "2026-04-21T00:00:00Z", "op": "test"}\n',
        encoding="utf-8",
    )

    # Also plant an entity-schema file in one scope to verify the
    # auto-memory regex does NOT match it (cross-schema isolation).
    (voltaire / "20260422T120000Z-a1b2c3d4.md").write_text(
        "---\nuid: a1b2c3d4\nname: Entity-format stray\n---\nBody.\n",
        encoding="utf-8",
    )

    return knowledge_root


# ---------------------------------------------------------------------------
# Regex semantics
# ---------------------------------------------------------------------------


class TestAutoMemoryFileRegex:
    def test_matches_all_five_prefixes(self) -> None:
        from athenaeum.intake import AUTO_MEMORY_FILE_RE

        for name in (
            "feedback_x.md",
            "project_y.md",
            "reference_z.md",
            "user_tristan.md",
            "Recall_architecture.md",
        ):
            assert AUTO_MEMORY_FILE_RE.match(name), f"should match: {name}"

    def test_tolerant_to_typo_body(self) -> None:
        from athenaeum.intake import AUTO_MEMORY_FILE_RE

        # Typo clone must still match — dedup is C2's job, not the regex.
        assert AUTO_MEMORY_FILE_RE.match("project_voltair_nanoclaw.md")

    def test_rejects_entity_schema_filenames(self) -> None:
        from athenaeum.intake import AUTO_MEMORY_FILE_RE, RAW_FILE_RE

        # Entity-schema files (<timestamp>-<uuid8>.md) must NOT be
        # picked up by the auto-memory regex, and vice versa. This is
        # the load-bearing isolation guarantee.
        entity_name = "20260422T120000Z-a1b2c3d4.md"
        assert RAW_FILE_RE.match(entity_name)
        assert AUTO_MEMORY_FILE_RE.match(entity_name) is None

    def test_rejects_memory_md(self) -> None:
        from athenaeum.intake import AUTO_MEMORY_FILE_RE

        assert AUTO_MEMORY_FILE_RE.match("MEMORY.md") is None


# ---------------------------------------------------------------------------
# discover_auto_memory_files
# ---------------------------------------------------------------------------


class TestDiscoverAutoMemoryFiles:
    def test_discovers_files_across_scopes(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        # voltaire: 5 project + 1 typo clone = 6
        # _unscoped: 2 feedback
        # some-scope: user + reference + Recall = 3
        # MEMORY.md excluded (one per scope would otherwise = +3)
        # Entity-schema file excluded by regex = +0
        assert len(files) == 11

    def test_typo_clone_ingested_as_distinct_record(
        self,
        auto_memory_root: Path,
        content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        names = {f.path.name for f in files}
        # Dedup is C2's job — the ingest path must surface the typo
        # as its own record.
        assert "project_voltaire_part0.md" in names
        assert "project_voltair_nanoclaw.md" in names

    def test_memory_md_excluded(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        assert not any(f.path.name == "MEMORY.md" for f in files)

    def test_migration_log_excluded(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        assert not any(f.path.name == "_migration-log.jsonl" for f in files)
        # And it wasn't somehow reinterpreted as a scope dir:
        assert "_migration-log.jsonl" not in {f.origin_scope for f in files}

    def test_unscoped_is_included(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        unscoped = [f for f in files if f.origin_scope == "_unscoped"]
        assert len(unscoped) == 2

    def test_unscoped_preserves_origin_session_id(
        self,
        auto_memory_root: Path,
        content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        unscoped = {f.path.name: f for f in files if f.origin_scope == "_unscoped"}
        # _unscoped files have originSessionId populated even though the
        # scope itself is _unscoped — the AC from the issue body
        # explicitly calls this out.
        assert unscoped["feedback_unscoped_rule_a.md"].origin_session_id == "ffff1111"
        assert unscoped["feedback_unscoped_rule_b.md"].origin_session_id == "ffff2222"

    def test_scope_preserved_verbatim(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        scopes = {f.origin_scope for f in files}
        # Scope dirname is the canonical identifier — path-hash kept
        # in full, not normalized.
        assert "-Users-tristankromer-Code-voltaire" in scopes
        assert "_unscoped" in scopes
        assert "some-scope" in scopes

    def test_memory_type_extracted_from_prefix(
        self,
        auto_memory_root: Path,
        content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        by_name = {f.path.name: f for f in files}
        assert by_name["project_voltaire_part0.md"].memory_type == "project"
        assert by_name["feedback_unscoped_rule_a.md"].memory_type == "feedback"
        assert by_name["user_tristan_profile.md"].memory_type == "user"
        assert by_name["reference_sentry_projects.md"].memory_type == "reference"
        # Capital-R Recall normalizes to lowercase.
        assert by_name["Recall_architecture.md"].memory_type == "recall"

    def test_frontmatter_fields_preserved(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        by_name = {f.path.name: f for f in files}
        ref = by_name["reference_sentry_projects.md"]
        assert ref.sources == ["sentry.io"]
        assert ref.name == "Sentry projects"

    def test_entity_schema_file_ignored(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        # The planted 20260422T120000Z-a1b2c3d4.md must NOT appear —
        # it doesn't match AUTO_MEMORY_FILE_RE. The entity-intake path
        # owns those files; auto-memory must not poach them.
        assert not any(f.path.name.startswith("20260422T120000Z") for f in files)

    def test_missing_knowledge_root_returns_empty(
        self, tmp_path: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        # A knowledge root with no raw/auto-memory subtree at all —
        # resolve_extra_intake_roots will warn and return []; discovery
        # must return an empty list, not crash.
        bare = tmp_path / "bare"
        bare.mkdir()
        assert discover_auto_memory_files(open_test_store(bare), reader=content_reader) == []


# ---------------------------------------------------------------------------
# AutoMemoryFile record schema
# ---------------------------------------------------------------------------


class TestAutoMemoryRecord:
    def test_ref_format(self, auto_memory_root: Path, content_reader, open_test_store) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        unscoped = [f for f in files if f.origin_scope == "_unscoped"]
        assert unscoped[0].ref.startswith("_unscoped/")
        assert unscoped[0].ref.endswith(".md")

    def test_content_accessor(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        target = next(f for f in files if f.path.name == "project_voltaire_part0.md")
        assert "Body for part 0." in target.content


# ---------------------------------------------------------------------------
# Issue athenaeum#173: self-reference in refines / supersedes is dropped + warned
# ---------------------------------------------------------------------------


class TestSelfReferenceLint:
    def _make_root(self, tmp_path: Path, frontmatter: str) -> Path:
        knowledge_root = tmp_path / "knowledge"
        auto = knowledge_root / "raw" / "auto-memory"
        scope = auto / "_unscoped"
        scope.mkdir(parents=True)
        (knowledge_root / "athenaeum.yaml").write_text(
            "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
            encoding="utf-8",
        )
        (scope / "project_self.md").write_text(
            f"---\n{frontmatter}---\nBody.\n",
            encoding="utf-8",
        )
        return knowledge_root

    def test_refines_self_dropped(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        root = self._make_root(
            tmp_path,
            "name: Self Memory\n"
            "description: d\n"
            "type: project\n"
            "refines:\n"
            "  - Self Memory\n"
            "  - Other Memory\n",
        )
        with caplog.at_level("WARNING"):
            files = discover_auto_memory_files(open_test_store(root), reader=content_reader)
        assert len(files) == 1
        assert files[0].refines == ["Other Memory"]
        assert any("refines self" in r.message for r in caplog.records)

    def test_supersedes_self_dropped(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        root = self._make_root(
            tmp_path,
            "name: Self Memory\n"
            "description: d\n"
            "type: project\n"
            "supersedes:\n"
            "  - name: Self Memory\n"
            "    as_of: 2026-01-01\n"
            "    reason: typo\n"
            "  - name: Other Memory\n"
            "    as_of: 2026-01-02\n"
            "    reason: real\n",
        )
        with caplog.at_level("WARNING"):
            files = discover_auto_memory_files(open_test_store(root), reader=content_reader)
        assert len(files) == 1
        assert [s["name"] for s in files[0].supersedes] == ["Other Memory"]
        assert any("supersedes self" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Issue athenaeum#260: origin-traced source footnotes (source_type / source_ref)
# ---------------------------------------------------------------------------


class TestSourceTypeSchema:
    """``_parse_one_source`` carries source_type + source_ref (slice A, athenaeum#260)."""

    def test_dict_source_carries_type_and_ref(self) -> None:
        from athenaeum.merge import _parse_one_source

        parsed = _parse_one_source(
            {
                "session": "abc123",
                "turn": 4,
                "source_type": "user-stated",
                "source_ref": "abc123#turn4",
            },
            "some-scope",
        )
        assert parsed is not None
        assert parsed["source_type"] == "user-stated"
        assert parsed["source_ref"] == "abc123#turn4"

    def test_missing_type_defaults_inferred(self) -> None:
        from athenaeum.merge import _parse_one_source

        parsed = _parse_one_source({"session": "abc123", "turn": 2}, "some-scope")
        assert parsed is not None
        assert parsed["source_type"] == "inferred"
        # A missing source_ref is back-filled from session+turn, never blank.
        assert parsed["source_ref"] == "abc123#turn2"

    def test_invalid_type_coerced_to_inferred(self) -> None:
        from athenaeum.merge import _parse_one_source

        parsed = _parse_one_source(
            {"session": "abc123", "source_type": "wishful-thinking"},
            "some-scope",
        )
        assert parsed is not None
        assert parsed["source_type"] == "inferred"

    def test_bare_string_source_is_inferred(self) -> None:
        from athenaeum.merge import _parse_one_source

        parsed = _parse_one_source("abc123", "some-scope")
        assert parsed is not None
        assert parsed["source_type"] == "inferred"
        # The legacy bare-UUID ref is the session id — never a filename.
        assert parsed["source_ref"] == "abc123"

    def test_source_ref_is_never_the_raw_filename(self) -> None:
        from athenaeum.merge import _parse_one_source

        parsed = _parse_one_source(
            {"session": "abc123", "turn": 1, "origin_scope": "some-scope"},
            "some-scope",
        )
        assert parsed is not None
        assert "auto-memory" not in parsed["source_ref"]
        assert not parsed["source_ref"].endswith(".md")

    def test_explicit_filename_source_ref_is_rejected(self) -> None:
        from athenaeum.merge import _parse_one_source

        # The DANGEROUS path (Quine M1): a producer explicitly stamps a raw
        # auto-memory filename into source_ref. The guard must reject it and
        # fall back to the safe session+turn ref — not pass it through.
        parsed = _parse_one_source(
            {
                "session": "abc123",
                "turn": 7,
                "origin_scope": "some-scope",
                "source_ref": "raw/auto-memory/some-scope/user_tristan_address.md",
            },
            "some-scope",
        )
        assert parsed is not None
        assert parsed["source_ref"] == "abc123#turn7"
        assert "auto-memory" not in parsed["source_ref"]
        assert not parsed["source_ref"].endswith(".md")

    def test_explicit_bare_md_source_ref_is_rejected(self) -> None:
        from athenaeum.merge import _parse_one_source

        # Even a non-auto-memory ``.md`` ref is filename-shaped and rejected.
        parsed = _parse_one_source(
            {"session": "sess9", "source_ref": "user_profile.md"},
            "some-scope",
        )
        assert parsed is not None
        assert parsed["source_ref"] == "sess9"

    def test_turn_zero_ref_is_preserved(self) -> None:
        from athenaeum.merge import _parse_one_source

        # Guard against a future ``if turn:`` regression — turn 0 is a real
        # turn and must render ``#turn0``, not collapse to the bare session.
        parsed = _parse_one_source({"session": "abc123", "turn": 0}, "some-scope")
        assert parsed is not None
        assert parsed["source_ref"] == "abc123#turn0"


class TestDedupeSourcesProvenance:
    """``dedupe_sources`` collapses same-(session,turn) to the FIRST entry."""

    def test_first_provenance_wins_on_collision(self) -> None:
        from athenaeum.merge import dedupe_sources

        # Same (session, turn), different provenance. The dedupe key ignores
        # source_type/source_ref, so the FIRST entry (input order) wins.
        deduped = dedupe_sources(
            [
                {"session": "s1", "turn": 2, "source_type": "user-stated"},
                {"session": "s1", "turn": 2, "source_type": "inferred"},
            ]
        )
        assert len(deduped) == 1
        assert deduped[0]["source_type"] == "user-stated"


class TestSourceFootnoteRendering:
    """``render_merged_entry`` renders origin-traced footnotes into the body."""

    def _entry(self) -> "object":
        from athenaeum.merge import MergedWikiEntry

        return MergedWikiEntry(
            topic_slug="tristan-profile",
            cluster_id="some-scope-1",
            cluster_centroid_score=1.0,
            contradictions_detected=False,
            origin_scopes=["some-scope"],
            sources=[
                {
                    "session": "abc123",
                    "turn": 4,
                    "origin_scope": "some-scope",
                    "source_type": "user-stated",
                    "source_ref": "abc123#turn4",
                },
                {
                    "session": "def456",
                    "origin_scope": "some-scope",
                    "source_type": "external",
                    "source_ref": "https://www.hbs.edu/startup",
                },
            ],
            body="Tristan's profile.\n",
        )

    def test_footnotes_rendered_in_body(self) -> None:
        from athenaeum.merge import render_merged_entry

        out = render_merged_entry(self._entry())
        # Footnote definitions carrying source_type + source_ref appear in
        # the body, matching the worked-example ``[^name]: **Source:**`` style.
        assert "[^src-1]:" in out
        assert "**Source:**" in out
        assert "user-stated" in out
        assert "abc123#turn4" in out
        assert "external" in out
        assert "https://www.hbs.edu/startup" in out

    def test_footnotes_never_cite_raw_filename(self) -> None:
        from athenaeum.merge import render_merged_entry, render_source_footnotes

        out = render_merged_entry(self._entry())
        footnotes = render_source_footnotes(self._entry().sources)
        assert footnotes.strip() != ""
        # The ultimate-source rule: the raw auto-memory path is never cited.
        assert "raw/auto-memory" not in out
        assert ".md`" not in footnotes

    def test_round_trip_type_and_ref_through_frontmatter(self) -> None:
        from athenaeum.merge import _parse_one_source, render_merged_entry
        from athenaeum.models import parse_frontmatter

        out = render_merged_entry(self._entry())
        meta, _body = parse_frontmatter(out)
        sources = meta["sources"]
        assert sources[0]["source_type"] == "user-stated"
        assert sources[0]["source_ref"] == "abc123#turn4"
        # Re-parsing the rendered frontmatter preserves the new fields.
        reparsed = _parse_one_source(sources[0], "some-scope")
        assert reparsed is not None
        assert reparsed["source_type"] == "user-stated"
        assert reparsed["source_ref"] == "abc123#turn4"

    def test_footnotes_are_a_trailing_appendix_not_inline(self) -> None:
        from athenaeum.merge import render_merged_entry

        # Slice-A contract (Quine S2): footnotes are a trailing sources
        # APPENDIX. The original body text precedes all [^src-N] definitions.
        #
        # Issue athenaeum#1730 (the slice B this comment used to await) added
        # the inline markers — but attaches them in ``merge_cluster_row``,
        # where the member->source association still exists, NOT here. By the
        # time ``render_merged_entry`` runs, only the page-level union is left
        # and it could not say which sentence came from which source. So the
        # renderer is still marker-free over a body handed to it, and that is
        # the boundary this test now pins: an entry whose body arrives
        # unmarked comes back out unmarked.
        out = render_merged_entry(self._entry())
        body_marker = out.index("Tristan's profile.")
        first_footnote = out.index("[^src-1]:")
        assert body_marker < first_footnote
        # The body paragraph itself has no inline [^src reference appended.
        body_line = out[body_marker : out.index("\n", body_marker)]
        assert "[^src" not in body_line

    def test_footnote_carries_claim_and_verdict(self) -> None:
        """Issue athenaeum#262: a footnote renders the granular claim + resolved verdict."""
        from athenaeum.merge import MergedWikiEntry, render_source_footnotes

        entry = MergedWikiEntry(
            topic_slug="t",
            cluster_id="c-1",
            cluster_centroid_score=1.0,
            contradictions_detected=False,
            sources=[
                {
                    "session": "abc123",
                    "turn": 4,
                    "source_type": "user-stated",
                    "source_ref": "abc123#turn4",
                    "claim": "Tristan lives in San Francisco.",
                    "verdict": "not_a_conflict",
                }
            ],
        )
        footnotes = render_source_footnotes(entry.sources)
        assert "**Claim:**" in footnotes
        assert "Tristan lives in San Francisco." in footnotes
        assert "**Verdict:** not_a_conflict" in footnotes

    def test_claim_and_verdict_round_trip_through_frontmatter(self) -> None:
        """The granular diff target survives a frontmatter render + reparse."""
        from athenaeum.merge import (
            MergedWikiEntry,
            _parse_one_source,
            render_merged_entry,
        )
        from athenaeum.models import parse_frontmatter

        entry = MergedWikiEntry(
            topic_slug="t",
            cluster_id="c-1",
            cluster_centroid_score=1.0,
            contradictions_detected=False,
            sources=[
                {
                    "session": "abc123",
                    "turn": 4,
                    "source_type": "user-stated",
                    "source_ref": "abc123#turn4",
                    "claim": "Tristan lives in San Francisco.",
                    "verdict": "not_a_conflict",
                }
            ],
            body="Body.\n",
        )
        out = render_merged_entry(entry)
        meta, _ = parse_frontmatter(out)
        reparsed = _parse_one_source(meta["sources"][0], "scope")
        assert reparsed is not None
        assert reparsed["claim"] == "Tristan lives in San Francisco."
        assert reparsed["verdict"] == "not_a_conflict"

    def test_legacy_source_without_claim_or_verdict_still_renders(self) -> None:
        """Backward compat: a pre-athenaeum#262 source (no claim/verdict) is unchanged."""
        from athenaeum.merge import MergedWikiEntry, render_source_footnotes

        entry = MergedWikiEntry(
            topic_slug="t",
            cluster_id="c-1",
            cluster_centroid_score=1.0,
            contradictions_detected=False,
            sources=[
                {
                    "session": "abc123",
                    "turn": 4,
                    "source_type": "user-stated",
                    "source_ref": "abc123#turn4",
                }
            ],
        )
        footnotes = render_source_footnotes(entry.sources)
        assert "**Claim:**" not in footnotes
        assert "**Verdict:**" not in footnotes
        assert "[^src-1]:" in footnotes


class TestAutoMemoryFileSourceFields:
    """``AutoMemoryFile`` threads source_type / source_ref from frontmatter."""

    def test_defaults_to_inferred_when_absent(
        self, auto_memory_root: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        files = discover_auto_memory_files(
            open_test_store(auto_memory_root),
            reader=content_reader,
        )
        by_name = {f.path.name: f for f in files}
        # Files without explicit citation provenance default to inferred.
        assert by_name["user_tristan_profile.md"].source_type == "inferred"

    def test_parses_explicit_source_fields(
        self, tmp_path: Path, content_reader, open_test_store,
    ) -> None:
        from athenaeum.librarian import discover_auto_memory_files

        knowledge_root = tmp_path / "knowledge"
        scope = knowledge_root / "raw" / "auto-memory" / "some-scope"
        scope.mkdir(parents=True)
        (knowledge_root / "athenaeum.yaml").write_text(
            "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
            encoding="utf-8",
        )
        (scope / "user_addr.md").write_text(
            "---\n"
            "name: Address\n"
            "type: user\n"
            "source_type: user-stated\n"
            "source_ref: sess9#turn3\n"
            "---\nHome address.\n",
            encoding="utf-8",
        )
        files = discover_auto_memory_files(open_test_store(knowledge_root), reader=content_reader)
        assert len(files) == 1
        assert files[0].source_type == "user-stated"
        assert files[0].source_ref == "sess9#turn3"


# ---------------------------------------------------------------------------
# Issue athenaeum#261: move-then-retire lifecycle (slice B of athenaeum#259)
# ---------------------------------------------------------------------------


import json  # noqa: E402
import subprocess  # noqa: E402


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )


def _git_init(root: Path) -> None:
    """Initialize a git repo with an identity and an initial commit of everything."""
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Retire Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial: seed raw intake")


def _write_am(
    scope_dir: Path,
    filename: str,
    *,
    name: str,
    session: str,
    turn: int,
    body: str,
    extra_fm: str = "",
) -> Path:
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / filename
    path.write_text(
        "---\n"
        f"name: {name}\n"
        "type: feedback\n"
        f"originSessionId: {session}\n"
        f"originTurn: {turn}\n"
        "sources:\n"
        f"  - session: {session}\n"
        f"    turn: {turn}\n"
        f"{extra_fm}"
        "---\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return path


def _write_config(knowledge_root: Path) -> None:
    (knowledge_root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )


def _write_clusters(knowledge_root: Path, rows: list[dict]) -> None:
    out = knowledge_root / "raw" / "_librarian-clusters.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
def retire_root(tmp_path: Path) -> Path:
    """A git-initialized knowledge root with one non-contradictory cluster.

    A single ``berlin`` memory in one scope, clustered as a singleton. With no
    Anthropic client the C4 detector returns ``detected=False`` so the cluster
    is eligible for move-then-retire.
    """
    knowledge_root = tmp_path / "knowledge"
    scope = knowledge_root / "raw" / "auto-memory" / "-Users-tristankromer-Code-home"
    _write_am(
        scope,
        "user_tristan_berlin_address.md",
        name="Tristan Berlin address",
        session="sess-berlin",
        turn=3,
        body="Tristan lives in Berlin, Germany.",
    )
    _write_clusters(
        knowledge_root,
        [
            {
                "cluster_id": "home-0001",
                "member_paths": [
                    "-Users-tristankromer-Code-home/user_tristan_berlin_address.md"
                ],
                "centroid_score": 1.0,
                "rationale": "singleton",
            }
        ],
    )
    _write_config(knowledge_root)
    (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
    _git_init(knowledge_root)
    return knowledge_root


def _raw_file(knowledge_root: Path) -> Path:
    return (
        knowledge_root
        / "raw"
        / "auto-memory"
        / "-Users-tristankromer-Code-home"
        / "user_tristan_berlin_address.md"
    )


class TestRetireNonContradictory:
    def test_noncontradictory_raw_is_moved_and_git_removed(
        self, retire_root: Path
    ) -> None:
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.models import parse_frontmatter
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        raw = _raw_file(retire_root)
        # The raw file is git-removed from the working tree...
        assert not raw.exists()
        assert report.committed is True
        assert len(report.moved) == 1

        # ...but recoverable from git history.
        log = _git(retire_root, "log", "--diff-filter=D", "--name-only", "--format=")
        assert "user_tristan_berlin_address.md" in log.stdout

        # The fact + an origin-traced footnote now live in the wiki entry.
        wiki = retire_root / "wiki"
        entry_file = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md"))
        text = entry_file.read_text(encoding="utf-8")
        assert "Berlin" in text
        assert "[^src-1]:" in text
        assert "**Source:**" in text
        meta, _ = parse_frontmatter(text)
        assert meta["retired"] is True
        # The ultimate-source invariant: never cite the raw filename.
        assert "raw/auto-memory" not in text

    def test_moved_fact_footnote_carries_granular_claim(
        self, retire_root: Path
    ) -> None:
        """Issue athenaeum#262: the moved fact's footnote keeps the atomic claim text.

        After retire-on-move the raw atom is gone, so the wiki footnote must
        carry the granular claim as the diff target for future intake.
        """
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.models import parse_frontmatter
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        run_retire_pass(entries, facade_for(retire_root))

        entry_file = next((retire_root / "wiki").glob(f"{AUTO_WIKI_PREFIX}*.md"))
        text = entry_file.read_text(encoding="utf-8")
        # Rendered footnote carries the claim...
        assert "**Claim:**" in text
        assert "Tristan lives in Berlin, Germany." in text
        # ...and it round-trips through the frontmatter source dict too.
        meta, _ = parse_frontmatter(text)
        assert meta["sources"][0]["claim"] == "Tristan lives in Berlin, Germany."

    def test_resolved_verdict_lands_in_written_wiki_file(
        self, retire_root: Path
    ) -> None:
        """Issue athenaeum#262 / Quine #3b: a settled verdict reaches the wiki on disk.

        Drives a REAL cleared ``ContradictionResult`` (the merge confirmation
        pass labels an over-fire ``confirmation-pass-cleared``) through
        ``run_retire_pass`` and asserts the resolver verdict TEXT lands in the
        written wiki file — not just the hand-built source-dict render path.
        """
        from athenaeum.contradictions import ContradictionResult
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.models import parse_frontmatter
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        # Simulate the merge confirmation pass clearing a detector over-fire:
        # detected=False (move-eligible) with the settled-verdict rationale.
        entries[0].contradiction = ContradictionResult(
            detected=False, rationale="confirmation-pass-cleared"
        )

        report = run_retire_pass(entries, facade_for(retire_root))
        assert len(report.moved) == 1

        entry_file = next((retire_root / "wiki").glob(f"{AUTO_WIKI_PREFIX}*.md"))
        text = entry_file.read_text(encoding="utf-8")
        # The resolver verdict (not the internal rationale label) is on disk.
        assert "**Verdict:** not_a_conflict" in text
        meta, _ = parse_frontmatter(text)
        assert meta["sources"][0]["verdict"] == "not_a_conflict"

    def test_wiki_update_and_deletion_land_in_one_commit(
        self, retire_root: Path
    ) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        run_retire_pass(entries, facade_for(retire_root))

        # The HEAD commit (commit B) must contain BOTH the wiki write and the
        # raw deletion together.
        show = _git(retire_root, "show", "--stat", "--format=", "HEAD")
        assert "wiki/auto-" in show.stdout
        assert "user_tristan_berlin_address.md" in show.stdout
        status = _git(retire_root, "status", "--porcelain")
        assert status.stdout.strip() == ""

    def test_second_run_is_a_noop(self, retire_root: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        run_retire_pass(entries, facade_for(retire_root))
        head_after_first = _git(retire_root, "rev-parse", "HEAD").stdout.strip()

        # Re-merge: the member is gone, so no entry resolves; retire is a no-op.
        entries2 = merge_clusters_to_wiki(facade_for(retire_root))
        report2 = run_retire_pass(entries2, facade_for(retire_root))
        head_after_second = _git(retire_root, "rev-parse", "HEAD").stdout.strip()

        assert report2.moved == []
        assert report2.committed is False
        assert head_after_first == head_after_second

    def test_recall_over_retired_tree_still_surfaces_fact(
        self, retire_root: Path
    ) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass
        from athenaeum.search import FTS5Backend

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        run_retire_pass(entries, facade_for(retire_root))

        wiki_root = retire_root / "wiki"
        indexed_roots = [retire_root / "raw" / "auto-memory"]
        # Outside the knowledge root: merging opened a store there, and a machine-local
        # kind may not live inside a store location (athenaeum#3486).
        cache_dir = retire_root.with_name(retire_root.name + "-cache")
        backend = FTS5Backend()
        backend.build_index(facade_for(wiki_root.parent), cache_dir, indexed_roots=indexed_roots)

        hits = backend.query("berlin", cache_dir, n=5)
        filenames = {h[0] for h in hits}
        # The fact still surfaces — via the compiled wiki entry, not the
        # (now-retired) raw intake file.
        assert any(f.startswith("auto-") for f in filenames)
        assert not any("auto-memory/" in f for f in filenames)


def _scope_dir(knowledge_root: Path) -> Path:
    return knowledge_root / "raw" / "auto-memory" / "-Users-tristankromer-Code-home"


def _seed_index(knowledge_root: Path, body: str) -> Path:
    """Write + commit a scope MEMORY.md so retire rewrites a TRACKED file."""
    index = _scope_dir(knowledge_root) / "MEMORY.md"
    index.write_text(body, encoding="utf-8")
    _git(knowledge_root, "add", "--", "raw/auto-memory/-Users-tristankromer-Code-home/MEMORY.md")
    _git(knowledge_root, "commit", "-m", "seed: scope MEMORY.md index")
    return index


class TestRetireIndexSweep:
    """Issue athenaeum#388: retiring a member drops its sibling MEMORY.md pointer."""

    def test_retired_member_pointer_is_dropped(self, retire_root: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        index = _seed_index(
            retire_root,
            "# Memory Index\n"
            "- [Berlin](user_tristan_berlin_address.md) — lives in Berlin\n"
            "- [Keeper](user_keeper.md) — unrelated, kept\n",
        )
        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        text = index.read_text(encoding="utf-8")
        # The retired member's pointer is gone...
        assert "user_tristan_berlin_address.md" not in text
        # ...but the heading and the unrelated pointer are preserved verbatim.
        assert "# Memory Index" in text
        assert "- [Keeper](user_keeper.md) — unrelated, kept\n" in text
        assert report.index_pruned == [
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md"
        ]

    def test_index_rewrite_lands_in_the_same_commit(self, retire_root: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        _seed_index(
            retire_root,
            "- [Berlin](user_tristan_berlin_address.md) — hook\n",
        )
        entries = merge_clusters_to_wiki(facade_for(retire_root))
        run_retire_pass(entries, facade_for(retire_root))

        # Commit B (HEAD) contains the wiki write, the raw deletion AND the
        # index rewrite together — index and deletion are atomic.
        show = _git(retire_root, "show", "--stat", "--format=", "HEAD")
        assert "MEMORY.md" in show.stdout
        assert "user_tristan_berlin_address.md" in show.stdout
        assert "wiki/auto-" in show.stdout
        assert _git(retire_root, "status", "--porcelain").stdout.strip() == ""

    def test_preexisting_dangling_pointer_is_left_for_backfill(
        self, retire_root: Path
    ) -> None:
        """Conservative: retire only sweeps pointers to members IT retired.

        A pointer already orphaned by an earlier run is NOT swept by the
        nightly pass — left alone so the retire commit stays scoped to its
        own deletions (a harmless stale line otherwise, per athenaeum#2466
        removing the standalone one-shot backfill this used to defer to).
        """
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        index = _seed_index(
            retire_root,
            "- [Berlin](user_tristan_berlin_address.md) — hook\n"
            "- [Old](reference_already_gone.md) — pre-existing dangling\n",
        )
        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        text = index.read_text(encoding="utf-8")
        assert "user_tristan_berlin_address.md" not in text  # this run's member
        assert "reference_already_gone.md" in text  # untouched pre-existing
        assert "reference_already_gone.md" not in "\n".join(report.index_pruned)

    def test_dry_run_reports_but_does_not_write_index(self, retire_root: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        index = _seed_index(
            retire_root,
            "- [Berlin](user_tristan_berlin_address.md) — hook\n",
        )
        before = index.read_text(encoding="utf-8")
        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root), dry_run=True)

        # Reported as a would-prune, but the file on disk is untouched.
        assert report.index_pruned == [
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md"
        ]
        assert index.read_text(encoding="utf-8") == before

    def test_missing_index_does_not_break_retire(self, retire_root: Path) -> None:
        # No MEMORY.md in the scope: retire still moves + git rms as before.
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))
        assert report.committed is True
        assert len(report.moved) == 1
        assert report.index_pruned == []


class TestRetireContradictory:
    def test_contradictory_raw_is_held_not_deleted(self, tmp_path: Path) -> None:
        """A 2-member cluster with no ledgered comparator verdict is held.

        Issue athenaeum#1256 retired the C4 contradiction detector --
        ``merge_clusters_to_wiki`` no longer takes a ``client`` and never
        populates ``contradictions_detected``/``contradiction`` -- so this
        test can no longer simulate "the detector found a conflict" and
        instead exercises the mechanism that replaced it: per the operator
        decision in ``measurements/c4-retirement-preconditions-2026-09-15.md``,
        ANY multi-member cluster with no ledgered comparator verdict for a
        pair holds unconditionally (see
        ``athenaeum.retire._move_eligibility``, pinned in isolation by
        ``tests/test_retire_ledger_eligibility.py``). This file's own job is
        the end-to-end claim that matters operationally either way: a held
        cluster's raw members are NEVER deleted and the pass never commits.
        """
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        knowledge_root = tmp_path / "knowledge"
        scope = knowledge_root / "raw" / "auto-memory" / "-Users-tristankromer-Code"
        a = _write_am(
            scope,
            "feedback_commit_v1.md",
            name="Commit directly",
            session="s-111",
            turn=1,
            body="Commit prior-session debris directly to develop.",
        )
        b = _write_am(
            scope,
            "feedback_commit_v2.md",
            name="Park on WIP",
            session="s-222",
            turn=2,
            body="Park prior-session debris on a WIP branch; do not commit.",
        )
        _write_clusters(
            knowledge_root,
            [
                {
                    "cluster_id": "code-0001",
                    "member_paths": [
                        "-Users-tristankromer-Code/feedback_commit_v1.md",
                        "-Users-tristankromer-Code/feedback_commit_v2.md",
                    ],
                    "centroid_score": 0.62,
                    "rationale": "opposing guidance",
                }
            ],
        )
        _write_config(knowledge_root)
        (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
        _git_init(knowledge_root)

        entries = merge_clusters_to_wiki(facade_for(knowledge_root))
        assert entries[0].contradictions_detected is False

        report = run_retire_pass(entries, facade_for(knowledge_root))
        # No comparator verdict is ledgered for this pair — a delete must
        # never race an un-adjudicated cluster.
        assert a.exists()
        assert b.exists()
        assert report.moved == []
        assert len(report.held) == 2
        assert all(d.disposition == HOLD for d in report.dispositions)
        assert all(
            "no comparator verdict ledgered" in d.reason for d in report.dispositions
        )
        assert report.committed is False


class TestRetireDryRun:
    def test_dry_run_writes_nothing_but_reports_plan(self, retire_root: Path) -> None:
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.retire import MOVE, run_retire_pass

        # dry_run merge builds entries without writing wiki; retire dry_run
        # must likewise write nothing.
        entries = merge_clusters_to_wiki(facade_for(retire_root), dry_run=True)
        head_before = _git(retire_root, "rev-parse", "HEAD").stdout.strip()

        report = run_retire_pass(entries, facade_for(retire_root), dry_run=True)

        raw = _raw_file(retire_root)
        assert raw.exists()  # nothing removed
        wiki = retire_root / "wiki"
        assert list(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md")) == []  # nothing written
        head_after = _git(retire_root, "rev-parse", "HEAD").stdout.strip()
        assert head_before == head_after  # no commit

        # ...but the plan is reported with the intended disposition.
        assert report.dry_run is True
        assert report.committed is False
        assert len(report.dispositions) == 1
        assert report.dispositions[0].disposition == MOVE


class TestRetireOriginTracing:
    def test_footnote_upgrades_to_user_stated_when_transcript_confirms(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        knowledge_root = tmp_path / "knowledge"
        scope_name = "-Users-tristankromer-Code-home"
        scope = knowledge_root / "raw" / "auto-memory" / scope_name
        _write_am(
            scope,
            "user_tristan_berlin_address.md",
            name="Tristan Berlin address",
            session="sess-berlin",
            turn=3,
            body="Tristan lives in Berlin, Germany.",
        )
        _write_clusters(
            knowledge_root,
            [
                {
                    "cluster_id": "home-0001",
                    "member_paths": [f"{scope_name}/user_tristan_berlin_address.md"],
                    "centroid_score": 1.0,
                    "rationale": "singleton",
                }
            ],
        )
        _write_config(knowledge_root)
        (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
        _git_init(knowledge_root)

        # Synthetic transcript tree: the user authored the claim in the
        # originating session.
        projects_root = tmp_path / "projects"
        session_dir = projects_root / scope_name
        session_dir.mkdir(parents=True)
        (session_dir / "sess-berlin.jsonl").write_text(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": "Tristan lives in Berlin, Germany.",
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )

        entries = merge_clusters_to_wiki(facade_for(knowledge_root))
        # Issue athenaeum#1728: this test's synthetic transcript is deliberately
        # FRESH (it exists purely to be matched for citation-verification
        # text) — the live-session guard would otherwise hold the member on
        # that same freshness before origin tracing ever runs. Disable the
        # guard here; it is unrelated to what this test exercises.
        run_retire_pass(
            entries,
            facade_for(knowledge_root),
            projects_root=projects_root,
            live_session_guard=False,
        )

        wiki = knowledge_root / "wiki"
        entry_file = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md"))
        text = entry_file.read_text(encoding="utf-8")
        # The footnote is upgraded from the honest ``inferred`` default to the
        # verified ``user-stated`` with a session+turn ref.
        assert "user-stated" in text
        assert "sess-berlin#turn3" in text


def _assert_one_undo_copy(tmp_path: Path, expected: bytes) -> None:
    """The one undo entry holds *expected* (the shared undo area, athenaeum#3618).

    This module points the retire pass's cache directory at ``_no_such_cache_dir``."""
    entries = sorted((tmp_path / "_no_such_cache_dir" / "undo").glob("*.undo"))
    assert len(entries) == 1 and entries[0].read_bytes().endswith(expected)


class TestRetireNoGitUndo:
    def test_no_git_repo_still_retires_with_an_undo_copy(self, tmp_path: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        knowledge_root = tmp_path / "knowledge"
        scope = (
            knowledge_root / "raw" / "auto-memory" / "-Users-tristankromer-Code-home"
        )
        raw = _write_am(
            scope,
            "user_tristan_berlin_address.md",
            name="Tristan Berlin address",
            session="sess-berlin",
            turn=3,
            body="Tristan lives in Berlin, Germany.",
        )
        _write_clusters(
            knowledge_root,
            [
                {
                    "cluster_id": "home-0001",
                    "member_paths": [
                        "-Users-tristankromer-Code-home/user_tristan_berlin_address.md"
                    ],
                    "centroid_score": 1.0,
                    "rationale": "singleton",
                }
            ],
        )
        _write_config(knowledge_root)
        (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
        # NOTE: no _git_init — athenaeum#3618: the shared undo copy is the restore point.
        before = raw.read_bytes()

        entries = merge_clusters_to_wiki(facade_for(knowledge_root))
        report = run_retire_pass(entries, facade_for(knowledge_root))

        assert not raw.exists()
        assert len(report.moved) == 1
        assert report.committed is False  # no repository: nothing to commit
        _assert_one_undo_copy(tmp_path, before)

    def test_fake_declaring_no_recovery_capability_still_retires_with_an_undo_copy(
        self, retire_root: Path, tmp_path: Path
    ) -> None:
        """issue athenaeum#3618 (was the athenaeum#978 refusal): an injected store fake
        declaring neither ``versioned`` nor ``purgeable`` no longer makes the pass
        refuse. The raw file is copied to the shared undo area and then retired, and
        no git commit is made for a store that declares no history."""
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass
        from tests.store_fakes import NoRecoveryStore

        raw = _raw_file(retire_root)
        before = raw.read_bytes()
        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root), store=NoRecoveryStore())

        assert not raw.exists()
        assert len(report.moved) == 1
        assert report.committed is False
        _assert_one_undo_copy(tmp_path, before)


class TestRetireIntegrationViaRun:
    def test_run_merge_only_retires_by_default(self, retire_root: Path) -> None:
        from athenaeum.librarian import run
        from athenaeum.merge import AUTO_WIKI_PREFIX
        from athenaeum.models import parse_frontmatter

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
        )
        assert rc == 0
        # Default-on: a normal merge run retires the non-contradictory raw.
        assert not _raw_file(retire_root).exists()
        wiki = retire_root / "wiki"
        entry_file = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md"))
        meta, _ = parse_frontmatter(entry_file.read_text(encoding="utf-8"))
        assert meta["retired"] is True

    def test_run_default_full_pipeline_retires_by_default(
        self, retire_root: Path, mock_anthropic
    ) -> None:
        # Issue athenaeum#1728 Quine follow-up: the merge_only=True tests above
        # exercise only ONE of the two `_run_retire(...)` call sites in
        # librarian.py (the merge_only-specific one) -- the DEFAULT full
        # pipeline (merge_only=False, cluster_only=False) calls a SEPARATE
        # one (librarian.py ~8753). Threading `live_session_guard=None`
        # correctly there is untested by every other test in this class.
        # No client is passed (offline): the fixture's single-member cluster
        # gets rationale "singleton" from C4 (no LLM call needed for a
        # cluster with nothing to compare), so it stays move-eligible even
        # offline, exactly like the merge_only path above.
        from athenaeum.librarian import run
        from athenaeum.merge import AUTO_WIKI_PREFIX
        from athenaeum.models import parse_frontmatter

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
        )
        assert rc == 0
        assert not _raw_file(retire_root).exists()
        wiki = retire_root / "wiki"
        entry_file = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md"))
        meta, _ = parse_frontmatter(entry_file.read_text(encoding="utf-8"))
        assert meta["retired"] is True

    def test_run_default_full_pipeline_no_live_session_guard_flag_moves_despite_live_transcript(
        self, retire_root: Path, mock_anthropic
    ) -> None:
        # Same non-merge_only call site, proving `live_session_guard=False`
        # reaches IT too (not just the merge_only-specific call site the
        # earlier `test_run_level_no_live_session_guard_flag_moves_despite_live_transcript`
        # covers).
        from athenaeum.librarian import run

        projects_root = retire_root.parent / "projects"
        scope_dir = projects_root / "-Users-tristankromer-Code-home"
        scope_dir.mkdir(parents=True)
        (scope_dir / "sess-live.jsonl").write_text("{}", encoding="utf-8")

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            projects_root=projects_root,
            live_session_guard=False,
        )
        assert rc == 0
        assert not _raw_file(retire_root).exists()

    def test_no_retire_flag_skips_retire(self, retire_root: Path) -> None:
        # Issue athenaeum#259 opt-out: run(retire=False) skips the retire pass entirely
        # — the raw is neither moved nor git-removed.
        from athenaeum.librarian import run
        from athenaeum.merge import AUTO_WIKI_PREFIX
        from athenaeum.models import parse_frontmatter

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
            retire=False,
        )
        assert rc == 0
        # Raw stays in the intake queue (no move, no git rm).
        assert _raw_file(retire_root).exists()
        # The merge still wrote the wiki entry, but it carries no retired marker.
        wiki = retire_root / "wiki"
        entry_file = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md"))
        meta, _ = parse_frontmatter(entry_file.read_text(encoding="utf-8"))
        assert meta.get("retired") is not True

    def test_yaml_retire_false_skips_retire(self, retire_root: Path) -> None:
        # Issue athenaeum#259 opt-out via yaml: librarian.retire: false disables the
        # pass even though run() is called with retire=None (default resolve).
        from athenaeum.librarian import run

        (retire_root / "athenaeum.yaml").write_text(
            "recall:\n"
            "  extra_intake_roots:\n"
            "    - raw/auto-memory\n"
            "librarian:\n"
            "  retire: false\n",
            encoding="utf-8",
        )

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
        )
        assert rc == 0
        # No move, no git rm — the toggle held.
        assert _raw_file(retire_root).exists()

    def test_run_level_live_session_guard_holds_by_default(
        self, retire_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Issue athenaeum#1728: a live transcript under the injected projects_root
        # holds the raw file at the full run() level (not just the
        # run_retire_pass() unit level) -- proving the flag actually reaches
        # the retire pass through run()'s own plumbing.
        from athenaeum.librarian import run

        projects_root = retire_root.parent / "projects"
        scope_dir = projects_root / "-Users-tristankromer-Code-home"
        scope_dir.mkdir(parents=True)
        (scope_dir / "sess-live.jsonl").write_text("{}", encoding="utf-8")

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
            projects_root=projects_root,
        )
        assert rc == 0
        # Held by the live-session guard -- neither moved nor git-removed.
        assert _raw_file(retire_root).exists()

    def test_run_level_no_live_session_guard_flag_moves_despite_live_transcript(
        self, retire_root: Path
    ) -> None:
        # The CLI --no-live-session-guard override, threaded as
        # run(live_session_guard=False), bypasses the guard entirely even
        # with the same live transcript that the previous test proved holds.
        from athenaeum.librarian import run

        projects_root = retire_root.parent / "projects"
        scope_dir = projects_root / "-Users-tristankromer-Code-home"
        scope_dir.mkdir(parents=True)
        (scope_dir / "sess-live.jsonl").write_text("{}", encoding="utf-8")

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
            projects_root=projects_root,
            live_session_guard=False,
        )
        assert rc == 0
        assert not _raw_file(retire_root).exists()

    def test_run_level_yaml_live_session_guard_false_moves_despite_live_transcript(
        self, retire_root: Path
    ) -> None:
        # Same bypass, via librarian.yaml.live_session_guard: false instead
        # of the explicit run() kwarg -- proves the yaml resolution path
        # also reaches the retire pass through run()'s plumbing.
        from athenaeum.librarian import run

        (retire_root / "athenaeum.yaml").write_text(
            "recall:\n"
            "  extra_intake_roots:\n"
            "    - raw/auto-memory\n"
            "librarian:\n"
            "  live_session_guard: false\n",
            encoding="utf-8",
        )
        projects_root = retire_root.parent / "projects"
        scope_dir = projects_root / "-Users-tristankromer-Code-home"
        scope_dir.mkdir(parents=True)
        (scope_dir / "sess-live.jsonl").write_text("{}", encoding="utf-8")

        rc = run(
            raw_store=_store_over(retire_root),
            wiki_store=_store_over(retire_root),
            store=_store_over(retire_root),
            merge_only=True,
            projects_root=projects_root,
        )
        assert rc == 0
        assert not _raw_file(retire_root).exists()

    def test_run_level_held_live_session_count_rides_the_real_run_summary(
        self, retire_root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Issue athenaeum#1728 Quine follow-up: pin `held_live_session=N` through
        # the REAL run-summary render call (`RunContext.emit_run_summary` ->
        # `log.info("%s", _render_run_summary(...))`) rather than hand-
        # feeding `_render_run_summary` a synthetic profile tuple, which
        # would go on passing even if the retire phase stopped actually
        # populating that field.
        import logging

        from athenaeum.librarian import run

        projects_root = retire_root.parent / "projects"
        scope_dir = projects_root / "-Users-tristankromer-Code-home"
        scope_dir.mkdir(parents=True)
        (scope_dir / "sess-live.jsonl").write_text("{}", encoding="utf-8")

        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            rc = run(
                raw_store=_store_over(retire_root),
                wiki_store=_store_over(retire_root),
                store=_store_over(retire_root),
                merge_only=True,
                projects_root=projects_root,
            )
        assert rc == 0
        assert _raw_file(retire_root).exists()  # held, per the earlier test
        assert "held_live_session=1" in caplog.text


def _build_two_member_root(
    tmp_path: Path,
    *,
    body_a: str,
    body_b: str,
    scope_name: str = "-Users-tristankromer-Code",
) -> Path:
    """A git-initialized root with one 2-member cluster (for M1/S2/S4 tests)."""
    knowledge_root = tmp_path / "knowledge"
    scope = knowledge_root / "raw" / "auto-memory" / scope_name
    _write_am(
        scope,
        "feedback_a.md",
        name="Memory A",
        session="s-aaa",
        turn=1,
        body=body_a,
    )
    _write_am(
        scope,
        "feedback_b.md",
        name="Memory B",
        session="s-bbb",
        turn=2,
        body=body_b,
    )
    _write_clusters(
        knowledge_root,
        [
            {
                "cluster_id": "two-0001",
                "member_paths": [
                    f"{scope_name}/feedback_a.md",
                    f"{scope_name}/feedback_b.md",
                ],
                "centroid_score": 0.9,
                "rationale": "cohesive",
            }
        ],
    )
    _write_config(knowledge_root)
    (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
    _git_init(knowledge_root)
    return knowledge_root


def _seed_clean_verdict(store, knowledge_root: Path, member_a: Path, member_b: Path) -> None:
    """Ledger a clean (``duplicate``) comparator verdict for one member pair.

    Issue athenaeum#1256 retired the C4 contradiction detector along with
    ``merge_clusters_to_wiki``'s ``client``/detector knobs -- move-eligibility
    for a multi-member cluster is now decided by
    :func:`athenaeum.retire._move_eligibility` reading the comparator's
    verdict ledger instead (see ``tests/test_retire_ledger_eligibility.py``,
    which pins that function's six-way HOLD/eligible mapping in isolation).
    A cluster with no ledgered pair HOLDS unconditionally, so a test that
    needs to observe the surviving MOVE/footnote machinery for a
    multi-member cluster has to ledger a clean verdict for every pair first
    -- this is the same ``build_verdict_entry`` + ``append_verdict`` under an
    acquired ``RunLock`` idiom that file (and ``tests/test_verdicts.py``)
    uses, rather than hand-writing ledger JSONL.
    """
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import (
        Basis,
        append_verdict,
        build_verdict_entry,
        page_id_for_path,
    )

    wiki_root = knowledge_root / "wiki"
    id_a = page_id_for_path(member_a, root=wiki_root)
    id_b = page_id_for_path(member_b, root=wiki_root)
    entry = build_verdict_entry(
        id_a, id_b, "duplicate", basis=Basis(), decided_by="comparator"
    )
    # The verdict ledger is store content: seeded through the test's own store (athenaeum#3646).
    with RunLock(knowledge_root) as lock:
        append_verdict(store, entry, lock=lock)


class TestRetireDegradedDetection:
    """Quine M1: a degraded/un-adjudicated cluster must NOT retire.

    Issue athenaeum#1256: this used to drive ``merge_clusters_to_wiki``
    ``client=None`` to reach the C4 detector's own "llm-unavailable"
    degraded verdict, indistinguishable from a clean one at the bool
    level -- the exact hazard retire had to guard against. The detector
    (and ``client``/``contradiction`` population) is gone, but the same
    hazard survives in a more general form: a multi-member cluster with NO
    ledgered comparator verdict is *equally* un-adjudicated (never
    attempted, same as the old "no client" case) and must hold for the
    identical reason.
    """

    def test_offline_multimember_cluster_is_held_not_retired(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        root = _build_two_member_root(
            tmp_path,
            body_a="Deploy on Fridays is fine.",
            body_b="Never deploy on Fridays.",
        )
        # No comparator verdict is ledgered for this pair — un-adjudicated,
        # same as the retired detector's "llm-unavailable" degraded case.
        entries = merge_clusters_to_wiki(facade_for(root))
        assert entries[0].contradictions_detected is False

        report = run_retire_pass(entries, facade_for(root))

        scope = root / "raw" / "auto-memory" / "-Users-tristankromer-Code"
        # A degraded verdict is not trustworthy — both raw files stay on disk.
        assert (scope / "feedback_a.md").exists()
        assert (scope / "feedback_b.md").exists()
        assert report.moved == []
        assert report.committed is False
        assert len(report.held) == 2
        assert all(d.disposition == HOLD for d in report.dispositions)


class TestRetirePendingQueueCrosscheck:
    """Quine S1 / athenaeum#2455: only an UNRESOLVED pending entry holds a member.

    Issue athenaeum#2455 replaced ``retire.py``'s hand-rolled substring reader
    (``_open_pending_text`` / ``_member_in_pending``, which concatenated the
    WHOLE ``_pending_questions.md`` + ``_pending_merges.md`` text and
    substring-checked a member ref against it — so a member named anywhere,
    including inside a long-RESOLVED block, was held back forever) with the
    sanctioned parsers (AGENTS.md: ``parse_pending_merges()`` /
    ``parse_pending_questions()``), filtered to unresolved entries only.
    """

    def test_member_in_unresolved_pending_question_is_held(
        self, retire_root: Path
    ) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        # Simulate a prior-run open pending entry referencing this member —
        # a well-formed, UNCHECKED (unresolved) question block, matching the
        # real writer shape (`_HEADER_RE` + a `- [ ]` checkbox).
        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            '## [2026-01-01] Entity: "Berlin address" (from wiki/auto-home.md)\n'
            "- [ ] Is this still accurate?\n"
            "**Conflict type**: contradiction\n"
            "Members involved: "
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md\n",
            encoding="utf-8",
        )

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        # The member is still under open confirmation — do not retire it.
        assert _raw_file(retire_root).exists()
        assert report.moved == []
        assert report.committed is False
        assert any(
            d.disposition == HOLD and "pending" in d.reason for d in report.dispositions
        )

    def test_member_in_unresolved_pending_merge_is_held(
        self, retire_root: Path
    ) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.pending_merges import render_block
        from athenaeum.retire import HOLD, run_retire_pass

        member = _raw_file(retire_root)
        # Real writer shape for `_pending_merges.md`: `**Sources**:` lists
        # the ABSOLUTE source path, unlike the question sidecar's
        # `<scope>/<filename>` ref.
        block = render_block(
            merge_target_name="Berlin address merge",
            sources=[str(member)],
            rationale="duplicate intake",
            draft_merged_body="Tristan lives in Berlin, Germany.",
            confidence=0.9,
            created_at="2026-01-01",
        )
        merges = retire_root / "wiki" / "_pending_merges.md"
        merges.write_text("# Pending Merges\n\n" + block + "\n", encoding="utf-8")

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        assert member.exists()
        assert report.moved == []
        assert report.committed is False
        assert any(
            d.disposition == HOLD and "pending" in d.reason for d in report.dispositions
        )

    def test_member_named_only_in_resolved_blocks_is_not_held(
        self, retire_root: Path
    ) -> None:
        """A member named ONLY by resolved entries is no longer held.

        This is exactly the case the pre-athenaeum#2455 substring reader got
        wrong: it concatenated the whole sidecar (resolved blocks included)
        and substring-checked against that text, so a member named only in a
        long-resolved question AND a long-resolved merge proposal was held
        forever. Against that code this assertion fails (the member stays
        HELD, ``report.moved == []``); it passes once the retire decision is
        read from the sanctioned parsers filtered to unresolved entries only.
        """
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.pending_merges import render_block
        from athenaeum.retire import MOVE, run_retire_pass

        member = _raw_file(retire_root)

        # A resolved (checked) question block naming this member.
        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            '## [2025-01-01] Entity: "Old resolved question" '
            "(from wiki/auto-home.md)\n"
            "- [x] Is this still accurate?\n"
            "**Conflict type**: contradiction\n"
            "Members involved: "
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md\n"
            "**Answer**: yes, confirmed long ago.\n"
            "\n**Write-back**: none — nothing left to write\n",
            encoding="utf-8",
        )

        # A resolved (checked) merge proposal also naming this member.
        resolved_block = render_block(
            merge_target_name="Old resolved merge",
            sources=[str(member)],
            rationale="duplicate intake",
            draft_merged_body="Tristan lives in Berlin, Germany.",
            confidence=0.9,
            created_at="2025-01-01",
        ).replace("- [ ]", "- [x]", 1)
        merges = retire_root / "wiki" / "_pending_merges.md"
        merges.write_text(
            "# Pending Merges\n\n" + resolved_block + "\n", encoding="utf-8"
        )

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        assert not member.exists()
        assert len(report.moved) == 1
        assert report.committed is True
        assert any(d.disposition == MOVE for d in report.dispositions)
        wiki = retire_root / "wiki"
        assert next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md")).exists()

    def test_missing_sidecars_hold_nothing(self, retire_root: Path) -> None:
        """A missing (or unreadable) sidecar still contributes "nothing held"."""
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        # retire_root carries neither sidecar file — both sanctioned parsers
        # treat "missing" as `[]`, same as the old reader's "" default.
        assert not (retire_root / "wiki" / "_pending_questions.md").exists()
        assert not (retire_root / "wiki" / "_pending_merges.md").exists()

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        assert not _raw_file(retire_root).exists()
        assert len(report.moved) == 1
        assert report.committed is True


class TestRetireHeldWriteBackAndMalformedBlock:
    """athenaeum#2497: "in flight" also covers a held write-back and a malformed block.

    athenaeum#2455's ``pq.answered is False`` filter is correct for a genuinely
    resolved question, but it also drops two cases that are still in flight:
    an ANSWERED question whose write-back is HELD (athenaeum#1804), and a
    block that fails to parse at all. See :func:`athenaeum.retire._write_back_is_pending`
    and :func:`athenaeum.retire._unaccounted_sidecar_text`.
    """

    def test_member_in_held_write_back_question_is_held(
        self, retire_root: Path
    ) -> None:
        """(a) answered + write-back held -> held."""
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            '## [2026-01-01] Entity: "Berlin address" (from wiki/auto-home.md)\n'
            "- [x] Is this still accurate?\n"
            "**Conflict type**: contradiction\n"
            "Members involved: "
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md\n"
            "**Answer**: yes, confirmed.\n"
            "\n"
            "**Write-back**: held — no source ref resolved "
            "(-Users-tristankromer-Code-home/user_tristan_berlin_address.md) "
            'as of 2026-01-01T00:00:00Z; restore the source or change "held" '
            'to "waived" to archive without a write\n',
            encoding="utf-8",
        )

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        # The write-back this answer authorizes hasn't happened yet -- the
        # member it still needs must not be retired out from under it.
        assert _raw_file(retire_root).exists()
        assert report.moved == []
        assert report.committed is False
        assert any(
            d.disposition == HOLD and "pending" in d.reason for d in report.dispositions
        )

    def test_member_in_completed_write_back_question_is_not_held(
        self, retire_root: Path
    ) -> None:
        """(b) answered + write-back done (not "held") -> not held.

        Must not regress athenaeum#2455's behaviour: an answered question whose
        write-back is anything other than ``held`` (here, ``waived`` -- a
        human explicitly chose to archive without a write) is not in flight.
        """
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.retire import MOVE, run_retire_pass

        member = _raw_file(retire_root)
        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            '## [2026-01-01] Entity: "Berlin address" (from wiki/auto-home.md)\n'
            "- [x] Is this still accurate?\n"
            "**Conflict type**: contradiction\n"
            "Members involved: "
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md\n"
            "**Answer**: yes, confirmed.\n"
            "\n"
            "**Write-back**: waived — human waived the write-back; archiving "
            "without a write\n",
            encoding="utf-8",
        )

        entries = merge_clusters_to_wiki(facade_for(retire_root))
        report = run_retire_pass(entries, facade_for(retire_root))

        assert not member.exists()
        assert len(report.moved) == 1
        assert report.committed is True
        assert any(d.disposition == MOVE for d in report.dispositions)
        wiki = retire_root / "wiki"
        assert next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md")).exists()

    def test_member_named_by_an_unprocessed_answer_is_held_until_it_applies(
        self, retire_root: Path
    ) -> None:
        """Answered, not yet ingested: a retire pass keeps the member (athenaeum#4044)."""
        from athenaeum.answers import ingest_answers
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        member = _raw_file(retire_root)
        ref = f"{member.parent.name}/{member.name}"
        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            f'## [2026-01-01] Entity: "Berlin address" (from {ref})\n'
            "- [x] Is this still accurate?\n"
            "**Conflict type**: contradiction\n"
            f"Members involved: {ref}\n"
            "**Answer**: yes, confirmed.\n",
            encoding="utf-8",
        )
        entries = merge_clusters_to_wiki(facade_for(retire_root))

        report = run_retire_pass(entries, facade_for(retire_root))

        assert member.exists()
        assert [d.disposition for d in report.dispositions] == [HOLD]

        assert main(["ingest-answers", "--path", str(retire_root)]) == 0
        run_retire_pass(entries, facade_for(retire_root))

        assert not member.exists()

    def test_member_in_unparseable_question_block_is_held(
        self, retire_root: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """(c) a block that fails to parse, naming a member -> held, and logged.

        ``_HEADER_RE`` requires the canonical ``## [DATE] Entity: "..." (from
        ...)`` shape; this header has neither, so
        :func:`athenaeum.answers.parse_pending_questions` drops the whole
        block (logged, not raised) and returns ``[]`` for this file. The old
        pre-athenaeum#2455 substring reader still held any member named anywhere
        in the raw file, including here; the sanctioned-parser cutover must
        not silently unhold it.
        """
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import HOLD, run_retire_pass

        pending = retire_root / "wiki" / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            "## Malformed entry with no proper header at all\n"
            "- [ ] Something a human needs to look at\n"
            "**Conflict type**: contradiction\n"
            "Members involved: "
            "-Users-tristankromer-Code-home/user_tristan_berlin_address.md\n",
            encoding="utf-8",
        )

        with caplog.at_level("WARNING", logger="athenaeum.retire"):
            entries = merge_clusters_to_wiki(facade_for(retire_root))
            report = run_retire_pass(entries, facade_for(retire_root))

        assert _raw_file(retire_root).exists()
        assert report.moved == []
        assert report.committed is False
        assert any(
            d.disposition == HOLD and "pending" in d.reason for d in report.dispositions
        )
        # The malformed sidecar must be visible, not silently dropped.
        retire_warnings = [
            r for r in caplog.records if r.name == "athenaeum.retire"
        ]
        assert any(
            "_pending_questions.md" in r.getMessage()
            and "malformed" in r.getMessage().lower()
            for r in retire_warnings
        )


class TestRetireDroppedSection:
    """Quine S2: only git rm a member whose fact actually landed in the body."""

    def test_member_with_dropped_section_is_retained(self, tmp_path: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import MOVE, SKIP, run_retire_pass

        # Identical bodies: synthesize_body keeps member A's section and drops
        # member B's (all paragraphs already seen). B's raw must NOT be removed.
        root = _build_two_member_root(
            tmp_path,
            body_a="The exact same fact.",
            body_b="The exact same fact.",
        )
        # Issue athenaeum#1256: MOVE for a multi-member cluster now requires a
        # ledgered clean comparator verdict for every pair (the retired C4
        # detector's "clean" response used to do this) — see
        # ``_seed_clean_verdict``'s docstring.
        scope = root / "raw" / "auto-memory" / "-Users-tristankromer-Code"
        _seed_clean_verdict(
            facade_for(root), root, scope / "feedback_a.md", scope / "feedback_b.md"
        )
        entries = merge_clusters_to_wiki(facade_for(root))
        assert entries[0].contradictions_detected is False

        report = run_retire_pass(entries, facade_for(root))

        # A landed; B's section dropped → A retired, B retained.
        assert not (scope / "feedback_a.md").exists()
        assert (scope / "feedback_b.md").exists()
        assert len(report.moved) == 1
        assert report.committed is True
        assert any(
            d.disposition == SKIP and "feedback_b.md" in d.path
            for d in report.dispositions
        )
        assert any(
            d.disposition == MOVE and "feedback_a.md" in d.path
            for d in report.dispositions
        )


class TestRetireOutOfRootMember:
    """Quine S3, revised by athenaeum#3544: a member outside knowledge_root is retired
    only when it lives under a declared intake root, and then through that root's own
    location (operator ruling 2026-12-01: an absolute ``recall.extra_intake_roots``
    entry is declared like a linked folder, and retire may delete in a declared root).
    The other cases are in ``tests/storage/test_intake_roots_retire_extra.py``."""

    def test_member_under_an_absolute_extra_intake_root_is_retired(self, tmp_path: Path) -> None:
        from athenaeum.merge import merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        knowledge_root = tmp_path / "knowledge"
        external = tmp_path / "external-intake"
        scope = external / "ext-scope"
        _write_am(
            scope,
            "user_external_fact.md",
            name="External fact",
            session="s-ext",
            turn=1,
            body="A fact that lives outside the knowledge root.",
        )
        _write_clusters(
            knowledge_root,
            [
                {
                    "cluster_id": "ext-0001",
                    "member_paths": ["ext-scope/user_external_fact.md"],
                    "centroid_score": 1.0,
                    "rationale": "singleton",
                }
            ],
        )
        # Configure the external dir as an absolute extra intake root.
        (knowledge_root / "athenaeum.yaml").write_text(
            "recall:\n"
            "  extra_intake_roots:\n"
            "    - raw/auto-memory\n"
            f"    - {external}\n",
            encoding="utf-8",
        )
        (knowledge_root / "raw" / "auto-memory").mkdir(parents=True, exist_ok=True)
        (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
        _git_init(knowledge_root)

        entries = merge_clusters_to_wiki(facade_for(knowledge_root))
        report = run_retire_pass(entries, facade_for(knowledge_root))

        # The external root is declared, so the compiled member is deleted there.
        member = scope / "user_external_fact.md"
        assert not member.exists()
        assert scope.is_dir()  # the root's folder itself is left in place
        assert report.moved == [str(member)]
        assert [d.disposition for d in report.dispositions] == ["move"]


class TestRetireMultiMemberMove:
    """Quine S4: a multi-member non-contradictory cluster moves every member."""

    def test_all_members_moved_and_facts_retained(self, tmp_path: Path) -> None:
        from athenaeum.merge import AUTO_WIKI_PREFIX, merge_clusters_to_wiki
        from athenaeum.retire import run_retire_pass

        root = _build_two_member_root(
            tmp_path,
            body_a="Alpha distinctive fact.",
            body_b="Bravo distinctive fact.",
        )
        # Issue athenaeum#1256: MOVE for a multi-member cluster now requires a
        # ledgered clean comparator verdict for every pair — see
        # ``_seed_clean_verdict``'s docstring.
        scope = root / "raw" / "auto-memory" / "-Users-tristankromer-Code"
        _seed_clean_verdict(
            facade_for(root), root, scope / "feedback_a.md", scope / "feedback_b.md"
        )
        entries = merge_clusters_to_wiki(facade_for(root))
        report = run_retire_pass(entries, facade_for(root))

        assert not (scope / "feedback_a.md").exists()
        assert not (scope / "feedback_b.md").exists()
        assert len(report.moved) == 2
        assert report.committed is True

        wiki = root / "wiki"
        text = next(wiki.glob(f"{AUTO_WIKI_PREFIX}*.md")).read_text(encoding="utf-8")
        assert "Alpha distinctive fact." in text
        assert "Bravo distinctive fact." in text

    def test_no_resolvable_members_is_a_noop(self, retire_root: Path) -> None:
        from athenaeum.contradictions import ContradictionResult
        from athenaeum.merge import MergedWikiEntry
        from athenaeum.retire import run_retire_pass

        head_before = _git(retire_root, "rev-parse", "HEAD").stdout.strip()
        ghost = MergedWikiEntry(
            topic_slug="ghost",
            cluster_id="ghost-0001",
            cluster_centroid_score=1.0,
            contradictions_detected=False,
            member_paths=["nonexistent-scope/ghost.md"],
            contradiction=ContradictionResult(detected=False, rationale="singleton"),
        )
        report = run_retire_pass([ghost], facade_for(retire_root))

        assert report.moved == []
        assert report.committed is False
        head_after = _git(retire_root, "rev-parse", "HEAD").stdout.strip()
        assert head_before == head_after
