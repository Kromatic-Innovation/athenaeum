# SPDX-License-Identifier: Apache-2.0
"""Attest a ``user-stated`` transcript utterance against the witness ledger
(issue athenaeum#2158, epic athenaeum#2144).

A ``user-stated`` classification (:func:`athenaeum.transcript_verify.
classify_backfill_records`) has no witness outside the session transcript,
which the model's own Bash tool can edit. This module cross-checks such a
claim against the hash-chained witness ledger (the ``athenaeum-witness``
package, written by the ``UserPromptSubmit`` hook at a layer the Bash tool
does not normally touch — see ``docs/design/witness-ledger.md``'s security
boundary, reproduced in ``docs/design/conflict-resolution.md`` §14) and
upgrades the receipt's channel to ``witnessed`` on a hit.

**Pasted text is attested as human (athenaeum#2770).** By operator ruling a
paste is the human's intent. A hit whose ledger line has a ``pasted`` segment
carries ``witness_paste == "detected"`` as metadata only; ``witness_tag``,
the hit rule and the miss vocabulary are unchanged. The marker means "pasted
where detectable": a paste below Claude Code's wrapper threshold is recorded
as ``typed``, so ``typed`` and ``witness_paste is None`` mean "no paste
wrapper", never "keystrokes".

**This does not prove a human typed the prompt.** It proves only that a
witness-ledger line exists whose digest, channel, chain position and
transcript cross-fields all agree with the claimed transcript record — see
the module-level "Known limits" note in ``docs/design/conflict-resolution.md``
§14 for exactly what each signal does and does not establish. A miss is an
INCIDENT (operator ruling 10), not a tolerated rate: every miss other than
``flag-off`` is logged at WARNING, and a miss that otherwise looks
human-and-interactive (``transcript_origin == "human"`` and
``transcript_entrypoint == "cli"``) is logged as a provenance incident.

**Hit rule (AND over every condition — both sides must agree):**

1. a witness line is found (by ``prompt_id``, falling back to
   ``(origin_session_id, utterance_digest)``);
2. ``prompt_kind == "human"``, or ``"slash-command"`` with a recorded
   ``slash-args`` segment, and the line carries no ``signals.agent_id``;
3. ``channel == "interactive"``;
4. the line's ``session`` matches the claim's origin session;
5. digest equality — ``human``: ``prompt_digest == "sha256:" +
   utterance_digest`` (normalized, matching
   :func:`athenaeum_witness.record_turn`'s own ``prompt_digest`` formula); ``slash-command``:
   the ``slash-args`` segment's digest equals the digest
   :func:`athenaeum_witness.slash_args_segment` computes
   when re-run on the TRANSCRIPT record's own text — called directly, never
   re-derived (see "Known deviation" below) — and the claim lies inside
   that span (so a claim that only appears in expanded skill boilerplate
   outside ``<command-args>`` does not attest);
6. the hash chain is intact through that line's ``seq``: no break was
   found, or the line sits before the first break AND is not the line
   physically preceding it (the chain report's ``first_break_prev_seq``).
   A content edit to line N surfaces as a break at
   N+1, so N itself must count as broken; the predecessor is taken from
   on-disk order rather than ``seq + 1`` so a deleted line's gap is handled
   too. Same rule as the witness package's own transcript verifier. Known
   limit: an edit to the ledger's very LAST line has no successor to
   expose it, so the chain alone reports it intact; tail tamper-evidence
   is what anchoring provides (``witness_anchored`` on the outcome);
7. the transcript record's ``origin.kind`` is ``"human"`` when present;
8. the transcript record's ``promptSource`` is ``"typed"`` or ``"queued"``.
   Absent fails for a ``human`` line. For a ``slash-command`` line, absent
   passes only when the record states ``origin.kind == "human"`` explicitly
   (Claude Code writes no ``promptSource`` on a slash command's record, and
   ``origin`` is what separates a human-typed one from the rest;
   athenaeum#2769); absent with no origin fails, and any other present
   value fails for both kinds;
9. the transcript record's ``isSidechain`` is not ``True``.

Each failing condition reports exactly one of the fixed
:data:`MISS_REASONS` values — never more than one per call, so a reason is
always individually attributable to the single condition that produced it.
One exception, additive (issue athenaeum#2333): ``witness-strength-mismatch``
can be reported ALONGSIDE a hit rather than in place of one — see
:class:`AttestationOutcome`'s own docstring.

**``athenaeum_witness`` is optional (issue athenaeum#3306).** Every
``athenaeum_witness`` import is function-local, so this module — and the core
modules that import it at module scope (:mod:`athenaeum.transcript_receipts`,
:mod:`athenaeum.corrections`) — loads without the package. When it cannot be
imported, :meth:`AttestationIndex.load` returns an UNAVAILABLE index
(``available is False``): every :func:`attest` call misses with
``witness-unavailable``, the claim keeps its unwitnessed source type, nothing
is ever reported witnessed or chain-intact, and one WARNING is logged per
process (:func:`witness_available`), not one per claim.

Layering: L2. Imports the :mod:`athenaeum_witness` public API (only names in
its ``__all__``, lazily; issue athenaeum#3307) and :mod:`athenaeum.receipt_settings`,
nothing heavier — no
``athenaeum.transcript_verify``, no ``athenaeum.models``. Callers hand this
module plain strings/primitives already extracted from a transcript record
(never a raw record ``dict``), which is what keeps that boundary real
rather than aspirational.

**Reversible default (recorded for the lane report).** ``transcript_
entrypoint`` has no defined source in the issue text beyond "a label fed to
the readout". This module derives it from the WITNESS line's own
``signals.entrypoint`` (the same ``CLAUDE_CODE_ENTRYPOINT`` signal
witness hook already records) when
a witness line was found, and ``None`` otherwise — never from the
transcript record, which carries no such field. If a future issue defines
a different source, this is the one place to change.

**Known deviation from the issue's literal wording (digest contract defect
— flagged to the epic owner, not a judgment call this module gets to make
silently).** The issue specifies the slash-command digest check as
``sha256(_normalize(<command-args> text))`` — NORMALIZED. The SHIPPED
producer, :func:`athenaeum_witness.slash_args_segment` (athenaeum#2149),
computes ``digest(content)`` over the RAW, un-normalized
``<command-args>`` span — unlike ``record_turn``'s own ``prompt_digest``
field, which IS normalized. Implementing the issue's literal formula would
make the slash-args hit path unreachable for almost every real slash
command (it would only fire when the args text happened to already be
lowercase, single-spaced, with no leading/trailing whitespace). This
module therefore compares against ``slash_args_segment``'s digest directly
— calling the real producer function on the transcript record's text,
never re-deriving its formula as a second copy — which is the strict
direction (it can only REJECT a line the normalized form would have
admitted, never admit one the normalized form would reject). Widening this
to accept EITHER formula is explicitly not an option: this is a provenance
check, and tolerating two formulas is the permissive direction. See
``CHANGELOG.md``'s entry for this issue for the same note, and the lane
report for the written-up defect this traces to.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import receipt_settings

if TYPE_CHECKING:
    import athenaeum_witness

log = logging.getLogger(__name__)

__all__ = [
    "MISS_REASONS",
    "DEFAULT_HARNESS",
    "AttestationOutcome",
    "AttestationIndex",
    "attest",
    "claimed_strength",
    "resolve_default_witness_dir",
    "witness_available",
]

#: The fixed miss vocabulary (issue athenaeum#2158; extended by issue
#: athenaeum#2333's ``witness-strength-mismatch``). A
#: ``kind-not-human:<kind>``, ``channel-not-interactive:<ch>``,
#: ``transcript-promptsource:<value>`` or ``witness-strength-mismatch:
#: <claimed-strength>`` reason carries a ``:``-suffixed value not
#: enumerated here — this set lists only the fixed prefixes/values.
MISS_REASONS: frozenset[str] = frozenset(
    {
        "ledger-absent",
        "no-entry",
        "kind-not-human",
        "channel-not-interactive",
        "digest-mismatch",
        "session-mismatch",
        "chain-broken",
        "transcript-origin-not-human",
        "transcript-promptsource",
        "sidechain",
        "flag-off",
        "witness-strength-mismatch",
        "witness-unavailable",
    }
)

#: The only harness this module resolves a witness ledger for today —
#: mirrors the only harness the witness package's hook adapts.
DEFAULT_HARNESS = "claude-code"

#: Returned by :func:`resolve_default_witness_dir` when ``athenaeum_witness``
#: cannot be imported (issue athenaeum#3306). Never read: :meth:`AttestationIndex.
#: load` checks availability first and returns an unavailable index without
#: touching its argument. A placeholder rather than a copy of the package's
#: own ledger-directory precedence rules.
_UNAVAILABLE_WITNESS_DIR = Path("athenaeum-witness-unavailable")

_unavailable_warned = False


def witness_available() -> bool:
    """Whether the ``athenaeum_witness`` package imports.

    Logs ONE WARNING per process the first time the import fails (issue
    athenaeum#3306), so an unavailable index costs one log line per run, not
    one per claim.
    """
    global _unavailable_warned
    try:
        import athenaeum_witness  # noqa: F401
    except ImportError as exc:
        if not _unavailable_warned:
            _unavailable_warned = True
            log.warning(
                "witness_attestation: athenaeum-witness is not installed (%s); witness "
                "attestation is unavailable and every claim stays unwitnessed",
                exc,
            )
        return False
    return True


def resolve_default_witness_dir() -> Path:
    """The witness ledger directory for :data:`DEFAULT_HARNESS`.

    Thin wrapper over :func:`athenaeum_witness.open_ledger` so every
    athenaeum caller shares one harness-name literal. Returns the unread
    :data:`_UNAVAILABLE_WITNESS_DIR` placeholder when ``athenaeum_witness``
    is not installed (issue athenaeum#3306).
    """
    if not witness_available():
        return _UNAVAILABLE_WITNESS_DIR
    import athenaeum_witness

    return Path(athenaeum_witness.open_ledger(harness=DEFAULT_HARNESS).path)


def claimed_strength(line: athenaeum_witness.WitnessLine) -> str:
    """The storage tier *line* CLAIMS for the device key behind its
    signature: ``key.cert.storage.tier`` (record format v2, issue
    athenaeum#3307), or ``"none"`` when the line carries no certificate
    (an unsigned line, or a v1 line). Self-asserted and unverified — see
    :meth:`AttestationIndex.verified_strength` for the checked figure.
    """
    cert = line.key.cert
    if not isinstance(cert, Mapping):
        return "none"
    storage = cert.get("storage")
    if not isinstance(storage, Mapping):
        return "none"
    tier = storage.get("tier")
    return tier if isinstance(tier, str) and tier else "none"


@dataclass(frozen=True)
class AttestationOutcome:
    """The result of one :func:`attest` call.

    On a hit, every ``witness_*`` field is populated and ``miss_reason`` is
    ``None`` — EXCEPT for the one case below. On a miss, ``miss_reason`` is
    one of the fixed :data:`MISS_REASONS`-shaped values and every
    ``witness_*`` field is ``None``. ``transcript_entrypoint`` is populated
    whenever a witness line was found, hit or miss (see the module
    docstring's "Reversible default" note) — it is the one field that can
    be non-``None`` on a miss.

    **Signature-strength verification (issue athenaeum#2333, additive).**
    ``witness_strength`` is the line's SELF-ASSERTED device-key tier
    (:func:`claimed_strength`: ``key.cert.storage.tier``), unverified. ``witness_strength_verified``
    is the NEW, verified figure: ``"none"`` unless the line's signature
    verifies under a device key registered in ``librarian.witness.keys``
    whose registered tier is at least the claimed ``witness_strength`` (see
    :meth:`AttestationIndex.verified_strength`). ``witness_anchor_source``
    is the best non-``local-clock`` source among the anchor lines covering
    this line's sequence, or ``"local-clock"`` when only the mandatory
    fallback covers it, or ``None`` when nothing anchors it at all (see
    :meth:`AttestationIndex.anchor_source`) — consumers must treat
    ``"local-clock"`` as NOT anchored.

    ``miss_reason`` is the ONE field that can be non-``None`` on a HIT:
    when ``witness_strength`` claims a non-``"none"`` strength that the key
    registry cannot substantiate (unregistered key, invalid signature, or a
    registered strength below the claim), ``witness_strength_verified``
    downgrades to ``"none"`` and ``miss_reason`` carries
    ``"witness-strength-mismatch:<claimed-strength>"`` — ``hit`` stays
    ``True`` (provenance still attested normally; only the cryptographic
    strength claim did not hold up) and every other ``witness_*`` field
    populates exactly as it would on an unremarkable hit. This is what lets
    a never-configured key registry (the default: ``librarian.witness.keys``
    is empty) report every unregistered-key line as an INCIDENT without
    silently flipping it from a hit to a miss — the attestation's whole
    point (provenance: did a human type this) is orthogonal to whether its
    optional signing claim can be substantiated.

    **Paste marker (athenaeum#2770, additive).** ``witness_paste`` is
    ``"detected"`` on a hit whose ledger line has at least one segment of
    kind ``pasted``, and ``None`` otherwise (every miss, a slash-command
    line, a line with no ``pasted`` segment). ``None`` does NOT mean the
    prompt was typed: Claude Code wraps a paste only above a size threshold,
    so a short paste reaches the hook as plain text and is recorded as
    ``typed``. The marker is per prompt, not per claim, and it is never an
    input to any hit condition: pasted text counts as human by operator
    ruling, ``witness_tag`` stays ``"typed"``, and no miss reason exists
    for it.
    """

    hit: bool
    witness_tag: str | None = None
    witness_ref: str | None = None
    witness_strength: str | None = None
    witness_anchored: bool | None = None
    miss_reason: str | None = None
    transcript_entrypoint: str | None = None
    witness_strength_verified: str | None = None
    witness_anchor_source: str | None = None
    witness_paste: str | None = None


class _TurnIndex:
    """``turn`` lines by ``prompt_id`` and by ``(session, prompt_digest)``,
    built in the same single ledger pass as the anchor scan.

    The witness package's ``Ledger.find`` rescans the whole ledger per call,
    and this index answers one lookup per claim, so a per-claim ``find``
    would make a run's cost grow with claims x ledger size (issue
    athenaeum#2158's read-budget AC). :meth:`resolve` applies the package's
    documented lookup rule: the ``prompt_id`` is a hint, not a key, because
    the harness reuses the previous prompt's id for a prompt typed while a
    turn is still running.
    """

    def __init__(self) -> None:
        self._by_prompt_id: dict[str, list[athenaeum_witness.WitnessLine]] = {}
        self._by_session_digest: dict[tuple[str, str], list[athenaeum_witness.WitnessLine]] = {}

    def add(self, line: athenaeum_witness.WitnessLine) -> None:
        if line.kind != "turn":
            return
        if line.prompt_id:
            self._by_prompt_id.setdefault(line.prompt_id, []).append(line)
        if line.session and line.prompt_digest:
            key = (line.session, line.prompt_digest)
            self._by_session_digest.setdefault(key, []).append(line)

    def resolve(
        self, prompt_id: str | None, session: str | None, prompt_digest: str
    ) -> athenaeum_witness.WitnessLine | None:
        """No line for the id (or no id): the first ``(session,
        prompt_digest)`` match. Exactly one line for the id: that line (an
        edited prompt still reports a digest mismatch downstream). Several:
        the first whose ``prompt_digest`` matches, else the last."""
        lines = self._by_prompt_id.get(prompt_id) if prompt_id else None
        if lines:
            if len(lines) == 1:
                return lines[0]
            for line in lines:
                if line.prompt_digest == prompt_digest:
                    return line
            return lines[-1]
        if session:
            matches = self._by_session_digest.get((session, prompt_digest))
            if matches:
                return matches[0]
        return None


def _trusted_keys(registered: Mapping[str, Mapping[str, Any]]) -> list[Any]:
    """The operator-declared key registry as the witness package's
    ``TrustedKey`` objects: each entry is an enrolled Ed25519 device key at
    its registered storage tier."""
    import athenaeum_witness

    return [
        athenaeum_witness.TrustedKey(
            key_id=key_id,
            alg="ed25519",
            public_key=entry["public_key"],
            storage=entry["strength"],
        )
        for key_id, entry in registered.items()
    ]


class AttestationIndex:
    """One-run index over a witness ledger directory (issue athenaeum#2158).

    Built ONCE per run by :meth:`load` and held by the caller (mirrors how
    :class:`athenaeum.transcript_receipts.ReceiptRun` already holds the
    receipt ledger's own index) — never rebuilt per memory. Holds the
    ``prompt_id`` / ``(session, digest)`` lookup, the hash-chain and
    signature result of ``Ledger.verify``, and the anchor coverage read
    from the ledger's own ``anchor`` lines.
    """

    def __init__(
        self,
        *,
        turn_index: _TurnIndex | None,
        ledger_present: bool,
        chain_ok: bool,
        first_break_seq: int | None,
        anchored_through: Mapping[str, int],
        first_break_prev_seq: int | None = None,
        verdicts: Mapping[int, Any] | None = None,
        anchor_records: Mapping[str, tuple[tuple[int, str, str], ...]] | None = None,
        ledger_id: str | None = None,
        available: bool = True,
    ) -> None:
        #: ``False`` only for :meth:`unavailable` (``athenaeum_witness`` not
        #: installed, issue athenaeum#3306). Every query on such an index
        #: answers in the unwitnessed direction.
        self.available = available
        self._turn_index = turn_index
        self.ledger_present = ledger_present
        self.chain_ok = chain_ok
        self.first_break_seq = first_break_seq
        self.first_break_prev_seq = first_break_prev_seq
        #: the ``ledger_id`` asserted by this ``witness_dir``'s own first
        #: physical line (``None`` when ``ledger_present`` is ``False``;
        #: issue athenaeum#2334/TG6 review follow-up). ``chain_intact_through``
        #: answers "is THIS index's chain unbroken up to seq N" with no
        #: notion of which ledger a caller's ``seq`` came from -- a caller
        #: holding a ``<ledger_id>:<seq>`` witness_ref (the shape a page's
        #: frontmatter carries) MUST compare the ref's own ``ledger_id``
        #: against this before trusting ``chain_intact_through``'s answer,
        #: or a `seq` that collides with a different, foreign ledger's
        #: numbering reads as "intact" against a chain it never named.
        self.ledger_id = ledger_id
        self._anchored_through: dict[str, int] = dict(anchored_through)
        #: ``{seq: LineVerdict}`` from ``Ledger.verify`` against the
        #: registered keys (issue athenaeum#2333; empty when no key is
        #: registered, the default).
        self._verdicts: dict[int, Any] = dict(verdicts or {})
        #: ``{ledger_id: ((subject_seq, source, status), ...)}`` — every
        #: ``kind == "anchor"`` line's own ``extra.attestation`` payload,
        #: collected in the SAME scan :meth:`load` already runs for
        #: ``anchored_through`` (issue athenaeum#2333, no added I/O).
        self._anchor_records: dict[str, tuple[tuple[int, str, str], ...]] = dict(
            anchor_records or {}
        )

    @classmethod
    def load(cls, witness_dir: Path, *, config: dict[str, Any] | None = None) -> AttestationIndex:
        """Build the index: one ledger pass for the lookup and the anchor
        coverage, and one ``Ledger.verify`` for the hash chain and the
        signatures. Neither scales with how many memories this run
        processes (issue athenaeum#2158's read-budget AC).

        **Signature verification (issue athenaeum#2333, additive).**
        *config* resolves the operator-declared key registry
        (:func:`athenaeum.receipt_settings.resolve_witness_keys`, ``librarian.
        witness.keys``) into the enrolled device keys ``Ledger.verify``
        checks each line against. With *config* omitted or the registry
        empty (the default), no signature is checked and every line's
        verified strength is ``"none"``; ``chain_ok`` and
        ``first_break_seq`` do not depend on it.

        Returns :meth:`unavailable` without reading *witness_dir* when
        ``athenaeum_witness`` cannot be imported (issue athenaeum#3306).
        """
        if not witness_available():
            return cls.unavailable()
        import athenaeum_witness

        ledger = athenaeum_witness.open_ledger(witness_dir)
        registered = receipt_settings.resolve_witness_keys(config)
        report = ledger.verify(_trusted_keys(registered))
        turn_index = _TurnIndex()
        anchored_through: dict[str, int] = {}
        anchor_records: dict[str, list[tuple[int, str, str]]] = {}
        local_ledger_id: str | None = None
        for line in ledger.lines():
            if local_ledger_id is None:
                local_ledger_id = line.ledger_id
            turn_index.add(line)
            if line.kind != "anchor":
                continue
            subject = line.extra.get("subject") if isinstance(line.extra, Mapping) else None
            named = _witness_subject_seq(subject)
            if named is None:
                continue
            lid, seq = named
            if seq > anchored_through.get(lid, -1):
                anchored_through[lid] = seq
            source, status = _anchor_source_and_status(line)
            anchor_records.setdefault(lid, []).append((seq, source, status))
        return cls(
            turn_index=turn_index,
            ledger_present=local_ledger_id is not None,
            chain_ok=report.chain.ok,
            first_break_seq=report.first_break_seq,
            anchored_through=anchored_through,
            first_break_prev_seq=report.chain.first_break_prev_seq,
            verdicts=report.verdicts,
            anchor_records={k: tuple(v) for k, v in anchor_records.items()},
            ledger_id=local_ledger_id,
        )

    @classmethod
    def unavailable(cls) -> AttestationIndex:
        """The index used when ``athenaeum_witness`` is not installed (issue
        athenaeum#3306): no ledger, chain not ok, nothing anchored, every
        lookup empty, and :meth:`chain_intact_through` always ``False``."""
        return cls(
            turn_index=None,
            ledger_present=False,
            chain_ok=False,
            first_break_seq=None,
            anchored_through={},
            available=False,
        )

    def lookup(
        self, prompt_id: str | None, origin_session_id: str, utterance_digest_sha: str
    ) -> athenaeum_witness.WitnessLine | None:
        """The witness ``turn`` line for a claim (:meth:`_TurnIndex.resolve`);
        ``None`` on an unavailable index."""
        if self._turn_index is None:
            return None
        # Bound first: the index's lookup is named like ``Path.resolve``, which the storage
        # boundary lint reports as a call on a path.
        find = self._turn_index.resolve
        return find(prompt_id, origin_session_id, utterance_digest_sha)

    def chain_intact_through(self, seq: int) -> bool:
        """See hit-rule item 6 in the module docstring. A content edit to
        line N breaks the chain at N+1, so the line physically preceding
        the first break is itself suspect, not just the break and after.
        Always ``False`` on an unavailable index: no chain was verified."""
        if not self.available:
            return False
        if self.first_break_seq is None:
            return True
        return seq < self.first_break_seq and seq != self.first_break_prev_seq

    def is_anchored(self, ledger_id: str, seq: int) -> bool:
        return seq <= self._anchored_through.get(ledger_id, -1)

    def anchored_through(self) -> dict[str, int]:
        """``{ledger_id: highest anchored seq}`` — a COPY (issue athenaeum#2160).

        The narrow public read of the anchor-coverage map built by
        :meth:`load`. :meth:`is_anchored` answers the per-line question;
        the readout (:mod:`athenaeum.witness_readout`) needs the map itself
        to report coverage per ledger, and a reader of that report must not
        be able to mutate this index's state, hence the copy.
        """
        return dict(self._anchored_through)

    def verified_strength(self, line: athenaeum_witness.WitnessLine) -> str:
        """Effective signing strength for *line* (issue athenaeum#2333).

        ``"none"`` unless *line* verifies (``Ledger.verify``'s verdict for
        its ``seq`` is ``ok``: a session certificate signed by a REGISTERED
        device key, and the line signed by that session's key) and the
        device key's REGISTERED tier is at least the tier the line CLAIMS
        (:func:`claimed_strength`). A claim of ``"none"`` (no key signed the
        line at all) returns ``"none"`` with no lookup. Never raises: an
        unrecognized claimed or registered tier, or a line with no verdict
        (no key registered), is treated as unverifiable.
        """
        claimed = claimed_strength(line)
        strengths = receipt_settings.WITNESS_KEY_STRENGTHS
        if claimed == "none" or claimed not in strengths:
            return "none"
        if line.sig is None:
            return "none"
        verdict = self._verdicts.get(line.seq)
        if verdict is None or not verdict.ok:
            return "none"
        registered = verdict.storage_enrolled
        if not isinstance(registered, str) or registered not in strengths:
            return "none"
        if strengths.index(registered) < strengths.index(claimed):
            return "none"
        return claimed

    def anchor_source(self, ledger_id: str, seq: int) -> str | None:
        """Best non-``local-clock`` source among the anchor lines covering
        *seq* (issue athenaeum#2333).

        ``None`` when nothing anchors *seq* at all (mirrors
        :meth:`is_anchored`'s own coverage rule: any anchor subject whose
        own ``seq`` is ``>= seq``). ``"local-clock"`` when only the
        mandatory, always-present fallback anchorer covers it. Otherwise
        the non-``local-clock`` source with ``status == "complete"`` is
        preferred over a pending/failed one; ties break on the most
        recently recorded covering anchor, then lexicographically by
        source name, for a deterministic single answer.
        """
        covering = [rec for rec in self._anchor_records.get(ledger_id, ()) if rec[0] >= seq]
        if not covering:
            return None
        non_local = [rec for rec in covering if rec[1] != "local-clock"]
        pool = non_local if non_local else covering
        complete = [rec for rec in pool if rec[2] == "complete"]
        chosen_pool = complete if complete else pool
        best = min(chosen_pool, key=lambda rec: (-rec[0], rec[1]))
        return best[1]


def _witness_subject_seq(subject: object) -> tuple[str, int] | None:
    """``(ledger_id, seq)`` named by a ``witness:<ledger_id>:<seq>`` anchor
    subject, or ``None`` for any other subject. The seq the anchor covers is
    the one its subject names, not the ``anchor`` line's own position."""
    if not isinstance(subject, str) or not subject.startswith("witness:"):
        return None
    ledger_id, sep, seq_text = subject[len("witness:") :].rpartition(":")
    if not sep or not ledger_id or ":" in ledger_id or not seq_text.isdigit():
        return None
    return ledger_id, int(seq_text)


def _anchor_source_and_status(line: athenaeum_witness.WitnessLine) -> tuple[str, str]:
    """``(source, status)`` for one ``kind == "anchor"`` line (issue
    athenaeum#2333).

    Reads the ``attestation`` payload the witness package records on every
    ``anchor`` line (``source``/``status``/``claimed_time``/``proof_path``/
    ``detail``). ``detail.verify_source`` — never populated by any shipped
    writer today — overrides ``source`` when a FUTURE writer ever does
    persist it. Falls back to ``("local-clock", "")`` for a malformed
    anchor line — the weakest source, never a crash.
    """
    attestation = line.extra.get("attestation") if isinstance(line.extra, Mapping) else None
    if not isinstance(attestation, Mapping):
        return "local-clock", ""
    raw_source = attestation.get("source")
    source = raw_source if isinstance(raw_source, str) and raw_source else "local-clock"
    raw_status = attestation.get("status")
    status = raw_status if isinstance(raw_status, str) else ""
    detail = attestation.get("detail")
    if isinstance(detail, Mapping):
        raw_verify_source = detail.get("verify_source")
        if isinstance(raw_verify_source, str) and raw_verify_source:
            source = raw_verify_source
    return source, status


def _log_miss(
    reason: str,
    *,
    witness_ref: str | None,
    origin_session_id: str,
    entrypoint: str | None,
    transcript_origin_kind: str | None,
) -> None:
    """Exactly one WARNING per non-``flag-off`` miss (issue athenaeum#2158 AC) —
    the reason and ``witness_ref``/session only, never claim text or a
    digest. A miss that otherwise looks human-and-interactive
    (``transcript_origin_kind == "human"`` and the witness line's own
    recorded entrypoint is ``"cli"``) is logged as a PROVENANCE INCIDENT —
    still one call, a different message, never a second log line."""
    if reason == "flag-off":
        return
    if transcript_origin_kind == "human" and entrypoint == "cli":
        log.warning(
            "witness_attestation: PROVENANCE INCIDENT miss=%s witness_ref=%s session=%s",
            reason,
            witness_ref,
            origin_session_id,
        )
    else:
        log.warning(
            "witness_attestation: miss=%s witness_ref=%s session=%s",
            reason,
            witness_ref,
            origin_session_id,
        )


def attest(
    index: AttestationIndex | None,
    *,
    prompt_id: str | None,
    origin_session_id: str,
    claim: str,
    utterance_digest: str,
    matched_record_text: str,
    transcript_origin_kind: str | None,
    transcript_prompt_source: str | None,
    transcript_is_sidechain: bool,
) -> AttestationOutcome:
    """Attest one ``user-stated`` claim against the witness ledger.

    Args:
        index: the run's :class:`AttestationIndex`, or ``None`` when
            ``librarian.witness_attestation_enabled`` resolves off (the
            caller is responsible for that resolution — this function
            itself does no config lookup, so ``index=None`` is the ONLY
            way to reach the ``"flag-off"`` outcome and costs no I/O).
        prompt_id: the matched transcript record's own ``promptId``, or
            ``None``.
        origin_session_id: the claim's origin session id.
        claim: the original claim text (used only for the slash-command
            "lies inside the args" substring check — never hashed here,
            never logged).
        utterance_digest: hex SHA-256 (no ``"sha256:"`` prefix) of the
            NORMALIZED matched human-authored text — the same value
            :mod:`athenaeum.transcript_receipts` stamps as
            ``ReceiptEntry.utterance_digest``.
        matched_record_text: the matched record's full extracted text
            (:func:`athenaeum.transcript_verify._user_authored_text`'s
            return value) — used only to re-extract the ``<command-args>``
            span for a slash-command witness line.
        transcript_origin_kind: the matched record's ``origin.kind`` when
            an ``origin`` object is present, else ``None``.
        transcript_prompt_source: the matched record's ``promptSource``,
            or ``None`` when absent.
        transcript_is_sidechain: the matched record's ``isSidechain``,
            coerced to ``bool``.
    """
    if index is None:
        return AttestationOutcome(hit=False, miss_reason="flag-off")
    if not index.available:
        # Issue athenaeum#3306: no per-claim WARNING -- the import failure
        # was already logged once for this process by witness_available.
        return AttestationOutcome(hit=False, miss_reason="witness-unavailable")

    def miss(
        reason: str, line: athenaeum_witness.WitnessLine | None, entrypoint: str | None
    ) -> AttestationOutcome:
        witness_ref = f"{line.ledger_id}:{line.seq}" if line is not None else None
        _log_miss(
            reason,
            witness_ref=witness_ref,
            origin_session_id=origin_session_id,
            entrypoint=entrypoint,
            transcript_origin_kind=transcript_origin_kind,
        )
        return AttestationOutcome(hit=False, miss_reason=reason, transcript_entrypoint=entrypoint)

    if not index.ledger_present:
        return miss("ledger-absent", None, None)

    sha_digest = "sha256:" + utterance_digest
    line = index.lookup(prompt_id, origin_session_id, sha_digest)
    if line is None:
        return miss("no-entry", None, None)

    signals = line.signals if isinstance(line.signals, Mapping) else {}
    entrypoint = signals.get("entrypoint")
    entrypoint = entrypoint if isinstance(entrypoint, str) else None
    agent_id = signals.get("agent_id")

    slash_segment = None
    if agent_id:
        return miss(f"kind-not-human:{line.prompt_kind}", line, entrypoint)
    if line.prompt_kind == "human":
        pass
    elif line.prompt_kind == "slash-command":
        slash_segment = next((s for s in line.segments if s.kind == "slash-args"), None)
        if slash_segment is None:
            return miss("kind-not-human:slash-command", line, entrypoint)
    else:
        return miss(f"kind-not-human:{line.prompt_kind}", line, entrypoint)

    if line.channel != "interactive":
        return miss(f"channel-not-interactive:{line.channel}", line, entrypoint)

    if line.session != origin_session_id:
        return miss("session-mismatch", line, entrypoint)

    if slash_segment is not None:
        # DEVIATION FROM THE ISSUE'S LITERAL WORDING, documented (see the
        # module docstring's "Known deviation" note): compare against the
        # shipped producer's RAW digest, via the producer function itself
        # -- never a re-derived formula -- so this stays correct if the
        # producer's own formula ever changes.
        import athenaeum_witness

        record_segment = athenaeum_witness.slash_args_segment(matched_record_text)
        if record_segment is None:
            return miss("digest-mismatch", line, entrypoint)
        if slash_segment.digest != record_segment.digest:
            return miss("digest-mismatch", line, entrypoint)
        args_text = matched_record_text[record_segment.start : record_segment.end]
        if athenaeum_witness.normalize(claim) not in athenaeum_witness.normalize(args_text):
            return miss("digest-mismatch", line, entrypoint)
        witness_tag = "slash-args"
    else:
        if line.prompt_digest != sha_digest:
            return miss("digest-mismatch", line, entrypoint)
        witness_tag = "typed"

    # athenaeum#2770: a marker only, read from the line already in hand. Not
    # an input to any condition below and never a miss reason; set for the
    # ``human`` kind alone (a slash-command line carries no ``pasted`` span
    # that attestation reads).
    witness_paste = (
        "detected"
        if slash_segment is None and any(s.kind == "pasted" for s in line.segments)
        else None
    )

    if not index.chain_intact_through(line.seq):
        return miss("chain-broken", line, entrypoint)

    if transcript_origin_kind is not None and transcript_origin_kind != "human":
        return miss("transcript-origin-not-human", line, entrypoint)

    # A slash-command record carries no ``promptSource`` at all, so absent is
    # accepted for that kind alone, and only on an explicit human origin
    # (athenaeum#2769). Any present value must still be typed/queued.
    absent_slash_ok = (
        slash_segment is not None
        and transcript_prompt_source is None
        and transcript_origin_kind == "human"
    )
    if transcript_prompt_source not in ("typed", "queued") and not absent_slash_ok:
        value = transcript_prompt_source if transcript_prompt_source is not None else "absent"
        return miss(f"transcript-promptsource:{value}", line, entrypoint)

    if transcript_is_sidechain:
        return miss("sidechain", line, entrypoint)

    # Issue athenaeum#2333: signature-strength verification is orthogonal to
    # provenance -- a mismatch is reported as an INCIDENT alongside the hit,
    # never by turning the hit into a miss (see AttestationOutcome's own
    # docstring for why: the default, empty key registry must not silently
    # flip every already-hit line to a miss).
    claimed = claimed_strength(line)
    verified_strength = index.verified_strength(line)
    mismatch_reason: str | None = None
    if claimed != "none" and verified_strength == "none":
        mismatch_reason = f"witness-strength-mismatch:{claimed}"
        _log_miss(
            mismatch_reason,
            witness_ref=f"{line.ledger_id}:{line.seq}",
            origin_session_id=origin_session_id,
            entrypoint=entrypoint,
            transcript_origin_kind=transcript_origin_kind,
        )

    return AttestationOutcome(
        hit=True,
        witness_tag=witness_tag,
        witness_ref=f"{line.ledger_id}:{line.seq}",
        witness_strength=claimed,
        witness_anchored=index.is_anchored(line.ledger_id, line.seq),
        transcript_entrypoint=entrypoint,
        miss_reason=mismatch_reason,
        witness_strength_verified=verified_strength,
        witness_anchor_source=index.anchor_source(line.ledger_id, line.seq),
        witness_paste=witness_paste,
    )
