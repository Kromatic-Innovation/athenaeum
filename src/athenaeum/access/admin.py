# SPDX-License-Identifier: Apache-2.0
"""Break-glass: a time-boxed, audited, read-only emergency grant (athenaeum#3298).

Part of the access epic athenaeum#3282.

The four administration rights (``manage-policy``, ``manage-identities``, ``erase``
and ``break-glass``) are checked independently: holding one says nothing about the
others. ``erase`` and ``break-glass`` default to the policy's operator for a store
that no grant names the right on (:func:`athenaeum.access.decision.decide`).

A break-glass grant is an act on a local channel by a holder of ``break-glass``:

* it lets one principal **read** one store until it expires, and nothing else: it
  never authorises ``propose``, ``write``, ``compile`` or any act;
* it records the requester (the principal it is for) and the approver at
  ``declared``, and the principal that ran the act;
* the reason text is kept in a separate admin value in the cache directory (outside
  every store and the corpus); the grant and every log row carry only ``reason_ref``;
* an expired or revoked grant authorises nothing. Expiry is judged at decision time
  against an injectable clock, never by a sweep;
* a read it permits is logged as ``granted-break-glass`` and always written, and
  ``athenaeum status`` lists the active grants to the store's owner.

Records live in the ``access_break_glass`` local kind, reasons in
``access_break_glass_reason``. :func:`active_for` is what the authorizer asks on a
read; the gated operations (:func:`grant`, :func:`revoke`, :func:`list_grants`) take
the authorizer that decides the act, so this module never imports it.

Layering: L3 (access). Imports the access package's own tier-0 modules, the clock
and the local storage kinds.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from athenaeum.access.directories.base import parse_duration
from athenaeum.access.policy import Policy
from athenaeum.access.vocab import IdentityProof, Reason, Right
from athenaeum.clock import now_iso, parse_ts_utc
from athenaeum.request_context import RequestContext
from athenaeum.storage import local


class Authorizer(Protocol):
    """What this module needs of the access authorizer that decides an act.

    :class:`athenaeum.access.AccessAuthorizer` is one. It is named here, not imported,
    because the authorizer imports this module to look up grants on a read.
    """

    @property
    def policy(self) -> Any: ...

    def check_act(
        self,
        caller: RequestContext,
        right: Right,
        location: str = ...,
        *,
        resource: str | None = ...,
        reason_ref: str | None = ...,
    ) -> Any: ...


__all__ = [
    "ADMIN_RIGHTS",
    "MAX_GRANT_SECONDS",
    "AdminRefused",
    "Authorizer",
    "BreakGlassGrant",
    "Clock",
    "active_for",
    "active_grants",
    "grant",
    "list_grants",
    "read_reason",
    "revoke",
]

#: The four administration rights: each has its own holders.
ADMIN_RIGHTS: frozenset[Right] = frozenset(
    {Right.MANAGE_POLICY, Right.MANAGE_IDENTITIES, Right.ERASE, Right.BREAK_GLASS}
)

#: The time source; tests pass a fixed one.
Clock = Callable[[], datetime]

_KIND = "access_break_glass"
_REASON_KIND = "access_break_glass_reason"
_DOC_VERSION = 1
#: Longest reason text kept (bytes).
MAX_REASON_BYTES = 16_384
#: The longest a break-glass grant may last: 30 days.
MAX_GRANT_SECONDS = 30 * 86_400
_PRINCIPAL = re.compile(r"(person|service):[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}")


class AdminRefused(Exception):
    """An administration act was refused. ``message`` is what the caller is told."""

    def __init__(self, message: str, reason: Reason | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


@dataclass(frozen=True)
class BreakGlassGrant:
    """One emergency read grant. Holds no reason text, only ``reason_ref``."""

    id: str
    to: str
    store: str
    requester: str
    approver: str
    granted_by: str | None
    created_at: str
    expires_at: str
    reason_ref: str
    revoked_at: str | None = None

    @property
    def proof(self) -> str:
        """How the requester and the approver were identified: always ``declared``."""
        return IdentityProof.DECLARED.value

    def status(self, now: datetime) -> str:
        """``revoked``, ``expired`` or ``active`` as of *now*."""
        if self.revoked_at is not None:
            return "revoked"
        expires = parse_ts_utc(self.expires_at)
        if expires is None or expires <= now:
            return "expired"
        return "active"

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        """The record as plain data (no reason text), with its ``status`` when *now* is given."""
        out: dict[str, Any] = {
            "id": self.id,
            "to": self.to,
            "store": self.store,
            "requester": self.requester,
            "requester_proof": self.proof,
            "approver": self.approver,
            "approver_proof": self.proof,
            "granted_by": self.granted_by,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "reason_ref": self.reason_ref,
            "revoked_at": self.revoked_at,
        }
        if now is not None:
            out["status"] = self.status(now)
        return out


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def _from_dict(raw: Mapping[str, Any]) -> BreakGlassGrant | None:
    try:
        revoked = raw.get("revoked_at")
        return BreakGlassGrant(
            id=str(raw["id"]),
            to=str(raw["to"]),
            store=str(raw["store"]),
            requester=str(raw["requester"]),
            approver=str(raw["approver"]),
            granted_by=str(raw["granted_by"]) if raw.get("granted_by") else None,
            created_at=str(raw["created_at"]),
            expires_at=str(raw["expires_at"]),
            reason_ref=str(raw["reason_ref"]),
            revoked_at=str(revoked) if revoked else None,
        )
    except (KeyError, TypeError):
        return None


def _read(cache_dir: Path | str | None) -> tuple[list[BreakGlassGrant], str | None]:
    """The stored grants and the version they were read at. A bad record is skipped."""
    try:
        stored = local.state(_KIND, cache_dir=cache_dir).get()
    except ValueError:
        return [], None
    if stored is None:
        return [], None
    doc = stored.value
    rows = doc.get("grants") if isinstance(doc, dict) else None
    out = [g for g in (_from_dict(r) for r in rows or [] if isinstance(r, dict)) if g is not None]
    return out, stored.version


#: The grants last read for a cache folder and the stores declared then, and their file's
#: stamp: the authorizer asks at every read (athenaeum#4575).
_KEPT: dict[Any, tuple[local.State, Any, tuple[BreakGlassGrant, ...]]] = {}
#: A file changed more recently is read each time: on a disk with a coarse clock a second
#: change could leave the same stamp.
_SETTLED_NS = 2_000_000_000


def _stored(cache_dir: Path | str | None) -> tuple[BreakGlassGrant, ...]:
    """The stored grants, read again only when their file changed. Which of them are in force,
    and for whom, is not kept: a grant that is revoked, or that expires, ends at the next
    read."""
    key = str(local.cache_root(cache_dir)), local.store_locations()
    kept = _KEPT.get(key)
    if kept is not None and kept[0].stamp() == kept[1]:
        return kept[2]
    place = local.state(_KIND, cache_dir=cache_dir)
    stamp = place.stamp()
    grants = tuple(_read(cache_dir)[0])
    # ExFAT and FAT keep no change time and give the modified time for it, so an equal pair
    # proves nothing; the grants are then read each time (athenaeum#4574).
    if stamp is None or (
        stamp[0] != stamp[1] and max(stamp[:2]) < time.time_ns() - _SETTLED_NS
    ):
        if len(_KEPT) > 16:
            _KEPT.clear()
        _KEPT[key] = place, stamp, grants
    else:
        _KEPT.pop(key, None)
    return grants


def _write(grants: list[BreakGlassGrant], expect: str | None, cache_dir: Path | str | None) -> None:
    doc = {"version": _DOC_VERSION, "grants": [g.to_dict() for g in grants]}
    local.state(_KIND, cache_dir=cache_dir).put(doc, expect=expect)


def active_grants(
    *,
    cache_dir: Path | str | None = None,
    now: datetime | None = None,
    store: str | None = None,
) -> list[BreakGlassGrant]:
    """Every grant in force at *now* (not expired, not revoked), for *store* when given."""
    moment = _aware(now) if now is not None else _utc_now()
    grants = _stored(cache_dir)
    return [g for g in grants if g.status(moment) == "active" and store in (None, g.store)]


def active_for(
    principal: str | None,
    *,
    cache_dir: Path | str | None = None,
    now: datetime | None = None,
) -> tuple[tuple[str, str, str], ...]:
    """``(store, grant id, reason_ref)`` of each grant in force for *principal* at *now*.

    The authorizer asks this on a read. Unreadable storage is no grant: a failure here
    can only narrow what a caller reads.
    """
    if not principal:
        return ()
    try:
        grants = active_grants(cache_dir=cache_dir, now=now)
    except (OSError, ValueError, local.LocalRefusal):
        return ()
    return tuple((g.store, g.id, g.reason_ref) for g in grants if g.to == principal)


def read_reason(reason_ref: str, *, cache_dir: Path | str | None = None) -> str | None:
    """The reason text kept under *reason_ref* (an admin read; never put in a log row)."""
    stored = local.state(_REASON_KIND, cache_dir=cache_dir, key=reason_ref).get()
    if stored is None or not isinstance(stored.value, dict):
        return None
    text = stored.value.get("reason")
    return text if isinstance(text, str) else None


def _principal(value: str, what: str) -> str:
    text = (value or "").strip()
    if _PRINCIPAL.fullmatch(text) is None:
        raise AdminRefused(f"{what} must be person:<id> or service:<id>, not {value!r}")
    return text


def _probe_store(authorizer: Authorizer) -> str:
    """A store name to decide an act that names no store (listing, an unknown grant id)."""
    policy = authorizer.policy
    names = sorted(policy.stores) if isinstance(policy, Policy) else []
    return names[0] if names else "break-glass"


def _duration_seconds(value: object) -> float:
    """*value* as seconds, longer than zero and at most :data:`MAX_GRANT_SECONDS`."""
    try:
        seconds = parse_duration(value)
    except (ValueError, OverflowError):
        raise AdminRefused(
            f"--expires {value!r} is not a duration (seconds or text like '4h')"
        ) from None
    if not seconds > 0:
        raise AdminRefused("--expires must be longer than zero")
    if not seconds <= MAX_GRANT_SECONDS:
        raise AdminRefused(
            f"--expires {value!r} is longer than the limit of {MAX_GRANT_SECONDS // 86_400} days"
        )
    return seconds


def _refuse_act(verdict: Any) -> AdminRefused:
    return AdminRefused(verdict.message or "not-permitted", verdict.reason)


def _decide_act(
    authorizer: Authorizer,
    caller: RequestContext,
    store: str,
    reason_ref: str | None = None,
) -> Any:
    verdict = authorizer.check_act(
        caller,
        Right.BREAK_GLASS,
        store,
        resource=f"store:{store}",
        reason_ref=reason_ref,
    )
    if not verdict.allowed:
        raise _refuse_act(verdict)
    return verdict


def grant(
    authorizer: Authorizer,
    caller: RequestContext,
    *,
    to: str,
    store: str,
    expires: object,
    approver: str,
    reason: str,
    cache_dir: Path | str | None = None,
    clock: Clock | None = None,
) -> BreakGlassGrant:
    """Create a read-only grant for *to* on *store* that lapses after *expires*.

    *caller* must hold ``break-glass`` and arrive by a local channel; the decision is
    logged, with the new grant's ``reason_ref``, before anything is written. The request's
    own arguments (principal formats, *expires* up to :data:`MAX_GRANT_SECONDS`, a
    non-empty *reason*) are validated before the act is decided, so a rejected request
    logs no ``granted`` row. A caller that does not hold the right, or names a store
    the policy lacks, is refused with ``not-permitted`` before *store* is looked at;
    the one exception is an install with no ``access:`` block, which declares no store.
    The *reason* text goes to the admin value, never to the log.
    """
    # Everything about the request itself is checked first, so a rejected request never
    # leaves a ``granted`` row for a grant that was not made. None of these checks says
    # anything about stores or permissions.
    holder = _principal(to, "--to")
    approved_by = _principal(approver, "--approver")
    seconds = _duration_seconds(expires)
    text = reason.strip() if isinstance(reason, str) else ""
    if not text:
        raise AdminRefused("a reason is required (--reason-file is empty)")
    if len(text.encode("utf-8")) > MAX_REASON_BYTES:
        raise AdminRefused(f"the reason is longer than {MAX_REASON_BYTES} bytes")
    policy = authorizer.policy
    if isinstance(policy, Policy) and policy.is_single_owner:
        # No store is declared, so there is none to hint at: refuse before logging an act
        # for a grant that cannot be made.
        raise AdminRefused(f"unknown store {store!r}")
    grant_id = "bg-" + secrets.token_hex(8)
    reason_ref = f"{grant_id}-reason"
    # Then the holder check, before the store is looked at: a caller without the right,
    # or naming a store the policy does not have, is told only ``not-permitted``.
    verdict = _decide_act(authorizer, caller, store, reason_ref)
    if not isinstance(policy, Policy) or store not in policy.stores:
        raise AdminRefused(f"unknown store {store!r}")
    now = _aware(clock()) if clock is not None else _utc_now()
    record = BreakGlassGrant(
        id=grant_id,
        to=holder,
        store=store,
        requester=holder,
        approver=approved_by,
        granted_by=verdict.actor,
        created_at=now_iso(now),
        expires_at=now_iso(now + timedelta(seconds=seconds)),
        reason_ref=reason_ref,
    )
    local.state(_REASON_KIND, cache_dir=cache_dir, key=reason_ref).put(
        {"reason": text, "grant": grant_id}, expect=None
    )
    grants, version = _read(cache_dir)
    _write([*grants, record], version, cache_dir)
    return record


def revoke(
    authorizer: Authorizer,
    caller: RequestContext,
    grant_id: str,
    *,
    cache_dir: Path | str | None = None,
    clock: Clock | None = None,
) -> BreakGlassGrant:
    """End a grant now. The same holder check as :func:`grant`; an unknown id is refused."""
    grants, version = _read(cache_dir)
    found = next((g for g in grants if g.id == grant_id), None)
    # A caller without the right is refused whatever the id is.
    _decide_act(
        authorizer,
        caller,
        found.store if found else _probe_store(authorizer),
        found.reason_ref if found else None,
    )
    if found is None:
        raise AdminRefused(f"unknown grant {grant_id!r}")
    now = _aware(clock()) if clock is not None else _utc_now()
    ended = BreakGlassGrant(**{**found.__dict__, "revoked_at": found.revoked_at or now_iso(now)})
    _write([ended if g.id == grant_id else g for g in grants], version, cache_dir)
    return ended


def list_grants(
    authorizer: Authorizer,
    caller: RequestContext,
    *,
    cache_dir: Path | str | None = None,
    clock: Clock | None = None,
) -> list[tuple[BreakGlassGrant, str]]:
    """Every grant with its status (``active``, ``expired`` or ``revoked``).

    Listing needs ``break-glass`` too, on each store a grant names; the caller sees
    only the grants on stores it holds the right for.
    """
    now = _aware(clock()) if clock is not None else _utc_now()
    grants, _ = _read(cache_dir)
    out: list[tuple[BreakGlassGrant, str]] = []
    if not grants:
        # Still one decision, so an unauthorised caller is refused and logged.
        _decide_act(authorizer, caller, _probe_store(authorizer))
        return out
    held: dict[str, bool] = {}
    for g in grants:
        if g.store not in held:
            try:
                _decide_act(authorizer, caller, g.store)
                held[g.store] = True
            except AdminRefused:
                held[g.store] = False
        if held[g.store]:
            out.append((g, g.status(now)))
    if not out:
        raise AdminRefused("not-permitted", Reason.NO_GRANT)
    return out
