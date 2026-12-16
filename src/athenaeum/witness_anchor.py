# SPDX-License-Identifier: Apache-2.0
"""The two witness-anchor steps: SessionEnd (issue athenaeum#2156) and
nightly (issue athenaeum#2040).

Layering: L4 (domain/pipeline). Imports :mod:`athenaeum.receipt_sealers`
(L2) for receipt-partition digesting, the anchorer selection seam and the
anchor-record store, and the ``athenaeum_witness`` public API (issue
athenaeum#3307: only names in ``athenaeum_witness.__all__``). Deliberately
kept OUT of :mod:`athenaeum.claude_code_adapter` (L5), which calls into this
module with a single delegation: that module's own AC2 guard
(``tests/test_claude_code_adapter.py::TestAC2NoRetrievalLogic``) forbids
any arithmetic expression (``ast.BinOp``) anywhere in its source, and a
wall-clock deadline computation — the whole point of
:func:`run_session_end_anchor` — is unavoidably arithmetic.

**Two callers, two lock postures, one module.** The design's lock rule
(``docs/design/witness-ledger.md``, "Anchoring") splits the anchor paths
by what they are allowed to write, not by what they anchor:

- :func:`run_session_end_anchor` (and the hook's detached spawn) hold NO
  run lock, so they record anchors ONLY as ``anchor`` lines in the local
  witness ledger, under a hard 10 second wall-clock budget. They anchor
  the witness chain head.
- :func:`run_nightly_anchor` holds the run lock, so it is the one path
  that may write into ``wiki/``: the anchor-record store
  (``_transcript_receipts/_seals/anchors/``) and the off-machine mirror
  (``_witness_anchors/``, :func:`mirror_witness_anchors`) — the only
  defence against deleting the whole ledger, because those records leave
  the machine with the pushed knowledge repo. It anchors the receipt
  partitions, the chain head, and upgrades pending OpenTimestamps proofs.

**Receipt partitions are anchored by the nightly pass only** (issue
athenaeum#3307). The witness package's public API writes an ``anchor``
line only for a subject it can resolve itself (a ledger line, or a label it
hashes), so a receipt partition's content digest is timestamped with
``timestamp_digest`` and recorded in the anchor-record store, which needs
the run lock. SessionEnd therefore no longer anchors receipt partitions.

**The 10 second budget.** :func:`run_session_end_anchor` takes a
:func:`time.monotonic`-based deadline and never lets network-bound work
start once it has passed: if there is no budget at all
(``budget_seconds <= 0``), the job is handed off to a detached
``athenaeum-witness anchor`` process instead. OpenTimestamps tries its
calendars one after another with the same per-call *timeout*, so it is
handed the remaining budget divided by its calendar count — its worst case
(every calendar hanging) then still ends at the deadline — and is skipped
when that share falls below :data:`_MIN_ADAPTER_TIMEOUT_SECONDS`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum import storage
from athenaeum.config import DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS
from athenaeum.storage import BackendError, dir_view, local

#: SessionEnd anchor step's total wall-clock budget, in seconds (issue
#: athenaeum#2156). The step takes no run lock, so this bound is the ONLY
#: thing standing between a hung calendar and SessionEnd itself hanging.
SESSION_END_ANCHOR_BUDGET_SECONDS = 10.0

#: Floor on the per-adapter timeout handed to a network call that starts
#: very close to the deadline — never 0 or negative, which some HTTP
#: clients treat as "no timeout at all" rather than "fail immediately".
_MIN_ADAPTER_TIMEOUT_SECONDS = 0.5

__all__ = [
    "SESSION_END_ANCHOR_BUDGET_SECONDS",
    "WITNESS_ANCHORS_DIRNAME",
    "WITNESS_ANCHOR_PROOFS_DIRNAME",
    "MIRROR_RECORD_KEYS",
    "NightlyAnchorReport",
    "mirror_witness_anchors",
    "run_nightly_anchor",
    "run_session_end_anchor",
    "witness_anchor_proofs_dir",
    "witness_anchors_dir",
    "witness_anchors_partition_path",
]


def _wiki_arg(res: storage.Resolved, wiki: Path) -> Any:
    """What a caller that resolved its wiki to *res* hands a store-taking helper (athenaeum#3919).

    The store, when *res* names its default wiki; a surface's root stays a path, because the
    store alone would drop that location.
    """
    if res.location in (None, storage.DEFAULT_ADAPTER_NAME):
        return res.store
    return wiki


#: What reading a ledger file can raise short of a bug: the old ``OSError`` plus the
#: storage refusals for a name or location it will not read.
_LEDGER_READ_ERRORS = (OSError, local.LocalRefusal, BackendError)


def _read_ledger_text(
    store: storage.StoreArg | None,
    path: Path,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> str | None:
    """The text of the ledger file *path* under the store's wiki; ``None`` if unreadable."""
    try:
        res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
        wiki = storage.legacy_path(res, "wiki_root")
        raw = dir_view(wiki).files.read(Path(path).relative_to(wiki).as_posix())
    except _LEDGER_READ_ERRORS:
        return None
    if raw is None:
        return None
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


#: The interval, in minutes, handed to ``Ledger.spawn_anchor_if_due`` when
#: :func:`run_session_end_anchor` has no budget at all: hand the head off to
#: the package's own detached ``anchor`` process, at most one per minute.
_NO_BUDGET_SPAWN_INTERVAL_MINUTES = 1

#: OpenTimestamps calendars the lock-free SessionEnd path submits to. The
#: hook path never loads athenaeum.yaml, so it uses the default list rather
#: than ``librarian.receipt_anchor.ots_calendars``.
_SESSION_END_OTS_CALENDARS: tuple[str, ...] = tuple(DEFAULT_RECEIPT_ANCHOR_OTS_CALENDARS)


def _open_ledger(ledger_dir: Path) -> Any:
    """``athenaeum_witness.open_ledger`` for *ledger_dir* (the witness
    package is optional, so it is imported here, not at module load)."""
    import athenaeum_witness

    return athenaeum_witness.open_ledger(ledger_dir)


def _head_subject(ledger: Any) -> str | None:
    """``witness:<ledger_id>:<seq>`` for the current chain head, or ``None``
    for an empty ledger."""
    head = None
    for line in ledger.lines():
        head = line
    if head is None:
        return None
    return "witness:{}:{}".format(head.ledger_id, head.seq)


def _adapter_timeout(
    deadline: float, monotonic: Callable[[], float], *, sequential_calls: int
) -> float | None:
    """Per-call *timeout* for a network adapter about to start, read from
    the clock NOW, or ``None`` when the adapter should not start at all.

    *sequential_calls* is how many network calls the adapter may make one
    after another with that same timeout; the remaining budget is split
    across them so their sum still ends at *deadline*. ``None`` when the
    split would fall below :data:`_MIN_ADAPTER_TIMEOUT_SECONDS` — starting
    a call with a floored timeout is exactly how the budget gets overrun.
    """
    per_call = (deadline - monotonic()) / max(sequential_calls, 1)
    if per_call < _MIN_ADAPTER_TIMEOUT_SECONDS:
        return None
    return per_call


def run_session_end_anchor(
    ledger_dir: Path,
    *,
    budget_seconds: float = SESSION_END_ANCHOR_BUDGET_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Run the SessionEnd anchor step (issue athenaeum#2156): anchor the
    witness chain head as ``anchor`` lines in the local witness ledger.
    Nothing under ``wiki/`` is ever written, and no run lock is taken.

    Computes its own deadline, exactly *budget_seconds* (default
    :data:`SESSION_END_ANCHOR_BUDGET_SECONDS`) from the moment this
    function starts, measured through *monotonic* (injectable so tests can
    drive a fake clock: the acceptance criterion this exists for is "a hung
    calendar does not push session-end past its budget"). The local clock
    always anchors; OpenTimestamps joins it only when its worst case (every
    calendar timing out) still fits in what remains. With no budget at all
    (``budget_seconds <= 0``) the head is handed off to the package's own
    detached ``anchor`` process instead (``Ledger.spawn_anchor_if_due``).
    """
    ledger = _open_ledger(ledger_dir)
    if budget_seconds <= 0:
        ledger.spawn_anchor_if_due(_NO_BUDGET_SPAWN_INTERVAL_MINUTES)
        return
    deadline = monotonic() + budget_seconds

    subject = _head_subject(ledger)
    if subject is None:
        return
    ots_timeout = _adapter_timeout(
        deadline, monotonic, sequential_calls=len(_SESSION_END_OTS_CALENDARS)
    )
    if ots_timeout is None:
        ledger.anchor_head(["local-clock"], subject=subject)
        return
    ledger.anchor_head(
        ["local-clock", "opentimestamps"],
        subject=subject,
        timeout=ots_timeout,
        calendars=_SESSION_END_OTS_CALENDARS,
    )


# ---------------------------------------------------------------------------
# Nightly anchoring + off-machine mirror (issue athenaeum#2040)
# ---------------------------------------------------------------------------

#: The off-machine mirror's directory, directly under ``wiki_root`` (NOT
#: under the receipt ledger): these records exist precisely so that
#: deleting the whole receipt ledger -- or the whole witness ledger --
#: stays detectable, so they must not live inside either of them.
WITNESS_ANCHORS_DIRNAME = "_witness_anchors"

def witness_subject_seq(subject: object) -> tuple[str, int] | None:
    """``(ledger_id, seq)`` named by a ``witness:<ledger_id>:<seq>`` anchor
    subject, or ``None`` for any other subject.

    The seq an anchor COVERS is the one its subject names: the anchor commits
    to that line's hash, and the hash chain covers every line before it. An
    attestation's ``ledger_seq`` is where the ``anchor`` line itself sits,
    which can be later than the subject when another line was appended in
    between, so it is not used for coverage.
    """
    if not isinstance(subject, str) or not subject.startswith("witness:"):
        return None
    ledger_id, sep, seq_text = subject[len("witness:") :].rpartition(":")
    if not sep or not ledger_id or ":" in ledger_id or not seq_text.isdigit():
        return None
    return ledger_id, int(seq_text)


#: Proof files (``.ots``) copied alongside the mirror, by their
#: own basename, so an attestation's ``proof_path`` resolves here too.
WITNESS_ANCHOR_PROOFS_DIRNAME = "proofs"

#: The ONLY keys a mirror record carries (issue athenaeum#2040):
#: ``ledger_id``, ``seq``, ``line_hash`` and the attestations. Nothing
#: derived from a prompt -- no ``prompt_digest``, no ``raw_digest``, no
#: ``session``, no ``prompt_chars`` -- ever crosses into the pushed
#: knowledge repo. A short human utterance's digest is
#: dictionary-recoverable, which is the whole reason the witness ledger
#: lives outside the repo in the first place
#: (``docs/design/witness-ledger.md``, "Ledger").
MIRROR_RECORD_KEYS = ("ledger_id", "seq", "line_hash", "attestations")


def witness_anchors_dir(
    store: storage.StoreArg | None = None, *, wiki_root: storage.LegacyWikiRoot = None
) -> Path:
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    return storage.legacy_path(res, "wiki_root") / WITNESS_ANCHORS_DIRNAME


def witness_anchors_partition_path(
    store: storage.StoreArg | None,
    month: str,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> Path:
    return witness_anchors_dir(store, wiki_root=wiki_root) / "{}.jsonl".format(month)


def witness_anchor_proofs_dir(
    store: storage.StoreArg | None = None, *, wiki_root: storage.LegacyWikiRoot = None
) -> Path:
    return witness_anchors_dir(store, wiki_root=wiki_root) / WITNESS_ANCHOR_PROOFS_DIRNAME


@dataclass
class NightlyAnchorReport:
    """What one :func:`run_nightly_anchor` pass did. Partitions and
    subjects only -- never receipt or prompt content, the same
    no-plaintext rule :mod:`athenaeum.receipt_sealers`'s own reports
    follow.
    """

    anchored: list[str] = field(default_factory=list)
    imported: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    head_subject: str | None = None
    upgraded: list[str] = field(default_factory=list)
    mirrored: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchored": list(self.anchored),
            "imported": list(self.imported),
            "unchanged": list(self.unchanged),
            "head_subject": self.head_subject,
            "upgraded": list(self.upgraded),
            "mirrored": self.mirrored,
        }


def _upgrade_pending(ledger: Any, *, timeout: float, calendars: tuple[str, ...]) -> list[str]:
    """Upgrade every subject whose newest OpenTimestamps attestation in the
    witness ledger is still ``pending``, and return the subjects whose status
    changed.

    OpenTimestamps is ``pending`` from submission until its calendar's
    Bitcoin transaction confirms -- hours, routinely. Upgrading is
    therefore a nightly job rather than part of the anchoring pass that
    created the pending stamp. Status is LAST-WRITE-WINS per subject, so a
    subject already upgraded on an earlier run is not re-offered. Each
    upgrade attempt writes an ``anchor`` line (``op: "upgrade"``) even when
    the calendar still reports ``pending``: ``Ledger.anchor_head`` records
    every attempt.
    """
    latest: dict[str, Any] = {}
    for attestation in ledger.attestations():
        if attestation.source == "opentimestamps":
            latest[attestation.subject] = attestation
    upgraded: list[str] = []
    for subject, attestation in sorted(latest.items()):
        if attestation.status != "pending":
            continue
        results = ledger.anchor_head(
            ["opentimestamps"],
            subject=subject,
            upgrade=True,
            timeout=timeout,
            calendars=calendars,
        )
        if any(result.status != "pending" for result in results):
            upgraded.append(subject)
    return upgraded


def _mirror_record(line: Any, attestations: list[dict[str, Any]]) -> dict[str, Any]:
    """One mirror record for witness ``anchor`` *line*, carrying exactly
    :data:`MIRROR_RECORD_KEYS` and nothing else.
    """
    return {
        "ledger_id": line.ledger_id,
        "seq": line.seq,
        "line_hash": line.line_hash(),
        "attestations": attestations,
    }


def mirror_witness_anchors(
    ledger_dir: Path,
    store: storage.StoreArg | None = None,
    *,
    lock: Any,
    wiki_root: storage.LegacyWikiRoot = None,
) -> int:
    """Mirror every NEW witness ``anchor`` line into
    ``wiki/_witness_anchors/<YYYY-MM>.jsonl``, with its proof file copied
    under ``proofs/``. Returns how many records were written.

    **This is the only defence against deleting the whole ledger.**
    Everything else the witness design builds -- the hash chain,
    signatures, in-session anchors -- lives in files the same OS user can
    remove (``docs/design/witness-ledger.md``, "Security boundary",
    attack window (b)). These records leave the machine with the pushed
    knowledge repo, so a ledger that is gone can still be shown to have
    existed, up to the last mirrored ``seq``, with an attestation for
    when.

    **No plaintext and no prompt-derived field**, ever: a record carries
    exactly :data:`MIRROR_RECORD_KEYS`. Partition month comes from the
    anchor line's own ``ts``, so a record lands in the same month the
    anchor was made.

    Requires an ALREADY-ACQUIRED *lock*
    (:func:`athenaeum.receipt_sealers.require_lock`): this writes into the
    knowledge repo, which has exactly one appender at a time.
    Already-mirrored lines are identified by ``(ledger_id, seq)``, so a
    re-run mirrors nothing new.
    """
    from athenaeum.receipt_sealers import require_lock

    require_lock(lock)

    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    wiki_arg = _wiki_arg(res, wiki)
    existing: dict[str, set[tuple[str, int]]] = {}
    try:
        mirrored = dir_view(wiki).files.list(
            f"{WITNESS_ANCHORS_DIRNAME}/", recursive=False, pattern="*.jsonl"
        )
    except _LEDGER_READ_ERRORS:
        mirrored = []
    for meta in sorted(mirrored, key=lambda m: m.key.name):
        seen: set[tuple[str, int]] = set()
        raw_text = _read_ledger_text(wiki_arg, wiki / meta.key.name) or ""
        for raw_line in raw_text.splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                record = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                seen.add((str(record.get("ledger_id", "")), int(record.get("seq", -1))))
        existing[PurePosixPath(meta.key.name).stem] = seen

    ledger = _open_ledger(ledger_dir)
    proofs: dict[int, Any] = {
        att.ledger_seq: att for att in ledger.attestations() if att.ledger_seq is not None
    }
    written = 0
    for line in ledger.lines():
        if line.kind != "anchor":
            continue
        raw_att = line.extra.get("attestation")
        if not isinstance(raw_att, dict):
            continue
        month = str(line.ts)[:7]
        if (line.ledger_id, line.seq) in existing.get(month, set()):
            continue
        record = _mirror_record(line, [dict(raw_att)])
        path = witness_anchors_partition_path(wiki_arg, month)
        dir_view(wiki).files.append(
            path.relative_to(wiki).as_posix(),
            (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
        )
        existing.setdefault(month, set()).add((line.ledger_id, line.seq))
        _copy_proof(wiki_arg, proofs.get(line.seq))
        written += 1
    return written


def _copy_proof(
    store: storage.StoreArg | None,
    attestation: Any,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> None:
    """Copy one attestation's proof under ``_witness_anchors/proofs/``.

    The proof bytes come from the witness package (``Attestation.proof``)
    and are written by the BASENAME of the attestation's own recorded
    ``proof_path``, leaving that field untouched -- the attestation is
    evidence and is mirrored verbatim. An attestation with no proof (the
    stamp failed, or it is ``local-clock``, which has none) leaves the
    record itself perfectly valid.
    """
    if attestation is None or attestation.proof is None:
        return
    proof_path = attestation.proof_path
    if not isinstance(proof_path, str) or not proof_path:
        return
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    dest = witness_anchor_proofs_dir(_wiki_arg(res, wiki)) / PurePosixPath(proof_path).name
    try:
        dir_view(wiki).files.put(
            dest.relative_to(wiki).as_posix(), attestation.proof, mode=0o644
        )
    except _LEDGER_READ_ERRORS:
        return


def _anchored_sources(
    store: storage.StoreArg | None,
    month: str,
    digest: str,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> set[str]:
    """Which anchor SOURCES already hold a non-``failed`` attestation for
    *digest*, unioned across every record stored for it.

    Digest equality alone is not "already anchored" (Seer review on PR
    athenaeum#2185, finding 2). An offline pass records the mandatory
    ``local-clock`` stamp AND a ``status: "failed"`` OpenTimestamps
    attempt; keying the skip on the digest alone would then make the
    failure permanent — the partition would read as anchored forever and
    would never be offered to a calendar again, which is the opposite of
    what this module's own "the next pass retries" contract says.

    Unioned across records because evidence ACCUMULATES: a first pass may
    hold the local-clock stamp and a failed calendar attempt, and a later
    retry the calendar success. Either record alone is incomplete; together
    they cover both sources.
    """
    from athenaeum import receipt_sealers

    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    covered: set[str] = set()
    wiki = storage.legacy_path(res, "wiki_root")
    for record in receipt_sealers.iter_stored_anchors(_wiki_arg(res, wiki), month):
        if record.digest != digest:
            continue
        for att in record.attestations:
            if str(att.get("status", "")) != "failed":
                covered.add(str(att.get("source", "")))
    return covered


#: Line kinds that are not witness content for the nightly's "anything new to
#: bound?" gate, besides ``anchor`` itself. A signed anchor pass appends a
#: ``session-cert`` line for the anchoring session whenever its certificate
#: has expired (every 12 hours), so counting it as content would make every
#: nightly pass anchor again because the previous one did (athenaeum#3307).
_NOT_CONTENT_KINDS = frozenset({"session-cert"})


def _head_and_new_content(ledger: Any) -> tuple[str | None, bool]:
    """``(subject, has_new_content)`` for the current chain head.

    *has_new_content* is ``True`` when a NON-``anchor`` line exists whose
    ``seq`` is past the highest head seq any ``anchor`` line has ever
    committed to — i.e. there is witness content (a turn, a session close,
    a key rotation, a gap; not a ``session-cert``, see
    :data:`_NOT_CONTENT_KINDS`) that no anchor yet bounds. Measured against the
    anchored HEAD SEQ (:func:`witness_subject_seq`), not against "the newest
    anchor line": an anchor line for any other subject says nothing about
    any witness line.

    Why the nightly gates head anchoring on it (Seer review on PR
    athenaeum#2185, finding 1): anchoring is how a line is shown to have
    existed by some time, so with nothing appended since the last anchor
    there is nothing new to bound. Without the gate, a quiet day still
    produced an ``anchor`` line, a mirror record, a commit and a push
    carrying no information — and since anchoring itself appends lines, the
    head always *looks* different from the one anchored last night even when
    no session ever ran.
    """
    head: Any = None
    anchored_through: dict[str, int] = {}
    last_content: dict[str, int] = {}
    for line in ledger.lines():
        head = line
        if line.kind == "anchor":
            named = witness_subject_seq(line.extra.get("subject"))
            if named is not None and named[1] > anchored_through.get(named[0], -1):
                anchored_through[named[0]] = named[1]
        elif line.kind in _NOT_CONTENT_KINDS:
            continue
        elif line.seq > last_content.get(line.ledger_id, -1):
            last_content[line.ledger_id] = line.seq
    if head is None:
        return None, False
    subject = "witness:{}:{}".format(head.ledger_id, head.seq)
    new_content = last_content.get(head.ledger_id, -1) > anchored_through.get(
        head.ledger_id, -1
    )
    return subject, new_content


def run_nightly_anchor(
    ledger_dir: Path,
    store: storage.StoreArg | None = None,
    *,
    config: dict[str, Any] | None,
    lock: Any,
    wiki_root: storage.LegacyWikiRoot = None,
) -> NightlyAnchorReport:
    """The nightly anchoring pass (issue athenaeum#2040), and the body of
    ``athenaeum receipts anchor``.

    Under an ALREADY-ACQUIRED *lock*, in this order:

    1. **Receipt partitions.** Every partition that does not already hold
       a non-``failed`` attestation from every configured source for its
       current :func:`~athenaeum.receipt_sealers.partition_digest` is
       anchored once, through
       :class:`~athenaeum.receipt_sealers.AnchoringSealer`, which records
       the attestations (OpenTimestamps proof included) under
       ``_seals/anchors/``. A partition that has not changed and whose
       stamps all landed is left alone, so a re-run makes no new stamp; one
       whose calendar attempt FAILED is retried, because digest equality
       alone would make an offline night's failure permanent
       (:func:`_anchored_sources`).
    2. **The witness chain head**, once per pass, with the configured
       adapters, and only when there is new witness content to bound
       (:func:`_head_and_new_content`). Read after step 1, so a turn the
       (lock-free) hook appended while step 1 ran is covered; read ONCE,
       because anchoring appends ``anchor`` lines and therefore moves the
       head, and a loop that re-read it would chase its own tail forever.
    3. **Pending OpenTimestamps proofs** in the witness ledger are upgraded
       (:func:`_upgrade_pending`) when OpenTimestamps is configured -- the
       one place in athenaeum that turns a submitted stamp into a complete
       Bitcoin attestation.
    4. **The off-machine mirror** (:func:`mirror_witness_anchors`), LAST,
       so it carries this pass's own new anchor lines too.

    Never raises on a network failure: the witness package's timestamping
    degrades to a ``failed`` attestation, and ``local-clock`` cannot fail.
    It DOES raise :class:`~athenaeum.transcript_receipts.LockNotHeld` when
    *lock* is not acquired -- that is a programming error, not a runtime
    condition, and silently skipping the writes would hide it.
    """
    from athenaeum import receipt_sealers
    from athenaeum.config import (
        resolve_receipt_anchor_ots_calendars,
        resolve_receipt_anchor_timeout_seconds,
    )

    receipt_sealers.require_lock(lock)
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    wiki_arg = _wiki_arg(res, wiki)
    timeout = resolve_receipt_anchor_timeout_seconds(config)
    calendars = tuple(resolve_receipt_anchor_ots_calendars(config))
    anchorers = receipt_sealers.select_anchorers(config)
    sealer = receipt_sealers.AnchoringSealer(
        anchorers=anchorers,
        lock=lock,
        wiki_root=wiki,
        timeout=timeout,
    )
    report = NightlyAnchorReport()
    configured_sources = [getattr(a, "source", "") for a in anchorers]

    # 1. Receipt partitions.
    for month in receipt_sealers.iter_months(wiki_arg):
        partition = receipt_sealers.partition_path(wiki_arg, month)
        text = _read_ledger_text(wiki_arg, partition)
        if text is None:
            continue
        lines = text.splitlines()
        if not lines:
            continue
        digest = receipt_sealers.partition_digest(lines)
        covered = _anchored_sources(wiki_arg, month, digest)
        if covered and set(configured_sources) <= covered:
            report.unchanged.append(month)
            continue
        sealer.seal(partition, 1, len(lines), lines)
        report.anchored.append(month)

    # 2. The witness chain head, read HERE rather than at the top of the
    #    pass: the hook appends turns lock-free, so a turn that arrived
    #    while step 1 ran is covered by anchoring the head now. Read ONCE --
    #    anchoring appends lines and so moves the head. Skipped entirely when
    #    no non-anchor line was appended since the last anchor: there is
    #    then nothing new to bound.
    ledger = _open_ledger(ledger_dir)
    head_subject, new_content = _head_and_new_content(ledger)
    if head_subject is not None and new_content:
        ledger.anchor_head(
            configured_sources, subject=head_subject, timeout=timeout, calendars=calendars
        )
        report.head_subject = head_subject

    # 3. Pending OpenTimestamps proofs.
    if "opentimestamps" in configured_sources:
        report.upgraded.extend(_upgrade_pending(ledger, timeout=timeout, calendars=calendars))

    # 4. The off-machine mirror, last.
    report.mirrored = mirror_witness_anchors(ledger_dir, wiki_arg, lock=lock)
    return report
