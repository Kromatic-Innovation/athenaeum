# SPDX-License-Identifier: Apache-2.0
"""Tests for athenaeum.witness_attestation (issue athenaeum#2158; signature
verification and anchor source added by issue athenaeum#2333).

Covers the eleven-condition hit rule, the fixed miss vocabulary (one reason
per forgery pin, never more than one), the exactly-one-WARNING logging
contract (including the provenance-incident variant), ``AttestationIndex.
load``'s read-budget/anchor-coverage behaviour, and (athenaeum#2333)
``AttestationIndex.verified_strength``/``anchor_source`` plus the
hit-with-incident ``witness-strength-mismatch`` shape.
``tests/test_transcript_receipts.py`` covers the INTEGRATION through
``write_receipt_for_origin``/``write_receipts_for_files`` (receipt schema,
flag-off byte-identity, the gate regression pin, v1 parse/never-rewrite).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from athenaeum.witness_attestation import (
    MISS_REASONS,
    AttestationIndex,
    AttestationOutcome,
    attest,
)
from promptwitness import canon, ledger
from promptwitness.harness import claude_code
from promptwitness.signing import derive_key_id

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

#: Baseline claim/utterance pair: the claim is a substring of the matched
#: human-authored utterance, exactly how `_matching_human_utterance` finds it.
_CLAIM = "the winning claim"
_UTTERANCE_TEXT = "the user literally said: the winning claim, right here"
_UTTERANCE_DIGEST = hashlib.sha256(canon.normalize(_UTTERANCE_TEXT).encode("utf-8")).hexdigest()


def _append_turn(d: Path, **kwargs: object) -> ledger.WitnessLine:
    defaults: dict[str, object] = {
        "kind": "turn",
        "harness": "claude-code",
        "harness_version": "2.1.308",
        "hook_version": "promptwitness 0.1.0",
        "session": "s1",
        "turn": 1,
        "prompt_id": "p1",
        "prompt_kind": "human",
        "prompt_digest": canon.digest(canon.normalize(_UTTERANCE_TEXT)),
        "raw_digest": canon.digest(_UTTERANCE_TEXT),
        "prompt_chars": len(_UTTERANCE_TEXT),
        "channel": "interactive",
        "resumed": False,
        "signals": {"entrypoint": "cli"},
    }
    defaults.update(kwargs)
    return ledger.append_line(d, **defaults)  # type: ignore[arg-type]


def _good_attest_kwargs(**overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = {
        "prompt_id": "p1",
        "origin_session_id": "s1",
        "claim": _CLAIM,
        "utterance_digest": _UTTERANCE_DIGEST,
        "matched_record_text": _UTTERANCE_TEXT,
        "transcript_origin_kind": "human",
        "transcript_prompt_source": "typed",
        "transcript_is_sidechain": False,
    }
    kwargs.update(overrides)
    return kwargs


@pytest.fixture(autouse=True)
def _no_append_only_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tamper tests below rewrite a partition in place. On macOS the
    ledger marks new partitions ``uappnd``, which makes that rewrite fail
    with PermissionError; skip the flag so the tests run on every host."""
    monkeypatch.setattr(
        ledger, "_apply_append_only_protection", lambda _p: {"protection": "unsupported"}
    )


def _read_partition_lines(path: Path) -> list[bytes]:
    return [ln for ln in path.read_bytes().split(b"\n") if ln.strip()]


def _single_partition(d: Path) -> Path:
    names = ledger.list_partitions(d)
    assert len(names) == 1
    return d / names[0]


@dataclass
class _StubKeyProvider:
    """A ``promptwitness.ledger.KeyProviderLike``-shaped stub (issue
    athenaeum#2333 tests only): a REAL, in-memory-only Ed25519 keypair that
    can CLAIM any strength label — the shipped adapters only ever claim
    ``"software-file"``/``"os-keystore"``/``"none"``, but these tests
    exercise the claimed-vs-registered COMPARISON, not which adapter
    produced the claim, so a stub lets a fixture match the issue's own
    ``os-keystore``/``hardware-presence`` wording exactly. Never writes a
    PEM anywhere — ``public_key()`` uses ``Encoding.Raw``/``PublicFormat.
    Raw``, never ``private_bytes``, so no key material (public or private)
    ever takes PEM shape in this process."""

    signer: Ed25519PrivateKey
    claimed_strength: str

    def key_id(self) -> str:
        return derive_key_id(self.public_key(), "ed25519")

    def algorithm(self) -> str:
        return "ed25519"

    def strength(self) -> str:
        return self.claimed_strength

    def presence_required(self) -> bool:
        return False

    def sign(self, payload: bytes) -> bytes:
        return bytes(self.signer.sign(payload))

    def public_key(self) -> bytes:
        return self.signer.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _stub_provider(claimed_strength: str) -> _StubKeyProvider:
    return _StubKeyProvider(Ed25519PrivateKey.generate(), claimed_strength)


def _registry_config(provider: _StubKeyProvider, *, registered_strength: str) -> dict[str, Any]:
    """A ``librarian.witness.keys`` config dict registering *provider*'s
    public key at *registered_strength* — the exact shape
    ``athenaeum.config.resolve_witness_keys`` reads."""
    return {
        "librarian": {
            "witness": {
                "keys": {
                    provider.key_id(): {
                        "public_key": base64.b64encode(provider.public_key()).decode("ascii"),
                        "strength": registered_strength,
                    }
                }
            }
        }
    }


# ---------------------------------------------------------------------------
# The hit path
# ---------------------------------------------------------------------------


class TestHit:
    def test_human_hit_carries_tag_ref_strength(self, tmp_path: Path) -> None:
        line = _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.miss_reason is None
        assert outcome.witness_tag == "typed"
        assert outcome.witness_ref == f"{line.ledger_id}:{line.seq}"
        assert outcome.witness_strength == "none"  # unsigned fixture
        assert outcome.witness_anchored is False  # no anchor line in this ledger
        assert outcome.transcript_entrypoint == "cli"

    def test_fallback_lookup_by_session_and_digest_when_no_prompt_id(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, prompt_id=None)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs(prompt_id=None))  # type: ignore[arg-type]
        assert outcome.hit

    def test_hit_is_anchored_when_an_anchor_line_covers_its_seq(self, tmp_path: Path) -> None:
        line = _append_turn(tmp_path)
        ledger.append_line(
            tmp_path,
            kind="anchor",
            harness="claude-code",
            harness_version="",
            hook_version="promptwitness 0.1.0",
            extra={
                "subject": f"witness:{line.ledger_id}:{line.seq}",
                "digest": line.line_hash(),
                "op": "anchor",
                "attestation": {"status": "complete", "source": "opentimestamps"},
            },
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_anchored is True


class TestSlashCommandHit:
    """AC2: a slash-command claim inside <command-args> attests with
    `witness_tag: "slash-args"`; a claim only in the expanded skill text
    (outside the args span) does not.

    The witness line is built through the REAL producer
    (`claude_code.record_turn`, which calls `slash_args_segment`
    internally) rather than a hand-built `Segment` -- `slash_args_segment`
    hashes the RAW `<command-args>` span, not a normalized one (see
    `witness_attestation`'s "Known deviation" docstring note), so a
    hand-computed digest would make this test pass for a reason the real
    producer cannot reach. Driving the actual hook-record path is what
    makes this a genuine control: if the producer's digest formula ever
    changes, this test breaks along with it."""

    _ARGS_TEXT = "fix the typo in README"
    _PROMPT = (
        "<command-message>review</command-message>"
        "<command-name>review</command-name>"
        f"<command-args>{_ARGS_TEXT}</command-args>\n"
        "Also remember the project's general typo-reporting policy."
    )

    def _record_via_real_producer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> ledger.WitnessLine:
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path))
        monkeypatch.setattr(claude_code, "_probe_has_tty", lambda pid: True)
        raw = json.dumps({"prompt": self._PROMPT, "session_id": "s1", "prompt_id": "p1"})
        env = {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ATTENDED": "1"}
        return claude_code.record_turn(raw, env)

    def test_claim_inside_command_args_attests_as_slash_args(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        line = self._record_via_real_producer(tmp_path, monkeypatch)
        assert line.prompt_kind == "slash-command"
        assert any(s.kind == "slash-args" for s in line.segments)  # sanity: real producer wrote it
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            prompt_id="p1",
            origin_session_id="s1",
            claim="fix the typo in readme",  # case-insensitive substring of _ARGS_TEXT
            utterance_digest=_UTTERANCE_DIGEST,  # irrelevant on the slash-command path
            matched_record_text=self._PROMPT,
            transcript_origin_kind="human",
            transcript_prompt_source="typed",
            transcript_is_sidechain=False,
        )
        assert outcome.hit
        assert outcome.witness_tag == "slash-args"
        assert outcome.witness_ref == f"{line.ledger_id}:{line.seq}"

    def test_claim_only_in_expanded_skill_text_does_not_attest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_via_real_producer(tmp_path, monkeypatch)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            prompt_id="p1",
            origin_session_id="s1",
            claim="typo-reporting policy",  # only in the boilerplate, not in <command-args>
            utterance_digest=_UTTERANCE_DIGEST,
            matched_record_text=self._PROMPT,
            transcript_origin_kind="human",
            transcript_prompt_source="typed",
            transcript_is_sidechain=False,
        )
        assert not outcome.hit
        assert outcome.miss_reason == "digest-mismatch"

    def test_a_tampered_transcript_args_span_also_misses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Negative control for the digest-equality check itself: the
        witness line is genuine, but the TRANSCRIPT record's `<command-args>`
        text has been altered since -- this must still miss on
        `digest-mismatch`, proving the comparison is not vacuously true."""
        self._record_via_real_producer(tmp_path, monkeypatch)
        index = AttestationIndex.load(tmp_path)
        tampered_prompt = self._PROMPT.replace(self._ARGS_TEXT, "a totally different instruction")
        outcome = attest(
            index,
            prompt_id="p1",
            origin_session_id="s1",
            claim="a totally different instruction",
            utterance_digest=_UTTERANCE_DIGEST,
            matched_record_text=tampered_prompt,
            transcript_origin_kind="human",
            transcript_prompt_source="typed",
            transcript_is_sidechain=False,
        )
        assert not outcome.hit
        assert outcome.miss_reason == "digest-mismatch"


class TestSlashCommandAbsentPromptSource:
    """athenaeum#2769: Claude Code writes no `promptSource` on a slash
    command's record. For a `slash-command` line an absent value attests only
    on an explicit `origin.kind == "human"`; `human` lines are unchanged."""

    _ARGS_TEXT = TestSlashCommandHit._ARGS_TEXT
    _PROMPT = TestSlashCommandHit._PROMPT
    _record_via_real_producer = TestSlashCommandHit._record_via_real_producer

    def _attest(self, tmp_path: Path, **overrides: object) -> Any:
        kwargs: dict[str, object] = {
            "prompt_id": "p1",
            "origin_session_id": "s1",
            "claim": self._ARGS_TEXT,
            "utterance_digest": _UTTERANCE_DIGEST,
            "matched_record_text": self._PROMPT,
            "transcript_origin_kind": "human",
            "transcript_prompt_source": None,
            "transcript_is_sidechain": False,
        }
        kwargs.update(overrides)
        return attest(AttestationIndex.load(tmp_path), **kwargs)  # type: ignore[arg-type]

    def test_absent_prompt_source_with_human_origin_attests(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_via_real_producer(tmp_path, monkeypatch)
        outcome = self._attest(tmp_path)
        assert outcome.hit is True
        assert outcome.witness_tag == "slash-args"
        assert outcome.miss_reason is None

    def test_absent_prompt_source_without_origin_misses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_via_real_producer(tmp_path, monkeypatch)
        outcome = self._attest(tmp_path, transcript_origin_kind=None)
        assert outcome.hit is False
        assert outcome.miss_reason == "transcript-promptsource:absent"

    def test_other_present_value_still_misses_with_human_origin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record_via_real_producer(tmp_path, monkeypatch)
        outcome = self._attest(tmp_path, transcript_prompt_source="sdk")
        assert outcome.hit is False
        assert outcome.miss_reason == "transcript-promptsource:sdk"

    @pytest.mark.parametrize("source", [None, "typed", "sdk"])
    def test_claim_outside_args_span_is_digest_mismatch_whatever_the_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str | None
    ) -> None:
        self._record_via_real_producer(tmp_path, monkeypatch)
        outcome = self._attest(
            tmp_path, claim="typo-reporting policy", transcript_prompt_source=source
        )
        assert outcome.hit is False
        assert outcome.miss_reason == "digest-mismatch"

    def test_slash_line_without_args_segment_is_kind_not_human(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, prompt_kind="slash-command")
        outcome = self._attest(tmp_path)
        assert outcome.hit is False
        assert outcome.miss_reason == "kind-not-human:slash-command"

    def test_human_line_absent_source_still_misses_even_with_human_origin(
        self, tmp_path: Path
    ) -> None:
        _append_turn(tmp_path)
        outcome = attest(
            AttestationIndex.load(tmp_path),
            **_good_attest_kwargs(  # type: ignore[arg-type]
                transcript_prompt_source=None, transcript_origin_kind="human"
            ),
        )
        assert outcome.hit is False
        assert outcome.miss_reason == "transcript-promptsource:absent"

    def test_end_to_end_through_attest_user_stated_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.transcript_receipts import attest_user_stated_records

        self._record_via_real_producer(tmp_path, monkeypatch)
        record: dict[str, Any] = {
            "type": "user",
            "promptId": "p1",
            "origin": {"kind": "human"},
            "message": {"role": "user", "content": self._PROMPT},
        }
        index = AttestationIndex.load(tmp_path)
        outcome, _digest, origin_kind = attest_user_stated_records(
            [record], origin_session_id="s1", claim=self._ARGS_TEXT, index=index
        )
        assert outcome is not None and outcome.hit is True
        assert outcome.witness_tag == "slash-args"
        assert origin_kind == "human"

        # The same record without `origin` is not a human record to intake
        # at all: nothing is attested.
        no_origin = {k: v for k, v in record.items() if k != "origin"}
        outcome2, _d, _o = attest_user_stated_records(
            [no_origin], origin_session_id="s1", claim=self._ARGS_TEXT, index=index
        )
        assert outcome2 is None


# ---------------------------------------------------------------------------
# The eleven original forgery pins — each isolates exactly one failing
# condition. The twelfth miss reason, `witness-strength-mismatch`, is NOT
# a forgery pin in this sense: it is reported alongside a HIT, not instead
# of one (see TestWitnessStrengthVerification below).
# ---------------------------------------------------------------------------


class TestForgeryPins:
    def test_no_witness_line_at_all_is_ledger_absent(self, tmp_path: Path) -> None:
        # The directory is never even created.
        index = AttestationIndex.load(tmp_path / "never-created")
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "ledger-absent"

    def test_ledger_present_but_no_matching_line_is_no_entry(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, prompt_id="someone-elses-prompt", session="other-session")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            **_good_attest_kwargs(prompt_id="p-does-not-exist"),  # type: ignore[arg-type]
        )
        assert not outcome.hit
        assert outcome.miss_reason == "no-entry"

    def test_headless_line_fails_channel_check(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, channel="headless")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "channel-not-interactive:headless"

    def test_bridge_line_fails_channel_check(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, channel="bridge")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "channel-not-interactive:bridge"

    def test_task_notification_kind_fails_human_shape(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, prompt_kind="task-notification")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "kind-not-human:task-notification"

    def test_subagent_kind_fails_human_shape(self, tmp_path: Path) -> None:
        _append_turn(
            tmp_path,
            prompt_kind="subagent",
            signals={"entrypoint": "cli", "agent_id": "a1"},
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "kind-not-human:subagent"

    def test_launch_argument_kind_fails_human_shape(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, prompt_kind="launch-argument")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "kind-not-human:launch-argument"

    def test_digest_mismatch_on_the_human_path(self, tmp_path: Path) -> None:
        _append_turn(
            tmp_path,
            prompt_digest=canon.digest(canon.normalize("something else entirely")),
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "digest-mismatch"

    def test_different_session_fails_session_check(self, tmp_path: Path) -> None:
        _append_turn(tmp_path, session="a-different-session")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "session-mismatch"

    def test_chain_broken_before_the_line(self, tmp_path: Path) -> None:
        _append_turn(
            tmp_path,
            prompt_id="p0",
            turn=0,
            session="s1",
            prompt_digest=canon.digest(canon.normalize("p0 text")),
        )
        target = _append_turn(tmp_path, prompt_id="p1", turn=1)  # our target, seq 2
        _append_turn(
            tmp_path,
            prompt_id="p2",
            turn=2,
            prompt_digest=canon.digest(canon.normalize("p2 text")),
        )

        partition = _single_partition(tmp_path)
        lines = _read_partition_lines(partition)
        obj = json.loads(lines[0])  # seq == 1 (p0) -- breaks seq 2's prev check
        obj["prompt_chars"] = 999999
        lines[0] = canon.canonical_json(obj)
        partition.write_bytes(b"\n".join(lines) + b"\n")

        index = AttestationIndex.load(tmp_path)
        assert not index.chain_ok
        assert index.first_break_seq == target.seq
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "chain-broken"

    def test_transcript_origin_kind_not_human(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            **_good_attest_kwargs(transcript_origin_kind="task-notification"),  # type: ignore[arg-type]
        )
        assert not outcome.hit
        assert outcome.miss_reason == "transcript-origin-not-human"

    def test_transcript_prompt_source_absent(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            **_good_attest_kwargs(transcript_prompt_source=None),  # type: ignore[arg-type]
        )
        assert not outcome.hit
        assert outcome.miss_reason == "transcript-promptsource:absent"

    def test_transcript_prompt_source_sdk(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            **_good_attest_kwargs(transcript_prompt_source="sdk"),  # type: ignore[arg-type]
        )
        assert not outcome.hit
        assert outcome.miss_reason == "transcript-promptsource:sdk"

    def test_is_sidechain_true(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(
            index,
            **_good_attest_kwargs(transcript_is_sidechain=True),  # type: ignore[arg-type]
        )
        assert not outcome.hit
        assert outcome.miss_reason == "sidechain"

    def test_flag_off_short_circuits_with_no_io(self, tmp_path: Path) -> None:
        # No ledger directory exists at all -- if `attest` touched the
        # filesystem on this path it would still return cleanly (the dir
        # simply doesn't exist), so this is really pinning "index=None is
        # the only thing consulted", via MISS_REASONS membership + the
        # logging test below proving zero I/O indirectly (no warning, no
        # ledger-absent reason either).
        outcome = attest(None, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "flag-off"

    def test_every_miss_reason_prefix_is_in_the_declared_vocabulary(self) -> None:
        for reason in (
            "ledger-absent",
            "no-entry",
            "kind-not-human:x",
            "channel-not-interactive:x",
            "digest-mismatch",
            "session-mismatch",
            "chain-broken",
            "transcript-origin-not-human",
            "transcript-promptsource:x",
            "sidechain",
            "flag-off",
            "witness-strength-mismatch:os-keystore",
            "witness-unavailable",
        ):
            prefix = reason.split(":", 1)[0]
            assert prefix in MISS_REASONS


# ---------------------------------------------------------------------------
# Logging: exactly one WARNING per non-flag-off miss, no text/digest, and
# the provenance-incident variant.
# ---------------------------------------------------------------------------


class TestMissLogging:
    def test_miss_logs_exactly_one_warning_with_reason_and_ref(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _append_turn(tmp_path, session="a-different-session")
        index = AttestationIndex.load(tmp_path)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.miss_reason == "session-mismatch"
        records = [r for r in caplog.records if r.name == "athenaeum.witness_attestation"]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "session-mismatch" in message
        assert "s1" in message  # the session, not the claim or any digest
        assert _CLAIM not in message
        assert _UTTERANCE_DIGEST not in message
        assert "sha256" not in message

    def test_flag_off_logs_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            attest(None, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert caplog.records == []

    def test_provenance_incident_variant_still_logs_exactly_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Looks human-and-interactive (origin.kind human, witness signals
        # entrypoint "cli") yet still misses on an unrelated condition --
        # the strongest "something is wrong" signal, logged distinctly.
        _append_turn(tmp_path, prompt_digest=canon.digest(canon.normalize("tampered")))
        index = AttestationIndex.load(tmp_path)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.miss_reason == "digest-mismatch"
        records = [r for r in caplog.records if r.name == "athenaeum.witness_attestation"]
        assert len(records) == 1
        assert "PROVENANCE INCIDENT" in records[0].getMessage()

    def test_hit_logs_nothing(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert caplog.records == []


# ---------------------------------------------------------------------------
# AttestationIndex.load — read budget / anchor coverage
# ---------------------------------------------------------------------------


class TestAttestationIndexLoad:
    def test_ledger_present_false_for_a_directory_with_no_partitions(self, tmp_path: Path) -> None:
        witness_dir = tmp_path / "empty"
        witness_dir.mkdir()
        index = AttestationIndex.load(witness_dir)
        assert index.ledger_present is False

    def test_read_count_is_bounded_by_partitions_not_by_lookups(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """issue athenaeum#2158 read-budget AC: loading the index touches each
        existing partition a small, FIXED number of times (indexing, chain
        verification, anchor scan) regardless of how many memories a run
        later looks up against it -- never once per lookup."""
        for i in range(12):
            _append_turn(tmp_path, prompt_id=f"p{i}", turn=i, session="s1")

        opens = {"count": 0}
        real_read_bytes = Path.read_bytes

        def counting_read_bytes(self: Path) -> bytes:
            if self.is_relative_to(tmp_path) and self.suffix == ".jsonl":
                opens["count"] += 1
            return real_read_bytes(self)

        monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
        index = AttestationIndex.load(tmp_path)
        loads_opens = opens["count"]
        assert loads_opens > 0
        # One partition exists; loads_opens is the fixed per-partition cost
        # of `load()` itself (indexing + chain-verify + anchor-scan passes).
        opens["count"] = 0
        for i in range(12):
            index.lookup(f"p{i}", "s1", "sha256:unused")
        assert opens["count"] == 0, "a lookup must never re-read the ledger from disk"


class TestChainOkField:
    def test_chain_ok_true_for_a_clean_ledger(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        assert index.chain_ok is True
        assert index.first_break_seq is None


# ---------------------------------------------------------------------------
# chain_intact_through boundary (PR athenaeum#2177 review finding)
# ---------------------------------------------------------------------------


def _four_turn_ledger(d: Path) -> list[ledger.WitnessLine]:
    """Turns p0..p3 (seq 1..4); only p1 carries the attested digest."""
    out = []
    for i in range(4):
        digest = (
            canon.digest(canon.normalize(_UTTERANCE_TEXT))
            if i == 1
            else canon.digest(canon.normalize(f"p{i} text"))
        )
        out.append(_append_turn(d, prompt_id=f"p{i}", turn=i, prompt_digest=digest))
    return out


def _rewrite(d: Path, edit) -> None:
    """Apply *edit* to the partition's list of raw line objects in place."""
    partition = _single_partition(d)
    objs = [json.loads(ln) for ln in _read_partition_lines(partition)]
    edit(objs)
    partition.write_bytes(b"".join(canon.canonical_json(o) + b"\n" for o in objs))


def _edit_content(position: int):
    def edit(objs: list[dict]) -> None:
        objs[position]["prompt_chars"] = 999999

    return edit


class TestChainIntactThroughBoundary:
    """A content edit to line N surfaces as a break at N+1. Before the fix
    ``seq < first_break_seq`` passed N itself, so the edited line attested."""

    def test_edited_first_line_is_not_intact(self, tmp_path: Path) -> None:
        lines = _four_turn_ledger(tmp_path)
        _rewrite(tmp_path, _edit_content(0))
        index = AttestationIndex.load(tmp_path)
        assert index.first_break_seq == lines[1].seq
        assert index.chain_intact_through(lines[0].seq) is False
        assert index.chain_intact_through(lines[1].seq) is False

    def test_genesis_prev_edit_leaves_nothing_intact(self, tmp_path: Path) -> None:
        lines = _four_turn_ledger(tmp_path)

        def edit(objs: list[dict]) -> None:
            objs[0]["prev"] = "sha256:" + "f" * 64

        _rewrite(tmp_path, edit)
        index = AttestationIndex.load(tmp_path)
        assert index.first_break_seq == lines[0].seq
        assert index.first_break_prev_seq is None
        assert not any(index.chain_intact_through(line.seq) for line in lines)

    def test_edited_middle_line_and_its_boundary(self, tmp_path: Path) -> None:
        lines = _four_turn_ledger(tmp_path)
        _rewrite(tmp_path, _edit_content(2))
        index = AttestationIndex.load(tmp_path)
        assert index.first_break_seq == lines[3].seq
        assert index.chain_intact_through(lines[1].seq) is True  # N-1: positive control
        assert index.chain_intact_through(lines[2].seq) is False  # N, the edited line
        assert index.chain_intact_through(lines[3].seq) is False  # N+1, the break

    def test_edited_last_turn_with_a_successor_is_not_intact(self, tmp_path: Path) -> None:
        """The last TURN line, followed by another line (as a SessionEnd
        anchor line follows it once athenaeum#2156 lands)."""
        lines = _four_turn_ledger(tmp_path)
        ledger.append_line(
            tmp_path,
            kind="anchor",
            harness="claude-code",
            harness_version="",
            hook_version="test",
            extra={"subject": f"witness:{lines[3].ledger_id}:{lines[3].seq}"},
        )
        _rewrite(tmp_path, _edit_content(3))
        index = AttestationIndex.load(tmp_path)
        assert index.chain_intact_through(lines[3].seq) is False

    def test_edited_true_tail_is_undetectable_by_the_chain_alone(self, tmp_path: Path) -> None:
        """Documented limit, pinned so it cannot change silently: the
        ledger's very last line has no successor, so an edit to it does
        not break the chain. Anchoring is what covers the tail."""
        lines = _four_turn_ledger(tmp_path)
        _rewrite(tmp_path, _edit_content(3))
        index = AttestationIndex.load(tmp_path)
        assert index.chain_ok is True
        assert index.chain_intact_through(lines[3].seq) is True

    def test_deleted_line_marks_its_predecessor_broken(self, tmp_path: Path) -> None:
        """Deleting line N+1 surfaces at N+2. A ``seq + 1 < first_break``
        rule would pass N here; the on-disk predecessor rule does not."""
        lines = _four_turn_ledger(tmp_path)
        _rewrite(tmp_path, lambda objs: objs.pop(2))
        index = AttestationIndex.load(tmp_path)
        assert index.first_break_seq == lines[3].seq
        assert index.first_break_prev_seq == lines[1].seq
        assert index.chain_intact_through(lines[0].seq) is True
        assert index.chain_intact_through(lines[1].seq) is False

    def test_unbroken_ledger_is_intact_everywhere(self, tmp_path: Path) -> None:
        lines = _four_turn_ledger(tmp_path)
        index = AttestationIndex.load(tmp_path)
        assert all(index.chain_intact_through(line.seq) for line in lines)

    def test_attest_misses_when_the_attested_line_itself_was_edited(self, tmp_path: Path) -> None:
        """End to end: edit a non-digest field of the attested line (p1),
        which has a successor. The digest still matches, so before the fix
        this was a hit."""
        _four_turn_ledger(tmp_path)
        clean = attest(AttestationIndex.load(tmp_path), **_good_attest_kwargs())  # type: ignore[arg-type]
        assert clean.hit

        _rewrite(tmp_path, _edit_content(1))
        outcome = attest(AttestationIndex.load(tmp_path), **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "chain-broken"


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5) — signature-strength verification
# ---------------------------------------------------------------------------


class TestWitnessStrengthVerification:
    def test_unsigned_line_verifies_as_none_with_no_incident(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The common case today (no key provider at all): claimed
        strength is already ``"none"``, so no registry lookup happens and
        no incident is logged."""
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength == "none"
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason is None
        assert caplog.records == []

    def test_out_of_vocabulary_claimed_strength_is_unverifiable(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Defensive branch: a claimed strength that is not even in
        :data:`~athenaeum.config.WITNESS_KEY_STRENGTHS` (corrupt/foreign
        ledger data) is treated as unverifiable, same as "no key" -- never
        an ``IndexError``/``ValueError`` from the strength-ordering
        lookup."""
        provider = _stub_provider("quantum-teleportation")  # not a real tier
        _append_turn(tmp_path, key_provider=provider)
        config = _registry_config(provider, registered_strength="os-keystore")
        index = AttestationIndex.load(tmp_path, config=config)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason == "witness-strength-mismatch:quantum-teleportation"

    def test_claimed_nonnone_strength_with_no_signature_is_unverifiable(
        self, tmp_path: Path
    ) -> None:
        """Defensive branch: a line whose ``key.strength`` claims something
        other than ``"none"`` but carries no ``sig`` at all (malformed/
        tampered raw ledger data -- the real writer never produces this
        combination, per :class:`~promptwitness.ledger.KeyInfo`'s own
        docstring) is still treated as unverifiable rather than raising."""
        provider = _stub_provider("os-keystore")
        _append_turn(tmp_path, key_provider=provider)
        partition = _single_partition(tmp_path)
        lines = _read_partition_lines(partition)
        obj = json.loads(lines[0])
        del obj["sig"]  # strength still claims "os-keystore"
        lines[0] = canon.canonical_json(obj)
        partition.write_bytes(b"\n".join(lines) + b"\n")

        config = _registry_config(provider, registered_strength="os-keystore")
        index = AttestationIndex.load(tmp_path, config=config)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason == "witness-strength-mismatch:os-keystore"

    def test_unregistered_key_downgrades_to_none_with_incident(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC: a line claiming ``os-keystore`` strength, signed by a key
        no operator ever registered, yields verified strength ``"none"``
        and an incident -- while the attestation itself is STILL a hit
        (provenance is unaffected)."""
        provider = _stub_provider("os-keystore")
        _append_turn(tmp_path, key_provider=provider)
        index = AttestationIndex.load(tmp_path)  # no config => empty registry
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength == "os-keystore"  # self-asserted field: unchanged
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason == "witness-strength-mismatch:os-keystore"
        records = [r for r in caplog.records if r.name == "athenaeum.witness_attestation"]
        assert len(records) == 1
        assert "witness-strength-mismatch:os-keystore" in records[0].getMessage()

    def test_registered_key_at_or_above_claimed_strength_keeps_the_claim(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC: a line whose signature verifies under a registered key
        whose registered strength is AT LEAST the claimed strength keeps
        its strength -- no incident."""
        provider = _stub_provider("os-keystore")
        _append_turn(tmp_path, key_provider=provider)
        config = _registry_config(provider, registered_strength="os-keystore")
        index = AttestationIndex.load(tmp_path, config=config)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "os-keystore"
        assert outcome.miss_reason is None
        assert caplog.records == []

    def test_registered_key_strictly_above_claimed_strength_keeps_the_claim(
        self, tmp_path: Path
    ) -> None:
        """"At least" means a registered key can be STRONGER than what a
        line claims, too -- still no mismatch."""
        provider = _stub_provider("software-file")
        _append_turn(tmp_path, key_provider=provider)
        config = _registry_config(provider, registered_strength="hardware-presence")
        index = AttestationIndex.load(tmp_path, config=config)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "software-file"
        assert outcome.miss_reason is None

    def test_claimed_strength_above_registered_downgrades_with_incident(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC: a claimed strength ABOVE the registered strength yields
        ``"none"`` and an incident, even though the key IS registered and
        the signature itself verifies fine."""
        provider = _stub_provider("hardware-presence")
        _append_turn(tmp_path, key_provider=provider)
        config = _registry_config(provider, registered_strength="os-keystore")
        index = AttestationIndex.load(tmp_path, config=config)
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason == "witness-strength-mismatch:hardware-presence"
        records = [r for r in caplog.records if r.name == "athenaeum.witness_attestation"]
        assert len(records) == 1

    def test_invalid_signature_under_a_registered_key_downgrades_with_incident(
        self, tmp_path: Path
    ) -> None:
        """A registered key whose signature does NOT verify (tampered
        ``sig``) is treated exactly like an unregistered key -- never as a
        chain break (the hash chain itself is untouched)."""
        provider = _stub_provider("os-keystore")
        _append_turn(tmp_path, key_provider=provider)
        partition = _single_partition(tmp_path)
        lines = _read_partition_lines(partition)
        obj = json.loads(lines[0])
        # Flip the signature to another validly-base64 value -- the chain
        # hash is computed over the signed payload, not `sig` itself, so
        # this does not break the chain.
        obj["sig"] = base64.b64encode(b"\x00" * 64).decode("ascii")
        lines[0] = canon.canonical_json(obj)
        partition.write_bytes(b"\n".join(lines) + b"\n")

        config = _registry_config(provider, registered_strength="os-keystore")
        index = AttestationIndex.load(tmp_path, config=config)
        assert index.chain_ok is True
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.hit
        assert outcome.witness_strength_verified == "none"
        assert outcome.miss_reason == "witness-strength-mismatch:os-keystore"


# ---------------------------------------------------------------------------
# Issue athenaeum#2333 (TG5) — anchor source
# ---------------------------------------------------------------------------


def _anchor(tmp_path: Path, line: ledger.WitnessLine, *, source: str, status: str) -> None:
    ledger.append_line(
        tmp_path,
        kind="anchor",
        harness="claude-code",
        harness_version="",
        hook_version="promptwitness 0.1.0",
        extra={
            "subject": f"witness:{line.ledger_id}:{line.seq}",
            "digest": line.line_hash(),
            "op": "anchor",
            "attestation": {
                "source": source,
                "status": status,
                "claimed_time": "2026-01-01T00:00:00Z",
                "proof_path": None,
                "detail": {},
            },
        },
    )


class TestWitnessAnchorSource:
    def test_not_anchored_at_all_is_none(self, tmp_path: Path) -> None:
        _append_turn(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchored is False
        assert outcome.witness_anchor_source is None

    def test_local_clock_only_anchor_is_local_clock_and_not_anchored_for_consumers(
        self, tmp_path: Path
    ) -> None:
        """AC: a local-clock-only anchor yields ``witness_anchor_source ==
        "local-clock"``, which consumers must treat as NOT anchored (the
        boolean ``witness_anchored`` stays ``True`` for compatibility; the
        NEW field is what tells a consumer not to trust it)."""
        line = _append_turn(tmp_path)
        _anchor(tmp_path, line, source="local-clock", status="complete")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchored is True
        assert outcome.witness_anchor_source == "local-clock"

    def test_non_local_clock_source_is_preferred_over_local_clock(self, tmp_path: Path) -> None:
        line = _append_turn(tmp_path)
        _anchor(tmp_path, line, source="local-clock", status="complete")
        _anchor(tmp_path, line, source="opentimestamps", status="complete")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchor_source == "opentimestamps"

    def test_pending_non_local_clock_still_beats_complete_local_clock(
        self, tmp_path: Path
    ) -> None:
        """A non-``local-clock`` source, even PENDING, is still preferred
        over ``local-clock`` -- ``local-clock`` is the weakest source
        regardless of the other source's completion status."""
        line = _append_turn(tmp_path)
        _anchor(tmp_path, line, source="local-clock", status="complete")
        _anchor(tmp_path, line, source="opentimestamps", status="pending")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchor_source == "opentimestamps"

    def test_complete_source_preferred_over_pending_among_non_local_clock(
        self, tmp_path: Path
    ) -> None:
        line = _append_turn(tmp_path)
        _anchor(tmp_path, line, source="local-clock", status="complete")
        _anchor(tmp_path, line, source="rfc3161:tsa.example", status="pending")
        _anchor(tmp_path, line, source="opentimestamps", status="complete")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchor_source == "opentimestamps"

    def test_a_later_anchor_pass_still_covers_an_earlier_line(self, tmp_path: Path) -> None:
        """The anchor subject names the LATEST line at anchor time; an
        earlier line (seq 1) is still covered by a later pass (anchoring
        seq 2) -- the same coverage rule :meth:`is_anchored` already uses,
        now shared by `anchor_source`."""
        line1 = _append_turn(tmp_path, prompt_id="p1", turn=0)
        line2 = _append_turn(tmp_path, prompt_id="p2", turn=1)
        _anchor(tmp_path, line2, source="opentimestamps", status="complete")
        index = AttestationIndex.load(tmp_path)
        assert index.is_anchored(line1.ledger_id, line1.seq)
        assert index.anchor_source(line1.ledger_id, line1.seq) == "opentimestamps"

    def test_verify_source_in_detail_overrides_source_where_available(
        self, tmp_path: Path
    ) -> None:
        """The issue's "and the verify_source where available" hedge: a
        FUTURE writer that persists ``detail.verify_source`` wins over the
        plain ``source`` label -- never shipped today, but defensively
        honoured."""
        line = _append_turn(tmp_path)
        ledger.append_line(
            tmp_path,
            kind="anchor",
            harness="claude-code",
            harness_version="",
            hook_version="promptwitness 0.1.0",
            extra={
                "subject": f"witness:{line.ledger_id}:{line.seq}",
                "digest": line.line_hash(),
                "op": "anchor",
                "attestation": {
                    "source": "opentimestamps",
                    "status": "complete",
                    "claimed_time": "2026-01-01T00:00:00Z",
                    "proof_path": None,
                    "detail": {"verify_source": "block-explorer:example.com"},
                },
            },
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchor_source == "block-explorer:example.com"

    def test_malformed_anchor_line_falls_back_to_local_clock(self, tmp_path: Path) -> None:
        line = _append_turn(tmp_path)
        ledger.append_line(
            tmp_path,
            kind="anchor",
            harness="claude-code",
            harness_version="",
            hook_version="promptwitness 0.1.0",
            extra={"subject": f"witness:{line.ledger_id}:{line.seq}"},  # no "attestation" at all
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome.witness_anchored is True
        assert outcome.witness_anchor_source == "local-clock"


# ---------------------------------------------------------------------------
# athenaeum#2759: a prompt_id shared by queued prompts resolves by digest
# ---------------------------------------------------------------------------

_FIRST_TEXT = "summarise the release notes"
_SECOND_TEXT = "also list the open questions"


def _pair_ledger(d: Path, *, session: str = "s-demo") -> None:
    for turn, text in enumerate((_FIRST_TEXT, _SECOND_TEXT)):
        _append_turn(
            d,
            session=session,
            turn=turn,
            prompt_id="p-100",
            prompt_digest=canon.digest(canon.normalize(text)),
            raw_digest=canon.digest(text),
            prompt_chars=len(text),
        )


def _pair_kwargs(text: str, *, prompt_id: str | None = "p-100") -> dict[str, object]:
    return _good_attest_kwargs(
        prompt_id=prompt_id,
        origin_session_id="s-demo",
        claim=text,
        utterance_digest=hashlib.sha256(canon.normalize(text).encode("utf-8")).hexdigest(),
        matched_record_text=text,
    )


class TestSharedPromptId:
    @pytest.mark.parametrize("queued_record_id", ["p-100", "p-101"])
    def test_both_prompts_of_a_shared_id_attest(
        self, tmp_path: Path, queued_record_id: str
    ) -> None:
        _pair_ledger(tmp_path)
        index = AttestationIndex.load(tmp_path)
        first = attest(index, **_pair_kwargs(_FIRST_TEXT))  # type: ignore[arg-type]
        second = attest(index, **_pair_kwargs(_SECOND_TEXT, prompt_id=queued_record_id))  # type: ignore[arg-type]
        assert first.hit, first.miss_reason
        assert second.hit, second.miss_reason

    def test_text_matching_neither_line_is_digest_mismatch(self, tmp_path: Path) -> None:
        _pair_ledger(tmp_path)
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_pair_kwargs("something nobody typed"))  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "digest-mismatch"

    def test_single_line_with_edited_record_is_digest_mismatch(self, tmp_path: Path) -> None:
        _append_turn(
            tmp_path,
            session="s-demo",
            prompt_id="p-100",
            prompt_digest=canon.digest(canon.normalize(_FIRST_TEXT)),
        )
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_pair_kwargs("summarise the release notes, edited"))  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "digest-mismatch"

    def test_other_session_line_sharing_id_and_digest_does_not_attest(self, tmp_path: Path) -> None:
        _pair_ledger(tmp_path, session="s-other")
        index = AttestationIndex.load(tmp_path)
        outcome = attest(index, **_pair_kwargs(_FIRST_TEXT))  # type: ignore[arg-type]
        assert not outcome.hit
        assert outcome.miss_reason == "session-mismatch"

    def test_lookup_delegates_to_the_one_resolver(self, tmp_path: Path) -> None:
        _pair_ledger(tmp_path)
        index = AttestationIndex.load(tmp_path)
        calls: list[tuple[object, ...]] = []

        class _Spy:
            def resolve(self, *args: object) -> str:
                calls.append(args)
                return "sentinel"

        index._ledger_index = _Spy()  # type: ignore[assignment]
        assert index.lookup("p-100", "s-demo", "d") == "sentinel"
        assert calls == [("p-100", "s-demo", "d")]


class TestWitnessPaste:
    """athenaeum#2770: a detected paste is marked on the outcome as metadata
    only. The line is built through the REAL producer so the segments are
    exactly what the hook records."""

    _PASTED = "the vendor reply: we cannot ship before March"
    _WRAPPED = f"here is it: <pasted_content id=1>{_PASTED}</pasted_content> draft an answer"
    _SHORT_PASTE = "we cannot ship before March"  # no wrapper: below claude's threshold

    def _record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prompt: str
    ) -> ledger.WitnessLine:
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path))
        monkeypatch.setattr(claude_code, "_probe_has_tty", lambda pid: True)
        raw = json.dumps({"prompt": prompt, "session_id": "s1", "prompt_id": "p1"})
        env = {"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_CODE_SESSION_ATTENDED": "1"}
        return claude_code.record_turn(raw, env)

    def _attest(self, tmp_path: Path, prompt: str, claim: str):  # type: ignore[no-untyped-def]
        digest = hashlib.sha256(canon.normalize(prompt).encode("utf-8")).hexdigest()
        return attest(
            AttestationIndex.load(tmp_path),
            prompt_id="p1",
            origin_session_id="s1",
            claim=claim,
            utterance_digest=digest,
            matched_record_text=prompt,
            transcript_origin_kind="human",
            transcript_prompt_source="typed",
            transcript_is_sidechain=False,
        )

    def test_typed_pasted_typed_hit_is_marked_detected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        line = self._record(tmp_path, monkeypatch, self._WRAPPED)
        assert [s.kind for s in line.segments] == ["typed", "pasted", "typed"]
        outcome = self._attest(tmp_path, self._WRAPPED, "draft an answer")
        assert outcome.hit is True
        assert outcome.witness_paste == "detected"

    def test_marked_hit_is_still_human_typed_tag_and_no_miss_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ruling: a paste counts as human. A claim lying entirely
        inside the pasted span attests too."""
        self._record(tmp_path, monkeypatch, self._WRAPPED)
        for claim in ("draft an answer", "we cannot ship before March"):
            outcome = self._attest(tmp_path, self._WRAPPED, claim)
            assert outcome.hit is True
            assert outcome.witness_tag == "typed"
            assert outcome.miss_reason is None
            assert outcome.witness_paste == "detected"

    def test_single_typed_segment_hit_has_no_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prompt = "just a plain typed sentence"
        line = self._record(tmp_path, monkeypatch, prompt)
        assert [s.kind for s in line.segments] == ["typed"]
        outcome = self._attest(tmp_path, prompt, "plain typed")
        assert outcome.hit is True
        assert outcome.witness_paste is None

    def test_short_unwrapped_paste_is_recorded_as_typed_documented_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The DOCUMENTED LIMIT, not a guarantee of typing: a paste below
        claude's wrapper threshold reaches the hook as plain text, so the
        line has one ``typed`` segment and no marker."""
        prompt = f"quoting the vendor: {self._SHORT_PASTE}"
        line = self._record(tmp_path, monkeypatch, prompt)
        assert [s.kind for s in line.segments] == ["typed"]
        outcome = self._attest(tmp_path, prompt, self._SHORT_PASTE)
        assert outcome.hit is True
        assert outcome.witness_paste is None

    def test_slash_command_hit_has_no_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prompt = (
            "<command-message>review</command-message><command-name>review</command-name>"
            "<command-args>fix the typo</command-args>\nboilerplate"
        )
        line = self._record(tmp_path, monkeypatch, prompt)
        assert line.prompt_kind == "slash-command"
        outcome = self._attest(tmp_path, prompt, "fix the typo")
        assert outcome.hit is True
        assert outcome.witness_paste is None

    def test_every_miss_has_no_marker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._record(tmp_path, monkeypatch, self._WRAPPED)
        digest = hashlib.sha256(canon.normalize(self._WRAPPED).encode("utf-8")).hexdigest()
        base: dict[str, Any] = {
            "prompt_id": "p1",
            "origin_session_id": "s1",
            "claim": "draft an answer",
            "utterance_digest": digest,
            "matched_record_text": self._WRAPPED,
            "transcript_origin_kind": "human",
            "transcript_prompt_source": "typed",
            "transcript_is_sidechain": False,
        }
        index = AttestationIndex.load(tmp_path)
        for override in (
            {"origin_session_id": "other"},  # session-mismatch
            {"utterance_digest": "0" * 64},  # digest-mismatch
            {"transcript_is_sidechain": True},  # sidechain
            {"transcript_prompt_source": "pasted"},  # transcript-promptsource
            {"prompt_id": "nope", "origin_session_id": "other"},  # no-entry
        ):
            outcome = attest(index, **{**base, **override})
            assert outcome.hit is False
            assert outcome.witness_paste is None

    def test_ledger_with_a_pasted_segment_attests_marked_without_modification(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ledger written before the field existed (the line format is
        unchanged) yields the marker when attested now; no line is touched
        and the chain still verifies."""
        self._record(tmp_path, monkeypatch, self._WRAPPED)
        part = _single_partition(tmp_path)
        before = part.read_bytes()
        outcome = self._attest(tmp_path, self._WRAPPED, "draft an answer")
        assert outcome.witness_paste == "detected"
        assert part.read_bytes() == before
        assert ledger.verify_chain(tmp_path).first_break_seq is None

    def test_no_miss_reason_was_added_for_paste(self) -> None:
        assert not [r for r in MISS_REASONS if "paste" in r]


# ---------------------------------------------------------------------------
# promptwitness absent (issue athenaeum#3306): core modules load, nothing is
# ever witnessed, one warning per process.
# ---------------------------------------------------------------------------

#: Prepended to every absence script: a meta-path finder that refuses every
#: ``promptwitness`` import. Run in a fresh interpreter, so no module is
#: already cached and every module-scope import really re-executes.
ATHENAEUM_WITNESS_BLOCKER = """
import importlib.abc, sys

class _Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "promptwitness" or name.startswith("promptwitness."):
            raise ImportError("promptwitness hidden by test: " + name)
        return None

sys.meta_path.insert(0, _Block())
"""


def run_without_promptwitness(script: str, tmp_path: Path) -> dict[str, Any]:
    """Run *script* in a fresh interpreter with ``promptwitness`` hidden and
    return the JSON object it prints as its last stdout line. ``src/`` of
    THIS checkout is put first on the path so the code under test is what
    is imported, never an installed copy."""
    import os
    import subprocess
    import sys

    src = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(src), env.get("PYTHONPATH", "")])
    env["ATHENAEUM_WITNESS_DIR"] = str(tmp_path / "witness")
    env["ATHENAEUM_CACHE_DIR"] = str(tmp_path / "cache")
    proc = subprocess.run(
        [sys.executable, "-c", ATHENAEUM_WITNESS_BLOCKER + script],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result: dict[str, Any] = json.loads(proc.stdout.strip().splitlines()[-1])
    return result


class TestPromptwitnessAbsent:
    def test_core_modules_import_and_no_claim_is_witnessed(self, tmp_path: Path) -> None:
        result = run_without_promptwitness(
            """
import json, logging

records = []

class _Capture(logging.Handler):
    def emit(self, record):
        records.append(record)

logging.getLogger("athenaeum.witness_attestation").addHandler(_Capture())

import athenaeum.corrections
import athenaeum.transcript_receipts
from athenaeum.witness_attestation import (
    AttestationIndex, attest, promptwitness_available, resolve_default_witness_dir,
)

outcomes = []
for _ in range(2):
    index = AttestationIndex.load(resolve_default_witness_dir(), config=None)
    for _ in range(3):
        outcomes.append(attest(
            index,
            prompt_id="p1",
            origin_session_id="s1",
            claim="the winning claim",
            utterance_digest="0" * 64,
            matched_record_text="the winning claim",
            transcript_origin_kind="human",
            transcript_prompt_source="typed",
            transcript_is_sidechain=False,
        ))

print(json.dumps({
    "promptwitness_loaded": any(
        m == "promptwitness" or m.startswith("promptwitness.") for m in sys.modules
    ),
    "available": promptwitness_available(),
    "index_available": index.available,
    "ledger_present": index.ledger_present,
    "chain_ok": index.chain_ok,
    "chain_intact_0": index.chain_intact_through(0),
    "lookup": index.lookup("p1", "s1", "sha256:" + "0" * 64) is None,
    "hits": [o.hit for o in outcomes],
    "reasons": sorted({o.miss_reason for o in outcomes}),
    "tags": sorted({str(o.witness_tag) for o in outcomes}),
    "warnings": [r.getMessage() for r in records if r.levelno == logging.WARNING],
}))
""",
            tmp_path,
        )
        assert result["promptwitness_loaded"] is False
        assert result["available"] is False
        assert result["index_available"] is False
        assert result["ledger_present"] is False
        assert result["chain_ok"] is False
        assert result["chain_intact_0"] is False
        assert result["lookup"] is True
        assert result["hits"] == [False] * 6
        assert result["reasons"] == ["witness-unavailable"]
        assert result["tags"] == ["None"]
        # One warning per process: two loads + six attests + one extra probe.
        assert len(result["warnings"]) == 1
        assert "promptwitness is not installed" in result["warnings"][0]

    def test_flag_on_receipt_run_and_corrections_never_witness(self, tmp_path: Path) -> None:
        """The real callers, not just ``attest()``: a flag-on ``ReceiptRun``
        attests through ``attest_user_stated_records`` and misses, and the
        corrections decision-time path computes ``chain_intact=False``."""
        src = Path(__file__).resolve().parents[1] / "src"
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        result = run_without_promptwitness(
            f"""
import json
import athenaeum
from athenaeum import corrections, trust_graph
from athenaeum.transcript_receipts import ReceiptRun, attest_user_stated_records

run = ReceiptRun({str(wiki)!r}, config={{"librarian": {{"witness_attestation_enabled": True}}}})
record = {{
    "type": "user",
    "promptId": "p1",
    "origin": {{"kind": "human"}},
    "promptSource": "typed",
    "message": {{"role": "user", "content": "the user said: the winning claim"}},
}}
outcome, _digest, _origin = attest_user_stated_records(
    [record], origin_session_id="s1", claim="the winning claim", index=run.attestation_index
)

# Decision-time path: a receipt that WOULD outrank if its chain were intact.
corrections._lookup_receipt_by_witness_ref = lambda wiki_root, ref: {{
    "witness_strength_verified": "os-keystore",
    "witness_anchor_source": "opentimestamps",
}}
seen = []
_real = corrections.attestation_for
def _spy(meta):
    seen.append(None if meta is None else meta.get("chain_intact"))
    return _real(meta)
corrections.attestation_for = _spy
claim = corrections._claim_attestation(
    "user",
    {{"source": "user", "witness_ref": "pw-0123456789abcdef:1"}},
    wiki_root={str(wiki)!r},
    config={{"librarian": {{"witness_attestation_enabled": True}}}},
)

print(json.dumps({{
    "athenaeum_file": athenaeum.__file__,
    "flag_on": run.witness_attestation_enabled,
    "index_available": run.attestation_index.available,
    "hit": outcome.hit,
    "reason": outcome.miss_reason,
    "tag": outcome.witness_tag,
    "chain_intact_seen": seen,
    "no_attestation": claim == trust_graph.NO_ATTESTATION,
}}))
""",
            tmp_path,
        )
        assert Path(result["athenaeum_file"]).resolve().is_relative_to(src.resolve())
        assert result["flag_on"] is True
        assert result["index_available"] is False
        assert result["hit"] is False
        assert result["reason"] == "witness-unavailable"
        assert result["tag"] is None
        assert result["chain_intact_seen"] == [False]
        assert result["no_attestation"] is True

    def test_unavailable_index_answers_unwitnessed_in_process(self) -> None:
        index = AttestationIndex.unavailable()
        outcome = attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert outcome == AttestationOutcome(hit=False, miss_reason="witness-unavailable")
        assert index.chain_intact_through(0) is False
        assert index.is_anchored("pw-x", 0) is False
        assert index.anchor_source("pw-x", 0) is None
        assert index.anchored_through() == {}
        assert "witness-unavailable" in MISS_REASONS

    def test_unavailable_attest_logs_no_per_claim_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        index = AttestationIndex.unavailable()
        with caplog.at_level(logging.WARNING, logger="athenaeum.witness_attestation"):
            for _ in range(3):
                attest(index, **_good_attest_kwargs())  # type: ignore[arg-type]
        assert not [r for r in caplog.records if r.name == "athenaeum.witness_attestation"]
