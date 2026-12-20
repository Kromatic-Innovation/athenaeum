# SPDX-License-Identifier: Apache-2.0
"""Tests for the durable transcript-receipt ledger (issue athenaeum#753, Option A).

Covers:

* :mod:`athenaeum.transcript_receipts` — schema, no-plaintext, single-appender
  (``RunLock``), idempotent append, lookup by ``(origin_scope, memory_digest)``,
  the prefix-digest tamper/resume signal, and the sealer seam (noop + fake).
* ``athenaeum.config.resolve_transcript_receipts_enabled`` — default off,
  yaml, env precedence.
* ``resolutions._transcript_authorizes_correct`` — the receipt-aware gate,
  including the flag-off byte-identical pin and the athenaeum#752
  frontmatter-forgery pin extended to the receipt path.
* :class:`athenaeum.transcript_receipts.ReceiptsRunStats` and
  ``librarian._write_transcript_receipts`` — issue athenaeum#2129: the
  per-run counts, and the log line + run-summary phase entry that make a
  ZERO-receipt nightly visible instead of silent.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.config import resolve_transcript_receipts_enabled
from athenaeum.models import AutoMemoryFile
from athenaeum.resolutions import ResolutionProposal, _transcript_authorizes_correct
from athenaeum.storage.runlock import RunLock
from athenaeum.transcript_receipts import (
    LockNotHeld,
    NoopSealer,
    ReceiptEntry,
    ReceiptRun,
    ReceiptsRunStats,
    SealRecord,
    append_receipt,
    classify_for_correct_gate,
    compute_transcript_prefix,
    iter_receipts,
    lookup_receipt,
    memory_digest,
    partition_path,
    prefix_matches_receipt,
    write_receipt_for_origin,
    write_receipts_for_files,
)
from tests import witness_helpers as wh

# ---------------------------------------------------------------------------
# Fixture builders (mirrors tests/test_correct_authorship_gate.py's shapes)
# ---------------------------------------------------------------------------


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _write_member(
    scope_dir: Path,
    filename: str,
    *,
    body: str,
    session_id: str | None = "sess1",
    turn: int | None = 3,
    source_type: str | None = None,
) -> Path:
    scope_dir.mkdir(parents=True, exist_ok=True)
    lines = ["---"]
    if session_id is not None:
        lines.append(f"originSessionId: {session_id}")
    if turn is not None:
        lines.append(f"originTurn: {turn}")
    if source_type is not None:
        lines.append(f"source_type: {source_type}")
    lines.append("---")
    lines.append("")
    path = scope_dir / filename
    path.write_text("\n".join(lines) + "\n" + body, encoding="utf-8")
    return path


def _write_transcript(
    projects_root: Path, scope: str, session_id: str, records: list[dict[str, object]]
) -> Path:
    scope_dir = projects_root / scope
    scope_dir.mkdir(parents=True, exist_ok=True)
    path = scope_dir / f"{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _user_record(text: str) -> dict[str, object]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _proposal(action: str, winner: str, confidence: float = 0.95) -> ResolutionProposal:
    return ResolutionProposal(
        recommended_winner=winner,  # type: ignore[arg-type]
        action=action,  # type: ignore[arg-type]
        rationale=f"test-{action}",
        confidence=confidence,
        source_precedence_used=["a:user > b:unsourced"],
    )


# ---------------------------------------------------------------------------
# Schema + no plaintext
# ---------------------------------------------------------------------------


class TestReceiptSchema:
    def test_round_trip(self) -> None:
        entry = ReceiptEntry(
            origin_scope="scopeA",
            memory_digest=memory_digest("the winning claim"),
            channel="user-stated",
            origin_session_id="sess1",
            origin_turn=3,
            utterance_digest="deadbeef",
            transcript_prefix_digest="cafef00d",
            transcript_line_count=1,
            recorded_at="2026-10-09T00:00:00Z",
        )
        rebuilt = ReceiptEntry.from_dict(entry.to_dict())
        assert rebuilt == entry

    def test_no_plaintext_in_any_field(self, tmp_path: Path) -> None:
        claim = "a very specific secret claim nobody else should see"
        utterance = "the user literally said: " + claim
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record(utterance)])
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                _wiki_store(tmp_path / "knowledge" / "wiki"),
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim=claim,
                projects_root=pr,
                lock=lock,
            )
        assert entry is not None
        serialized = json.dumps(entry.to_dict())
        assert claim not in serialized
        assert claim.lower() not in serialized.lower()
        assert utterance not in serialized
        assert utterance.lower() not in serialized.lower()


# ---------------------------------------------------------------------------
# Single-appender enforced
# ---------------------------------------------------------------------------


class TestLockEnforcement:
    def test_append_without_acquired_lock_raises(self, tmp_path: Path) -> None:
        lock = RunLock(tmp_path)  # never acquired
        entry = ReceiptEntry(
            origin_scope="s", memory_digest="d", channel="user-stated", recorded_at="2026-10-09"
        )
        with pytest.raises(LockNotHeld):
            append_receipt(_wiki_store(tmp_path / "knowledge" / "wiki"), entry, lock=lock)

    def test_append_with_acquired_lock_succeeds(self, tmp_path: Path) -> None:
        lock = RunLock(tmp_path)
        entry = ReceiptEntry(
            origin_scope="s", memory_digest="d", channel="user-stated", recorded_at="2026-10-09"
        )
        with lock:
            path = append_receipt(_wiki_store(tmp_path / "knowledge" / "wiki"), entry, lock=lock)
        assert path.exists()


# ---------------------------------------------------------------------------
# Intake discovery never treats the ledger as intake
# ---------------------------------------------------------------------------


def test_ledger_lives_outside_auto_memory_intake_roots(tmp_path: Path, content_reader) -> None:
    """A receipt ledger under ``wiki/`` is never swept up as auto-memory intake.

    Uses ``config=None`` (the DEFAULT ``recall.extra_intake_roots`` —
    ``["raw/auto-memory"]``) with a real memory file ALSO present, so the
    assertion is "discovery finds exactly the real memory, never the
    ledger" rather than "discovery finds nothing" (which would hold
    trivially for an unrelated reason — an explicit ``config={}`` configures
    ZERO intake roots and returns ``[]`` regardless of what's on disk).
    """
    from athenaeum.intake import discover_auto_memory_files

    knowledge_root = tmp_path
    wiki = knowledge_root / "wiki"
    store = _wiki_store(wiki)
    lock = RunLock(knowledge_root)
    with lock:
        append_receipt(
            store,
            ReceiptEntry(
                origin_scope="s", memory_digest="d", channel="user-stated", recorded_at="2026-10"
            ),
            lock=lock,
        )
    assert (wiki / "_transcript_receipts" / "2026-10.jsonl").exists()

    scope_dir = knowledge_root / "raw" / "auto-memory" / "scopeA"
    member = _write_member(scope_dir, "feedback_real.md", body="a real memory")

    found = discover_auto_memory_files(
        storage.as_store(knowledge_root),
        config=None,
        reader=content_reader,
    )
    assert [f.path for f in found] == [member]


# ---------------------------------------------------------------------------
# Writer entrypoint
# ---------------------------------------------------------------------------


class TestWriteReceiptForOrigin:
    def test_unavailable_transcript_writes_no_receipt(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        pr.mkdir()
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                _wiki_store(tmp_path / "knowledge" / "wiki"),
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="claim",
                projects_root=pr,
                lock=lock,
            )
        assert entry is None
        assert iter_receipts(_wiki_store(tmp_path / "knowledge" / "wiki")) == []

    def test_no_session_id_writes_no_receipt(self, tmp_path: Path) -> None:
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                _wiki_store(tmp_path / "knowledge" / "wiki"),
                origin_scope="scopeA",
                origin_session_id=None,
                origin_turn=None,
                claim="claim",
                projects_root=tmp_path / "projects",
                lock=lock,
            )
        assert entry is None

    def test_user_stated_writes_receipt_findable_by_digest(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
        assert entry is not None
        assert entry.channel == "user-stated"
        found = lookup_receipt(store, "scopeA", memory_digest("the winning claim"))
        assert found == entry

    def test_rerun_is_idempotent_no_duplicate_line(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
            write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
        assert len(iter_receipts(store)) == 1

    def test_resumed_session_unchanged_utterance_mints_no_second_receipt(
        self, tmp_path: Path
    ) -> None:
        """athenaeum#2048 AC3: growth elsewhere in the transcript, with the
        matching utterance unchanged, must not accrete a receipt per night."""
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        kwargs: dict[str, Any] = dict(
            origin_scope="scopeA",
            origin_session_id="sess1",
            origin_turn=3,
            claim="the winning claim",
            projects_root=pr,
            lock=lock,
        )
        with lock:
            first = write_receipt_for_origin(store, **kwargs)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(_user_record("a later turn")) + "\n")
            second = write_receipt_for_origin(store, **kwargs)
        assert first is not None and second == first
        assert len(iter_receipts(store)) == 1
        # The old receipt still verifies against the grown transcript.
        assert prefix_matches_receipt(path, first)

    def test_resumed_session_changed_utterance_mints_a_successor(self, tmp_path: Path) -> None:
        """athenaeum#2048 AC3: once the matching utterance appears (channel and
        utterance digest change), a new, larger verified receipt is minted."""
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("unrelated")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        kwargs: dict[str, Any] = dict(
            origin_scope="scopeA",
            origin_session_id="sess1",
            origin_turn=3,
            claim="the winning claim",
            projects_root=pr,
            lock=lock,
        )
        with lock:
            first = write_receipt_for_origin(store, **kwargs)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(_user_record("the winning claim")) + "\n")
            second = write_receipt_for_origin(store, **kwargs)
        assert first is not None and second is not None
        assert first.channel == "inferred" and second.channel == "user-stated"
        assert second.transcript_line_count > first.transcript_line_count
        assert len(iter_receipts(store)) == 2

    def test_tampered_transcript_rerun_refuses_and_does_not_launder(self, tmp_path: Path) -> None:
        """Anti-laundering (issue athenaeum#753 review): a transcript edited
        between two nightly runs must NOT get a fresh, legitimate-looking
        receipt on the second run — that would erase the tamper signal the
        gate relies on after exactly one night.
        """
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            first = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
            assert first is not None
            # Tamper: rewrite the line the receipt covers.
            path.write_text(
                json.dumps(_user_record("the winning claim -- edited by an agent")) + "\n",
                encoding="utf-8",
            )
            second = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
        # Refuses to write anything new over the tampered content.
        assert second is None
        receipts = iter_receipts(store)
        assert len(receipts) == 1
        assert receipts[0] == first

        # The gate must still see the ORIGINAL receipt's now-mismatching
        # prefix — not a laundered replacement.
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            3,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is False
        assert ref.startswith("transcript-modified")

    def test_rolled_off_since_last_receipt_returns_existing_without_writing(
        self, tmp_path: Path
    ) -> None:
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            first = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
            )
            pr_rolled_off = tmp_path / "projects_rolled_off"
            pr_rolled_off.mkdir()
            second = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr_rolled_off,
                lock=lock,
            )
        assert second == first
        assert len(iter_receipts(store)) == 1


# ---------------------------------------------------------------------------
# Witness attestation integration (issue athenaeum#2158): write_receipt_for_
# origin joins a "user-stated" claim against a fixture athenaeum-witness ledger.
# ---------------------------------------------------------------------------


def _append_witness_turn(d: Path, **kwargs: Any) -> Any:
    text = str(kwargs.pop("_text", "the user literally said: the winning claim, right here"))
    device = kwargs.pop("device", None)
    tier = kwargs.pop("tier", "file")
    defaults: dict[str, Any] = {
        "kind": "turn",
        "harness": "claude-code",
        "harness_version": "2.1.308",
        "hook_version": wh.HOOK_VERSION,
        "session": "sess1",
        "turn": 1,
        "prompt_id": "p1",
        "prompt_kind": "human",
        "prompt_digest": wh.canon.digest(wh.canon.normalize(text)),
        "raw_digest": wh.canon.digest(text),
        "prompt_chars": len(text),
        "channel": "interactive",
        "resumed": False,
        "signals": {"entrypoint": "cli"},
    }
    defaults.update(kwargs)
    if device is not None:
        for k in ("kind", "session"):
            defaults.pop(k, None)
        return wh.signed_turn(d, device=device, tier=tier, session="sess1", **defaults)
    return wh.append_line(d, **defaults)


def _witnessable_human_record(
    text: str,
    *,
    prompt_id: str = "p1",
    origin_kind: str | None = "human",
    prompt_source: str | None = "typed",
    is_sidechain: bool = False,
) -> dict[str, object]:
    record: dict[str, object] = {
        "type": "user",
        "message": {"role": "user", "content": text},
        "promptId": prompt_id,
        "isSidechain": is_sidechain,
    }
    if origin_kind is not None:
        record["origin"] = {"kind": origin_kind}
    if prompt_source is not None:
        record["promptSource"] = prompt_source
    return record


class TestWitnessAttestationIntegration:
    def test_hit_upgrades_channel_to_witnessed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        _append_witness_turn(witness_dir, _text=text)

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        config = {"librarian": {"witness_attestation_enabled": True}}
        run = ReceiptRun(store, config=config)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.channel == "witnessed"
        assert entry.witness_tag == "typed"
        assert entry.witness_ref is not None and entry.witness_ref.endswith(":1")
        assert entry.witness_miss is None
        # No plaintext leaks through the new fields either.
        serialized = json.dumps(entry.to_dict())
        assert "the winning claim" not in serialized
        assert text not in serialized

    def test_miss_stays_user_stated_with_a_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        _append_witness_turn(witness_dir, _text=text, channel="headless")

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        config = {"librarian": {"witness_attestation_enabled": True}}
        run = ReceiptRun(store, config=config)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.channel == "user-stated"
        assert entry.witness_miss == "channel-not-interactive:headless"

    def test_flag_off_never_upgrades_even_with_a_matching_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        _append_witness_turn(witness_dir, _text=text)  # would hit if the flag were on

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                # No `run=` -> defaults to `ReceiptRun(wiki_root)`, config=None.
            )
        assert entry is not None
        assert entry.channel == "user-stated"
        assert entry.witness_miss == "flag-off"
        assert entry.schema_version == 2  # the schema bump applies regardless

    def test_v1_receipt_still_parses_and_is_never_rewritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC: "Receipts written with schema v1 still parse, and are never
        rewritten." A v1-shaped line (no witness_*/transcript_* keys, and no
        schema_version key at all -- the EARLIEST possible v1 shape, before
        even that field existed) is written directly, then a run that would
        otherwise mint a successor for a DIFFERENT, unrelated claim must
        leave the original line's bytes untouched."""
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        partition = partition_path(store, "2026-09")
        partition.parent.mkdir(parents=True, exist_ok=True)
        v1_line = json.dumps(
            {
                "origin_scope": "scopeA",
                "memory_digest": memory_digest("an old pre-athenaeum#2158 claim"),
                "channel": "user-stated",
                "origin_session_id": "sess-old",
                "origin_turn": 1,
                "utterance_digest": "deadbeef",
                "transcript_prefix_digest": "cafef00d",
                "transcript_line_count": 1,
                "recorded_at": "2026-09-01T00:00:00Z",
                "schema_version": 1,
            },
            separators=(",", ":"),
        )
        original_bytes = (v1_line + "\n").encode("utf-8")
        partition.write_bytes(original_bytes)

        # Still parses, with every new field defaulting to None -- the v1
        # shape "reads as unverified" (issue athenaeum#2333 AC): neither new
        # field claims any strength or anchor source for it.
        [parsed] = iter_receipts(store)
        assert parsed.schema_version == 1
        assert parsed.witness_tag is None
        assert parsed.witness_miss is None
        assert parsed.transcript_origin is None
        assert parsed.witness_strength_verified is None
        assert parsed.witness_anchor_source is None
        assert parsed.witness_paste is None  # athenaeum#2770: absent key reads None

        # A run over a DIFFERENT, unrelated claim must not touch the v1 line.
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeB", "sess-new", [_user_record("a brand new claim")])
        lock = RunLock(tmp_path)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeB",
                origin_session_id="sess-new",
                origin_turn=1,
                claim="a brand new claim",
                projects_root=pr,
                lock=lock,
            )
        assert entry is not None
        assert partition.read_bytes()[: len(original_bytes)] == original_bytes


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5): signature verification + anchor source,
# end to end through write_receipt_for_origin.
# ---------------------------------------------------------------------------


class TestWitnessSignatureVerificationIntegration:
    def test_unregistered_key_still_upgrades_channel_but_flags_an_incident(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC: a claimed-strength line signed by a key no operator ever
        registered still attests (provenance succeeds, channel upgrades to
        ``witnessed``), but the receipt carries the incident."""
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        device = wh.device_key()
        _append_witness_turn(witness_dir, _text=text, device=device, tier="keychain")

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        config = {"librarian": {"witness_attestation_enabled": True}}  # no witness.keys
        run = ReceiptRun(store, config=config)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.channel == "witnessed"
        assert entry.witness_strength == "keychain"
        assert entry.witness_strength_verified == "none"
        assert entry.witness_miss == "witness-strength-mismatch:keychain"

    def test_registered_key_verifies_and_carries_no_incident(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        device = wh.device_key()
        _append_witness_turn(witness_dir, _text=text, device=device, tier="keychain")

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        config = {"librarian": {"witness_attestation_enabled": True}}
        config["librarian"]["witness"] = wh.key_registry(device, "keychain")["librarian"]["witness"]
        run = ReceiptRun(store, config=config)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.channel == "witnessed"
        assert entry.witness_strength_verified == "keychain"
        assert entry.witness_miss is None

    def test_witness_anchored_preserved_with_local_clock_only_anchor_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC: ``witness_anchored`` is preserved for compatibility; a
        local-clock-only anchor additionally yields
        ``witness_anchor_source == "local-clock"``."""
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        line = _append_witness_turn(witness_dir, _text=text)
        wh.append_line(
            witness_dir,
            kind="anchor",
            harness="claude-code",
            harness_version="",
            hook_version=wh.HOOK_VERSION,
            extra={
                "subject": f"witness:{line.ledger_id}:{line.seq}",
                "digest": line.line_hash(),
                "op": "anchor",
                "attestation": {
                    "source": "local-clock",
                    "status": "complete",
                    "claimed_time": "2026-01-01T00:00:00Z",
                    "proof_path": None,
                    "detail": {},
                },
            },
        )

        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        config = {"librarian": {"witness_attestation_enabled": True}}
        run = ReceiptRun(store, config=config)
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.witness_anchored is True  # preserved, unchanged meaning
        assert entry.witness_anchor_source == "local-clock"  # NOT anchored, per consumers


# ---------------------------------------------------------------------------
# issue athenaeum#2146: _is_human_record is the ONE shared gate for
# "human-authored" -- verify_user_stated, _matching_human_utterance, and the
# write_receipt_for_origin -> classify_backfill_claim path must all agree.
# ---------------------------------------------------------------------------


class TestSharedHumanRecordGateAgreement:
    def test_task_notification_record_is_not_human_anywhere(self, tmp_path: Path) -> None:
        from athenaeum.transcript_receipts import _matching_human_utterance
        from athenaeum.transcript_verify import (
            _iter_session_records,
            classify_backfill_claim,
            verify_user_stated,
        )

        pr = tmp_path / "projects"
        scope, session, turn = "scopeA", "sharedfix1", 1
        claim = "The deploy target is Fly.io"
        records = [
            {
                "type": "user",
                "origin": {"kind": "task-notification"},
                "message": {
                    "role": "user",
                    "content": (
                        "<task-notification>The deploy target is Fly.io.</task-notification>"
                    ),
                },
            }
        ]
        _write_transcript(pr, scope, session, records)

        # 1. verify_user_stated: never user-stated for a task-notification match.
        stype, _ = verify_user_stated(scope, session, turn=turn, claim=claim, projects_root=pr)
        assert stype != "user-stated"

        # 2. classify_backfill_claim (the write_receipt_for_origin path):
        #    no tool_result to fall back to, so it confirms inferred.
        result = classify_backfill_claim(scope, session, turn=turn, claim=claim, projects_root=pr)
        assert result.channel != "user-stated"

        # 3. _matching_human_utterance: no human utterance found either.
        parsed_records = _iter_session_records(pr / scope, session)
        assert _matching_human_utterance(parsed_records, claim) is None

    def test_genuine_human_record_is_human_everywhere(self, tmp_path: Path) -> None:
        from athenaeum.transcript_receipts import _matching_human_utterance
        from athenaeum.transcript_verify import (
            _iter_session_records,
            classify_backfill_claim,
            verify_user_stated,
        )

        pr = tmp_path / "projects"
        scope, session, turn = "scopeA", "sharedfix2", 2
        claim = "Kromatic was founded in 2013"
        records = [_user_record("Kromatic was founded in 2013.")]
        _write_transcript(pr, scope, session, records)

        stype, sref = verify_user_stated(scope, session, turn=turn, claim=claim, projects_root=pr)
        assert stype == "user-stated"
        assert sref == f"{session}#turn{turn}"

        result = classify_backfill_claim(scope, session, turn=turn, claim=claim, projects_root=pr)
        assert result.channel == "user-stated"

        parsed_records = _iter_session_records(pr / scope, session)
        assert _matching_human_utterance(parsed_records, claim) is not None


# ---------------------------------------------------------------------------
# lookup_receipt is session-filtered when the caller has a frontmatter session
# ---------------------------------------------------------------------------


class TestLookupReceiptSessionFiltering:
    def test_receipt_from_a_different_session_does_not_match(self, tmp_path: Path) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        digest = memory_digest("identical claim text")
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=digest,
                    channel="user-stated",
                    origin_session_id="sess-OTHER",
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        found = lookup_receipt(store, "scopeA", digest, origin_session_id="sess-MINE")
        assert found is None
        # But an unscoped lookup (no frontmatter session at all) finds it —
        # the addendum item 1 path.
        found_unscoped = lookup_receipt(store, "scopeA", digest, origin_session_id=None)
        assert found_unscoped is not None


# ---------------------------------------------------------------------------
# Prefix digest: tamper vs. resumed session
# ---------------------------------------------------------------------------


class TestPrefixDigest:
    def test_resumed_session_lines_appended_still_matches(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        receipt = ReceiptEntry(
            origin_scope="scopeA",
            memory_digest="d",
            channel="user-stated",
            transcript_prefix_digest=digest,
            transcript_line_count=count,
        )
        # Resume: append more lines after the receipt was recorded.
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_user_record("a later turn")) + "\n")
        assert prefix_matches_receipt(path, receipt) is True

    def test_edited_line_within_prefix_is_modified(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        receipt = ReceiptEntry(
            origin_scope="scopeA",
            memory_digest="d",
            channel="user-stated",
            transcript_prefix_digest=digest,
            transcript_line_count=count,
        )
        # Tamper: rewrite the one line the receipt covers.
        path.write_text(json.dumps(_user_record("a forged claim")) + "\n", encoding="utf-8")
        assert prefix_matches_receipt(path, receipt) is False

    def test_truncated_transcript_is_modified(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(
            pr,
            "scopeA",
            "sess1",
            [_user_record("line one"), _user_record("line two")],
        )
        digest, count = compute_transcript_prefix(path)
        assert count == 2
        receipt = ReceiptEntry(
            origin_scope="scopeA",
            memory_digest="d",
            channel="user-stated",
            transcript_prefix_digest=digest,
            transcript_line_count=count,
        )
        path.write_text(json.dumps(_user_record("line one")) + "\n", encoding="utf-8")
        assert prefix_matches_receipt(path, receipt) is False


# ---------------------------------------------------------------------------
# Sealer seam
# ---------------------------------------------------------------------------


class _FakeSealer:
    def __init__(self) -> None:
        self.seal_calls: list[tuple[Path, int, int, list[str]]] = []
        self.verify_calls: list[tuple[Path, int, int, SealRecord | None]] = []

    def seal(self, partition_path, start_line, end_line, lines):
        self.seal_calls.append((partition_path, start_line, end_line, list(lines)))
        return SealRecord(sealer="fake", detail={"n": end_line})

    def verify(self, partition_path, start_line, end_line, seal):
        self.verify_calls.append((partition_path, start_line, end_line, seal))
        return seal is not None and seal.sealer == "fake"


class TestSealerSeam:
    def test_noop_sealer_writes_nothing_beyond_the_ledger_line(self, tmp_path: Path) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        entry = ReceiptEntry(
            origin_scope="s", memory_digest="d", channel="user-stated", recorded_at="2026-10"
        )
        with lock:
            append_receipt(store, entry, lock=lock, sealer=NoopSealer())
        ledger_dir = wiki / "_transcript_receipts"
        assert [p.name for p in ledger_dir.iterdir()] == ["2026-10.jsonl"]

    def test_fake_sealer_receives_exact_appended_range(self, tmp_path: Path) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        fake = _FakeSealer()
        entry = ReceiptEntry(
            origin_scope="s", memory_digest="d1", channel="user-stated", recorded_at="2026-10"
        )
        with lock:
            append_receipt(store, entry, lock=lock, sealer=fake)
        assert len(fake.seal_calls) == 1
        path, start, end, lines = fake.seal_calls[0]
        assert path == wiki / "_transcript_receipts" / "2026-10.jsonl"
        assert start == end == 1
        assert len(lines) == 1


# ---------------------------------------------------------------------------
# Config resolver
# ---------------------------------------------------------------------------


class TestConfigResolver:
    def test_default_off(self) -> None:
        assert resolve_transcript_receipts_enabled(None) is False
        assert resolve_transcript_receipts_enabled({}) is False

    def test_yaml_true(self) -> None:
        assert (
            resolve_transcript_receipts_enabled(
                {"librarian": {"transcript_receipts_enabled": True}}
            )
            is True
        )

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_TRANSCRIPT_RECEIPTS_ENABLED", "true")
        assert (
            resolve_transcript_receipts_enabled(
                {"librarian": {"transcript_receipts_enabled": False}}
            )
            is True
        )


# ---------------------------------------------------------------------------
# classify_for_correct_gate — the decision table
# ---------------------------------------------------------------------------


class TestClassifyForCorrectGate:
    def test_flag_off_matches_live_classification(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=_wiki_store(tmp_path / "knowledge" / "wiki"),
            receipts_enabled=False,
        )
        assert authorized is True
        assert ref.startswith("user-stated")

    def test_absent_transcript_user_stated_receipt_authorizes(self, tmp_path: Path) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        digest = memory_digest("the winning claim")
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=digest,
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        pr = tmp_path / "projects"
        pr.mkdir()  # rolled off — no transcript file.
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is True
        assert ref.startswith("receipt")

    def test_absent_transcript_witnessed_receipt_authorizes(self, tmp_path: Path) -> None:
        """Issue athenaeum#2158 regression pin: a rolled-off transcript with a
        `"witnessed"` receipt authorizes exactly like a plain `"user-stated"`
        one would -- refusing it would be a REGRESSION relative to the
        pre-athenaeum#2158 behaviour for the identical claim."""
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        digest = memory_digest("the winning claim")
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=digest,
                    channel="witnessed",
                    origin_session_id="sess1",
                    origin_turn=1,
                    recorded_at="2026-10-01T00:00:00Z",
                    witness_tag="typed",
                    witness_ref="pw-deadbeef:7",
                    witness_strength="none",
                    witness_anchored=False,
                ),
                lock=lock,
            )
        pr = tmp_path / "projects"
        pr.mkdir()  # rolled off — no transcript file.
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is True
        assert ref.startswith("receipt")

    def test_absent_transcript_no_receipt_refuses(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        pr.mkdir()
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=_wiki_store(tmp_path / "knowledge" / "wiki"),
            receipts_enabled=True,
        )
        assert authorized is False
        assert ref.startswith("unavailable")

    def test_absent_transcript_digest_mismatch_refuses(self, tmp_path: Path) -> None:
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the ORIGINAL claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        pr = tmp_path / "projects"
        pr.mkdir()
        # Memory was edited since the receipt was written — digest differs.
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "an EDITED claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is False
        assert ref.startswith("unavailable")

    def test_present_transcript_matching_prefix_unchanged(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    transcript_prefix_digest=digest,
                    transcript_line_count=count,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is True
        assert ref.startswith("user-stated")

    def test_present_transcript_resumed_session_not_flagged(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    transcript_prefix_digest=digest,
                    transcript_line_count=count,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(_user_record("a later turn")) + "\n")
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is True
        assert not ref.startswith("transcript-modified")

    def test_present_transcript_tampered_prefix_refuses(self, tmp_path: Path) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    transcript_prefix_digest=digest,
                    transcript_line_count=count,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        # Tamper the line the receipt covers, keeping it a user-stated match
        # (so without the prefix check this would still authorize).
        path.write_text(
            json.dumps(_user_record("the winning claim -- edited by an agent")) + "\n",
            encoding="utf-8",
        )
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is False
        assert ref.startswith("transcript-modified")

    def test_no_frontmatter_session_recovered_receipt_reaches_transcript_check(
        self, tmp_path: Path
    ) -> None:
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",  # recovered, never in frontmatter
                    origin_turn=1,
                    transcript_prefix_digest=digest,
                    transcript_line_count=count,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            None,
            None,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is True
        assert ref.startswith("user-stated")

    def test_no_frontmatter_session_no_receipt_refuses(self, tmp_path: Path) -> None:
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            None,
            None,
            "claim",
            projects_root=tmp_path / "projects",
            wiki_root=_wiki_store(tmp_path / "knowledge" / "wiki"),
            receipts_enabled=True,
        )
        assert authorized is False
        assert "no origin session" in ref

    def test_truncated_present_transcript_with_receipt_is_modified_not_authorized(
        self, tmp_path: Path
    ) -> None:
        """ "Present" is decided by the FILE existing, not by whether
        classification happened to return ``"unavailable"``. A transcript
        truncated to zero bytes still ``is_file()`` — if presence were
        decided by the classification channel instead, this would fall
        into the "absent" arm and a matching receipt would authorize it
        with no prefix check at all (issue athenaeum#753 review).
        """
        pr = tmp_path / "projects"
        path = _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])
        digest, count = compute_transcript_prefix(path)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=1,
                    transcript_prefix_digest=digest,
                    transcript_line_count=count,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        # Truncate to zero bytes. The file still exists.
        path.write_text("", encoding="utf-8")
        assert path.is_file()
        authorized, ref = classify_for_correct_gate(
            "scopeA",
            "sess1",
            1,
            "the winning claim",
            projects_root=pr,
            wiki_root=store,
            receipts_enabled=True,
        )
        assert authorized is False
        assert ref.startswith("transcript-modified")


# ---------------------------------------------------------------------------
# resolutions._transcript_authorizes_correct — flag-off byte-identical pin
# and the athenaeum#752 forgery pin extended to the receipt path.
# ---------------------------------------------------------------------------


class TestGateFlagOffByteIdentical:
    def test_flag_off_with_wiki_root_matches_flag_off_without(self, tmp_path: Path) -> None:
        scope_dir = tmp_path / "raw" / "scopeA"
        a = _write_member(scope_dir, "a.md", body="the winning claim")
        b = _write_member(scope_dir, "b.md", body="the losing claim", session_id=None, turn=None)
        pr = tmp_path / "projects"
        pr.mkdir()  # no transcript — would be "unavailable" either way.

        without = _transcript_authorizes_correct(
            _proposal("correct_a", "a"), [a, b], projects_root=pr
        )
        with_wiki_root = _transcript_authorizes_correct(
            _proposal("correct_a", "a"),
            [a, b],
            projects_root=pr,
            wiki_root=_wiki_store(tmp_path / "knowledge" / "wiki"),
        )
        assert without == with_wiki_root

    def test_flag_off_ignores_a_planted_receipt(self, tmp_path: Path) -> None:
        scope_dir = tmp_path / "raw" / "scopeA"
        a = _write_member(scope_dir, "a.md", body="the winning claim")
        b = _write_member(scope_dir, "b.md", body="the losing claim", session_id=None, turn=None)
        pr = tmp_path / "projects"
        pr.mkdir()  # rolled off.
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            append_receipt(
                store,
                ReceiptEntry(
                    origin_scope="scopeA",
                    memory_digest=memory_digest("the winning claim"),
                    channel="user-stated",
                    origin_session_id="sess1",
                    origin_turn=3,
                    recorded_at="2026-10-01T00:00:00Z",
                ),
                lock=lock,
            )
        # config=None -> flag resolves off regardless of the planted receipt.
        authorized, channel_ref = _transcript_authorizes_correct(
            _proposal("correct_a", "a"), [a, b], config=None, projects_root=pr, wiki_root=store
        )
        assert authorized is False
        assert channel_ref.startswith("unavailable")

    def test_witness_attestation_flag_off_write_path_ignores_a_matching_ledger(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#2158: `librarian.witness_attestation_enabled` off
        must leave `write_receipt_for_origin`'s output byte-identical to a
        world with NO witness ledger configured at all, even when a witness
        ledger sitting on disk WOULD have produced a "witnessed" hit."""
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "the user literally said: the winning claim, right here"
        wh.append_line(
            witness_dir,
            kind="turn",
            harness="claude-code",
            harness_version="2.1.308",
            hook_version=wh.HOOK_VERSION,
            session="sess1",
            turn=1,
            prompt_id="p1",
            prompt_kind="human",
            prompt_digest=wh.canon.digest(wh.canon.normalize(text)),
            raw_digest=wh.canon.digest(text),
            prompt_chars=len(text),
            channel="interactive",
            resumed=False,
            signals={"entrypoint": "cli"},
        )
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])

        no_ledger_dir = tmp_path / "definitely-absent"
        monkeypatch.delenv("ATHENAEUM_WITNESS_DIR", raising=False)
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(no_ledger_dir))
        lock_a = RunLock(tmp_path / "a")
        with lock_a:
            without_ledger = write_receipt_for_origin(
                tmp_path / "wiki-a",
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock_a,
                now="2026-10-28T00:00:00Z",
            )

        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))  # the matching ledger is back
        lock_b = RunLock(tmp_path / "b")
        with lock_b:
            with_ledger_flag_off = write_receipt_for_origin(
                tmp_path / "wiki-b",
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock_b,
                now="2026-10-28T00:00:00Z",
                # No `run=` / no config -> ReceiptRun(wiki_root) resolves
                # witness_attestation_enabled off from config=None.
            )
        assert without_ledger is not None
        assert with_ledger_flag_off is not None
        assert with_ledger_flag_off.channel == "user-stated"
        assert with_ledger_flag_off.to_dict() == without_ledger.to_dict()


class TestGateFrontmatterForgeryPinExtended:
    def test_forged_source_type_no_receipt_no_transcript_refuses(self, tmp_path: Path) -> None:
        scope_dir = tmp_path / "raw" / "scopeA"
        a = _write_member(scope_dir, "a.md", body="the winning claim", source_type="user-stated")
        b = _write_member(scope_dir, "b.md", body="the losing claim", session_id=None, turn=None)
        pr = tmp_path / "projects"
        pr.mkdir()
        authorized, channel_ref = _transcript_authorizes_correct(
            _proposal("correct_a", "a"),
            [a, b],
            config={"librarian": {"transcript_receipts_enabled": True}},
            projects_root=pr,
            wiki_root=_wiki_store(tmp_path / "knowledge" / "wiki"),
        )
        assert authorized is False
        assert channel_ref.startswith("unavailable")

    def test_flag_on_rolled_off_memory_authorized_by_real_receipt(self, tmp_path: Path) -> None:
        scope_dir = tmp_path / "raw" / "scopeA"
        a = _write_member(scope_dir, "a.md", body="the winning claim")
        b = _write_member(scope_dir, "b.md", body="the losing claim", session_id=None, turn=None)
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        with lock:
            # Build the receipt directly via the writer against a transcript
            # that exists now, then simulate roll-off by pointing the gate
            # at an EMPTY projects_root.
            pr_live = tmp_path / "projects_live"
            _write_transcript(pr_live, "scopeA", "sess1", [_user_record("the winning claim")])
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=3,
                claim="the winning claim",
                projects_root=pr_live,
                lock=lock,
            )
        assert entry is not None

        pr_rolled_off = tmp_path / "projects_rolled_off"
        pr_rolled_off.mkdir()
        authorized, channel_ref = _transcript_authorizes_correct(
            _proposal("correct_a", "a"),
            [a, b],
            config={"librarian": {"transcript_receipts_enabled": True}},
            projects_root=pr_rolled_off,
            wiki_root=store,
        )
        assert authorized is True
        assert channel_ref.startswith("receipt")


# ---------------------------------------------------------------------------
# write_receipts_for_files — the intake call site, exercised directly
# (issue athenaeum#753 review: this path previously had no test coverage at
# all, hidden behind librarian.py's try/except).
# ---------------------------------------------------------------------------


def _write_config(knowledge_root: Path) -> None:
    knowledge_root.mkdir(parents=True, exist_ok=True)
    (knowledge_root / "athenaeum.yaml").write_text(
        "recall:\n  extra_intake_roots:\n    - raw/auto-memory\n",
        encoding="utf-8",
    )
    (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)


class TestWriteReceiptsForFiles:
    def test_flag_off_writes_nothing(self, tmp_path: Path, content_reader) -> None:
        from athenaeum.intake import discover_auto_memory_files

        knowledge_root = tmp_path / "knowledge"
        _write_config(knowledge_root)
        scope_dir = knowledge_root / "raw" / "auto-memory" / "scopeA"
        _write_member(scope_dir, "feedback_a.md", body="the winning claim")
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])

        files = discover_auto_memory_files(
            storage.as_store(knowledge_root),
            projects_root=pr,
            reader=content_reader,
        )
        wiki = knowledge_root / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(knowledge_root)
        with lock:
            processed = write_receipts_for_files(
                store, files, config={}, projects_root=pr, lock=lock
            )
        # athenaeum#2129: the flag-off return is a ReceiptsRunStats, and it
        # SAYS the flag was off rather than reporting an ambiguous bare 0.
        assert int(processed) == 0
        assert processed.flag_off is True
        assert processed.skipped_flag_off == 1
        assert not (wiki / "_transcript_receipts").exists()

    def test_flag_on_writes_one_receipt_per_resolvable_file_idempotently(
        self, tmp_path: Path, content_reader
    ) -> None:
        from athenaeum.intake import discover_auto_memory_files

        knowledge_root = tmp_path / "knowledge"
        _write_config(knowledge_root)
        scope_dir = knowledge_root / "raw" / "auto-memory" / "scopeA"
        _write_member(scope_dir, "feedback_a.md", body="the winning claim")
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_user_record("the winning claim")])

        files = discover_auto_memory_files(
            storage.as_store(knowledge_root),
            projects_root=pr,
            reader=content_reader,
        )
        assert len(files) == 1
        wiki = knowledge_root / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(knowledge_root)
        config = {"librarian": {"transcript_receipts_enabled": True}}
        with lock:
            first = write_receipts_for_files(
                store, files, config=config, projects_root=pr, lock=lock
            )
            second = write_receipts_for_files(
                store, files, config=config, projects_root=pr, lock=lock
            )
        assert int(first) == 1
        assert int(second) == 1  # processed again, idempotently — no new line.
        assert first.flag_off is False
        assert len(iter_receipts(store)) == 1


# ---------------------------------------------------------------------------
# ReceiptsRunStats — issue athenaeum#2129: a zero result must be readable.
# ---------------------------------------------------------------------------


def _stats_member(
    tmp_path: Path, name: str, *, claim: str, session_id: str | None, content_reader
) -> AutoMemoryFile:
    member = tmp_path / "mem" / f"{name}.md"
    member.parent.mkdir(parents=True, exist_ok=True)
    member.write_text(f"---\nname: {name}\n---\n{claim}\n", encoding="utf-8")
    return AutoMemoryFile(
        path=member,
        origin_scope="scopeA",
        memory_type="feedback",
        origin_session_id=session_id,
        origin_turn=1,
        reader=content_reader,
    )


class TestReceiptsRunStats:
    """Issue athenaeum#2129 AC1: the writer exposes the counts it already knows."""

    def test_one_file_per_category_counts_each(self, tmp_path: Path, content_reader) -> None:
        pr = tmp_path / "projects"
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)

        # (1) processed: origin session + a transcript carrying the claim.
        _write_transcript(pr, "scopeA", "sess-ok", [_user_record("claim ok")])
        ok = _stats_member(
            tmp_path, "ok", claim="claim ok", session_id="sess-ok", content_reader=content_reader
        )
        # (2) no_origin: nothing to look a transcript up by.
        no_origin = _stats_member(
            tmp_path, "nosess", claim="claim nosess", session_id=None, content_reader=content_reader
        )
        # (3) transcript_missing: origin session declared, transcript rolled off.
        gone = _stats_member(
            tmp_path,
            "gone",
            claim="claim gone",
            session_id="sess-gone",
            content_reader=content_reader,
        )
        # (4) not_classified: transcript PRESENT but carrying no utterance at
        #     all, so the classification is "unavailable" and no receipt is
        #     minted from it (the remainder this count exists to name).
        _write_transcript(pr, "scopeA", "sess-blank", [])
        blank = _stats_member(
            tmp_path,
            "blank",
            claim="claim blank",
            session_id="sess-blank",
            content_reader=content_reader,
        )

        lock = RunLock(tmp_path)
        config = {"librarian": {"transcript_receipts_enabled": True}}
        with lock:
            stats = write_receipts_for_files(
                store, [ok, no_origin, gone, blank], config=config, projects_root=pr, lock=lock
            )

        assert isinstance(stats, ReceiptsRunStats)
        assert stats.files_seen == 4
        assert stats.files_with_origin == 3
        assert stats.receipts_processed == 1
        assert stats.skipped_no_origin == 1
        assert stats.skipped_transcript_missing == 1
        assert stats.skipped_not_classified == 1
        assert stats.skipped_flag_off == 0
        assert stats.flag_off is False
        # The historical bare-int reading still works for a count-only caller.
        assert int(stats) == 1
        # The counts partition exactly — an unexplained remainder would leave
        # the same unanswerable "why zero?" this issue exists to close.
        assert stats.files_seen == stats.files_with_origin + stats.skipped_no_origin
        assert stats.files_with_origin == (
            stats.receipts_processed
            + stats.skipped_transcript_missing
            + stats.skipped_not_classified
        )
        assert int(stats) == len(iter_receipts(store))

    def test_flag_off_is_distinguishable_from_nothing_resolvable(
        self, tmp_path: Path, content_reader
    ) -> None:
        """The counter-example the pre-athenaeum#2129 bare ``int`` could not express.

        Both runs below returned ``0`` before this issue, which is precisely
        why the 2026-10-24/25 nightlies' zero could not be diagnosed.
        """
        pr = tmp_path / "projects"
        pr.mkdir()
        member = _stats_member(
            tmp_path, "nosess", claim="claim nosess", session_id=None, content_reader=content_reader
        )
        lock = RunLock(tmp_path)
        with lock:
            off = write_receipts_for_files(
                tmp_path / "wiki_off", [member], config={}, projects_root=pr, lock=lock
            )
            on = write_receipts_for_files(
                tmp_path / "wiki_on",
                [member],
                config={"librarian": {"transcript_receipts_enabled": True}},
                projects_root=pr,
                lock=lock,
            )

        assert int(off) == int(on) == 0  # indistinguishable before athenaeum#2129
        assert off.flag_off is True
        assert off.skipped_flag_off == 1
        assert off.skipped_no_origin == 0  # the flag-off path examines nothing
        assert on.flag_off is False
        assert on.skipped_no_origin == 1
        assert on.skipped_flag_off == 0

    def test_as_profile_fields_omits_the_flag_off_count(self, tmp_path: Path) -> None:
        fields = ReceiptsRunStats(
            files_seen=2, files_with_origin=1, receipts_processed=1, skipped_no_origin=1
        ).as_profile_fields()
        assert fields == {
            "files_seen": 2,
            "files_with_origin": 1,
            "receipts_processed": 1,
            "skipped_no_origin": 1,
            "skipped_transcript_missing": 0,
            "skipped_not_classified": 0,
            "witnessed": 0,  # issue athenaeum#2158
        }


# ---------------------------------------------------------------------------
# librarian._write_transcript_receipts — issue athenaeum#2129 AC2/AC3: the
# call site logs and summarises the counts on EVERY run that reaches the
# writer, including an all-zero one, and records a failure as a failure.
# ---------------------------------------------------------------------------


def _receipts_ctx(tmp_path: Path, config: dict[str, Any], lock: RunLock) -> Any:
    from datetime import datetime, timezone

    from athenaeum.librarian import RunContext, TokenUsage

    knowledge_root = tmp_path / "knowledge"
    (knowledge_root / "wiki").mkdir(parents=True, exist_ok=True)
    ctx = RunContext(
        raw_root=knowledge_root / "raw",
        wiki_root=_wiki_store(knowledge_root / "wiki"),
        knowledge_root=knowledge_root,
        dry_run=False,
        max_files=None,
        max_api_calls=None,
        max_runtime=None,
        cluster_only=False,
        merge_only=False,
        strict_budget=False,
        batch_mode=None,
        retire=None,
        push_after_run=None,
        pull_before_run=None,
        projects_root=tmp_path / "projects",
        install_signal_handlers=False,
        changed_paths=None,
        full_compile=False,
        now=datetime.now(timezone.utc),
        heartbeat=None,
        out_run_stats=None,
    )
    ctx.config = config
    ctx.usage = TokenUsage()
    ctx.run_deadline = None
    ctx.lock = lock
    return ctx


def _phases(ctx: Any) -> dict[str, Any]:
    from athenaeum.run_summary_log import build_run_summary_ledger_record

    record = build_run_summary_ledger_record(ctx.run_profile)
    phases: dict[str, Any] = record["phases"]
    return phases


class TestLibrarianReceiptsInstrumentation:
    def test_zero_receipts_still_logs_one_line_and_one_summary_entry(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
    ) -> None:
        from athenaeum.librarian import _write_transcript_receipts

        (tmp_path / "projects").mkdir(parents=True, exist_ok=True)
        member = _stats_member(
            tmp_path, "nosess", claim="claim nosess", session_id=None, content_reader=content_reader
        )
        lock = RunLock(tmp_path)
        ctx = _receipts_ctx(tmp_path, {"librarian": {"transcript_receipts_enabled": True}}, lock)
        with lock, caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _write_transcript_receipts(ctx, [member])

        lines = [r for r in caplog.records if r.message.startswith("transcript receipts:")]
        assert len(lines) == 1  # exactly ONE line, and it is emitted at zero.
        rendered = lines[0].getMessage()
        assert "processed 0 receipt(s) from 1 auto-memory file(s)" in rendered
        assert "1 no_origin" in rendered

        entry = _phases(ctx)["transcript-receipts"]
        assert entry["reason"] == "completed"
        assert entry["receipts_processed"] == 0
        assert entry["files_seen"] == 1
        assert entry["skipped_no_origin"] == 1

    def test_writer_is_handed_the_run_store_not_the_wiki_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """athenaeum#3919: with the run's roots given as a store, the writer gets the store."""
        from athenaeum import transcript_receipts as tr_mod
        from athenaeum.librarian import _root_res
        from athenaeum.storage import StorageFacade

        (tmp_path / "projects").mkdir(parents=True, exist_ok=True)
        lock = RunLock(tmp_path)
        ctx = _receipts_ctx(tmp_path, {"librarian": {"transcript_receipts_enabled": True}}, lock)
        store = ctx.wiki_root  # a StorageFacade over <root>
        ctx.knowledge_res = _root_res(store, None, "knowledge_root")
        ctx.wiki_res = _root_res(store, None, "wiki_root")
        ctx.wiki_root = tmp_path / "knowledge" / "wiki"  # the path form a run also carries
        real = tr_mod.write_receipts_for_files
        seen: list[Any] = []

        def _record(wiki: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append(wiki)
            return real(wiki, *args, **kwargs)

        monkeypatch.setattr("athenaeum.transcript_receipts.write_receipts_for_files", _record)
        from athenaeum.librarian import _write_transcript_receipts

        with lock:
            _write_transcript_receipts(ctx, [])
        assert len(seen) == 1 and isinstance(seen[0], StorageFacade)

    def test_flag_off_logs_nothing_and_adds_no_summary_entry(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
    ) -> None:
        """The run summary stays byte-identical to a pre-athenaeum#2129 one."""
        from athenaeum.librarian import _write_transcript_receipts

        _write_transcript(tmp_path / "projects", "scopeA", "sess-ok", [_user_record("claim ok")])
        member = _stats_member(
            tmp_path, "ok", claim="claim ok", session_id="sess-ok", content_reader=content_reader
        )
        lock = RunLock(tmp_path)
        ctx = _receipts_ctx(tmp_path, {}, lock)  # flag resolves off
        with lock, caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _write_transcript_receipts(ctx, [member])

        assert not [r for r in caplog.records if r.message.startswith("transcript receipts")]
        assert ctx.run_profile == []
        assert "transcript-receipts" not in _phases(ctx)

    def test_dry_run_and_no_lock_add_no_summary_entry(self, tmp_path: Path) -> None:
        from athenaeum.librarian import _write_transcript_receipts

        config = {"librarian": {"transcript_receipts_enabled": True}}
        lock = RunLock(tmp_path)
        dry = _receipts_ctx(tmp_path, config, lock)
        dry.dry_run = True
        _write_transcript_receipts(dry, [])
        assert dry.run_profile == []

        unlocked = _receipts_ctx(tmp_path, config, lock)
        unlocked.lock = None
        _write_transcript_receipts(unlocked, [])
        assert unlocked.run_profile == []

    def test_raising_writer_keeps_the_warning_and_records_failed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.transcript_receipts as receipts_mod
        from athenaeum.librarian import _write_transcript_receipts

        def _boom(*_a: Any, **_k: Any) -> ReceiptsRunStats:
            raise RuntimeError("ledger unwritable")

        monkeypatch.setattr(receipts_mod, "write_receipts_for_files", _boom)
        lock = RunLock(tmp_path)
        ctx = _receipts_ctx(tmp_path, {"librarian": {"transcript_receipts_enabled": True}}, lock)
        with lock, caplog.at_level(logging.WARNING, logger="athenaeum.librarian"):
            _write_transcript_receipts(ctx, [])

        warnings = [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING
            and "transcript-receipts writer failed" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "ledger unwritable" in warnings[0].getMessage()
        entry = _phases(ctx)["transcript-receipts"]
        assert entry["reason"] == "failed"
        # No counts are claimed from a run whose writer never returned any.
        assert set(entry) == {"secs", "reason"}


class TestRunReadBudget:
    """athenaeum#2048 AC1/AC2: bounded ledger and transcript reads per run."""

    def test_one_ledger_read_per_run_and_one_transcript_read_per_memory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        n = 12
        pr = tmp_path / "projects"
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        files = []
        for i in range(n):
            _write_transcript(pr, "scopeA", f"sess{i}", [_user_record(f"claim number {i}")])
            member = tmp_path / "mem" / f"m{i}.md"
            member.parent.mkdir(exist_ok=True)
            member.write_text(f"---\nname: m{i}\n---\nclaim number {i}\n", encoding="utf-8")
            files.append(
                AutoMemoryFile(
                    path=member,
                    origin_scope="scopeA",
                    memory_type="feedback",
                    origin_session_id=f"sess{i}",
                    origin_turn=1,
                    reader=content_reader,
                )
            )
        opens: dict[str, int] = {"ledger": 0, "transcript": 0}
        real_read_bytes, real_read_text = Path.read_bytes, Path.read_text

        def _count(path: Path) -> None:
            if "_transcript_receipts" in path.parts:
                opens["ledger"] += 1
            elif path.is_relative_to(pr):
                opens["transcript"] += 1

        def read_bytes(self: Path) -> bytes:
            _count(self)
            return real_read_bytes(self)

        def read_text(self: Path, *a: Any, **k: Any) -> str:
            _count(self)
            return real_read_text(self, *a, **k)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        monkeypatch.setattr(Path, "read_text", read_text)
        config = {"librarian": {"transcript_receipts_enabled": True}}
        lock = RunLock(tmp_path)
        with lock:
            for _night in range(3):
                opens.update(ledger=0, transcript=0)
                processed = write_receipts_for_files(
                    store, files, config=config, projects_root=pr, lock=lock
                )
                assert int(processed) == n
                # One monthly partition => exactly one ledger open per run
                # (zero on the first run, when no partition exists yet) —
                # independent of the number of memories.
                assert opens["ledger"] <= 1
                assert opens["transcript"] == n
        assert len(iter_receipts(store)) == n

    def test_witness_ledger_opened_at_most_once_per_partition_per_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """Issue athenaeum#2158's own read-budget AC, extending this class:
        the witness ledger is built ONCE per run (one partition here), never
        once per memory -- a per-memory re-scan would make this count scale
        with `n`, which is exactly the athenaeum#2048-shaped bug this class
        exists to catch for the receipt ledger."""
        n = 12
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        pr = tmp_path / "projects"
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        files = []
        for i in range(n):
            text = f"claim number {i}"
            wh.append_line(
                witness_dir,
                kind="turn",
                harness="claude-code",
                harness_version="2.1.308",
                hook_version=wh.HOOK_VERSION,
                session=f"sess{i}",
                turn=1,
                prompt_id=f"p{i}",
                prompt_kind="human",
                prompt_digest=wh.canon.digest(wh.canon.normalize(text)),
                raw_digest=wh.canon.digest(text),
                prompt_chars=len(text),
                channel="interactive",
                resumed=False,
                signals={"entrypoint": "cli"},
            )
            _write_transcript(
                pr, "scopeA", f"sess{i}", [_witnessable_human_record(text, prompt_id=f"p{i}")]
            )
            member = tmp_path / "mem" / f"m{i}.md"
            member.parent.mkdir(exist_ok=True)
            member.write_text(f"---\nname: m{i}\n---\n{text}\n", encoding="utf-8")
            files.append(
                AutoMemoryFile(
                    path=member,
                    origin_scope="scopeA",
                    memory_type="feedback",
                    origin_session_id=f"sess{i}",
                    origin_turn=1,
                    reader=content_reader,
                )
            )
        assert len(wh.list_partitions(witness_dir)) == 1

        witness_opens = {"count": 0}
        real_read_bytes = Path.read_bytes

        def read_bytes(self: Path) -> bytes:
            if self.is_relative_to(witness_dir):
                witness_opens["count"] += 1
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
        config = {
            "librarian": {
                "transcript_receipts_enabled": True,
                "witness_attestation_enabled": True,
            }
        }
        lock = RunLock(tmp_path)
        with lock:
            processed = write_receipts_for_files(
                store, files, config=config, projects_root=pr, lock=lock
            )
        assert int(processed) == n
        assert processed.witnessed == n
        # `AttestationIndex.load` reads the one witness partition a FIXED
        # number of times (indexing + chain-verify + anchor-scan) -- bounded
        # by partition count (1), never by memory count (n=12). A bug that
        # rebuilt the index per memory would show n (or 3*n) opens here.
        assert 1 <= witness_opens["count"] <= 6


# ---------------------------------------------------------------------------
# Recovered-session integration — issue athenaeum#753 addendum item 1, via
# the REAL discover_auto_memory_files + SessionRecoverer path. Reuses the
# EXACT fixture builders tests/test_native_memory_source_recovery.py uses to
# prove write-cited recovery (not a hand-rolled transcript shape) — a
# hand-rolled transcript silently missed the citation-time/mtime window the
# recoverer actually requires and hit the "recovery failed" branch while
# still reporting green (issue athenaeum#753 review).
# ---------------------------------------------------------------------------


class TestRecoveredSessionIntegration:
    def test_recovered_session_receipt_reaches_the_gate(
        self, tmp_path: Path, content_reader
    ) -> None:
        from athenaeum.intake import discover_auto_memory_files
        from athenaeum.resolutions import _transcript_authorizes_correct
        from tests.test_native_memory_source_recovery import (
            MEMORY_NAME as _N_MEMORY_NAME,
        )
        from tests.test_native_memory_source_recovery import (
            OTHER_SESSION as _N_OTHER_SESSION,
        )
        from tests.test_native_memory_source_recovery import SCOPE as _N_SCOPE
        from tests.test_native_memory_source_recovery import (
            WRITER_SESSION as _N_WRITER_SESSION,
        )
        from tests.test_native_memory_source_recovery import _native_path as _n_native_path
        from tests.test_native_memory_source_recovery import _text_record as _n_text_record
        from tests.test_native_memory_source_recovery import (
            _tool_use_record as _n_tool_use_record,
        )
        from tests.test_native_memory_source_recovery import _write_cluster as _n_write_cluster
        from tests.test_native_memory_source_recovery import _write_config as _n_write_config
        from tests.test_native_memory_source_recovery import (
            _write_native_memory as _n_write_native_memory,
        )
        from tests.test_native_memory_source_recovery import (
            _write_transcript as _n_write_transcript,
        )

        claim_text = "the winning claim, stated by the human"
        knowledge_root = tmp_path / "knowledge"
        projects_root = tmp_path / "projects"
        member = _n_write_native_memory(
            knowledge_root,
            mtime_offset_minutes=5,
            text=(
                "---\n"
                "name: native-example\n"
                f"description: {claim_text}\n"
                "metadata:\n"
                "  type: reference\n"
                "---\n"
                f"{claim_text}\n"
            ),
        )
        _n_write_config(knowledge_root)
        _n_write_cluster(knowledge_root, [f"{_N_SCOPE}/{_N_MEMORY_NAME}"])

        native_path = _n_native_path(projects_root)
        # A SECOND, concurrent session in the same scope — with no Write
        # tool-use naming the file — is what forces resolution through the
        # write-cited rung specifically rather than the (also-correct-here,
        # but weaker) single-unambiguous-time-window rung: with only one
        # session's transcript on disk, the window match alone would have
        # resolved to the same session id and this test would have passed
        # for the wrong reason (issue athenaeum#753 review).
        _n_write_transcript(
            projects_root,
            _N_WRITER_SESSION,
            [
                _n_text_record(claim_text, 0),
                _n_tool_use_record("Write", native_path, 5),
                _n_text_record("thanks", 8),
            ],
        )
        _n_write_transcript(
            projects_root,
            _N_OTHER_SESSION,
            [
                _n_text_record("unrelated work in the same project", 0),
                _n_text_record("still unrelated", 9),
            ],
        )

        files = discover_auto_memory_files(
            storage.as_store(knowledge_root), projects_root=projects_root, reader=content_reader
        )
        assert len(files) == 1
        # Pin that recovery actually resolved via the WRITE-CITED rung
        # specifically (session_recovery.BASIS_WRITE_CITED) — not the
        # escape hatch this test hit before this fix, and not merely the
        # weaker time-window rung the concurrent session above rules out.
        assert files[0].origin_session_id == _N_WRITER_SESSION

        wiki = knowledge_root / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(knowledge_root)
        config = {"librarian": {"transcript_receipts_enabled": True}}
        with lock:
            processed = write_receipts_for_files(
                store, files, config=config, projects_root=projects_root, lock=lock
            )
        assert int(processed) == 1

        # Transcript still present: the gate reaches a REAL "user-stated"
        # live classification via the recovered session — a member with no
        # originSessionId in frontmatter reaches the transcript check
        # instead of being refused with "no origin session recorded"
        # (addendum item 1's own wording).
        authorized_live, ref_live = _transcript_authorizes_correct(
            _proposal("correct_a", "a"),
            [member, member],
            config=config,
            projects_root=projects_root,
            wiki_root=store,
        )
        assert authorized_live is True
        assert ref_live.startswith("user-stated")

        # Roll the transcript off: the gate now authorizes via the receipt,
        # still keyed off the session the receipt captured at intake time.
        pr_rolled_off = tmp_path / "projects_rolled_off"
        pr_rolled_off.mkdir()
        authorized, channel_ref = _transcript_authorizes_correct(
            _proposal("correct_a", "a"),
            [member, member],
            config=config,
            projects_root=pr_rolled_off,
            wiki_root=store,
        )
        assert authorized is True
        assert channel_ref.startswith("receipt")


class TestWitnessPasteReceipt:
    """athenaeum#2770: a receipt written from a paste hit carries the marker
    and round-trips; a dict with no key loads as None."""

    def test_paste_hit_receipt_carries_marker_and_round_trips(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        witness_dir = tmp_path / "witness"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        text = "see: <pasted_content id=1>the winning claim, pasted</pasted_content> ok"
        _append_witness_turn(
            witness_dir,
            _text=text,
            segments=[
                wh.Segment("typed", 0, 5, wh.canon.digest("see: ")),
                wh.Segment("pasted", 5, 40, wh.canon.digest("x"), paste_id="1"),
            ],
        )
        pr = tmp_path / "projects"
        _write_transcript(pr, "scopeA", "sess1", [_witnessable_human_record(text)])
        wiki = tmp_path / "knowledge" / "wiki"
        store = _wiki_store(wiki)
        lock = RunLock(tmp_path)
        run = ReceiptRun(store, config={"librarian": {"witness_attestation_enabled": True}})
        with lock:
            entry = write_receipt_for_origin(
                store,
                origin_scope="scopeA",
                origin_session_id="sess1",
                origin_turn=1,
                claim="the winning claim",
                projects_root=pr,
                lock=lock,
                run=run,
            )
        assert entry is not None
        assert entry.channel == "witnessed"
        assert entry.witness_tag == "typed"
        assert entry.witness_paste == "detected"
        assert entry.to_dict()["witness_paste"] == "detected"
        assert ReceiptEntry.from_dict(entry.to_dict()).witness_paste == "detected"
        [parsed] = iter_receipts(store)
        assert parsed.witness_paste == "detected"

    def test_dict_without_the_key_loads_none(self) -> None:
        d = ReceiptEntry(origin_scope="s", memory_digest="m", channel="user-stated").to_dict()
        d.pop("witness_paste")
        assert ReceiptEntry.from_dict(d).witness_paste is None


# -- the store seam of athenaeum#3919 (wave 0): a store, a path or the old keyword ---------


def _forms(store: Any, wiki: Path) -> dict[str, tuple[tuple[Any, ...], dict[str, Any]]]:
    """The three ways a caller names one wiki: the open store, its path, the old keyword."""
    return {"store": ((store,), {}), "path": ((wiki,), {}), "keyword": ((), {"wiki_root": wiki})}


@pytest.mark.parametrize("form", ["store", "path", "keyword"])
def test_receipt_ledger_readers_accept_a_store_a_path_or_the_old_keyword(
    store: Any, tmp_path: Path, form: str
) -> None:
    from athenaeum.transcript_receipts import ledger_dir, list_ledger_names, read_ledger_bytes

    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    args, kw = _forms(store, wiki)[form]
    entry = ReceiptEntry(
        origin_scope="s", memory_digest="d", channel="user-stated", recorded_at="2026-10-09"
    )
    with RunLock(tmp_path) as lock:
        append_receipt(wiki, entry, lock=lock)
    assert ledger_dir(*args, **kw) == wiki / "_transcript_receipts"
    assert partition_path(*args, month="2026-10", **kw).name == "2026-10.jsonl"
    assert list_ledger_names(*args, dirname="_transcript_receipts", **kw) == [
        "_transcript_receipts/2026-10.jsonl"
    ]
    assert read_ledger_bytes(*args, name="_transcript_receipts/2026-10.jsonl", **kw)
    assert len(iter_receipts(*args, **kw)) == 1


def test_receipt_ledger_reads_degrade_on_a_path_the_seam_refuses(
    store: Any, tmp_path: Path
) -> None:
    from athenaeum.transcript_receipts import list_ledger_names, read_ledger_bytes

    inside = tmp_path / "wiki" / "sub"
    inside.mkdir(parents=True)
    assert read_ledger_bytes(inside, "x.jsonl") is None
    assert list_ledger_names(inside, "d") == []
    with pytest.raises(TypeError):
        read_ledger_bytes(name="x.jsonl")
    with pytest.raises(TypeError):
        iter_receipts(store, wiki_root=tmp_path / "wiki")
