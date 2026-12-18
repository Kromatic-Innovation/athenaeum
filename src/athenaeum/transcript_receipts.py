# SPDX-License-Identifier: Apache-2.0
"""Durable transcript-provenance receipts (issue athenaeum#753, Option A).

athenaeum#752 (``resolutions._transcript_authorizes_correct``) gates the resolver's
destructive ``correct_a``/``correct_b`` delete on whether the winning claim
traces to a genuine human utterance in the origin-session transcript, checked
LIVE at enact time via :func:`athenaeum.transcript_verify.classify_backfill_claim`.
That is the strongest available check, but the transcript is not durable (it
rolls off) and the check only runs while it still exists.

This module adds a **receipt**: a durable, no-plaintext record written at
INTAKE time (while the transcript is still checkable) that lets the gate
authorize a `correct_*` delete after roll-off, and lets it DETECT a transcript
edited after the receipt was written. It does not close the pre-receipt
forgery window (an agent that forges a transcript line before the nightly
intake pass gets the forgery minted as genuine) — see the module's "Known
limits" note and ``docs/design/conflict-resolution.md``.

**No plaintext, ever.** A receipt carries only digests, a channel, and origin
coordinates — never the claim text or the utterance text. Human utterances
are short, so a published digest is dictionary-attack-recoverable; this
module never recommends publishing receipts anywhere outside the knowledge
repo, and git history (the only tamper-evidence layer here — the operator
confirmed the remote cannot refuse force-push) is the log, not a seal.

**One shared claim/digest derivation.** :func:`member_claim_and_origin` is
the SAME function :func:`athenaeum.resolutions._member_origin_and_claim`
delegates to (moved here so the ledger module and the gate agree on what
"the claim" is without either importing the other's heavy module), and
:func:`memory_digest` is the ONE function both the intake-time writer and the
gate's receipt lookup call to turn a claim into its lookup key. If either
side ever derived the claim differently, every receipt would mismatch
silently and the feature would do nothing — this is why both paths route
through these two functions rather than each hashing its own copy.

**Storage.** ``wiki/_transcript_receipts/<YYYY-MM>.jsonl``, monthly
partitions, ``store.append_line_durable`` (``O_APPEND`` + fsync, torn
trailing line tolerated by every reader here) — the same shape as
:mod:`athenaeum.verdicts`. Mutating functions require an ALREADY-ACQUIRED
:class:`athenaeum.storage.runlock.RunLock`, exactly like :mod:`athenaeum.verdicts`'s
single-appender contract; see that module's docstring for why a second
independent ``RunLock(...).acquire()`` from within an already-locked run
would deadlock.

**The sealer seam (operator disposition 2026-10-09, occam session
8fa7ec4a).** Git history is a log, not a cryptographic seal — the knowledge
remote cannot refuse force-push. :class:`Sealer` is a small interface over a
contiguous range of just-appended receipt lines (``seal``) and a way to
check a previously-sealed range (``verify``). :data:`DEFAULT_SEALER` is
:class:`NoopSealer`: it records nothing beyond the ledger line itself. The
two deferred sealers — an operator-held signing key (issue athenaeum#2039)
and external timestamp anchoring (issue athenaeum#2040) — are meant to
implement this interface without this module changing at all.

Layering: L2 (domain/pipeline), mirroring :mod:`athenaeum.verdicts`. Imports
:mod:`athenaeum.storage.filestore`/:mod:`athenaeum.storage.filestore` (L0/L1),
:mod:`athenaeum.storage.runlock` (L0), :mod:`athenaeum.models` (L1, frontmatter
parsing), and :mod:`athenaeum.transcript_verify` (L1, the classification
primitive and its human/tool text extractors — imported, never
reimplemented). Deliberately does NOT import :mod:`athenaeum.resolutions`
(L-undeclared but heavy) to avoid a cycle; `resolutions.py` imports FROM
here instead.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from athenaeum import witness_attestation
from athenaeum.clock import now_iso
from athenaeum.config import (
    resolve_transcript_receipts_enabled,
    resolve_witness_attestation_enabled,
)
from athenaeum.models import AutoMemoryFile, parse_frontmatter
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    BackendKeyError,
    Resolved,
    RunLock,
    StoreArg,
    dir_view,
    local,
    merge_legacy,
    read_file,
)
from athenaeum.transcript_verify import (
    BackfillClassification,
    _is_human_record,
    _normalize,
    _parse_session_text,
    _user_authored_text,
    classify_backfill_claim,
    classify_backfill_records,
    default_projects_root,
)

log = logging.getLogger(__name__)

#: Receipt schema version, stamped on every entry. Bumped 1 -> 2 for issue
#: athenaeum#2158 (the ``witnessed`` channel + ``witness_*`` fields) — purely
#: additive: a v1 line on disk is NEVER rewritten, and :meth:`ReceiptEntry.
#: from_dict` tolerates every v1 line missing every new field (each defaults
#: to ``None``/``False``). The bump applies to every NEWLY WRITTEN receipt
#: from this point on, regardless of ``librarian.witness_attestation_enabled``
#: — see that resolver and ``TestGateFlagOffByteIdentical`` for why this does
#: not change the ``correct_*`` gate's decision when the flag is off.
SCHEMA_VERSION = 2

#: Directory (under ``wiki_root``) holding the monthly receipt partitions.
RECEIPTS_DIRNAME = "_transcript_receipts"


class TranscriptReceiptsError(RuntimeError):
    """Base class for receipt-ledger errors."""


class LockNotHeld(TranscriptReceiptsError):
    """Raised when a mutating call is made without an acquired :class:`RunLock`.

    Mirrors :mod:`athenaeum.verdicts`'s ``LockNotHeld`` — every writer in
    THIS module reuses :mod:`athenaeum.storage.runlock` rather than inventing a
    second lock; the caller must hold the SAME lock the CLI's mutating
    commands already take.
    """


def _require_lock(lock: RunLock) -> None:
    if not getattr(lock, "acquired", False):
        raise LockNotHeld(
            "transcript_receipts: mutating call made without an acquired "
            "RunLock — every writer in this module reuses "
            "athenaeum.storage.runlock.RunLock rather than inventing a second lock "
            "(issue athenaeum#753)."
        )


# ---------------------------------------------------------------------------
# Shared claim derivation + digest (addendum item 2)
# ---------------------------------------------------------------------------


def member_claim_and_origin(path: Path) -> tuple[str, str | None, int | None, str]:
    """Read ``(origin_scope, origin_session_id, origin_turn, claim)`` from a member file.

    THE shared derivation :func:`athenaeum.resolutions._member_origin_and_claim`
    delegates to — moved here (issue athenaeum#753 addendum item 2) so the
    intake-time receipt writer and the enact-time gate compute the claim
    identically without either module importing the other's heavier one.
    Reads raw frontmatter directly (no full ``AutoMemoryFile`` discovery pass
    needed for a single known path); falls back to the body text for the
    claim, then to the frontmatter ``name``/``description``. Best-effort: an
    unreadable file returns empty/None fields rather than raising — the
    caller treats that as "cannot verify" (escalate).

    ``origin_scope`` is NEVER stored in frontmatter — it is always the
    member's PARENT DIRECTORY name (``raw/auto-memory/<scope>/<file>.md``).
    """
    origin_scope = path.parent.name
    try:
        data = read_file(path)
        text = None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
        return origin_scope, None, None, ""
    if text is None:
        return origin_scope, None, None, ""
    meta, body = parse_frontmatter(text)
    meta = meta if isinstance(meta, dict) else {}
    origin_session_id = meta.get("originSessionId")
    origin_session_id = str(origin_session_id) if origin_session_id is not None else None
    origin_turn_raw = meta.get("originTurn")
    origin_turn: int | None
    try:
        origin_turn = int(cast(str, origin_turn_raw)) if origin_turn_raw is not None else None
    except (TypeError, ValueError):
        origin_turn = None
    claim = body.strip()
    if not claim:
        name = meta.get("name")
        description = meta.get("description")
        claim = str(description or name or "")
    return origin_scope, origin_session_id, origin_turn, claim


def memory_digest(claim: str) -> str:
    """SHA-256 hex digest of a claim's text — THE shared lookup key.

    Both the intake-time writer (:func:`write_receipt_for_origin`) and the
    enact-time gate's receipt lookup (``resolutions._transcript_authorizes_correct``,
    via :func:`classify_for_correct_gate`) call this SAME function over the
    SAME claim text (from :func:`member_claim_and_origin`) — issue
    athenaeum#753 addendum item 2's guard against silent, divergent hashing.
    Raw claim text (no whitespace normalization): an edited memory produces
    a different digest and therefore invalidates its old receipt, which is
    the intended behaviour.
    """
    return hashlib.sha256(claim.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Sealer seam (operator disposition: build the seam now, sealers later)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SealRecord:
    """What a :class:`Sealer` produced for one appended range. Opaque to this module."""

    sealer: str
    detail: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class Sealer(Protocol):
    """A seam over the receipt ledger: seal a contiguous range, verify a seal.

    Issues athenaeum#2039 (operator-held signing key) and athenaeum#2040
    (external timestamp anchoring) implement this Protocol WITHOUT touching
    this module. ``seal`` is called once per contiguous range of raw JSONL
    lines just appended to one partition; ``verify`` re-checks a
    previously-produced :class:`SealRecord` against that same range.
    """

    def seal(
        self, partition_path: Path, start_line: int, end_line: int, lines: list[str]
    ) -> SealRecord | None: ...

    def verify(
        self, partition_path: Path, start_line: int, end_line: int, seal: SealRecord | None
    ) -> bool: ...


class NoopSealer:
    """Default :class:`Sealer`: records nothing beyond the ledger line itself.

    ``seal`` returns ``None`` (no :class:`SealRecord` is produced or stored
    anywhere) and ``verify`` trivially accepts a ``None`` seal — git history
    of the knowledge repo is the only tamper-evidence layer with this sealer,
    per the operator's 2026-10-09 disposition (the remote cannot refuse
    force-push, so that history is a log, not a cryptographic guarantee).
    """

    name = "noop"

    def seal(
        self, partition_path: Path, start_line: int, end_line: int, lines: list[str]
    ) -> SealRecord | None:
        del partition_path, start_line, end_line, lines
        return None

    def verify(
        self, partition_path: Path, start_line: int, end_line: int, seal: SealRecord | None
    ) -> bool:
        del partition_path, start_line, end_line
        return seal is None


#: The seam's default. Pass a different :class:`Sealer` (athenaeum#2039/#2040)
#: to :func:`append_receipt` to change sealing behavior — selection logic
#: lives OUTSIDE this module, never hard-coded here.
DEFAULT_SEALER: Sealer = NoopSealer()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


@dataclass
class ReceiptEntry:
    """One intake-time transcript-verification receipt (issue athenaeum#753).

    NO PLAINTEXT: every field is either a digest, an origin coordinate, or a
    channel label. Never the claim text, never the utterance text.

    **Schema v2 (issue athenaeum#2158, additive).** The ``witness_*``/
    ``transcript_*`` fields below are new and all default to ``None`` — a
    v1 line on disk (written before this issue) has none of them, and
    :meth:`from_dict` reconstructs it with every one ``None``, which is
    indistinguishable from a v2 line that simply never attempted
    attestation (e.g. a non-``user-stated`` channel). ``witness_miss`` is
    one of :data:`athenaeum.witness_attestation.MISS_REASONS` (with its
    ``:``-suffixed variants) when the channel is ``"user-stated"`` and
    attestation was attempted; ``None`` on an ordinary ``"witnessed"`` hit
    and on every channel attestation never looks at.

    **Signature verification (issue athenaeum#2333, additive within v2 —
    no schema bump).** ``witness_strength_verified`` and
    ``witness_anchor_source`` are two MORE additive fields, same
    treatment: absent (``None``) on a v1 receipt, and on any receipt
    attestation never attempted. ``witness_strength`` keeps its ORIGINAL,
    self-asserted meaning unchanged (``line.key.strength``, unverified);
    ``witness_strength_verified`` is the new, verified figure, and
    ``witness_anchored`` is likewise preserved unchanged for compatibility
    — ``witness_anchor_source`` is the new field that tells a consumer
    whether that ``True`` means anything (``"local-clock"`` means no, see
    :mod:`athenaeum.witness_attestation`). A receipt's ``witness_miss`` can
    now be set to ``"witness-strength-mismatch:<claimed>"`` on a
    ``"witnessed"`` (hit) receipt, not only on an unwitnessed one — see
    :class:`athenaeum.witness_attestation.AttestationOutcome`'s own
    docstring for why that is additive rather than a behaviour change.

    **Paste marker (athenaeum#2770, additive).** ``witness_paste`` is one
    more additive field, same treatment: ``"detected"`` when the attested
    ledger line had a ``pasted`` segment, else ``None`` (also on a receipt
    written before the field existed). ``None`` does not mean typed; see
    :class:`athenaeum.witness_attestation.AttestationOutcome`.
    """

    origin_scope: str
    memory_digest: str
    channel: str
    origin_session_id: str | None = None
    origin_turn: int | None = None
    utterance_digest: str = ""
    transcript_prefix_digest: str = ""
    transcript_line_count: int = 0
    recorded_at: str = ""
    schema_version: int = SCHEMA_VERSION
    witness_tag: str | None = None
    witness_ref: str | None = None
    witness_strength: str | None = None
    witness_anchored: bool | None = None
    witness_miss: str | None = None
    transcript_origin: str | None = None
    transcript_entrypoint: str | None = None
    witness_strength_verified: str | None = None
    witness_anchor_source: str | None = None
    witness_paste: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin_scope": self.origin_scope,
            "memory_digest": self.memory_digest,
            "channel": self.channel,
            "origin_session_id": self.origin_session_id,
            "origin_turn": self.origin_turn,
            "utterance_digest": self.utterance_digest,
            "transcript_prefix_digest": self.transcript_prefix_digest,
            "transcript_line_count": self.transcript_line_count,
            "recorded_at": self.recorded_at,
            "schema_version": self.schema_version,
            "witness_tag": self.witness_tag,
            "witness_ref": self.witness_ref,
            "witness_strength": self.witness_strength,
            "witness_anchored": self.witness_anchored,
            "witness_miss": self.witness_miss,
            "transcript_origin": self.transcript_origin,
            "transcript_entrypoint": self.transcript_entrypoint,
            "witness_strength_verified": self.witness_strength_verified,
            "witness_anchor_source": self.witness_anchor_source,
            "witness_paste": self.witness_paste,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ReceiptEntry:
        return cls(
            origin_scope=str(d.get("origin_scope", "")),
            memory_digest=str(d.get("memory_digest", "")),
            channel=str(d.get("channel", "")),
            origin_session_id=d.get("origin_session_id"),
            origin_turn=d.get("origin_turn"),
            utterance_digest=str(d.get("utterance_digest", "")),
            transcript_prefix_digest=str(d.get("transcript_prefix_digest", "")),
            transcript_line_count=int(d.get("transcript_line_count", 0) or 0),
            witness_tag=d.get("witness_tag"),
            witness_ref=d.get("witness_ref"),
            witness_strength=d.get("witness_strength"),
            witness_anchored=d.get("witness_anchored"),
            witness_miss=d.get("witness_miss"),
            transcript_origin=d.get("transcript_origin"),
            transcript_entrypoint=d.get("transcript_entrypoint"),
            witness_strength_verified=d.get("witness_strength_verified"),
            witness_anchor_source=d.get("witness_anchor_source"),
            witness_paste=d.get("witness_paste"),
            recorded_at=str(d.get("recorded_at", "")),
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
        )


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


#: Default of a parameter that has no default of its own; an explicit ``None`` is a value.
_MISSING: Any = object()


def ledger_wiki_arg(res: Resolved, wiki: Path) -> StoreArg:
    """What a caller that resolved its wiki to *res* (directory *wiki*) hands a sibling
    ledger function (athenaeum#3919).

    The store, when *res* names its default wiki: the sibling reads the same directory
    from it and the call crosses no path seam. A surface's root is not the store's wiki
    directory, and the store alone would drop that location, so the directory stays
    what is passed.
    """
    if res.location in (None, DEFAULT_ADAPTER_NAME):
        return res.store
    return wiki


def ledger_dir(store: StoreArg | None = None, *, wiki_root: StoreArg | None = None) -> Path:
    res = merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_root = res.store.directory("wiki", location=res.location)
    return Path(wiki_root) / RECEIPTS_DIRNAME


def partition_path(
    store: StoreArg | None = None,
    month: str = _MISSING,
    *,
    wiki_root: StoreArg | None = None,
) -> Path:
    """Live partition path for ``month`` (``"YYYY-MM"``)."""
    if month is _MISSING:
        raise TypeError("partition_path() missing required argument: 'month'")
    return ledger_dir(store, wiki_root=wiki_root) / f"{month}.jsonl"


#: What a degrading ledger read swallows: the old ``OSError`` plus the storage
#: refusals for a name or location it will not read.
_LEDGER_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)


def read_ledger_bytes(
    store: StoreArg | None = None,
    name: str = _MISSING,
    *,
    wiki_root: StoreArg | None = None,
) -> bytes | None:
    """The ledger file *name* (relative to *wiki_root*) as bytes.

    ``None`` when there is no such file or it cannot be read. The receipts ledger is
    sealed by PHYSICAL line range, so it is read and appended through the
    directory view's ``files`` door (byte-exact), never a screened store write.
    """
    if name is _MISSING:
        raise TypeError("read_ledger_bytes() missing required argument: 'name'")
    if store is None and wiki_root is None:
        raise TypeError("a store is required (athenaeum#3940)")
    try:
        res = merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    except TypeError:  # an unusable store argument reads as an unreadable ledger
        return None
    wiki_root = res.store.directory("wiki", location=res.location)
    try:
        return dir_view(wiki_root).files.read(name)
    except _LEDGER_READ_ERRORS:
        return None


def list_ledger_names(
    store: StoreArg | None = None,
    dirname: str = _MISSING,
    *,
    wiki_root: StoreArg | None = None,
) -> list[str]:
    """Names (relative to *wiki_root*) of the ``*.jsonl`` files directly in *dirname*, sorted."""
    if dirname is _MISSING:
        raise TypeError("list_ledger_names() missing required argument: 'dirname'")
    if store is None and wiki_root is None:
        raise TypeError("a store is required (athenaeum#3940)")
    try:
        res = merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    except TypeError:  # an unusable store argument lists as an unreadable ledger
        return []
    wiki_root = res.store.directory("wiki", location=res.location)
    try:
        metas = dir_view(wiki_root).files.list(f"{dirname}/", recursive=False, pattern="*.jsonl")
    except _LEDGER_READ_ERRORS:
        return []
    return sorted(meta.key.name for meta in metas)


def append_ledger_bytes(wiki_root: StoreArg, name: str, data: bytes) -> None:
    """Append *data* to the ledger file *name* exactly as given, durably (``0644`` when new)."""
    res = merge_legacy(wiki_root, kind="wiki_root")
    dir_view(res.store.directory("wiki", location=res.location)).files.append(name, data)


def _read_jsonl_tolerant(wiki_root: StoreArg, name: str) -> list[dict[str, Any]]:
    raw = read_ledger_bytes(wiki_root, name)
    if raw is None:
        return []
    return _parse_jsonl_text(raw.decode("utf-8"))


def _parse_jsonl_text(raw_text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if isinstance(record, dict):
            out.append(record)
    return out


# ---------------------------------------------------------------------------
# Transcript prefix digest (resumed-session-safe tamper detection)
# ---------------------------------------------------------------------------


def _complete_lines(raw: bytes) -> list[bytes]:
    """Split *raw* on ``b"\\n"`` and drop the final element.

    Counts only COMPLETE, newline-terminated lines: if the file ends with a
    trailing ``\\n`` the split's last element is an empty string and is
    dropped; if the file was torn mid-write the last element is a partial
    line and is ALSO dropped (it may be re-completed on the next flush, and
    counting it now would make a correctly-resumed session look "modified"
    the moment the torn line finishes writing).
    """
    return raw.split(b"\n")[:-1]


def compute_transcript_prefix(path: Path) -> tuple[str, int] | None:
    """``(digest, line_count)`` over every complete line in *path* right now.

    ``digest`` is a SHA-256 of the complete lines joined by ``b"\\n"``.
    Returns ``None`` when *path* does not exist or cannot be read — the
    caller treats that as "no receipt" (never minted from absence).
    """
    try:
        raw = local.export(path).read()
    except OSError:
        return None
    lines = _complete_lines(raw)
    digest = hashlib.sha256(b"\n".join(lines)).hexdigest()
    return digest, len(lines)


def prefix_matches_receipt(path: Path, receipt: ReceiptEntry) -> bool:
    """True iff *path*'s first ``receipt.transcript_line_count`` complete
    lines still hash to ``receipt.transcript_prefix_digest``.

    A session RESUMED (lines appended after the receipt was written) still
    matches — only the first N lines are re-hashed, and appended lines never
    touch the prefix. A transcript with FEWER complete lines than the
    receipt recorded (truncated) counts as a mismatch, same as an edited
    line: the caller cannot re-derive the original prefix to confirm it, so
    refusing is the safe read.
    """
    try:
        raw = local.export(path).read()
    except OSError:
        return False
    return _prefix_matches_lines(_complete_lines(raw), receipt)


def _prefix_matches_lines(lines: list[bytes], receipt: ReceiptEntry) -> bool:
    """:func:`prefix_matches_receipt` over already-split complete *lines*."""
    if len(lines) < receipt.transcript_line_count:
        return False
    prefix = lines[: receipt.transcript_line_count]
    digest = hashlib.sha256(b"\n".join(prefix)).hexdigest()
    return digest == receipt.transcript_prefix_digest


@dataclass(frozen=True)
class _TranscriptSnapshot:
    """One read of a transcript: complete lines (prefix digest) + parsed records."""

    lines: list[bytes]
    records: list[object]


def _read_transcript(path: Path) -> _TranscriptSnapshot | None:
    """Read *path* ONCE; ``None`` when it cannot be read (athenaeum#2048)."""
    try:
        raw = local.export(path).read()
    except OSError:
        return None
    try:
        records = _parse_session_text(raw.decode("utf-8"))
    except UnicodeDecodeError:
        records = []  # same as _iter_session_records on undecodable text
    return _TranscriptSnapshot(_complete_lines(raw), records)


#: Transcript snapshots a :class:`ReceiptRun` keeps for memories that share a
#: session; small so a run over thousands of memories never holds them all.
_TRANSCRIPT_CACHE_SIZE = 8


class ReceiptRun:
    """Per-run state for the writer (athenaeum#2048): one ledger read, cached transcripts.

    Loads every receipt partition ONCE (a single ``read_bytes`` each) into an
    index keyed by ``(origin_scope, memory_digest)``, plus the append
    idempotency-key set and each partition's physical line count, then keeps
    all three current as :func:`append_receipt` appends. Valid because the
    caller holds the :class:`RunLock` for the whole run (single appender), so
    nothing else changes the ledger underneath it. Also keeps a few recent
    transcript snapshots so memories sharing a session read it once.

    Assumes this run is the only appender to every ledger partition: a future
    sealer that also appended mid-run would skew the cached line counts and
    therefore the seal ranges.

    **Witness attestation (issue athenaeum#2158).** Mirrors this same
    "build once, hold for the run" shape: ``witness_attestation_enabled``
    is resolved once from *config*, and — only when it resolves ``True`` —
    :attr:`attestation_index` is built once via :meth:`athenaeum.
    witness_attestation.AttestationIndex.load`. With the flag off (or
    *config* omitted, the historical default), :attr:`attestation_index`
    stays ``None`` and the witness ledger directory is never even
    resolved, let alone read — zero added I/O on the flag-off path.

    **Signature verification (issue athenaeum#2333).** The SAME *config*
    is threaded into :meth:`~athenaeum.witness_attestation.
    AttestationIndex.load`, which resolves ``librarian.witness.keys`` from
    it — one config dict, one read, no second resolution path to drift
    from this one.
    """

    def __init__(self, wiki_root: StoreArg, *, config: dict[str, Any] | None = None) -> None:
        res = merge_legacy(wiki_root, kind="wiki_root")
        self.wiki_root = res.store.directory("wiki", location=res.location)
        wiki = ledger_wiki_arg(res, self.wiki_root)
        self._by_digest: dict[tuple[str, str], list[ReceiptEntry]] = {}
        self._keys: set[tuple[Any, ...]] = set()
        self._line_counts: dict[Path, int] = {}
        self._transcripts: OrderedDict[Path, _TranscriptSnapshot | None] = OrderedDict()
        self.witness_attestation_enabled = resolve_witness_attestation_enabled(config)
        self.attestation_index: witness_attestation.AttestationIndex | None = None
        if self.witness_attestation_enabled:
            self.attestation_index = witness_attestation.AttestationIndex.load(
                witness_attestation.resolve_default_witness_dir(), config=config
            )
        for name in list_ledger_names(wiki, RECEIPTS_DIRNAME):
            raw = read_ledger_bytes(wiki, name)
            if raw is None:
                continue
            self._line_counts[self.wiki_root / name] = len(_complete_lines(raw))
            for record in _parse_jsonl_text(raw.decode("utf-8", errors="replace")):
                self._index(ReceiptEntry.from_dict(record))

    @staticmethod
    def _key(e: ReceiptEntry) -> tuple[Any, ...]:
        return (
            e.origin_scope,
            e.memory_digest,
            e.channel,
            e.origin_session_id,
            e.origin_turn,
            e.transcript_prefix_digest,
            e.transcript_line_count,
        )

    def _index(self, e: ReceiptEntry) -> None:
        self._by_digest.setdefault((e.origin_scope, e.memory_digest), []).append(e)
        self._keys.add(self._key(e))

    def has(self, entry: ReceiptEntry) -> bool:
        return self._key(entry) in self._keys

    def record_append(self, entry: ReceiptEntry, path: Path) -> int:
        """Index a just-appended *entry*; returns *path*'s new physical line count."""
        self._index(entry)
        self._line_counts[path] = self._line_counts.get(path, 0) + 1
        return self._line_counts[path]

    def lookup(
        self, origin_scope: str, digest: str, *, origin_session_id: str | None = None
    ) -> ReceiptEntry | None:
        """Indexed :func:`lookup_receipt` (same selection rules)."""
        candidates = list(self._by_digest.get((origin_scope, digest), ()))
        if origin_session_id is not None:
            candidates = [r for r in candidates if r.origin_session_id == origin_session_id]
        if not candidates:
            return None
        candidates.sort(key=lambda r: r.recorded_at)
        return candidates[-1]

    def transcript(self, path: Path) -> _TranscriptSnapshot | None:
        if path in self._transcripts:
            self._transcripts.move_to_end(path)
            return self._transcripts[path]
        snap = _read_transcript(path)
        self._transcripts[path] = snap
        if len(self._transcripts) > _TRANSCRIPT_CACHE_SIZE:
            self._transcripts.popitem(last=False)
        return snap


# ---------------------------------------------------------------------------
# Writer — append (single-appender enforced via RunLock)
# ---------------------------------------------------------------------------


def append_receipt(
    wiki_root: StoreArg,
    entry: ReceiptEntry,
    *,
    lock: RunLock,
    sealer: Sealer = DEFAULT_SEALER,
    run: ReceiptRun | None = None,
) -> Path:
    """Append *entry* to its month's partition. Returns the partition path.

    Requires an ALREADY-ACQUIRED ``lock`` — raises :class:`LockNotHeld`
    otherwise. Idempotent: if an entry with the SAME
    ``(origin_scope, memory_digest, channel, origin_session_id, origin_turn,
    transcript_prefix_digest, transcript_line_count)`` already exists in any
    partition, nothing is written and the existing partition path is
    returned — a re-run of the same intake pass never duplicates a line.

    This function trusts its caller to have already verified *entry* is
    safe to append — it is NOT where tamper detection happens.
    :func:`write_receipt_for_origin` is the one caller, and it refuses to
    build or pass an *entry* at all when an EXISTING receipt for the same
    ``(origin_scope, memory_digest)`` no longer matches the live transcript
    (see that function's docstring) — appending a fresh, differently-keyed
    receipt in that situation would mint a new, legitimate-looking prefix
    over tampered content and LAUNDER the mismatch away on the very next
    run. This function's own idempotency key therefore only needs to stop
    identical re-writes, not detect tampering.
    """
    _require_lock(lock)
    month = entry.recorded_at[:7] if entry.recorded_at else now_iso()[:7]
    res = merge_legacy(wiki_root, kind="wiki_root")
    wiki = ledger_wiki_arg(res, res.store.directory("wiki", location=res.location))
    path = partition_path(wiki, month)

    if run is None:
        run = ReceiptRun(wiki)
    if run.has(entry):
        return path

    line = json.dumps(entry.to_dict(), separators=(",", ":")) + "\n"
    append_ledger_bytes(wiki, f"{RECEIPTS_DIRNAME}/{month}.jsonl", line.encode("utf-8"))
    # The physical (newline-terminated) line count of our own just-appended
    # range, tracked in the run index so no re-read of the partition is needed
    # (athenaeum#2048). Deliberately a PHYSICAL count, not parsed records: a
    # torn or hand-edited earlier line would undercount parsed records.
    current_count = run.record_append(entry, path)

    try:
        sealer.seal(path, current_count, current_count, [line.rstrip("\n")])
    except Exception as exc:  # noqa: BLE001 — a sealer must never break intake.
        log.warning("transcript_receipts: sealer %r failed (non-fatal): %s", sealer, exc)

    return path



# ---------------------------------------------------------------------------
# Reader — all partitions, lookup by (origin_scope, memory_digest)
# ---------------------------------------------------------------------------


def iter_receipts(
    store: StoreArg | None = None, *, wiki_root: StoreArg | None = None
) -> list[ReceiptEntry]:
    """Every receipt across every monthly partition."""
    res = merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = ledger_wiki_arg(res, res.store.directory("wiki", location=res.location))
    out: list[ReceiptEntry] = []
    for name in list_ledger_names(wiki, RECEIPTS_DIRNAME):
        for record in _read_jsonl_tolerant(wiki, name):
            out.append(ReceiptEntry.from_dict(record))
    return out


def lookup_receipt(
    wiki_root: StoreArg,
    origin_scope: str,
    digest: str,
    *,
    origin_session_id: str | None = None,
) -> ReceiptEntry | None:
    """The most recently recorded receipt for ``(origin_scope, digest)``, or ``None``.

    Looked up by ``(origin_scope, memory_digest)`` — NEVER by frontmatter
    ``originSessionId`` (issue athenaeum#753 addendum item 1), so a member
    whose session was only ever RECOVERED (never written to frontmatter —
    issue athenaeum#2038's gap) can still be found when the caller passes
    ``origin_session_id=None``.

    When the caller DOES have a frontmatter session (``origin_session_id``
    is not ``None``), candidates are filtered to receipts recorded against
    that EXACT session — a receipt minted for a different session must
    never authorize a member that names this one, even if both happen to
    share a ``memory_digest`` (two members with byte-identical claim text
    in the same scope, originating from different sessions).
    """
    candidates = [
        r
        for r in iter_receipts(wiki_root)
        if r.origin_scope == origin_scope and r.memory_digest == digest
    ]
    if origin_session_id is not None:
        candidates = [r for r in candidates if r.origin_session_id == origin_session_id]
    if not candidates:
        return None
    candidates.sort(key=lambda r: r.recorded_at)
    return candidates[-1]


# ---------------------------------------------------------------------------
# Writer entrypoint — one memory, called from intake (issue athenaeum#753)
# ---------------------------------------------------------------------------


def _matching_human_utterance(records: list[object], claim: str) -> object | None:
    """The first human-authored RECORD whose text's normalized form contains
    *claim*'s normalized form, or ``None``.

    Reuses :func:`athenaeum.transcript_verify._is_human_record` (issue
    athenaeum#2146 — excludes task-notification/peer/isMeta/legacy-wrapper
    records, the same gate :func:`~athenaeum.transcript_verify._user_authored_text`
    and :func:`~athenaeum.transcript_verify.verify_user_stated` use),
    :func:`~athenaeum.transcript_verify._user_authored_text`, and
    :func:`~athenaeum.transcript_verify._normalize` — imported, not
    reimplemented (issue athenaeum#753 candidate AC).

    **Returns the matched RECORD, not only its normalized text** (issue
    athenaeum#2158 — its single caller, :func:`write_receipt_for_origin`,
    needs the record's own ``promptId``/``origin``/``promptSource``/
    ``isSidechain`` fields for the witness-ledger attestation lookup, which
    the normalized text alone cannot provide). The one existing caller
    re-derives the SAME normalized text via
    ``_normalize(_user_authored_text(matched))`` — byte-identical to this
    function's old return value.
    """
    needle = _normalize(claim)
    if not needle:
        return None
    for record in records:
        if not _is_human_record(record):
            continue
        text = _user_authored_text(record)
        if text and needle in _normalize(text):
            return record
    return None


def attest_user_stated_records(
    records: list[object],
    *,
    origin_session_id: str,
    claim: str,
    index: witness_attestation.AttestationIndex | None,
) -> tuple[witness_attestation.AttestationOutcome | None, str, str | None]:
    """Attest a ``"user-stated"`` classification against the witness ledger.

    Issue athenaeum#2158 ran this inline in :func:`write_receipt_for_origin`;
    issue athenaeum#2159 needs the identical lookup from
    :func:`athenaeum.repair.backfill_sources`, whose witnessed branch must
    agree with intake's or the two writers would disagree about which claims
    are witnessed. Extracted rather than copied for exactly that reason, and
    it is a pure function over already-read *records* — the CALLER owns the
    single transcript read (the athenaeum#2048 read budget).

    Returns ``(outcome, utterance_digest, transcript_origin_kind)``:

    * ``(None, "", None)`` when no human-authored record matches *claim* —
      which is the pre-athenaeum#2158 state of the world, so a caller writes
      its receipt (or its ``user:`` rewrite) exactly as it did before.
    * otherwise the :class:`~athenaeum.witness_attestation.AttestationOutcome`
      (``hit`` or a ``miss_reason``), the matched utterance's digest, and the
      record's ``origin.kind`` when it carries one.

    Every attestation input is read straight off the matched RECORD — never
    from the claim or the utterance text — and *index* is ``None`` exactly
    when ``librarian.witness_attestation_enabled`` resolves off, which is the
    only way to reach the ``"flag-off"`` outcome and costs no I/O.
    """
    matched_record = _matching_human_utterance(records, claim)
    if matched_record is None:
        return None, "", None
    matched_text = _normalize(_user_authored_text(matched_record))
    utterance_digest = hashlib.sha256(matched_text.encode("utf-8")).hexdigest()

    prompt_id: str | None = None
    transcript_origin_kind: str | None = None
    transcript_prompt_source: str | None = None
    transcript_is_sidechain = False
    if isinstance(matched_record, dict):
        raw_prompt_id = matched_record.get("promptId")
        prompt_id = str(raw_prompt_id) if raw_prompt_id else None
        origin = matched_record.get("origin")
        if isinstance(origin, dict):
            raw_origin_kind = origin.get("kind")
            if isinstance(raw_origin_kind, str):
                transcript_origin_kind = raw_origin_kind
        raw_prompt_source = matched_record.get("promptSource")
        if isinstance(raw_prompt_source, str):
            transcript_prompt_source = raw_prompt_source
        transcript_is_sidechain = bool(matched_record.get("isSidechain"))

    outcome = witness_attestation.attest(
        index,
        prompt_id=prompt_id,
        origin_session_id=origin_session_id,
        claim=claim,
        utterance_digest=utterance_digest,
        matched_record_text=_user_authored_text(matched_record),
        transcript_origin_kind=transcript_origin_kind,
        transcript_prompt_source=transcript_prompt_source,
        transcript_is_sidechain=transcript_is_sidechain,
    )
    return outcome, utterance_digest, transcript_origin_kind


def write_receipt_for_origin(
    wiki_root: StoreArg,
    *,
    origin_scope: str,
    origin_session_id: str | None,
    origin_turn: int | None,
    claim: str,
    projects_root: Path | None,
    lock: RunLock,
    sealer: Sealer = DEFAULT_SEALER,
    now: str | None = None,
    run: ReceiptRun | None = None,
) -> ReceiptEntry | None:
    """Classify *claim* against its origin transcript and append a receipt.

    Writes NOTHING when the transcript is absent/rolled off — a receipt is
    never minted from absence (``classify_backfill_claim`` returning
    ``"unavailable"``), and nothing when ``origin_session_id`` is unset.

    **Anti-laundering check (run BEFORE any classification).** If a receipt
    already exists for ``(origin_scope, memory_digest(claim), origin_session_id)``,
    its recorded transcript prefix is checked against the LIVE transcript
    FIRST. If it no longer matches, this function refuses to write anything
    and returns ``None`` — it does NOT reclassify and mint a fresh receipt
    over the tampered content. Without this check, a transcript edited
    between two nightly runs would get a brand-new, legitimate-looking
    prefix on the second run (over the tampered file), which would silently
    REPLACE the "latest receipt wins" tamper signal the gate relies on —
    the mismatch would be visible for exactly one night and then laundered
    away. Only when the existing receipt's prefix still verifies (including
    the ordinary "session resumed, more lines appended" case) does this
    function go on to reclassify and, if anything changed, append a
    successor — which is itself always checked by the SAME prefix
    verification before being trusted.

    **No re-minting for an unchanged utterance (athenaeum#2048).** When the
    existing receipt's prefix verified and the reclassification yields the
    SAME ``channel`` and ``utterance_digest``, nothing is appended and the
    existing receipt is returned: a resumed session that only grew elsewhere
    would otherwise accrete one line per night. The old receipt stays
    sufficient — its prefix still verifies against the grown transcript, which
    is all the gate checks. A changed utterance (or channel) mints a successor.

    Otherwise appends exactly one receipt (idempotent — see
    :func:`append_receipt`) carrying the classified ``channel`` (one of
    ``"user-stated"``, ``"agent-observed"``, ``"inferred"``, or — issue
    athenaeum#2158 — ``"witnessed"`` when a ``"user-stated"`` claim
    additionally attested against the witness ledger) and returns it.

    *run* is the per-run :class:`ReceiptRun` (ledger index + transcript cache);
    ``None`` builds a throwaway one. The transcript is read once per call.
    """
    if not origin_session_id:
        return None
    transcript_path = transcript_path_for(
        origin_scope, origin_session_id, projects_root=projects_root
    )
    digest = memory_digest(claim)
    wiki: StoreArg | None = None
    if run is None:
        res = merge_legacy(wiki_root, kind="wiki_root")
        wiki = ledger_wiki_arg(res, res.store.directory("wiki", location=res.location))
        run = ReceiptRun(wiki)

    existing = run.lookup(origin_scope, digest, origin_session_id=origin_session_id)
    if not local.probe(transcript_path).is_file:
        # Absent/rolled off: never mint from absence; an existing receipt stands.
        return existing
    snap = run.transcript(transcript_path)  # None: present but unreadable
    if existing is not None and (snap is None or not _prefix_matches_lines(snap.lines, existing)):
        log.warning(
            "transcript_receipts: transcript-modified for %s/%s since the "
            "last receipt — refusing to write a new one (issue athenaeum#753)",
            origin_scope,
            origin_session_id,
        )
        return None
    if snap is None:
        return existing
    # Prefix still verifies (or no receipt yet) — identical, or a resumed
    # session with more lines appended: safe to reclassify and consider a
    # successor.

    classification: BackfillClassification = classify_backfill_records(
        snap.records, origin_session_id, origin_turn, claim=claim
    )
    if classification.channel == "unavailable":
        return existing

    utterance_digest = ""
    final_channel = classification.channel
    transcript_origin_kind: str | None = None
    witness_outcome: witness_attestation.AttestationOutcome | None = None
    if classification.channel == "user-stated":
        witness_outcome, utterance_digest, transcript_origin_kind = (
            attest_user_stated_records(
                snap.records,
                origin_session_id=origin_session_id,
                claim=claim,
                index=run.attestation_index,
            )
        )
        if witness_outcome is not None and witness_outcome.hit:
            final_channel = "witnessed"

    if (
        existing is not None
        and existing.channel == final_channel
        and existing.utterance_digest == utterance_digest
    ):
        return existing

    entry = ReceiptEntry(
        origin_scope=origin_scope,
        memory_digest=digest,
        channel=final_channel,
        origin_session_id=origin_session_id,
        origin_turn=origin_turn,
        utterance_digest=utterance_digest,
        transcript_prefix_digest=hashlib.sha256(b"\n".join(snap.lines)).hexdigest(),
        transcript_line_count=len(snap.lines),
        recorded_at=now if now is not None else now_iso(),
        witness_tag=witness_outcome.witness_tag if witness_outcome is not None else None,
        witness_ref=witness_outcome.witness_ref if witness_outcome is not None else None,
        witness_strength=(
            witness_outcome.witness_strength if witness_outcome is not None else None
        ),
        witness_anchored=(
            witness_outcome.witness_anchored if witness_outcome is not None else None
        ),
        witness_miss=witness_outcome.miss_reason if witness_outcome is not None else None,
        transcript_origin=transcript_origin_kind,
        transcript_entrypoint=(
            witness_outcome.transcript_entrypoint if witness_outcome is not None else None
        ),
        witness_strength_verified=(
            witness_outcome.witness_strength_verified if witness_outcome is not None else None
        ),
        witness_anchor_source=(
            witness_outcome.witness_anchor_source if witness_outcome is not None else None
        ),
        witness_paste=witness_outcome.witness_paste if witness_outcome is not None else None,
    )
    append_receipt(
        wiki if wiki is not None else wiki_root, entry, lock=lock, sealer=sealer, run=run
    )
    return entry


@dataclass(frozen=True)
class ReceiptsRunStats:
    """What one :func:`write_receipts_for_files` call actually did.

    Issue athenaeum#2129: the writer used to return a bare ``int`` (the
    processed count), which cannot distinguish "the flag is off" from
    "nothing had an origin session" from "every transcript had rolled off" —
    all three are ``0``. Two nightlies (2026-10-24/25) processed zero
    receipts with the flag on and nothing anywhere recorded why, because a
    zero was the one result the call site did not log.

    The counts partition exactly, which is what makes a zero readable and is
    pinned by a test:

    * ``files_seen == files_with_origin + skipped_no_origin``
    * with the flag ON, ``files_with_origin == receipts_processed +
      skipped_transcript_missing + skipped_not_classified``
    * with the flag OFF, nothing is examined at all:
      ``skipped_flag_off == files_seen`` and every other count is ``0``.

    ``flag_off`` is the authoritative flag signal rather than
    ``skipped_flag_off > 0``: a flag-off run over an EMPTY ``files`` list
    skips nothing, so the count alone cannot tell that case from a flag-on
    run with nothing to do — and those are exactly the two states this
    issue exists to separate.

    ``__int__`` keeps the historical "processed count" reading available for
    a caller (or a one-off measurement script) that only wants the number.
    """

    files_seen: int = 0
    files_with_origin: int = 0
    receipts_processed: int = 0
    skipped_no_origin: int = 0
    skipped_transcript_missing: int = 0
    #: A file with an origin session whose transcript was PRESENT but which
    #: yielded no receipt: an ``"unavailable"`` classification, or the
    #: anti-laundering prefix-mismatch refusal. Not one of the three reasons
    #: issue athenaeum#2129 names, but counted so the three above plus this
    #: one account for every file — an unexplained remainder would leave the
    #: same "why zero?" question this instrumentation exists to answer.
    skipped_not_classified: int = 0
    #: Every file skipped because the flag is off. Deliberately NOT in
    #: :meth:`as_profile_fields`: the flag-off path writes no run-summary
    #: entry at all (see ``librarian._write_transcript_receipts``), so this
    #: count would be a constant zero in every entry that IS written.
    skipped_flag_off: int = 0
    flag_off: bool = False
    #: Issue athenaeum#2158: how many of ``receipts_processed`` upgraded to
    #: the ``witnessed`` channel this run, and a per-``witness_miss``-reason
    #: breakdown for the rest of the ``"user-stated"`` receipts processed
    #: (``flag-off`` included — see :func:`athenaeum.witness_attestation.attest`).
    #: Both stay all-zero/empty when ``librarian.witness_attestation_enabled``
    #: is off, matching every OTHER count's "flag off -> nothing new" shape.
    witnessed: int = 0
    witness_miss_counts: dict[str, int] = field(default_factory=dict)

    def __int__(self) -> int:
        return self.receipts_processed

    def as_profile_fields(self) -> dict[str, int]:
        """The counts as a run-summary phase-entry field dict.

        Mirrors ``t1_census.as_profile_fields`` /
        ``audit_on_touch_counters.as_profile_fields`` (the same convention
        every other ``RunContext.run_profile`` contributor uses), so the
        librarian call site appends one entry and both the prose renderer
        and the durable athenaeum#1102 ledger record pick it up with no
        further wiring.
        """
        fields: dict[str, int] = {
            "files_seen": self.files_seen,
            "files_with_origin": self.files_with_origin,
            "receipts_processed": self.receipts_processed,
            "skipped_no_origin": self.skipped_no_origin,
            "skipped_transcript_missing": self.skipped_transcript_missing,
            "skipped_not_classified": self.skipped_not_classified,
            "witnessed": self.witnessed,
        }
        for reason, count in sorted(self.witness_miss_counts.items()):
            key = "witness_miss_" + reason.replace(":", "_").replace("-", "_")
            fields[key] = count
        return fields


def transcript_path_for(
    origin_scope: str,
    origin_session_id: str,
    *,
    projects_root: Path | None,
) -> Path:
    """The transcript path for one origin coordinate.

    ONE derivation, called by every site that needs it
    (:func:`write_receipt_for_origin`, :func:`classify_for_correct_gate`, and
    :func:`write_receipts_for_files`'s skip-reason attribution) — the same
    reason :func:`member_claim_and_origin` and :func:`memory_digest` are
    shared rather than re-derived per caller: three copies of this join
    would drift and the symptom would be a silently empty ledger.
    """
    root = projects_root if projects_root is not None else default_projects_root()
    return root / origin_scope / f"{origin_session_id}.jsonl"


def _persist_witnessed_source(
    am: AutoMemoryFile, entry: ReceiptEntry, *, lock: RunLock
) -> bool:
    """Write the ``witnessed`` source rewrite back onto *am*'s own file.

    Issue athenaeum#2159. :func:`write_receipts_for_files` is the natural
    seam: it already holds the acquired :class:`RunLock` for the whole run,
    already loops per :class:`~athenaeum.models.AutoMemoryFile` (so it has
    ``am.path`` and the ``origin_turn`` the ref needs), and already has to
    look at ``entry.channel`` to count the ``witnessed`` upgrades. Nothing
    else on this path knows all four of those things at once.

    The import of :mod:`athenaeum.intake` is function-local. Both modules are
    L2, so a top-level import would be legal LAYERING — but ``intake`` is the
    discovery front door for the whole run loop, and this module is imported
    by ``resolutions``; keeping the edge deferred leaves this module's
    top-level import surface exactly as light as it was, the same reason the
    rest of the codebase defers its L2-to-L2 edges. ``intake`` does not
    import this module (checked: no cycle in either direction).

    Returns whatever :func:`athenaeum.intake.persist_witnessed_source`
    returns — ``True`` iff the file was rewritten. A
    ``WitnessedSourceWriteNotLocked`` is deliberately NOT caught: an
    unacquired lock is a caller bug, not a per-file condition to tolerate.
    """
    from athenaeum.intake import persist_witnessed_source

    return persist_witnessed_source(
        am.path,
        session_id=am.origin_session_id or "",
        origin_turn=am.origin_turn,
        witness_ref=entry.witness_ref,
        lock=lock,
    )


def write_receipts_for_files(
    wiki_root: StoreArg,
    files: Sequence[AutoMemoryFile],
    *,
    config: dict[str, Any] | None,
    projects_root: Path | None,
    lock: RunLock,
    sealer: Sealer = DEFAULT_SEALER,
) -> ReceiptsRunStats:
    """Write one receipt per *files* entry with a resolvable origin session.

    THE single entrypoint nightly intake calls
    (``librarian._run_auto_memory_phase``) — checks the
    ``librarian.transcript_receipts_enabled`` flag ITSELF (via
    :func:`athenaeum.config.resolve_transcript_receipts_enabled`), so the
    call site in ``librarian.py`` is a one-line delegation rather than the
    flag check and the loop living there, which is what let this whole path
    go untested in the first cut of this module (issue athenaeum#753 review).
    With the flag off, this reads ``config`` and returns ``0`` — no file I/O
    beyond that.

    ``files`` is typically :func:`athenaeum.intake.discover_auto_memory_files`'s
    return value; each entry's ``.origin_session_id`` may be a RECOVERED
    session (``athenaeum.session_recovery.SessionRecoverer``, issue
    athenaeum#1452) rather than one declared in frontmatter — the receipt
    captures whichever one the caller resolved, which is exactly what lets
    the gate reach a live-transcript check for a member with no
    ``originSessionId`` in frontmatter (addendum item 1).

    Returns a :class:`ReceiptsRunStats` (issue athenaeum#2129) whose
    ``receipts_processed`` is the number of calls to
    :func:`write_receipt_for_origin` that returned a non-``None`` entry —
    includes both a genuinely NEW line and an idempotent re-touch of an
    unchanged existing one; it is a "processed successfully" count, not a
    "new lines written" count. ``int(stats)`` is that same number, for a
    caller that wants only the count.

    The other counts exist so a ZERO is readable: before athenaeum#2129 this
    returned a bare ``int`` and a nightly that processed nothing was
    indistinguishable from one with the flag off (observed 2026-10-24/25).
    """
    if not resolve_transcript_receipts_enabled(config):
        # Nothing is examined on this path (not even a stat() per file), so
        # every file counts as skipped for exactly one reason.
        return ReceiptsRunStats(
            files_seen=len(files), skipped_flag_off=len(files), flag_off=True
        )
    processed = 0
    no_origin = 0
    transcript_missing = 0
    not_classified = 0
    witnessed = 0
    witness_miss_counts: dict[str, int] = {}
    # ONE receipt-ledger read AND (when the flag is on) ONE witness-ledger
    # read for the WHOLE run (athenaeum#2048 / athenaeum#2158) — never
    # rebuilt per file below.
    res = merge_legacy(wiki_root, kind="wiki_root")
    wiki = ledger_wiki_arg(res, res.store.directory("wiki", location=res.location))
    run = ReceiptRun(wiki, config=config)
    for am in files:
        if not am.origin_session_id:
            no_origin += 1
            continue
        _, _, _, claim = member_claim_and_origin(am.path)
        # Read for skip attribution only; `write_receipt_for_origin` does its
        # own presence check, and a `stat()` is not a transcript READ, so the
        # athenaeum#2048 per-run read budget is unchanged (pinned by
        # tests/test_transcript_receipts.py::TestRunReadBudget).
        transcript_present = local.probe(
            transcript_path_for(
                am.origin_scope, am.origin_session_id, projects_root=projects_root
            )
        ).is_file
        entry = write_receipt_for_origin(
            wiki,
            origin_scope=am.origin_scope,
            origin_session_id=am.origin_session_id,
            origin_turn=am.origin_turn,
            claim=claim,
            projects_root=projects_root,
            lock=lock,
            sealer=sealer,
            run=run,
        )
        if entry is not None:
            # Includes the rolled-off-but-already-receipted case (an absent
            # transcript with an existing receipt returns that receipt):
            # the receipt stands, so it is processed, not skipped.
            processed += 1
            if entry.channel == "witnessed":
                witnessed += 1
                # Issue athenaeum#2159: a `witnessed` receipt only becomes
                # visible to source precedence once the ranked token is on
                # the MEMORY. The flag check is redundant by construction
                # (a `witnessed` channel is unreachable with the flag off --
                # `ReceiptRun` leaves `attestation_index` None, and
                # `witness_attestation.attest` then returns the `flag-off`
                # miss), but it is stated explicitly so the gate is
                # TESTABLE at this seam rather than only inferable from two
                # other modules' behaviour.
                if run.witness_attestation_enabled:
                    _persist_witnessed_source(am, entry, lock=lock)
            elif entry.witness_miss is not None:
                witness_miss_counts[entry.witness_miss] = (
                    witness_miss_counts.get(entry.witness_miss, 0) + 1
                )
        elif not transcript_present:
            transcript_missing += 1
        else:
            not_classified += 1
    return ReceiptsRunStats(
        files_seen=len(files),
        files_with_origin=len(files) - no_origin,
        receipts_processed=processed,
        skipped_no_origin=no_origin,
        skipped_transcript_missing=transcript_missing,
        skipped_not_classified=not_classified,
        witnessed=witnessed,
        witness_miss_counts=witness_miss_counts,
    )


# ---------------------------------------------------------------------------
# Gate decision table — issue athenaeum#753 (design comment + addendum +
# occam:disposition)
# ---------------------------------------------------------------------------


def classify_for_correct_gate(
    origin_scope: str,
    origin_session_id: str | None,
    origin_turn: int | None,
    claim: str,
    *,
    projects_root: Path | None = None,
    wiki_root: StoreArg | None = None,
    receipts_enabled: bool = False,
) -> tuple[bool, str]:
    """The receipt-aware half of ``resolutions._transcript_authorizes_correct``.

    Decision table (issue athenaeum#753):

    - transcript present, no receipt, or receipt's prefix digest matches:
      **unchanged** — authorize iff ``classify_backfill_claim`` says
      ``"user-stated"``, exactly as athenaeum#752 always did.
    - transcript present, receipt's prefix digest MISMATCHES: **refuse**,
      ref ``"transcript-modified <session>"``.
    - transcript absent, a ``"user-stated"`` OR ``"witnessed"`` receipt
      matches ``(origin_scope, memory_digest(claim))`` (issue athenaeum#2158:
      a ``"witnessed"`` receipt is a ``"user-stated"`` claim that
      additionally matched the witness ledger, so it authorizes here too —
      refusing it would be a regression relative to the plain
      ``"user-stated"`` case): **authorize**, ref ``"receipt <ref>"``.
    - transcript absent, no receipt, or receipt's channel is neither
      ``"user-stated"`` nor ``"witnessed"``: **refuse**, same
      ``"unavailable <ref>"`` athenaeum#752 always returned.
    - ``origin_session_id`` absent from frontmatter: receipts are looked up
      by ``(origin_scope, memory_digest)`` regardless (addendum item 1), and
      the receipt's OWN recorded session/turn is used for the live-transcript
      check when one is found.

    This function NEVER reads frontmatter ``source_type`` (the athenaeum#752
    pin extends unchanged to the receipt path: a forged ``source_type`` with
    no receipt and no transcript still refuses, because neither this
    function nor its caller ever looks at that field).

    With ``receipts_enabled=False`` (the default) or ``wiki_root=None``, no
    receipt lookup happens at all and the return is byte-identical to
    athenaeum#752's original ``_transcript_authorizes_correct`` body.

    **"Present" is decided by the transcript FILE existing on disk**
    (``Path.is_file()``), never by whether ``classify_backfill_claim``
    happened to return ``"unavailable"``. Those are not the same thing: a
    transcript truncated to zero bytes (or overwritten with unparseable
    content) still ``is_file()`` — and ``classify_backfill_claim`` sees no
    records and returns ``"unavailable"`` for it, exactly as it would for a
    genuinely MISSING file. Branching on the classification alone would
    route a truncated-but-present transcript into the "absent" arm below,
    where a matching receipt would authorize it with no prefix check at
    all — the receipt's prefix-mismatch tamper signal exists precisely to
    catch this, and it only fires when this function checks file presence
    for itself.
    """
    receipt: ReceiptEntry | None = None
    digest = memory_digest(claim)
    if receipts_enabled and wiki_root is not None:
        res = merge_legacy(wiki_root, kind="wiki_root")
        wiki = ledger_wiki_arg(res, res.store.directory("wiki", location=res.location))
        receipt = lookup_receipt(wiki, origin_scope, digest, origin_session_id=origin_session_id)

    effective_session = origin_session_id or (receipt.origin_session_id if receipt else None)
    effective_turn = (
        origin_turn if origin_session_id else (receipt.origin_turn if receipt else None)
    )

    if not effective_session:
        return False, "no origin session recorded"

    transcript_path = transcript_path_for(
        origin_scope, effective_session, projects_root=projects_root
    )

    if local.probe(transcript_path).is_file:
        # Transcript present (regardless of whether its content turns out
        # to be empty/unparseable): a receipt's prefix must still verify
        # BEFORE the live classification is trusted.
        if receipt is not None and not prefix_matches_receipt(transcript_path, receipt):
            return False, f"transcript-modified {effective_session}"
        classification = classify_backfill_claim(
            origin_scope,
            effective_session,
            effective_turn,
            claim=claim,
            projects_root=projects_root,
        )
        channel_ref = f"{classification.channel} {classification.ref}".strip()
        return classification.channel == "user-stated", channel_ref

    # Transcript absent (rolled off / never captured). A `"witnessed"`
    # receipt authorizes here too (issue athenaeum#2158 regression pin) — it
    # is a `"user-stated"` claim that additionally matched the witness
    # ledger, so refusing it post-roll-off would be a REGRESSION relative
    # to the plain `"user-stated"` receipt this same claim would have
    # gotten with `librarian.witness_attestation_enabled` off.
    if receipt is not None and receipt.channel in ("user-stated", "witnessed"):
        ref = (
            f"{effective_session}#turn{effective_turn}"
            if effective_turn is not None
            else str(effective_session)
        )
        return True, f"receipt {ref}"
    classification = classify_backfill_claim(
        origin_scope,
        effective_session,
        effective_turn,
        claim=claim,
        projects_root=projects_root,
    )
    channel_ref = f"{classification.channel} {classification.ref}".strip()
    return False, channel_ref
