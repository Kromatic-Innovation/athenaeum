# SPDX-License-Identifier: Apache-2.0
"""Undo an applied page-recompile plan (issue athenaeum#2541, slice S5 of
athenaeum#2525).

One class per acceptance criterion, named for the criterion it proves --
the same shape ``tests/test_page_recompile_apply.py`` uses, with the same
helpers: plans are built through
:func:`athenaeum.page_recompile_plan.validate_plan` over a REAL
:func:`athenaeum.page_recompile.segment_page` result (so unit ids are never
hardcoded) and recorded with
:func:`athenaeum.page_recompile_plan.append_plan_record`, and every apply
runs the real :func:`athenaeum.page_recompile_apply.write_apply`. A model
call only ever happens for a merge group's verify step, through the same
stub-client pattern -- no network, no key.

**Most wikis in this module are a REAL git repository with a REAL pre-apply
commit**, which is what makes the git blob fallback readable once the undo-area copy
(athenaeum#3618, the first source) has aged out. ``TestUndoAreaOnEveryStoreKind``
covers a git store, a synced folder and a plain directory with the undo area alone.
``TestAC3ChangedPageQueuesADiff`` holds both controls for that -- the
positive one (the blob IS readable after the apply's own later snapshot
commit, which is what makes every direct-undo test here meaningful) and the
negative one (a wiki with no pre-apply commit queues instead of writing).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum.answers import parse_pending_questions
from athenaeum.cli import main as cli_main
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.page_recompile import segment_page
from athenaeum.page_recompile_apply import write_apply
from athenaeum.page_recompile_plan import (
    UNDO_KIND,
    append_plan_record,
    page_content_hash,
    plan_page,
    read_page_recompile_ledger,
    undone_page_skip_reason,
    validate_plan,
)
from athenaeum.page_recompile_undo import (
    REASON_ALREADY_UNDONE,
    REASON_NO_APPLY_RECORD,
    REASON_PAGE_CHANGED,
    REASON_PAGE_MISSING,
    REASON_PAGE_UNREADABLE,
    REASON_POST_HASH_MISSING,
    REASON_PRE_HASH_MISSING,
    REASON_PRE_IMAGE_UNREADABLE,
    UNDO_DIRECT,
    UNDO_QUEUED,
    UNDO_REFUSED,
    compute_undo,
    find_apply_record,
    find_inbound_links,
    last_action_for_plan,
    read_git_blob,
    write_undo,
)
from athenaeum.page_relations import read_relations
from athenaeum.storage import purge_undo


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


# ---------------------------------------------------------------------------
# Stub client -- identical shape to tests/test_page_recompile_apply.py's.
# ---------------------------------------------------------------------------


class _StubBlock:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _StubUsage:
    def __init__(self) -> None:
        self.input_tokens = 11
        self.output_tokens = 7
        self.cache_creation_input_tokens = 0
        self.cache_read_input_tokens = 0


class _StubResponse:
    def __init__(self, text: str) -> None:
        self.content = [_StubBlock(text)]
        self.usage = _StubUsage()


class _StubMessages:
    def __init__(self, client: "_StubClient") -> None:
        self._client = client

    def create(self, **kwargs: Any) -> _StubResponse:
        self._client.calls.append(kwargs)
        payload = self._client.responses.pop(0) if self._client.responses else self._client.default
        return _StubResponse(json.dumps(payload))


class _StubClient:
    def __init__(
        self,
        responses: list[dict[str, Any]] | None = None,
        *,
        default: dict[str, Any] | None = None,
    ) -> None:
        self.responses = list(responses or [])
        self.default: dict[str, Any] = default if default is not None else {}
        self.calls: list[dict[str, Any]] = []
        self.messages = _StubMessages(self)

    @property
    def call_count(self) -> int:
        return len(self.calls)


def _all_supported(n: int) -> dict[str, Any]:
    return {"sentences": [{"index": i, "verdict": "supported"} for i in range(n)]}


# ---------------------------------------------------------------------------
# Fixtures: the same page shape the applier's own tests use.
# ---------------------------------------------------------------------------

_LEAD = (
    "Acme builds widgets and has operated in the European market for over a "
    "decade, serving manufacturers across the continent with a broad "
    "catalogue of parts and accessories for every kind of widget.[^src-1]"
)
_BODY = (
    _LEAD + "\n\n"
    "## Pricing\n\n"
    "Widgets cost ten pounds each, with a volume discount above one "
    "thousand units ordered in a single purchase.[^src-2]\n\n"
    "## Beta Corp\n\n"
    "Beta Corp is a separate company that resells Acme widgets under its "
    "own brand across the same market.[^src-3]\n\n"
    "[^src-1]: **Source:** doc-a\n"
    "[^src-2]: **Source:** doc-b\n"
    "[^src-3]: **Source:** doc-c\n"
)
_SUMMARY = (
    "Acme is a European widget manufacturer with a long operating history "
    "and a broad catalogue.[^src-1]"
)

#: A body whose two ``## Pricing`` sections are near-duplicates -- the AC2
#: merge shape. After an apply the originals are live on NO page, which is
#: exactly what makes "back byte for byte" a real claim.
_MERGE_LEAD = _LEAD
_PRICING_A = "Widgets cost ten pounds each across the whole catalogue.[^src-2]"
_PRICING_B = "Widget pricing is twelve euros per unit in the euro zone.[^src-3]"
_MERGE_BODY = (
    _MERGE_LEAD + "\n\n"
    "## Pricing A\n\n" + _PRICING_A + "\n\n"
    "## Pricing B\n\n" + _PRICING_B + "\n\n"
    "[^src-1]: **Source:** doc-a\n"
    "[^src-2]: **Source:** doc-b\n"
    "[^src-3]: **Source:** doc-c\n"
)


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    return tmp_path / "knowledge" / "wiki"


def _write_page(wiki: Path, *, uid: str, name: str, body: str, **extra: Any) -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"uid": uid, "type": "reference", "name": name, "access": "internal"}
    meta.update(extra)
    path = wiki / f"{uid}.md"
    path.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
    return path


def _write_page_non_canonically(wiki: Path, *, uid: str, name: str, body: str) -> Path:
    """Write a page with NO blank line after the closing ``---``.

    The real corpus's other shape, and the common one: a seeded 600-page
    sample of a live 26,660-page wiki found 6.0% of pages written this way.
    It parses to the same frontmatter and the same body as the canonical
    form -- so the same plan applies to it -- but its BYTES differ, which is
    the whole point: a pre-image recorded by re-rendering the parsed
    frontmatter would not match them.
    """
    wiki.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"uid": uid, "type": "reference", "name": name, "access": "internal"}
    path = wiki / f"{uid}.md"
    path.write_text(render_frontmatter(meta) + body, encoding="utf-8")
    assert path.read_text(encoding="utf-8") != render_frontmatter(meta) + "\n" + body
    return path


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _age_out_undo_area() -> None:
    """The undo window has passed: every undo-area entry is purged (athenaeum#3618)."""
    assert purge_undo(None, window_days=1, now=time.time() + 8 * 86400)


def _page_bytes(wiki: Path) -> dict[str, bytes]:
    """Every wiki PAGE's exact bytes.

    Pages only, by ``athenaeum.page_relations._discover_wiki_pages``'s own
    convention (``*.md``, ``_``-prefixed infra files excluded) -- not the
    whole directory. The ledger (``_page_recompiles.jsonl``) is append-only
    by design and gains the ``undo`` record AC6 requires, and the queue file
    (``_pending_questions.md``) is where AC3's decision item lands, so a
    byte-identity claim over either would contradict another criterion. Each
    is asserted on its own terms instead: see
    :func:`_infra_files` and the AC3 tests.
    """
    return {
        p.name: p.read_bytes() for p in sorted(wiki.glob("*.md")) if not p.name.startswith("_")
    }


def _infra_files(wiki: Path) -> set[str]:
    """Every non-page file in the wiki -- the ledger, the queue, a leftover
    journal. Named so a test can state exactly which of them it expects."""
    return {
        p.name
        for p in wiki.iterdir()
        if p.is_file() and (p.name.startswith("_") or not p.name.endswith(".md"))
    }


def _unit_ids(body: str) -> list[str]:
    return [u.unit_id for u in segment_page(body).units]


def _record_plan(
    wiki: Path,
    *,
    uid: str,
    body: str,
    assignments: list[dict[str, str]],
    groups: list[dict[str, Any]] | None = None,
    merges: list[dict[str, Any]] | None = None,
    summary: str = _SUMMARY,
) -> str:
    segment = segment_page(body)
    plan = validate_plan(
        {
            "groups": groups or [],
            "assignments": assignments,
            "merges": merges or [],
            "page_actions": [],
            "summary": summary,
        },
        segment,
        body,
        uid=uid,
        content_hash=page_content_hash(body),
        known_uids=(),
    )
    assert plan.valid, plan.issues
    return append_plan_record(plan, _wiki_store(wiki))


def _simple_plan(wiki: Path, *, uid: str = "page0001", body: str = _BODY) -> str:
    """Unit 0 (lead) and unit 2 stay on the parent; unit 1 (Pricing) moves to
    one new sub-page -- the applier's own ``_simple_plan`` shape."""
    ids = _unit_ids(body)
    return _record_plan(
        wiki,
        uid=uid,
        body=body,
        assignments=[
            {"unit": ids[0], "disposition": "parent"},
            {"unit": ids[1], "disposition": "child:g1"},
            {"unit": ids[2], "disposition": "parent"},
        ],
        groups=[
            {"key": "g1", "name": "Pricing", "description": "Pricing details", "confidence": 0.9}
        ],
    )


def _merge_plan(wiki: Path, *, uid: str = "page0001") -> str:
    """Both ``## Pricing`` units are fed into ONE merged sub-page section, so
    neither original survives anywhere on disk after the apply."""
    ids = _unit_ids(_MERGE_BODY)
    return _record_plan(
        wiki,
        uid=uid,
        body=_MERGE_BODY,
        assignments=[
            {"unit": ids[0], "disposition": "parent"},
            {"unit": ids[1], "disposition": "merge:g1"},
            {"unit": ids[2], "disposition": "merge:g1"},
        ],
        groups=[{"key": "g1", "name": "Pricing", "description": "Pricing", "confidence": 0.9}],
        merges=[
            {
                "group": "g1",
                "text": "Widgets cost ten pounds, or twelve euros in the euro "
                "zone.[^src-2][^src-3]",
            }
        ],
    )


def _applied(
    wiki: Path,
    *,
    body: str = _BODY,
    uid: str = "page0001",
    merge: bool = False,
) -> tuple[str, dict[str, bytes], str]:
    """Seed a REAL git repo, commit the pre-apply state, apply a plan.

    Returns ``(plan_id, pre-apply page bytes, the apply's snapshot sha)``.
    """
    knowledge = wiki.parent
    _init_git_repo(knowledge)
    _write_page(wiki, uid=uid, name="Acme", body=body)
    _commit_all(knowledge, "seed")
    before = _page_bytes(wiki)

    if merge:
        plan_id = _merge_plan(wiki, uid=uid)
        client: Any = _StubClient(responses=[_all_supported(1)])
    else:
        plan_id = _simple_plan(wiki, uid=uid, body=body)
        client = None
    outcome = write_apply(_wiki_store(wiki), plan_id=plan_id, client=client, config=None)
    assert outcome.ok, (outcome.reason, outcome.issues)
    assert not outcome.post_write_issues, outcome.post_write_issues
    assert outcome.snapshot_sha
    return plan_id, before, outcome.snapshot_sha


class TestAC1DirectUndoRestoresTheWiki:
    """AC1: a direct undo restores every modified page from its pre-image
    blob, removes the created pages, and removes the relation rows -- the
    round trip leaves the wiki byte-identical."""

    def test_apply_then_undo_leaves_the_wiki_byte_identical(self, wiki: Path) -> None:
        plan_id, before, _snapshot = _applied(wiki)
        assert _page_bytes(wiki) != before  # the apply really did change it

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.restored_uids == ("page0001",)
        assert len(outcome.deleted_uids) == 1
        assert _page_bytes(wiki) == before
        # The ledger is the only non-page file, and it is append-only by
        # design -- nothing else was left behind.
        assert _infra_files(wiki) == {"_page_recompiles.jsonl"}

    def test_a_page_written_non_canonically_still_undoes_directly(self, wiki: Path) -> None:
        """AC1 on the corpus's OTHER page shape (no blank line after the
        closing ``---``), which is ~6% of a real wiki.

        The canonical-fixture round-trip test above cannot catch this: it
        passes whenever the pre-image is recorded by RE-RENDERING the parsed
        frontmatter, because for a canonically-written page the re-render
        happens to reproduce the bytes. For this page it does not -- so a
        re-rendered pre-image names a git blob that was never written, the
        lookup misses, and a perfectly undoable apply degrades to queued.
        This test is the one that fails in that case.
        """
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        page = _write_page_non_canonically(wiki, uid="page0001", name="Acme", body=_BODY)
        _commit_all(knowledge, "seed")
        before = _page_bytes(wiki)
        raw_before = page.read_bytes()

        plan_id = _simple_plan(wiki)
        assert write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None).ok

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert _page_bytes(wiki) == before
        assert page.read_bytes() == raw_before

    def test_the_created_sub_page_file_is_gone(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created = record["created_uids"]
        assert created
        created_paths = [
            Path(row["path"]) for row in record["pages"] if row["uid"] in set(created)
        ]
        assert all(p.is_file() for p in created_paths)

        write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert not any(p.exists() for p in created_paths)

    def test_the_parents_relation_rows_are_removed(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta_after_apply, _ = parse_frontmatter(parent.read_text(encoding="utf-8"))
        assert read_relations(meta_after_apply).children, "the apply should have linked a child"

        write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        meta_after_undo, body_after_undo = parse_frontmatter(parent.read_text(encoding="utf-8"))
        assert read_relations(meta_after_undo).children == ()
        assert "related" not in meta_after_undo
        assert "Sub-pages" not in body_after_undo

    def test_a_pre_existing_child_relation_survives_the_undo(self, wiki: Path) -> None:
        """The pre-image carries whatever relation rows the parent held
        BEFORE the apply, so a child that predates the recompile is restored
        along with everything else rather than dropped."""
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        _write_page(
            wiki,
            uid="page0001",
            name="Acme",
            body=_BODY,
            related=[{"uid": "old00001", "role": "child", "via": "split"}],
        )
        _write_page(wiki, uid="old00001", name="Acme (Legacy)", body="Legacy.\n", parent="page0001")
        _commit_all(knowledge, "seed")
        before = _page_bytes(wiki)

        plan_id = _simple_plan(wiki)
        assert write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None).ok

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert _page_bytes(wiki) == before
        meta, _ = parse_frontmatter((wiki / "page0001.md").read_text(encoding="utf-8"))
        assert [c.uid for c in read_relations(meta).children] == ["old00001"]
        assert (wiki / "old00001.md").is_file()


class TestAC2MergedSectionComesBackByteForByte:
    """AC2: the round trip includes a plan with a merged section -- after
    undo the original unmerged units are back, byte for byte."""

    def test_the_merged_originals_are_gone_after_the_apply(self, wiki: Path) -> None:
        """The control AC2 needs: without it, "back byte for byte" could pass
        on a corpus where they never left."""
        _plan_id, _before, _snapshot = _applied(wiki, body=_MERGE_BODY, merge=True)
        live = "".join(p.read_text(encoding="utf-8") for p in sorted(wiki.glob("*.md")))
        assert _PRICING_A not in live
        assert _PRICING_B not in live

    def test_undo_brings_each_original_unit_back_byte_for_byte(self, wiki: Path) -> None:
        plan_id, before, _snapshot = _applied(wiki, body=_MERGE_BODY, merge=True)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        restored = (wiki / "page0001.md").read_text(encoding="utf-8")
        assert _PRICING_A in restored
        assert _PRICING_B in restored
        assert "## Pricing A\n\n" + _PRICING_A in restored
        assert "## Pricing B\n\n" + _PRICING_B in restored
        assert _page_bytes(wiki) == before


class TestAC3ChangedPageQueuesADiff:
    """AC3: if any touched page changed after the apply, undo writes nothing
    and raises a decision item carrying a diff of current against pre-image
    for each changed page."""

    @staticmethod
    def _rewrite_apply_row(wiki: Path, uid: str, **fields: str) -> None:
        """Overwrite one field of one page row in the recorded apply record.

        The ledger is append-only but plain text and hand-editable, which is
        the threat model the fail-closed checks below exist for -- the same
        one the scope check already assumes.
        """
        ledger = wiki / "_page_recompiles.jsonl"
        out = []
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("kind") == "apply":
                for row in record["pages"]:
                    if row["uid"] == uid:
                        row.update(fields)
            out.append(json.dumps(record, sort_keys=True))
        ledger.write_text("\n".join(out) + "\n", encoding="utf-8")

    def test_the_pre_image_blob_is_readable_after_the_applys_own_snapshot(
        self, wiki: Path
    ) -> None:
        """The positive control for every direct-undo test in this module: a
        pre-image blob really is reachable from the knowledge store's object
        store AFTER the apply has rewritten the page and committed its own
        snapshot, and its bytes hash back to the recorded id."""
        plan_id, before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        row = next(r for r in record["pages"] if r["uid"] == "page0001")
        blob_id = row["pre_blob_id"]
        assert blob_id

        blob = read_git_blob(_wiki_store(wiki), blob_id)

        assert blob is not None
        assert blob == before["page0001.md"]
        assert hashlib.sha1(b"blob %d\0" % len(blob) + blob).hexdigest() == blob_id

    def test_an_unreadable_blob_id_reads_as_none(self, wiki: Path) -> None:
        _plan_id, _before, _snapshot = _applied(wiki)
        assert read_git_blob(_wiki_store(wiki), "0" * 40) is None
        assert read_git_blob(_wiki_store(wiki), "") is None

    def test_an_abbreviated_blob_id_is_rejected_rather_than_trusted(self, wiki: Path) -> None:
        """``git cat-file`` resolves an abbreviated id happily, so a malformed
        ledger field could otherwise restore a page from bytes that are not
        the recorded pre-image. The hash-back check is what refuses it."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        full_id = next(r["pre_blob_id"] for r in record["pages"] if r["uid"] == "page0001")
        abbreviated = full_id[:12]
        # The control: git itself DOES resolve the abbreviation.
        assert _git(wiki.parent, "cat-file", "-t", abbreviated) == "blob"

        assert read_git_blob(_wiki_store(wiki), full_id) is not None
        assert read_git_blob(_wiki_store(wiki), abbreviated) is None

    def test_a_missing_page_blocks_the_undo_with_its_own_reason(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        (wiki / "page0001.md").unlink()
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PAGE_MISSING
        assert [b.uid for b in outcome.blocked] == ["page0001"]
        assert REASON_PAGE_MISSING in pending.read_text(encoding="utf-8")

    def test_a_changed_page_whose_pre_image_is_also_gone_says_so_in_the_diff(
        self, wiki: Path
    ) -> None:
        """Both blockers at once. The diff has to say the pre-image is absent,
        or a whole-file addition would read as "this page was created here"."""
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        plan_id = _simple_plan(wiki)
        assert write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None).ok
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")
        _age_out_undo_area()  # no undo copy and no git blob: the pre-image is gone

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, dry_run=True)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PAGE_CHANGED
        diff = outcome.blocked[0].diff
        assert "is NOT\nreadable either" in diff or "is NOT readable either" in diff
        assert "+Edited." in diff

    def test_a_page_changed_after_the_apply_writes_nothing_and_queues_a_diff(
        self, wiki: Path
    ) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(
            render_frontmatter(meta) + "\n" + body + "\nA later human edit.\n",
            encoding="utf-8",
        )
        after_edit = _page_bytes(wiki)
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PAGE_CHANGED
        assert [b.uid for b in outcome.blocked] == ["page0001"]
        # Nothing written: the wiki is exactly as the human left it.
        assert _page_bytes(wiki) == after_edit
        # The reported id is the one a reader of the pending store resolves,
        # asserted by equality rather than truthiness.
        parsed = parse_pending_questions(pending)
        assert len(parsed) == 1
        assert outcome.queued_item_id == parsed[0].id
        # The decision item carries a REAL diff against the pre-image.
        assert pending.is_file()
        text = pending.read_text(encoding="utf-8")
        assert "```diff" in text
        assert "page0001" in text
        assert REASON_PAGE_CHANGED in text
        # A real REMOVAL line, i.e. content the pre-image has and the current
        # page does not: the apply relocated the `## Pricing` unit onto a
        # sub-page, so it appears in the diff only because the pre-image is
        # genuinely being compared against, not merely echoed.
        assert "-## Pricing" in text
        assert "-Widgets cost ten pounds each" in text
        assert "+A later human edit." in text

    def test_a_changed_created_sub_page_also_blocks_the_undo(self, wiki: Path) -> None:
        """A created sub-page is a touched page too. Its pre-image is the
        empty string by construction, so its diff shows the whole page as an
        addition -- what undo would delete."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        child = Path(next(r["path"] for r in record["pages"] if r["uid"] == created_uid))
        meta, body = parse_frontmatter(child.read_text(encoding="utf-8"))
        child.write_text(
            render_frontmatter(meta) + "\n" + body + "\nHand-written addition.\n",
            encoding="utf-8",
        )
        after_edit = _page_bytes(wiki)
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_QUEUED
        assert [b.uid for b in outcome.blocked] == [created_uid]
        assert _page_bytes(wiki) == after_edit
        diff = outcome.blocked[0].diff
        assert "+Hand-written addition." in diff
        assert "---" in diff and "+++" in diff

    def test_a_missing_pre_image_blob_queues_instead_of_writing(self, wiki: Path) -> None:
        """The lane's reversible default: a pre-image NO source can supply is treated
        exactly like a changed page -- nothing is written and a decision item
        names the unreadable blob. Reproduced the way it really happens once the undo
        window has passed: the page was created and recompiled with no pre-apply
        commit, so its earlier bytes were never stored in any git object, and the
        undo-area copy has been purged."""
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        plan_id = _simple_plan(wiki)
        assert write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None).ok
        _age_out_undo_area()
        after_apply = _page_bytes(wiki)
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PRE_IMAGE_UNREADABLE
        assert _page_bytes(wiki) == after_apply
        text = pending.read_text(encoding="utf-8")
        assert REASON_PRE_IMAGE_UNREADABLE in text
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        blob_id = next(r["pre_blob_id"] for r in record["pages"] if r["uid"] == "page0001")
        assert blob_id in text
        assert "git revert" in text

    def test_a_page_with_no_pre_apply_commit_undoes_directly_from_the_undo_area(
        self, wiki: Path
    ) -> None:
        """The same scenario inside the window: the undo area holds the pre-image, so
        the undo no longer depends on git history at all (athenaeum#3618)."""
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        page = _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        before = page.read_bytes()
        plan_id = _simple_plan(wiki)
        assert write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None).ok

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT
        assert page.read_bytes() == before

    def test_a_non_default_cache_dir_is_honoured_by_apply_and_undo(
        self, wiki: Path, tmp_path: Path
    ) -> None:
        """The apply writes its pre-image under the caller's cache dir and the undo reads
        it from the same place, not from the default area (athenaeum#3618)."""
        knowledge = wiki.parent
        _init_git_repo(knowledge)
        page = _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        before = page.read_bytes()
        cache = tmp_path / "elsewhere"
        plan_id = _simple_plan(wiki)
        assert write_apply(
            _wiki_store(wiki), plan_id=plan_id, client=None, config=None, cache_dir=cache
        ).ok
        assert list((cache / "undo").glob("*.undo"))
        default_area = Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo"
        assert not list(default_area.glob("*.undo"))

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, cache_dir=cache)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert page.read_bytes() == before

    def test_a_non_utf8_pre_image_queues_instead_of_raising(self, wiki: Path) -> None:
        """A2: the restore path decoded the blob with a bare
        ``decode("utf-8")``, so a pre-image that is not valid UTF-8 raised
        an uncaught ``UnicodeDecodeError`` -- including under ``--dry-run``
        -- instead of honouring the module's own stated contract
        ("unreadable pre-image -> write nothing, queue"). A lossy
        ``errors="replace"`` restore would be worse: it would corrupt the
        page undo is supposed to be repairing.
        """
        plan_id, _before, _snapshot = _applied(wiki)
        # Put a real but undecodable blob in the store and point the ledger
        # row at it, so the lookup SUCCEEDS and only the decode fails.
        blob_path = wiki.parent / "raw-bytes.bin"
        blob_path.write_bytes(b"---\nuid: page0001\n---\n\n\xff\xfe not utf-8\n")
        bad_blob_id = _git(wiki.parent, "hash-object", "-w", str(blob_path))
        blob_path.unlink()
        assert read_git_blob(_wiki_store(wiki), bad_blob_id) is not None
        self._rewrite_apply_row(wiki, "page0001", pre_blob_id=bad_blob_id)
        after_apply = _page_bytes(wiki)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, dry_run=True)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PRE_IMAGE_UNREADABLE
        assert "not valid UTF-8" in outcome.blocked[0].diff
        assert _page_bytes(wiki) == after_apply

    def test_an_unreadable_page_blocks_the_undo_with_its_own_reason(self, wiki: Path) -> None:
        """B2: `REASON_PAGE_UNREADABLE` is reachable in production (a page
        whose bytes do not decode, a mode-bit change, a broken symlink) and
        had no test. Reproduced the portable way, with undecodable bytes."""
        plan_id, _before, _snapshot = _applied(wiki)
        (wiki / "page0001.md").write_bytes(b"---\nuid: page0001\n---\n\n\xff\xfe\n")
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PAGE_UNREADABLE
        assert [b.uid for b in outcome.blocked] == ["page0001"]
        assert REASON_PAGE_UNREADABLE in pending.read_text(encoding="utf-8")

    def test_an_apply_row_with_no_post_hash_blocks_rather_than_restoring(
        self, wiki: Path
    ) -> None:
        """A3: the change-check used to be `if post_hash and ...`, so an apply
        row with no post hash made every page look unchanged -- undo
        reported DIRECT and a later human edit did not survive. Fail closed
        instead: no post hash means the page cannot be shown to be
        unchanged."""
        plan_id, _before, _snapshot = _applied(wiki)
        self._rewrite_apply_row(wiki, "page0001", post_content_hash="")
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        human_edit = render_frontmatter(meta) + "\n" + body + "\nA later human edit.\n"
        parent.write_text(human_edit, encoding="utf-8")

        outcome = write_undo(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=None,
            pending_path=wiki / "_pending_questions.md",
        )

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_POST_HASH_MISSING
        # The edit survives, which is the whole point.
        assert parent.read_text(encoding="utf-8") == human_edit

    def test_an_apply_row_with_no_pre_hash_blocks_rather_than_restoring(
        self, wiki: Path
    ) -> None:
        """A4: without the pre-image hash the undo record cannot pin the
        value the planner's AC6 skip compares against, so the page would be
        re-planned and re-applied on the next unattended pass with nothing
        reporting why. Refuse to write an undo record that cannot be
        honoured."""
        plan_id, _before, _snapshot = _applied(wiki)
        self._rewrite_apply_row(wiki, "page0001", pre_content_hash="")
        after_apply = _page_bytes(wiki)

        outcome = write_undo(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=None,
            pending_path=wiki / "_pending_questions.md",
        )

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PRE_HASH_MISSING
        assert _page_bytes(wiki) == after_apply

    def test_no_apply_record_is_refused_not_queued(self, wiki: Path) -> None:
        wiki.mkdir(parents=True)
        outcome = write_undo(_wiki_store(wiki), plan_id="nosuchplan", config=None)
        assert outcome.action == UNDO_REFUSED
        assert outcome.reason == REASON_NO_APPLY_RECORD
        assert outcome.ok is False


class TestAC4RefusedWhenALaterPageLinksToACreatedSubPage:
    """AC4: if a later page links to a created sub-page, undo is refused with
    the reason and names the count of such links."""

    def _link_source(self, wiki: Path, body: str) -> None:
        _write_page(wiki, uid="later001", name="Later Page", body=body)

    def test_a_wikilink_from_a_later_page_refuses_with_a_count(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        self._link_source(wiki, f"Written later, citing [[{created_uid}|Acme Pricing]].\n")
        after_link = _page_bytes(wiki)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.reason == "created_sub_page_has_inbound_links"
        assert outcome.inbound_link_count == 1
        assert outcome.inbound_links[0].uid == created_uid
        assert outcome.inbound_links[0].kind == "wikilink"
        assert _page_bytes(wiki) == after_link

    def test_the_count_adds_up_across_kinds_and_occurrences(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        _write_page(
            wiki,
            uid="later001",
            name="Later Page",
            body=f"See [[{created_uid}]] and again [[{created_uid}|Pricing]].\n",
            related=[{"uid": created_uid, "role": "see-also"}],
        )

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.inbound_link_count == 3
        assert {link.kind for link in outcome.inbound_links} == {"wikilink", "related-row"}

    def test_a_markdown_inline_link_from_a_later_page_refuses_with_a_count(
        self, wiki: Path
    ) -> None:
        """The link form the real corpus overwhelmingly uses: a census of all
        26,649 live wiki pages found 167 markdown links resolving to a real
        page file against 8 uid-form wikilinks. A scan that saw only
        wikilinks refused almost nothing and deleted pages other pages still
        pointed at -- the exact harm AC4 exists to prevent."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        created_name = Path(
            next(r["path"] for r in record["pages"] if r["uid"] == created_uid)
        ).name
        assert created_name.startswith(created_uid) and created_name.endswith(".md")
        _write_page(
            wiki,
            uid="later001",
            name="Later Page",
            body=f"- [Acme Pricing]({created_name})\n",
        )
        after_link = _page_bytes(wiki)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED, (outcome.reason, outcome.action)
        assert outcome.reason == "created_sub_page_has_inbound_links"
        assert outcome.inbound_link_count == 1
        assert outcome.inbound_links[0].kind == "markdown-link"
        assert outcome.inbound_links[0].uid == created_uid
        # Nothing was written, so the link does not dangle.
        assert _page_bytes(wiki) == after_link
        assert (wiki / created_name).is_file()

    @pytest.mark.parametrize(
        "template",
        [
            "- [Label]({name})\n",
            "- [Label](./{name})\n",
            "- [Label]({name}#a-heading)\n",
            "- [Label](<{name}>)\n",
            "- **Name** ([{uid}]({name}))\n",
        ],
    )
    def test_every_markdown_link_spelling_is_counted(self, wiki: Path, template: str) -> None:
        """The shapes a hand-written or generated link actually uses. The last
        one is a real corpus sample whose LABEL is a bare uid."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        created_name = Path(
            next(r["path"] for r in record["pages"] if r["uid"] == created_uid)
        ).name
        _write_page(
            wiki,
            uid="later001",
            name="Later",
            body=template.format(name=created_name, uid=created_uid),
        )

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED, (outcome.reason, template)
        assert outcome.inbound_link_count >= 1

    def test_an_unrelated_markdown_link_is_not_counted(self, wiki: Path) -> None:
        """The negative control: a markdown link to some OTHER page, and an
        absolute URL, must not refuse the undo."""
        plan_id, before, _snapshot = _applied(wiki)
        _write_page(
            wiki,
            uid="later001",
            name="Later",
            body="See [something else](99999999-other-page.md) and "
            "[the web](https://example.com/page.md).\n",
        )

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.inbound_link_count == 0
        assert _page_bytes(wiki)["page0001.md"] == before["page0001.md"]

    def test_both_shapes_of_one_parent_relation_count_once(self, wiki: Path) -> None:
        """AC4 asks undo to name the COUNT, so an inflated count is a wrong
        answer. A page carrying the new-shape `parent:` key AND the legacy
        `split-from` row for the SAME parent holds ONE relation --
        `read_relations` normalises them to one -- so it is one reference,
        not two."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        _write_page(
            wiki,
            uid="later001",
            name="Later Page",
            body="No body link at all.\n",
            parent=created_uid,
            related=[{"uid": created_uid, "role": "split-from"}],
        )
        # The control: both shapes really are present, and the ONE reader of
        # this relation reports a single parent.
        meta, _ = parse_frontmatter((wiki / "later001.md").read_text(encoding="utf-8"))
        assert meta["parent"] == created_uid
        assert meta["related"][0]["role"] == "split-from"
        relations = read_relations(meta)
        assert relations.parent is not None and relations.parent.uid == created_uid

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.inbound_link_count == 1
        assert [link.kind for link in outcome.inbound_links] == ["parent-key"]

    def test_a_genuinely_distinct_row_and_body_link_both_count(self, wiki: Path) -> None:
        """The other side of the de-duplication: a `see-also` row and a body
        link are two different references, not two spellings of one."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        created_name = Path(
            next(r["path"] for r in record["pages"] if r["uid"] == created_uid)
        ).name
        _write_page(
            wiki,
            uid="later001",
            name="Later",
            body=f"- [Pricing]({created_name})\n",
            related=[{"uid": created_uid, "role": "see-also"}],
        )

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.inbound_link_count == 2
        assert {link.kind for link in outcome.inbound_links} == {
            "related-row",
            "markdown-link",
        }

    def test_an_inbound_link_refuses_even_when_a_page_also_changed(
        self, wiki: Path
    ) -> None:
        """Both blockers at once, which pins the ORDER the module documents.
        A queued "undo anyway?" would ask a human a question whose
        yes-answer cannot be carried out, because the link refusal stands
        regardless of how they answer the diff."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        created_name = Path(
            next(r["path"] for r in record["pages"] if r["uid"] == created_uid)
        ).name
        _write_page(wiki, uid="later001", name="Later", body=f"[P]({created_name})\n")
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_REFUSED
        assert outcome.reason == "created_sub_page_has_inbound_links"
        assert outcome.inbound_link_count == 1
        assert not pending.exists(), (
            "a refusal that cannot be adjudicated must not be queued as a question"
        )

    def test_a_parent_key_on_a_later_page_counts_too(self, wiki: Path) -> None:
        """Not only wikilinks: a later page that adopts a created sub-page as
        its own parent is just as broken by deleting it."""
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        _write_page(
            wiki,
            uid="later001",
            name="Later Page",
            body="No wikilink here at all.\n",
            parent=created_uid,
        )

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.inbound_link_count == 1
        assert outcome.inbound_links[0].kind == "parent-key"

    def test_an_apply_that_created_nothing_has_no_links_to_scan(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The scan short-circuits on an empty created set rather than
        walking the corpus to find nothing.

        Pinned by making the corpus walk itself fail: with the short-circuit
        in place the walk is never reached, so removing it turns this test
        red instead of leaving it passing for the wrong reason.
        """
        import athenaeum.page_recompile_undo as undo_mod

        _plan_id, _before, _snapshot = _applied(wiki)

        def _must_not_be_called(_root: Path) -> list[Path]:
            raise AssertionError("the corpus walk ran for an empty created set")

        monkeypatch.setattr(undo_mod, "_discover_wiki_pages", _must_not_be_called)
        assert find_inbound_links(_wiki_store(wiki), {}, exclude=set()) == ()

    def test_the_parents_own_links_to_its_children_are_not_counted(self, wiki: Path) -> None:
        """The control: the recompiled parent links to every sub-page it
        created, in a ``related`` row AND a Sub-pages wikilink. Counting
        those would refuse every undo there is."""
        plan_id, _before, _snapshot = _applied(wiki)
        parent_text = (wiki / "page0001.md").read_text(encoding="utf-8")
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        assert record["created_uids"][0] in parent_text  # the links really are there

        computed = compute_undo(_wiki_store(wiki), plan_id=plan_id)

        assert computed.inbound_links == ()
        assert computed.action == UNDO_DIRECT


class TestAC5LockAndOneSnapshotCommit:
    """AC5: undo runs under the run lock, exits 75 when it is held, and makes
    one snapshot commit of its own."""

    def test_cli_exits_75_when_the_lock_is_held(self, wiki: Path) -> None:
        from athenaeum._cli_shared import EXIT_LOCK_HELD
        from athenaeum.storage.runlock import RunLock

        plan_id, _before, _snapshot = _applied(wiki)
        knowledge = wiki.parent

        lock = RunLock(knowledge, wait=0)
        lock.acquire()
        try:
            rc = cli_main(["recompile", "undo", plan_id, "--path", str(knowledge)])
        finally:
            lock.release()

        assert rc == EXIT_LOCK_HELD

    def test_dry_run_exits_75_while_the_lock_is_held_too(self, wiki: Path) -> None:
        from athenaeum._cli_shared import EXIT_LOCK_HELD
        from athenaeum.storage.runlock import RunLock

        plan_id, _before, _snapshot = _applied(wiki)
        knowledge = wiki.parent

        lock = RunLock(knowledge, wait=0)
        lock.acquire()
        try:
            rc = cli_main(
                ["recompile", "undo", plan_id, "--dry-run", "--path", str(knowledge)]
            )
        finally:
            lock.release()

        assert rc == EXIT_LOCK_HELD

    def test_exactly_one_snapshot_commit_lands_on_top_of_the_applys(self, wiki: Path) -> None:
        plan_id, _before, apply_sha = _applied(wiki)
        knowledge = wiki.parent

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.snapshot_sha
        assert _git(knowledge, "rev-parse", "HEAD") == outcome.snapshot_sha
        assert _git(knowledge, "rev-parse", "HEAD^") == apply_sha
        subject = _git(knowledge, "log", "-1", "--format=%s")
        assert subject == f"page-recompile undo page0001 ({plan_id})"

    def test_a_queued_undo_makes_no_commit_at_all(self, wiki: Path) -> None:
        plan_id, _before, apply_sha = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")

        outcome = write_undo(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=None,
            pending_path=wiki / "_pending_questions.md",
        )

        assert outcome.action == UNDO_QUEUED
        assert outcome.snapshot_sha is None
        assert _git(wiki.parent, "rev-parse", "HEAD") == apply_sha

    def test_the_cli_undoes_and_exits_zero(self, wiki: Path) -> None:
        plan_id, before, _snapshot = _applied(wiki)
        knowledge = wiki.parent

        rc = cli_main(["recompile", "undo", plan_id, "--path", str(knowledge)])

        assert rc == 0
        assert _page_bytes(wiki) == before

    def test_the_cli_exits_one_when_the_undo_is_queued(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")

        rc = cli_main(["recompile", "undo", plan_id, "--path", str(wiki.parent)])

        assert rc == 1


class TestAC6LedgerRecordAndThePlannerSkip:
    """AC6: the ledger gains an ``undo`` record referencing the plan id, and
    a plan that was undone is not re-applied automatically -- the page is
    skipped until its content hash differs from the pre-image."""

    def _undo_records(self, wiki: Path) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for line in (wiki / "_page_recompiles.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("kind") == UNDO_KIND
        ]

    def test_the_undo_record_references_the_plan_id(self, wiki: Path) -> None:
        plan_id, before, _snapshot = _applied(wiki)

        write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        records = self._undo_records(wiki)
        assert len(records) == 1
        record = records[0]
        assert record["plan_id"] == plan_id
        assert record["id"] == plan_id
        assert record["uid"] == "page0001"
        assert [row["uid"] for row in record["restored"]] == ["page0001"]
        assert len(record["deleted"]) == 1
        # The restored row pins the hash the planner's own skip compares
        # against -- the pre-image's BODY hash, not the whole file's.
        _meta, pre_body = parse_frontmatter(before["page0001.md"].decode("utf-8"))
        assert record["restored"][0]["pre_content_hash"] == page_content_hash(pre_body)

    def test_the_next_planning_pass_does_not_draft_the_same_plan(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        assert write_undo(_wiki_store(wiki), plan_id=plan_id, config=None).action == UNDO_DIRECT

        client = _StubClient(default={})
        result = plan_page(store=_wiki_store(wiki), uid="page0001", client=client, config=None)

        assert result.plan is None
        assert "undo" in result.error
        assert plan_id in result.error
        # And it cost nothing: the skip is checked before the labelling pass.
        assert client.call_count == 0

    def test_the_skip_lifts_once_the_page_changes_again(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        assert write_undo(_wiki_store(wiki), plan_id=plan_id, config=None).action == UNDO_DIRECT
        restored_body = parse_frontmatter((wiki / "page0001.md").read_text(encoding="utf-8"))[1]

        assert undone_page_skip_reason(_wiki_store(wiki), uid="page0001", body=restored_body)
        assert not undone_page_skip_reason(
            _wiki_store(wiki), uid="page0001", body=restored_body + "\nA later edit.\n"
        )
        # Another page's planning is never affected.
        assert not undone_page_skip_reason(_wiki_store(wiki), uid="other001", body=restored_body)

    def test_no_undo_record_means_no_skip(self, wiki: Path) -> None:
        _plan_id, _before, _snapshot = _applied(wiki)
        body = parse_frontmatter((wiki / "page0001.md").read_text(encoding="utf-8"))[1]
        assert not undone_page_skip_reason(_wiki_store(wiki), uid="page0001", body=body)


class TestAC7DryRunReportsAndWritesNothing:
    """AC7: ``recompile undo --dry-run <plan id>`` reports direct or queued
    and why, and writes nothing."""

    def test_a_dry_run_reports_direct_and_writes_nothing(self, wiki: Path) -> None:
        plan_id, _before, apply_sha = _applied(wiki)
        after_apply = _page_bytes(wiki)
        ledger_before = (wiki / "_page_recompiles.jsonl").read_bytes()

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, dry_run=True)

        assert outcome.dry_run is True
        assert outcome.action == UNDO_DIRECT
        assert outcome.reason == "restorable"
        assert outcome.ok is True
        assert outcome.restored_uids == ("page0001",)
        assert len(outcome.deleted_uids) == 1
        assert outcome.snapshot_sha is None
        assert _page_bytes(wiki) == after_apply
        assert (wiki / "_page_recompiles.jsonl").read_bytes() == ledger_before
        assert _git(wiki.parent, "rev-parse", "HEAD") == apply_sha

    def test_a_dry_run_reports_queued_and_why_without_raising_the_item(
        self, wiki: Path
    ) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(
            _wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending, dry_run=True
        )

        assert outcome.action == UNDO_QUEUED
        assert outcome.reason == REASON_PAGE_CHANGED
        assert [b.uid for b in outcome.blocked] == ["page0001"]
        assert outcome.blocked[0].diff
        assert not pending.exists(), "a dry run must not raise the decision item"

    def test_a_dry_run_reports_refused_and_the_count(self, wiki: Path) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        _write_page(wiki, uid="later001", name="Later", body=f"[[{created_uid}]]\n")

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, dry_run=True)

        assert outcome.action == UNDO_REFUSED
        assert outcome.inbound_link_count == 1

    def test_the_dry_run_cli_prints_json_and_exits_zero(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        after_apply = _page_bytes(wiki)

        rc = cli_main(
            [
                "recompile",
                "undo",
                plan_id,
                "--dry-run",
                "--json",
                "--path",
                str(wiki.parent),
            ]
        )

        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["action"] == UNDO_DIRECT
        assert payload["dry_run"] is True
        assert payload["plan_id"] == plan_id
        assert payload["reason"] == "restorable"
        assert payload["snapshot_sha"] is None
        assert _page_bytes(wiki) == after_apply

    def test_the_queued_cli_report_names_each_blocking_page(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """AC7 asks the report to say WHY, so the human-readable rendering of
        the queued outcome is part of the deliverable, not decoration."""
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")

        rc = cli_main(
            ["recompile", "undo", plan_id, "--dry-run", "--path", str(wiki.parent)]
        )

        out = capsys.readouterr().out
        assert rc == 0
        assert f"outcome:     {UNDO_QUEUED} ({REASON_PAGE_CHANGED})" in out
        assert "page0001: " + REASON_PAGE_CHANGED in out
        assert "would raise one decision item" in out

    def test_the_refused_cli_report_prints_the_link_count(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        _write_page(wiki, uid="later001", name="Later", body=f"[[{created_uid}]]\n")

        rc = cli_main(["recompile", "undo", plan_id, "--path", str(wiki.parent)])

        out = capsys.readouterr().out
        assert rc == 1
        assert f"outcome:     {UNDO_REFUSED} (created_sub_page_has_inbound_links)" in out
        assert "inbound links to created sub-pages: 1" in out
        assert f"wikilink -> {created_uid}" in out

    def test_the_queued_cli_json_exits_one_and_carries_the_diff(
        self, wiki: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        plan_id, _before, _snapshot = _applied(wiki)
        parent = wiki / "page0001.md"
        meta, body = parse_frontmatter(parent.read_text(encoding="utf-8"))
        parent.write_text(render_frontmatter(meta) + "\n" + body + "\nEdited.\n", encoding="utf-8")

        rc = cli_main(["recompile", "undo", plan_id, "--json", "--path", str(wiki.parent)])

        payload = json.loads(capsys.readouterr().out)
        assert rc == 1
        assert payload["ok"] is False
        assert payload["action"] == UNDO_QUEUED
        assert payload["blocked"][0]["uid"] == "page0001"
        assert "+Edited." in payload["blocked"][0]["diff"]
        # EQUALITY against the id a reader of the pending store would use,
        # not truthiness: a truthiness assert passes for any non-empty
        # string, including a wrong one, and the whole point of reporting
        # this field is that an operator can go find the item by it.
        parsed = parse_pending_questions(wiki / "_pending_questions.md")
        assert len(parsed) == 1
        assert payload["queued_item_id"] == parsed[0].id
        assert parsed[0].id

    def test_the_cli_reports_a_missing_wiki_root(self, tmp_path: Path) -> None:
        rc = cli_main(["recompile", "undo", "anything", "--path", str(tmp_path / "nope")])
        assert rc == 1

    def test_a_dry_run_of_an_unknown_plan_id_exits_one(self, wiki: Path) -> None:
        wiki.mkdir(parents=True)
        rc = cli_main(
            ["recompile", "undo", "nosuchplan", "--dry-run", "--path", str(wiki.parent)]
        )
        assert rc == 1


class TestOutOfScopeAndDefensive:
    """The issue's out-of-scope boundary, and the ledger shapes this module
    must not act on."""

    def test_a_cross_page_scope_is_no_longer_a_refusal(self, wiki: Path) -> None:
        """Issue athenaeum#2548 AC11 made cross-page applies real, so this
        module's old ``plan_scope_not_structure_only`` refusal is gone: the
        undo is decided from the apply record's own pages, not from the
        plan's scope word.

        The round trip for a real cross-page apply (a move onto an existing
        target) lives in ``tests/test_page_recompile_cross_page.py``; this
        case pins only that the scope word itself no longer blocks anything,
        so the refusal cannot quietly come back.
        """
        plan_id, before, _snapshot = _applied(wiki)
        ledger = wiki / "_page_recompiles.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines()
        rewritten = []
        for line in lines:
            record = json.loads(line)
            if record.get("kind") == "plan":
                record["plan"]["scope"] = "cross-page"
            rewritten.append(json.dumps(record, sort_keys=True))
        ledger.write_text("\n".join(rewritten) + "\n", encoding="utf-8")

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.reason != "plan_scope_not_structure_only"
        assert _page_bytes(wiki) == before

    def test_an_already_deleted_created_page_is_not_a_blocker(self, wiki: Path) -> None:
        """Undo wanted to delete it and someone already did: there is nothing
        left to write and nothing for a human to adjudicate."""
        plan_id, before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        created_uid = record["created_uids"][0]
        Path(next(r["path"] for r in record["pages"] if r["uid"] == created_uid)).unlink()

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.deleted_uids == ()
        assert _page_bytes(wiki) == before

    def test_a_second_undo_of_the_same_plan_is_refused_as_already_undone(
        self, wiki: Path
    ) -> None:
        """Without this check the second call would queue a decision item
        whose diff is EMPTY (the page already holds the pre-image) under the
        false reason "someone edited this"."""
        plan_id, before, _snapshot = _applied(wiki)
        assert write_undo(_wiki_store(wiki), plan_id=plan_id, config=None).action == UNDO_DIRECT
        pending = wiki / "_pending_questions.md"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None, pending_path=pending)

        assert outcome.action == UNDO_REFUSED
        assert outcome.reason == REASON_ALREADY_UNDONE
        assert outcome.ok is False
        assert not pending.exists(), "an already-undone plan must raise no decision item"
        assert _page_bytes(wiki) == before

    def test_a_re_applied_plan_can_be_undone_again(self, wiki: Path) -> None:
        """The ordering control for the check above: "already undone" is the
        plan's LAST action, not merely the existence of an undo record. A
        plan applied, undone, then re-applied is live work undo must still
        reverse -- and the restored page matches the plan's pinned hash
        again, so the re-apply really does go through."""
        plan_id, before, _snapshot = _applied(wiki)
        assert write_undo(_wiki_store(wiki), plan_id=plan_id, config=None).action == UNDO_DIRECT
        assert last_action_for_plan(plan_id, _wiki_store(wiki)) == UNDO_KIND

        re_applied = write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=None)
        assert re_applied.ok, (re_applied.reason, re_applied.issues)
        assert last_action_for_plan(plan_id, _wiki_store(wiki)) == "apply"

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert _page_bytes(wiki) == before

    def test_last_action_for_an_unknown_plan_id_is_empty(self, wiki: Path) -> None:
        _plan_id, _before, _snapshot = _applied(wiki)
        assert last_action_for_plan("nosuchplan", _wiki_store(wiki)) == ""

    def test_the_last_apply_record_for_a_plan_id_is_the_one_undone(self, wiki: Path) -> None:
        """The ledger is append-only, so a re-applied plan has two apply
        records; the newer one is what has to be reversed."""
        plan_id, _before, _snapshot = _applied(wiki)
        ledger = wiki / "_page_recompiles.jsonl"
        records = [
            json.loads(line)
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        apply_record = next(r for r in records if r.get("kind") == "apply")
        stale = dict(apply_record)
        stale["pages"] = [dict(row, post_content_hash="stale") for row in apply_record["pages"]]
        # Insert the STALE copy FIRST, then the real one, and confirm the
        # real (last) one is the record that gets used.
        rebuilt = [json.dumps(stale, sort_keys=True)] + [
            json.dumps(r, sort_keys=True) for r in records
        ]
        ledger.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")

        found = find_apply_record(plan_id, _wiki_store(wiki))
        assert found is not None
        assert found["pages"][0]["post_content_hash"] != "stale"
        assert compute_undo(_wiki_store(wiki), plan_id=plan_id).action == UNDO_DIRECT


# ---------------------------------------------------------------------------
# Storage wave (athenaeum#3268): every restore and delete is a compare-and-swap.
# ---------------------------------------------------------------------------


def _edit_frontmatter(path: Path, tick: int) -> str:
    """A concurrent writer's frontmatter-only edit: the body hash undo checks is unchanged,
    but the storage version is not."""
    text = path.read_text(encoding="utf-8")
    head, rest = text.split("\n", 1)
    edited = f"{head}\nconcurrent_edit: {'x' * tick}\n{rest}"
    path.write_text(edited, encoding="utf-8")
    return edited


class TestConcurrentChange:
    def test_a_page_edited_between_the_check_and_the_restore_is_not_overwritten(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.page_recompile_undo as undo_mod

        plan_id, _before, _snapshot = _applied(wiki)
        real_put = undo_mod._put_page
        state = {"edits": 0, "last": ""}

        def racing(path: Path, text: str, *, expect: str) -> str:
            if path.name == "page0001.md" and state["edits"] == 0:
                state["edits"] += 1
                edited = path.read_text(encoding="utf-8") + "\nA late addition.\n"
                path.write_text(edited, encoding="utf-8")
                state["last"] = edited
            return real_put(path, text, expect=expect)

        monkeypatch.setattr(undo_mod, "_put_page", racing)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        # The refused restore was re-decided: the page changed since the apply, so the
        # undo is queued with a diff and the late addition survives.
        assert outcome.action == UNDO_QUEUED, (outcome.action, outcome.reason)
        assert (wiki / "page0001.md").read_text(encoding="utf-8") == state["last"]

    def test_an_undo_that_brings_back_an_undecided_value_restores_nothing(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#4002: asked for every page before the first is written."""
        plan_id, _before, _snapshot = _applied(wiki)
        after = {p.name: p.read_bytes() for p in wiki.glob("*.md")}
        store = _wiki_store(wiki)
        monkeypatch.setattr(type(store), "would_hold", lambda *_args: True)
        outcome = write_undo(store, plan_id=plan_id, config=None)
        assert (outcome.action, outcome.reason) == (UNDO_REFUSED, "held_for_privacy")
        assert {p.name: p.read_bytes() for p in wiki.glob("*.md")} == after

    def test_a_race_that_never_settles_restores_nothing(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.page_recompile_undo as undo_mod

        plan_id, _before, _snapshot = _applied(wiki)
        pages_before = _page_bytes(wiki)
        real_put = undo_mod._put_page
        state = {"puts": 0, "last": ""}

        def racing(path: Path, text: str, *, expect: str) -> str:
            if path.name == "page0001.md":
                state["puts"] += 1
                state["last"] = _edit_frontmatter(path, state["puts"])
            return real_put(path, text, expect=expect)

        monkeypatch.setattr(undo_mod, "_put_page", racing)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_REFUSED
        assert outcome.reason == undo_mod.REASON_CONFLICT
        assert outcome.ok is False
        assert state["puts"] == undo_mod._MAX_UNDO_ATTEMPTS
        after = _page_bytes(wiki)
        assert after["page0001.md"].decode("utf-8") == state["last"]
        # Nothing else moved: the created sub-page is still there, unchanged.
        assert {k: v for k, v in after.items() if k != "page0001.md"} == {
            k: v for k, v in pages_before.items() if k != "page0001.md"
        }
        assert find_apply_record(plan_id, _wiki_store(wiki)) is not None
        assert last_action_for_plan(plan_id, _wiki_store(wiki)) != UNDO_KIND

    def test_a_created_page_edited_before_the_delete_is_left_in_place(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.page_recompile_undo as undo_mod

        plan_id, _before, _snapshot = _applied(wiki)
        real_delete = undo_mod._delete_page
        edited: dict[str, str] = {}

        def racing(path: Path, *, expect: str) -> bool:
            edited[path.name] = _edit_frontmatter(path, 1)
            return real_delete(path, expect=expect)

        monkeypatch.setattr(undo_mod, "_delete_page", racing)

        outcome = write_undo(_wiki_store(wiki), plan_id=plan_id, config=None)

        assert outcome.action == UNDO_DIRECT, (outcome.reason, outcome.blocked)
        assert outcome.deleted_uids == ()
        (name,) = edited
        assert (wiki / name).read_text(encoding="utf-8") == edited[name]
        record = [
            r for r in read_page_recompile_ledger(_wiki_store(wiki)) if r.get("kind") == UNDO_KIND
        ][-1]
        assert record["deleted"] == []

    def test_a_storage_refusal_reading_a_blob_is_not_turned_into_no_pre_image(
        self, wiki: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.storage import AccessDenied

        plan_id, _before, _snapshot = _applied(wiki)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        blob_id = str(record["pages"][0]["pre_blob_id"])
        assert read_git_blob(_wiki_store(wiki), blob_id) is not None

        class _Refusing:
            def read_blob(self, blob: str, path: object = None) -> bytes:
                raise AccessDenied("history.read", "knowledge", "test")

        monkeypatch.setattr("athenaeum.page_recompile_undo.repository", lambda _root: _Refusing())

        with pytest.raises(AccessDenied):
            read_git_blob(_wiki_store(wiki), blob_id)


class TestUndoAreaOnEveryStoreKind:
    """athenaeum#3618: the apply copies its pre-image into the shared undo area, records
    the entry id, and ``recompile undo`` restores from it, on every storage medium."""

    @pytest.mark.parametrize("kind", ["git", "synced-folder", "plain-directory"])
    def test_undo_restores_from_the_undo_area(self, wiki: Path, kind: str) -> None:
        knowledge = wiki.parent
        config: dict[str, Any] | None = None
        if kind == "git":
            _init_git_repo(knowledge)
        elif kind == "synced-folder":
            config = {"storage": {"history": "none"}}
        page = _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        before = page.read_bytes()
        plan_id = _simple_plan(wiki)

        applied = write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=config)

        assert applied.ok, (applied.reason, applied.issues)
        record = find_apply_record(plan_id, _wiki_store(wiki))
        assert record is not None
        rows = {r["uid"]: r for r in record["pages"]}
        assert rows["page0001"]["undo_id"]
        assert all("undo_id" not in rows[uid] for uid in record["created_uids"])
        assert page.read_bytes() != before
        # Only a git store has a pre-apply commit to read a blob from; this one has none.
        assert read_git_blob(_wiki_store(wiki), rows["page0001"]["pre_blob_id"]) is None

        undone = write_undo(_wiki_store(wiki), plan_id=plan_id, config=config)

        assert undone.action == UNDO_DIRECT, (undone.reason, undone.blocked)
        assert page.read_bytes() == before
        for uid in record["created_uids"]:
            assert not (wiki / f"{uid}.md").exists()

    @pytest.mark.parametrize("kind", ["git", "synced-folder", "plain-directory"])
    def test_an_undo_copy_failure_refuses_the_apply_before_writing(
        self, wiki: Path, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.page_recompile_apply as apply_mod

        knowledge = wiki.parent
        config: dict[str, Any] | None = None
        if kind == "git":
            _init_git_repo(knowledge)
        elif kind == "synced-folder":
            config = {"storage": {"history": "none"}}
        page = _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
        before = page.read_bytes()
        plan_id = _simple_plan(wiki)

        def _refuse(*_a: Any, **_k: Any) -> str:
            raise OSError("undo area is read-only")

        monkeypatch.setattr(apply_mod, "put_undo_for_path", _refuse)
        applied = write_apply(_wiki_store(wiki), plan_id=plan_id, client=None, config=config)

        assert applied.ok is False
        assert "undo copy could not be written" in applied.reason
        assert page.read_bytes() == before
        assert find_apply_record(plan_id, _wiki_store(wiki)) is None
