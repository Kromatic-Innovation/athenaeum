# SPDX-License-Identifier: Apache-2.0
"""`athenaeum correct-notes` (issue athenaeum#1976).

Everything here builds its own wiki fixture under ``tmp_path`` — nothing in
this module reads or writes ``~/knowledge``, and no fixture path is ever a
literal outside ``tmp_path`` (public-safe-lint).

The source fixture page, ``src00001-jamie.md``, carries five Notes bullets
built so one batch exercises every AC6 scenario without a special case:

1. ``Jamie switched teams...``    [^1]  — unique label: drop removes it
   (the orphaned-footnote half of AC2).
2. ``Someone else entirely...``         — uncited: move carries a transport
   footnote (AC2's uncited half).
3. ``Jamie also closed the Beta deal.`` [^2]  — cited, unique label: move
   carries its own footnote across (AC2's cited half, AC3).
4. ``Jamie attended two events...``     [^3]  — cited, label SHARED with
   bullet 5: drop must NOT remove [^3] (the non-orphaned half of AC2).
5. ``Jamie organized a third event...`` [^3]  — shares [^3] with bullet 4,
   stays on the page; its continued reference is what proves bullet 4's
   drop did not orphan the label.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import EXIT_LOCK_HELD, main
from athenaeum.note_corrections import (
    ACTIONS,
    DISPOSITIONS,
    BatchEnvelope,
    CorrectionRecord,
    NoteCorrectionError,
    _parse_sections,
    apply_batch,
    dry_run_report,
    load_batch,
    previously_applied,
    section_id,
)
from athenaeum.storage import runlock
from tests.environ_support import child_environ

SOURCE_UID = "src00001"
TARGET_UID = "tgt00001"

_SOURCE_BODY = """## Notes

- Jamie switched teams at Acme in March.[^1]
- Someone else entirely did something unrelated.
- Jamie also closed the Beta deal.[^2]
- Jamie attended two events this year.[^3]
- Jamie organized a third event in the fall.[^3]

[^1]: **Source:** `drive/d001-jamie-switch.md`
[^2]: **Source:** `drive/d002-jamie-beta.md`
[^3]: **Source:** `drive/d003-jamie-events.md`
"""


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _bid(raw: str) -> str:
    """The stable id :func:`athenaeum.page_decompose.bullet_id` would
    compute for a top-level bullet whose ordinal and exact text are known
    by construction from :data:`_SOURCE_BODY` above."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


BID_1 = f"1-{_bid('- Jamie switched teams at Acme in March.[^1]')}"
BID_2 = f"2-{_bid('- Someone else entirely did something unrelated.')}"
BID_3 = f"3-{_bid('- Jamie also closed the Beta deal.[^2]')}"
BID_4 = f"4-{_bid('- Jamie attended two events this year.[^3]')}"
BID_5 = f"5-{_bid('- Jamie organized a third event in the fall.[^3]')}"


def _write_page(path: Path, *, uid: str, name: str, body: str) -> None:
    path.write_text(
        f"""---
uid: {uid}
type: person
name: {name}
created: 2026-01-01
updated: 2026-01-01
---

{body}""",
        encoding="utf-8",
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A private knowledge root with a source page and one move target."""
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    _write_page(wiki / f"{SOURCE_UID}-jamie.md", uid=SOURCE_UID, name="Jamie", body=_SOURCE_BODY)
    _write_page(
        wiki / f"{TARGET_UID}-jordan.md",
        uid=TARGET_UID,
        name="Jordan",
        body="## Notes\n\n- Jordan likes coffee.[^1]\n\n[^1]: **Source:** `drive/d099-jordan.md`\n",
    )
    return root


_SECTION_BODY = """## Notes

- Jamie switched teams at Acme in March.[^1]

## Enrichment (wrong person)

This paragraph is entirely about a different Jamie and does not belong on
this page.[^2]
It also cites a source shared with another section on this page.[^3]

### Sub detail

Nested detail that must be removed together with its parent section.[^2]

## Keep

This section stays, and its own citation of the shared source is what
proves the drop above did not orphan it.[^3]

[^1]: **Source:** `drive/d001-jamie-switch.md`
[^2]: **Source:** `drive/d002-wrong-jamie.md`
[^3]: **Source:** `drive/d003-shared.md`
"""

#: The stable id the "Enrichment (wrong person)" ## heading computes
#: (first and only occurrence of its exact text) — issue athenaeum#2236.
SECTION_ENRICHMENT_ID = section_id("Enrichment (wrong person)", 1)


@pytest.fixture
def section_workspace(tmp_path: Path) -> Path:
    """A private knowledge root with a section-bearing source page (issue
    athenaeum#2236) — kept separate from ``workspace`` above so section
    tests never perturb the bullet-only fixture's byte-identical digests.
    """
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    _write_page(wiki / f"{SOURCE_UID}-jamie.md", uid=SOURCE_UID, name="Jamie", body=_SECTION_BODY)
    return root


def _write_batch(root: Path, batch_id: str, records: list[dict], *, uid: str = SOURCE_UID) -> Path:
    # Beside the knowledge root: the batch is an operator-named file, and one inside
    # a store location is refused once a store is open there (athenaeum#3486).
    path = root.parent / "batches" / f"{batch_id}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "source_uid": uid,
                "batch_id": batch_id,
                "created_at": "2026-10-06",
                "records": records,
            }
        ),
        encoding="utf-8",
    )
    return path


def _digests(wiki: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(wiki.glob("*.md"))
    }


def _cli_argv(root: Path, batch_path: Path, *extra: str) -> list[str]:
    return ["correct-notes", SOURCE_UID, "--batch", str(batch_path), "--path", str(root), *extra]


class TestLoadBatch:
    def test_round_trips_a_well_formed_batch(self, tmp_path: Path) -> None:
        path = _write_batch(tmp_path, "b1", [{"bullet_id": BID_1, "action": "drop"}])
        envelope = load_batch(path)
        assert envelope.batch_id == "b1"
        assert envelope.source_uid == SOURCE_UID
        assert envelope.records == (CorrectionRecord(bullet_id=BID_1, action="drop"),)

    def test_rejects_invalid_json(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_text("{nope")
        with pytest.raises(NoteCorrectionError):
            load_batch(path)

    def test_rejects_a_non_object(self, tmp_path: Path) -> None:
        path = tmp_path / "bad.json"
        path.write_text("[1, 2]")
        with pytest.raises(NoteCorrectionError):
            load_batch(path)

    @pytest.mark.parametrize("key", ["source_uid", "batch_id", "created_at", "records"])
    def test_rejects_a_missing_required_key(self, tmp_path: Path, key: str) -> None:
        payload = {
            "source_uid": SOURCE_UID,
            "batch_id": "b1",
            "created_at": "2026-10-06",
            "records": [{"bullet_id": BID_1, "action": "drop"}],
        }
        del payload[key]
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(payload))
        with pytest.raises(NoteCorrectionError, match=key):
            load_batch(path)

    def test_rejects_an_unknown_action(self, tmp_path: Path) -> None:
        path = _write_batch(tmp_path, "b1", [{"bullet_id": BID_1, "action": "rename"}])
        with pytest.raises(NoteCorrectionError):
            load_batch(path)

    def test_rejects_a_duplicate_bullet_id_in_one_batch(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b1",
            [
                {"bullet_id": BID_1, "action": "drop"},
                {"bullet_id": BID_1, "action": "drop"},
            ],
        )
        with pytest.raises(NoteCorrectionError, match="duplicate"):
            load_batch(path)

    def test_rejects_a_move_with_no_target_uid(self, tmp_path: Path) -> None:
        path = _write_batch(tmp_path, "b1", [{"bullet_id": BID_1, "action": "move"}])
        with pytest.raises(NoteCorrectionError, match="requires"):
            load_batch(path)

    def test_rejects_a_drop_that_carries_a_target_uid(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path, "b1", [{"bullet_id": BID_1, "action": "drop", "target_uid": TARGET_UID}]
        )
        with pytest.raises(NoteCorrectionError, match="must not carry"):
            load_batch(path)

    def test_actions_closed_set_is_move_and_drop(self) -> None:
        assert ACTIONS == {"move", "drop"}


class TestMoveCited:
    """AC2/AC3: a cited line carries its OWN footnote across."""

    def test_apply_carries_the_definition_and_renumbers_the_marker(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace,
            "b-move-cited",
            [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["moved"]

        source_text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Beta deal" not in source_text
        assert "[^2]: **Source:** `drive/d002-jamie-beta.md`" not in source_text

        target_text = (wiki / f"{TARGET_UID}-jordan.md").read_text(encoding="utf-8")
        assert "- Jamie also closed the Beta deal.[^2]" in target_text
        assert "[^2]: **Source:** `drive/d002-jamie-beta.md`" in target_text


class TestMoveUncited:
    """AC2/AC3: an uncited line gets a transport footnote, never dropped
    for lack of a citation."""

    def test_apply_attaches_a_transport_footnote(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace,
            "b-move-uncited",
            [{"bullet_id": BID_2, "action": "move", "target_uid": TARGET_UID}],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["moved"]

        source_text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Someone else entirely" not in source_text

        target_text = (wiki / f"{TARGET_UID}-jordan.md").read_text(encoding="utf-8")
        assert "- Someone else entirely did something unrelated.[^2]" in target_text
        assert (
            f"moved from {SOURCE_UID} by note-correction b-move-uncited/{BID_2} on"
            in target_text
        )


class TestDropOrphanedFootnote:
    """AC2: dropping the only line that cites a label removes the
    definition too."""

    def test_drop_removes_the_now_orphaned_definition(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace, "b-drop-orphan", [{"bullet_id": BID_1, "action": "drop"}]
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["dropped"]

        text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Jamie switched teams" not in text
        assert "[^1]: **Source:** `drive/d001-jamie-switch.md`" not in text


class TestDropNonOrphanedFootnote:
    """AC2: dropping ONE of two lines sharing a label keeps the definition,
    because the other line still cites it."""

    def test_drop_keeps_the_definition_a_sibling_line_still_cites(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace, "b-drop-shared", [{"bullet_id": BID_4, "action": "drop"}]
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["dropped"]

        text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Jamie attended two events" not in text
        assert "Jamie organized a third event" in text
        assert "[^3]: **Source:** `drive/d003-jamie-events.md`" in text


class TestOrdinalDrift:
    """AC5's single-snapshot rule: a batch that drops an EARLIER bullet and
    moves a LATER one in the same call must resolve the later id against
    the ORIGINAL snapshot, not a re-parsed, already-shifted one — otherwise
    the later id's ordinal would be read against the wrong line."""

    def test_a_drop_and_a_later_move_in_one_batch_both_resolve_correctly(
        self, workspace: Path
    ) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace,
            "b-drift",
            [
                {"bullet_id": BID_1, "action": "drop"},
                {"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID},
            ],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        dispositions = {r.bullet_id: r.disposition for r in outcome.results}
        assert dispositions == {BID_1: "dropped", BID_3: "moved"}

        source_text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Jamie switched teams" not in source_text
        assert "Beta deal" not in source_text
        # The untouched bullets (2, 4, 5) must survive intact and in order.
        assert "Someone else entirely" in source_text
        assert "Jamie attended two events" in source_text
        assert "Jamie organized a third event" in source_text

        target_text = (wiki / f"{TARGET_UID}-jordan.md").read_text(encoding="utf-8")
        assert "Beta deal" in target_text


class TestAllOrNothingRefusal:
    """AC5: one bad record refuses the WHOLE batch before any write."""

    def test_an_unknown_bullet_id_refuses_the_whole_batch(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            workspace,
            "b-bad-id",
            [
                {"bullet_id": BID_2, "action": "drop"},
                {"bullet_id": "99-deadbeefdead", "action": "drop"},
            ],
        )
        with pytest.raises(NoteCorrectionError, match="unknown bullet id"):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert _digests(wiki) == before
        assert not previously_applied(_wiki_store(wiki), "b-bad-id")

    def test_a_missing_move_target_refuses_the_whole_batch(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            workspace,
            "b-bad-target",
            [
                {"bullet_id": BID_1, "action": "drop"},
                {"bullet_id": BID_3, "action": "move", "target_uid": "nope00000"},
            ],
        )
        with pytest.raises(NoteCorrectionError, match="names no wiki page"):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert _digests(wiki) == before

    def test_a_refusal_never_writes_the_ledger(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(workspace, "b-refuse", [{"bullet_id": "bogus", "action": "drop"}])
        with pytest.raises(NoteCorrectionError):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert not (wiki / "_note_corrections_applied.jsonl").exists()


class TestSelfMoveRefused:
    """A `move` whose `target_uid` names the batch's OWN source_uid must
    never reach apply_batch's commit phase: target_cache would then hold
    source_path, the commit loop would write it with the appended bullet,
    and the very next line — the unconditional source write — would
    immediately clobber that with new_source_body (computed from the
    ORIGINAL body, which never saw the append), silently destroying the
    moved line. Confirmed true positive from Sentry/Seer review on PR
    athenaeum#1985; this class is the regression test that would have
    caught it before merge."""

    def test_load_batch_rejects_a_move_onto_its_own_source_uid(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b-self",
            [{"bullet_id": BID_1, "action": "move", "target_uid": SOURCE_UID}],
        )
        with pytest.raises(NoteCorrectionError, match="same as the batch's own source_uid"):
            load_batch(path)

    def test_cli_apply_refuses_and_leaves_the_source_page_byte_unchanged(
        self, workspace: Path
    ) -> None:
        wiki = workspace / "wiki"
        source_file = wiki / f"{SOURCE_UID}-jamie.md"
        before_bytes = source_file.read_bytes()
        batch_path = _write_batch(
            workspace,
            "b-self-cli",
            [{"bullet_id": BID_3, "action": "move", "target_uid": SOURCE_UID}],
        )
        rc = main(_cli_argv(workspace, batch_path))
        assert rc == 1
        # The actual regression: assert the ON-DISK BYTES, not merely a
        # nonzero exit code. A refusal that still left a half-written page
        # (the exact failure mode here) would pass a raises/rc-only test.
        assert source_file.read_bytes() == before_bytes
        assert not (wiki / "_note_corrections_applied.jsonl").exists()

    def test_apply_batch_refuses_a_self_move_even_when_load_batch_is_bypassed(
        self, workspace: Path
    ) -> None:
        """Belt-and-suspenders: _resolve carries its OWN `target_path ==
        source_path` check (see its docstring), independent of
        load_batch's string check — construct the envelope directly,
        skipping load_batch entirely, and confirm apply_batch still
        refuses before any write."""
        wiki = workspace / "wiki"
        source_file = wiki / f"{SOURCE_UID}-jamie.md"
        before_bytes = source_file.read_bytes()
        envelope = BatchEnvelope(
            source_uid=SOURCE_UID,
            batch_id="b-self-resolve",
            created_at="2026-10-06",
            records=(
                CorrectionRecord(bullet_id=BID_3, action="move", target_uid=SOURCE_UID),
            ),
        )
        with pytest.raises(NoteCorrectionError):
            apply_batch(_wiki_store(wiki), envelope)
        assert source_file.read_bytes() == before_bytes
        assert not (wiki / "_note_corrections_applied.jsonl").exists()

    def test_dry_run_reports_a_self_move_as_a_refusal_without_touching_the_page(
        self, workspace: Path
    ) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        envelope = BatchEnvelope(
            source_uid=SOURCE_UID,
            batch_id="b-self-dry",
            created_at="2026-10-06",
            records=(
                CorrectionRecord(bullet_id=BID_3, action="move", target_uid=SOURCE_UID),
            ),
        )
        report = dry_run_report(_wiki_store(wiki), envelope)
        assert report.moved == 0
        assert report.refused_unknown_target == 1
        assert _digests(wiki) == before


class TestSecondApplyIsANoop:
    """AC1: a second apply of the SAME batch_id writes nothing and reports
    every record as 'noop', keyed off the ledger, not off re-resolving
    (now-gone) bullet ids against the mutated page."""

    def test_replaying_the_same_batch_id_is_a_noop(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(workspace, "b-replay", [{"bullet_id": BID_1, "action": "drop"}])
        envelope = load_batch(batch_path)

        first = apply_batch(_wiki_store(wiki), envelope)
        assert [r.disposition for r in first.results] == ["dropped"]
        after_first = _digests(wiki)

        second = apply_batch(_wiki_store(wiki), envelope)
        assert [r.disposition for r in second.results] == ["noop"]
        assert second.replay is True
        assert _digests(wiki) == after_first

        # Exactly one ledger line for this batch, not two.
        ledger_lines = (wiki / "_note_corrections_applied.jsonl").read_text().splitlines()
        parsed = [json.loads(line) for line in ledger_lines]
        matching = [rec for rec in parsed if rec.get("batch_id") == "b-replay"]
        assert len(matching) == 1

    def test_previously_applied_is_false_before_the_first_apply(self, workspace: Path) -> None:
        assert previously_applied(_wiki_store(workspace / "wiki"), "never-run") is False


class TestDryRun:
    def test_dry_run_writes_nothing(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            workspace, "b-dry", [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}]
        )
        report = dry_run_report(_wiki_store(wiki), load_batch(batch_path))
        assert report.moved == 1
        assert report.dropped == 0
        assert _digests(wiki) == before
        assert not (wiki / "_note_corrections_applied.jsonl").exists()
        assert not (workspace / runlock.LOCKFILE_NAME).exists()

    def test_dry_run_counts_refusals_without_raising(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace,
            "b-dry-refuse",
            [
                {"bullet_id": BID_1, "action": "drop"},
                {"bullet_id": "bogus", "action": "drop"},
            ],
        )
        report = dry_run_report(_wiki_store(wiki), load_batch(batch_path))
        assert report.refused_unknown_id == 1
        assert report.moved == 0
        assert report.dropped == 0
        assert report.body_chars_before == report.body_chars_after

    def test_dry_run_body_chars_match_what_apply_would_produce(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace, "b-dry-match", [{"bullet_id": BID_1, "action": "drop"}]
        )
        envelope = load_batch(batch_path)
        report = dry_run_report(_wiki_store(wiki), envelope)
        outcome = apply_batch(_wiki_store(wiki), envelope)
        assert report.body_chars_after == outcome.body_chars_after

    def test_dry_run_reports_a_replay_without_touching_the_page(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace, "b-dry-replay", [{"bullet_id": BID_1, "action": "drop"}]
        )
        envelope = load_batch(batch_path)
        apply_batch(_wiki_store(wiki), envelope)
        before = _digests(wiki)
        report = dry_run_report(_wiki_store(wiki), envelope)
        assert report.replay is True
        assert _digests(wiki) == before


class TestCli:
    def test_apply_via_cli_reports_zero_and_writes(self, workspace: Path) -> None:
        batch_path = _write_batch(workspace, "b-cli", [{"bullet_id": BID_1, "action": "drop"}])
        rc = main(_cli_argv(workspace, batch_path))
        assert rc == 0
        text = (workspace / "wiki" / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Jamie switched teams" not in text

    def test_dry_run_via_cli_writes_nothing(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(workspace, "b-cli-dry", [{"bullet_id": BID_1, "action": "drop"}])
        rc = main(_cli_argv(workspace, batch_path, "--dry-run"))
        assert rc == 0
        assert _digests(wiki) == before

    def test_a_missing_wiki_root_is_refused(self, tmp_path: Path) -> None:
        batch_path = _write_batch(tmp_path, "b-nope", [{"bullet_id": BID_1, "action": "drop"}])
        rc = main(
            [
                "correct-notes",
                SOURCE_UID,
                "--batch",
                str(batch_path),
                "--path",
                str(tmp_path / "nowhere"),
            ]
        )
        assert rc == 1

    def test_a_batch_whose_source_uid_does_not_match_the_cli_uid_is_refused(
        self, workspace: Path
    ) -> None:
        batch_path = _write_batch(
            workspace, "b-mismatch", [{"bullet_id": BID_1, "action": "drop"}], uid="other-uid"
        )
        rc = main(_cli_argv(workspace, batch_path))
        assert rc == 1
        text = (workspace / "wiki" / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Jamie switched teams" in text

    def test_a_malformed_batch_file_is_refused(self, workspace: Path) -> None:
        batch_path = workspace / "bad.json"
        batch_path.write_text("{nope")
        rc = main(_cli_argv(workspace, batch_path))
        assert rc == 1


class TestRunLock:
    def test_dry_run_does_not_take_the_lock(self, workspace: Path) -> None:
        batch_path = _write_batch(workspace, "b-lock-dry", [{"bullet_id": BID_1, "action": "drop"}])
        main(_cli_argv(workspace, batch_path, "--dry-run"))
        assert not (workspace / runlock.LOCKFILE_NAME).exists()

    def test_apply_takes_the_lock(self, workspace: Path) -> None:
        batch_path = _write_batch(
            workspace, "b-lock-apply", [{"bullet_id": BID_1, "action": "drop"}]
        )
        assert main(_cli_argv(workspace, batch_path)) == 0
        assert (workspace / runlock.LOCKFILE_NAME).exists()

    def test_apply_refuses_and_writes_nothing_while_the_lock_is_held(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            workspace, "b-lock-held", [{"bullet_id": BID_1, "action": "drop"}]
        )
        holder = runlock.RunLock(workspace)
        holder.acquire()
        try:
            assert main(_cli_argv(workspace, batch_path)) == EXIT_LOCK_HELD
        finally:
            holder.release()
        assert _digests(wiki) == before


class TestNoLLM:
    """AC6: this pass is tier-0 — it must not reach the LLM chain at all."""

    def test_no_provider_is_constructed_during_an_apply(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.provider as provider

        def _boom(*args: object, **kwargs: object) -> str:
            raise AssertionError("correct-notes must not resolve an LLM provider")

        monkeypatch.setattr(provider, "resolve_provider", _boom)
        monkeypatch.setattr(provider, "preflight_provider", _boom)
        batch_path = _write_batch(workspace, "b-no-llm", [{"bullet_id": BID_1, "action": "drop"}])
        assert main(_cli_argv(workspace, batch_path)) == 0

    def test_an_apply_never_imports_the_llm_chain(self, workspace: Path) -> None:
        """A subprocess, because the in-process suite has already imported
        half the tree — only a clean interpreter can tell what THIS command
        pulls in."""
        batch_path = _write_batch(
            workspace, "b-no-llm-sub", [{"bullet_id": BID_1, "action": "drop"}]
        )
        argv = _cli_argv(workspace, batch_path)
        probe = (
            "import json, sys\n"
            "from athenaeum.cli import main\n"
            f"rc = main({argv!r})\n"
            "print(json.dumps({'rc': rc, 'llm': sorted(\n"
            "    m for m in sys.modules\n"
            "    if m in ('anthropic', 'athenaeum.librarian', 'athenaeum.tiers',\n"
            "             'athenaeum.batch', 'athenaeum.merge')\n"
            ")}))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            env=child_environ({
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                "PATH": "/usr/bin:/bin",
                "HOME": str(workspace.parent),
                "ATHENAEUM_CACHE_DIR": str(workspace.parent / "cache"),
            }),
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        assert result["rc"] == 0
        assert result["llm"] == []


class TestLedgerShape:
    def test_ledger_dispositions_sum_to_records_total(self, workspace: Path) -> None:
        wiki = workspace / "wiki"
        batch_path = _write_batch(
            workspace,
            "b-ledger",
            [
                {"bullet_id": BID_1, "action": "drop"},
                {"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID},
            ],
        )
        apply_batch(_wiki_store(wiki), load_batch(batch_path))
        lines = (wiki / "_note_corrections_applied.jsonl").read_text().splitlines()
        record = json.loads(lines[-1])
        assert record["batch_id"] == "b-ledger"
        assert record["records_total"] == 2
        assert sum(record["dispositions"].values()) == 2
        assert set(record["dispositions"]) <= set(DISPOSITIONS)
        assert "body_chars_before" in record and "body_chars_after" in record


class TestBatchEnvelopeIsFrozen:
    def test_envelope_and_record_are_immutable(self) -> None:
        envelope = BatchEnvelope(
            source_uid=SOURCE_UID,
            batch_id="b1",
            created_at="2026-10-06",
            records=(CorrectionRecord(bullet_id=BID_1, action="drop"),),
        )
        with pytest.raises(Exception):
            envelope.batch_id = "other"  # type: ignore[misc]


# --- section drop (issue athenaeum#2236) ------------------------------------


class TestSectionId:
    """AC1's id derivation, :func:`section_id`, in isolation."""

    def test_same_text_increments_the_ordinal(self) -> None:
        assert section_id("Notes", 1) == "notes-1"
        assert section_id("Notes", 2) == "notes-2"

    def test_slugifies_punctuation_and_case(self) -> None:
        assert section_id("Notes (Draft)!!", 1) == "notes-draft-1"

    def test_a_heading_with_no_alnum_text_falls_back_to_a_placeholder_slug(self) -> None:
        assert section_id("---", 1) == "section-1"


class TestParseSections:
    """AC2: :func:`_parse_sections`' own unit coverage of the boundary rule
    and the ambiguity case :func:`section_id`'s docstring describes."""

    def test_two_headings_that_slugify_identically_are_both_excluded(self) -> None:
        body = "## Notes (Draft)\n\nFirst.\n\n## Notes [Draft]\n\nSecond.\n"
        assert _parse_sections(body) == {}

    def test_an_unrelated_heading_does_not_perturb_a_later_ones_id(self) -> None:
        body = "## Alpha\n\nx\n\n## Notes\n\ny\n"
        spans = _parse_sections(body)
        assert "notes-1" in spans

    def test_a_nested_subsection_stays_inside_the_parents_span(self) -> None:
        spans = _parse_sections(_SECTION_BODY)
        span = spans[SECTION_ENRICHMENT_ID]
        lines = _SECTION_BODY.split("\n")
        assert lines[span.start_line] == "## Enrichment (wrong person)"
        # The span ends exactly at the next ##, so "### Sub detail" (level 3)
        # is included and "## Keep" (level 2) is not.
        assert lines[span.end_line] == "## Keep"
        assert any("### Sub detail" in lines[i] for i in range(span.start_line, span.end_line))


class TestLoadBatchSections:
    def test_round_trips_a_section_drop_record(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path, "b1", [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}]
        )
        envelope = load_batch(path)
        assert envelope.records == (
            CorrectionRecord(section_id=SECTION_ENRICHMENT_ID, action="drop"),
        )

    def test_rejects_a_record_with_both_bullet_id_and_section_id(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b1",
            [{"bullet_id": BID_1, "section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        with pytest.raises(NoteCorrectionError, match="exactly one"):
            load_batch(path)

    def test_rejects_a_record_with_neither_bullet_id_nor_section_id(self, tmp_path: Path) -> None:
        path = _write_batch(tmp_path, "b1", [{"action": "drop"}])
        with pytest.raises(NoteCorrectionError, match="must carry"):
            load_batch(path)

    def test_rejects_a_section_move(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b1",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "move", "target_uid": TARGET_UID}],
        )
        with pytest.raises(NoteCorrectionError, match="section move is not supported"):
            load_batch(path)

    def test_rejects_a_section_drop_that_carries_a_target_uid(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b1",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop", "target_uid": TARGET_UID}],
        )
        with pytest.raises(NoteCorrectionError, match="must not carry"):
            load_batch(path)

    def test_rejects_a_duplicate_section_id_in_one_batch(self, tmp_path: Path) -> None:
        path = _write_batch(
            tmp_path,
            "b1",
            [
                {"section_id": SECTION_ENRICHMENT_ID, "action": "drop"},
                {"section_id": SECTION_ENRICHMENT_ID, "action": "drop"},
            ],
        )
        with pytest.raises(NoteCorrectionError, match="duplicate"):
            load_batch(path)


class TestDropSection:
    """AC1/AC3: drop a whole prose ``##`` section, its nested subsection,
    and get bullet-drop's identical footnote reference handling."""

    def test_drops_the_section_and_its_nested_subsection(self, section_workspace: Path) -> None:
        wiki = section_workspace / "wiki"
        batch_path = _write_batch(
            section_workspace,
            "b-section-drop",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["dropped"]

        text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Enrichment" not in text
        assert "Sub detail" not in text
        assert "Nested detail" not in text
        # Untouched sections survive, in order.
        assert "Jamie switched teams" in text
        assert "## Keep" in text

    def test_an_unshared_footnote_is_removed_and_a_shared_one_survives(
        self, section_workspace: Path
    ) -> None:
        wiki = section_workspace / "wiki"
        batch_path = _write_batch(
            section_workspace,
            "b-section-footnotes",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        apply_batch(_wiki_store(wiki), load_batch(batch_path))
        text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "[^2]: **Source:** `drive/d002-wrong-jamie.md`" not in text
        assert "[^3]: **Source:** `drive/d003-shared.md`" in text
        assert "[^1]: **Source:** `drive/d001-jamie-switch.md`" in text


class TestDropLastSection:
    """Regression: the LAST ``##`` heading's span has no following heading
    to bound it, so a naive end-of-body boundary would swallow the
    page-bottom footnote-definitions block outright -- deleting every
    definition regardless of whether something EARLIER on the page still
    cites it, bypassing the orphan check entirely rather than failing it.
    """

    def test_dropping_the_last_section_keeps_a_footnote_cited_earlier(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        body = (
            "## Notes\n\n"
            "- Jamie switched teams at Acme in March.[^1]\n\n"
            "## Enrichment (wrong person)\n\n"
            "This whole section is about a different Jamie.[^2]\n\n"
            "[^1]: **Source:** `drive/d001-jamie-switch.md`\n"
            "[^2]: **Source:** `drive/d002-wrong-jamie.md`\n"
        )
        _write_page(wiki / f"{SOURCE_UID}-jamie.md", uid=SOURCE_UID, name="Jamie", body=body)
        last_section_id = section_id("Enrichment (wrong person)", 1)

        batch_path = _write_batch(
            root, "b-last-section", [{"section_id": last_section_id, "action": "drop"}]
        )
        apply_batch(_wiki_store(wiki), load_batch(batch_path))
        text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Enrichment" not in text
        assert "Jamie switched teams" in text
        # The bug this guards: the dropped LAST section's naive end-of-body
        # boundary must not have swallowed [^1]'s definition even though
        # nothing in the dropped section cites it.
        assert "[^1]: **Source:** `drive/d001-jamie-switch.md`" in text
        assert "[^2]: **Source:** `drive/d002-wrong-jamie.md`" not in text


class TestSectionRefusal:
    """AC2: an unknown or ambiguous section_id refuses the WHOLE batch,
    through the same bucket an unknown bullet_id already hits."""

    def test_an_unknown_section_id_refuses_the_whole_batch(self, section_workspace: Path) -> None:
        wiki = section_workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            section_workspace,
            "b-section-bad-id",
            [{"section_id": "nonexistent-1", "action": "drop"}],
        )
        with pytest.raises(NoteCorrectionError, match="unknown section id"):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert _digests(wiki) == before
        assert not previously_applied(_wiki_store(wiki), "b-section-bad-id")

    def test_an_ambiguous_section_id_refuses_the_whole_batch(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        body = "## Notes (Draft)\n\nFirst section.\n\n## Notes [Draft]\n\nSecond section.\n"
        _write_page(wiki / f"{SOURCE_UID}-jamie.md", uid=SOURCE_UID, name="Jamie", body=body)
        before = _digests(wiki)
        batch_path = _write_batch(
            root, "b-section-ambiguous", [{"section_id": "notes-draft-1", "action": "drop"}]
        )
        with pytest.raises(NoteCorrectionError, match="unknown section id"):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert _digests(wiki) == before


class TestSectionDryRun:
    def test_dry_run_reports_a_section_drop_without_writing(self, section_workspace: Path) -> None:
        wiki = section_workspace / "wiki"
        before = _digests(wiki)
        batch_path = _write_batch(
            section_workspace,
            "b-section-dry",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        report = dry_run_report(_wiki_store(wiki), load_batch(batch_path))
        assert report.dropped == 1
        assert report.moved == 0
        assert report.body_chars_after < report.body_chars_before
        assert _digests(wiki) == before
        assert not (wiki / "_note_corrections_applied.jsonl").exists()


class TestSectionLedger:
    def test_apply_writes_one_ledger_row_for_a_section_drop(self, section_workspace: Path) -> None:
        wiki = section_workspace / "wiki"
        batch_path = _write_batch(
            section_workspace,
            "b-section-ledger",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        apply_batch(_wiki_store(wiki), load_batch(batch_path))
        lines = (wiki / "_note_corrections_applied.jsonl").read_text().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["batch_id"] == "b-section-ledger"
        assert record["dispositions"] == {"dropped": 1}


class TestSectionCliOutputNeverLeaksText:
    """AC4: neither mode ever prints the dropped section's heading/prose."""

    def test_dry_run_and_apply_never_print_the_heading_text(
        self, section_workspace: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        dry_batch = _write_batch(
            section_workspace,
            "b-section-cli-dry",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        assert main(_cli_argv(section_workspace, dry_batch, "--dry-run")) == 0
        dry_out = capsys.readouterr().out
        assert "Enrichment" not in dry_out
        assert "wrong person" not in dry_out

        apply_batch_path = _write_batch(
            section_workspace,
            "b-section-cli-apply",
            [{"section_id": SECTION_ENRICHMENT_ID, "action": "drop"}],
        )
        assert main(_cli_argv(section_workspace, apply_batch_path)) == 0
        apply_out = capsys.readouterr().out
        assert "Enrichment" not in apply_out
        assert "wrong person" not in apply_out


class _RacingFiles:
    """The files view of a directory, with a concurrent writer that acts just before
    each ``put`` -- after ``apply_batch`` has read, before it writes."""

    def __init__(self, files, before_put) -> None:
        self._files = files
        self._before_put = before_put

    def put(self, name, data, **kwargs):
        self._before_put(name)
        return self._files.put(name, data, **kwargs)

    def __getattr__(self, name):
        return getattr(self._files, name)


def _race_on_put(monkeypatch: pytest.MonkeyPatch, before_put) -> None:
    from athenaeum import note_corrections

    real = note_corrections.dir_view

    class _View:
        def __init__(self, root) -> None:
            self._view = real(root)
            self.files = _RacingFiles(self._view.files, before_put)

        def __getattr__(self, name):
            return getattr(self._view, name)

    monkeypatch.setattr(note_corrections, "dir_view", _View)


def _bump(page: Path, name_line: str, extra: str) -> None:
    page.write_text(
        page.read_text(encoding="utf-8").replace(name_line, f"{name_line}{extra}\n", 1),
        encoding="utf-8",
    )


class TestStorageConflicts:
    """Every page is written only at the version that was read. A page another writer
    changed in between is read again and the batch re-planned; pages that never settle
    raise ``ConflictError`` and the ledger is not written."""

    def test_a_concurrent_edit_to_the_target_is_merged(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki = workspace / "wiki"
        target = wiki / f"{TARGET_UID}-jordan.md"
        raced: list[str] = []

        def other_writer(name: str) -> None:
            if not raced:
                raced.append(name)
                _bump(target, "name: Jordan\n", "nickname: JJ")

        _race_on_put(monkeypatch, other_writer)
        batch_path = _write_batch(
            workspace,
            "b-race-target",
            [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["moved"]
        target_text = target.read_text(encoding="utf-8")
        assert "nickname: JJ" in target_text  # the concurrent edit survived
        assert target_text.count("Jamie also closed the Beta deal.") == 1
        source_text = (wiki / f"{SOURCE_UID}-jamie.md").read_text(encoding="utf-8")
        assert "Beta deal" not in source_text
        assert previously_applied(_wiki_store(wiki), "b-race-target")

    def test_a_target_already_written_is_not_written_twice(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wiki = workspace / "wiki"
        source = wiki / f"{SOURCE_UID}-jamie.md"
        raced: list[str] = []

        def other_writer(name: str) -> None:
            if name == source.name and not raced:
                raced.append(name)
                _bump(source, "name: Jamie\n", "nickname: J")

        _race_on_put(monkeypatch, other_writer)
        batch_path = _write_batch(
            workspace,
            "b-race-source",
            [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}],
        )
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["moved"]
        target_text = (wiki / f"{TARGET_UID}-jordan.md").read_text(encoding="utf-8")
        assert target_text.count("Jamie also closed the Beta deal.") == 1
        source_text = source.read_text(encoding="utf-8")
        assert "nickname: J" in source_text  # the concurrent edit survived
        assert "Beta deal" not in source_text

    def test_pages_that_never_settle_raise_and_write_no_ledger(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.storage import ConflictError

        wiki = workspace / "wiki"
        target = wiki / f"{TARGET_UID}-jordan.md"
        source = wiki / f"{SOURCE_UID}-jamie.md"
        source_before = source.read_text(encoding="utf-8")
        count: list[str] = []

        def other_writer(name: str) -> None:
            count.append(name)
            _bump(target, "name: Jordan\n", f"edit_{len(count)}: x")

        _race_on_put(monkeypatch, other_writer)
        batch_path = _write_batch(
            workspace,
            "b-race-never",
            [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}],
        )
        with pytest.raises(ConflictError):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert len(count) == 5
        assert source.read_text(encoding="utf-8") == source_before
        assert "Beta deal" not in target.read_text(encoding="utf-8")
        assert not previously_applied(_wiki_store(wiki), "b-race-never")

    @pytest.mark.parametrize(
        ("bullet", "text"),
        [(BID_3, "Jamie also closed the Beta deal."), (BID_2, "Someone else entirely")],
        ids=["cited", "uncited"],
    )
    def test_a_retry_after_a_half_applied_batch_moves_the_bullet_once(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, bullet: str, text: str
    ) -> None:
        from athenaeum.storage import ConflictError

        wiki = workspace / "wiki"
        source = wiki / f"{SOURCE_UID}-jamie.md"
        target = wiki / f"{TARGET_UID}-jordan.md"
        quiet: list[bool] = []
        count: list[str] = []

        def other_writer(name: str) -> None:
            if name == source.name and not quiet:
                count.append(name)
                _bump(source, "name: Jamie\n", f"edit_{len(count)}: x")

        _race_on_put(monkeypatch, other_writer)
        batch_path = _write_batch(
            workspace,
            "b-half-applied",
            [{"bullet_id": bullet, "action": "move", "target_uid": TARGET_UID}],
        )
        with pytest.raises(ConflictError):
            apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert target.read_text(encoding="utf-8").count(text) == 1  # landed
        assert text in source.read_text(encoding="utf-8")  # source still has it
        assert not previously_applied(_wiki_store(wiki), "b-half-applied")

        quiet.append(True)  # the source writer has stopped
        outcome = apply_batch(_wiki_store(wiki), load_batch(batch_path))
        assert [r.disposition for r in outcome.results] == ["moved"]
        assert target.read_text(encoding="utf-8").count(text) == 1
        assert text not in source.read_text(encoding="utf-8")
        assert previously_applied(_wiki_store(wiki), "b-half-applied")


def test_previously_applied_fails_open_when_given_no_store() -> None:
    """A ledger that cannot be reached counts as "not yet applied" (athenaeum#3919):
    handing it something that is not a store no longer raises ``TypeError`` from the
    seam, but ``AttributeError`` from ``store.directory``, and still fails open."""
    assert previously_applied(object(), "any-batch") is False  # type: ignore[arg-type]


def test_a_move_puts_no_text_onto_a_looser_page(workspace: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "vault": {
                    "backing_store": "markdown",
                    "surface_root": "vault",
                    "sensitive": True,
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                }
            },
        },
        "privacy": {
            "labels": {
                "order": ["open", "internal", "confidential", "personal"],
                "unlabelled": "internal",
                "private_part": {"store": "vault"},
            }
        },
    }
    (workspace / "athenaeum.yaml").write_text(json.dumps(config), encoding="utf-8")
    wiki = workspace / "wiki"
    page = wiki / f"{SOURCE_UID}-jamie.md"
    page.write_text(page.read_text().replace("---\n", "---\naccess: confidential\n", 1))
    before = _digests(wiki)
    batch_path = _write_batch(
        workspace, "b-label", [{"bullet_id": BID_3, "action": "move", "target_uid": TARGET_UID}]
    )

    with pytest.raises(NoteCorrectionError, match="privacy.labels"):
        apply_batch(_wiki_store(wiki), load_batch(batch_path))

    assert _digests(wiki) == before
