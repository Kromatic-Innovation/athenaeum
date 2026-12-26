# SPDX-License-Identifier: Apache-2.0
"""Tests for athenaeum.name_collisions and its librarian.run() wiring
(issue athenaeum#1170 AC2-AC6; AC1 lives in tests/test_create_name_gate_1173.py).

One class per AC, plus a scan/classify unit-level class covering the
detector's own logic in isolation:

- ``TestScanNameCollisions`` / ``TestCanonicalPageAndClassify`` — the
  deterministic detector itself: grouping, type-scoping, canonical
  tiebreak, and the unambiguous/ambiguous reduction.
- ``TestRunNameCollisionPhase`` — AC2: the phase exists, is invoked by
  ``run()``, records its own run_profile entry (with a collision count)
  independent of wiki-dedup, makes zero provider/LLM calls, and its entry
  lands in the run-summary ledger record.
- ``TestResolveNameCollisionsIdempotency`` — AC3: re-running over an
  unchanged corpus is a no-op the second time.
- ``TestResolveNameCollisionsReversibility`` — AC4: an auto-merge lands as
  discrete git commits and is recoverable via ``git show``/``git revert``.
- ``TestResolveNameCollisionsAmbiguousQueue`` — AC5: an ambiguous collision
  surfaces via ``decisions.list_pending_decisions`` and nothing merges.
- ``TestResolveNameCollisionsAliasSurvival`` — AC6: the absorbed name
  survives as an alias on the canonical page and still resolves via
  ``EntityIndex.lookup``.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from athenaeum.decisions import list_pending_decisions
from athenaeum.librarian import (
    _run_name_collision_phase,
    _run_qualified_name_phase,
    _run_wiki_dedup_phase,
)
from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
from athenaeum.name_collisions import (
    CollisionPage,
    NameCollision,
    canonical_page,
    classify_collision,
    resolve_name_collisions,
    scan_name_collisions,
)
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.run_summary_log import build_run_summary_ledger_record
from tests.conftest import init_git_repo
from tests.store_support import wiki_index
from tests.test_librarian_run_phases import _make_ctx


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _fail_page_reads(monkeypatch: pytest.MonkeyPatch, should_fail: Any) -> None:
    """Make a read of a page raise ``OSError`` when ``should_fail(path)`` is true.

    Fails both doors for the same file: ``Path.read_text`` and the storage directory
    view the name-collision scan now reads pages through.
    """
    from athenaeum.storage import wiki_dir

    original_read_text = Path.read_text

    def _flaky_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if should_fail(self):
            raise OSError("simulated read failure")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _flaky_read_text)

    def _flaky_door(real: Any) -> Any:
        def read(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
            if should_fail(Path(self._view.root) / name):
                raise OSError("simulated read failure")
            return real(self, name, *args, **kwargs)

        return read

    monkeypatch.setattr(wiki_dir._Pages, "read", _flaky_door(wiki_dir._Pages.read))
    monkeypatch.setattr(wiki_dir._Files, "read", _flaky_door(wiki_dir._Files.read))


def _write_page(
    wiki: Path,
    filename: str,
    *,
    uid: str = "",
    name: str,
    type_: str | None = None,
    aliases: list[str] | None = None,
    body: str = "Some content.\n",
) -> Path:
    """Write a minimal wiki page with frontmatter."""
    wiki.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if uid:
        lines.append(f"uid: {uid}")
    lines.append(f"name: {name}")
    if type_ is not None:
        lines.append(f"type: {type_}")
    if aliases:
        lines.append("aliases:")
        lines.extend(f"  - {a}" for a in aliases)
    lines.append("---")
    lines.append("")
    lines.append(body)
    path = wiki / filename
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _git_log_messages(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "log", "--format=%s"],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


def _undo_area_full(*_args: object, **_kwargs: object) -> str:
    raise OSError("the undo area is full")


# ---------------------------------------------------------------------------
# scan_name_collisions
# ---------------------------------------------------------------------------


class TestScanNameCollisions:
    def test_two_pages_same_name_same_type_is_a_collision(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company")
        collisions = scan_name_collisions(_wiki_store(wiki))
        assert len(collisions) == 1
        assert collisions[0].name == "Acme"
        assert collisions[0].type == "company"
        assert len(collisions[0].pages) == 2

    def test_a_reversibly_retired_page_is_not_a_collision_member(self, tmp_path: Path) -> None:
        # athenaeum#3560: ``status: retired`` is a tombstone kind.
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company")
        assert len(scan_name_collisions(_wiki_store(wiki))) == 1
        dup = wiki / "acme-dup.md"
        dup.write_text(dup.read_text().replace("uid: u2", "uid: u2\nstatus: retired"))
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_case_insensitive_grouping(self, tmp_path: Path) -> None:
        # athenaeum#2123: filenames differ by more than case (the scanner
        # groups on frontmatter `name:`, not filename) -- "acme.md"/"ACME.md"
        # collapse to one file on a case-insensitive filesystem (default
        # macOS APFS), silently losing the second page before the scan runs.
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        _write_page(wiki, "acme-alt.md", uid="u2", name="ACME", type_="company")
        collisions = scan_name_collisions(_wiki_store(wiki))
        assert len(collisions) == 1

    def test_same_name_different_type_is_not_a_collision(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "tristankromer-p.md", uid="u1", name="tristankromer", type_="project")
        _write_page(wiki, "tristankromer-h.md", uid="u2", name="tristankromer", type_="person")
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_single_page_is_not_a_collision(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_underscore_prefixed_sidecars_are_skipped(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        (wiki / "_pending_merges.md").write_text("# Pending Merges\n", encoding="utf-8")
        (wiki / "_pending_questions.md").write_text("# Pending Questions\n", encoding="utf-8")
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_unparseable_or_frontmatter_less_file_is_skipped_not_raised(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "plain.md").write_text("Just prose, no frontmatter at all.\n", encoding="utf-8")
        (wiki / "acme.md").write_text(
            "---\nname: Acme\n---\n", encoding="utf-8"
        )  # only one -- no collision, but must not raise on the sibling
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_page_with_no_name_key_is_skipped(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "no-name.md").write_text("---\ntype: company\n---\nbody\n", encoding="utf-8")
        (wiki / "acme.md").write_text("---\nname: Acme\n---\nbody\n", encoding="utf-8")
        assert scan_name_collisions(_wiki_store(wiki)) == []

    def test_untyped_pages_group_under_none(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme")
        collisions = scan_name_collisions(_wiki_store(wiki))
        assert len(collisions) == 1
        assert collisions[0].type is None

    def test_deterministic_ordering(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "zeta-2.md", uid="u1", name="Zeta", type_="concept")
        _write_page(wiki, "zeta-1.md", uid="u2", name="Zeta", type_="concept")
        _write_page(wiki, "alpha-2.md", uid="u3", name="Alpha", type_="concept")
        _write_page(wiki, "alpha-1.md", uid="u4", name="Alpha", type_="concept")
        collisions = scan_name_collisions(_wiki_store(wiki))
        assert [c.name for c in collisions] == ["Alpha", "Zeta"]
        assert [str(p.path) for p in collisions[0].pages] == sorted(
            str(p.path) for p in collisions[0].pages
        )


# ---------------------------------------------------------------------------
# canonical_page / classify_collision
# ---------------------------------------------------------------------------


class TestCanonicalPageAndClassify:
    def test_canonical_is_longest_body(self, tmp_path: Path) -> None:
        pages = (
            CollisionPage(Path("b.md"), "u2", "Acme", "company", "short"),
            CollisionPage(Path("a.md"), "u1", "Acme", "company", "a much longer body here"),
        )
        collision = NameCollision("Acme", "company", pages)
        assert canonical_page(collision).path == Path("a.md")

    def test_canonical_tiebreak_is_smallest_path(self, tmp_path: Path) -> None:
        pages = (
            CollisionPage(Path("b.md"), "u2", "Acme", "company", "same length!"),
            CollisionPage(Path("a.md"), "u1", "Acme", "company", "same length!"),
        )
        collision = NameCollision("Acme", "company", pages)
        assert canonical_page(collision).path == Path("a.md")

    def test_unambiguous_when_other_page_is_empty(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Real content.")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert classify_collision(collision) == "unambiguous"

    def test_unambiguous_when_other_body_is_substring_of_canonical(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company founded in 1990.",
        )
        _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company",
            body="Acme is a widget company",
        )
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert classify_collision(collision) == "unambiguous"

    def test_ambiguous_when_two_pages_have_distinct_content(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Content A.")
        _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="Content B."
        )
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert classify_collision(collision) == "ambiguous"

    def test_ambiguous_when_type_is_none(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", body="")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", body="")
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert collision.type is None
        assert classify_collision(collision) == "ambiguous"

    def test_ambiguous_when_other_has_frontmatter_key_canonical_lacks(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Real content.")
        wiki.mkdir(parents=True, exist_ok=True)
        (wiki / "acme-dup.md").write_text(
            "---\nuid: u2\nname: Acme\ntype: company\naccess: confidential\n---\n\n",
            encoding="utf-8",
        )
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert classify_collision(collision) == "ambiguous"

    def test_ignored_identity_keys_do_not_trigger_ambiguous(self, tmp_path: Path) -> None:
        """uid/name/created/updated/source/aliases differ BY CONSTRUCTION
        between any two pages and must never, alone, force ambiguous."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True, exist_ok=True)
        (wiki / "acme.md").write_text(
            "---\nuid: u1\nname: Acme\ntype: company\ncreated: 2026-01-01\n---\n\nReal content.",
            encoding="utf-8",
        )
        (wiki / "acme-dup.md").write_text(
            "---\nuid: u2\nname: Acme\ntype: company\ncreated: 2026-02-02\n"
            "aliases:\n  - AcmeCo\n---\n\n",
            encoding="utf-8",
        )
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        assert classify_collision(collision) == "unambiguous"


# ---------------------------------------------------------------------------
# Fail-safe frontmatter re-read (issue athenaeum#1170 code review, addendum):
# a page whose frontmatter cannot be RE-READ during classification must
# never be treated as "genuinely has no frontmatter" (which would let it
# slip through as unambiguous and get folded away / git rm'd unread).
# ---------------------------------------------------------------------------


class TestFrontmatterReadFailureIsFailSafe:
    def test_unreadable_non_canonical_page_is_ambiguous_and_survives_automerge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The window is narrow -- CollisionPage.body came from a
        successful read during the scan -- so this simulates a read that
        succeeds ONCE (the scan) and fails on the RE-read
        (classify_collision's _page_frontmatter(other)). Pre-fix, this
        page's other_meta degraded to {}, its loop over other_meta.items()
        never ran, and (with an empty body) the collision was classified
        unambiguous -- so with auto_merge=True this page would be folded
        away and git rm'd WITHOUT its content ever being compared."""
        wiki = tmp_path / "wiki"
        canonical_path = _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        dup_path = _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body=""
        )
        init_git_repo(wiki)

        call_counts: dict[Path, int] = {}

        def _fail_after_first(path: Path) -> bool:
            if path == dup_path:
                call_counts[path] = call_counts.get(path, 0) + 1
                return call_counts[path] > 1
            return False

        _fail_page_reads(monkeypatch, _fail_after_first)

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)

        assert result["collisions"] == 1
        assert result["ambiguous"] == 1
        assert result["merged"] == 0
        # Neither page was touched -- specifically, the page whose
        # frontmatter could not be re-read is still on disk, not folded
        # away sight-unseen.
        assert canonical_path.exists()
        assert dup_path.exists()

    def test_page_frontmatter_returns_none_on_read_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unit-level pin: the sentinel is None (distinguishable from a
        genuinely empty frontmatter dict), not {}."""
        from athenaeum.name_collisions import CollisionPage, _page_frontmatter

        path = tmp_path / "acme.md"
        path.write_text("---\nname: Acme\n---\nbody\n", encoding="utf-8")
        page = CollisionPage(path=path, uid="u1", name="Acme", type="company", body="body")

        _fail_page_reads(monkeypatch, lambda _path: True)
        assert _page_frontmatter(page) is None

    def test_unreadable_canonical_page_frontmatter_is_ambiguous(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The same fail-safe applies to the CANONICAL page's re-read, not
        just the non-canonical one."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        collision = scan_name_collisions(_wiki_store(wiki))[0]
        canonical = canonical_page(collision)
        assert canonical.path.name == "acme.md"

        _fail_page_reads(monkeypatch, lambda path: path == canonical.path)
        assert classify_collision(collision) == "ambiguous"


# ---------------------------------------------------------------------------
# AC2 — the phase, wired into run(), independent of wiki-dedup
# ---------------------------------------------------------------------------


class TestRunNameCollisionPhase:
    def test_phase_records_collision_count(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Real content."
        )
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        _run_name_collision_phase(ctx)
        assert len(ctx.run_profile) == 1
        name, _secs, fields = ctx.run_profile[0]
        assert name == "name-collisions"
        assert fields["reason"] == "completed"
        assert fields["collisions"] == 1
        assert fields["unambiguous"] == 1

    def test_skips_when_wiki_root_missing(self, tmp_path: Path) -> None:
        ctx = _make_ctx(tmp_path)  # wiki_root does not exist on disk
        _run_name_collision_phase(ctx)
        assert ctx.run_profile == []

    def test_removed_config_key_no_longer_disables_the_scan(self, tmp_path: Path) -> None:
        """athenaeum#2461: the ``name_collision_scan`` off switch is removed.

        A stale config that still sets ``librarian.name_collision_scan:
        false`` must have no effect — the scan always runs now.
        """
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Real content."
        )
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        ctx.config = {"librarian": {"name_collision_scan": False}}
        _run_name_collision_phase(ctx)
        assert ctx.run_profile[0][2]["reason"] == "completed"
        assert ctx.run_profile[0][2]["collisions"] == 1

    def test_failure_is_swallowed_and_still_profiled(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        with patch(
            "athenaeum.name_collisions.resolve_name_collisions",
            side_effect=RuntimeError("boom"),
        ):
            _run_name_collision_phase(ctx)
        assert len(ctx.run_profile) == 1
        assert ctx.run_profile[0][0] == "name-collisions"
        # issue athenaeum#1170 code review: a CRASHED phase must not read as
        # "completed" -- it must be distinguishable from a clean run that
        # found zero collisions, both in the run summary and the durable
        # run-summary ledger record.
        assert ctx.run_profile[0][2] == {"reason": "failed"}
        record = build_run_summary_ledger_record(ctx.run_profile)
        assert record["phases"]["name-collisions"]["reason"] == "failed"

    def test_metric_survives_a_wiki_dedup_failure_independence(self, tmp_path: Path) -> None:
        """AC2 independence: a wiki-dedup failure must never suppress this
        phase's already-recorded metric, and vice versa — the two are
        separate try/except/finally blocks, never folded together."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)

        _run_name_collision_phase(ctx)
        with patch(
            "athenaeum.wiki_dedupe.propose_wiki_page_merges",
            side_effect=RuntimeError("wiki-dedup boom"),
        ):
            _run_wiki_dedup_phase(ctx)

        names = [entry[0] for entry in ctx.run_profile]
        assert names == ["name-collisions", "wiki-dedup"]
        nc_fields = ctx.run_profile[0][2]
        assert nc_fields["collisions"] == 1
        assert nc_fields["reason"] == "completed"

    def test_scan_makes_zero_provider_or_llm_calls(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        with patch(
            "athenaeum.librarian.build_llm_client",
            side_effect=AssertionError("the deterministic scan must never build an LLM client"),
        ) as mock_build:
            _run_name_collision_phase(ctx)
        mock_build.assert_not_called()
        assert ctx.run_profile[0][2]["collisions"] == 1

    def test_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        _run_name_collision_phase(ctx)
        assert not (wiki / "_pending_merges.md").exists()
        page_names = sorted(p.name for p in wiki.glob("*.md"))
        assert page_names == ["acme-dup.md", "acme.md"]

    def test_entry_lands_in_run_summary_ledger_record(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="")
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        _run_name_collision_phase(ctx)
        record = build_run_summary_ledger_record(ctx.run_profile)
        assert "name-collisions" in record["phases"]
        assert record["phases"]["name-collisions"]["collisions"] == 1


class TestRunQualifiedNamePhaseRemovedSwitch:
    """athenaeum#2461: the ``qualified_name_scan`` off switch is removed."""

    def test_removed_config_key_no_longer_disables_the_scan(self, tmp_path: Path) -> None:
        """A stale config that still sets ``librarian.qualified_name_scan:
        false`` must have no effect — the scan always runs now."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "widget.md", uid="u1", name="Widget", type_="concept", body="A body.")
        _write_page(
            wiki,
            "widget-variant.md",
            uid="u2",
            name="Widget (Variant)",
            type_="concept",
            body="A variant body.",
        )
        ctx = _make_ctx(tmp_path, wiki_root=wiki, dry_run=True)
        ctx.config = {"librarian": {"qualified_name_scan": False}}
        _run_qualified_name_phase(ctx)
        assert ctx.run_profile[0][2]["reason"] == "completed"
        assert ctx.run_profile[0][2]["splits"] == 1


# ---------------------------------------------------------------------------
# Fold-target safety guard: a canonical page not filed at
# wiki_root/slugify(name).md (e.g. an entity-template uid-slug.md page)
# must never be silently auto-merged as a fresh "create-merged" write.
# ---------------------------------------------------------------------------


class TestEntityTemplateAutomergeIsTheRealisticCase:
    """The realistic corpus shape (issue athenaeum#1170 code review): EVERY
    tier-3-created page is filed as ``<uid>-<slug>.md``
    (:attr:`athenaeum.models.WikiEntity.filename`), never a bare
    ``<slug>.md`` — the issue's own worked examples (John Sechrest,
    Tristan Kromer) are all this shape. Auto-merge must actually fire for
    this case, not just the bare-slug convention pending_merges' fold
    machinery happened to be built for first."""

    def test_entity_template_canonical_automerges_no_third_page_minted(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "u1-acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        dup_path = _write_page(
            wiki, "u2-acme.md", uid="u2", name="Acme", type_="company", body=""
        )
        init_git_repo(wiki)

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)

        assert result["merged"] == 1
        assert result["ambiguous"] == 0
        # The fold landed INTO the existing entity-template canonical file --
        # the duplicate is TOMBSTONED, not deleted (issue athenaeum#716) -- and
        # no THIRD page was minted at the bare-slug path a pre-fix run would
        # have (mis)targeted.
        assert dup_path.exists()
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)
        assert tombstone_target(dup_meta) == "u1-acme"
        page_names = sorted(p.name for p in wiki.glob("*.md") if not p.name.startswith("_"))
        assert page_names == ["u1-acme.md", "u2-acme.md"]
        assert not (wiki / "acme.md").exists()

        meta, _ = parse_frontmatter((wiki / "u1-acme.md").read_text(encoding="utf-8"))
        assert meta["name"] == "Acme"  # human-readable name preserved on disk
        assert "u2-acme" in [str(a).lower() for a in meta.get("aliases") or []]


class TestFoldTargetSafetyGuard:
    def test_non_slug_filename_canonical_is_never_automerged(self, tmp_path: Path) -> None:
        """The residual case the stem-based fix does NOT cover: a canonical
        page whose FILENAME STEM is not already a valid slug (mixed case,
        a space) -- e.g. a hand-authored file that never went through the
        create path's filename convention. ``slugify(stem) != stem`` here,
        so the derived fold target still would not resolve to the
        canonical's own file. Auto-merge must be refused (forced ambiguous)
        rather than creating a spurious THIRD page at the slugified path."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "Weird Page.md", uid="u1", name="Weird", type_="company",
            body="Weird is a widget company.",
        )
        _write_page(wiki, "weird-dup.md", uid="u2", name="Weird", type_="company", body="")
        init_git_repo(wiki)

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)

        assert result["merged"] == 0
        assert result["ambiguous"] == 1
        # Neither original page was touched, and no THIRD page was created
        # at the slugified path the (inapplicable) fold target would use.
        assert (wiki / "Weird Page.md").exists()
        assert (wiki / "weird-dup.md").exists()
        assert not (wiki / "weird-page.md").exists()


# ---------------------------------------------------------------------------
# Silent-fallback hardening on the auto-merge path (issue athenaeum#1170 code
# review): both _find_open_merge_id's None return and resolve_merge's
# ok=False return were previously reachable with zero log output.
# ---------------------------------------------------------------------------


class TestAutoMergeFailureModesAreLogged:
    def test_unfindable_merge_block_is_logged_and_left_queued(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Forces _find_open_merge_id to return None (as if the block this
        iteration just wrote could not be re-found by value) and asserts
        the failure is logged, not silent -- the collision stays merged=0
        / queued, both pages untouched."""
        wiki = tmp_path / "wiki"
        page_a = _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        page_b = _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body=""
        )
        init_git_repo(wiki)

        with patch(
            "athenaeum.name_collisions._find_open_merge_id", return_value=None
        ), caplog.at_level(logging.WARNING):
            result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)

        assert result["unambiguous"] == 1
        assert result["merged"] == 0
        assert "name-collision-auto-merge-block-not-found" in caplog.text
        assert page_a.exists()
        assert page_b.exists()
        # The proposal WAS written -- it is simply left queued.
        merges_text = (wiki / "_pending_merges.md").read_text(encoding="utf-8")
        assert "Acme" in merges_text

    def test_resolve_merge_failure_is_logged_neither_page_touched(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A real (unmocked) resolve_merge failure: the undo area cannot be
        written, so the fold-into-existing approve fails closed with
        error_code=fold_undo_unwritable BEFORE any mutation (athenaeum#3790
        retired the old no_git_repo gate; the undo copy is the guard now).
        Asserts the failure is logged, merged is not incremented, and
        neither page is touched -- the integration boundary with the reused
        fold machinery, not just the happy path."""
        wiki = tmp_path / "wiki"
        page_a = _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        page_b = _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body=""
        )
        monkeypatch.setattr("athenaeum.storage.undo._put_entry", _undo_area_full)

        with caplog.at_level(logging.WARNING):
            result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)

        assert result["unambiguous"] == 1
        assert result["merged"] == 0
        assert "name-collision-auto-merge-failed" in caplog.text
        assert "fold_undo_unwritable" in caplog.text
        assert page_a.exists()
        assert page_b.exists()
        assert "Acme is a widget company." in page_a.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Issue athenaeum#2072 — a page that vanished (deleted/renamed, or
# folded/tombstoned by an earlier writer sharing the same run) between
# `scan_name_collisions`'s snapshot and this collision's own write-time turn
# must never get a merge proposal written naming it.
# ---------------------------------------------------------------------------


class TestResolveNameCollisionsSkipsVanishedPair:
    def test_collision_pages_still_live_detects_missing_file(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.name_collisions import _collision_pages_still_live

        wiki = tmp_path / "wiki"
        page_a = _write_page(wiki, "a.md", uid="u1", name="Ghost", type_="concept")
        collision = NameCollision(
            name="Ghost",
            type="concept",
            pages=(
                CollisionPage(path=page_a, uid="u1", name="Ghost", type="concept", body=""),
                CollisionPage(
                    path=wiki / "never-written.md",
                    uid="u2",
                    name="Ghost",
                    type="concept",
                    body="",
                ),
            ),
        )
        assert _collision_pages_still_live(collision) is False

    def test_collision_pages_still_live_true_for_an_already_tombstoned_page(
        self, tmp_path: Path
    ) -> None:
        """Deliberately NOT treated as vanished — the file still exists on
        disk (issue athenaeum#716 never deletes a folded page). This check
        only closes the "page deleted/renamed between scan and write" gap;
        catching an already-folded source is `classify_collision`'s/
        `scan_name_collisions`'s job, not this one (see this function's
        docstring for why re-reading frontmatter here is deliberately
        avoided)."""
        from athenaeum.name_collisions import _collision_pages_still_live

        wiki = tmp_path / "wiki"
        page_a = _write_page(wiki, "a.md", uid="u1", name="Ghost", type_="concept")
        page_b = wiki / "folded-away.md"
        page_b.write_text(
            "---\nname: Ghost\nuid: u2\ntype: concept\nstatus: folded\n"
            "folded_into: elsewhere\nembedded: false\n---\n\n",
            encoding="utf-8",
        )
        collision = NameCollision(
            name="Ghost",
            type="concept",
            pages=(
                CollisionPage(path=page_a, uid="u1", name="Ghost", type="concept", body=""),
                CollisionPage(path=page_b, uid="u2", name="Ghost", type="concept", body=""),
            ),
        )
        assert _collision_pages_still_live(collision) is True

    def test_collision_pages_still_live_true_when_both_present(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.name_collisions import _collision_pages_still_live

        wiki = tmp_path / "wiki"
        page_a = _write_page(wiki, "a.md", uid="u1", name="Ghost", type_="concept")
        page_b = _write_page(wiki, "b.md", uid="u2", name="Ghost", type_="concept")
        collision = NameCollision(
            name="Ghost",
            type="concept",
            pages=(
                CollisionPage(path=page_a, uid="u1", name="Ghost", type="concept", body=""),
                CollisionPage(path=page_b, uid="u2", name="Ghost", type="concept", body=""),
            ),
        )
        assert _collision_pages_still_live(collision) is True

    def test_resolve_name_collisions_never_writes_a_proposal_for_a_vanished_pair(
        self, tmp_path: Path
    ) -> None:
        """Simulates the scan-to-write race directly: `scan_name_collisions`
        returns a stale snapshot naming a page that no longer exists by the
        time the write loop reaches it (an earlier iteration's auto-merge,
        or any other writer sharing the run lock, folded it away first)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True, exist_ok=True)
        page_b = _write_page(wiki, "b.md", uid="u2", name="Ghost", type_="concept")
        stale_collision = NameCollision(
            name="Ghost",
            type="concept",
            pages=(
                CollisionPage(
                    path=wiki / "vanished.md",
                    uid="u1",
                    name="Ghost",
                    type="concept",
                    body="",
                ),
                CollisionPage(path=page_b, uid="u2", name="Ghost", type="concept", body=""),
            ),
        )

        with patch(
            "athenaeum.name_collisions.scan_name_collisions",
            return_value=[stale_collision],
        ):
            result = resolve_name_collisions(_wiki_store(wiki), auto_merge=False, dry_run=False)

        assert result["collisions"] == 1
        assert result["vanished"] == 1
        assert result["queued"] == 0
        assert not (wiki / "_pending_merges.md").exists()


# ---------------------------------------------------------------------------
# AC3 — idempotency
# ---------------------------------------------------------------------------


class TestResolveNameCollisionsIdempotency:
    def test_second_run_over_unchanged_corpus_is_a_no_op(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        # Ambiguous fixture (auto_merge=False path is exercised too) — two
        # distinct-content pages, so nothing auto-resolves; the interesting
        # question is whether the SECOND scan appends a duplicate proposal.
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Content A.")
        _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="Content B."
        )
        init_git_repo(wiki)

        first = resolve_name_collisions(_wiki_store(wiki), auto_merge=False, dry_run=False)
        assert first["collisions"] == 1
        merges_path = wiki / "_pending_merges.md"
        first_text = merges_path.read_text(encoding="utf-8")
        first_blocks = parse_pending_merges(merges_path)
        assert len(first_blocks) == 1

        second = resolve_name_collisions(_wiki_store(wiki), auto_merge=False, dry_run=False)
        assert second["collisions"] == 1
        second_text = merges_path.read_text(encoding="utf-8")
        second_blocks = parse_pending_merges(merges_path)

        assert first_text == second_text  # byte-identical: no duplicate block
        assert len(second_blocks) == 1

    def test_second_run_after_automerge_finds_no_collision(self, tmp_path: Path) -> None:
        """Issue athenaeum#716 cross-lane fix (originally reported by lane
        716-B, closed by lane 716-D): a successful ``fold-into-existing``
        auto-merge TOMBSTONES the non-canonical source in place rather than
        deleting it, so without this fix the two pages would still share
        ``(name, type)`` and :func:`scan_name_collisions` would re-detect
        them as a "collision" on every subsequent scan, forever (classified
        ``ambiguous`` rather than re-merged, since the tombstone's three new
        frontmatter keys are not identity/provenance keys
        :func:`classify_collision` already ignores — no crash, no
        corruption, but a permanent false-positive queued item).

        The fix: :func:`scan_name_collisions` now skips tombstoned pages
        outright (issue athenaeum#716 — a tombstone is not live content and
        must not compete for a ``(name, type)`` slot, the same grounds it is
        already excluded from every index and invisible to ``recall``). This
        test now pins the CORRECT behavior: a second scan after a successful
        auto-merge finds the tombstoned source has dropped out of its
        collision group entirely, so the group's size falls back below 2 and
        the pair is no longer reported as a collision at all."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company", body="Real content."
        )
        _write_page(wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="")
        init_git_repo(wiki)

        first = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)
        assert first["merged"] == 1
        assert (wiki / "acme-dup.md").exists()  # tombstoned, not deleted
        dup_meta, _ = parse_frontmatter((wiki / "acme-dup.md").read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)

        corpus_before = (wiki / "acme.md").read_text(encoding="utf-8")
        merges_before = (wiki / "_pending_merges.md").read_text(encoding="utf-8")

        second = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)
        # Corrected behavior: the tombstoned source is invisible to the
        # scanner, so its (now singleton) group is not a collision at all —
        # not merely reclassified ambiguous.
        assert second["collisions"] == 0
        assert second["unambiguous"] == 0
        assert second["ambiguous"] == 0
        assert second["merged"] == 0
        assert second["queued"] == 0
        assert (wiki / "acme.md").read_text(encoding="utf-8") == corpus_before
        assert (wiki / "_pending_merges.md").read_text(encoding="utf-8") == merges_before


# ---------------------------------------------------------------------------
# AC4 — reversibility
# ---------------------------------------------------------------------------


class TestResolveNameCollisionsReversibility:
    def test_automerge_produces_discrete_recoverable_commits(self, tmp_path: Path) -> None:
        """Uses entity-template naming (``<uid>-<slug>.md``) as the fixture's
        default convention -- issue athenaeum#1170 code review: this is the
        shape EVERY tier-3-created page actually uses, not a bare-slug
        edge case."""
        wiki = tmp_path / "wiki"
        # Seed the repo with UNRELATED content only, so the target/source
        # pages written below are still UNTRACKED when the merge runs and
        # the provenance-snapshot commit has real new content to capture
        # (mirrors test_merge_fold_write_paths.py's
        # test_fold_lands_as_two_commits_snapshot_then_fold).
        _write_page(wiki, "unrelated.md", uid="u0", name="Unrelated", type_="concept", body="x")
        init_git_repo(wiki)
        seed_messages = _git_log_messages(wiki)
        assert len(seed_messages) == 1

        _write_page(
            wiki, "u1-acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        dup_path = _write_page(
            wiki, "u2-acme.md", uid="u2", name="Acme", type_="company", body=""
        )
        original_dup_content = dup_path.read_text(encoding="utf-8")

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)
        assert result["merged"] == 1
        # Issue athenaeum#716: tombstoned in place, never deleted.
        assert dup_path.exists()
        dup_meta, dup_body = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)
        assert tombstone_target(dup_meta) == "u1-acme"
        # No spurious bare-slug third page either.
        assert not (wiki / "acme.md").exists()

        messages = _git_log_messages(wiki)
        assert len(messages) == 3  # seed + provenance snapshot + fold
        fold_msg, snapshot_msg, seed_msg = messages
        assert seed_msg == seed_messages[0]
        assert "provenance snapshot" in snapshot_msg
        assert "fold" in fold_msg

        # Recover the pre-fold (pre-tombstone) content via git history — the
        # original frontmatter + body are still a `git show`/`git revert`
        # away, exactly as athenaeum#947 originally guaranteed for a delete.
        fold_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(wiki),
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        recovered = subprocess.run(
            ["git", "show", f"{fold_sha}~1:u2-acme.md"],
            cwd=str(wiki), capture_output=True, text=True, check=True,
        ).stdout
        assert recovered == original_dup_content

        # git revert restores the PRE-tombstone frontmatter to the working
        # tree (the file was never removed, so there is nothing to
        # resurrect — only the tombstone stamp itself is undone).
        subprocess.run(
            ["git", "revert", "--no-edit", "HEAD"],
            cwd=str(wiki), capture_output=True, text=True, check=True,
        )
        assert dup_path.exists()
        assert dup_path.read_text(encoding="utf-8") == original_dup_content


# ---------------------------------------------------------------------------
# AC5 — ambiguous collisions surface via the unified decision queue
# ---------------------------------------------------------------------------


class TestResolveNameCollisionsAmbiguousQueue:
    def test_ambiguous_collision_appears_in_pending_decisions_no_merge(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        # Unambiguous tiebreak on body length (avoids the canonical-page
        # tiebreak's path-ordering rule picking a surprising file), so the
        # canonical page -- and its filename stem, the proposal's
        # merge_target_name (see resolve_name_collisions' docstring) -- is
        # deterministically "acme.md" / "acme".
        page_a = _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Content A, clearly the longer of the two.",
        )
        page_b = _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body="Content B."
        )
        init_git_repo(wiki)

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)
        assert result["ambiguous"] == 1
        assert result["merged"] == 0

        # Both pages are untouched -- no merge occurred despite auto_merge=True.
        assert page_a.exists()
        assert page_b.exists()
        assert "Content A" in page_a.read_text(encoding="utf-8")
        assert "Content B." in page_b.read_text(encoding="utf-8")

        decisions = list_pending_decisions(_wiki_store(wiki))
        merge_decisions = [d for d in decisions if d["type"] == "merge"]
        assert len(merge_decisions) == 1
        # The proposal's merge_target_name is the canonical page's FILENAME
        # STEM (issue athenaeum#1170 code review), not its name: value --
        # but the decision's "summary" (list_pending_decisions' surface for
        # merge_to_rich's phrased "question" -- decisions.py's own reason
        # for existing: "a proposal shown as merge_target_name=28e56467-...
        # is undecidable") uses display_name, so a reviewer sees the human
        # name, never the stem.
        assert merge_decisions[0]["payload"]["merge_target_name"] == "acme"
        assert "Acme" in merge_decisions[0]["summary"]
        # The target name; a source path may still hold the word (athenaeum#4239).
        assert '"acme"' not in merge_decisions[0]["summary"]


# ---------------------------------------------------------------------------
# AC6 — absorbed name survives as an alias and still resolves
# ---------------------------------------------------------------------------


class TestResolveNameCollisionsAliasSurvival:
    def test_absorbed_name_is_alias_and_still_resolves_via_entity_index(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Uses entity-template naming (``<uid>-<slug>.md``) as the default
        convention -- issue athenaeum#1170 code review."""
        wiki = tmp_path / "wiki"
        canonical_path = _write_page(
            wiki, "u1-acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        _write_page(wiki, "u2-acme-corp.md", uid="u2", name="Acme Corp", type_="company", body="")
        # Same lowercase key ("acme corp" vs "acme") would NOT collide by
        # construction -- use an exact-name duplicate under a distinct
        # filename instead, matching this module's own grouping contract.
        dup_path = _write_page(
            wiki, "u3-acme-duplicate.md", uid="u3", name="Acme", type_="company", body=""
        )

        init_git_repo(wiki)
        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=True, dry_run=False)
        assert result["merged"] == 1
        assert dup_path.exists()  # tombstoned, not deleted (issue athenaeum#716)
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)
        assert tombstone_target(dup_meta) == "u1-acme"
        assert not (wiki / "acme.md").exists()  # no spurious bare-slug page

        meta, _ = parse_frontmatter(canonical_path.read_text(encoding="utf-8"))
        assert meta["name"] == "Acme"
        aliases = meta.get("aliases") or []
        assert "u3-acme-duplicate" in [str(a).lower() for a in aliases]

        index = wiki_index(wiki, reader=content_reader)
        hit = index.lookup("u3-acme-duplicate")
        assert hit is not None
        assert hit.path == canonical_path


# ---------------------------------------------------------------------------
# Audit-on-touch (issue athenaeum#1627): every page in a collision group is
# re-audited before its merge proposal is written -- filling a determinable
# empty valid_from/valid_until/claimed_scope and recording `undeterminable`
# for the rest, never guessed, never overwriting a populated value.
# ---------------------------------------------------------------------------


def _collision_responder(**kwargs: Any) -> str:
    """Routes a shared FakeLLMClient by a body marker embedded in the
    prompt -- distinguishes the two colliding pages (which necessarily
    share ``name:``, so the marker can't be the name)."""
    prompt = kwargs["messages"][0]["content"]
    if "PAGE_A_MARKER" in prompt:
        return json.dumps(
            {
                "claimed_scope": {"value": "team:engineering"},
                "retirement_candidate": False,
                "retirement_reason": "",
            }
        )
    if "PAGE_B_MARKER" in prompt:
        return json.dumps(
            {
                "claimed_scope": {"undeterminable": "no scope stated"},
                "retirement_candidate": False,
                "retirement_reason": "",
            }
        )
    raise AssertionError(f"unexpected audit prompt: {prompt!r}")


class TestResolveNameCollisionsAuditOnTouch:
    def test_determinable_scope_filled_other_page_undeterminable(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.audit_on_touch import AuditOnTouchCounters
        from tests.conftest import FakeLLMClient

        wiki = tmp_path / "wiki"
        path_a = _write_page(
            wiki,
            "u1-collideco.md",
            uid="u1",
            name="CollideCo",
            type_="company",
            body="PAGE_A_MARKER: scoped specifically to the engineering team.",
        )
        path_b = _write_page(
            wiki,
            "u2-collideco.md",
            uid="u2",
            name="CollideCo",
            type_="company",
            body="PAGE_B_MARKER: general commentary, no scope stated anywhere.",
        )

        client = FakeLLMClient(responder=_collision_responder)
        counters = AuditOnTouchCounters()

        # auto_merge=False: neither page is deleted/folded, so both are
        # still on disk (and both audited) after the call, regardless of
        # classify_collision's unambiguous/ambiguous verdict.
        result = resolve_name_collisions(
            _wiki_store(wiki),
            auto_merge=False,
            dry_run=False,
            audit_client=client,
            audit_model="claude-haiku-4-5-20251001",
            audit_counters=counters,
        )
        assert result["collisions"] == 1

        meta_a, _ = parse_frontmatter(path_a.read_text(encoding="utf-8"))
        meta_b, _ = parse_frontmatter(path_b.read_text(encoding="utf-8"))

        assert meta_a["claimed_scope"] == "team:engineering"
        assert "claimed_scope" not in meta_a.get("audit_findings", {})

        assert "claimed_scope" not in meta_b
        assert meta_b["audit_findings"]["claimed_scope"].startswith("undeterminable:")

        assert counters.audited == 2
        assert counters.coordinates_filled == 1
        assert counters.coordinates_undeterminable == 1
        assert counters.skipped_fresh == 0
        assert counters.skipped_unavailable == 0

    def test_no_audit_client_still_writes_the_proposal(self, tmp_path: Path) -> None:
        """The audit is best-effort -- with no client, the collision scan
        and proposal write proceed exactly as before this issue."""
        from athenaeum.audit_on_touch import AuditOnTouchCounters

        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "u1-collideco.md", uid="u1", name="CollideCo", type_="company", body="a"
        )
        _write_page(
            wiki, "u2-collideco.md", uid="u2", name="CollideCo", type_="company", body="b"
        )
        counters = AuditOnTouchCounters()

        result = resolve_name_collisions(
            _wiki_store(wiki),
            auto_merge=False,
            dry_run=False,
            audit_client=None,
            audit_counters=counters,
        )
        assert result["collisions"] == 1
        assert counters.skipped_unavailable == 2
        assert counters.audited == 0

        merges = parse_pending_merges(wiki / "_pending_merges.md")
        assert len(merges) == 1

    def test_dry_run_never_calls_the_audit_client(self, tmp_path: Path) -> None:
        from athenaeum.audit_on_touch import AuditOnTouchCounters
        from tests.conftest import FakeLLMClient

        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "u1-collideco.md", uid="u1", name="CollideCo", type_="company", body="a"
        )
        _write_page(
            wiki, "u2-collideco.md", uid="u2", name="CollideCo", type_="company", body="b"
        )
        client = FakeLLMClient(responder=_collision_responder)
        counters = AuditOnTouchCounters()

        resolve_name_collisions(
            _wiki_store(wiki),
            auto_merge=False,
            dry_run=True,
            audit_client=client,
            audit_counters=counters,
        )

        assert client.calls == []
        assert counters.is_zero


# ---------------------------------------------------------------------------
# Issue athenaeum#2364: the hard-coded `confidence=1.0` is replaced with a
# REAL score from the five-verdict comparator (content, not name), and a
# real score of exactly 1.0 auto-applies via the SEPARATE
# `librarian.reversible_verdict_auto_apply_enabled` gate
# (:mod:`athenaeum.auto_apply`'s own opt-in). The comparator itself is
# mocked at the `athenaeum.name_collisions.compare_pages` call site (the
# AC's own "mocked comparator" language) so these tests exercise the real
# wiring without a live LLM call. Every fixture pair here has DISTINCT
# bodies ("Body one."/"Body two.") so `classify_collision` always reports
# `ambiguous` and the pre-existing `auto_merge`/`name_collision_automerge`
# deterministic path never fires -- isolating the NEW comparator-driven
# path under test.
# ---------------------------------------------------------------------------


class TestContentComparatorConfidence:
    _AUTO_APPLY_ON: dict[str, Any] = {
        "librarian": {"reversible_verdict_auto_apply_enabled": True}
    }
    _AUTO_APPLY_OFF: dict[str, Any] = {
        "librarian": {"reversible_verdict_auto_apply_enabled": False}
    }

    @staticmethod
    def _two_distinct_pages(wiki: Path) -> tuple[Path, Path]:
        """Two pages with equal-length, DISTINCT bodies, so neither is a
        substring of the other -- ``classify_collision`` always reports
        ``ambiguous`` regardless of comparator outcome. Filenames are
        chosen so ``canonical_page``'s lexicographic-path tiebreak (equal
        body length) picks the first file as canonical, matching the
        returned tuple order -- ``acme-1.md`` sorts before ``acme-2.md``."""
        canonical_path = _write_page(
            wiki, "acme-1.md", uid="u1", name="Acme", type_="company", body="Body one."
        )
        other_path = _write_page(
            wiki, "acme-2.md", uid="u2", name="Acme", type_="company", body="Body two."
        )
        init_git_repo(wiki)
        return canonical_path, other_path

    def test_name_only_collision_does_not_score_1_0_with_no_client(
        self, tmp_path: Path
    ) -> None:
        """AC1: two pages sharing ONLY a name (no client wired at all --
        the real default for every pre-athenaeum#2364 caller) must never be
        stored at confidence 1.0. The comparator's own Gate 2 degrades to
        "no verdict" with no client, so the real score is 0.0, never the
        old literal 1.0."""
        wiki = tmp_path / "wiki"
        self._two_distinct_pages(wiki)

        result = resolve_name_collisions(_wiki_store(wiki), auto_merge=False, dry_run=False)

        assert result["ambiguous"] == 1
        assert result["merged"] == 0
        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert len(pms) == 1
        assert pms[0].confidence != 1.0
        assert pms[0].confidence == 0.0
        assert pms[0].resolved is False

    def test_name_only_collision_does_not_score_1_0_when_comparator_settles_distinct(
        self, tmp_path: Path
    ) -> None:
        """AC1, direct comparator-integration variant: the mocked comparator
        explicitly settles the pair as `distinct` (not merely unavailable) --
        still never stored at confidence 1.0."""
        from athenaeum.comparator import VERDICT_DISTINCT, CompareOutcome

        wiki = tmp_path / "wiki"
        self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DISTINCT),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["merged"] == 0
        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert pms[0].confidence == 0.0
        assert pms[0].resolved is False

    def test_matching_content_merges_without_approval_when_flag_on(
        self, tmp_path: Path
    ) -> None:
        """AC2 (flag ON): a pair the mocked comparator settles as a true
        content `duplicate` is folded immediately -- no human approval --
        and the pending-merges entry is withdrawn (resolved), even though
        `classify_collision` itself still calls this pair `ambiguous`."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        _canonical_path, dup_path = self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["ambiguous"] == 1  # classify_collision's own verdict, unchanged
        assert result["merged"] == 1
        assert result["queued"] == 0

        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert len(pms) == 1
        assert pms[0].confidence == 1.0
        assert pms[0].resolved is True
        assert pms[0].auto_applied is True

        # The fold really executed via the SAME reversible machinery the
        # deterministic path uses: the duplicate is tombstoned, not deleted.
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)

    def test_matching_content_stays_queued_when_flag_off(self, tmp_path: Path) -> None:
        """AC2 (flag OFF): the SAME matching-content pair, with
        `librarian.reversible_verdict_auto_apply_enabled` off, stays queued
        exactly like before athenaeum#2364 -- the ONLY observable difference is
        that the stored confidence is the real (here, 1.0) score rather than
        the old hard-coded literal."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        _canonical_path, dup_path = self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_OFF
            )

        assert result["merged"] == 0
        assert result["queued"] == 1

        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert len(pms) == 1
        assert pms[0].confidence == 1.0
        assert pms[0].resolved is False

        # Nothing merged -- the duplicate-but-not-yet-approved source is
        # untouched on disk.
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert not is_tombstone(dup_meta)

    def test_matching_content_stays_queued_with_no_config_default(
        self, tmp_path: Path
    ) -> None:
        """Same as the flag-off case, but via the DEFAULT (``config=None``)
        every pre-athenaeum#2364 caller still passes -- confirms the opt-in's
        documented default-off posture holds here too."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
        ):
            result = resolve_name_collisions(_wiki_store(wiki), auto_merge=False, dry_run=False)

        assert result["merged"] == 0
        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert pms[0].confidence == 1.0
        assert pms[0].resolved is False

    def test_ambiguous_pair_does_not_auto_merge_even_with_flag_on(
        self, tmp_path: Path
    ) -> None:
        """The AC's own named scenario: an ambiguous pair (here, the
        comparator itself settles `underdetermined` -- it looked, and could
        not decide) must NOT auto-merge even with the opt-in on."""
        from athenaeum.comparator import VERDICT_UNDERDETERMINED, CompareOutcome

        wiki = tmp_path / "wiki"
        canonical_path, dup_path = self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_UNDERDETERMINED),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["merged"] == 0
        assert result["queued"] == 1
        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert pms[0].confidence == 0.0
        assert pms[0].resolved is False
        assert canonical_path.exists()
        assert dup_path.exists()
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert not is_tombstone(dup_meta)

    def test_comparator_unavailable_pair_is_queued_not_auto_applied(
        self, tmp_path: Path
    ) -> None:
        """The third outcome the issue names explicitly: a pair the
        comparator cannot settle AT ALL (``verdict=None`` -- Gate 2's own
        documented "no verdict" contract for an unavailable judge, issue
        athenaeum#715) stays queued and is never auto-applied, even with the
        opt-in on."""
        from athenaeum.comparator import CompareOutcome

        wiki = tmp_path / "wiki"
        canonical_path, dup_path = self._two_distinct_pages(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=None, reason="llm-unavailable"),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["merged"] == 0
        assert result["queued"] == 1
        pms = parse_pending_merges(wiki / "_pending_merges.md")
        assert pms[0].confidence == 0.0
        assert pms[0].resolved is False
        assert canonical_path.exists()
        assert dup_path.exists()

    def test_unambiguous_automerge_not_double_applied_by_content_path(
        self, tmp_path: Path
    ) -> None:
        """When the pre-existing deterministic path already resolved the
        pair (`classify_collision` says `unambiguous` and `auto_merge` is
        on), the NEW content-comparator path must not try to resolve the
        same, now-already-resolved block a second time -- `merged` counts
        the collision exactly once."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme", type_="company",
            body="Acme is a widget company.",
        )
        dup_path = _write_page(
            wiki, "acme-dup.md", uid="u2", name="Acme", type_="company", body=""
        )
        init_git_repo(wiki)

        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki),
                auto_merge=True,
                dry_run=False,
                config=self._AUTO_APPLY_ON,
            )

        assert result["unambiguous"] == 1
        assert result["merged"] == 1  # not 2 -- resolved once, by the old path
        dup_meta, _ = parse_frontmatter(dup_path.read_text(encoding="utf-8"))
        assert is_tombstone(dup_meta)

    def test_content_auto_apply_unfindable_block_is_logged_and_left_queued(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Mirrors ``TestAutoMergeFailureModesAreLogged`` for the NEW
        content-comparator auto-apply path: a ``_find_open_merge_id`` miss
        is logged, not silent, and the pair is left queued."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        canonical_path, dup_path = self._two_distinct_pages(wiki)

        with (
            patch(
                "athenaeum.name_collisions.compare_pages",
                return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
            ),
            patch("athenaeum.name_collisions._find_open_merge_id", return_value=None),
            caplog.at_level(logging.WARNING),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["merged"] == 0
        assert "name-collision-content-auto-apply-block-not-found" in caplog.text
        assert canonical_path.exists()
        assert dup_path.exists()

    def test_content_auto_apply_resolve_failure_is_logged_neither_page_touched(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Mirrors ``TestAutoMergeFailureModesAreLogged`` for the NEW
        content-comparator auto-apply path: a real (unmocked) ``resolve_merge``
        failure (no git repo) is logged and neither page is touched."""
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        wiki = tmp_path / "wiki"
        canonical_path = _write_page(
            wiki, "acme-1.md", uid="u1", name="Acme", type_="company", body="Body one."
        )
        dup_path = _write_page(
            wiki, "acme-2.md", uid="u2", name="Acme", type_="company", body="Body two."
        )
        # The undo area refuses, so the fold fails closed before any mutation.
        with (
            patch(
                "athenaeum.name_collisions.compare_pages",
                return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
            ),
            patch("athenaeum.storage.undo._put_entry", side_effect=OSError("undo area full")),
            caplog.at_level(logging.WARNING),
        ):
            result = resolve_name_collisions(
                _wiki_store(wiki), auto_merge=False, dry_run=False, config=self._AUTO_APPLY_ON
            )

        assert result["merged"] == 0
        assert "name-collision-content-auto-apply-failed" in caplog.text
        assert "fold_undo_unwritable" in caplog.text
        assert canonical_path.exists()
        assert dup_path.exists()


class TestContentAutoApplyFoldTarget:
    """athenaeum#4047: the comparator branch skipped the fold-target check."""

    @staticmethod
    def _resolve(wiki: Path, canonical_name: str) -> dict[str, int]:
        from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome

        _write_page(wiki, canonical_name, uid="u1", name="Acme", type_="company", body="Body one.")
        _write_page(wiki, "acme-2.md", uid="u2", name="Acme", type_="company", body="Body two.")
        init_git_repo(wiki)
        with patch(
            "athenaeum.name_collisions.compare_pages",
            return_value=CompareOutcome(verdict=VERDICT_DUPLICATE),
        ):
            return resolve_name_collisions(
                _wiki_store(wiki),
                auto_merge=False,
                dry_run=False,
                config={"librarian": {"reversible_verdict_auto_apply_enabled": True}},
            )

    def test_non_slug_canonical_is_queued_and_no_page_is_created(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        result = self._resolve(wiki, "Acme Page.md")

        assert result["merged"] == 0
        assert result["queued"] == 1
        assert sorted(p.name for p in wiki.glob("*.md") if not p.name.startswith("_")) == [
            "Acme Page.md",
            "acme-2.md",
        ]
        pending = parse_pending_merges(wiki / "_pending_merges.md")
        assert [pm.resolved for pm in pending] == [False]

    def test_slug_canonical_is_still_merged(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        result = self._resolve(wiki, "acme-1.md")

        assert result["merged"] == 1
        meta, _ = parse_frontmatter((wiki / "acme-2.md").read_text(encoding="utf-8"))
        assert is_tombstone(meta)
