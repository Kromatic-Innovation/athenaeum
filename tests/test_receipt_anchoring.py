# SPDX-License-Identifier: Apache-2.0
"""Tests for nightly witness/receipt anchoring and the off-machine mirror
(issue athenaeum#2040, ported to the published ``athenaeum-witness`` package
in issue athenaeum#3307).

One class per acceptance criterion:

* :class:`TestAnchoringSealerIsASealer` — ``AnchoringSealer`` satisfies the
  ``transcript_receipts.Sealer`` Protocol, and the dependency still runs one
  way only (``transcript_receipts`` imports nothing from the sealer modules),
  which is what makes "``transcript_receipts.py`` has no diff" a structural
  property rather than a promise about one commit.
* :class:`TestStoredProof` — a stored OpenTimestamps receipt attestation
  carries its proof inline, ``verify`` checks it through
  ``athenaeum_witness.verify_attestation``, and a legacy record with no inline
  proof is reported as ``proof-not-stored``.
* :class:`TestAnchorsOnceThenNotAgain` — a changed partition is anchored
  once; a re-run with no change makes NO new stamp; a failed stamp is retried.
  Nothing is imported from the witness ledger any more.
* :class:`TestLockIsRequired` — every ``wiki/`` write this issue adds refuses
  an unacquired lock with ``LockNotHeld``.
* :class:`TestMirrorSchema` — mirror records carry exactly ``ledger_id``,
  ``seq``, ``line_hash`` and the attestations, and no prompt digest (nor any
  other prompt-derived field) ever reaches the pushed knowledge repo. Proofs
  land under ``proofs/``.
* :class:`TestSelectAnchorers` — the selection seam, including
  ``local-clock`` always being present and ``rfc3161`` being refused.
* :class:`TestUpgradePending` — a pending OpenTimestamps attestation is
  upgraded by the nightly pass, and an already-complete one is not re-offered.
* :class:`TestReceiptsAnchorCli` — ``athenaeum receipts anchor`` end to end
  under the real run lock.
* :class:`TestLibrarianCallSite` — the nightly wiring: gated off by default,
  reached when the flag is on, and never fatal.

No test reaches a real calendar. The OpenTimestamps anchorer inside
``athenaeum_witness`` is replaced by :class:`_FakeOts` (through
``tests/witness_helpers.py``), so the real ``timestamp_digest`` /
``Ledger.anchor_head`` / ``verify_attestation`` paths run against it, and the
unit tests of :class:`AnchoringSealer` use :class:`_FakeMethod`, which has
the ``AnchorMethod`` interface. What is under test here is athenaeum's
selection, idempotency, lock and mirror behaviour, none of which should need
a calendar.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

import athenaeum_witness
import pytest

from athenaeum import receipt_sealers, witness_anchor
from athenaeum.receipt_sealers import (
    AnchoringSealer,
    AnchorMethod,
    anchors_partition_path,
    iter_stored_anchors,
    partition_digest,
    receipts_subject,
    select_anchorers,
)
from athenaeum.storage import facade_for
from athenaeum.storage.runlock import RunLock
from athenaeum.transcript_receipts import (
    LockNotHeld,
    ReceiptEntry,
    ReceiptPartition,
    Sealer,
    append_receipt,
    partition_path,
)
from tests import witness_helpers
from tests.store_support import run_roots

MONTH = "2026-10"

#: ``librarian.receipt_anchor.adapters`` naming OpenTimestamps as well as the
#: mandatory local clock.
OTS_CONFIG: dict[str, Any] = {"librarian": {"receipt_anchor": {"adapters": ["opentimestamps"]}}}


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


class _FakeMethod:
    """A stand-in :class:`athenaeum.receipt_sealers.AnchorMethod` (same
    ``source`` / ``anchor`` / ``verify`` interface).

    Counts its own ``anchor`` calls — the "anchored once, re-run makes no new
    stamp" criterion is a statement about how many times a calendar is asked,
    so counting is the only way to assert it. A non-``local-clock`` source
    stores a proof inline, as the real method does.
    """

    def __init__(self, source: str = "opentimestamps", status: str = "complete") -> None:
        self.source = source
        self.status = status
        self.anchor_calls: list[tuple[str, str]] = []
        self.verify_calls: list[str] = []

    def anchor(self, digest: str, subject: str, *, timeout: float = 10.0) -> dict[str, Any]:
        del timeout
        self.anchor_calls.append((digest, subject))
        record: dict[str, Any] = {
            "source": self.source,
            "status": self.status,
            "claimed_time": "2026-10-29T00:00:00.000Z",
            "detail": {"calendars_tried": ["https://example.invalid"]},
        }
        if self.source != "local-clock":
            record["proof"] = base64.b64encode(f"proof:{subject}".encode()).decode("ascii")
        return record

    def verify(self, raw: dict[str, Any], digest: str, *, subject: str) -> dict[str, Any]:
        del subject
        self.verify_calls.append(digest)
        return {
            "status": raw["status"],
            "verify_source": f"block-explorer:example.invalid/{self.source}",
            "detail": {},
        }


class _FakeOts:
    """Replacement for ``athenaeum_witness.anchor._OpenTimestampsAnchorer``.

    Install with :func:`fake_ots`; the instance of this class the fixture
    returns carries the knobs and the call log. ``anchor`` writes a proof file
    the way the real anchorer does, so everything downstream of it (proof
    read-back, ``Attestation.proof``, the mirror's proof copy) is the real code.
    """

    #: Statuses handed out by successive ``anchor`` calls (the last repeats).
    statuses: list[str] = ["complete"]
    #: What ``upgrade`` of a pending attestation yields; ``None`` keeps it pending.
    upgraded_status: str | None = "complete"
    anchor_calls: list[tuple[str, bytes]] = []
    upgrade_calls: list[str] = []
    proof_bytes = b"ots-proof-bytes"

    def __init__(self, ledger_dir: Any, **_kwargs: Any) -> None:
        self._dir = Path(ledger_dir)

    def _attestation(self, status: str, subject: str) -> Any:
        proof_rel = f"anchors/{witness_helpers.anchor.subject_safe(subject)}.ots"
        proof = self._dir / proof_rel
        proof.parent.mkdir(parents=True, exist_ok=True)
        proof.write_bytes(self.proof_bytes)
        return witness_helpers.anchor.Attestation(
            source="opentimestamps",
            status=status,
            claimed_time="2026-10-29T00:00:00.000Z",
            proof_path=proof_rel,
            detail={"calendars_tried": ["https://example.invalid"]},
        )

    def anchor(self, digest: bytes, subject: str, *, timeout: float = 10.0) -> Any:
        del timeout
        type(self).anchor_calls.append((subject, digest))
        status = (
            type(self).statuses.pop(0) if len(type(self).statuses) > 1 else type(self).statuses[0]
        )
        if status == "failed":
            return witness_helpers.anchor.Attestation(
                source="opentimestamps",
                status="failed",
                claimed_time="2026-10-29T00:00:00.000Z",
                proof_path=None,
                detail={"reason": "all-calendars-failed"},
            )
        return self._attestation(status, subject)

    def upgrade(self, att: Any) -> Any:
        type(self).upgrade_calls.append(att.status)
        if att.status != "pending" or type(self).upgraded_status is None:
            return att
        return witness_helpers.anchor.Attestation(
            source="opentimestamps",
            status=type(self).upgraded_status,
            claimed_time=att.claimed_time,
            proof_path=att.proof_path,
            detail={"upgraded": True},
        )

    def verify(self, att: Any, digest: bytes) -> Any:
        del digest
        return witness_helpers.anchor.VerifyResult(
            status=att.status, verify_source="block-explorer:example.invalid", detail={}
        )


@pytest.fixture
def fake_ots(monkeypatch: pytest.MonkeyPatch) -> type[_FakeOts]:
    """A fresh :class:`_FakeOts` subclass (its own call log and knobs)
    installed in place of the OpenTimestamps anchorer — no network."""

    class _Ots(_FakeOts):
        statuses = ["complete"]
        upgraded_status: str | None = "complete"
        anchor_calls: list[tuple[str, bytes]] = []
        upgrade_calls: list[str] = []

    monkeypatch.setattr(witness_helpers.anchor, "_OpenTimestampsAnchorer", _Ots)
    return _Ots


def _receipts_stamps(ots: type[_FakeOts]) -> list[str]:
    return [subject for subject, _digest in ots.anchor_calls if subject.startswith("receipts:")]


class _UnacquiredLock:
    """The failure case the lock rule exists for: a lock object that was
    never acquired. Production code reads only ``acquired``, so this is the
    whole surface."""

    acquired = False


class _HeldLock:
    acquired = True


def _receipt(wiki: Path, knowledge_root: Path, digest: str) -> None:
    """Append one real receipt line, through the real ledger writer."""
    lock = RunLock(knowledge_root)
    with lock:
        append_receipt(
            _store_of(wiki),
            ReceiptEntry(
                origin_scope="scopeA",
                memory_digest=digest,
                channel="user-stated",
                recorded_at=f"{MONTH}-09T00:00:00Z",
            ),
            lock=lock,
        )


def _ledger_with_receipts(tmp_path: Path, count: int = 2) -> tuple[Path, Path, Path]:
    """``(knowledge_root, wiki_root, witness_ledger_dir)`` with *count*
    receipts already appended."""
    knowledge_root = tmp_path / "knowledge"
    wiki = knowledge_root / "wiki"
    for n in range(count):
        _receipt(wiki, knowledge_root, f"digest{n}")
    return knowledge_root, wiki, tmp_path / "witness"


def _store_of(wiki: Path) -> Any:
    return facade_for(wiki.parent)


def _part(wiki: Path) -> ReceiptPartition:
    return ReceiptPartition(_store_of(wiki), MONTH)


def _sealer(anchorers: list[Any], lock: Any = None) -> AnchoringSealer:
    return AnchoringSealer(anchorers=anchorers, lock=lock or _HeldLock(), timeout=1.0)


def _append_witness_anchor(
    ledger_dir: Path, *, subject: str, digest: str, source: str, status: str
) -> None:
    """Record an attestation in the witness ledger as an ``anchor`` line and
    nothing else."""
    witness_helpers.append_line(
        ledger_dir,
        kind="anchor",
        hook_version="athenaeum-witness test",
        extra={
            "subject": subject,
            "digest": digest,
            "op": "anchor",
            "attestation": {
                "source": source,
                "status": status,
                "claimed_time": "2026-10-28T00:00:00.000Z",
                "proof_path": None,
                "detail": {"from": "session-end"},
            },
        },
    )


def _append_witness_turn(ledger_dir: Path, *, prompt_digest: str) -> None:
    """A real ``turn`` line — the thing whose digest must NEVER be mirrored."""
    witness_helpers.append_line(
        ledger_dir,
        kind="turn",
        host_version="1.0",
        hook_version="athenaeum-witness test",
        session="session-abc",
        turn=1,
        prompt_id="prompt-1",
        prompt_kind="human",
        prompt_digest=prompt_digest,
        raw_digest="sha256:rawrawraw",
        prompt_chars=42,
        channel="interactive",
    )


# ---------------------------------------------------------------------------
# AC1 — the Sealer Protocol, and the one-way dependency
# ---------------------------------------------------------------------------


class TestAnchoringSealerIsASealer:
    def test_isinstance_of_the_protocol(self, tmp_path: Path) -> None:
        sealer = _sealer([_FakeMethod()])
        assert isinstance(sealer, Sealer)

    def test_transcript_receipts_imports_nothing_from_the_sealers(self) -> None:
        """The dependency runs ONE way only.

        This is the durable half of "``transcript_receipts.py`` has no diff":
        the ledger module cannot acquire a reason to change when a sealer is
        added if it never names one. A counter-example (an
        ``import athenaeum.receipt_sealers`` landing in that module) fails
        here, where the reason is legible, rather than as a surprising import
        cycle later.
        """
        source = Path("src/athenaeum/transcript_receipts.py").read_text(encoding="utf-8")
        for forbidden in ("receipt_sealers", "witness_anchor"):
            assert f"import {forbidden}" not in source
            assert f"from athenaeum.{forbidden}" not in source

    def test_seal_record_names_the_anchor_sealer(self, tmp_path: Path) -> None:
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        record = _sealer([_FakeMethod()]).seal(_part(wiki), 1, len(lines), lines)
        assert record is not None
        assert record.sealer == receipt_sealers.ANCHOR_SEALER_NAME == "anchor"
        assert record.detail["subject"] == receipts_subject(MONTH, len(lines))
        assert record.detail["digest"] == partition_digest(lines)
        assert [att["source"] for att in record.detail["attestations"]] == ["opentimestamps"]

    def test_verify_accepts_the_live_range_and_records_verify_source(self, tmp_path: Path) -> None:
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        anchorer = _FakeMethod()
        sealer = _sealer([anchorer])
        record = sealer.seal(_part(wiki), 1, len(lines), lines)
        assert record is not None

        assert sealer.verify(_part(wiki), 1, len(lines), record) is True
        assert [r["verify_source"] for r in sealer.last_verify_results] == [
            "block-explorer:example.invalid/opentimestamps"
        ]

    def test_verify_rejects_a_mutated_range(self, tmp_path: Path) -> None:
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        sealer = _sealer([_FakeMethod()])
        record = sealer.seal(_part(wiki), 1, len(lines), lines)
        assert record is not None

        _receipt(wiki, knowledge_root, "a-later-receipt")
        grown = partition.read_text(encoding="utf-8").splitlines()
        assert sealer.verify(_part(wiki), 1, len(grown), record) is False

    def test_verify_rejects_an_absent_seal(self, tmp_path: Path) -> None:
        sealer = _sealer([_FakeMethod()])
        assert sealer.verify(_part(tmp_path), 1, 1, None) is False

    def test_verify_reports_an_unconfigured_source_as_unverified(self, tmp_path: Path) -> None:
        """An operator who drops an adapter from ``adapters`` must not thereby
        turn its old records into passes."""
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        record = _sealer([_FakeMethod()]).seal(_part(wiki), 1, len(lines), lines)
        assert record is not None

        dropped = _sealer([])
        assert dropped.verify(_part(wiki), 1, len(lines), record) is False
        assert dropped.last_verify_results == [
            {
                "status": "failed",
                "verify_source": "unconfigured",
                "detail": {"source": "opentimestamps"},
            }
        ]


# ---------------------------------------------------------------------------
# Stored proofs: inline under "proof", checked through the witness package
# ---------------------------------------------------------------------------


class TestStoredProof:
    def test_an_opentimestamps_receipt_attestation_carries_its_proof_inline(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )

        (record,) = iter_stored_anchors(_store_of(wiki), MONTH)
        by_source = {att["source"]: att for att in record.attestations}
        assert set(by_source) == {"opentimestamps", "local-clock"}
        assert base64.b64decode(by_source["opentimestamps"]["proof"]) == fake_ots.proof_bytes
        assert "proof" not in by_source["local-clock"]
        # The proof is not a file reference: nothing in the record names one.
        assert "proof_path" not in by_source["opentimestamps"]

    def test_verify_checks_the_inline_proof_through_verify_attestation(
        self, tmp_path: Path, fake_ots: type[_FakeOts], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        (stored,) = iter_stored_anchors(_store_of(wiki), MONTH)

        seen: list[Any] = []

        def _spy(attestation: Any, digest: str | None = None, **kwargs: Any) -> Any:
            seen.append((attestation, digest, kwargs))
            return SimpleNamespace(
                status="complete", verify_source="block-explorer:example.invalid", detail={}
            )

        monkeypatch.setattr(athenaeum_witness, "verify_attestation", _spy)
        sealer = _sealer(select_anchorers(OTS_CONFIG))

        assert sealer.verify(_part(wiki), 1, len(lines), stored.as_seal_record()) is True

        # Only the OpenTimestamps attestation goes to the package; the local
        # clock has nothing to check.
        ots_calls = [c for c in seen if c[0].source == "opentimestamps"]
        assert len(ots_calls) == 1
        attestation, digest, _kwargs = ots_calls[0]
        assert attestation.proof == fake_ots.proof_bytes
        assert attestation.subject == receipts_subject(MONTH, len(lines))
        assert digest == partition_digest(lines)
        assert {r["verify_source"] for r in sealer.last_verify_results} >= {
            "block-explorer:example.invalid"
        }

    def _legacy_record(self, tmp_path: Path) -> tuple[Path, list[str], Any, AnchoringSealer]:
        """A stored record in the pre-athenaeum#3307 shape: a complete
        OpenTimestamps attestation naming a ``proof_path`` and carrying no
        inline proof."""
        _knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        subject = receipts_subject(MONTH, len(lines))
        legacy = {
            "source": "opentimestamps",
            "status": "complete",
            "claimed_time": "2026-10-01T00:00:00.000Z",
            "proof_path": "anchors/receipts_2026-10_2.ots",
            "detail": {},
        }
        local = {
            "source": "local-clock",
            "status": "complete",
            "claimed_time": "2026-10-01T00:00:00.000Z",
            "detail": {},
        }
        record = receipt_sealers.StoredAnchor(
            month=MONTH,
            start_line=1,
            end_line=len(lines),
            subject=subject,
            digest=partition_digest(lines),
            op="anchor",
            attestations=[legacy, local],
        )
        sealer = _sealer(select_anchorers(OTS_CONFIG))
        return partition, lines, record, sealer

    def test_a_legacy_record_without_an_inline_proof_is_reported_not_stored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        partition, lines, record, sealer = self._legacy_record(tmp_path)
        checked: list[Any] = []
        monkeypatch.setattr(
            athenaeum_witness, "verify_attestation", lambda *a, **k: checked.append(a)
        )
        only_legacy = receipt_sealers.StoredAnchor.from_dict(
            {**record.to_dict(), "attestations": [record.attestations[0]]}
        )

        # On its own it neither passes ...
        part = _part(tmp_path / "knowledge" / "wiki")
        assert sealer.verify(part, 1, len(lines), only_legacy.as_seal_record()) is False
        assert sealer.last_verify_results == [
            {
                "status": "failed",
                "verify_source": "proof-not-stored",
                "detail": {"source": "opentimestamps"},
            }
        ]
        # ... nor is it sent to the package as if it could be checked.
        assert checked == []

    def test_a_legacy_record_is_not_evidence_of_tampering_beside_a_good_attestation(
        self, tmp_path: Path
    ) -> None:
        """It does not FAIL the record either: the content check ran and the
        local clock still verifies, so the record as a whole holds."""
        partition, lines, record, sealer = self._legacy_record(tmp_path)

        part = _part(tmp_path / "knowledge" / "wiki")
        assert sealer.verify(part, 1, len(lines), record.as_seal_record()) is True
        assert [r["verify_source"] for r in sealer.last_verify_results] == [
            "proof-not-stored",
            "local-clock",
        ]


# ---------------------------------------------------------------------------
# AC2 — anchored once, and not re-stamped
# ---------------------------------------------------------------------------


class TestAnchorsOnceThenNotAgain:
    def test_changed_partition_anchored_once_and_rerun_makes_no_new_stamp(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)

        first = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert first.anchored == [MONTH]
        assert _receipts_stamps(fake_ots) == [receipts_subject(MONTH, 2)]

        records = iter_stored_anchors(_store_of(wiki), MONTH)
        assert len(records) == 1
        assert records[0].op == "anchor"
        assert records[0].end_line == 2

        second = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert second.anchored == []
        assert second.unchanged == [MONTH]
        assert len(iter_stored_anchors(_store_of(wiki), MONTH)) == 1
        # The criterion, stated as a count: the calendar was asked ONCE for
        # this partition's digest, across two passes.
        assert len(_receipts_stamps(fake_ots)) == 1

    def test_a_grown_partition_is_anchored_again(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())
        _receipt(wiki, knowledge_root, "one-more")

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert report.anchored == [MONTH]
        records = iter_stored_anchors(_store_of(wiki), MONTH)
        assert [r.end_line for r in records] == [2, 3]

    def test_a_witness_ledger_attestation_of_the_digest_is_not_imported(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        """Receipt partitions are no longer anchored at SessionEnd, so the
        nightly has nothing to import: an ``anchor`` line already in the
        witness ledger for the SAME digest changes nothing, and the partition
        is stamped by this pass (``op`` ``anchor``, never ``import``)."""
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        _append_witness_anchor(
            ledger,
            subject=receipts_subject(MONTH, len(lines)),
            digest=partition_digest(lines),
            source="opentimestamps",
            status="complete",
        )

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )

        assert report.anchored == [MONTH]
        assert report.imported == []
        (record,) = iter_stored_anchors(_store_of(wiki), MONTH)
        assert record.op == "anchor"
        assert _receipts_stamps(fake_ots) == [receipts_subject(MONTH, len(lines))]

    def test_the_chain_head_is_anchored(self, tmp_path: Path, fake_ots: type[_FakeOts]) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert report.head_subject is not None
        assert report.head_subject.startswith("witness:")
        assert report.head_subject in [subject for subject, _digest in fake_ots.anchor_calls]
        sources = {
            att.source
            for att in athenaeum_witness.open_ledger(ledger).attestations()
            if att.subject == report.head_subject
        }
        assert sources == {"opentimestamps", "local-clock"}

    def test_an_empty_witness_ledger_anchors_no_head(self, tmp_path: Path) -> None:
        """Nothing to anchor, nothing anchored. The ledger is empty and there
        are no receipt partitions either."""
        wiki = tmp_path / "knowledge" / "wiki"
        report = witness_anchor.run_nightly_anchor(
            tmp_path / "witness", _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert report.head_subject is None
        assert report.anchored == []
        assert report.mirrored == 0

    def test_receipts_but_no_turns_anchors_no_head(self, tmp_path: Path) -> None:
        """Receipt anchors are no longer witness-ledger lines at all, so with
        receipts but no turns there is no head to anchor and nothing to
        mirror."""
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert report.anchored == [MONTH]
        assert report.head_subject is None
        assert report.mirrored == 0
        assert list(athenaeum_witness.open_ledger(ledger).lines()) == []

    def test_a_quiet_night_stamps_nothing_and_mirrors_nothing(self, tmp_path: Path) -> None:
        """The churn case (Seer review on PR athenaeum#2185, finding 1).

        A second pass with no new receipts and no new turns must produce no
        anchor line, no mirror record and therefore no commit — the
        librarian only snapshots when something was anchored, imported or
        mirrored.
        """
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _append_witness_turn(ledger, prompt_digest="sha256:" + "e" * 64)
        first = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert first.head_subject is not None

        second = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert second.to_dict() == {
            "anchored": [],
            "imported": [],
            "unchanged": [MONTH],
            "head_subject": None,
            "upgraded": [],
            "mirrored": 0,
        }

    def test_a_quiet_night_stays_quiet_with_signing_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3307: with signing on (the package's default), anchoring
        appends a ``session-cert`` line for the anchoring session. That line
        is not witness content, so it must not make the next night anchor
        again. Uses a real device key in a temporary config directory."""
        monkeypatch.delenv("ATHENAEUM_WITNESS_KEY_PROVIDER", raising=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _append_witness_turn(ledger, prompt_digest="sha256:" + "e" * 64)
        first = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert first.head_subject is not None
        kinds = [line.kind for line in athenaeum_witness.open_ledger(ledger).lines()]
        assert "session-cert" in kinds, kinds

        second = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert second.head_subject is None
        assert second.mirrored == 0

    def test_a_turn_after_the_last_head_anchor_is_anchored_again(self, tmp_path: Path) -> None:
        """The gate is "content past the anchored head seq", not "newer than
        the last anchor LINE": a genuine day of turns must still get its head
        anchored."""
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _append_witness_turn(ledger, prompt_digest="sha256:" + "e" * 64)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())
        _append_witness_turn(ledger, prompt_digest="sha256:" + "f" * 64)

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert report.head_subject is not None

    def test_a_failed_attestation_is_retried_next_pass(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        """Seer review on PR athenaeum#2185, finding 2.

        Digest equality alone is not "already anchored". An offline pass
        records a ``failed`` attempt; keying the skip on the digest would
        make that failure permanent and the partition would never be
        offered to a calendar again — contradicting this module's own "the
        next pass retries" contract.
        """
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        fake_ots.statuses = ["failed", "complete"]

        first = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert first.anchored == [MONTH]

        second = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert second.anchored == [MONTH], "a failed stamp must be retried"
        assert second.imported == []

        third = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert third.anchored == []
        assert third.unchanged == [MONTH], "once every source landed, leave it alone"


# ---------------------------------------------------------------------------
# AC3 — every wiki/ write happens under an acquired RunLock
# ---------------------------------------------------------------------------


class TestLockIsRequired:
    def test_seal_refuses_an_unacquired_lock(self, tmp_path: Path) -> None:
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        sealer = _sealer([_FakeMethod()], lock=_UnacquiredLock())
        with pytest.raises(LockNotHeld):
            sealer.seal(_part(wiki), 1, len(lines), lines)
        assert iter_stored_anchors(_store_of(wiki), MONTH) == []

    def test_append_stored_anchor_refuses_an_unacquired_lock(self, tmp_path: Path) -> None:
        record = receipt_sealers.StoredAnchor(
            month=MONTH, start_line=1, end_line=1, subject="s", digest="d", op="anchor"
        )
        store = _store_of(tmp_path / "wiki")
        with pytest.raises(LockNotHeld):
            receipt_sealers.append_stored_anchor(store, record, lock=_UnacquiredLock())
        assert not anchors_partition_path(store, MONTH).exists()

    def test_mirror_refuses_an_unacquired_lock(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_anchor(
            ledger,
            subject="witness:x:0",
            digest="sha256:aa",
            source="local-clock",
            status="complete",
        )
        with pytest.raises(LockNotHeld):
            witness_anchor.mirror_witness_anchors(ledger, _store_of(wiki), lock=_UnacquiredLock())
        assert not witness_anchor.witness_anchors_dir(_store_of(wiki)).exists()

    def test_the_nightly_pass_refuses_an_unacquired_lock(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        with pytest.raises(LockNotHeld):
            witness_anchor.run_nightly_anchor(
                ledger, _store_of(wiki), config=None, lock=_UnacquiredLock()
            )
        assert iter_stored_anchors(_store_of(wiki), MONTH) == []
        assert not witness_anchor.witness_anchors_dir(_store_of(wiki)).exists()

    def test_a_real_runlock_released_mid_flight_is_refused(self, tmp_path: Path) -> None:
        """The property is "acquired", not "is a RunLock": a real lock that
        has been released must be refused exactly like the stub above."""
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        lock = RunLock(knowledge_root)
        lock.acquire()
        lock.release()
        with pytest.raises(LockNotHeld):
            witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=lock)


# ---------------------------------------------------------------------------
# AC4 — the mirror's schema, and no prompt digest off-machine
# ---------------------------------------------------------------------------


def _mirror_records(wiki: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(witness_anchor.witness_anchors_dir(_store_of(wiki)).glob("*.jsonl")):
        for raw in path.read_text(encoding="utf-8").splitlines():
            if raw.strip():
                out.append(json.loads(raw))
    return out


class TestMirrorSchema:
    def test_records_hold_exactly_the_four_declared_keys(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())

        records = _mirror_records(wiki)
        assert records
        for record in records:
            assert set(record) == set(witness_anchor.MIRROR_RECORD_KEYS)
            assert isinstance(record["ledger_id"], str) and record["ledger_id"]
            assert isinstance(record["seq"], int)
            assert record["line_hash"].startswith("sha256:")
            assert isinstance(record["attestations"], list) and record["attestations"]

    def test_no_prompt_digest_reaches_the_pushed_repo(self, tmp_path: Path) -> None:
        """The schema assertion the criterion names, done as a SCAN rather
        than a key check: the mirror lives in the pushed knowledge repo, and
        a short human utterance's digest is dictionary-recoverable, so the
        bar is that no prompt-derived value appears anywhere in the bytes —
        not merely that the keys look right.
        """
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        prompt_digest = "sha256:" + "a" * 64
        _append_witness_turn(ledger, prompt_digest=prompt_digest)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())

        for path in witness_anchor.witness_anchors_dir(_store_of(wiki)).rglob("*"):
            if not path.is_file():
                continue
            raw = path.read_bytes()
            assert prompt_digest.encode() not in raw
            assert b"sha256:rawrawraw" not in raw
            assert b"session-abc" not in raw
            for forbidden in (b"prompt_digest", b"raw_digest", b"prompt_chars", b"segments"):
                assert forbidden not in raw

    def test_the_line_hash_mirrored_is_the_chain_authoritative_one(self, tmp_path: Path) -> None:
        """A mirror whose hashes do not match the chain proves nothing.

        The authoritative value for a line is what the NEXT line records as
        its ``prev``, so that is what this compares against.
        """
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_turn(ledger, prompt_digest="sha256:" + "c" * 64)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())
        _append_witness_turn(ledger, prompt_digest="sha256:" + "b" * 64)

        raws = []
        for path in sorted(ledger.glob("*.jsonl")):
            raws.extend(json.loads(raw) for raw in path.read_text().splitlines() if raw.strip())
        prev_by_seq = {raws[i]["seq"]: raws[i + 1]["prev"] for i in range(len(raws) - 1)}
        assert athenaeum_witness.open_ledger(ledger).verify().ok

        mirrored = {r["seq"]: r["line_hash"] for r in _mirror_records(wiki)}
        assert mirrored
        for seq, line_hash in mirrored.items():
            if seq in prev_by_seq:
                assert line_hash == prev_by_seq[seq]

    def test_rerunning_the_mirror_writes_nothing_new(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_turn(ledger, prompt_digest="sha256:" + "d" * 64)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())
        before = _mirror_records(wiki)
        assert before

        again = witness_anchor.mirror_witness_anchors(ledger, _store_of(wiki), lock=_HeldLock())
        assert again == 0
        assert _mirror_records(wiki) == before

    def test_proofs_are_copied_under_proofs(self, tmp_path: Path, fake_ots: type[_FakeOts]) -> None:
        """The mirror copies each attestation's proof bytes (read back from
        the ledger through ``Attestation.proof``) under ``proofs/``, by the
        basename of the attestation's own ``proof_path``."""
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_turn(ledger, prompt_digest="sha256:" + "c" * 64)
        witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )

        (ots,) = [
            att
            for att in athenaeum_witness.open_ledger(ledger).attestations()
            if att.source == "opentimestamps"
        ]
        assert ots.proof_path
        proofs = witness_anchor.witness_anchor_proofs_dir(_store_of(wiki))
        copied = proofs / PurePosixPath(ots.proof_path).name
        assert copied.is_file()
        assert copied.read_bytes() == fake_ots.proof_bytes

    def test_a_local_clock_attestation_with_no_proof_still_mirrors(self, tmp_path: Path) -> None:
        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del knowledge_root
        _append_witness_turn(ledger, prompt_digest="sha256:" + "c" * 64)
        witness_anchor.run_nightly_anchor(ledger, _store_of(wiki), config=None, lock=_HeldLock())
        records = _mirror_records(wiki)
        assert records
        assert all(att["source"] == "local-clock" for r in records for att in r["attestations"])
        assert not witness_anchor.witness_anchor_proofs_dir(_store_of(wiki)).exists()


# ---------------------------------------------------------------------------
# The selection seam
# ---------------------------------------------------------------------------


class TestSelectAnchorers:
    def test_default_is_local_clock_only(self) -> None:
        anchorers = select_anchorers(None)
        assert [a.source for a in anchorers] == ["local-clock"]
        assert all(isinstance(a, AnchorMethod) for a in anchorers)

    def test_local_clock_is_always_present(self) -> None:
        anchorers = select_anchorers(OTS_CONFIG)
        assert [a.source for a in anchorers] == ["opentimestamps", "local-clock"]

    def test_opentimestamps_carries_its_calendars_and_block_source(self) -> None:
        config = {
            "librarian": {
                "receipt_anchor": {
                    "adapters": ["opentimestamps"],
                    "ots_calendars": ["https://calendar.example.invalid"],
                    "ots_block_source": "offline",
                }
            }
        }
        ots, local = select_anchorers(config)
        assert ots.calendars == ("https://calendar.example.invalid",)
        assert ots.block_source == "offline"
        assert local.calendars == ()

    def test_rfc3161_is_no_longer_an_adapter(self) -> None:
        from athenaeum.receipt_settings import ReceiptAnchorConfigError

        config = {"librarian": {"receipt_anchor": {"adapters": ["rfc3161", "local-clock"]}}}
        with pytest.raises(ReceiptAnchorConfigError):
            select_anchorers(config)

    def test_an_unknown_adapter_raises(self) -> None:
        from athenaeum.receipt_settings import ReceiptAnchorConfigError

        config = {"librarian": {"receipt_anchor": {"adapters": ["carrier-pigeon"]}}}
        with pytest.raises(ReceiptAnchorConfigError):
            select_anchorers(config)

    def test_select_sealer_is_unchanged_by_anchoring(self) -> None:
        """The two seams are independent: anchoring must not have changed
        what ``select_sealer`` returns for a default config."""
        from athenaeum.transcript_receipts import NoopSealer

        assert isinstance(receipt_sealers.select_sealer(None), NoopSealer)


# ---------------------------------------------------------------------------
# Pending-proof upgrade
# ---------------------------------------------------------------------------


def _ledger_with_a_pending_head(ledger: Path, fake_ots: type[_FakeOts], status: str) -> str:
    """Seed a witness ledger with one turn whose head carries an
    OpenTimestamps attestation in *status*, through the real
    ``Ledger.anchor_head`` (the fake calendar), and return its subject."""
    _append_witness_turn(ledger, prompt_digest="sha256:" + "d" * 64)
    fake_ots.statuses = [status]
    (att,) = athenaeum_witness.open_ledger(ledger).anchor_head(["opentimestamps"])
    fake_ots.anchor_calls.clear()
    return att.subject


class TestUpgradePending:
    def test_a_pending_attestation_is_upgraded(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        subject = _ledger_with_a_pending_head(ledger, fake_ots, "pending")

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )

        assert report.upgraded == [subject]
        assert fake_ots.upgrade_calls == ["pending"]
        latest = [
            att
            for att in athenaeum_witness.open_ledger(ledger).attestations()
            if att.source == "opentimestamps" and att.subject == subject
        ][-1]
        assert (latest.op, latest.status) == ("upgrade", "complete")

    def test_an_already_complete_attestation_is_not_upgraded(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _ledger_with_a_pending_head(ledger, fake_ots, "complete")

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )
        assert report.upgraded == []
        assert fake_ots.upgrade_calls == []

    def test_a_pending_attestation_with_no_configured_adapter_is_left_alone(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        _ledger_with_a_pending_head(ledger, fake_ots, "pending")

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=None, lock=_HeldLock()
        )
        assert report.upgraded == []
        assert fake_ots.upgrade_calls == []


# ---------------------------------------------------------------------------
# The CLI, under the real run lock
# ---------------------------------------------------------------------------


class TestReceiptsAnchorCli:
    def test_anchor_runs_under_the_real_lock_and_reports_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import main

        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del wiki
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
        _append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)

        rc = main(["receipts", "anchor", "--path", str(knowledge_root), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["anchored"] == [MONTH]
        assert payload["mirrored"] >= 1

        rc = main(["receipts", "anchor", "--path", str(knowledge_root), "--json"])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["anchored"] == []
        assert payload["unchanged"] == [MONTH]

    def test_anchor_releases_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.cli import main

        knowledge_root, _wiki, ledger = _ledger_with_receipts(tmp_path)
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
        assert main(["receipts", "anchor", "--path", str(knowledge_root), "--json"]) == 0

        # A second acquisition must succeed: a command that leaked the lock
        # would wedge every later mutating command on this machine.
        lock = RunLock(knowledge_root)
        lock.acquire()
        assert lock.acquired
        lock.release()

    def test_anchor_text_output_names_partitions_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import main

        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
        assert main(["receipts", "anchor", "--path", str(knowledge_root)]) == 0
        out = capsys.readouterr().out
        assert f"anchored:  {MONTH}" in out
        assert "receipts anchor:" in out
        # No receipt content, ever: the ledger's own line bytes must not
        # appear in a terminal transcript.
        for line in partition_path(_store_of(wiki), MONTH).read_text(encoding="utf-8").splitlines():
            assert line not in out


# ---------------------------------------------------------------------------
# The nightly call site
# ---------------------------------------------------------------------------


class TestLibrarianCallSite:
    def _ctx(self, tmp_path: Path, *, config: dict[str, Any] | None, lock: Any) -> Any:
        from athenaeum.librarian import RunContext

        knowledge_root = tmp_path / "knowledge"
        ctx = RunContext.__new__(RunContext)
        ctx.knowledge_root = knowledge_root
        ctx.wiki_root = knowledge_root / "wiki"
        ctx.config = config
        ctx.dry_run = False
        ctx.lock = lock
        return run_roots(ctx)

    def test_off_by_default_does_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian

        monkeypatch.delenv("ATHENAEUM_WITNESS_LEDGER_ENABLED", raising=False)
        calls: list[Any] = []
        monkeypatch.setattr(witness_anchor, "run_nightly_anchor", lambda *a, **k: calls.append(a))
        librarian._maybe_run_nightly_anchor(self._ctx(tmp_path, config=None, lock=_HeldLock()))
        assert calls == []

    def test_dry_run_does_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum import librarian

        calls: list[Any] = []
        monkeypatch.setattr(witness_anchor, "run_nightly_anchor", lambda *a, **k: calls.append(a))
        ctx = self._ctx(
            tmp_path,
            config={"librarian": {"witness_ledger_enabled": True}},
            lock=_HeldLock(),
        )
        ctx.dry_run = True
        librarian._maybe_run_nightly_anchor(ctx)
        assert calls == []

    def test_no_lock_does_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum import librarian

        calls: list[Any] = []
        monkeypatch.setattr(witness_anchor, "run_nightly_anchor", lambda *a, **k: calls.append(a))
        librarian._maybe_run_nightly_anchor(
            self._ctx(
                tmp_path,
                config={"librarian": {"witness_ledger_enabled": True}},
                lock=None,
            )
        )
        assert calls == []

    def test_flag_on_with_a_lock_runs_the_pass_and_commits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import librarian

        knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        del wiki
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(ledger))
        snapshots: list[str] = []
        monkeypatch.setattr(
            librarian.FilesystemStore,
            "snapshot",
            lambda self, label: snapshots.append(label),
        )
        ctx = self._ctx(
            tmp_path,
            config={"librarian": {"witness_ledger_enabled": True}},
            lock=_HeldLock(),
        )
        ctx.knowledge_root = knowledge_root
        ctx.wiki_root = knowledge_root / "wiki"
        _append_witness_turn(ledger, prompt_digest="sha256:" + "a" * 64)
        librarian._maybe_run_nightly_anchor(ctx)

        assert iter_stored_anchors(_store_of(knowledge_root / "wiki"), MONTH)
        assert _mirror_records(knowledge_root / "wiki")
        assert len(snapshots) == 1

    def test_a_failure_is_non_fatal(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from athenaeum import librarian

        def _boom(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("calendar on fire")

        monkeypatch.setattr(witness_anchor, "run_nightly_anchor", _boom)
        ctx = self._ctx(
            tmp_path,
            config={"librarian": {"witness_ledger_enabled": True}},
            lock=_HeldLock(),
        )
        librarian._maybe_run_nightly_anchor(ctx)  # must not raise

    def test_the_call_site_is_before_the_push(self) -> None:
        """Ordering is load-bearing: the mirror exists so the records LEAVE
        the machine, which only happens if they are written and committed
        before the post-run push."""
        source = Path("src/athenaeum/librarian.py").read_text(encoding="utf-8")
        anchor_at = source.index("    _maybe_run_nightly_anchor(ctx)")
        push_at = source.index("_maybe_push_after_run(", anchor_at)
        # Adjacent, not merely earlier: nothing between the two but the
        # call's own blank line.
        between = source[anchor_at + len("    _maybe_run_nightly_anchor(ctx)") : push_at]
        assert between.strip() == ""

    def test_a_still_pending_upgrade_still_appends_its_attempt(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        """An upgrade attempt is recorded by ``Ledger.anchor_head`` even when
        the calendar still reports ``pending`` (a change from the in-tree
        package, which wrote nothing); the pass reports no upgrade."""
        _knowledge_root, wiki, ledger = _ledger_with_receipts(tmp_path)
        subject = _ledger_with_a_pending_head(ledger, fake_ots, "pending")
        fake_ots.upgraded_status = None  # the calendar still says pending
        before = len(list(witness_helpers.iter_lines(ledger)))

        report = witness_anchor.run_nightly_anchor(
            ledger, _store_of(wiki), config=OTS_CONFIG, lock=_HeldLock()
        )

        assert report.upgraded == []
        assert fake_ots.upgrade_calls == ["pending"]
        appended = [
            line
            for line in list(witness_helpers.iter_lines(ledger))[before:]
            if line.extra.get("op") == "upgrade"
        ]
        assert [line.extra["subject"] for line in appended] == [subject]
        assert appended[0].extra["attestation"]["status"] == "pending"


class TestWholePartitionOnly:
    def test_a_sub_range_is_refused(self, tmp_path: Path) -> None:
        """The subject is ``receipts:<YYYY-MM>:<line_count>``, defined over
        the whole partition: a sub-range would record a line count that does
        not describe the digest beside it."""
        knowledge_root, wiki, _ledger = _ledger_with_receipts(tmp_path, count=3)
        del knowledge_root
        partition = partition_path(_store_of(wiki), MONTH)
        lines = partition.read_text(encoding="utf-8").splitlines()
        sealer = _sealer([_FakeMethod()])
        with pytest.raises(ValueError, match="whole partitions only"):
            sealer.seal(_part(wiki), 2, 3, lines[1:])
        assert iter_stored_anchors(_store_of(wiki), MONTH) == []

    def test_select_sealer_can_never_name_this_sealer(self) -> None:
        """Why raising above is safe: intake cannot reach this sealer.

        ``librarian.receipt_sealer``'s vocabulary is ``noop``/``signing``;
        anything else raises in the resolver, so no configuration makes
        ``AnchoringSealer`` the sealer ``append_receipt`` is handed.
        """
        from athenaeum.receipt_settings import ReceiptSealerConfigError

        with pytest.raises(ReceiptSealerConfigError):
            receipt_sealers.select_sealer({"librarian": {"receipt_sealer": "anchor"}})


class TestSessionEndIsUnchanged:
    """The nightly's new-content gate must NOT leak into athenaeum#2156.

    SessionEnd's contract is "anchor the chain head at EVERY SessionEnd",
    lock-free and inside a 10 second budget — it is a session boundary, not
    a periodic sweep, and it has no run lock with which to consult or write
    anything else. The two functions live in one module and their head
    reads look identical, which is exactly why this pin exists.
    """

    def test_session_end_anchors_the_head_with_no_new_content(
        self, tmp_path: Path, fake_ots: type[_FakeOts]
    ) -> None:
        _knowledge_root, _wiki, ledger = _ledger_with_receipts(tmp_path)
        _append_witness_anchor(
            ledger,
            subject="witness:pw-x:1",
            digest="sha256:" + "a" * 64,
            source="local-clock",
            status="complete",
        )
        before = len(list(witness_helpers.iter_lines(ledger)))

        witness_anchor.run_session_end_anchor(ledger, budget_seconds=5.0)

        after = list(witness_helpers.iter_lines(ledger))
        head_anchors = [
            line
            for line in after[before:]
            if line.kind == "anchor" and str(line.extra.get("subject", "")).startswith("witness:")
        ]
        assert head_anchors, "SessionEnd anchors the head unconditionally"
        # Head only: no receipt partition was stamped.
        assert _receipts_stamps(fake_ots) == []
