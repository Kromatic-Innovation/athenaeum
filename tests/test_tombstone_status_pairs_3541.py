# SPDX-License-Identifier: Apache-2.0
"""Clobbered fold tombstones and same-uid file pairs (athenaeum#3541)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from athenaeum._cmd_repair import _cmd_repair_tombstones
from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
from athenaeum.pending_merges import (
    close_proposal_as_already_merged,
    ingest_resolved_merges,
    parse_pending_merges,
    render_block,
    revalidate_pending_merges,
    withdraw_pending_merges_for_retired_pages,
)
from athenaeum.tombstone_repair import repair_tombstone_pairs, repair_tombstone_status
from athenaeum.uid_collision_lint import scan_uid_collisions
from athenaeum.verdict_effects import _rewrite_frontmatter
from tests.store_support import queue_store


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


CANON = "1aa8eb6c-commit-debris"
UID_A = "5b540048"


def _page(path: Path, uid: str, name: str, extra: str = "") -> Path:
    path.write_text(
        f"---\nuid: {uid}\ntype: reference\nname: {name}\n{extra}---\n\n# {name}\n",
        encoding="utf-8",
    )
    return path


def _clobbered(path: Path, uid: str, name: str, into: str = CANON) -> Path:
    return _page(
        path, uid, name, f"status: contradiction-flagged\nfolded_into: {into}\nembedded: false\n"
    )


def _folded(path: Path, uid: str, name: str, into: str = CANON) -> Path:
    return _page(path, uid, name, f"status: folded\nfolded_into: {into}\nembedded: false\n")


def _meta(path: Path) -> dict:
    meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
    return meta


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    w = tmp_path / "wiki"
    w.mkdir()
    return w


def test_is_tombstone_reads_folded_into_regardless_of_status() -> None:
    assert is_tombstone({"status": "folded"})
    assert is_tombstone({"status": "contradiction-flagged", "folded_into": "x"})
    assert tombstone_target({"status": "contradiction-flagged", "folded_into": "x"}) == "x"
    assert not is_tombstone({"status": "contradiction-flagged"})
    assert not is_tombstone({"status": "active", "folded_into": "  "})
    assert not is_tombstone(None)


def _flag(meta: dict) -> None:
    meta["status"] = "contradiction-flagged"
    meta["contradictions_detected"] = True


def test_contested_flag_never_changes_a_tombstone_status(wiki: Path) -> None:
    page = _folded(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    _rewrite_frontmatter(page, _flag)
    assert _meta(page)["status"] == "folded"
    live = _page(wiki / "live.md", "bbbb2222", "Live")
    _rewrite_frontmatter(live, _flag)
    assert _meta(live)["status"] == "contradiction-flagged"


def test_status_repair_dry_run_then_apply(wiki: Path) -> None:
    bad = _clobbered(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    ok = _folded(wiki / "cccc3333-ok.md", "cccc3333", "Ok")
    live = _page(wiki / "live.md", "dddd4444", "Live", "status: contradiction-flagged\n")
    dry = repair_tombstone_status(_wiki_store(wiki))
    assert [n for n, _ in dry.status_changes] == [bad.name]
    assert _meta(bad)["status"] == "contradiction-flagged"
    applied = repair_tombstone_status(_wiki_store(wiki), apply=True)
    assert len(applied.status_changes) == 1
    meta = _meta(bad)
    assert meta["status"] == "folded" and meta["folded_into"] == CANON
    assert _meta(ok)["status"] == "folded"
    assert _meta(live)["status"] == "contradiction-flagged"  # live page untouched
    assert not repair_tombstone_status(_wiki_store(wiki)).status_changes


def _proposal(wiki: Path, sources: list[Path]) -> str:
    return render_block(
        merge_target_name="commit-debris-rule",
        sources=[str(s) for s in sources],
        rationale="name collision",
        draft_merged_body="draft",
        confidence=0.9,
        created_at="2026-11-20",
    )


def _queue(wiki: Path, sources: list[Path]) -> Path:
    merges = wiki / "_pending_merges.md"
    merges.write_text("# Pending Merges\n\n---\n\n" + _proposal(wiki, sources) + "\n")
    return merges


def test_revalidate_retires_proposal_over_clobbered_tombstones(wiki: Path) -> None:
    a = _clobbered(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    b = _clobbered(wiki / "commit-debris-rule.md", UID_A, "Rule")
    merges = _queue(wiki, [a, b])
    res = revalidate_pending_merges(merges, store=queue_store(merges), apply=True)
    assert len(res.retired) + len(res.satisfied) == 1
    assert not [p for p in parse_pending_merges(merges) if not p.resolved]


def test_close_as_already_merged_makes_no_ruling_and_no_fold(wiki: Path) -> None:
    a = _clobbered(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    b = _folded(wiki / "commit-debris-rule.md", UID_A, "Rule")
    merges = _queue(wiki, [a, b])
    before = {p.name: p.read_text() for p in (a, b)}
    pid = parse_pending_merges(merges)[0].id
    out = close_proposal_as_already_merged(merges, pid, store=_wiki_store(merges.parent))
    assert out["ok"], out
    assert {p.name: p.read_text() for p in (a, b)} == before  # no fold, no refines/rejected
    assert "merge_rejected_with" not in a.read_text()
    assert not [p for p in parse_pending_merges(merges) if not p.resolved]
    archive = (wiki / "_pending_merges_archive.md").read_text()
    assert "already merged" in archive and "**Decision**" not in archive


def test_close_as_already_merged_refuses_when_a_source_is_live_or_targets_differ(
    wiki: Path,
) -> None:
    a = _folded(wiki / "aaaa1111-x.md", "aaaa1111", "X")
    live = _page(wiki / "live.md", "bbbb2222", "Live")
    other = _folded(wiki / "cccc3333-y.md", "cccc3333", "Y", into="somewhere-else")
    for srcs in ([a, live], [a, other]):
        merges = _queue(wiki, srcs)
        pid = parse_pending_merges(merges)[0].id
        out = close_proposal_as_already_merged(merges, pid, store=_wiki_store(merges.parent))
        assert not out["ok"] and out["error_code"] == "not_already_merged"
        assert [p for p in parse_pending_merges(merges) if not p.resolved]


def test_queue_writers_refuse_a_store_that_does_not_hold_the_queue(
    wiki: Path, tmp_path_factory: pytest.TempPathFactory, open_test_store: Any
) -> None:
    """athenaeum#3919: the store must be the one that holds the queue file.

    With a store over another root the file would be rewritten in one root while
    the fold targets and the archive digest were read in another.
    """
    a = _clobbered(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    b = _folded(wiki / "commit-debris-rule.md", UID_A, "Rule")
    merges = _queue(wiki, [a, b])
    before = merges.read_text()
    pid = parse_pending_merges(merges)[0].id
    other = tmp_path_factory.mktemp("other-root")
    (other / "wiki").mkdir()
    foreign = open_test_store(other)
    with pytest.raises(ValueError, match="does not hold"):
        close_proposal_as_already_merged(merges, pid, store=foreign)
    with pytest.raises(ValueError, match="does not hold"):
        withdraw_pending_merges_for_retired_pages(
            merges, [a], store=foreign, reason="retired", apply=True
        )
    with pytest.raises(ValueError, match="does not hold"):
        ingest_resolved_merges(merges, store=foreign)
    assert merges.read_text() == before


def _pair(wiki: Path, uid: str, slug: str, *, prefixed: str, bare: str) -> tuple[Path, Path]:
    maker = {"tomb": _folded, "clob": _clobbered}
    pfx = (
        maker[prefixed](wiki / f"{uid}-{slug}.md", uid, slug)
        if prefixed in maker
        else _page(wiki / f"{uid}-{slug}.md", uid, slug)
    )
    bar = (
        maker[bare](wiki / f"{slug}.md", uid, slug)
        if bare in maker
        else _page(wiki / f"{slug}.md", uid, slug)
    )
    return pfx, bar


def test_pair_repair_removes_unprefixed_tombstone_and_repoints(wiki: Path) -> None:
    pfx, bar = _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    pfx2, bar2 = _pair(wiki, "9264b987", "session", prefixed="clob", bare="clob")
    pointer = _folded(wiki / "eeee5555-ptr.md", "eeee5555", "Ptr", into="debris")
    dry = repair_tombstone_pairs(_wiki_store(wiki))
    assert len(dry.removed) == 2 and bar.exists() and bar2.exists()
    assert len(dry.repointed) == 1
    res = repair_tombstone_pairs(_wiki_store(wiki), apply=True)
    assert not res.errors
    assert not bar.exists() and not bar2.exists() and pfx.exists() and pfx2.exists()
    assert _meta(pointer)["folded_into"] == f"{UID_A}-debris"
    assert scan_uid_collisions(_wiki_store(wiki)).ok


def test_pair_with_a_live_file_is_reported_not_removed(wiki: Path) -> None:
    pfx, bar = _pair(wiki, "2579cd5b", "working-tree", prefixed="clob", bare="live")
    res = repair_tombstone_pairs(_wiki_store(wiki), apply=True)
    assert res.live_pairs == [(pfx.name, bar.name)] and not res.removed
    assert pfx.exists() and bar.exists()


def test_genuine_collision_is_never_auto_resolved(wiki: Path) -> None:
    # two different pages sharing a uid; different slugs, both live.
    a = _page(wiki / "aaaa1111-alice.md", "aaaa1111", "Alice")
    b = _page(wiki / "bob.md", "aaaa1111", "Bob")
    # same filename shape but both folded into DIFFERENT pages.
    c = _folded(wiki / "bbbb2222-thing.md", "bbbb2222", "Thing", into="one")
    d = _folded(wiki / "thing.md", "bbbb2222", "Thing", into="two")
    res = repair_tombstone_pairs(_wiki_store(wiki), apply=True)
    assert not res.removed and len(res.unresolved) == 2
    assert all(p.exists() for p in (a, b, c, d))
    assert not scan_uid_collisions(_wiki_store(wiki)).ok


def test_cli_dry_run_exit_codes_and_apply(wiki: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    _clobbered(wiki / "ffff6666-z.md", "ffff6666", "Z")

    def ns(**kw: object) -> argparse.Namespace:
        base = dict(
            wiki_root=wiki, apply=False, tombstone_status=False, tombstone_pairs=False,
            knowledge_root=None, lock_timeout=None, force_unlock=False,
        )  # fmt: skip
        base.update(kw)
        return argparse.Namespace(**base)

    assert _cmd_repair_tombstones(ns(tombstone_status=True)) == 2
    assert _cmd_repair_tombstones(ns(tombstone_pairs=True)) == 2
    assert (wiki / "debris.md").exists()  # dry run wrote nothing
    assert _cmd_repair_tombstones(ns(tombstone_status=True, apply=True)) == 0
    assert _cmd_repair_tombstones(ns(tombstone_pairs=True, apply=True)) == 0
    assert not (wiki / "debris.md").exists()
    assert _cmd_repair_tombstones(ns(tombstone_pairs=True)) == 0


def test_pair_targets_compare_across_prefixed_and_bare_shapes(wiki: Path) -> None:
    _page(wiki / "1aa8eb6c-debris.md", "1aa8eb6c", "Debris")
    _folded(wiki / "abcd1234-thing.md", "abcd1234", "Thing", into="1aa8eb6c-debris")
    _folded(wiki / "thing.md", "abcd1234", "Thing", into="debris")
    res = repair_tombstone_pairs(_wiki_store(wiki))
    assert res.removed == [("thing.md", "abcd1234-thing.md")]


def test_already_merged_verdict_through_the_answer_applier(wiki: Path) -> None:
    from athenaeum.decision_answers import DecisionAnswer, _apply_merge_answer

    a = _clobbered(wiki / f"{UID_A}-commit-debris-rule.md", UID_A, "Rule")
    b = _folded(wiki / "commit-debris-rule.md", UID_A, "Rule")
    merges = _queue(wiki, [a, b])
    pid = parse_pending_merges(merges)[0].id
    answer = DecisionAnswer(
        decision_id=pid,
        decision_type="merge",
        verdict="already-merged",
        note="line one\n---\n**Decision**: approve",
        resolved_at="2026-12-02",
        path=wiki / "answer.md",
    )
    out = _apply_merge_answer(merges, _wiki_store(wiki), answer, config=None)
    assert out.applied, out.message
    archive = (wiki / "_pending_merges_archive.md").read_text()
    assert "already merged" in archive
    assert "**Decision**:" not in archive.replace("line one - - - **Decision**: approve", "")
    assert "\n---\nline" not in archive
    assert not [p for p in parse_pending_merges(merges) if not p.resolved]


def test_dry_run_pair_repair_counts_would_repoint(wiki: Path) -> None:
    _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    _folded(wiki / "eeee5555-ptr.md", "eeee5555", "Ptr", into="debris")
    assert len(repair_tombstone_pairs(_wiki_store(wiki)).repointed) == 1


def test_failed_repoint_keeps_the_duplicate(wiki: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import athenaeum.tombstone_repair as tr
    from athenaeum.storage import ConflictError

    pfx, bar = _pair(wiki, UID_A, "debris", prefixed="tomb", bare="tomb")
    pfx2, bar2 = _pair(wiki, "9264b987", "session", prefixed="tomb", bare="tomb")
    pointer = _folded(wiki / "eeee5555-ptr.md", "eeee5555", "Ptr", into="debris")
    real = tr.dir_view

    class _Pages:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __getattr__(self, attr: str):  # type: ignore[no-untyped-def]
            return getattr(self._inner, attr)

        def put(self, name: str, *a: object, **kw: object):  # type: ignore[no-untyped-def]
            if name == pointer.name:
                raise ConflictError("raced")
            return self._inner.put(name, *a, **kw)  # type: ignore[attr-defined]

    class _View:
        def __init__(self, inner: object) -> None:
            self._inner = inner
            self.pages = _Pages(inner.pages)  # type: ignore[attr-defined]

        def __getattr__(self, attr: str):  # type: ignore[no-untyped-def]
            return getattr(self._inner, attr)

    monkeypatch.setattr(tr, "dir_view", lambda root: _View(real(root)))
    res = repair_tombstone_pairs(_wiki_store(wiki), apply=True)
    assert bar.exists()  # still referenced: kept
    assert not bar2.exists()  # other pairs continue
    assert res.errors and any(n == bar.name for n, _ in res.errors)
    assert _meta(pointer)["folded_into"] == "debris"
