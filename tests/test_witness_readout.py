# SPDX-License-Identifier: Apache-2.0
"""``athenaeum receipts attest-readout`` and :mod:`athenaeum.witness_readout`
(issue athenaeum#2160, epic athenaeum#2144; ``witness-strength-mismatch``
added to the vocabulary by issue athenaeum#2333).

What is under test, acceptance criterion by acceptance criterion:

* :class:`TestEveryMissReason` — a fixture receipt ledger carrying ONE
  example of each
  :data:`athenaeum.witness_attestation.MISS_REASONS` reason produces the
  exact expected counts in BOTH renderings, and lists every non-``flag-off``
  miss as an incident (AC1).
* :class:`TestExitCode` — clean -> ``0``; each of the three incident sources
  SINGLY -> ``INCIDENT_EXIT`` (AC2).
* :class:`TestNoPlaintext` — no 64-hex run in either rendering, even when
  every receipt carries a real digest and the witness ledger carries real
  line hashes (AC3).
* :class:`TestLikelyFalseNegative` — the ``transcript_origin == "human"`` +
  ``transcript_entrypoint == "cli"`` flag, pinned both ways (AC4).
* :class:`TestNightly` — the librarian end-of-run pass emits ONE WARNING per
  incident class, with its count, and never one per incident (AC5).
* :class:`TestWitnessSide` — unsigned lines, anchor coverage, the
  ``session-close`` deficit, the tolerant hook-error read, and ``--since``.
  Includes the two pins the review on PR athenaeum#2186 asked for: a
  by-design non-human turn (``launch-argument``, ``subagent``, ``system``,
  ``task-notification``, ``local-command``, any non-interactive channel)
  creates NO deficit, and two cumulative ``session-close`` snapshots for one
  session are not summed.
* :class:`TestSupersededReceipts` — the append-only ledger holds history, so
  a miss that was later resolved to a ``witnessed`` hit must not be reported
  as a live incident (same review, finding 2), pinned in both directions.

No network, no key provider, no transcript: the readout's whole contract is
that it reads the receipt ledger and the witness index and nothing else, so
every fixture here is built from those two writers' own public APIs.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import athenaeum_witness
import pytest

from athenaeum import witness_readout
from athenaeum.storage.facade import StorageFacade
from athenaeum.transcript_receipts import ReceiptEntry, append_receipt
from athenaeum.witness_attestation import MISS_REASONS
from athenaeum.witness_readout import (
    INCIDENT_HOOK_ERROR,
    INCIDENT_PROVENANCE_MISS,
    INCIDENT_SESSION_CLOSE_DEFICIT,
    INCIDENT_STRENGTH_MISMATCH,
    build_readout,
    render_text,
)
from tests import witness_helpers
from tests.store_support import run_roots

MONTH = "2026-10"

#: A 64-hex run — the shape AC3 forbids anywhere in either rendering. Word
#: boundaries are deliberately NOT used: a digest embedded in a longer token
#: would still be a leaked digest.
_HEX64 = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)

#: Every declared :data:`MISS_REASONS` value, one example each -- four of
#: them with a `:`-suffixed value attached the way `witness_attestation.
#: attest` attaches one, so the bucketing rule is exercised rather than
#: assumed. `witness-strength-mismatch` (issue athenaeum#2333) is included
#: here even though it is reported alongside a HIT, not instead of one
#: (:class:`AttestationOutcome`'s own docstring) -- this fixture only cares
#: about `witness_miss` bucketing, which does not distinguish the two.
EVERY_REASON: tuple[str, ...] = (
    "ledger-absent",
    "no-entry",
    "kind-not-human:agent",
    "channel-not-interactive:non-interactive",
    "digest-mismatch",
    "session-mismatch",
    "chain-broken",
    "transcript-origin-not-human",
    "transcript-promptsource:absent",
    "sidechain",
    "flag-off",
    "witness-strength-mismatch:os-keystore",
    "witness-unavailable",
)


def _librarian_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Only this module's own records — a readout builds a witness index,
    and an unrelated library warning must not read as a readout warning."""
    return [r for r in caplog.records if r.name == "athenaeum.librarian"]


def _librarian_warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in _librarian_records(caplog) if r.levelno == logging.WARNING]


class _HeldLock:
    """A stand-in :class:`athenaeum.storage.runlock.RunLock` that reports held.

    ``append_receipt`` refuses to write without one; nothing in this file
    exercises locking itself.
    """

    acquired = True

    def is_held(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _receipt(
    store: StorageFacade,
    *,
    digest: str,
    channel: str = "user-stated",
    witness_miss: str | None = None,
    witness_tag: str | None = None,
    witness_ref: str | None = None,
    transcript_origin: str | None = None,
    transcript_entrypoint: str | None = None,
    session: str = "11111111-2222-3333-4444-555555555555",
    month: str = MONTH,
    day: int = 9,
) -> ReceiptEntry:
    entry = ReceiptEntry(
        origin_scope="raw/auto-memory",
        memory_digest=digest,
        channel=channel,
        origin_session_id=session,
        origin_turn=1,
        utterance_digest=digest,
        transcript_prefix_digest=digest,
        transcript_line_count=3,
        recorded_at=f"{month}-{day:02d}T00:00:00Z",
        witness_tag=witness_tag,
        witness_ref=witness_ref,
        witness_miss=witness_miss,
        transcript_origin=transcript_origin,
        transcript_entrypoint=transcript_entrypoint,
    )
    append_receipt(store, entry, lock=_HeldLock())
    return entry


def _digest(n: int) -> str:
    """A realistic 64-hex memory digest — the readout must never echo it."""
    return f"{n:064x}"


def _witness_turn(
    ledger_dir: Path,
    *,
    seq_hint: int,
    sig: bool = False,
    prompt_kind: str = "human",
    channel: str = "interactive",
    session: str = "11111111-2222-3333-4444-555555555555",
) -> Any:
    """One real ``turn`` witness line, unsigned unless *sig* is set.

    Unsigned is the realistic default: the hook writes with
    ``key_provider: none`` unless an operator configured a signing key, and
    the unsigned-line COUNT is one of the numbers this readout reports.
    """
    kwargs: dict[str, Any] = {
        "ts": f"{MONTH}-09T00:00:0{seq_hint % 10}.000Z",
        "turn": seq_hint,
        "prompt_id": f"p{seq_hint}-{prompt_kind}-{channel}",
        "prompt_kind": prompt_kind,
        "prompt_digest": "sha256:" + _digest(seq_hint),
        "prompt_chars": 12,
        "channel": channel,
        "signals": {"entrypoint": "cli"},
    }
    if sig:
        return witness_helpers.signed_turn(
            ledger_dir, device=witness_helpers.device_key(), session=session, **kwargs
        )
    return witness_helpers.append_line(
        ledger_dir, kind="turn", hook_version="athenaeum-witness test", session=session, **kwargs
    )


def _witness_session_close(
    ledger_dir: Path, *, session: str, turns: int, turns_witnessed: int
) -> None:
    witness_helpers.append_line(
        ledger_dir,
        kind="session-close",
        hook_version="athenaeum-witness test",
        ts=f"{MONTH}-09T23:00:00.000Z",
        session=session,
        turns=turns,
        last_seq=turns,
        turns_witnessed=turns_witnessed,
    )


def _ended_session_with_deficit(
    ledger_dir: Path, *, session: str, unwitnessed: int, witnessed: int = 1
) -> None:
    """An ENDED session carrying *unwitnessed* witness-ELIGIBLE turns that
    are not witnessable-human.

    "Eligible but not witnessable" has exactly one shape: an `interactive`
    turn whose leading `<tag` the classifier did not recognise, so
    `classify_prompt_kind` returned its default-deny `unknown`. That is the
    only way a turn the design DOES attest can end up unattested, which is
    what the deficit exists to surface.
    """
    seq = 0
    for _ in range(witnessed):
        seq += 1
        _witness_turn(ledger_dir, seq_hint=seq, session=session)
    for _ in range(unwitnessed):
        seq += 1
        _witness_turn(ledger_dir, seq_hint=seq, session=session, prompt_kind="unknown")
    _witness_session_close(
        ledger_dir, session=session, turns=witnessed + unwitnessed, turns_witnessed=witnessed
    )


def _witness_line_probe(prompt_kind: str, channel: str = "interactive") -> Any:
    """An in-memory `WitnessLine` for predicate tests -- no ledger write."""
    return athenaeum_witness.WitnessLine.from_dict(
        {
            "v": 2,
            "ledger_id": "pw-0123456789abcdef",
            "seq": 1,
            "kind": "turn",
            "ts": f"{MONTH}-09T00:00:00.000Z",
            "host": {"app": "claude-code", "version": ""},
            "hook_version": "athenaeum-witness test",
            "prev": "",
            "prompt_kind": prompt_kind,
            "channel": channel,
        }
    )


def _hook_errors(cache_dir: Path, *names: str, torn: bool = False) -> None:
    """Write ``witness_hook_errors.jsonl`` the way
    ``claude_code_adapter._log_witness_error`` writes it. *torn* appends an
    unterminated partial final line, which the readout must survive."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / witness_readout.HOOK_ERROR_FILENAME
    with path.open("a", encoding="utf-8") as fh:
        for name in names:
            fh.write(json.dumps({"ts": f"{MONTH}-09T00:00:00+00:00", "error": name}) + "\n")
        if torn:
            fh.write('{"ts": "2026-10-09T00:00:00+00:00", "err')


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any) -> dict[str, Any]:
    """``{knowledge, wiki, store, witness, cache}``, every path under ``tmp_path``.

    Both env overrides are set so neither the witness ledger nor the cache
    dir can reach a real machine path — and so no absolute home-directory
    literal is ever written into this file (``public-safe-lint``).

    ``store`` is a files-backed store over ``knowledge``, opened by the
    ``open_test_store`` fixture (athenaeum#3919, athenaeum#4116); the witness and cache
    directories stay beside it, outside the store.
    """
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    witness = tmp_path / "witness"
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    return {
        "knowledge": knowledge,
        "wiki": wiki,
        "store": open_test_store(knowledge),
        "witness": witness,
        "cache": cache,
    }


# ---------------------------------------------------------------------------
# AC1 — every miss reason, both renderings
# ---------------------------------------------------------------------------


class TestEveryMissReason:
    def _ledger(self, world: dict[str, Any]) -> None:
        for n, reason in enumerate(EVERY_REASON):
            _receipt(world["store"], digest=_digest(n), witness_miss=reason)
        # Two hits, one per witness_tag, so the tag split is non-trivial.
        _receipt(
            world["store"],
            digest=_digest(90),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:4",
        )
        _receipt(
            world["store"],
            digest=_digest(91),
            channel="witnessed",
            witness_tag="slash-args",
            witness_ref="pw-0123456789abcdef:5",
        )

    def test_every_reason_in_miss_reasons(self) -> None:
        """The fixture's reason list IS the shipped vocabulary — bucketed,
        so a `:`-suffixed reason is checked against its prefix."""
        buckets = {r.split(":", 1)[0] for r in EVERY_REASON}
        assert buckets == set(MISS_REASONS)

    def test_counts_are_exact(self, world: dict[str, Any]) -> None:
        self._ledger(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )

        assert summary.user_stated_total == 13
        assert summary.witnessed_total == 2
        assert summary.witnessed_by_tag == {"slash-args": 1, "typed": 1}
        # `witness-strength-mismatch` is a MISS_REASONS value but NOT a miss
        # (issue athenaeum#2333) -- it never lands in miss_counts.
        assert summary.miss_counts == {
            bucket: 1 for bucket in MISS_REASONS if bucket != INCIDENT_STRENGTH_MISMATCH
        }
        assert sum(summary.miss_counts.values()) == 12

        # Eleven provenance-miss incidents: every reason except `flag-off`
        # (not an incident) and `witness-strength-mismatch` (its own class).
        # `witness-unavailable` IS one here: athenaeum_witness imports in this
        # process (issue athenaeum#3306).
        # (not an incident) and `witness-strength-mismatch` (its own class).
        provenance = [i for i in summary.incidents if i.incident_class == INCIDENT_PROVENANCE_MISS]
        assert len(provenance) == 11
        assert {i.reason for i in provenance} == set(EVERY_REASON) - {
            "flag-off",
            "witness-strength-mismatch:os-keystore",
        }
        assert "flag-off" not in {i.reason for i in summary.incidents}

        # And exactly one strength-mismatch incident, never double-counted
        # as a miss, never flagged a false negative (nothing was missed).
        strength = [i for i in summary.incidents if i.incident_class == INCIDENT_STRENGTH_MISMATCH]
        assert len(strength) == 1
        assert strength[0].reason == "witness-strength-mismatch:os-keystore"
        assert strength[0].likely_false_negative is False

    def test_json_and_text_carry_the_same_numbers(self, world: dict[str, Any]) -> None:
        self._ledger(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        payload = summary.to_dict()
        text = render_text(summary)

        assert payload["user_stated_total"] == 13
        assert payload["witnessed_total"] == 2
        assert payload["witnessed_by_tag"] == {"slash-args": 1, "typed": 1}
        assert payload["miss_counts"] == {
            bucket: 1 for bucket in MISS_REASONS if bucket != INCIDENT_STRENGTH_MISMATCH
        }
        # 12 total incidents: 11 provenance-miss + 1 strength-mismatch.
        assert len(payload["incidents"]) == 12
        assert payload["incident_class_counts"] == {
            INCIDENT_PROVENANCE_MISS: 11,
            INCIDENT_STRENGTH_MISMATCH: 1,
        }
        assert payload["ok"] is False

        assert "user-stated:      13" in text
        assert "witnessed:        2" in text
        assert "misses:           12" in text
        assert "incidents: 12" in text
        for reason in EVERY_REASON:
            if reason == "flag-off":
                continue
            assert f"reason={reason}" in text
        # And every MISS bucket's own count line is present in the
        # breakdown -- `witness-strength-mismatch` is NOT a miss bucket,
        # so it is deliberately excluded from this loop.
        for bucket in MISS_REASONS:
            if bucket == INCIDENT_STRENGTH_MISMATCH:
                continue
            assert f"    {bucket}: 1" in text

    def test_cli_emits_both_renderings(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_receipts import INCIDENT_EXIT
        from athenaeum.cli import main

        self._ledger(world)
        rc = main(["receipts", "attest-readout", "--path", str(world["knowledge"]), "--json"])
        assert rc == INCIDENT_EXIT
        payload = json.loads(capsys.readouterr().out)
        assert payload["user_stated_total"] == 13
        assert len(payload["incidents"]) == 12

        rc = main(["receipts", "attest-readout", "--path", str(world["knowledge"])])
        assert rc == INCIDENT_EXIT
        text = capsys.readouterr().out
        assert "user-stated:      13" in text
        assert "incidents: 12" in text


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5 review, Seer finding 1) — a strength-mismatch
# receipt is a HIT with an incident, never a miss, never a false negative.
# ---------------------------------------------------------------------------


class TestStrengthMismatchPartitionsFromMiss:
    """Pins the exact shape Seer flagged: a ``"witnessed"`` receipt whose
    ``witness_miss`` is ``witness-strength-mismatch:<claimed>`` must raise
    its own incident, but must NOT also land in ``miss_counts`` (that would
    double-count one receipt as both witnessed and missed), and must NOT be
    flagged ``likely_false_negative`` even when its ``transcript_origin``/
    ``transcript_entrypoint`` are the exact human+cli shape that DOES flag a
    real miss -- nothing was missed here, so that flag would be a false
    statement."""

    def _mismatch_receipt(self, world: dict[str, Any]) -> None:
        _receipt(
            world["store"],
            digest=_digest(1),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:9",
            witness_miss="witness-strength-mismatch:os-keystore",
            transcript_origin="human",
            transcript_entrypoint="cli",
        )

    def test_raises_its_own_incident_class(self, world: dict[str, Any]) -> None:
        self._mismatch_receipt(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert len(summary.incidents) == 1
        incident = summary.incidents[0]
        assert incident.incident_class == INCIDENT_STRENGTH_MISMATCH
        assert incident.reason == "witness-strength-mismatch:os-keystore"
        assert summary.ok is False

    def test_is_not_also_counted_as_a_miss(self, world: dict[str, Any]) -> None:
        self._mismatch_receipt(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.miss_counts == {}
        assert sum(summary.miss_counts.values()) == 0

    def test_is_counted_as_witnessed_not_user_stated(self, world: dict[str, Any]) -> None:
        self._mismatch_receipt(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.witnessed_total == 1
        assert summary.user_stated_total == 0

    def test_is_never_flagged_a_false_negative(self, world: dict[str, Any]) -> None:
        """The receipt's own transcript_origin/transcript_entrypoint are
        the EXACT shape (human + cli) that flags a real miss -- pinned here
        so that shape alone is proven NOT sufficient once the incident
        class is strength-mismatch rather than provenance-miss."""
        self._mismatch_receipt(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.incidents[0].likely_false_negative is False

    def test_incident_class_counts_and_text_agree(self, world: dict[str, Any]) -> None:
        self._mismatch_receipt(world)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.incident_class_counts() == {INCIDENT_STRENGTH_MISMATCH: 1}
        text = render_text(summary)
        assert f"  {INCIDENT_STRENGTH_MISMATCH}: 1" in text
        assert "reason=witness-strength-mismatch:os-keystore" in text
        assert "LIKELY-FALSE-NEGATIVE" not in text
        assert "misses:           0" in text


# ---------------------------------------------------------------------------
# AC2 — exit code, each incident source singly
# ---------------------------------------------------------------------------


class TestExitCode:
    def _run(self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> int:
        from athenaeum.cli import main

        rc = main(["receipts", "attest-readout", "--path", str(world["knowledge"])])
        capsys.readouterr()
        return rc

    def test_clean_exits_zero(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _receipt(
            world["store"],
            digest=_digest(1),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:1",
        )
        _receipt(world["store"], digest=_digest(2), witness_miss="flag-off")
        _ended_session_with_deficit(world["witness"], session="s-clean", unwitnessed=0, witnessed=4)
        assert self._run(world, capsys) == 0

    def test_a_single_miss_exits_the_incident_code(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_receipts import INCIDENT_EXIT

        _receipt(world["store"], digest=_digest(1), witness_miss="no-entry")
        assert self._run(world, capsys) == INCIDENT_EXIT

    def test_a_single_hook_error_exits_the_incident_code(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_receipts import INCIDENT_EXIT

        _receipt(world["store"], digest=_digest(1), witness_miss="flag-off")
        _hook_errors(world["cache"], "OSError")
        assert self._run(world, capsys) == INCIDENT_EXIT

    def test_a_single_deficit_exits_the_incident_code(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum._cmd_receipts import INCIDENT_EXIT

        _receipt(world["store"], digest=_digest(1), witness_miss="flag-off")
        _ended_session_with_deficit(world["witness"], session="s-short", unwitnessed=2)
        assert self._run(world, capsys) == INCIDENT_EXIT

    def test_the_incident_code_is_distinct_from_the_other_receipts_codes(self) -> None:
        """A nightly wrapper has to tell "provenance needs a human" from
        usage, a seal problem and a missing key."""
        from athenaeum._cmd_receipts import (
            INCIDENT_EXIT,
            KEY_UNAVAILABLE_EXIT,
            VERIFY_PROBLEM_EXIT,
        )

        assert INCIDENT_EXIT not in (0, 1, 2, VERIFY_PROBLEM_EXIT, KEY_UNAVAILABLE_EXIT)


# ---------------------------------------------------------------------------
# AC3 — no digests, no plaintext
# ---------------------------------------------------------------------------


class TestNoPlaintext:
    def test_neither_rendering_contains_a_64_hex_run(self, world: dict[str, Any]) -> None:
        for n, reason in enumerate(EVERY_REASON):
            _receipt(world["store"], digest=_digest(n), witness_miss=reason)
        _receipt(
            world["store"],
            digest=_digest(50),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:2",
        )
        _witness_turn(world["witness"], seq_hint=1)
        _witness_turn(world["witness"], seq_hint=2, sig=True)
        _ended_session_with_deficit(world["witness"], session="s-deficit", unwitnessed=3)
        _hook_errors(world["cache"], "RuntimeError", "OSError")

        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        text = render_text(summary)
        payload = json.dumps(summary.to_dict())

        # Positive control: the fixture really does carry 64-hex digests, so
        # a clean assert below is evidence of filtering, not of empty input.
        assert _HEX64.search(_digest(3))
        assert summary.user_stated_total == 13
        assert not _HEX64.search(text), _HEX64.search(text)
        assert not _HEX64.search(payload), _HEX64.search(payload)

    def test_no_claim_text_field_exists_on_the_summary(self, world: dict[str, Any]) -> None:
        """Structural: the JSON shape has no text-bearing key at all, so a
        future field cannot leak plaintext without failing this test."""
        _receipt(world["store"], digest=_digest(1), witness_miss="no-entry")
        payload = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        ).to_dict()
        keys = set(payload) | {k for i in payload["incidents"] for k in i}
        assert not keys & {"claim", "text", "utterance", "prompt", "digest", "memory_digest"}


# ---------------------------------------------------------------------------
# AC4 — the likely-false-negative flag
# ---------------------------------------------------------------------------


class TestLikelyFalseNegative:
    def test_human_origin_and_cli_entrypoint_is_flagged(self, world: dict[str, Any]) -> None:
        _receipt(
            world["store"],
            digest=_digest(1),
            witness_miss="digest-mismatch",
            witness_ref="pw-0123456789abcdef:7",
            transcript_origin="human",
            transcript_entrypoint="cli",
        )
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        (incident,) = summary.incidents
        assert incident.likely_false_negative is True
        assert incident.reason == "digest-mismatch"
        assert incident.witness_ref == "pw-0123456789abcdef:7"
        assert incident.session == "11111111-2222-3333-4444-555555555555"
        assert "LIKELY-FALSE-NEGATIVE" in render_text(summary)
        assert summary.to_dict()["incidents"][0]["likely_false_negative"] is True

    @pytest.mark.parametrize(
        ("origin", "entrypoint"),
        [
            ("agent", "cli"),
            ("human", "sdk"),
            (None, "cli"),
            ("human", None),
            (None, None),
        ],
    )
    def test_anything_else_is_not_flagged(
        self, world: dict[str, Any], origin: str | None, entrypoint: str | None
    ) -> None:
        """Pinned in the negative direction too: the flag is an AND over two
        fields, and a receipt written before schema v2 carries neither."""
        _receipt(
            world["store"],
            digest=_digest(2),
            witness_miss="digest-mismatch",
            transcript_origin=origin,
            transcript_entrypoint=entrypoint,
        )
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        (incident,) = summary.incidents
        assert incident.likely_false_negative is False
        assert "LIKELY-FALSE-NEGATIVE" not in render_text(summary)

    def test_the_flag_needs_no_source_beyond_the_receipt(self) -> None:
        """Both fields are persisted on the receipt itself (schema v2), so
        the readout reads them from a permitted source with no derivation
        and no third data source."""
        assert "transcript_origin" in ReceiptEntry.__dataclass_fields__
        assert "transcript_entrypoint" in ReceiptEntry.__dataclass_fields__
        probe = ReceiptEntry.from_dict(
            {
                "origin_scope": "raw/auto-memory",
                "memory_digest": _digest(3),
                "channel": "user-stated",
                "transcript_origin": "human",
                "transcript_entrypoint": "cli",
            }
        )
        assert (probe.transcript_origin, probe.transcript_entrypoint) == ("human", "cli")


# ---------------------------------------------------------------------------
# AC5 — the nightly's one WARNING per incident class
# ---------------------------------------------------------------------------


class TestNightly:
    def test_one_warning_per_incident_class_with_its_count(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from athenaeum.librarian import _maybe_run_nightly_witness_readout

        # Five provenance misses, two hook-error classes, one deficit: eight
        # incidents in three classes. One WARNING per CLASS is the AC.
        for n in range(5):
            _receipt(world["store"], digest=_digest(n), witness_miss="no-entry")
        _hook_errors(world["cache"], "OSError", "OSError", "RuntimeError")
        _ended_session_with_deficit(world["witness"], session="s-short", unwitnessed=4)

        monkeypatch.setenv("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", "1")
        ctx = run_roots(_FakeCtx(world["wiki"]))
        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _maybe_run_nightly_witness_readout(ctx)

        warnings = _librarian_warnings(caplog)
        assert len(warnings) == 3, [r.getMessage() for r in warnings]
        messages = sorted(r.getMessage() for r in warnings)
        assert any(f"5 {INCIDENT_PROVENANCE_MISS} incident(s)" in m for m in messages)
        assert any(f"3 {INCIDENT_HOOK_ERROR} incident(s)" in m for m in messages)
        assert any(f"4 {INCIDENT_SESSION_CLOSE_DEFICIT} incident(s)" in m for m in messages)

    def test_a_clean_night_emits_no_warning(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from athenaeum.librarian import _maybe_run_nightly_witness_readout

        _receipt(world["store"], digest=_digest(1), witness_miss="flag-off")
        monkeypatch.setenv("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", "1")
        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _maybe_run_nightly_witness_readout(run_roots(_FakeCtx(world["wiki"])))
        assert _librarian_warnings(caplog) == []

    def test_gated_off_by_default_and_by_dry_run(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from athenaeum.librarian import _maybe_run_nightly_witness_readout

        _receipt(world["store"], digest=_digest(1), witness_miss="no-entry")
        monkeypatch.delenv("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", raising=False)
        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _maybe_run_nightly_witness_readout(run_roots(_FakeCtx(world["wiki"])))
        assert _librarian_records(caplog) == []

        monkeypatch.setenv("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", "1")
        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            _maybe_run_nightly_witness_readout(run_roots(_FakeCtx(world["wiki"], dry_run=True)))
        assert _librarian_records(caplog) == []

    def test_a_failure_is_non_fatal(
        self,
        world: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A readout must never change a run's exit code."""
        from athenaeum import librarian

        def _boom(*args: object, **kwargs: object) -> None:
            raise RuntimeError("readout exploded")

        monkeypatch.setenv("ATHENAEUM_WITNESS_ATTESTATION_ENABLED", "1")
        monkeypatch.setattr(witness_readout, "build_readout", _boom)
        with caplog.at_level(logging.INFO, logger="athenaeum.librarian"):
            librarian._maybe_run_nightly_witness_readout(run_roots(_FakeCtx(world["wiki"])))
        assert any("witness readout failed (non-fatal)" in r.getMessage() for r in caplog.records)

    def test_the_nightly_calls_the_same_summary_the_cli_calls(self) -> None:
        """Not two implementations: both call ``build_readout``."""
        from athenaeum import _cmd_receipts, librarian

        assert "build_readout" in librarian._maybe_run_nightly_witness_readout.__code__.co_names
        assert "build_readout" in _cmd_receipts._cmd_attest_readout.__code__.co_names


class _FakeCtx:
    """The three ``RunContext`` attributes the readout pass reads.

    Deliberately not a real ``RunContext``: the pass takes no lock and
    touches no pipeline state, and a fake makes that structurally visible.
    """

    def __init__(self, wiki_root: Path, *, dry_run: bool = False) -> None:
        self.wiki_root = wiki_root
        self.dry_run = dry_run
        self.config: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# The witness-index half, the hook-error file, and --since
# ---------------------------------------------------------------------------


class TestWitnessSide:
    def test_unsigned_lines_and_anchor_coverage(self, world: dict[str, Any]) -> None:
        from athenaeum.witness_attestation import AttestationIndex

        _witness_turn(world["witness"], seq_hint=1)
        signed = _witness_turn(world["witness"], seq_hint=2, sig=True)
        _witness_turn(world["witness"], seq_hint=3)

        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.witness_lines_total == 3
        assert summary.unsigned_lines == 2
        # Nothing anchored yet.
        assert summary.anchored_lines == 0
        assert summary.anchor_coverage == 0.0
        assert summary.anchored_through == {}

        _append_anchor(world["witness"], ledger_id=signed.ledger_id, seq=signed.seq)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        # The anchor line itself is also a witness line and is itself covered.
        assert summary.anchored_through == {signed.ledger_id: signed.seq}
        assert summary.anchored_lines == signed.seq
        assert summary.anchor_coverage == pytest.approx(signed.seq / summary.witness_lines_total)
        # And the narrow public accessor returns a COPY, not the live map.
        index = AttestationIndex.load(world["witness"])
        got = index.anchored_through()
        got["injected"] = 99
        assert "injected" not in index.anchored_through()

    def test_no_witness_lines_reports_no_coverage_rather_than_zero(
        self, world: dict[str, Any]
    ) -> None:
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.witness_lines_total == 0
        assert summary.anchor_coverage is None
        assert "n/a (no witness lines)" in render_text(summary)
        assert summary.ok is True

    def test_deficit_is_per_session_and_only_for_ended_sessions(
        self, world: dict[str, Any]
    ) -> None:
        _ended_session_with_deficit(world["witness"], session="s-a", unwitnessed=3)
        _ended_session_with_deficit(world["witness"], session="s-b", unwitnessed=0, witnessed=2)
        # s-c has the same unwitnessed shape but NEVER closed -- still in
        # flight, so it is not judged.
        _witness_turn(world["witness"], seq_hint=50, session="s-c", prompt_kind="unknown")

        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.session_close_deficits == {"s-a": 3}
        assert summary.session_close_deficit == 3
        deficits = [
            i for i in summary.incidents if i.incident_class == INCIDENT_SESSION_CLOSE_DEFICIT
        ]
        assert len(deficits) == 1
        assert (deficits[0].session, deficits[0].count) == ("s-a", 3)
        assert deficits[0].reason == "eligible-turns-not-witnessed"

    @pytest.mark.parametrize(
        ("prompt_kind", "channel"),
        [
            ("launch-argument", "interactive"),
            ("subagent", "interactive"),
            ("system", "interactive"),
            ("task-notification", "interactive"),
            ("local-command", "interactive"),
            ("human", "headless"),
            ("human", "bridge"),
            ("human", "unknown"),
        ],
    )
    def test_by_design_non_human_turns_create_no_deficit(
        self, world: dict[str, Any], prompt_kind: str, channel: str
    ) -> None:
        """Review of PR athenaeum#2186, finding 1b. `turns - turns_witnessed`
        counts these, and every one of them occurs on a HEALTHY session --
        a `<system-reminder>`, a finished subagent's `<task-notification>`,
        a subagent prompt, a plain `claude "<prompt>"` TTY launch
        (`launch-argument`), or any non-interactive channel. Firing an
        incident on them would make the incident channel noise, which
        defeats operator ruling 10 as surely as missing a real one.
        """
        _witness_turn(world["witness"], seq_hint=1, session="s-healthy")
        _witness_turn(
            world["witness"],
            seq_hint=2,
            session="s-healthy",
            prompt_kind=prompt_kind,
            channel=channel,
        )
        _witness_session_close(world["witness"], session="s-healthy", turns=2, turns_witnessed=1)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        # The close line's own literal pair DOES show a difference ...
        assert summary.session_close_turns == 2
        assert summary.session_close_turns_witnessed == 1
        # ... and the readout still reports no incident.
        assert summary.session_close_deficits == {}
        assert summary.ok is True

    def test_cumulative_close_snapshots_are_not_summed(self, world: dict[str, Any]) -> None:
        """Review of PR athenaeum#2186, finding 1a. `session_close`
        recomputes `turns`/`turns_witnessed` by re-scanning the WHOLE ledger
        for the session, so each close line is a cumulative snapshot, not an
        increment -- a resumed session has several, and adding them
        double-counts. Latest-wins by `seq`.
        """
        _witness_turn(world["witness"], seq_hint=1, session="s-resumed")
        _witness_session_close(world["witness"], session="s-resumed", turns=1, turns_witnessed=1)
        _witness_turn(world["witness"], seq_hint=2, session="s-resumed")
        _witness_session_close(world["witness"], session="s-resumed", turns=2, turns_witnessed=2)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        # 2, the latest snapshot -- not 3, the sum of both.
        assert summary.session_close_turns == 2
        assert summary.session_close_turns_witnessed == 2
        assert summary.session_close_deficits == {}
        assert summary.ok is True

    def test_session_close_recomputes_cumulatively(
        self, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The premise of the test above, read off the producer rather than
        assumed: ``close_session`` counts from a full ledger scan, so a
        second close carries the cumulative total."""
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(world["witness"]))
        env = {"CLAUDE_CODE_SESSION_ID": "s-cumulative"}
        _witness_turn(world["witness"], seq_hint=1, session="s-cumulative")
        first = athenaeum_witness.close_session(env)
        _witness_turn(world["witness"], seq_hint=2, session="s-cumulative")
        second = athenaeum_witness.close_session(env)
        assert first is not None and second is not None
        assert (first.turns, first.turns_witnessed) == (1, 1)
        assert (second.turns, second.turns_witnessed) == (2, 2)

    def test_eligibility_is_wider_than_witnessability_by_exactly_unknown(self) -> None:
        """The eligible population is `is_witnessable_human` plus the one
        failure shape: an interactive turn the classifier could not
        classify."""
        from athenaeum.witness_readout import NEVER_WITNESSED_KINDS, _is_witness_eligible

        assert "unknown" not in NEVER_WITNESSED_KINDS
        kinds = sorted({"human", "slash-command", "unknown"} | set(NEVER_WITNESSED_KINDS))
        eligible = set()
        witnessable = set()
        for kind in kinds:
            line = _witness_line_probe(kind)
            if _is_witness_eligible(line):
                eligible.add(kind)
            if athenaeum_witness.Ledger.is_witnessable_human(line):
                witnessable.add(kind)
        assert witnessable == {"human", "slash-command"}
        assert eligible - witnessable == {"unknown"}

    def test_hook_errors_bucket_by_class_and_survive_a_torn_line(
        self, world: dict[str, Any]
    ) -> None:
        _hook_errors(world["cache"], "OSError", "OSError", "RuntimeError", torn=True)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.hook_error_counts == {"OSError": 2, "RuntimeError": 1}
        hook = [i for i in summary.incidents if i.incident_class == INCIDENT_HOOK_ERROR]
        assert [(i.reason, i.count) for i in hook] == [("OSError", 2), ("RuntimeError", 1)]

    def test_hook_errors_group_by_class_errno_and_step_with_first_and_last(
        self, world: dict[str, Any]
    ) -> None:
        world["cache"].mkdir(parents=True, exist_ok=True)
        full = {"error": "OSError", "errno": "ENOSPC", "step": "record-turn"}
        lines = [
            {"ts": f"{MONTH}-12T00:00:00+00:00", **full},
            {"ts": f"{MONTH}-10T00:00:00+00:00", **full},
            {"ts": f"{MONTH}-11T00:00:00+00:00", **full, "errno": "EMFILE"},
            {"ts": f"{MONTH}-09T00:00:00+00:00", "error": "OSError"},
            {
                "ts": "/srv/example/ts",
                "error": "OSError",
                "errno": "/srv/example/errno",
                "step": ["/srv/example/step"],
            },
        ]
        (world["cache"] / witness_readout.HOOK_ERROR_FILENAME).write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
        )

        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )

        assert [
            (g.error, g.errno, g.step, g.count, g.first[8:10], g.last[8:10])
            for g in summary.hook_error_groups
        ] == [
            ("OSError", "EMFILE", "record-turn", 1, "11", "11"),
            ("OSError", "ENOSPC", "record-turn", 2, "10", "12"),
            ("OSError", "unknown", "unknown", 2, "09", "09"),
        ]
        # Grouping is detail only: still one incident for the one class.
        assert summary.hook_error_counts == {"OSError": 5}
        assert [(i.reason, i.count) for i in summary.incidents] == [("OSError", 5)]
        assert len(summary.to_dict()["hook_error_groups"]) == 3
        text = witness_readout.render_text(summary)
        assert f"OSError errno=ENOSPC step=record-turn: 2 (first {MONTH}-10T" in text
        assert "/srv/example" not in text + json.dumps(summary.to_dict())

    def test_hook_error_file_absent_is_not_an_incident(self, world: dict[str, Any]) -> None:
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.hook_error_counts == {}
        assert summary.ok is True

    def test_hook_error_cache_dir_defaults_to_the_resolved_cache_dir(
        self, world: dict[str, Any]
    ) -> None:
        """No hardcoded path: with ``cache_dir`` unset the readout resolves
        the same dir ``claude_code_adapter`` writes to."""
        _hook_errors(world["cache"], "OSError")
        summary = build_readout(world["store"], witness_dir=world["witness"])
        assert summary.hook_error_counts == {"OSError": 1}

    def test_since_filters_receipts_witness_lines_and_hook_errors(
        self, world: dict[str, Any]
    ) -> None:
        _receipt(world["store"], digest=_digest(1), witness_miss="no-entry", month="2026-08")
        _receipt(world["store"], digest=_digest(2), witness_miss="no-entry", month=MONTH)
        _hook_errors(world["cache"], "OSError")
        _ended_session_with_deficit(world["witness"], session="s-a", unwitnessed=2)

        every = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert every.user_stated_total == 2
        assert every.session_close_deficit == 2
        assert every.hook_error_counts == {"OSError": 1}

        narrowed = build_readout(
            world["store"],
            witness_dir=world["witness"],
            cache_dir=world["cache"],
            since="2026-10",
        )
        assert narrowed.user_stated_total == 1
        assert narrowed.since == "2026-10"
        assert narrowed.to_dict()["since"] == "2026-10"

        future = build_readout(
            world["store"],
            witness_dir=world["witness"],
            cache_dir=world["cache"],
            since="2026-12",
        )
        assert future.user_stated_total == 0
        assert future.session_close_deficit == 0
        assert future.hook_error_counts == {}
        assert future.ok is True

    @pytest.mark.parametrize("bad", ["2026", "2026-1", "2026-13", "not-a-month", "202X-01"])
    def test_a_malformed_since_is_a_usage_error(self, world: dict[str, Any], bad: str) -> None:
        from athenaeum.cli import main

        with pytest.raises(SystemExit) as excinfo:
            main(
                [
                    "receipts",
                    "attest-readout",
                    "--path",
                    str(world["knowledge"]),
                    "--since",
                    bad,
                ]
            )
        assert excinfo.value.code == 2

    def test_there_is_no_threshold_or_window_knob(self) -> None:
        """Operator ruling 10 removed a tolerated miss rate and a readout
        window from the design; this pins their absence."""
        import inspect

        params = set(inspect.signature(build_readout).parameters)
        assert params == {"store", "witness_dir", "cache_dir", "since", "location"}
        fields = set(witness_readout.ReadoutSummary.__dataclass_fields__)
        assert not {f for f in fields if "threshold" in f or "rate" in f or "window" in f}


class TestSupersededReceipts:
    """Review of PR athenaeum#2186, finding 2.

    The receipt ledger is append-only, so it holds HISTORY:
    ``write_receipt_for_origin`` appends a NEW line whenever a memory's
    channel or utterance digest changes, and ``iter_receipts`` returns every
    line. Counting all of them reports a miss that was LATER RESOLVED as a
    live incident — which contradicts the AC it is meant to satisfy.
    """

    def test_a_resolved_miss_is_not_an_incident(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        from athenaeum.cli import main

        # One memory, two lines: the miss, then the witnessed hit.
        _receipt(world["store"], digest=_digest(1), witness_miss="no-entry", day=9)
        _receipt(
            world["store"],
            digest=_digest(1),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:3",
            day=10,
        )
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.superseded_receipt_lines == 1
        assert summary.user_stated_total == 0
        assert summary.witnessed_total == 1
        assert summary.witnessed_by_tag == {"typed": 1}
        assert summary.miss_counts == {}
        assert summary.incidents == ()
        assert summary.ok is True

        rc = main(["receipts", "attest-readout", "--path", str(world["knowledge"])])
        capsys.readouterr()
        assert rc == 0

    def test_a_still_unresolved_miss_is_an_incident(self, world: dict[str, Any]) -> None:
        """The other direction, so the collapse cannot silently swallow a
        live miss: a witnessed line SUPERSEDED by a later miss still fires."""
        _receipt(
            world["store"],
            digest=_digest(2),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:3",
            day=9,
        )
        _receipt(world["store"], digest=_digest(2), witness_miss="chain-broken", day=11)
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.superseded_receipt_lines == 1
        assert summary.witnessed_total == 0
        assert summary.user_stated_total == 1
        assert summary.miss_counts == {"chain-broken": 1}
        assert [i.reason for i in summary.incidents] == ["chain-broken"]

    def test_the_collapse_agrees_with_lookup_receipt(self, world: dict[str, Any]) -> None:
        """Latest-wins is not re-derived: it is the same selection
        ``transcript_receipts.lookup_receipt`` makes."""
        from athenaeum.transcript_receipts import lookup_receipt

        _receipt(world["store"], digest=_digest(3), witness_miss="no-entry", day=9)
        _receipt(
            world["store"],
            digest=_digest(3),
            channel="witnessed",
            witness_tag="slash-args",
            witness_ref="pw-0123456789abcdef:8",
            day=12,
        )
        current = lookup_receipt(world["store"], "raw/auto-memory", _digest(3))
        assert current is not None and current.channel == "witnessed"

        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.witnessed_by_tag == {current.witness_tag: 1}
        assert summary.ok is True

    def test_two_memories_in_one_session_are_not_collapsed_together(
        self, world: dict[str, Any]
    ) -> None:
        """The collapse key is per MEMORY, not per session — two different
        memories from one session each keep their own incident."""
        _receipt(world["store"], digest=_digest(4), witness_miss="no-entry")
        _receipt(world["store"], digest=_digest(5), witness_miss="sidechain")
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.superseded_receipt_lines == 0
        assert summary.user_stated_total == 2
        assert sorted(i.reason for i in summary.incidents) == ["no-entry", "sidechain"]

    def test_the_same_digest_in_two_sessions_is_two_memories(self, world: dict[str, Any]) -> None:
        """``lookup_receipt`` warns that a receipt minted for one session must
        never speak for another, so the collapse key carries the session —
        strictly finer than ``(origin_scope, memory_digest)``, which can only
        keep MORE incidents."""
        _receipt(world["store"], digest=_digest(6), witness_miss="no-entry", session="s-one")
        _receipt(world["store"], digest=_digest(6), witness_miss="no-entry", session="s-two")
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.superseded_receipt_lines == 0
        assert summary.miss_counts == {"no-entry": 2}
        assert sorted(i.session for i in summary.incidents) == ["s-one", "s-two"]

    def test_the_window_is_applied_before_the_collapse(self, world: dict[str, Any]) -> None:
        """Otherwise the kept line could be one the window excluded."""
        _receipt(world["store"], digest=_digest(7), witness_miss="no-entry", month="2026-08", day=9)
        _receipt(
            world["store"],
            digest=_digest(7),
            channel="witnessed",
            witness_tag="typed",
            witness_ref="pw-0123456789abcdef:9",
            month="2026-10",
            day=9,
        )
        # Whole corpus: the witnessed line wins, nothing to report.
        whole = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert whole.ok is True
        assert whole.witnessed_total == 1

        # Windowed to August: only the miss is in scope, and it IS reported.
        august = build_readout(
            world["store"],
            witness_dir=world["witness"],
            cache_dir=world["cache"],
            since="2026-08",
        )
        assert august.witnessed_total == 1  # both months are >= 2026-08

        windowed = build_readout(
            world["store"],
            witness_dir=world["witness"],
            cache_dir=world["cache"],
            since="2026-10",
        )
        assert windowed.user_stated_total == 0
        assert windowed.witnessed_total == 1
        assert windowed.superseded_receipt_lines == 0
        assert windowed.ok is True


def _append_anchor(ledger_dir: Path, *, ledger_id: str, seq: int) -> None:
    """One ``anchor`` witness line covering ``witness:<ledger_id>:<seq>`` —
    the subject shape the athenaeum-witness ``anchor`` command writes and
    ``AttestationIndex.load`` scans for."""
    witness_helpers.append_line(
        ledger_dir,
        kind="anchor",
        hook_version="athenaeum-witness test",
        ts=f"{MONTH}-09T12:00:00.000Z",
        extra={
            "subject": f"witness:{ledger_id}:{seq}",
            "digest": "sha256:" + _digest(7),
            "op": "anchor",
            "attestation": {
                "source": "local-clock",
                "status": "complete",
                "claimed_time": f"{MONTH}-09T12:00:00.000Z",
                "proof_path": None,
                "detail": {"from": "test"},
            },
        },
    )


# ---------------------------------------------------------------------------
# athenaeum-witness absent (issue athenaeum#3306): the readout command reports
# "not installed" and exits 0 instead of raising.
# ---------------------------------------------------------------------------


def _resolve_run_without_witness() -> Any:
    """The package-hiding subprocess runner from ``test_witness_attestation``."""
    from tests.test_witness_attestation import run_without_witness

    return run_without_witness


class TestWitnessAbsent:
    def test_readout_command_exits_zero_with_not_installed_message(self, tmp_path: Path) -> None:
        _run_without_witness = _resolve_run_without_witness()

        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        result = _run_without_witness(
            f"""
import contextlib, io, json
from athenaeum.cli import main

text_out = io.StringIO()
with contextlib.redirect_stdout(text_out):
    text_rc = main(["receipts", "attest-readout", "--path", {str(knowledge)!r}])
json_out = io.StringIO()
with contextlib.redirect_stdout(json_out):
    json_rc = main(["receipts", "attest-readout", "--path", {str(knowledge)!r}, "--json"])
from athenaeum import witness_readout

try:
    witness_readout.NEVER_WITNESSED_KINDS
    kinds_error = None
except ImportError as exc:
    kinds_error = type(exc).__name__

print(json.dumps({{
    "text_rc": text_rc,
    "text": text_out.getvalue(),
    "json_rc": json_rc,
    "payload": json.loads(json_out.getvalue()),
    "kinds_error": kinds_error,
}}))
""",
            tmp_path,
        )
        assert result["text_rc"] == 0
        assert result["json_rc"] == 0
        assert "athenaeum-witness) is not installed" in result["text"]
        assert result["payload"]["witness_available"] is False
        assert result["payload"]["ok"] is True
        assert result["payload"]["witness_lines_total"] == 0
        # The lazily-computed constant still needs the package; it fails as an
        # ImportError on access, never at module import.
        assert result["kinds_error"] == "ImportError"

    def test_witness_unavailable_receipt_is_not_an_incident_while_package_absent(
        self, world: dict[str, Any]
    ) -> None:
        """A NON-empty ledger: a ``witness-unavailable`` receipt read while
        the package is still missing does not fail the command (AC3)."""
        _run_without_witness = _resolve_run_without_witness()

        _receipt(world["store"], digest=_digest(1), witness_miss="witness-unavailable")
        result = _run_without_witness(
            f"""
import contextlib, io, json
from athenaeum.cli import main

out = io.StringIO()
with contextlib.redirect_stdout(out):
    rc = main(["receipts", "attest-readout", "--path", {str(world["knowledge"])!r}, "--json"])
print(json.dumps({{"rc": rc, "payload": json.loads(out.getvalue())}}))
""",
            world["knowledge"].parent,
        )
        assert result["rc"] == 0
        payload = result["payload"]
        assert payload["user_stated_total"] == 1
        assert payload["miss_counts"] == {"witness-unavailable": 1}
        assert payload["incidents"] == []
        assert payload["witness_available"] is False
        assert payload["ok"] is True

    def test_witness_unavailable_receipt_is_an_incident_once_package_present(
        self, world: dict[str, Any], capsys: pytest.CaptureFixture[str]
    ) -> None:
        """After the install is repaired, receipts written during the outage
        are provenance incidents, so the outage does not disappear."""
        from athenaeum._cmd_receipts import INCIDENT_EXIT
        from athenaeum.cli import main

        _receipt(world["store"], digest=_digest(1), witness_miss="witness-unavailable")
        summary = build_readout(
            world["store"], witness_dir=world["witness"], cache_dir=world["cache"]
        )
        assert summary.witness_available is True
        assert summary.miss_counts == {"witness-unavailable": 1}
        assert [(i.incident_class, i.reason) for i in summary.incidents] == [
            (INCIDENT_PROVENANCE_MISS, "witness-unavailable")
        ]
        assert summary.ok is False
        assert "not installed" not in render_text(summary)
        rc = main(["receipts", "attest-readout", "--path", str(world["knowledge"])])
        capsys.readouterr()
        assert rc == INCIDENT_EXIT

    def test_never_witnessed_kinds_still_importable(self) -> None:
        kinds = witness_readout.NEVER_WITNESSED_KINDS
        assert isinstance(kinds, frozenset)
        assert {"launch-argument", "subagent"} <= kinds
        assert kinds == frozenset(
            kind
            for kind, human in athenaeum_witness.PROMPT_KINDS.items()
            if not human and kind != "unknown"
        )
        with pytest.raises(AttributeError):
            getattr(witness_readout, "no_such_attribute")
