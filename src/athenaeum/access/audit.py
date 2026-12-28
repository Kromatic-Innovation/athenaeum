# SPDX-License-Identifier: Apache-2.0
"""The access decision log: content-free, hash-chained, written before data returns.

Access epic athenaeum#3282, issue athenaeum#3291. Every access decision that
matters is one row in an append-only local ledger. Each row carries ``prev``, the
sha256 of the previous row's canonical JSON, so editing or removing a row breaks
the chain and :func:`verify_chain` names the first bad ``seq``.

**Content-free by construction.** :func:`append_decision` accepts only the
structured fields below. There is no payload, body or query field. Every field is
either a member of a closed vocabulary from :mod:`athenaeum.access.vocab` or an
*identifier*: a single token of letters, digits and ``._:@/+-`` with no
whitespace, length-bounded (:data:`MAX_IDENTIFIER`). Prose, a page body or a query
phrase contains whitespace or exceeds the bound, so it is refused before any byte
is written. An identifier is a name for a thing, never the thing.

**Identity keys.** ``principal``, ``identity_key`` and ``on_behalf_of`` carry real
``(iss, sub)`` keys (see :func:`athenaeum.models.asserter_identity_key`): an issuer
URL plus a subject, which can be long and hold ``|`` and other URL characters. Each
accepts a string or a tuple/list of strings; every part must be printable ASCII
without whitespace and at most :data:`MAX_KEY_PART` characters, and a tuple has at
most :data:`MAX_KEY_PARTS` parts. A string is stored as a string, a tuple as a JSON
list of its parts. Identity keys are bounded opaque tokens (at most
:data:`MAX_KEY_PARTS` parts of :data:`MAX_KEY_PART` characters each), not free
text: the shape check cannot prove a token is not content, only that prose is refused.

**Refusal.** A field that is refused raises :class:`AuditRefused`, a subclass of
both :class:`AuditUnwritable` and :class:`ValueError`. **Callers deny on
:class:`AuditUnwritable`**: every failure to produce a durable, valid row (a refused
field, a bad chain name, an I/O error, a head mismatch) is one of it, so one
``except AuditUnwritable`` covers them all.

**Always logged.** :func:`should_log` is the one decision: writes, proposals,
compiles, acts, refusals and break-glass are always logged; a vault or sensitive
read is always logged and no setting turns that off; any other read follows the
store's ``audit_reads``. :func:`log_decision` applies it. :func:`append_decision`
logs unconditionally.

**Written before data returns, and a failure denies.** A write that cannot be
made raises :class:`AuditUnwritable` (carrying
:attr:`~athenaeum.access.vocab.Reason.AUDIT_UNWRITABLE`); the caller returns its
denial instead of the data.

**Chains.** ``chain=`` names a separate hash chain, one file per name, for a
cross-queue pair. The default chain is :data:`DEFAULT_CHAIN`. Appends take an
exclusive lock around read-head plus append, so concurrent writers keep one
consistent chain. The lock is a blocking ``flock`` (``storage.local.lock`` has no
timeout or non-blocking mode); the kernel drops it if the holder dies.

**Head record.** Under the same lock as each append, a sidecar (storage kind
``access_decision_head``, one per chain) records the ``seq`` and hash of the newest
*sealed* row. :func:`append_decision` compares the file's tail with it first and
refuses when the log is shorter than the record or a row after the record does not
chain from its predecessor, so a tampered tail is never re-hashed into a valid
chain; :func:`verify_chain` makes the same comparison. The record lives beside the
log, so an attacker who can rewrite both is only caught by an external anchor
(:func:`export_head`, ``verify --expect-head``).

**Segments** (athenaeum#4171). A chain is its active file, at
``access-decisions/<chain>.jsonl``, plus closed segments listed in a manifest
(:mod:`athenaeum.storage.ledger_bounds`). An append given ``bounds`` closes the
active file once it is full or old, only while the chain is sealed, so an unsealed
stretch always sits in the active file. A segment past a bound is archived
(compressed) or dropped, and a row in the chain records the seq and hash it ended
at: :func:`verify_chain` accepts a chain that begins after seq 1 only with that row
and only up to the ``start`` the head record holds.

**Unsealed rows** (athenaeum#4160). One row past the record (a crash between the line
and the record) is healed by the next append. Two or more, all chaining from the
record's hash, make the log *unsealed*: it keeps accepting rows, each chained to the
one before, the record stays where it is, and :func:`append_decision` raises
:class:`AuditUnsealed` after the row is on disk, so a caller that denies on
:class:`AuditUnwritable` still denies. :func:`reseal_chain` (``athenaeum access log
reseal``) is the one way to advance the record again, and writes a row saying so.

Layering: tier 3 access. Imports :mod:`athenaeum.storage.local` and the tier-0
vocabularies.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from athenaeum.access.vocab import Authorship, Channel, PrincipalKind, Reason, Right
from athenaeum.clock import now_iso
from athenaeum.storage import (
    INLINE_ARCHIVE_BYTES,
    Bounds,
    Segments,
    archive_due_audit,
    defer_archive,
    flush_counts,
    held_lock,
    holding_ledger_lock,
    holds_lock,
    local,
    rotate_audit_if_due,
    time_bounded,
)

__all__ = [
    "AuditRefused",
    "AuditUnsealed",
    "AuditUnwritable",
    "ChainBroken",
    "ChainVerification",
    "DEFAULT_CHAIN",
    "FIELDS",
    "GENESIS",
    "LogStatus",
    "MAX_IDENTIFIER",
    "MAX_KEY_PART",
    "MAX_KEY_PARTS",
    "OUTCOMES",
    "Reseal",
    "TORN",
    "UNSEALED_CAUTION",
    "append_decision",
    "archive_due",
    "archive_status",
    "closed_stray",
    "run_archive",
    "export_head",
    "log_decision",
    "log_status",
    "reseal_chain",
    "reseal_would_repair",
    "run_log_report",
    "should_log",
    "verify_archives",
    "verify_chain",
]

_LOGGER = logging.getLogger(__name__)

#: The chain used when none is named.
DEFAULT_CHAIN = "main"

#: ``prev`` of the first row of a chain.
GENESIS = "0" * 64

#: Longest identifier (a principal, a store id, a grant id).
MAX_IDENTIFIER = 128
#: Longest ``resource`` identifier (a path-like location name).
MAX_RESOURCE = 256
#: Longest one part of an identity key (an issuer URL, a subject).
MAX_KEY_PART = 256
#: Most parts in a tuple identity key.
MAX_KEY_PARTS = 4

#: What a decision came to.
OUTCOMES: frozenset[str] = frozenset({"granted", "denied"})

#: Every field of a row, in the issue's order. Nothing else is ever written.
FIELDS: tuple[str, ...] = (
    "seq",
    "prev",
    "ts",
    "request_id",
    "policy_version",
    "principal",
    "identity_key",
    "kind",
    "on_behalf_of",
    "host",
    "right",
    "resource",
    "store_id",
    "outcome",
    "reason",
    "grant",
    "act_authorship",
    "channel",
    "reason_ref",
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]*")
_KEY_PART = re.compile(r"[\x21-\x7e]+")
_CHAIN = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class AuditUnwritable(RuntimeError):
    """The decision log could not be written; the caller must deny.

    :attr:`reason` is the vocabulary value to report.
    """

    reason = Reason.AUDIT_UNWRITABLE


class AuditUnsealed(AuditUnwritable):
    """The row is on disk but the head record does not cover it.

    :attr:`row` is what was written. The message holds no seq or count, so a
    caller can warn once per distinct message.
    """

    def __init__(self, message: str, row: dict[str, Any]) -> None:
        super().__init__(message)
        self.row = row


class AuditRefused(AuditUnwritable, ValueError):
    """A field is not a vocabulary member or identifier; nothing was written.

    Also an :class:`AuditUnwritable`, so a caller that denies on that denies here.
    """


def _key(name: str, value: object) -> str | list[str] | None:
    """An identity key: a string, or a tuple/list of strings stored as a list."""
    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        if not 1 <= len(value) <= MAX_KEY_PARTS:
            raise AuditRefused(f"{name} must have 1-{MAX_KEY_PARTS} parts")
        return [_key_part(name, part) for part in value]
    return _key_part(name, value)


def _key_part(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise AuditRefused(
            f"{name} must be a string or a tuple of strings, not {type(value).__name__}"
        )
    if len(value) > MAX_KEY_PART or _KEY_PART.fullmatch(value) is None:
        raise AuditRefused(
            f"{name} parts must be printable ASCII without whitespace, at most "
            f"{MAX_KEY_PART} characters: the decision log holds no content"
        )
    return value


def _identifier(name: str, value: object, *, limit: int = MAX_IDENTIFIER) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AuditRefused(
            f"{name} must be a string identifier or None, not {type(value).__name__}"
        )
    if len(value) > limit or _IDENTIFIER.fullmatch(value) is None:
        raise AuditRefused(
            f"{name} must be one identifier token of at most {limit} characters "
            "(letters, digits and ._:@/+-, no whitespace): the decision log holds no content"
        )
    return value


def _member(name: str, enum_type: Any, value: object, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise AuditRefused(f"{name} is required")
        return None
    try:
        return str(enum_type(value).value)
    except (ValueError, TypeError):
        raise AuditRefused(f"{name} is not a {enum_type.__name__} value") from None


def _check_chain(chain: str) -> str:
    if not isinstance(chain, str) or _CHAIN.fullmatch(chain) is None:
        raise AuditRefused(
            f"chain {chain!r} must be 1-64 characters of [a-z0-9_-], "
            "starting with a letter or digit"
        )
    return chain


def _canonical(row: Mapping[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _hash(row: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical(row).encode("ascii")).hexdigest()


def should_log(
    right: Right | str,
    outcome: str,
    *,
    reason: Reason | str | None = None,
    vault: bool = False,
    sensitive: bool = False,
    audit_reads: bool = True,
) -> bool:
    """Whether a decision must be written.

    Everything but a read is always logged, as is any refusal and any break-glass.
    A vault or sensitive read is always logged and *audit_reads* cannot turn that
    off. Any other read is logged when the store's *audit_reads* is true.
    """
    try:
        parsed = Right(right)
    except (ValueError, TypeError) as exc:
        raise AuditRefused("right is not a member of the Right vocabulary") from exc
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise AuditRefused(f"outcome must be one of {sorted(OUTCOMES)}")
    if parsed is not Right.READ or outcome != "granted":
        return True
    if reason is not None:
        try:
            parsed_reason = Reason(reason)
        except (ValueError, TypeError) as exc:
            raise AuditRefused("reason is not a member of the Reason vocabulary") from exc
        if parsed_reason is Reason.GRANTED_BREAK_GLASS:
            return True
    if vault or sensitive:
        return True
    return bool(audit_reads)


def _record(chain: str, cache_dir: Path | str | None) -> tuple[int, str] | None:
    """The saved head ``(seq, hash)`` of *chain*, or ``None`` when none is saved."""
    try:
        stored = local.state("access_decision_head", cache_dir=cache_dir, key=chain).get()
    except ValueError:  # a corrupt record is a mismatch, not a crash
        return -1, ""
    if stored is None:
        return None
    value = stored.value
    if (
        isinstance(value, dict)
        and isinstance(value.get("seq"), int)
        and isinstance(value.get("hash"), str)
    ):
        return value["seq"], value["hash"]
    return -1, ""


#: Said by ``append``, ``verify`` and ``doctor``; ``reseal`` says what can be done.
_SHORTER = (
    "the log is shorter than its head record: the tail was removed (`athenaeum access "
    "log reseal` says what can be done)"
)


def _tail_problem(
    actual: tuple[int, str], record: tuple[int, str] | None, pending: str | None
) -> str | None:
    """Why the file's tail disagrees with the saved head, or ``None`` when it agrees.

    *pending* is the ``prev`` of the file's newest row: a tail exactly one row past
    the record whose ``prev`` is the recorded hash is an append that crashed before
    its record was written, and is accepted.
    """
    if record is None:
        return None if actual == (0, GENESIS) else "the head record is missing"
    if actual == record:
        return None
    if actual[0] == record[0] + 1 and pending == record[1]:
        return None
    if actual[0] < record[0]:
        return _SHORTER
    return "the log's newest row does not match its head record: the tail was changed"


def _newest_first(log: Segments) -> Iterator[tuple[bool, local.Ledger]]:
    """``(is the active file, ledger)``, newest first. The segments are listed only
    when a reader gets past the active file."""
    yield True, log.active()
    for _, ledger in reversed(log.closed()):
        yield False, ledger


def _tail(
    chain: str, cache_dir: Path | str | None
) -> tuple[tuple[int, str], str | None, bool]:
    """The newest row's ``(seq, hash)``, its ``prev`` (``None`` when empty), and
    whether a line that is not one whole row was passed to reach it."""
    log = Segments(cache_dir, chain)
    torn = False
    for active, ledger in _newest_first(log):
        for line in ledger.iter_lines_reversed():
            if not line:
                continue
            pieces = _row_lines(line)
            torn = torn or (active and pieces != [line])
            for piece in reversed(pieces):
                row = local._tolerant_row(piece)
                if row is not None and isinstance(row.get("seq"), int):
                    prev = row.get("prev")
                    found = (row["seq"], _hash(row)), prev if isinstance(prev, str) else None
                    return (*found, torn)
    seq, digest = log.manifest()["start"]
    return (seq, digest), None, torn


def _torn_behind_newest(chain: str, cache_dir: Path | str | None) -> bool:
    """Whether a torn line sits between the active file's newest row and the one
    before it. A head record that could not be saved leaves no note of it, and the
    row after it must not seal past it."""
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    newest = False
    for line in led.iter_lines_reversed():
        if not line:
            continue
        objects, other = _split(line)
        if other:
            return True
        if newest and objects:
            return False
        newest = newest or bool(objects)
    return False


def _segment_damage(ledger: local.Ledger, seq: int) -> int | None:
    """The first ``seq`` a torn line that is not the last line of a closed segment
    leaves in doubt, else ``None``. *seq* is the one before the segment's first."""
    cut = False
    for line in ledger.iter_lines_from(0):
        if not line:
            continue
        objects, other = _split(line)
        if cut or (other and objects):
            return seq + 1
        cut = bool(other)
        for row in filter(None, map(_strict_row, objects)):
            seq = row["seq"]
    return None


def _active_damage(chain: str, cache_dir: Path | str | None, sealed: int) -> int | None:
    """The ``seq`` after which a torn line sits among the rows of the active file
    sealed through *sealed*, else ``None``. Stops at the first later row."""
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    seq = _active_anchor(Segments(cache_dir, chain))[0]
    return _damage_among(led.iter_lines_from(0), seq, sealed)


def _damage_among(lines: Iterable[bytes], seq: int, sealed: int) -> int | None:
    """:func:`_active_damage` over *lines*, whose first row follows *seq*."""
    cut = False
    for line in lines:
        objects, other = _split(line)
        cut = cut or bool(other)
        for row in filter(None, map(_strict_row, objects)):
            if row["seq"] > sealed:
                return None
            if cut:
                return seq + 1
            seq = row["seq"]
    return None


def _active_anchor(log: Segments) -> tuple[int, str]:
    """``(seq, hash)`` the active file's first row follows: the newest closed
    segment's last row, or where the log starts."""
    closed = log.closed()
    if closed:
        return closed[-1][0]["last_seq"], closed[-1][0]["last_hash"]
    seq, digest = log.manifest()["start"]
    return seq, digest


def _closed_damage(chain: str, cache_dir: Path | str | None) -> tuple[int, str] | None:
    """``(seq, why)`` for a torn line anywhere but last in a closed segment. A closed
    segment does not change, so no writer is held up for this."""
    for entry, ledger in Segments(cache_dir, chain).closed():
        if (seq := _segment_damage(ledger, entry["first_seq"] - 1)) is not None:
            return seq, (
                f"closed segment {entry['name']} holds a torn line that is not its last line"
            )
    return None


def _sealed_active_damage(
    chain: str, cache_dir: Path | str | None, record: tuple[int, str] | None
) -> Callable[[], tuple[int, str] | None]:
    """A check for a torn line among the sealed rows of the active file, answering
    ``(seq, why)`` or ``None``.

    Call under the append lock and run the check outside it: the file is snapshotted
    here and read there, so appends do not wait while a large file is scanned.
    """
    if record is None:
        return lambda: None
    lines = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain).snapshot_lines()
    start = _active_anchor(Segments(cache_dir, chain))[0]

    def check() -> tuple[int, str] | None:
        if (seq := _damage_among(lines, start, record[0])) is None:
            return None
        return seq, "a torn line sits among sealed rows"

    return check


#: ``(seq, hash, byte offset)`` of the newest row an unsealed append checked.
_Cursor = tuple[int, str, int]
#: Per process: ``(cache dir, chain) -> (head record, cursor)``. The fallback when the
#: ``access_decision_cursor`` sidecar cannot be written. Touched under the append lock.
_CURSORS: dict[tuple[str, str], tuple[tuple[int, str], _Cursor]] = {}
#: ``(cache dir, chain) -> (head record, tail, file size)`` of a stretch that did not
#: chain, so each later refusal of the same file end does not walk it again
#: (athenaeum#4159). The cursor sidecar keeps the same thing for the next process.
_UNCHAINED: dict[tuple[str, str], tuple[tuple[int, str], tuple[int, str], int]] = {}
#: ``(cache dir, chain) -> (inode, first line)`` of an active file that holds a torn
#: line among its sealed rows, so rotation does not read it again.
_DAMAGED: dict[tuple[str, str], tuple[int, bytes]] = {}
#: Rows written unsealed, and decisions no row could be written for, in this process.
_TALLY = {"unsealed": 0, "unlogged": 0}
_REPORTED = dict(_TALLY)
_TALLY_LOCK = threading.RLock()

_BEHIND = "the access decision log is unsealed: its head record is behind the newest row"
_NO_CHAIN = "a row after the head record does not chain from its predecessor"
_BROKEN_ROWS = "a row of the active file does not chain from the one before it"
_STRAY = "a line that is neither a row nor a cut-off write is in the log"
_RESEAL_RESOURCE = "access-log:reseal"
_REPAIR_RESOURCE = "access-log:repair"
#: How every canonical row starts: where a row can be found again inside a damaged line.
_ROW_START = f'{{"{sorted(FIELDS)[0]}":'
TORN = (
    "a torn line, or a line that is not a row, is in the log; "
    "run `athenaeum access log reseal` to see the repair"
)
_UNSEALED_TORN = f"the access decision log is unsealed: {TORN}"
#: What a person can do when the torn line was a row the head record had sealed.
_SEALED_ROW_LOST = (
    "the log is shorter than its head record: a sealed row is torn or was removed, and "
    "no command continues this chain. To start a new one, move the chain's files "
    "(access-decisions/<chain>.jsonl and .head.json, and any manifest, segments and "
    "archives) aside by hand and keep them"
)
#: Said wherever an operator is told about unsealed rows (athenaeum#4160).
UNSEALED_CAUTION = (
    "Unsealed rows are not tamper-evident: anyone who can write the file could have "
    "written them, so look at them before sealing."
)


def _count(key: str, n: int = 1) -> None:
    with _TALLY_LOCK:
        _TALLY[key] += n


def _is_row(value: object) -> bool:
    """Whether a decoded value is a row, altered or not: an object with an integer
    ``seq`` and a ``prev``."""
    return isinstance(value, dict) and isinstance(value.get("seq"), int) and "prev" in value


def _is_complete_row(piece: bytes) -> bool:
    """Whether *piece* is a whole object with a row's ``seq`` and ``prev``, whatever
    they hold. A re-seal never removes one: it is an edited row, not a stray line."""
    try:
        value = json.loads(piece)
    except (ValueError, RecursionError):
        return False
    return isinstance(value, dict) and "seq" in value and "prev" in value


def _split(line: bytes) -> tuple[list[bytes], list[bytes]]:
    """*line* as ``(rows, other pieces)``, each in order. A row is found again after
    a fragment by the text every row starts with. An object with no ``seq`` is no
    row."""
    text = line.decode("latin-1")  # one character per byte, so slices stay exact
    decoder = json.JSONDecoder()
    rows: list[bytes] = []
    other: list[bytes] = []
    at = 0
    while at < len(text):
        try:
            value, end = decoder.raw_decode(text, at)
        except (ValueError, RecursionError):
            value, end = None, text.find(_ROW_START, at + 1)
            end = len(text) if end < 0 else end
        (rows if _is_row(value) else other).append(text[at:end].encode("latin-1"))
        at = end
    return rows, other


def _is_fragment(piece: bytes) -> bool:
    """Whether *piece* can be what a cut-off write of a row leaves."""
    start = _ROW_START.encode("ascii")
    piece = piece.rstrip(b"\x00")
    try:  # a whole value is not what a cut-off write leaves
        json.loads(piece)
    except (ValueError, RecursionError):
        return piece.startswith(start) or start.startswith(piece)
    return False


def _row_lines(line: bytes) -> list[bytes]:
    """The rows on *line*: itself, or those found on it. Anything else on the line
    (a cut-off write, a stray byte) is no row; a repair removes it and nothing is
    sealed past it."""
    if line.startswith(b"{") and line.endswith(b"}"):
        try:
            if _is_row(json.loads(line)):
                return [line]
        except (ValueError, RecursionError):
            pass
    return _split(line)[0]


def read_rows(chain: str, *, cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every row in *chain*'s active file, oldest first. A torn line costs no other
    row: a row joined to a fragment is read, and the fragments passed over are
    counted in one warning. ``ValueError`` for a line that is neither a row nor what
    a cut-off write leaves."""
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    rows: list[dict[str, Any]] = []
    cut = 0
    for line in led.iter_lines_from(0):
        if _unknown(line):
            raise ValueError("a line of the access decision log is not a row")
        found, other = _split(line)
        cut += len(other)
        rows.extend(json.loads(row) for row in found)
    if cut:
        _LOGGER.warning(
            "%d cut-off row(s) in the access decision log %s were not read", cut, chain
        )
    return rows


def _unknown(line: bytes) -> bool:
    """Whether *line* holds anything but canonical rows and what a cut-off write
    leaves."""
    rows, other = _split(line)
    return any(_strict_row(row) is None for row in rows) or not all(map(_is_fragment, other))


def _stray(line: bytes) -> bool:
    """Whether *line* holds anything a cut-off write does not leave. Appends go on
    past it, but :func:`verify_chain` does not accept it until a re-seal removes it."""
    return _row_lines(line) != [line] and not all(map(_is_fragment, _split(line)[1]))


def _strict_row(line: bytes) -> dict[str, Any] | None:
    """*line* as a decision row in canonical form, or ``None`` for anything else."""
    text = line.decode("utf-8", errors="replace")
    try:
        row = json.loads(text)
    except ValueError:
        return None
    if not isinstance(row, dict) or set(row) != set(FIELDS) or text != _canonical(row):
        return None
    return row if isinstance(row["seq"], int) else None


def _walk_back(
    led: Segments, anchor: tuple[int, str], seen: dict[str, Any] | None = None
) -> tuple[int, str] | None:
    """The tail ``(seq, hash)`` when every row after *anchor* chains from it, else ``None``.

    Reads from the end of the file and stops at the anchor's row, which must still
    hash to the anchor's hash. Cost is the rows after the anchor, in constant memory.
    *seen*, when given, collects the ``first`` and ``last`` rows after the anchor and
    the ``marker`` seq of the newest unfinished re-seal among them.
    """
    tail: tuple[int, str] | None = None
    later: tuple[int, object] | None = None  # (seq, prev) of the row just read
    newest_first = (
        piece for line in led.iter_lines_reversed() if line for piece in reversed(_row_lines(line))
    )
    for line in newest_first:
        row = _strict_row(line)
        if row is None:
            return None
        here = row["seq"], _hash(row)
        if later is not None and here != (later[0] - 1, later[1]):
            return None
        tail = tail or here
        if row["seq"] <= anchor[0]:
            return tail if here == anchor else None
        if seen is not None:
            seen.setdefault("last", row)
            seen["first"] = row
            if row["resource"] == _RESEAL_RESOURCE and row["outcome"] is None:
                seen.setdefault("marker", row["seq"])
        later = row["seq"], row["prev"]
    return tail if anchor == (0, GENESIS) and later == (1, GENESIS) else None


def _walk_forward(led: local.Ledger, cursor: _Cursor) -> tuple[int, str] | None:
    """The tail when the cursor's row is still at its offset and every later row chains.

    ``None`` discards the cursor. Cost is the rows from the cursor on.
    """
    seq, digest, offset = cursor
    last: tuple[int, str] | None = None
    try:
        # an offset that now falls inside an edited line reads as its stray end
        lines = (raw for raw in led.iter_lines_from(offset) if raw)
        first = next(lines, None)
        if first is None or _stray(first):
            return None
        for line in (p for raw in itertools.chain([first], lines) for p in _row_lines(raw)):
            row = _strict_row(line)
            if row is None:
                return None
            here = row["seq"], _hash(row)
            if last is None:
                if here != (seq, digest):
                    return None
            elif (row["seq"], row["prev"]) != (last[0] + 1, last[1]):
                return None
            last = here
    except (OSError, OverflowError, ValueError):
        return None
    return last


def _saved_cursor(
    chain: str, cache_dir: Path | str | None, record: tuple[int, str]
) -> _Cursor | None:
    """The sidecar's cursor when it was taken against *record*; a bad one is ``None``."""
    try:
        stored = local.state("access_decision_cursor", cache_dir=cache_dir, key=chain).get()
    except (OSError, ValueError):
        return None
    value = stored.value if stored is not None else None
    if not isinstance(value, dict) or (value.get("record_seq"), value.get("record_hash")) != record:
        return None
    seq, digest, offset = value.get("seq"), value.get("hash"), value.get("offset")
    if not (isinstance(seq, int) and isinstance(digest, str) and isinstance(offset, int)):
        return None
    return (seq, digest, offset) if seq > record[0] and offset >= 0 else None


def _put_sidecar(chain: str, cache_dir: Path | str | None, value: dict[str, Any]) -> None:
    """Write the cursor sidecar. A failure only costs a later walk."""
    try:
        local.state("access_decision_cursor", cache_dir=cache_dir, key=chain).put(
            value, expect=local.ANY
        )
    except Exception:  # noqa: BLE001 - the log itself is unaffected; the sidecar is a hint
        pass


def _save_cursor(
    chain: str, cache_dir: Path | str | None, record: tuple[int, str], cursor: _Cursor
) -> None:
    """Keep *cursor* for this process and the next."""
    _CURSORS[str(cache_dir), chain] = record, cursor
    seq, digest, offset = cursor
    value = {
        "record_seq": record[0],
        "record_hash": record[1],
        "seq": seq,
        "hash": digest,
        "offset": offset,
    }
    _put_sidecar(chain, cache_dir, value)


def _broken_value(record: tuple[int, str], last: str, size: int) -> dict[str, Any]:
    """The sidecar's note that the stretch after *record*, ending so, does not chain."""
    return {
        "record_seq": record[0],
        "record_hash": record[1],
        "broken": True,
        "size": size,
        "last": last,
    }


def _saved_broken(
    chain: str, cache_dir: Path | str | None, record: tuple[int, str], last: str, size: int
) -> bool:
    """Whether an earlier refusal was saved for this head record and this file end."""
    try:
        stored = local.state("access_decision_cursor", cache_dir=cache_dir, key=chain).get()
    except (OSError, ValueError):
        return False
    return stored is not None and stored.value == _broken_value(record, last, size)


def _head_torn(chain: str, cache_dir: Path | str | None) -> bool:
    """Whether the head record says a torn line follows it."""
    try:
        stored = local.state("access_decision_head", cache_dir=cache_dir, key=chain).get()
    except ValueError:  # reported by :func:`_record`
        return False
    value = stored.value if stored is not None else None
    return isinstance(value, dict) and value.get("torn") is True


def _mark_torn(chain: str, cache_dir: Path | str | None, record: tuple[int, str] | None) -> None:
    """Note on the head record, without moving it, that a torn line follows. Nothing
    is sealed until a re-seal writes a head record without the note."""
    seq, digest = record or (0, GENESIS)
    value: dict[str, Any] = {"seq": seq, "hash": digest, "torn": True}
    start = _head_start(chain, cache_dir)
    if start[0]:
        value["start"] = list(start)
    local.state("access_decision_head", cache_dir=cache_dir, key=chain).put(value, expect=local.ANY)


@dataclass(frozen=True)
class _Torn:
    """The active file with its torn lines taken apart: the rows it keeps, in order,
    and the bytes that are no row."""

    rows: tuple[bytes, ...]
    removed: bytes
    #: One of the removed pieces is a whole row, edited: the repair is refused.
    holds_row: bool = False
    #: Whole JSON values among what is removed.
    whole_values: int = 0


def _is_json(piece: bytes) -> bool:
    try:
        json.loads(piece)
    except (ValueError, RecursionError):
        return False
    return True


def _torn(chain: str, cache_dir: Path | str | None) -> _Torn | None:
    """What a repair of the active file would keep and remove, or ``None`` when no
    line of it is damaged. Reads the whole file."""
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    rows: list[bytes] = []
    removed: list[bytes] = []
    damaged = False
    for line in led.iter_lines_from(0):
        if not line:
            continue
        pieces = _row_lines(line)
        if pieces != [line]:
            damaged = True
            removed.extend(_split(line)[1])
        rows.extend(pieces)
    if not damaged:
        return None
    return _Torn(
        tuple(rows),
        b"".join(removed),
        any(map(_is_complete_row, removed)),
        sum(map(_is_json, removed)),
    )


@dataclass(frozen=True)
class _Lines:
    """The log as it would read after a repair, newest line first."""

    newest: tuple[bytes, ...]
    log: Segments

    def iter_lines_reversed(self) -> Iterator[bytes]:
        yield from reversed(self.newest)
        for _, ledger in reversed(self.log.closed()):
            yield from ledger.iter_lines_reversed()


def _repaired_tail(
    chain: str,
    cache_dir: Path | str | None,
    torn: _Torn,
    record: tuple[int, str] | None,
    seen: dict[str, Any],
) -> tuple[tuple[int, str] | None, str | None]:
    """``(tail, None)`` as the log would end once *torn*'s bytes are gone, or
    ``(None, why)`` when what is left contradicts the head record. *seen* is
    :func:`_walk_back`'s."""
    if record is not None and record[0] < 0:
        return None, "the head record is unreadable"
    if torn.holds_row:
        return None, "a complete row would have to be removed, and no re-seal does that"
    log = Segments(cache_dir, chain)
    seq, digest = _active_anchor(log)
    for line in filter(None, torn.rows):
        row = _strict_row(line)
        if row is None or (row["seq"], row["prev"]) != (seq + 1, digest):
            return None, _BROKEN_ROWS
        seq, digest = row["seq"], _hash(row)
    tail = seq, digest
    lines = _Lines(torn.rows, log)
    anchor = record or (0, GENESIS)
    if record is None and tail != anchor:
        return None, "the head record is missing"
    if tail[0] < anchor[0]:
        return None, _SEALED_ROW_LOST
    if tail != anchor and _walk_back(lines, anchor, seen) is None:
        return None, _NO_CHAIN
    return tail, None


# The rewrites below replace files under ``access_decision_lock``, which every
# append to them also holds. An append can sit up to two seconds between opening
# the file and writing (``paths.append_turn``), so a rewrite without that outer
# lock would leave its row on the replaced file.
def _repair_torn(
    chain: str,
    cache_dir: Path | str | None,
    torn: _Torn,
    tail: tuple[int, str],
    record: tuple[int, str] | None,
    principal: object,
) -> str | None:
    """Keep the removed bytes beside the log, then replace the log with its rows and
    one row recording the repair. Call under the lock. Returns the file the bytes
    went to.

    Each step is atomic, and the head record says the log is torn before the log
    changes, so a stop at any point leaves a chain a re-seal can finish.
    """
    digest = hashlib.sha256(torn.removed).hexdigest()
    saved = None
    if torn.removed:
        side = local.ledger(
            "access_decision_removed", cache_dir=cache_dir, key=f"{chain}.{digest[:16]}"
        )
        side.rewrite(torn.removed)
        saved = str(side.path)
    marker = _maintenance_row(
        tail,
        principal=principal,
        resource=_REPAIR_RESOURCE,
        reason_ref=f"repair/bytes:{len(torn.removed)}",
        store_id=f"removed:sha256:{digest}",
    )
    _mark_torn(chain, cache_dir, record)
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    rows = (*torn.rows, _canonical(marker).encode("ascii"))
    led.rewrite(b"".join(row + b"\n" for row in rows))
    _forget_positions(chain, cache_dir)
    return saved


def _forget_positions(chain: str, cache_dir: Path | str | None) -> None:
    """Drop what was remembered about where rows are in the file."""
    _CURSORS.pop((str(cache_dir), chain), None)
    _UNCHAINED.pop((str(cache_dir), chain), None)
    _DAMAGED.pop((str(cache_dir), chain), None)
    try:
        local.state("access_decision_cursor", cache_dir=cache_dir, key=chain).delete()
    except OSError:
        pass  # a cursor is checked against the row it names before it is used


def _torn_segments(
    chain: str, cache_dir: Path | str | None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The closed segments that hold a torn line, by name: those whose rows chain
    all the same, and those that are broken."""
    ending: list[str] = []
    broken: list[str] = []
    for entry, ledger in Segments(cache_dir, chain).closed():
        if not any(line and _split(line)[1] for line in ledger.iter_lines_from(0)):
            continue
        anchor = entry["first_seq"] - 1, entry["start_hash"]
        _, bad = _segment_rows(ledger.iter_lines_from(0), *anchor, entry)
        (ending if bad is None else broken).append(str(entry["name"]))
    return tuple(ending), tuple(broken)


def _check_tail(
    chain: str, cache_dir: Path | str | None, *, use_cursor: bool = True
) -> tuple[tuple[int, str], tuple[int, str] | None, str | None, bool]:
    """``(tail, head record, problem, torn)`` for *chain*. Call under the append lock.
    *torn* says a torn line follows the head record, so nothing may be sealed.

    A tail at most one row past the record is judged by :func:`_tail_problem`. A
    longer stretch is checked from the saved cursor when that still matches the file,
    else walked back to the record. Rows before a cursor are not read again here, and
    a refusal saved for the same head record and file end is repeated without a walk.
    :func:`verify_chain`, :func:`reseal_chain` and *use_cursor* false ignore both.
    Writes nothing.
    """
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    actual, pending, passed = _tail(chain, cache_dir)
    record = _record(chain, cache_dir)
    torn = passed or _head_torn(chain, cache_dir)
    if not torn and record is not None and actual[0] == record[0] + 1:
        torn = _torn_behind_newest(chain, cache_dir)
    if record is None or record[0] < 0 or actual[0] < record[0] + 2:
        return actual, record, _tail_problem(actual, record, pending), torn
    key = str(cache_dir), chain
    end = record, actual, led.size()
    if use_cursor and (
        _UNCHAINED.get(key) == end or _saved_broken(chain, cache_dir, record, actual[1], end[2])
    ):
        return actual, record, _NO_CHAIN, torn
    tail = None
    kept = _CURSORS.get(key)
    found = [_saved_cursor(chain, cache_dir, record)]
    if kept is not None and kept[0] == record:
        found.append(kept[1])
    # newest first: a sidecar that stopped being written is behind this process's copy
    for cursor in sorted(filter(None, found), reverse=True) if use_cursor else ():
        if tail is None and cursor[0] <= actual[0]:
            tail = _walk_forward(led, cursor)
    tail = tail or _walk_back(Segments(cache_dir, chain), record)
    if tail is None:
        _CURSORS.pop(key, None)
        _UNCHAINED[key] = end
        return actual, record, _NO_CHAIN, torn
    return tail, record, None, torn


def _unsealed_rows(tail: tuple[int, str], record: tuple[int, str] | None) -> int:
    return 0 if record is None else tail[0] - record[0]


def _head_start(chain: str, cache_dir: Path | str | None) -> tuple[int, str]:
    """The newest anchor the head record says rows were removed through."""
    try:
        stored = local.state("access_decision_head", cache_dir=cache_dir, key=chain).get()
    except ValueError:  # a corrupt record is reported by :func:`_record`
        return 0, GENESIS
    value = stored.value if stored is not None else None
    start = value.get("start") if isinstance(value, dict) else None
    if (
        isinstance(start, list)
        and len(start) == 2
        and isinstance(start[0], int)
        and isinstance(start[1], str)
    ):
        return start[0], start[1]
    return 0, GENESIS


def _save_head(
    chain: str,
    cache_dir: Path | str | None,
    row: Mapping[str, Any],
    *,
    start: tuple[int, str] | None = None,
) -> None:
    """Seal *row*. The head record's ``start`` is carried forward; only
    :func:`archive_due` gives a new one (athenaeum#4171)."""
    start = start or _head_start(chain, cache_dir)
    value: dict[str, Any] = {"seq": row["seq"], "hash": _hash(row)}
    if start[0]:
        value["start"] = list(start)
    local.state("access_decision_head", cache_dir=cache_dir, key=chain).put(value, expect=local.ANY)


def append_decision(
    *,
    right: Right | str,
    outcome: str,
    reason: Reason | str,
    principal: str | tuple[str, ...] | list[str] | None = None,
    identity_key: str | tuple[str, ...] | list[str] | None = None,
    kind: PrincipalKind | str = PrincipalKind.ANONYMOUS,
    on_behalf_of: str | tuple[str, ...] | list[str] | None = None,
    host: str | None = None,
    resource: str | None = None,
    store_id: str | None = None,
    request_id: str | None = None,
    policy_version: str | int | None = None,
    grant: str | None = None,
    act_authorship: Authorship | str | None = None,
    channel: Channel | str | None = None,
    reason_ref: str | None = None,
    chain: str = DEFAULT_CHAIN,
    cache_dir: Path | str | None = None,
    stands_unsealed: bool = False,
    bounds: Bounds | None = None,
    archive: bool = True,
) -> dict[str, Any]:
    """Append one decision row to *chain* and return it. Always writes.

    With *bounds* the chain is also rotated and archived (athenaeum#4171); neither
    can fail the append or change the row. With *archive* false (a summary row)
    nothing is compressed here; the interval timer is asked to do it.

    Raises :class:`AuditRefused` (an :class:`AuditUnwritable` and a
    :class:`ValueError`) for a field that is not a vocabulary member or an
    identifier, and :class:`AuditUnwritable` when the row cannot be made durable or
    the file's tail cannot be trusted. Neither writes anything.

    :class:`AuditUnsealed` is raised **after** the row is on disk: the log is
    unsealed (athenaeum#4160), or the head record could not be saved. A caller that
    denies on :class:`AuditUnwritable` denies, so while the log is unsealed a
    ``granted`` row is written as ``denied`` / ``audit-unwritable``. Pass
    *stands_unsealed* when the caller keeps its answer regardless (a single-user
    install), and the row is written as given. A row whose head record could not be
    saved may record ``outcome="granted"`` for a request the caller then denies, so
    a reader must treat a row as "a decision was attempted", never as proof that
    data was returned.
    """
    _check_chain(chain)
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise AuditRefused(f"outcome must be one of {sorted(OUTCOMES)}")
    if isinstance(policy_version, bool) or not isinstance(policy_version, (str, int, type(None))):
        raise AuditRefused("policy_version must be an integer, an identifier or None")
    body: dict[str, Any] = {
        "ts": now_iso(),
        "request_id": _identifier("request_id", request_id),
        "policy_version": (
            policy_version
            if isinstance(policy_version, int)
            else _identifier("policy_version", policy_version)
        ),
        "principal": _key("principal", principal),
        "identity_key": _key("identity_key", identity_key),
        "kind": _member("kind", PrincipalKind, kind),
        "on_behalf_of": _key("on_behalf_of", on_behalf_of),
        "host": _identifier("host", host),
        "right": _member("right", Right, right),
        "resource": _identifier("resource", resource, limit=MAX_RESOURCE),
        "store_id": _identifier("store_id", store_id),
        "outcome": outcome,
        "reason": _member("reason", Reason, reason),
        "grant": _identifier("grant", grant),
        "act_authorship": _member("act_authorship", Authorship, act_authorship, required=False),
        "channel": _member("channel", Channel, channel, required=False),
        "reason_ref": _identifier("reason_ref", reason_ref),
    }
    rotated = False
    try:
        with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
            # A signal handler that interrupted an append must not write between
            # that append's check and its row: the chain would fork.
            if nested:
                raise AuditUnwritable(
                    "the access decision log is unwritable: an append was interrupted"
                )
            (seq, prev), record, problem, torn = _check_tail(chain, cache_dir)
            if problem is not None:
                if problem == _NO_CHAIN and record is not None:
                    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
                    size = led.size()
                    if not _saved_broken(chain, cache_dir, record, prev, size):
                        _put_sidecar(chain, cache_dir, _broken_value(record, prev, size))
                raise AuditUnwritable(f"the access decision log is unwritable: {problem}")
            unsealed = torn or _unsealed_rows((seq, prev), record) >= 2
            # athenaeum#4171: a full or old file is closed only while sealed, and
            # before the new row, so a segment's age is its last row's.
            if bounds is not None and record == (seq, prev) and not torn:
                rotated = _rotate_if_due(chain, cache_dir, bounds, record)
            if unsealed and not stands_unsealed and outcome == "granted":
                body.update(outcome="denied", reason=Reason.AUDIT_UNWRITABLE.value, grant=None)
            row = {"seq": seq + 1, "prev": prev, **body}
            line = _canonical(row) + "\n"
            led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
            if torn and not _head_torn(chain, cache_dir):
                try:  # before the row: it outlasts a stop
                    _mark_torn(chain, cache_dir, record)
                except Exception as exc:  # the row is still written
                    # with no head record at all, a row would leave a log that no
                    # append or re-seal accepts: nothing is written instead
                    if record is None:
                        raise
                    _LOGGER.warning(
                        "access decision head record not marked: %s", type(exc).__name__
                    )
            offset = led.size()
            led.append_line(line)
            if unsealed:
                record = record or (0, GENESIS)
                _save_cursor(chain, cache_dir, record, (row["seq"], _hash(row), offset))
                raise AuditUnsealed(_UNSEALED_TORN if torn else _BEHIND, row)
            try:
                _save_head(chain, cache_dir, row)
            except Exception as exc:
                raise AuditUnsealed(
                    "the access decision log head record could not be saved "
                    f"({type(exc).__name__}); the row was written",
                    row,
                ) from exc
    except AuditUnsealed:
        _count("unsealed")
        raise
    except AuditUnwritable:
        _count("unlogged")
        raise
    except Exception as exc:  # any failure to make the row durable denies the request
        _count("unlogged")
        raise AuditUnwritable(
            f"the access decision log is unwritable: {type(exc).__name__}"
        ) from exc
    if bounds is not None and archive:
        _archive_after_append(chain, cache_dir, bounds, rotated)
    elif bounds is not None and not time_bounded():
        defer_archive(
            Segments(cache_dir, chain).id,
            lambda: archive_due(
                chain, cache_dir=cache_dir, bounds=bounds, max_source_bytes=INLINE_ARCHIVE_BYTES
            ),
        )
    return row


# -- bounds (athenaeum#4171) -------------------------------------------------

_ARCHIVE_RESOURCE = "access-log:archive"
_NOT_SEALED = "the log is not sealed"


def _witness(seq: int, digest: str) -> str:
    """What the row recording a removed segment says about where it ended."""
    return f"through:{seq}/hash:{digest}"


def _list_digest(archives: object) -> str:
    """The digest of a manifest's archive list: names, ends, modes and file hashes."""
    text = json.dumps(archives, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "archives:sha256:" + hashlib.sha256(text.encode("ascii")).hexdigest()


def _witnessed(row: Mapping[str, Any], start: tuple[int, str]) -> str | None:
    """The archive-list digest *row* records, when it is the row for *start*."""
    resource = row.get("resource")
    if (
        isinstance(resource, str)
        and resource.startswith(_ARCHIVE_RESOURCE + "/")
        and row.get("outcome") is None
        and row.get("reason_ref") == _witness(*start)
    ):
        return str(row.get("store_id"))
    return None


_STARTS_PAST = (
    "the retained chain starts past what the head record says was removed: "
    "rows were removed without being archived"
)


def _start_problem(
    manifest: Mapping[str, Any], sealed_start: tuple[int, str], recorded: str | None
) -> str | None:
    """Why the manifest's account of what was removed cannot be believed, or ``None``.

    *recorded* is what the newest retained row for the manifest's start says. The
    manifest is not covered by the chain, so the row and the head record must
    both back it. A manifest behind the head record is an archive cut short.
    """
    seq, digest = manifest["start"]
    if seq and recorded is None:
        return f"the log begins at seq {seq + 1} and no row records removing what came before"
    if _starts_past((seq, digest), sealed_start):
        return _STARTS_PAST
    if recorded != _list_digest(manifest["archives"]) if seq else manifest["archives"]:
        return "the archive list is not the one the chain recorded"
    return None


#: Said when everything but the head record agrees about what was archived
#: (athenaeum#4199): a release without log archiving rewrote the record without it.
_HEAD_NOTE_LOST = (
    "the head record lost its archive note, written by an older version; run "
    "`athenaeum access log reseal`"
)


def _starts_past(manifest_start: tuple[int, str], sealed_start: tuple[int, str]) -> bool:
    seq, digest = manifest_start
    past = bool(seq) and seq == sealed_start[0] and digest != sealed_start[1]
    return past or seq > sealed_start[0]


def _recorded_for(log: Segments, start: tuple[int, str]) -> dict[str, Any] | None:
    """The newest retained row recording the removal through *start*."""
    needle = _witness(*start).encode("ascii")
    for line in log.iter_lines_reversed():
        if needle not in line:
            continue
        for row in filter(None, map(_strict_row, _row_lines(line))):
            if _witnessed(row, start) is not None:
                return row
    return None


def _lost_start(chain: str, cache_dir: Path | str | None) -> tuple[int, str] | None:
    """The ``(seq, hash)`` the head record should name as removed through, when it
    names none and the rest of the log agrees about it; else ``None``.

    The manifest, the newest archive entry, the first retained row and the row
    recording the removal must agree. The archived files must also hash to what is
    recorded, which a caller checks (:func:`_archive_files_problem`) before it takes
    the append lock: hashing them must not hold up a writer. They are not unpacked:
    each was walked to its end before its hash was recorded (:func:`_prepare_retire`),
    and the hash is in the removal row the chain covers. ``verify --archived`` walks
    them again.
    """
    try:
        stored = local.state("access_decision_head", cache_dir=cache_dir, key=chain).get()
        if stored is None or not isinstance(stored.value, dict) or "start" in stored.value:
            return None
        log = Segments(cache_dir, chain)
        manifest = log.manifest()
        start = manifest["start"][0], manifest["start"][1]
        archives = manifest["archives"]
        if not start[0] or not archives:
            return None
        newest = archives[-1]
        if (newest["last_seq"], newest["last_hash"]) != start:
            return None
        line = next((raw for raw in log.snapshot_lines() if raw), b"")
        first = _strict_row(next(iter(_row_lines(line)), b""))
        if first is None or (first["seq"], first["prev"]) != (start[0] + 1, start[1]):
            return None
        removal = _recorded_for(log, start)
        # a row the head record has not reached proves nothing: anyone can append one
        if removal is None or removal["seq"] > stored.value["seq"]:
            return None
        if _witnessed(removal, start) != _list_digest(archives):
            return None
        kept = [entry["name"] for entry in archives if entry.get("mode") != "drop"]
        if not all(log.archive(name).present() for name in kept):
            return None
        return start
    except Exception:  # noqa: BLE001 - anything unreadable stays broken
        return None


def _removed_ranges(archives: list[dict[str, Any]]) -> tuple[str, ...]:
    """``seq a-b archived`` or ``seq a-b DROPPED`` for each run of one kind."""
    runs: list[tuple[str, int, int]] = []
    for entry in archives:
        kind = "DROPPED" if entry.get("mode") == "drop" else "archived"
        if runs and runs[-1][0] == kind:
            runs[-1] = kind, runs[-1][1], entry["last_seq"]
        else:
            runs.append((kind, entry["first_seq"], entry["last_seq"]))
    return tuple(f"seq {first}-{last} {kind}" for kind, first, last in runs)


def _restore_start(
    chain: str, cache_dir: Path | str | None, *, apply: bool, principal: object
) -> dict[str, Any] | None:
    """What the head record's lost note covers, restored with *apply*: the Reseal
    fields describing it, or ``None`` when it lost none."""
    if not verify_chain(chain, cache_dir=cache_dir).head_note_lost:
        return None
    with held_lock("access_ledger_archive_lock", cache_dir=cache_dir):
        # The archive lock keeps the archives and the manifest as they are.
        kept = Segments(cache_dir, chain)
        if _archive_files_problem(kept, kept.manifest()) is not None:
            return None
        with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
            if nested:
                raise AuditUnwritable("the re-seal interrupted an append; run it again")
            start = _lost_start(chain, cache_dir)
            if start is None:
                return None
            log = Segments(cache_dir, chain)
            removal = _recorded_for(log, start)
            covers = {
                "head_start": start[0],
                "removed_rows": _removed_ranges(log.manifest()["archives"]),
                "removed_at": removal["ts"] if removal is not None else "",
            }
            if not apply:
                return covers
            tail, record, problem, torn = _check_tail(chain, cache_dir, use_cursor=False)
            if problem is not None or torn or tail != record:
                raise AuditUnwritable("the log changed during the re-seal; run it again")
            marker = _maintenance_row(
                tail,
                principal=principal,
                resource=_REPAIR_RESOURCE,
                reason_ref=f"repair/start:{start[0]}",
                store_id=f"start:sha256:{start[1]}",
            )
            led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
            led.append_line(_canonical(marker) + "\n")
            _save_head(chain, cache_dir, marker, start=start)
            _forget_positions(chain, cache_dir)
    return covers


def _unreached_removal(chain: str, cache_dir: Path | str | None) -> str | None:
    """Why a re-seal must not run: the only row backing the manifest's start is one
    the head record has not reached. Sealing it would make it evidence."""
    try:
        with held_lock("access_decision_lock", cache_dir=cache_dir):
            record = _record(chain, cache_dir)
            log = Segments(cache_dir, chain)
            begins = log.manifest()["start"]
            start = begins[0], begins[1]
            if record is None or not _starts_past(start, _head_start(chain, cache_dir)):
                return None
            row = _recorded_for(log, start)
    except Exception:  # noqa: BLE001 - the re-seal reports what it cannot read
        return None
    if row is None or row["seq"] <= record[0]:
        return None
    return (
        f"the row at seq {row['seq']} recording a removal is past the head record, "
        "so nothing vouches for it"
    )


def reseal_would_repair(chain: str = DEFAULT_CHAIN, *, cache_dir: Path | str | None = None) -> bool:
    """Whether ``reseal --apply`` would repair the active file of *chain*."""
    with held_lock("access_decision_lock", cache_dir=cache_dir):
        torn = _torn(chain, cache_dir)
        if torn is None:
            return False
        record = _record(chain, cache_dir)
        return _repaired_tail(chain, cache_dir, torn, record, {})[0] is not None


def _advice(chain: str, cache_dir: Path | str | None) -> str:
    """The end of a message about damage: what a re-seal can do about it."""
    if reseal_would_repair(chain, cache_dir=cache_dir):
        return "`athenaeum access log reseal` shows the repair"
    return "a re-seal cannot repair it"


def closed_stray(chain: str = DEFAULT_CHAIN, *, cache_dir: Path | str | None = None) -> str | None:
    """The name of a closed segment holding a line that is not a row and not a cut-off
    write, else ``None``. :func:`verify_chain` does not accept it."""
    for entry, ledger in Segments(cache_dir, chain).closed():
        if any(line and _stray(line) for line in ledger.iter_lines_from(0)):
            return str(entry["name"])
    return None


def _damage_advice(chain: str, cache_dir: Path | str | None) -> str:
    """What to run for damage in the active file."""
    if reseal_would_repair(chain, cache_dir=cache_dir):
        return "run `athenaeum access log reseal`"
    return (
        "a re-seal cannot repair it; `athenaeum access log verify` names the row where "
        "the chain breaks"
    )


def _rotate_if_due(
    chain: str,
    cache_dir: Path | str | None,
    bounds: Bounds,
    tail: tuple[int, str],
) -> bool:
    """Close the active file when it is due. Call under the lock, with *tail* sealed."""
    try:
        log = Segments(cache_dir, chain)
        if not log.due_rotation(bounds, "ts"):
            return False
        key = str(cache_dir), chain
        # an inode can be used again, so the first line is part of the mark
        mark = (
            log.active().file_id(),
            next(log.active().iter_lines_from(0), b""),
        )
        if _DAMAGED.get(key) == mark:  # read once; a repair replaces the file
            return False
        _DAMAGED.pop(key, None)
        if _active_damage(chain, cache_dir, tail[0]) is not None:
            _DAMAGED[key] = mark
            _LOGGER.warning(
                "access decision log not rotated: a torn line sits among its rows; %s",
                _damage_advice(chain, cache_dir),
            )
            return False
        rows = (p for raw in log.active().iter_lines_from(0) if raw for p in _row_lines(raw))
        first = _strict_row(next(rows, b""))
        newest = next(log.active().iter_reversed(), None)
        if first is None or newest is None:
            return False
        log.rotate(
            {
                "name": log.name(first["seq"]),
                "first_seq": first["seq"],
                "start_hash": first["prev"],
                "last_seq": tail[0],
                "last_hash": tail[1],
                "newest": newest["ts"],
            }
        )
        _CURSORS.pop((str(cache_dir), chain), None)
        _UNCHAINED.pop((str(cache_dir), chain), None)
        local.state("access_decision_cursor", cache_dir=cache_dir, key=chain).delete()
    except Exception as exc:  # noqa: BLE001 - the row is sealed; rotation waits
        _LOGGER.warning("access decision log not rotated: %s", type(exc).__name__)
        return False
    return True


def _maintenance_row(tail: tuple[int, str], **fields: Any) -> dict[str, Any]:
    """A row recording maintenance, not a decision: the decision fields are null."""
    row: dict[str, Any] = dict.fromkeys(FIELDS)
    row.update(seq=tail[0] + 1, prev=tail[1], ts=now_iso(), channel=Channel.CLI.value)
    row.update(fields)
    return row


def archive_due(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    bounds: Bounds,
    max_source_bytes: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Archive (or drop) every segment of *chain* that a bound has reached.

    With *max_source_bytes*, a segment that would take the call past it is left
    for a caller that has the time: the librarian run or ``access log archive``.

    Compression runs outside the append lock. For each segment a row recording where
    it ended is appended and sealed first, and the file is removed only after that.
    An unsealed or broken chain is left as it is.
    """
    _check_chain(chain)
    log = Segments(cache_dir, chain)
    lock = local.try_lock("access_ledger_archive_lock", cache_dir=cache_dir)
    with holding_ledger_lock(), lock as mine:
        left = max_source_bytes
        while mine and (entry := log.due_archive(bounds)) is not None:
            size = log.segment(entry["name"]).size()
            if left is not None:
                if size > left:
                    return
                left -= size
            if progress is not None:
                progress(f"decision log {chain}: {bounds.at_limit} {entry['name']}, {size} bytes")
            made = _prepare_retire(chain, cache_dir, log, entry, bounds)
            if made is None:
                return
            with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
                if nested:
                    return
                tail, record, problem, torn = _check_tail(chain, cache_dir)
                if problem is not None or tail != record or torn:
                    return
                manifest = log.manifest()
                after = [e for e in manifest["archives"] if e["name"] != entry["name"]]
                after.append({**made, "mode": bounds.at_limit})
                row = _maintenance_row(
                    tail,
                    resource=f"{_ARCHIVE_RESOURCE}/{bounds.at_limit}/{entry['name']}/"
                    f"{made.get('sha256', '-')}",
                    reason_ref=_witness(entry["last_seq"], entry["last_hash"]),
                    store_id=_list_digest(after),
                )
                log.active().append_line(_canonical(row) + "\n")
                removed = entry["last_seq"], entry["last_hash"]
                _save_head(chain, cache_dir, row, start=removed)
                log.retire(made, bounds.at_limit)


def _segment_rows(
    lines: Iterable[bytes], seq: int, digest: str, entry: Mapping[str, Any]
) -> tuple[int, int | None]:
    """Walk a closed segment from the anchor before it: ``(rows, bad seq)``.

    ``bad seq`` is ``None`` when every row chains and the last is the one *entry*
    recorded.
    """
    rows = 0
    cut = False
    for raw in lines:
        if not raw:  # a blank line holds no row and breaks no chain
            continue
        pieces = _row_lines(raw)
        # a torn line is tolerated only as the segment's last line
        if cut or _stray(raw) or (pieces and _split(raw)[1] and pieces != [raw]):
            return rows, seq + 1
        cut = not pieces
        for line in pieces:
            row = _strict_row(line)
            if row is None or (row["seq"], row["prev"]) != (seq + 1, digest):
                return rows, seq + 1
            seq, digest = row["seq"], _hash(row)
            rows += 1
    ended = (seq, digest) == (entry["last_seq"], entry["last_hash"])
    return rows, None if ended else seq + 1


def _may_advance(
    chain: str, cache_dir: Path | str | None, log: Segments, entry: dict[str, Any] | None
) -> str | None:
    """Why *entry* must not be removed, or ``None``.

    The state must already pass :func:`verify_chain`'s rules for the start of the
    chain, *entry* must be the first listed segment and follow that start, and the
    head record must be at that start (or at *entry*'s end, an archive cut short).
    Otherwise archiving would write a fresh record over a removal and hide it.
    With *entry* ``None`` only the rules that do not depend on one are applied.
    """
    with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
        if nested:
            return "an append was interrupted"
        tail, record, broken, torn = _check_tail(chain, cache_dir)
        if broken is not None or tail != record or torn:
            return _NOT_SEALED
        manifest = log.manifest()
        sealed_start = _head_start(chain, cache_dir)
        start = manifest["start"][0], manifest["start"][1]
        row = _recorded_for(log, start) if start[0] else None
        recorded = _witnessed(row, start) if row is not None else None
    problem = _start_problem(manifest, sealed_start, recorded)
    if problem is not None:
        return problem
    first = entry or next(iter(manifest["segments"]), None)
    end = (first["last_seq"], first["last_hash"]) if first else None
    if sealed_start not in (start if start[0] else (0, GENESIS), end):
        return "the head record and the manifest disagree about what was removed"
    if entry is None:
        return None
    follows = (entry["first_seq"], entry["start_hash"]) == (start[0] + 1, start[1])
    if manifest["segments"][0] != entry or not follows:
        return "a segment before the oldest one left is missing"
    return None


def _prepare_retire(
    chain: str,
    cache_dir: Path | str | None,
    log: Segments,
    entry: dict[str, Any],
    bounds: Bounds,
) -> dict[str, Any] | None:
    """*entry* as it will be recorded, or ``None`` when removing it would hide something.

    It must pass :func:`_may_advance` and walk to the hash recorded when it was
    closed. In archive mode the compressed copy is made here, is what gets walked,
    and its hash is recorded. Nothing is removed here.
    """
    why = _may_advance(chain, cache_dir, log, entry)
    made = dict(entry)
    if why is None:
        seq, digest = entry["first_seq"] - 1, entry["start_hash"]
        if bounds.at_limit == "drop":
            lines = log.segment(entry["name"]).iter_lines_from(0)
        else:
            log.compress(entry)
            made["sha256"] = log.archive(entry["name"]).digest()
            lines = log.archive(entry["name"]).iter_gzip_lines()
        _, bad = _segment_rows(lines, seq, digest, entry)
        if bad is None:
            return made
        why = f"it breaks at seq {bad}"
        if bounds.at_limit != "drop":
            log.archive(entry["name"]).remove()
    _LOGGER.warning("access decision log not archived: %s; run `athenaeum access log verify`", why)
    return None


# -- archive maintenance (athenaeum#4171) ------------------------------------

#: A deliberately slow rate for planning whether an archive fits in the time left.
ARCHIVE_SECONDS_PER_GIB = 120.0

#: Named wherever an operator is told archiving is waiting on them.
ARCHIVE_COMMAND = "athenaeum access log archive --apply"


@dataclass(frozen=True)
class ArchiveStatus:
    """One ledger's waiting archive work.

    ``bytes`` is what a bound says should leave now. ``large`` means an ordinary
    append will not do it. ``refused`` says why archiving will not happen at all.
    """

    ledger: str
    bytes: int = 0
    large: bool = False
    refused: str | None = None
    applied: bool = False
    deferred: str | None = None

    def describe(self) -> str:
        """One line an operator can act on; ``""`` when there is nothing to say."""
        if self.refused:
            hint = (
                "; run `athenaeum access log reseal --apply`"
                if self.refused == _NOT_SEALED
                else "; run `athenaeum access log verify`"
            )
            return f"{self.ledger}: archiving is REFUSED: {self.refused}{hint}"
        if self.deferred:
            return (
                f"{self.ledger}: archiving of {self.bytes} bytes is due and deferred: "
                f"{self.deferred}; run `{ARCHIVE_COMMAND}`"
            )
        if self.applied:
            return f"{self.ledger}: archived {self.bytes} bytes"
        if not self.bytes:
            return ""
        how = "too large for an ordinary append" if self.large else "due"
        return f"{self.ledger}: {self.bytes} bytes to archive ({how}); run `{ARCHIVE_COMMAND}`"


def archive_status(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    bounds: Bounds,
) -> list[ArchiveStatus]:
    """The :class:`ArchiveStatus` of the decision chain and of the audit ledger.

    Changes nothing and compresses nothing.
    """
    _check_chain(chain)
    found = []
    for label, which in ((f"decision log {chain}", chain), ("access audit ledger", None)):
        try:
            log = Segments(cache_dir, which)
            due = log.due(bounds)
            size = sum(n for _, n in due)
            refused = None
            if which is not None and log.manifest()["segments"] + log.manifest()["archives"]:
                refused = _may_advance(which, cache_dir, log, None)
            elif which is not None and due:
                refused = _may_advance(which, cache_dir, log, None)
            if refused == _NOT_SEALED and not due:
                refused = None
            found.append(
                ArchiveStatus(label, size, any(n > INLINE_ARCHIVE_BYTES for _, n in due), refused)
            )
        except Exception as exc:  # noqa: BLE001 - a status reports, it never crashes
            found.append(ArchiveStatus(label, refused=f"it cannot be read: {type(exc).__name__}"))
    return found


def run_archive(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    bounds: Bounds,
    seconds_left: Callable[[], float | None] = lambda: None,
    progress: Callable[[str], None] | None = None,
) -> list[ArchiveStatus]:
    """Do every due rotation and archive of both ledgers now, however large.

    *seconds_left* says how long the caller has (``None``: no limit). A ledger
    whose estimated time is longer is deferred, not started. A refused ledger is
    left exactly as it is.
    """
    done = []
    for status, which in zip(
        archive_status(chain, cache_dir=cache_dir, bounds=bounds), (chain, None), strict=True
    ):
        if status.refused or not status.bytes:
            done.append(status)
            continue
        left = seconds_left()
        needed = 10 + status.bytes / 2**30 * ARCHIVE_SECONDS_PER_GIB
        if left is not None and needed > left:
            why = f"about {needed:.0f}s needed and {max(left, 0):.0f}s left"
            done.append(replace(status, deferred=why))
            continue
        try:
            if which is None:
                rotate_audit_if_due(cache_dir=cache_dir, bounds=bounds)
                archive_due_audit(cache_dir=cache_dir, bounds=bounds, progress=progress)
            else:
                _rotate_now(which, cache_dir, bounds)
                archive_due(which, cache_dir=cache_dir, bounds=bounds, progress=progress)
            remaining = sum(n for _, n in Segments(cache_dir, which).due(bounds))
        except Exception as exc:  # noqa: BLE001 - one ledger's failure is reported
            done.append(replace(status, refused=f"it failed: {type(exc).__name__}: {exc}"))
            continue
        if remaining:
            why = "it did not finish (another process may be archiving)"
            done.append(replace(status, bytes=remaining, deferred=why))
        else:
            done.append(replace(status, applied=True))
    return done


def _rotate_now(chain: str, cache_dir: Path | str | None, bounds: Bounds) -> None:
    """Close the active file of *chain* when it is due, without a decision to append."""
    with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
        if nested:
            return
        tail, record, problem, torn = _check_tail(chain, cache_dir)
        if problem is None and record == tail and not torn:
            _rotate_if_due(chain, cache_dir, bounds, tail)


def _archive_after_append(
    chain: str, cache_dir: Path | str | None, bounds: Bounds, rotated: bool
) -> None:
    try:
        if time_bounded():
            return
        log = Segments(cache_dir, chain)
        if log.check_due(rotated=rotated, clock=time.monotonic()):
            archive_due(
                chain, cache_dir=cache_dir, bounds=bounds, max_source_bytes=INLINE_ARCHIVE_BYTES
            )
    except Exception as exc:  # noqa: BLE001 - the decision stands whatever this does
        _LOGGER.warning("access decision log not archived: %s", type(exc).__name__)


@dataclass(frozen=True)
class ArchiveVerification:
    """The result of :func:`verify_archives`: how many archived segments and rows
    hold, or the first ``problem``."""

    chain: str
    ok: bool
    segments: int = 0
    rows: int = 0
    dropped: int = 0
    problem: str | None = None


def verify_archives(
    chain: str = DEFAULT_CHAIN, *, cache_dir: Path | str | None = None
) -> ArchiveVerification:
    """Check every archived segment of *chain* against what was recorded for it.

    Each must walk from the anchor before it to the seq and hash saved when it was
    archived, each must follow the one before (from genesis), and the last must end
    where the live chain begins. A dropped segment has no file; its anchors are
    still checked. The live chain is :func:`verify_chain`'s.
    """
    _check_chain(chain)
    log = Segments(cache_dir, chain)
    segments = rows = dropped = 0

    def result(ok: bool, why: str | None = None) -> ArchiveVerification:
        return ArchiveVerification(chain, ok, segments, rows, dropped, why)

    try:
        with local.lock("access_decision_lock", cache_dir=cache_dir):
            manifest = log.manifest()
        seq, digest = 0, GENESIS
        for entry in manifest["archives"]:
            name = entry["name"]
            if (entry["first_seq"], entry["start_hash"]) != (seq + 1, digest):
                return result(False, f"archive {name} does not follow the one before it")
            if entry.get("mode") == "drop":
                seq, digest = entry["last_seq"], entry["last_hash"]
                dropped += 1
                continue
            packed = log.archive(name)
            if not packed.present():
                return result(False, f"archive {name} is not there")
            found, bad = _segment_rows(packed.iter_gzip_lines(), seq, digest, entry)
            if bad is not None:
                return result(
                    False,
                    f"archive {name} breaks at seq {bad}, or does not end where it did "
                    "when it was archived",
                )
            seq, digest = entry["last_seq"], entry["last_hash"]
            rows += found
            segments += 1
        if [seq, digest] != manifest["start"]:
            return result(False, "the archives do not reach the start of the live chain")
    except Exception as exc:  # noqa: BLE001 - a verification reports, it never crashes
        return result(False, f"the archive cannot be read: {type(exc).__name__}")
    return result(True)


def log_decision(
    *,
    vault: bool = False,
    sensitive: bool = False,
    audit_reads: bool = True,
    **fields: Any,
) -> dict[str, Any] | None:
    """Append the decision when :func:`should_log` says so; ``None`` when it need not be.

    *fields* are :func:`append_decision`'s arguments. A bad or missing ``right`` or
    ``outcome`` raises :class:`AuditRefused`, like every other refused field.
    """
    try:
        right, outcome = fields["right"], fields["outcome"]
    except KeyError as exc:
        raise AuditRefused(f"{exc.args[0]} is required") from exc
    if not should_log(
        right,
        outcome,
        reason=fields.get("reason"),
        vault=vault,
        sensitive=sensitive,
        audit_reads=audit_reads,
    ):
        return None
    return append_decision(**fields)


@dataclass(frozen=True)
class ChainVerification:
    """The result of walking a chain.

    :attr:`sealed` is the ``seq`` the head record names and :attr:`unsealed` the
    number of rows after it. An intact chain may have unsealed rows.
    """

    chain: str
    ok: bool
    rows: int
    head: str
    bad_seq: int | None = None
    problem: str | None = None
    sealed: int = 0
    unsealed: int = 0
    sealed_head: str = GENESIS
    #: ``seq`` and hash of the row before the oldest retained one: ``0`` and
    #: genesis until a segment has been archived or dropped.
    start_seq: int = 0
    start_hash: str = GENESIS
    #: Compressed segments the chain records, present and unchanged.
    archived: int = 0
    #: A torn line in the active file waits for a re-seal; rows after the head
    #: record are unsealed while it does.
    torn: bool = False
    #: Closed segments ending in a torn line. Their rows chain; nothing to do.
    torn_segments: tuple[str, ...] = ()
    #: The only fault is a head record that lost its archive note; a re-seal restores it.
    head_note_lost: bool = False


def verify_chain(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    expect_head: str | None = None,
) -> ChainVerification:
    """Walk *chain* from its first row. The first bad ``seq`` is named.

    Detects an edited row (the next row's ``prev`` no longer matches, and a row
    whose bytes are not its own canonical form), a removed row (a ``seq`` gap or
    a wrong ``prev``), a non-JSON line and a row with unknown fields. It also
    checks the saved head record: the row it names must still hash to it, and the
    log must not end before it. Rows after it are counted as unsealed.
    *expect_head* is an external anchor on top of that, compared with the newest
    row, or with the sealed head (:attr:`ChainVerification.sealed_head`) when two or
    more rows are unsealed.
    """
    _check_chain(chain)
    log = Segments(cache_dir, chain)
    # The head record, the start anchor and the extent of the rows are taken under
    # the append lock, so a concurrent append or rotation is never seen half done.
    # The active file is also read through there for torn lines; the chain walk
    # runs outside it. The archive lock keeps the segments in place.
    try:
        with held_lock("access_ledger_archive_lock", cache_dir=cache_dir):
            closed_damage = _closed_damage(chain, cache_dir)
            with held_lock("access_decision_lock", cache_dir=cache_dir):
                manifest = log.manifest()
                start = manifest["start"][0], manifest["start"][1]
                lines = log.snapshot_lines()
                record = _record(chain, cache_dir)
                sealed_start = _head_start(chain, cache_dir)
                torn = _head_torn(chain, cache_dir) or _torn(chain, cache_dir) is not None
                active_damage = _sealed_active_damage(chain, cache_dir, record)
            damage = closed_damage or active_damage()
            if damage is not None and closed_damage is None:
                damage = damage[0], f"{damage[1]}; {_advice(chain, cache_dir)}"
            segments = _torn_segments(chain, cache_dir)[0]
            found: list[str] = []
            result = _walk_chain(chain, lines, record, start, expect_head, found, torn)
            result = replace(result, torn=torn, torn_segments=segments)
            if not result.ok:
                if result.problem and result.problem.startswith(_STRAY):
                    why = f"{result.problem}; {_advice(chain, cache_dir)}"
                    return replace(result, problem=why)
                return result
            if damage is not None:
                return replace(result, ok=False, bad_seq=damage[0], problem=damage[1])
            problem = _start_problem(manifest, sealed_start, found[-1] if found else None)
            lost = False
            files = _archive_files_problem(log, manifest)  # before the append lock
            if problem is not None and files is None:
                with held_lock("access_decision_lock", cache_dir=cache_dir):
                    lost = _lost_start(chain, cache_dir) is not None
                problem = _HEAD_NOTE_LOST if lost else problem
            problem = problem or files
    except Exception as exc:  # noqa: BLE001 - a verification reports, it never crashes
        return ChainVerification(
            chain,
            False,
            0,
            GENESIS,
            1,
            f"the segments or their manifest cannot be read: {type(exc).__name__}: {exc}",
        )
    if problem is None:
        return replace(result, archived=_kept(manifest))
    return replace(
        result, ok=False, bad_seq=start[0] + 1, problem=problem, head_note_lost=lost
    )


def _kept(manifest: Mapping[str, Any]) -> int:
    return sum(1 for entry in manifest["archives"] if entry.get("mode") != "drop")


def _archive_files_problem(log: Segments, manifest: Mapping[str, Any]) -> str | None:
    """A compressed segment the chain says exists that is gone or changed."""
    for entry in manifest["archives"]:
        if entry.get("mode") != "drop":
            digest = log.archive(entry["name"]).digest()
            if digest is None:
                return f"archive {entry['name']} is not there"
            if digest != entry.get("sha256"):
                return f"archive {entry['name']} is not the file that was archived"
    return None


def _walk_chain(
    chain: str,
    lines: Iterable[bytes],
    record: tuple[int, str] | None,
    start: tuple[int, str],
    expect_head: str | None,
    witnesses: list[str],
    torn: bool,
) -> ChainVerification:
    """:func:`verify_chain` over *lines* from the *start* anchor.

    Collects in *witnesses* what each row for *start* records."""
    sealed = max(record[0], 0) if record is not None else 0
    start_seq, prev = start
    last = start_seq
    at_record = start[1] if record is not None and record[0] == start_seq else GENESIS

    def result(ok: bool, seq: int | None = None, why: str | None = None) -> ChainVerification:
        unsealed = max(last - sealed, 0) if record is not None else 0
        return ChainVerification(
            chain,
            ok,
            last - start_seq,
            prev,
            seq,
            why,
            sealed,
            unsealed,
            at_record,
            start_seq,
            start[1],
        )

    def bad(seq: int, why: str) -> ChainVerification:
        if record is not None and seq > sealed:
            why = f"{why} (after seq {sealed}, the last sealed row)"
        return result(False, seq, why)

    for whole, raw in ((w, p) for w in lines if w for p in (_row_lines(w) or [b""])):
        if _stray(whole):
            return bad(last + 1, _STRAY)
        if not raw:  # nothing but what a cut-off write left
            continue
        line = raw.decode("utf-8", errors="replace")
        expected = last + 1
        try:
            row = json.loads(line)
        except ValueError:
            return bad(expected, "not a JSON line")
        if not isinstance(row, dict) or set(row) != set(FIELDS):
            return bad(expected, "row does not have the decision-log fields")
        if row["seq"] != expected:
            return bad(expected, f"expected seq {expected}, found {row['seq']!r}")
        if row["prev"] != prev:
            return bad(expected, "prev does not match the previous row")
        if line != _canonical(row):
            return bad(expected, "row is not in canonical form")
        prev = _hash(row)
        last = expected
        if record is not None and last == record[0]:
            at_record = prev
        if start_seq and (recorded := _witnessed(row, start)) is not None:
            witnesses.append(recorded)
    if record is None:
        if last:
            return result(False, last, "the head record is missing")
    elif last < record[0]:
        return result(
            False,
            last + 1,
            _SHORTER,
        )
    elif at_record != record[1]:
        return result(
            False,
            max(sealed, 1),
            "the row the head record names does not match it: the log was changed",
        )
    behind = record is not None and (last - sealed >= 2 or torn)
    anchored = at_record if behind else prev
    if expect_head is not None and expect_head != anchored:
        return result(False, last + 1, "head does not match the expected head")
    return result(True)


@dataclass(frozen=True)
class LogStatus:
    """The cheap answer to "can this chain be appended to, and is it sealed?".

    ``state`` is ``"sealed"``, ``"unsealed"`` or ``"broken"``, or ``"busy"`` when
    this thread is already inside the append lock and nothing was read. At most the head record
    and the rows after it are read, and with a saved cursor only the rows from the
    cursor on: :func:`verify_chain` walks the whole chain.
    """

    state: str
    sealed: int = 0
    unsealed: int = 0
    problem: str | None = None
    #: A torn line follows the head record.
    torn: bool = False
    #: Appends are refused. A broken chain can still record: damage behind the
    #: newest rows is something an append does not read.
    refuses: bool = False
    #: The head record lost its archive note (athenaeum#4199).
    head_note_lost: bool = False


def log_status(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    use_cursor: bool = True,
) -> LogStatus:
    """The :class:`LogStatus` of *chain*. A chain that does not exist creates no file.

    By default the answer is the one the next append would get, except that a torn
    line among sealed rows, which an append does not read, makes the chain broken. With *use_cursor*
    false every row after the head record is read, so a row changed behind a saved
    cursor is reported.
    """
    _check_chain(chain)
    try:
        led = Segments(cache_dir, chain)
        if next(led.iter_lines_reversed(), None) is None and _record(chain, cache_dir) is None:
            return LogStatus("sealed")
        if holds_lock("access_decision_lock", cache_dir=cache_dir):
            return LogStatus("busy")
        closed_damage = _closed_damage(chain, cache_dir)
        with held_lock("access_decision_lock", cache_dir=cache_dir):
            tail, record, problem, torn = _check_tail(chain, cache_dir, use_cursor=use_cursor)
            start_problem, lost = None, False
            begins = Segments(cache_dir, chain).manifest()["start"]
            if _starts_past((begins[0], begins[1]), _head_start(chain, cache_dir)):
                lost = _lost_start(chain, cache_dir) is not None
                start_problem = _HEAD_NOTE_LOST if lost else _STARTS_PAST
            active_damage = _sealed_active_damage(chain, cache_dir, record)
        damage = closed_damage or active_damage()
        if damage is not None and closed_damage is None:
            damage = damage[0], f"{damage[1]}; {_advice(chain, cache_dir)}"
        refuses = problem is not None
        if problem is None and damage:
            problem = damage[1]
        problem = problem or start_problem
    except Exception as exc:  # noqa: BLE001 - a status reports, it never crashes
        why = f"it cannot be read: {type(exc).__name__}"
        return LogStatus("broken", problem=why, refuses=True)
    sealed = max(record[0], 0) if record is not None else 0
    if problem is not None:
        return LogStatus(
            "broken",
            sealed,
            problem=problem,
            torn=torn,
            refuses=refuses,
            head_note_lost=lost and problem == _HEAD_NOTE_LOST,
        )
    behind = _unsealed_rows(tail, record) if record is not None or not torn else tail[0]
    state = "unsealed" if behind >= 2 or torn else "sealed"
    return LogStatus(state, sealed, behind, torn=torn)


def note_unlogged(reads: int) -> None:
    """Add *reads* (may be negative) to the run's tally of unlogged decisions."""
    _count("unlogged", reads)


def run_log_report(*, cache_dir: Path | str | None = None) -> dict[str, object] | None:
    """What a run summary says about the log, or ``None`` when there is nothing to say.

    The two counts are those since the previous report in this process. Counted
    reads not yet written are written first (athenaeum#4171).
    """
    flush_counts()
    with _TALLY_LOCK:
        # a count can fall: a summary that failed and was later written
        counted = {key: max(0, _TALLY[key] - _REPORTED[key]) for key in _TALLY}
        _REPORTED.update(_TALLY)
    status = log_status(cache_dir=cache_dir)
    if status.state == "busy":  # a signal landed inside an append: nothing to read
        if not any(counted.values()):
            return None
        status = LogStatus("broken" if counted["unlogged"] else "sealed")
    state = status.state
    if state == "sealed":
        if not any(counted.values()):
            return None
        state = "unwritable" if counted["unlogged"] else "sealed"
    elif state == "broken":
        # still recording: the summary must not say the rows are being lost
        state = "unwritable" if status.refuses or counted["unlogged"] else "damaged"
    return {
        "state": state,
        "unsealed_rows": status.unsealed,
        "logged_unsealed": counted["unsealed"],
        "unlogged": counted["unlogged"],
    }


@dataclass(frozen=True)
class Reseal:
    """What :func:`reseal_chain` found: ``rows`` unsealed, ``first_seq`` to ``last_seq``.

    :attr:`first` and :attr:`last` are the rows at those ends, to look at before
    sealing; :attr:`supersedes` is the seq of an earlier re-seal row that was
    written but never took effect.
    """

    chain: str
    ok: bool
    rows: int = 0
    first_seq: int = 0
    last_seq: int = 0
    applied: bool = False
    problem: str | None = None
    first: Mapping[str, Any] | None = None
    last: Mapping[str, Any] | None = None
    supersedes: int | None = None
    #: Bytes of cut-off writes found in the active file, and where ``apply`` kept
    #: them. ``torn`` is also true when only a newline was missing.
    torn: bool = False
    torn_bytes: int = 0
    saved_to: str | None = None
    #: Closed segments holding a torn line, left as they are.
    torn_segments: tuple[str, ...] = ()
    #: Closed segments with a torn line that is not their last: broken, not changed.
    broken_segments: tuple[str, ...] = ()
    #: Whole JSON values (none of them a row) among the removed bytes.
    removed_values: int = 0
    #: The seq the head record's lost archive note ends at, restored by ``apply``,
    #: the rows it covers by kind, and when the newest removal was recorded.
    head_start: int = 0
    removed_rows: tuple[str, ...] = ()
    removed_at: str = ""


def reseal_chain(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    apply: bool = False,
    principal: str | tuple[str, ...] | list[str] | None = None,
) -> Reseal:
    """:func:`_reseal_rows`, then restore an archive note the head record lost.

    The note is restored only when :func:`verify_chain` finds nothing else wrong
    (athenaeum#4199), by appending a ``resource="access-log:repair"`` row and
    saving the head record with it. Every other disagreement is left as it is.
    """
    refusal = _unreached_removal(chain, cache_dir)
    if refusal is not None:
        return Reseal(chain, False, problem=refusal)
    found = _reseal_rows(chain, cache_dir=cache_dir, apply=apply, principal=principal)
    if not found.ok:
        return found
    who = _key("principal", principal)
    try:
        covers = _restore_start(chain, cache_dir, apply=apply, principal=who)
    except Exception as exc:
        raise AuditUnwritable(f"the re-seal was not completed: {type(exc).__name__}") from exc
    if covers is None:
        return found
    return replace(found, applied=found.applied or apply, **covers)


def _reseal_rows(
    chain: str = DEFAULT_CHAIN,
    *,
    cache_dir: Path | str | None = None,
    apply: bool = False,
    principal: str | tuple[str, ...] | list[str] | None = None,
) -> Reseal:
    """Check the unsealed rows of *chain* and, with *apply*, seal them.

    A torn line in the active file is taken out first (athenaeum#4199): the bytes that
    are no row are copied to a file beside the log, removed, and a row with
    ``resource="access-log:repair"`` records their length and hash; the re-seal then
    follows. No complete row is ever removed. A closed segment is not changed.

    Under the append lock, every row after the head record must chain from the
    record's hash; otherwise nothing is changed and ``ok`` is false. No saved cursor
    is used. Applying appends one row and then moves the head record to it. That row
    records maintenance, not a decision, so its ``right``, ``outcome``, ``reason``
    and ``kind`` are null: ``resource="access-log:reseal"``, *principal* when given,
    and the count and seq range in ``reason_ref``. When an earlier re-seal row never
    took effect (the head record was not saved), ``reason_ref`` also names it as
    superseded. A sealed chain has ``rows == 0`` and is left alone. Rows before the
    head record are not read: :func:`verify_chain` walks those. Raises
    :class:`AuditUnwritable` when the re-seal cannot be written.
    """
    _check_chain(chain)
    who = _key("principal", principal)
    status = log_status(chain, cache_dir=cache_dir)
    repaired: dict[str, Any] = {}
    try:
        with held_lock("access_ledger_archive_lock", cache_dir=cache_dir):
            segments, broken = _torn_segments(chain, cache_dir)
            repaired.update(torn_segments=segments, broken_segments=broken)
        if status.state == "sealed" and status.unsealed == 0:
            with held_lock("access_decision_lock", cache_dir=cache_dir):
                if _torn(chain, cache_dir) is None:
                    return Reseal(chain, True, torn_segments=segments, broken_segments=broken)
        with held_lock("access_decision_lock", cache_dir=cache_dir) as nested:
            if nested:
                raise AuditUnwritable("the re-seal interrupted an append; run it again")
            led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
            record = _record(chain, cache_dir)
            torn = _torn(chain, cache_dir)
            if torn is not None:
                waiting: dict[str, Any] = {}
                after, refusal = _repaired_tail(chain, cache_dir, torn, record, waiting)
                if after is None:
                    return Reseal(chain, False, problem=refusal, torn=True)
                repaired.update(
                    torn=True, torn_bytes=len(torn.removed), removed_values=torn.whole_values
                )
                if not apply:
                    behind = after[0] - (record[0] if record else 0)
                    return Reseal(
                        chain,
                        True,
                        behind,
                        after[0] - behind + 1,
                        after[0],
                        first=waiting.get("first"),
                        last=waiting.get("last"),
                        supersedes=waiting.get("marker"),
                        **repaired,
                    )
                repaired["saved_to"] = _repair_torn(chain, cache_dir, torn, after, record, who)
                record = _record(chain, cache_dir)
            if record is None or record[0] < 0:
                return Reseal(chain, False, problem="the head record is missing or unreadable")
            seen: dict[str, Any] = {}
            tail = _walk_back(Segments(cache_dir, chain), record, seen)
            if tail is None:
                actual = _tail(chain, cache_dir)[0]
                why = _SEALED_ROW_LOST if actual[0] < record[0] else _NO_CHAIN
                return Reseal(chain, False, problem=why)
            rows = tail[0] - record[0]
            found = Reseal(
                chain,
                True,
                rows,
                record[0] + 1,
                tail[0],
                first=seen.get("first"),
                last=seen.get("last"),
                supersedes=seen.get("marker"),
            )
            found = replace(found, **repaired)
            if not apply or (rows == 0 and not _head_torn(chain, cache_dir)):
                return found
            note = f"reseal/rows:{rows}/seq:{found.first_seq}-{found.last_seq}"
            if found.supersedes is not None:
                note += f"/supersedes:{found.supersedes}"
            marker = _maintenance_row(
                tail, principal=who, resource=_RESEAL_RESOURCE, reason_ref=note
            )
            led.append_line(_canonical(marker) + "\n")
            _save_head(chain, cache_dir, marker)
            _forget_positions(chain, cache_dir)
    except Exception as exc:
        raise AuditUnwritable(f"the re-seal was not completed: {type(exc).__name__}") from exc
    return replace(found, applied=True)


class ChainBroken(RuntimeError):
    """:func:`export_head` refused: the chain did not verify.

    :attr:`verification` is the failed :class:`ChainVerification`, naming the
    ``seq`` where the walk first broke and why.
    """

    def __init__(self, verification: ChainVerification) -> None:
        super().__init__(
            f"chain {verification.chain}: broken at seq {verification.bad_seq}: "
            f"{verification.problem}"
        )
        self.verification = verification


def export_head(chain: str = DEFAULT_CHAIN, *, cache_dir: Path | str | None = None) -> str:
    """The hash to anchor outside the machine (:data:`GENESIS` when empty), verified.

    It is the newest row's hash, except on an unsealed chain, where it is the sealed
    head: unsealed rows are not tamper-evident, so they are never anchored.

    Walks the chain with :func:`verify_chain` first and returns that walk's own
    head, so a saved anchor is never taken from a tampered log. Raises
    :class:`ChainBroken` when the chain does not verify, and ``ValueError`` for a
    bad chain name.
    """
    result = verify_chain(chain, cache_dir=cache_dir)
    if not result.ok:
        raise ChainBroken(result)
    return result.sealed_head if result.unsealed >= 2 or result.torn else result.head
