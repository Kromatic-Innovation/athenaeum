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
row. :func:`append_decision` compares the file's actual tail with it first and
refuses on a mismatch, so a tampered tail is never re-hashed into a valid chain;
:func:`verify_chain` makes the same comparison, so an edited last row or a
truncated tail is detected. One row ahead of the record (a crash between the line
and the record) is accepted and healed by the next append. The record lives beside
the log, so an attacker who can rewrite both is only caught by an external anchor
(:func:`export_head`, ``verify --expect-head``).

Layering: tier 3 access. Imports :mod:`athenaeum.storage.local` and the tier-0
vocabularies.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.access.vocab import Authorship, Channel, PrincipalKind, Reason, Right
from athenaeum.clock import now_iso
from athenaeum.storage import local

__all__ = [
    "AuditRefused",
    "AuditUnwritable",
    "ChainBroken",
    "ChainVerification",
    "DEFAULT_CHAIN",
    "FIELDS",
    "GENESIS",
    "MAX_IDENTIFIER",
    "MAX_KEY_PART",
    "MAX_KEY_PARTS",
    "OUTCOMES",
    "append_decision",
    "export_head",
    "log_decision",
    "should_log",
    "verify_chain",
]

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
        return "the log is shorter than its head record: the tail was removed"
    return "the log's newest row does not match its head record: the tail was changed"


def _tail(chain: str, cache_dir: Path | str | None) -> tuple[tuple[int, str], str | None]:
    """The newest row's ``(seq, hash)`` and its ``prev`` (``None`` when empty)."""
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    for row in led.iter_reversed():
        seq = row.get("seq")
        if isinstance(seq, int):
            prev = row.get("prev")
            return (seq, _hash(row)), prev if isinstance(prev, str) else None
    return (0, GENESIS), None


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
) -> dict[str, Any]:
    """Append one decision row to *chain* and return it. Always writes.

    Raises :class:`AuditRefused` (an :class:`AuditUnwritable` and a
    :class:`ValueError`) for a field that is not a vocabulary member or an
    identifier, and :class:`AuditUnwritable` when the row cannot be made durable or
    the file's tail disagrees with the saved head. A refused field or a tail
    mismatch writes nothing. One failure does leave a row behind: when the head
    record cannot be saved after the row was appended, :class:`AuditUnwritable` is
    raised but the row is already on disk (the next append heals the record). That
    row may record ``outcome="granted"`` for a request the caller then denies, so a
    reader must treat a row as "a decision was attempted", never as proof that data
    was returned.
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
    try:
        with local.lock("access_decision_lock", cache_dir=cache_dir):
            (seq, prev), pending = _tail(chain, cache_dir)
            problem = _tail_problem((seq, prev), _record(chain, cache_dir), pending)
            if problem is not None:
                raise AuditUnwritable(f"the access decision log is unwritable: {problem}")
            row = {"seq": seq + 1, "prev": prev, **body}
            line = _canonical(row) + "\n"
            local.ledger("access_decision_log", cache_dir=cache_dir, key=chain).append_line(line)
            local.state("access_decision_head", cache_dir=cache_dir, key=chain).put(
                {"seq": row["seq"], "hash": _hash(row)}, expect=local.ANY
            )
    except AuditUnwritable:
        raise
    except Exception as exc:  # any failure to make the row durable denies the request
        raise AuditUnwritable(
            f"the access decision log is unwritable: {type(exc).__name__}"
        ) from exc
    return row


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
    """The result of walking a chain."""

    chain: str
    ok: bool
    rows: int
    head: str
    bad_seq: int | None = None
    problem: str | None = None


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
    compares the tail with the saved head record, which catches a changed or
    dropped tail (and a missing record on a non-empty chain); *expect_head* is an
    external anchor on top of that.
    """
    _check_chain(chain)
    led = local.ledger("access_decision_log", cache_dir=cache_dir, key=chain)
    # Read the log and its head record under the append lock, so a concurrent
    # append (row, then record) is never seen half done as a removed tail.
    with local.lock("access_decision_lock", cache_dir=cache_dir):
        text = led.read_all()
        record = _record(chain, cache_dir)
    prev = GENESIS
    count = 0
    last_prev: str | None = None

    def bad(seq: int, why: str) -> ChainVerification:
        return ChainVerification(chain, False, count, prev, seq, why)

    for line in text.split("\n"):
        if not line:
            continue
        expected = count + 1
        try:
            row = json.loads(line)
        except ValueError:
            return bad(expected, "line is not JSON")
        if not isinstance(row, dict):
            return bad(expected, "line is not a row")
        if tuple(sorted(row)) != tuple(sorted(FIELDS)):
            return bad(expected, "row fields are not the decision-log fields")
        if row["seq"] != expected:
            return bad(expected, f"expected seq {expected}, found {row['seq']!r}")
        if row["prev"] != prev:
            return bad(expected, "prev does not match the previous row")
        if line != _canonical(row):
            return bad(expected, "row is not in canonical form")
        last_prev = prev
        prev = _hash(row)
        count += 1
    problem = _tail_problem((count, prev), record, last_prev)
    if problem is not None:
        at = count + 1 if record is not None and record[0] > count else max(count, 1)
        return ChainVerification(chain, False, count, prev, at, problem)
    if expect_head is not None and expect_head != prev:
        return ChainVerification(
            chain, False, count, prev, count + 1, "head does not match the expected head"
        )
    return ChainVerification(chain, True, count, prev)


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
    """The hash of the chain's newest row (:data:`GENESIS` when empty), verified.

    Walks the chain with :func:`verify_chain` first and returns that walk's own
    head, so a saved anchor is never taken from a tampered log. Raises
    :class:`ChainBroken` when the chain does not verify, and ``ValueError`` for a
    bad chain name.
    """
    result = verify_chain(chain, cache_dir=cache_dir)
    if not result.ok:
        raise ChainBroken(result)
    return result.head
