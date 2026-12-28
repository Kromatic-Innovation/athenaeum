# SPDX-License-Identifier: Apache-2.0
"""Tests for ``resolve_merge`` (issue athenaeum#169, Lane 3, Quine fixes).

Covers the four bugs surfaced in the Quine review of PR athenaeum#176:

1. resolved_block points at the rewritten target block (not block 0).
2. reject with missing source A returns ok=True with a warning field.
3. reject derives refines: from source B's frontmatter name (not stem).
4. approve fails closed when wiki/<target-slug>.md already exists.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.pending_merges import write_pending_merge
from athenaeum.storage import StorageFacade, facade_for


def _wiki_store(wiki: Path) -> StorageFacade:
    """The store of the knowledge root that holds *wiki* (athenaeum#3919)."""
    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A ``wiki/`` directory under its own knowledge root (athenaeum#3901).

    The functions under test take the wiki directory and open the store at its parent, so a
    flat ``tmp_path`` layout names a directory inside that store that is not its ``wiki/``.
    """
    wiki = tmp_path_factory.mktemp("kr") / "wiki"
    wiki.mkdir()
    return wiki


def _write_source(path: Path, *, name: str, body: str = "body\n") -> None:
    path.write_text(
        "---\n" f"name: {name}\n" "type: feedback\n" "---\n" f"{body}",
        encoding="utf-8",
    )


def test_resolve_merge_returns_correct_resolved_block(tmp_path: Path) -> None:
    """resolved_block must be the rewritten TARGET block, not block 0."""
    merges = tmp_path / "_pending_merges.md"
    src_a1 = tmp_path / "feedback_alpha_a.md"
    src_b1 = tmp_path / "feedback_alpha_b.md"
    src_a2 = tmp_path / "feedback_beta_a.md"
    src_b2 = tmp_path / "feedback_beta_b.md"
    for p, n in [
        (src_a1, "alpha_a"),
        (src_b1, "alpha_b"),
        (src_a2, "beta_a"),
        (src_b2, "beta_b"),
    ]:
        _write_source(p, name=n)

    # Block #1 — alpha pair.
    write_pending_merge(
        merges,
        merge_target_name="alpha-merged",
        sources=[str(src_a1), str(src_b1)],
        rationale="alpha",
        draft_merged_body="alpha body",
        confidence=0.9, store=_wiki_store(merges.parent),
    )
    # Block #2 — beta pair. The bug returned block 0 (alpha) regardless
    # of which id was resolved; this test resolves beta and asserts the
    # response carries the beta block.
    block2 = write_pending_merge(
        merges,
        merge_target_name="beta-merged",
        sources=[str(src_a2), str(src_b2)],
        rationale="beta",
        draft_merged_body="beta body",
        confidence=0.9, store=_wiki_store(merges.parent),
    )

    # Recover beta's id by re-parsing.
    from athenaeum.pending_merges import parse_pending_merges

    pms = parse_pending_merges(merges)
    beta_id = next(pm.id for pm in pms if pm.merge_target_name == "beta-merged")

    result = resolve_merge(
        merges, beta_id, "reject", note="not a merge", store=_wiki_store(merges.parent)
    )

    assert result["ok"] is True, result
    rb = result["resolved_block"]
    assert rb is not None
    assert "beta-merged" in rb, f"resolved_block names wrong target: {rb!r}"
    assert "alpha-merged" not in rb
    assert "- [x]" in rb
    assert "**Decision**: reject" in rb
    # Sanity: the original beta block text appears in the rewritten one.
    assert block2.splitlines()[0] in rb


def test_resolve_merge_reject_warns_when_source_a_missing(tmp_path: Path) -> None:
    """reject path: source A gone → ok=True with warning, not silent success.

    Ported from the pre-athenaeum#715 ``refines_write_failed`` assertion — the
    write target changed (``merge_rejected_with:`` instead of ``refines:``,
    issue athenaeum#715) but the warning-on-missing-source-A behavior and its
    "merge will re-propose" semantics are unchanged.
    """
    merges = tmp_path / "_pending_merges.md"
    # Note: source A path is never created on disk.
    src_a = tmp_path / "feedback_missing_a.md"
    src_b = tmp_path / "feedback_present_b.md"
    _write_source(src_b, name="present_b")

    write_pending_merge(
        merges,
        merge_target_name="ghost-merge",
        sources=[str(src_a), str(src_b)],
        rationale="ghost",
        draft_merged_body="ghost body",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id

    result = resolve_merge(merges, pm_id, "reject", store=_wiki_store(merges.parent))

    assert result["ok"] is True, result
    assert "warning" in result, f"expected warning field, got {result}"
    assert "merge_rejection_write_failed" in result["warning"]
    assert "re-propose on next run" in result["warning"]
    # Checkbox still flipped — half-progress is useful.
    new_text = merges.read_text(encoding="utf-8")
    assert "- [x]" in new_text
    assert "**Decision**: reject" in new_text


def test_resolve_merge_reject_uses_source_b_frontmatter_name(tmp_path: Path) -> None:
    """merge_rejected_with: declaration must use source B's frontmatter name, not stem.

    Ported from the pre-athenaeum#715 ``refines:`` version of this test — same
    name-vs-stem coverage, new field.
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_a_side.md"
    # Filename stem ('weird-stem') differs from frontmatter name.
    src_b = tmp_path / "feedback_weird-stem.md"
    _write_source(src_a, name="a_side")
    _write_source(src_b, name="real-canonical-name")

    write_pending_merge(
        merges,
        merge_target_name="canonical-merge",
        sources=[str(src_a), str(src_b)],
        rationale="r",
        draft_merged_body="b",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id

    result = resolve_merge(merges, pm_id, "reject", store=_wiki_store(merges.parent))
    assert result["ok"] is True
    assert "warning" not in result

    meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    rejected_with = meta.get("merge_rejected_with")
    assert isinstance(rejected_with, list)
    assert "real-canonical-name" in rejected_with, rejected_with
    # The filename stem should NOT be the declared value.
    assert "weird-stem" not in rejected_with


def test_resolve_merge_reject_writes_no_refines(tmp_path: Path) -> None:
    """athenaeum#715 criterion: a rejection must NEVER write refines: anywhere.

    Asserting only the presence of ``merge_rejected_with:`` is not enough —
    the whole point of the fix is that the OLD fabricated-relationship
    write no longer happens, on either source.
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_a.md"
    src_b = tmp_path / "feedback_b.md"
    _write_source(src_a, name="a")
    _write_source(src_b, name="b")

    write_pending_merge(
        merges,
        merge_target_name="no-refines-merge",
        sources=[str(src_a), str(src_b)],
        rationale="r",
        draft_merged_body="draft",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id
    result = resolve_merge(merges, pm_id, "reject", store=_wiki_store(merges.parent))
    assert result["ok"] is True

    a_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    b_meta, _ = parse_frontmatter(src_b.read_text(encoding="utf-8"))
    assert "refines" not in a_meta, a_meta
    assert "refines" not in b_meta, b_meta
    # And the honest field landed on source A, naming source B.
    assert a_meta.get("merge_rejected_with") == ["b"]


def test_resolve_merge_reject_writes_both_pages(tmp_path: Path) -> None:
    """athenaeum#2546 AC1: reject stamps merge_rejected_with on BOTH sources.

    athenaeum#715 only stamped source A (naming B) -- sufficient for
    declared_relationship's "either side" check, but not enough for a
    later fold: if A is the one folded away, B needs its OWN copy of the
    link to carry forward (see test_fold_carries_both_sides_merge_rejected_with).
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_a.md"
    src_b = tmp_path / "feedback_b.md"
    _write_source(src_a, name="a")
    _write_source(src_b, name="b")

    write_pending_merge(
        merges,
        merge_target_name="both-sides-merge",
        sources=[str(src_a), str(src_b)],
        rationale="r",
        draft_merged_body="draft",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id
    result = resolve_merge(merges, pm_id, "reject", store=_wiki_store(merges.parent))
    assert result["ok"] is True
    assert "warning" not in result

    a_meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    b_meta, _ = parse_frontmatter(src_b.read_text(encoding="utf-8"))
    assert a_meta.get("merge_rejected_with") == ["b"]
    assert b_meta.get("merge_rejected_with") == ["a"]


def test_resolve_merge_reject_is_idempotent(tmp_path: Path) -> None:
    """Rejecting the same pair twice must not duplicate the entry."""
    src_a = tmp_path / "feedback_a.md"
    src_b = tmp_path / "feedback_b.md"
    _write_source(src_a, name="a")
    _write_source(src_b, name="b")

    from athenaeum.merge_resolution import _add_merge_rejection_declaration

    assert _add_merge_rejection_declaration(src_a, "b") is True
    assert _add_merge_rejection_declaration(src_a, "b") is False

    meta, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    assert meta.get("merge_rejected_with") == ["b"]


def test_resolve_merge_approve_fails_when_target_exists(tmp_path: Path) -> None:
    """approve must not overwrite an existing wiki/<slug>.md."""
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_x.md"
    src_b = tmp_path / "feedback_y.md"
    _write_source(src_a, name="x")
    _write_source(src_b, name="y")

    write_pending_merge(
        merges,
        merge_target_name="existing-name",
        sources=[str(src_a), str(src_b)],
        rationale="r",
        draft_merged_body="draft",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id

    # Pre-create the target wiki entry.
    target = tmp_path / "existing-name.md"
    target.write_text("PRE-EXISTING\n", encoding="utf-8")

    result = resolve_merge(merges, pm_id, "approve", store=_wiki_store(merges.parent))

    assert result["ok"] is False
    assert result["error_code"] == "target_exists"
    assert "already exists" in result["message"]
    # Wiki target untouched.
    assert target.read_text(encoding="utf-8") == "PRE-EXISTING\n"
    # Checkbox still unchecked — merge remains pending.
    md = merges.read_text(encoding="utf-8")
    assert "- [ ]" in md
    assert "- [x]" not in md
    assert "**Decision**:" not in md


def test_split_blocks_ignores_fenced_frontmatter_and_subheadings(
    tmp_path: Path,
) -> None:
    """Draft bodies with embedded ``---`` frontmatter and ``## `` headings
    must round-trip intact — not get truncated by ``split_merge_blocks``
    mistaking their contents for real block/paragraph delimiters
    (issue athenaeum#289).
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_fence_a.md"
    src_b = tmp_path / "feedback_fence_b.md"
    _write_source(src_a, name="fence_a")
    _write_source(src_b, name="fence_b")

    draft_body = (
        "---\n"
        "uid: abc123\n"
        "name: fenced-merge\n"
        "---\n"
        "\n"
        "## A markdown subheading\n"
        "\n"
        "Body content that must survive the round-trip.\n"
        "\n"
        "## Another subheading\n"
        "\n"
        "More content after the second heading."
    )

    write_pending_merge(
        merges,
        merge_target_name="fenced-merge",
        sources=[str(src_a), str(src_b)],
        rationale="has embedded frontmatter and subheadings",
        draft_merged_body=draft_body,
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )

    from athenaeum.pending_merges import list_pending_merges, parse_pending_merges

    pms = parse_pending_merges(merges)
    assert len(pms) == 1
    assert pms[0].draft_merged_body == draft_body

    listed = list_pending_merges(merges)
    assert len(listed) == 1
    assert listed[0]["draft_merged_body"] == draft_body

    pm_id = pms[0].id
    result = resolve_merge(merges, pm_id, "approve", store=_wiki_store(merges.parent))
    assert result["ok"] is True, result

    target = tmp_path / "fenced-merge.md"
    assert target.read_text(encoding="utf-8") == draft_body


def test_split_blocks_fenced_draft_followed_by_second_block(tmp_path: Path) -> None:
    """Realistic production shape: a fenced draft with embedded ``---``
    and ``## `` content, immediately followed by another ``## Merge:``
    block (``write_pending_merge`` always separates entries with
    ``\\n\\n---\\n\\n``). Both blocks must parse correctly and
    independently — the first block's fenced content must not bleed
    into the second, and the second must not be lost (Quine review of
    PR athenaeum#291, issue athenaeum#289).
    """
    merges = tmp_path / "_pending_merges.md"
    src_a1 = tmp_path / "feedback_first_a.md"
    src_b1 = tmp_path / "feedback_first_b.md"
    src_a2 = tmp_path / "feedback_second_a.md"
    src_b2 = tmp_path / "feedback_second_b.md"
    for p, n in [
        (src_a1, "first_a"),
        (src_b1, "first_b"),
        (src_a2, "second_a"),
        (src_b2, "second_b"),
    ]:
        _write_source(p, name=n)

    first_draft = (
        "---\n"
        "uid: fenced-first\n"
        "---\n"
        "\n"
        "## Embedded subheading\n"
        "\n"
        "Fenced content for the first block."
    )
    second_draft = "Plain draft body for the second block."

    write_pending_merge(
        merges,
        merge_target_name="fenced-first",
        sources=[str(src_a1), str(src_b1)],
        rationale="first block has embedded frontmatter and a subheading",
        draft_merged_body=first_draft,
        confidence=0.8,
        store=_wiki_store(merges.parent),
    )
    write_pending_merge(
        merges,
        merge_target_name="plain-second",
        sources=[str(src_a2), str(src_b2)],
        rationale="second block is a plain trailing merge",
        draft_merged_body=second_draft,
        confidence=0.7,
        store=_wiki_store(merges.parent),
    )

    from athenaeum.pending_merges import list_pending_merges, parse_pending_merges

    pms = parse_pending_merges(merges)
    assert len(pms) == 2
    by_name = {pm.merge_target_name: pm for pm in pms}
    assert set(by_name) == {"fenced-first", "plain-second"}
    assert by_name["fenced-first"].draft_merged_body == first_draft
    assert by_name["plain-second"].draft_merged_body == second_draft

    listed = {item["merge_target_name"]: item for item in list_pending_merges(merges)}
    assert len(listed) == 2
    assert listed["fenced-first"]["draft_merged_body"] == first_draft
    assert listed["plain-second"]["draft_merged_body"] == second_draft


def test_split_blocks_recovers_from_unclosed_fence_before_next_block(
    tmp_path: Path,
) -> None:
    """A malformed block whose ```markdown fence is never closed must not
    silently swallow the next well-formed block. Content of the
    malformed block can still be imperfect — the point is the second
    block is not lost (Quine review of PR athenaeum#291, issue athenaeum#289).
    """
    merges = tmp_path / "_pending_merges.md"
    text = (
        "# Pending Merges\n\n"
        '## [2026-01-01] Merge: "malformed-a"\n'
        "- [ ] Approve this merge? Sources: a, b\n\n"
        "**Rationale**: malformed, fence never closes\n"
        "**Sources**:\n"
        "- a\n"
        "- b\n"
        "**Confidence**: 0.50\n"
        "**Draft**:\n"
        "```markdown\n"
        "unterminated draft body\n"
        "\n"
        "---\n\n"
        '## [2026-01-02] Merge: "well-formed-b"\n'
        "- [ ] Approve this merge? Sources: c, d\n\n"
        "**Rationale**: well-formed, must still be recognized\n"
        "**Sources**:\n"
        "- c\n"
        "- d\n"
        "**Confidence**: 0.90\n"
        "**Draft**:\n"
        "```markdown\n"
        "well-formed body\n"
        "```\n"
    )
    merges.write_text(text, encoding="utf-8")

    from athenaeum.pending_merges import parse_pending_merges, split_merge_blocks

    blocks = split_merge_blocks(text)
    assert len(blocks) == 2, f"expected 2 blocks, got {len(blocks)}: {blocks}"
    assert 'Merge: "malformed-a"' in blocks[0]
    assert 'Merge: "well-formed-b"' in blocks[1]
    assert "malformed-a" not in blocks[1]

    pms = parse_pending_merges(merges)
    assert len(pms) == 2
    by_name = {pm.merge_target_name: pm for pm in pms}
    assert set(by_name) == {"malformed-a", "well-formed-b"}
    assert by_name["well-formed-b"].draft_merged_body == "well-formed body"


def test_ingest_resolved_merges_archives_and_is_idempotent(tmp_path: Path) -> None:
    """Issue athenaeum#299: resolved blocks move to the archive on first run; a
    second run with no new resolutions is a no-op (mirrors
    ``answer_ingest.ingest_answers``'s idempotency contract).
    """
    from athenaeum.pending_merges import ingest_resolved_merges

    merges = tmp_path / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-05-29] Merge: "resolved-one"\n'
        "- [x] Approve this merge? Sources: a, b\n\n"
        "**Rationale**: r\n**Sources**:\n- a\n- b\n"
        "**Confidence**: 0.90\n**Draft**:\n```markdown\nbody\n```\n\n"
        "**Decision**: approve\n\n"
        "---\n\n"
        '## [2026-06-01] Merge: "still-open"\n'
        "- [ ] Approve this merge? Sources: c, d\n\n"
        "**Rationale**: r2\n**Sources**:\n- c\n- d\n"
        "**Confidence**: 0.80\n**Draft**:\n```markdown\nbody2\n```\n",
        encoding="utf-8",
    )

    count = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))
    assert count == 1

    primary = merges.read_text(encoding="utf-8")
    assert "resolved-one" not in primary
    assert "still-open" in primary

    archive = tmp_path / "_pending_merges_archive.md"
    assert archive.exists()
    assert "resolved-one" in archive.read_text(encoding="utf-8")

    # Idempotent: re-running with nothing newly resolved archives nothing.
    count_again = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))
    assert count_again == 0
    assert "still-open" in merges.read_text(encoding="utf-8")


def test_ingest_resolved_merges_archives_rejected_block_with_note(
    tmp_path: Path,
) -> None:
    """A ``reject``-resolved block (with a **Note**:) archives the same way
    as an ``approve``-resolved one — the prior test only exercised approve.
    """
    from athenaeum.pending_merges import ingest_resolved_merges

    merges = tmp_path / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-05-29] Merge: "rejected-one"\n'
        "- [x] Approve this merge? Sources: a, b\n\n"
        "**Rationale**: r\n**Sources**:\n- a\n- b\n"
        "**Confidence**: 0.90\n**Draft**:\n```markdown\nbody\n```\n\n"
        "**Decision**: reject\n"
        "**Note**: duplicate of an unrelated topic\n",
        encoding="utf-8",
    )

    count = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))
    assert count == 1
    assert "rejected-one" not in merges.read_text(encoding="utf-8")

    archived = (tmp_path / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "rejected-one" in archived
    assert "**Decision**: reject" in archived
    assert "duplicate of an unrelated topic" in archived


def test_ingest_resolved_merges_newest_archived_first(tmp_path: Path) -> None:
    """A second run's newly-archived block is prepended above the first
    run's archived block — the archive's documented newest-first contract.
    """
    from athenaeum.pending_merges import ingest_resolved_merges

    merges = tmp_path / "_pending_merges.md"
    archive = tmp_path / "_pending_merges_archive.md"

    def _resolved_block(name: str) -> str:
        return (
            f'## [2026-05-29] Merge: "{name}"\n'
            "- [x] Approve this merge? Sources: a, b\n\n"
            "**Rationale**: r\n**Sources**:\n- a\n- b\n"
            "**Confidence**: 0.90\n**Draft**:\n```markdown\nbody\n```\n\n"
            "**Decision**: approve\n"
        )

    merges.write_text("# Pending Merges\n\n" + _resolved_block("first-round") + "\n")
    assert ingest_resolved_merges(merges, store=_wiki_store(merges.parent)) == 1

    merges.write_text("# Pending Merges\n\n" + _resolved_block("second-round") + "\n")
    assert ingest_resolved_merges(merges, store=_wiki_store(merges.parent)) == 1

    archived_text = archive.read_text(encoding="utf-8")
    assert archived_text.index("second-round") < archived_text.index("first-round")


def test_resolve_merge_then_ingest_end_to_end(tmp_path: Path) -> None:
    """Real producer→consumer contract: ``resolve_merge``'s own
    ``_rewrite_block_resolved`` output (not a hand-crafted approximation)
    must be exactly what ``ingest_resolved_merges`` recognizes as resolved.
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_e2e_a.md"
    src_b = tmp_path / "feedback_e2e_b.md"
    _write_source(src_a, name="e2e_a")
    _write_source(src_b, name="e2e_b")

    write_pending_merge(
        merges,
        merge_target_name="e2e-merge",
        sources=[str(src_a), str(src_b)],
        rationale="end to end",
        draft_merged_body="Merged body.",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    pm_id = parse_pending_merges(merges)[0].id
    result = resolve_merge(merges, pm_id, "approve", store=_wiki_store(merges.parent))
    assert result["ok"] is True, result

    from athenaeum.pending_merges import ingest_resolved_merges

    count = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))
    assert count == 1
    assert "e2e-merge" not in merges.read_text(encoding="utf-8")
    archive = tmp_path / "_pending_merges_archive.md"
    assert "e2e-merge" in archive.read_text(encoding="utf-8")


def test_scan_fence_state_transitions() -> None:
    """``_scan_fence_state`` is the single source of truth for fence
    open/close transitions, used identically by ``split_merge_blocks`` and
    ``parse_merge_block`` (issue athenaeum#292).
    """
    from athenaeum.pending_merges import _scan_fence_state

    assert _scan_fence_state("plain text", 0) == 0
    assert _scan_fence_state("```markdown", 0) == 3
    assert _scan_fence_state("still open", 3) == 3
    assert _scan_fence_state("```", 3) == 0
    # A four-backtick opener requires a four-backtick closer.
    assert _scan_fence_state("````markdown", 0) == 4
    assert _scan_fence_state("```", 4) == 4
    assert _scan_fence_state("````", 4) == 0


def test_split_blocks_nested_fence_of_different_length_survives(
    tmp_path: Path,
) -> None:
    """A Draft body that embeds its own fenced snippet (e.g. documenting
    a shell command) must not have that inner fence mistaken for the
    outer ```markdown fence's closer, as long as the inner fence uses a
    different backtick-run length — the documented convention (athenaeum#292).
    This pins the convention's round-trip behavior post-refactor; the
    athenaeum#292 deliverable itself is the shared helper (previous test) that
    keeps ``split_merge_blocks``/``parse_merge_block`` from re-diverging, not new
    nesting capability — exact-length closing already tolerated a
    different-length nested fence before this refactor.
    """
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "feedback_nested_a.md"
    src_b = tmp_path / "feedback_nested_b.md"
    _write_source(src_a, name="nested_a")
    _write_source(src_b, name="nested_b")

    draft_body = (
        "Run this to check status:\n"
        "\n"
        "````bash\n"
        "echo done\n"
        "````\n"
        "\n"
        "More content after the nested fence."
    )

    write_pending_merge(
        merges,
        merge_target_name="nested-fence-merge",
        sources=[str(src_a), str(src_b)],
        rationale="draft embeds a four-backtick fenced snippet",
        draft_merged_body=draft_body,
        confidence=0.85,
        store=_wiki_store(merges.parent),
    )

    from athenaeum.pending_merges import list_pending_merges, parse_pending_merges

    pms = parse_pending_merges(merges)
    assert len(pms) == 1
    assert pms[0].draft_merged_body == draft_body

    listed = list_pending_merges(merges)
    assert len(listed) == 1
    assert listed[0]["draft_merged_body"] == draft_body

    pm_id = pms[0].id
    result = resolve_merge(merges, pm_id, "approve", store=_wiki_store(merges.parent))
    assert result["ok"] is True, result

    target = tmp_path / "nested-fence-merge.md"
    assert target.read_text(encoding="utf-8") == draft_body


# ---------------------------------------------------------------------------
# issue athenaeum#394 — _pending_merges.md regrew to 13MB + ~30K malformed-header
# warnings/run because a merge draft copied a source body verbatim (via
# athenaeum.merge.synthesize_body), and that body contained a bare three-
# backtick code fence. Under the old three-backtick outer ```markdown fence
# the inner fence closed the outer one prematurely, leaking the draft's
# ``## From `<scope>/<file>` `` subsections out as bogus top-level blocks the
# reader rejected as malformed and could never archive — so orphan fragments
# accreted forever and flooded stderr. (Regression of the athenaeum#299/#303 fix.)
# ---------------------------------------------------------------------------

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_render_block_outer_fence_outgrows_inner_code_fence() -> None:
    """The writer picks a ```markdown fence longer than any backtick run in
    the draft body, so a bare three-backtick code fence inside the body can
    never close the outer fence (issue athenaeum#394)."""
    from athenaeum.pending_merges import render_block

    draft_body = "Intro paragraph.\n\n```\nnpm test\n```\n\nOutro paragraph."
    block = render_block(
        merge_target_name="fence-in-body",
        sources=["/k/user/a.md", "/k/user/b.md"],
        rationale="body copies a source that contains a bare ``` fence",
        draft_merged_body=draft_body,
        confidence=0.9,
        created_at="2026-07-19",
    )
    # A four-backtick outer fence wraps the three-backtick inner one.
    assert "````markdown" in block
    assert "```markdown" not in block.replace("````markdown", "")


def test_render_block_round_trips_draft_with_inner_code_fence() -> None:
    """A draft body containing a bare three-backtick fence must survive the
    write -> split_merge_blocks -> parse_merge_block round-trip byte-for-byte, and must
    NOT leak its ``## From`` subsections as extra blocks (issue athenaeum#394)."""
    from athenaeum.merge import synthesize_body
    from athenaeum.pending_merges import parse_merge_block, render_block, split_merge_blocks

    # Exactly the shape synthesize_body emits: `## From` subsections whose
    # content copies a source body that includes a bare ``` code fence.
    draft_body = synthesize_body(
        [
            ("user", "alice.md", "Alice is a PM.\n\nRun:\n```\nnpm test\n```\n\nMore."),
            ("user", "bob.md", "Bob is an engineer."),
        ]
    )
    assert "## From `user/alice.md`" in draft_body
    assert "## From `user/bob.md`" in draft_body

    block = render_block(
        merge_target_name="alice",
        sources=["/k/user/alice.md", "/k/user/bob.md"],
        rationale="same person",
        draft_merged_body=draft_body,
        confidence=0.9,
        created_at="2026-07-19",
    )
    text = "# Pending Merges\n\n" + block + "\n"

    blocks = split_merge_blocks(text)
    assert len(blocks) == 1, f"draft leaked into extra blocks: {blocks}"
    parsed = parse_merge_block(blocks[0])
    assert parsed is not None
    assert parsed.merge_target_name == "alice"
    # render_block rstrips / parse_merge_block strips trailing newlines (existing
    # behavior); the point here is the body content survives intact and the
    # `## From` subsections are NOT leaked out as separate blocks.
    assert parsed.draft_merged_body == draft_body.strip("\n")
    assert "## From `user/bob.md`" in parsed.draft_merged_body


def test_split_blocks_reabsorbs_leaked_from_subsections(caplog) -> None:
    """A legacy block written with the old three-backtick fence, whose draft
    leaked its ``## From`` subsections, must parse as ONE block with no
    "malformed header" warning — the leaked subsections are re-absorbed as
    content, not sprayed as bogus blocks (issue athenaeum#394)."""
    import logging

    from athenaeum.pending_merges import parse_pending_merges, split_merge_blocks

    # Old-writer output: three-backtick outer fence, three-backtick inner fence.
    legacy = (
        "# Pending Merges\n\n"
        '## [2026-06-01] Merge: "alice"\n'
        "- [ ] Approve this merge? Sources: a, b\n\n"
        "**Rationale**: same person\n"
        "**Sources**:\n"
        "- /k/user/a.md\n"
        "- /k/user/b.md\n"
        "**Confidence**: 0.92\n"
        "**Draft**:\n"
        "```markdown\n"
        "## From `user/a.md`\n\n"
        "Alice is a PM.\n\n"
        "```\n"  # <-- bare inner fence prematurely closes the outer fence
        "npm test\n"
        "```\n\n"
        "## From `user/b.md`\n\n"  # <-- would have leaked as a bogus block
        "Alice owns the roadmap.\n"
        "```\n"
    )

    with caplog.at_level(logging.WARNING, logger="athenaeum.pending_merges"):
        blocks = split_merge_blocks(legacy)
    first_lines = [b.splitlines()[0] for b in blocks]
    assert first_lines == ['## [2026-06-01] Merge: "alice"'], first_lines
    assert not any("malformed header" in rec.getMessage() for rec in caplog.records), [
        r.getMessage() for r in caplog.records
    ]

    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "_pending_merges.md"
        p.write_text(legacy, encoding="utf-8")
        pms = parse_pending_merges(p)
        assert [pm.merge_target_name for pm in pms] == ["alice"]


def test_ingest_resolved_merges_drains_orphan_fragments_from_fixture(
    tmp_path: Path, caplog
) -> None:
    """Running ``ingest-merges`` against the regressed live-sidecar fixture
    drains the accreted orphan ``## From`` fragments, keeps the still-valid
    unresolved merge proposals, is idempotent, and emits no malformed-header
    flood (issue athenaeum#394 acceptance criteria)."""
    import logging

    from athenaeum.pending_merges import (
        ingest_resolved_merges,
        parse_pending_merges,
    )

    fixture = (FIXTURES_DIR / "pending_merges_regressed.md").read_text(encoding="utf-8")
    merges = tmp_path / "_pending_merges.md"
    merges.write_text(fixture, encoding="utf-8")

    before_from = fixture.count("## From")
    assert before_from >= 4  # valid subsections + accreted orphans

    with caplog.at_level(logging.WARNING, logger="athenaeum.pending_merges"):
        # RUN 1 — compaction pass
        archived = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))

    assert archived == 0  # nothing was resolved this run
    after1 = merges.read_text(encoding="utf-8")
    assert len(after1) < len(fixture), "sidecar did not shrink"

    # The two still-valid unresolved proposals survive; the standalone orphan
    # fragments are drained.
    pms = parse_pending_merges(merges)
    assert {pm.merge_target_name for pm in pms} == {"alice-pm", "bob-eng"}
    assert "user_carol_orphan" not in after1

    # No "malformed header" flood while draining.
    assert not any("malformed header" in rec.getMessage() for rec in caplog.records), [
        r.getMessage() for r in caplog.records
    ]

    # Idempotent: a second run makes no further change.
    archived2 = ingest_resolved_merges(merges, store=_wiki_store(merges.parent))  # RUN 2
    assert archived2 == 0
    assert merges.read_text(encoding="utf-8") == after1


def test_write_kind_round_trips(tmp_path: Path) -> None:
    """Issue athenaeum#421: write_kind persists and round-trips through the parser."""
    from athenaeum.pending_merges import list_pending_merges, parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    # athenaeum#748: write_kind is derived from whether the target slug exists,
    # so the canonical page must be present for a fold-into-existing to persist.
    (tmp_path / "folded-topic.md").write_text(
        "---\nname: folded-topic\n---\nbody\n", encoding="utf-8"
    )
    write_pending_merge(
        merges,
        merge_target_name="folded-topic",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=_wiki_store(merges.parent),
    )
    parsed = parse_pending_merges(merges)
    assert len(parsed) == 1
    assert parsed[0].write_kind == "fold-into-existing"
    assert list_pending_merges(merges)[0]["write_kind"] == "fold-into-existing"


def test_write_kind_defaults_to_create_merged(tmp_path: Path) -> None:
    """Issue athenaeum#421: a proposal written without write_kind defaults to create-merged."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="fresh-topic",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    assert parse_pending_merges(merges)[0].write_kind == "create-merged"


def test_display_name_omitted_renders_byte_identical_block() -> None:
    """Issue athenaeum#1170 code review: display_name=None (the default, and
    every pre-athenaeum#1170 caller) must render byte-identically to before
    the parameter existed."""
    from athenaeum.pending_merges import render_block

    kwargs = dict(
        merge_target_name="acme",
        sources=["a.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
    )
    assert render_block(**kwargs) == render_block(display_name=None, **kwargs)
    assert "**Display name**" not in render_block(**kwargs)


def test_display_name_round_trips(tmp_path: Path) -> None:
    """Issue athenaeum#1170 code review: display_name persists and round-trips
    through the parser, independent of merge_target_name."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="47f5ac89-john-sechrest",
        display_name="John Sechrest",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    parsed = parse_pending_merges(merges)
    assert len(parsed) == 1
    assert parsed[0].merge_target_name == "47f5ac89-john-sechrest"
    assert parsed[0].display_name == "John Sechrest"


def test_display_name_defaults_to_empty_string(tmp_path: Path) -> None:
    """Issue athenaeum#1170 code review: a block written without display_name
    (every pre-athenaeum#1170 block) parses with the empty-string default,
    never None -- so merge_to_rich's `pm.display_name or pm.merge_target_name`
    fallback triggers correctly."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="fresh-topic",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    assert parse_pending_merges(merges)[0].display_name == ""


def test_display_name_overrides_the_phrased_question(tmp_path: Path) -> None:
    """Issue athenaeum#1170 code review: merge_to_rich's phrased `question`
    (decisions.py's whole reason for existing -- "a proposal shown as
    merge_target_name=28e56467-... is undecidable") must use display_name,
    never the bare merge_target_name, when the two differ. Proves the fix
    at the source: a caller passing a machine-shaped merge_target_name
    (the exact shape athenaeum.name_collisions passes for an
    entity-template canonical page) still asks a human-readable question."""
    from athenaeum.decisions import merge_to_rich
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="47f5ac89-john-sechrest",
        display_name="John Sechrest",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="body",
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )
    pm = parse_pending_merges(merges)[0]
    rich = merge_to_rich(pm)
    assert "John Sechrest" in rich["question"]
    assert "47f5ac89-john-sechrest" not in rich["question"]
    # merge_target_name itself (the dict key, distinct from the phrased
    # question) is UNCHANGED -- still the mechanical slug-derivation value.
    assert rich["merge_target_name"] == "47f5ac89-john-sechrest"


def test_pre_421_block_without_write_kind_parses_as_create_merged(
    tmp_path: Path,
) -> None:
    """Issue athenaeum#421: a legacy block missing the Write kind line defaults cleanly."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-01-01] Merge: "legacy-topic"\n'
        "- [ ] Approve this merge? Sources: a.md, b.md\n\n"
        "**Rationale**: r\n"
        "**Sources**:\n"
        "- a.md\n"
        "- b.md\n"
        "**Confidence**: 0.90\n"
        "**Draft**:\n"
        "```markdown\n"
        "body\n"
        "```\n",
        encoding="utf-8",
    )
    parsed = parse_pending_merges(merges)
    assert len(parsed) == 1
    assert parsed[0].write_kind == "create-merged"


def test_block_with_confidence_line_parses_it(tmp_path: Path) -> None:
    """Issue athenaeum#715 cut-over: the ~430 live proposals written by the now-
    retired old detector all carry a ``**Confidence**:`` line — the grammar
    must keep reading it (read-and-ignore is the documented migration
    strategy; no live-store rewrite is required or performed)."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-01-01] Merge: "legacy-topic"\n'
        "- [ ] Approve this merge? Sources: a.md, b.md\n\n"
        "**Rationale**: r\n"
        "**Write kind**: create-merged\n"
        "**Sources**:\n"
        "- a.md\n"
        "- b.md\n"
        "**Confidence**: 0.84\n"
        "**Draft**:\n"
        "```markdown\n"
        "body\n"
        "```\n",
        encoding="utf-8",
    )
    parsed = parse_pending_merges(merges)
    assert len(parsed) == 1
    assert parsed[0].confidence == pytest.approx(0.84)


def test_post_cutover_block_without_confidence_line_parses_cleanly(
    tmp_path: Path,
) -> None:
    """Issue athenaeum#715 cut-over: the comparator's ``duplicate`` verdict never
    writes to ``_pending_merges.md`` at all (it writes fold evidence — see
    ``athenaeum.verdict_effects``), so no NEW block will ever carry a
    ``**Confidence**:`` line going forward. A hand-authored or otherwise
    Confidence-less block (e.g. via ``athenaeum decisions propose-fold``) must
    still parse cleanly with no line to read — the grammar tolerates the
    field being present (legacy data, above) OR absent (everything from now
    on), never requiring a live-store rewrite either way."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-01-01] Merge: "post-cutover-topic"\n'
        "- [ ] Approve this merge? Sources: a.md, b.md\n\n"
        "**Rationale**: r\n"
        "**Write kind**: create-merged\n"
        "**Sources**:\n"
        "- a.md\n"
        "- b.md\n"
        "**Draft**:\n"
        "```markdown\n"
        "body\n"
        "```\n",
        encoding="utf-8",
    )
    parsed = parse_pending_merges(merges)
    assert len(parsed) == 1
    assert parsed[0].confidence == 0.0
    assert parsed[0].write_kind == "create-merged"


# ---------------------------------------------------------------------------
# attach-as-subpage (issue athenaeum#2539): the third merge verdict besides
# approve/reject. Folds nothing, tombstones nothing — sets the first-class
# parent/child relation (athenaeum.page_relations) between the proposal's
# target and its other source instead.
# ---------------------------------------------------------------------------


def _write_uid_page(
    path: Path,
    *,
    uid: str,
    name: str,
    body: str = "body\n",
    parent: str | None = None,
    retired: bool = False,
) -> None:
    lines = ["---", f"uid: {uid}", f"name: {name}", "type: reference"]
    if parent is not None:
        lines.append(f"parent: {parent}")
    if retired:
        lines.append("retired: true")
    lines.append("---")
    lines.append(body)
    path.write_text("\n".join(lines), encoding="utf-8")


def _queue_attach_proposal(
    tmp_path: Path,
    *,
    target_name: str = "Widget",
    target_uid: str = "widget-uid",
    child_name: str = "Gizmo",
    child_uid: str = "gizmo-uid",
    child_parent: str | None = None,
    target_retired: bool = False,
) -> tuple[Path, Path, Path, str]:
    """Write a target + child page and queue a fold-into-existing-shaped
    proposal naming the target. Returns ``(merges_path, target_path,
    child_path, merge_id)``."""
    from athenaeum.pending_merges import parse_pending_merges

    merges = tmp_path / "_pending_merges.md"
    target_path = tmp_path / "widget.md"
    child_path = tmp_path / "gizmo.md"
    _write_uid_page(target_path, uid=target_uid, name=target_name, retired=target_retired)
    _write_uid_page(child_path, uid=child_uid, name=child_name, parent=child_parent)

    write_pending_merge(
        merges,
        merge_target_name="widget",
        sources=[str(target_path), str(child_path)],
        rationale="athenaeum#2539 fixture",
        draft_merged_body=target_path.read_text(encoding="utf-8"),
        confidence=0.6,
        store=_wiki_store(merges.parent),
    )
    merge_id = parse_pending_merges(merges)[0].id
    return merges, target_path, child_path, merge_id


class TestResolveMergeAttachAsSubpage:
    """Issue athenaeum#2539: all eight acceptance criteria this verdict adds."""

    def test_accepted_through_resolve_merge(self, tmp_path: Path) -> None:
        """AC1: ``resolve_merge`` accepts the verdict directly (not just
        through the unified decision-answer path — see
        ``tests/test_decision_answers.py`` for that side)."""
        merges, _target, _child, merge_id = _queue_attach_proposal(tmp_path)

        result = resolve_merge(merges, merge_id, "attach-as-subpage", store=_wiki_store(tmp_path))

        assert result["ok"] is True, result
        assert result["error_code"] is None

    def test_sets_relation_without_folding_or_tombstoning(self, tmp_path: Path) -> None:
        """AC2: both pages stay active, the source gets ``parent:`` set to
        the target, no tombstone is written, and the proposal is no longer
        pending."""
        from athenaeum.models import is_tombstone
        from athenaeum.page_relations import read_relations
        from athenaeum.pending_merges import parse_pending_merges

        merges, target_path, child_path, merge_id = _queue_attach_proposal(tmp_path)

        result = resolve_merge(merges, merge_id, "attach-as-subpage", store=_wiki_store(tmp_path))
        assert result["ok"] is True, result

        target_meta, _ = parse_frontmatter(target_path.read_text(encoding="utf-8"))
        child_meta, _ = parse_frontmatter(child_path.read_text(encoding="utf-8"))

        assert not is_tombstone(target_meta)
        assert not is_tombstone(child_meta)
        assert child_meta.get("parent") == target_meta.get("uid")

        rel = read_relations(target_meta)
        assert any(c.uid == child_meta.get("uid") and c.via == "fold" for c in rel.children)

        # list_pending_merges only ever returns UNRESOLVED merges (by
        # design -- it is the open queue) -- parse_pending_merges reads
        # every block regardless of resolution, which is what "no longer
        # pending" actually needs to assert against.
        (pm,) = [p for p in parse_pending_merges(merges) if p.id == merge_id]
        assert pm.resolved is True
        assert pm.decision == "attach-as-subpage"

    @pytest.mark.parametrize(
        "child_parent, target_retired, expected_snippet",
        [
            ("some-other-uid", False, "already has a parent"),
            (None, True, "inactive"),
        ],
        ids=["source_already_has_a_parent", "target_is_inactive"],
    )
    def test_refused_relation_invariant_leaves_item_open(
        self,
        tmp_path: Path,
        child_parent: str | None,
        target_retired: bool,
        expected_snippet: str,
    ) -> None:
        """AC3: a broken relation invariant is refused with a reason, and
        the item stays pending -- the checkbox is never flipped."""
        from athenaeum.pending_merges import list_pending_merges

        merges, _target, _child, merge_id = _queue_attach_proposal(
            tmp_path,
            child_parent=child_parent,
            target_retired=target_retired,
        )

        result = resolve_merge(merges, merge_id, "attach-as-subpage", store=_wiki_store(tmp_path))

        assert result["ok"] is False
        assert expected_snippet in result["message"], result
        assert result["resolved_block"] is None

        (item,) = [m for m in list_pending_merges(merges) if m["id"] == merge_id]
        assert not item.get("resolved")

    def test_records_the_verdict_on_the_merge_provenance_ledger(self, tmp_path: Path) -> None:
        """AC7: the merge-provenance ledger records the attach verdict."""
        from athenaeum.merge_provenance import read_merge_provenance

        merges, _target, _child, merge_id = _queue_attach_proposal(tmp_path)

        result = resolve_merge(merges, merge_id, "attach-as-subpage", store=_wiki_store(tmp_path))
        assert result["ok"] is True, result

        records = read_merge_provenance(tmp_path, merge_id=merge_id)
        assert len(records) == 1
        assert records[0]["write_kind"] == "attach-as-subpage"


# ---------------------------------------------------------------------------
# Conflict injection (storage wave wb04, athenaeum#3252): every read-modify-write
# in the merge sidecar code replaces only the version it read, and on a lost race
# plans again against what the other writer left. Each test makes the first
# conditional write lose a race by editing the file just before it lands.
# ---------------------------------------------------------------------------


def _race(monkeypatch: pytest.MonkeyPatch, module: object, target: Path, mutate, *, nth: int = 1):
    """Run *mutate* just before the *nth* version-checked write to *target*."""
    from athenaeum import merge_resolution, pending_merges
    from athenaeum.storage import ANY

    # The queue records and the resolution routine each bind the one ``write_text``.
    sites = (
        [(pending_merges, "write_text"), (merge_resolution, "write_text")]
        if module is pending_merges
        else [(module, "_write_text")]
    )
    real = getattr(*sites[0])
    seen = {"n": 0}

    def racing(path: Path, text: str, *, expect=ANY):
        if Path(path) == target and expect is not ANY:
            seen["n"] += 1
            if seen["n"] == nth:
                mutate()
        return real(path, text, expect=expect)

    for owner, name in sites:
        monkeypatch.setattr(owner, name, racing)
    return seen


def _two_sources(wiki: Path, stem: str) -> list[str]:
    paths = []
    for suffix in ("a", "b"):
        path = wiki / f"{stem}-{suffix}.md"
        _write_source(path, name=f"{stem} {suffix}")
        paths.append(str(path))
    return paths


def _queue(merges: Path, wiki: Path, stem: str, body: str = "draft") -> None:
    write_pending_merge(
        merges,
        merge_target_name=f"{stem}-merged",
        sources=_two_sources(wiki, stem),
        rationale=stem,
        draft_merged_body=body,
        confidence=0.9,
        store=_wiki_store(merges.parent),
    )


def _names(merges: Path) -> set[str]:
    from athenaeum.pending_merges import parse_pending_merges

    return {pm.merge_target_name for pm in parse_pending_merges(merges)}


def test_write_pending_merge_replans_when_the_queue_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha")
    seen = _race(monkeypatch, pm, merges, lambda: _queue(merges, wiki, "zeta"))

    _queue(merges, wiki, "beta")

    assert _names(merges) == {"alpha-merged", "zeta-merged", "beta-merged"}
    assert seen["n"] >= 3  # the lost write, the racer's own, the retry


def test_resolve_merge_keeps_a_block_added_during_the_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha")
    merge_id = pm.parse_pending_merges(merges)[0].id
    _race(monkeypatch, pm, merges, lambda: _queue(merges, wiki, "zeta"))

    result = resolve_merge(merges, merge_id, "reject", store=_wiki_store(wiki))

    assert result["ok"] is True, result
    by_name = {p.merge_target_name: p for p in pm.parse_pending_merges(merges)}
    assert by_name["alpha-merged"].resolved is True
    assert by_name["zeta-merged"].resolved is False
    assert "alpha-merged" in result["resolved_block"]


def test_resolve_merge_leaves_a_block_another_writer_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha")
    merge_id = pm.parse_pending_merges(merges)[0].id

    def other_writer_resolves() -> None:
        merges.write_text(
            merges.read_text(encoding="utf-8").replace("- [ ]", "- [x]", 1), encoding="utf-8"
        )

    _race(monkeypatch, pm, merges, other_writer_resolves)

    result = resolve_merge(merges, merge_id, "reject", store=_wiki_store(wiki))

    assert result["ok"] is True, result
    assert [p.resolved for p in pm.parse_pending_merges(merges)] == [True]
    assert "**Decision**" not in merges.read_text(encoding="utf-8")


def test_ingest_resolved_merges_keeps_a_block_added_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha")
    resolve_merge(merges, pm.parse_pending_merges(merges)[0].id, "reject", store=_wiki_store(wiki))
    _race(monkeypatch, pm, merges, lambda: _queue(merges, wiki, "zeta"))

    assert pm.ingest_resolved_merges(merges, store=_wiki_store(merges.parent)) == 1

    assert _names(merges) == {"zeta-merged"}
    archive = (wiki / "_pending_merges_archive.md").read_text(encoding="utf-8")
    assert "alpha-merged" in archive


def test_archive_prepend_replans_when_the_archive_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    archive = tmp_path / "_pending_merges_archive.md"
    archive.write_text("# Archived Merges\n\nFIRST\n", encoding="utf-8")

    def other_writer_archives() -> None:
        archive.write_text("# Archived Merges\n\nSECOND\n\n---\n\nFIRST\n", encoding="utf-8")

    _race(monkeypatch, pm, archive, other_writer_archives)

    pm._prepend_archived(archive, "THIRD")

    text = archive.read_text(encoding="utf-8")
    assert text.index("THIRD") < text.index("SECOND") < text.index("FIRST")


def test_revalidate_and_withdraw_replan_when_the_queue_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha")
    _queue(merges, wiki, "beta")
    (wiki / "beta-a.md").unlink()  # beta now has a missing source: stale
    _race(monkeypatch, pm, merges, lambda: _queue(merges, wiki, "zeta"))

    result = pm.revalidate_pending_merges(merges, apply=True, store=_wiki_store(merges.parent))

    assert [r.merge_target_name for r in result.retired] == ["beta-merged"]
    assert _names(merges) == {"alpha-merged", "zeta-merged"}

    _race(monkeypatch, pm, merges, lambda: _queue(merges, wiki, "omega"))
    withdrawn = pm.withdraw_pending_merges_for_retired_pages(
        merges,
        [wiki / "alpha-a.md"],
        store=_wiki_store(merges.parent),
        reason="retired",
        apply=True,
    )

    assert [w.merge_target_name for w in withdrawn.withdrawn] == ["alpha-merged"]
    assert _names(merges) == {"zeta-merged", "omega-merged"}


def test_scrub_pending_merges_replans_when_the_queue_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm
    import athenaeum.pending_merges_pii as pii

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    merges = wiki / "_pending_merges.md"
    _queue(merges, wiki, "alpha", body="Reach Jane at jane@example.com today.")
    _race(
        monkeypatch,
        pii,
        merges,
        lambda: _queue(merges, wiki, "zeta", body="Also joe@example.com here."),
    )

    result = pii.scrub_pending_merges(merges, apply=True)

    assert result.applied is True
    assert len(result.scrubbed) == 2  # the retry scrubbed the racer's block too
    text = merges.read_text(encoding="utf-8")
    assert "jane@example.com" not in text and "joe@example.com" not in text
    assert _names(merges) == {"alpha-merged", "zeta-merged"}
    assert pm is not None


def test_inbound_link_rewrite_replans_when_the_page_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.merge_resolution as mr
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "linker.md"
    page.write_text("see [[old-thing]] now\n", encoding="utf-8")

    def other_writer_edits() -> None:
        page.write_text("see [[old-thing]] now\nand [[old-thing|again]]\n", encoding="utf-8")

    _race(monkeypatch, pm, page, other_writer_edits)
    details: list[dict[str, str]] = []

    n = mr.rewrite_inbound_wikilinks(
        _wiki_store(wiki),
        ["old-thing"],
        "canonical",
        touched=[],
        link_details=details,
    )

    assert n == 1
    assert page.read_text(encoding="utf-8") == "see [[canonical]] now\nand [[canonical|again]]\n"
    assert [d["to_slug"] for d in details] == ["canonical"]


def test_merge_rejection_declaration_replans_when_the_page_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.merge_resolution as mr
    import athenaeum.pending_merges as pm

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    page = wiki / "left.md"
    _write_source(page, name="left")

    def other_writer_edits() -> None:
        page.write_text(page.read_text(encoding="utf-8") + "EDITED\n", encoding="utf-8")

    _race(monkeypatch, pm, page, other_writer_edits)

    assert mr._add_merge_rejection_declaration(page, "right", wiki) is True

    meta, body = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert meta["merge_rejected_with"] == ["right"]
    assert "EDITED" in body


def _fold_fixture(tmp_path: Path) -> tuple[Path, Path, Path, Path, str]:
    from tests.conftest import init_git_repo

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    target = wiki / "existing-topic.md"
    target.write_text("---\nname: Existing Topic\ntype: concept\n---\nOLD\n", encoding="utf-8")
    src_a, src_b = wiki / "variant-a.md", wiki / "variant-b.md"
    for path, name in ((src_a, "Variant A"), (src_b, "Variant B")):
        path.write_text(f"---\nname: {name}\ntype: concept\n---\n{name} body\n", encoding="utf-8")
    init_git_repo(wiki)
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name="Existing Topic",
        sources=[str(src_a), str(src_b)],
        rationale="r",
        draft_merged_body="MERGED BODY\n",
        confidence=0.9,
        write_kind="fold-into-existing",
        store=_wiki_store(merges.parent),
    )
    from athenaeum.pending_merges import parse_pending_merges

    return wiki, target, src_a, merges, parse_pending_merges(merges)[0].id


def test_fold_refuses_when_the_target_changed_before_the_body_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.pending_merges as pm

    wiki, target, src_a, merges, merge_id = _fold_fixture(tmp_path)

    def other_writer_edits() -> None:
        target.write_text(target.read_text(encoding="utf-8") + "CONCURRENT\n", encoding="utf-8")

    _race(monkeypatch, pm, target, other_writer_edits)

    result = resolve_merge(merges, merge_id, "approve", store=_wiki_store(wiki))

    assert result["ok"] is False
    assert result["error_code"] == "fold_target_changed"
    text = target.read_text(encoding="utf-8")
    assert "CONCURRENT" in text and "MERGED BODY" not in text
    assert not is_tombstone(parse_frontmatter(src_a.read_text(encoding="utf-8"))[0])
    assert pm.parse_pending_merges(merges)[0].resolved is False


def test_fold_replans_aliases_and_tombstones_over_concurrent_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.merge_resolution as mr
    import athenaeum.pending_merges as pm

    wiki, target, src_a, merges, merge_id = _fold_fixture(tmp_path)

    def edit(path: Path, marker: str):
        def mutate() -> None:
            path.write_text(path.read_text(encoding="utf-8") + marker, encoding="utf-8")

        return mutate

    # The second version-checked write to the target is the alias merge; the first
    # one to the source is its tombstone.
    _race(monkeypatch, pm, target, edit(target, "EDIT-TARGET\n"), nth=2)
    real = pm.write_text
    _race_src = {"done": False}

    def racing_source(path: Path, text: str, *, expect=pm.ANY):
        if Path(path) == src_a and expect is not pm.ANY and not _race_src["done"]:
            _race_src["done"] = True
            edit(src_a, "EDIT-SOURCE\n")()
        return real(path, text, expect=expect)

    for owner in (pm, mr):
        monkeypatch.setattr(owner, "write_text", racing_source)

    result = resolve_merge(merges, merge_id, "approve", store=_wiki_store(wiki))

    assert result["ok"] is True, result
    target_meta, target_body = parse_frontmatter(target.read_text(encoding="utf-8"))
    assert "EDIT-TARGET" in target_body
    assert target_meta.get("aliases")
    source_meta, source_body = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    assert is_tombstone(source_meta)
    # athenaeum#3619: the page as it was when the race hit is what the undo area holds
    # (a second copy is taken, so the edit is never lost); the tree keeps the stub.
    assert source_body == ""
    from athenaeum.config_core import resolve_cache_dir

    entry = resolve_cache_dir(None) / "undo" / f"{source_meta['fold_body_undo']}.undo"
    assert b"EDIT-SOURCE" in entry.read_bytes()
