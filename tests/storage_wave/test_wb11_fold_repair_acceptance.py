# SPDX-License-Identifier: Apache-2.0
"""Acceptance test for lane wb11-fold-repair (athenaeum#3242).

Part of the storage epic, athenaeum#3221. The lane's modules reach files, git and
processes only through ``athenaeum.storage``. Helpers:
``tests/storage_wave/support.py``.

The conflict-injection tests below cover every read-modify-write retry loop of the
lane: a second writer changes the file between the lane's read and its versioned
write, and the lane must plan again from the fresh content (never write the stale
plan back, never drop the other writer's change) and count only what it wrote. All
values are synthetic.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.storage_wave.support import assert_lane_clean


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


LANE = "wb11-fold-repair"


def test_modules_use_only_the_storage_seam() -> None:
    assert_lane_clean(LANE)


# ---------------------------------------------------------------------------
# Conflict injection
# ---------------------------------------------------------------------------


def _inject_before_put(
    monkeypatch: pytest.MonkeyPatch, target: Path, mutate: Callable[[], None]
) -> list[int]:
    """Run *mutate* once, just before the first storage write to *target*.

    Patches both write doors of the directory view; returns the list of write
    attempts made to *target* (one entry per attempt).
    """
    from athenaeum.storage import wiki_dir

    attempts: list[int] = []

    def door(real: Any) -> Any:
        def put(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
            if (Path(self._view.root) / name) == target:
                attempts.append(1)
                if len(attempts) == 1:
                    mutate()
            return real(self, name, *args, **kwargs)

        return put

    monkeypatch.setattr(wiki_dir._Pages, "put", door(wiki_dir._Pages.put))
    monkeypatch.setattr(wiki_dir._Files, "put", door(wiki_dir._Files.put))
    return attempts


def _append(path: Path, text: str) -> Callable[[], None]:
    def mutate() -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(text)

    return mutate


def test_unfold_link_rewrite_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    from athenaeum import unfold
    from athenaeum.storage import dir_view

    page = tmp_path / "linker.md"
    page.write_text("---\nname: Linker\n---\nsee [[a]]\n", encoding="utf-8")
    attempts = _inject_before_put(monkeypatch, page, _append(page, "concurrent line\n"))

    changed = unfold._rewrite_page(
        dir_view(tmp_path), "linker.md", lambda text: re.sub(r"\[\[a\]\]", "[[b]]", text)
    )

    assert changed is True
    assert len(attempts) == 2
    final = page.read_text(encoding="utf-8")
    assert "[[b]]" in final and "concurrent line" in final


def test_unfold_tombstone_restore_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import unfold
    from athenaeum.models import parse_frontmatter, render_frontmatter, stamp_tombstone

    tomb = tmp_path / "source.md"
    meta = stamp_tombstone({"name": "Source"}, "canonical")
    tomb.write_text(render_frontmatter(meta) + "body\n", encoding="utf-8")
    text, version = unfold._read_text_versioned(tomb)
    parsed_meta, body = parse_frontmatter(text)
    attempts = _inject_before_put(monkeypatch, tomb, _append(tomb, "added meanwhile\n"))

    unfold._write_restored_tombstone(tomb, "canonical", parsed_meta, body, version)

    assert len(attempts) == 2
    final = tomb.read_text(encoding="utf-8")
    assert "added meanwhile" in final
    assert "status: folded" not in final


def test_unfold_counters_replan_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import unfold
    from athenaeum.storage import local

    cache = tmp_path / "cache"
    state = unfold._counters_state(cache)
    state.put({"unfold_direct": 5, "unfold_queued": 0}, expect=local.ANY)
    real_put = local.State.put
    calls: list[int] = []

    def racing_put(self: Any, value: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            # Another process increments between our read and our write.
            real_put(self, {"unfold_direct": 9, "unfold_queued": 0}, expect=local.ANY)
        return real_put(self, value, **kwargs)

    monkeypatch.setattr(local.State, "put", racing_put)

    counters = unfold._record_unfold_outcome(cache, direct=True)

    assert len(calls) == 2  # the conflicted write, then the re-planned write
    assert counters["unfold_direct"] == 10  # the fresh 9 plus ours, not the stale 5 plus ours
    assert unfold.load_repair_debt_counters(cache)["unfold_direct"] == 10


def _tombstone(path: Path, folded_into: str) -> None:
    path.write_text(
        "---\nname: Old\ntype: concept\nstatus: folded\n"
        f"folded_into: {folded_into}\nembedded: false\n---\n",
        encoding="utf-8",
    )


def test_fold_target_repair_page_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.fold_target_repair import repair_dangling_fold_targets

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "1a2b3c4d-release-checklist.md").write_text(
        "---\nname: Release Checklist\ntype: concept\nuid: 1a2b3c4d\n---\n", encoding="utf-8"
    )
    tomb = wiki / "old-checklist.md"
    _tombstone(tomb, "release-checklist")
    attempts = _inject_before_put(monkeypatch, tomb, _append(tomb, "added meanwhile\n"))

    report = repair_dangling_fold_targets(_wiki_store(wiki), apply=True)

    assert len(attempts) == 2
    assert report.repaired == 1 and not report.errors
    final = tomb.read_text(encoding="utf-8")
    assert "folded_into: 1a2b3c4d-release-checklist" in final
    assert "added meanwhile" in final


def test_fold_target_repair_ledger_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.fold_target_repair import repair_dangling_fold_targets
    from athenaeum.provenance import default_merge_provenance_path

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "1a2b3c4d-release-checklist.md").write_text(
        "---\nname: Release Checklist\ntype: concept\nuid: 1a2b3c4d\n---\n", encoding="utf-8"
    )
    _tombstone(wiki / "old-checklist.md", "release-checklist")
    ledger = default_merge_provenance_path(wiki)
    first = json.dumps({"merge_id": "m1", "canonical_slug": "release-checklist"})
    second = json.dumps({"merge_id": "m2", "canonical_slug": "release-checklist"})
    ledger.write_text(first + "\n", encoding="utf-8")
    attempts = _inject_before_put(monkeypatch, ledger, _append(ledger, second + "\n"))

    report = repair_dangling_fold_targets(_wiki_store(wiki), apply=True)

    assert len(attempts) == 2
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    # The record appended by the other writer was not lost, and both were rewritten.
    assert [r["merge_id"] for r in rows] == ["m1", "m2"]
    assert {r["canonical_slug"] for r in rows} == {"1a2b3c4d-release-checklist"}
    assert report.ledger_records_updated == 2


def test_repair_tag_indent_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.repair import repair_tag_indent

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "page.md"
    page.write_text("---\nname: P\ntags:\n- a\n- b\n---\nbody\n", encoding="utf-8")
    attempts = _inject_before_put(monkeypatch, page, _append(page, "added meanwhile\n"))

    report = repair_tag_indent(_wiki_store(wiki), apply=True)

    assert len(attempts) == 2
    assert report.files_changed == 1 and not report.errors
    final = page.read_text(encoding="utf-8")
    assert "  - a" in final and "added meanwhile" in final


def test_repair_value_quoting_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.repair import repair_value_quoting

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "page.md"
    page.write_text("---\nname: P\ntitle: [bad] value\n---\nbody\n", encoding="utf-8")
    attempts = _inject_before_put(monkeypatch, page, _append(page, "added meanwhile\n"))

    report = repair_value_quoting(_wiki_store(wiki), apply=True)

    assert len(attempts) == 2
    assert report.files_changed == 1 and not report.errors
    final = page.read_text(encoding="utf-8")
    assert 'title: "[bad] value"' in final and "added meanwhile" in final


def test_legacy_source_migration_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.repair import migrate_legacy_source_slugs

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "page.md"
    page.write_text("---\nname: P\nsource: extended-tier-build\n---\nbody\n", encoding="utf-8")
    attempts = _inject_before_put(monkeypatch, page, _append(page, "added meanwhile\n"))

    report = migrate_legacy_source_slugs(_wiki_store(wiki), apply=True)

    assert len(attempts) == 2
    assert report.rewrites_applied == 1 and not report.errors
    final = page.read_text(encoding="utf-8")
    assert "source: script:extended-tier-build" in final and "added meanwhile" in final


def test_backfill_sources_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.repair import backfill_sources
    from athenaeum.storage import dir_view
    from tests.test_backfill_sources import _user_record, _write_memory, _write_transcript

    projects = tmp_path / "projects"
    memory_root = tmp_path / "knowledge" / "raw" / "auto-memory"
    _write_transcript(projects, "scopeX", "c200", [_user_record("conflict claim here")])
    path = _write_memory(
        memory_root,
        "scopeX",
        "user_claim.md",
        name="conflict claim here",
        session_id="c200",
        turn=1,
    )
    attempts = _inject_before_put(monkeypatch, path, _append(path, "added meanwhile\n"))

    report = backfill_sources(
        dir_view(memory_root, external_roots=[projects]), projects_root=projects, apply=True
    )

    assert len(attempts) == 2
    # Counted once, for the write that landed.
    assert report.user_stated == 1 and len(report.changes) == 1 and not report.errors
    final = path.read_text(encoding="utf-8")
    assert "user:c200#turn1" in final and "added meanwhile" in final


def _contact_record(root: Path, filename: str, uid: str, lines: list[str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / filename
    path.write_text(
        "\n".join(["---", f"uid: {uid}", "pii: true", *lines, "---", "Synthetic record.", ""]),
        encoding="utf-8",
    )
    return path


def test_contact_orphan_fact_prune_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.contact_record_repair import (
        apply_contact_record_repair,
        plan_contact_record_repair,
    )
    from athenaeum.storage import as_store
    from tests.test_contact_record_fold import CANON, _page

    _page(tmp_path / "wiki", f"{CANON}-casey-lee.md", CANON, "Casey Lee")
    root = tmp_path / "excluded"
    record = _contact_record(
        root,
        f"{CANON}-casey-lee.md",
        CANON,
        [
            "emails:",
            "  - 'y@example.org'",
            "contact_classification:",
            "- identifier: x@example.org",
            "  usage_class: observed",
            "  source: script:example",
        ],
    )
    plan = plan_contact_record_repair(as_store(tmp_path), root)
    attempts = _inject_before_put(monkeypatch, record, _append(record, "added meanwhile\n"))

    result = apply_contact_record_repair(plan, root)

    assert len(attempts) == 2
    assert result.orphan_fact_entries_pruned == 1 and not result.errors
    final = record.read_text(encoding="utf-8")
    assert "x@example.org" not in final and "added meanwhile" in final


def test_contact_duplicate_fold_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.contact_record_fold import fold_duplicate_record
    from tests.test_contact_record_fold import CANON

    root = tmp_path / "excluded"
    keep = _contact_record(root, f"{CANON}-casey-lee.md", CANON, ["emails:", "  - 'c@example.org'"])
    copy = _contact_record(
        root,
        "casey-lee.md",
        CANON,
        ["emails:", "  - 'c@example.org'", "former_emails:", "  - 'old@example.org'"],
    )
    attempts = _inject_before_put(monkeypatch, keep, _append(keep, "added meanwhile\n"))

    summary = fold_duplicate_record(root, CANON, copy, keep)

    assert len(attempts) == 2
    assert summary.copies_folded == 1 and not summary.errors
    final = keep.read_text(encoding="utf-8")
    assert "old@example.org" in final and "added meanwhile" in final


def test_contact_absorbed_fold_replans_on_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.contact_record_fold import fold_absorbed_contact_records
    from tests.test_contact_record_fold import ABSORBED, CANON

    root = tmp_path / "excluded"
    canon = _contact_record(
        root, f"{CANON}-casey.md", CANON, ["emails:", "  - 'casey@example.org'"]
    )
    _contact_record(
        root, f"{ABSORBED}-dup.md", ABSORBED, ["alt_emails:", "  - 'casey.alt@example.org'"]
    )
    attempts = _inject_before_put(monkeypatch, canon, _append(canon, "added meanwhile\n"))

    summary = fold_absorbed_contact_records(root, [(ABSORBED, CANON)])

    assert len(attempts) == 2
    assert summary.records_folded == 1 and not summary.errors
    final = canon.read_text(encoding="utf-8")
    assert "casey.alt@example.org" in final and "added meanwhile" in final


def test_refusal_on_a_repair_write_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal (AccessDenied is a PermissionError, hence an OSError) is not an error entry."""
    from athenaeum.repair import repair_tag_indent
    from athenaeum.storage import AccessDenied, wiki_dir

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "page.md").write_text("---\nname: P\ntags:\n- a\n---\nbody\n", encoding="utf-8")

    def refuse(self: Any, name: str, *args: Any, **kwargs: Any) -> Any:
        raise AccessDenied("put", "wiki", "refused for the test")

    monkeypatch.setattr(wiki_dir._Pages, "put", refuse)

    with pytest.raises(AccessDenied):
        repair_tag_indent(_wiki_store(wiki), apply=True)
