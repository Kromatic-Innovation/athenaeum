# SPDX-License-Identifier: Apache-2.0
"""The access module as the storage facade's authorizer (athenaeum#3282, athenaeum#3292).

:func:`authorizer` builds an :class:`AccessAuthorizer`, the object
:func:`athenaeum.storage.open_store` is given as ``authorizer=`` (directly, or
through :func:`authorizing`, which installs :func:`authorizer` as the factory for
every store opened inside an entry point). Storage never imports this module.

One check, in order
-------------------
1. The operation maps to a right (:data:`OP_RIGHTS`); an unknown operation is
   refused and, having no right to record, writes no log row.
2. The caller resolves. A system caller (``RequestContext.system(name)``) maps
   by name (:data:`SYSTEM_PRINCIPALS`): ``cli``, ``hook`` and ``hand-edit`` are
   the operator, ``scheduled`` and ``librarian`` are the store's librarian,
   ``unattributed`` and ``serve`` are anonymous, and any other name is refused.
3. Today's checks (:class:`athenaeum.storage.authz.DefaultAuthorizer`) run: a
   read-only location, a store declaration without compile, and the per-caller
   vault read grant still refuse exactly as before.
4. With an ``access:`` block, :func:`athenaeum.access.decide` must also allow
   the right on ``loc:<location>``. Without one (a single-user install) step 3
   is the whole answer, so every right is kept unchanged.
5. The decision is logged (:func:`athenaeum.access.log_decision`) before the
   answer is returned, so before any backend is touched. Under an ``access:``
   block a row that cannot be written, or cannot be sealed, denies
   (``audit-unwritable``); an unsealed log still records the denied decision
   (athenaeum#4160). A single-user install keeps today's answer, and a warning
   names the failure: no right it holds today depends on the log. The warning is
   written once per process, and the count once at exit.

The owner's local work does not depend on the log. Under an ``access:`` block
the install's owner working through a local channel (the command line, a hook,
the librarian, a local stdio server) keeps the answer when the row cannot be
written, exactly as a single-user install does, with the same warning and
count. A caller over HTTP, and anyone who is not the owner, is refused.

An agent is a ``(person, host)`` pair (``docs/design/access.md``): it is known
and active exactly when its person resolves. A client the principal registry
does not list is still its person's agent and never holds more than that
person, and a policy that configures ``hosts:`` refuses an HTTP client it
does not list (athenaeum#3297). An agent whose person does not resolve is an
unknown principal.

Which decisions are logged is :func:`athenaeum.access.should_log`'s rule:
every write, act and refusal, and every read of a vault (a sensitive location
or one outside the corpus). Any other read is logged when the store's
``audit_reads`` says so; it defaults to true under an ``access:`` block and to
false for a single-user install, whose ordinary reads stay unlogged.

The engine's own granted reads that would be logged are counted and written as
one summary row per location and operation
(:mod:`athenaeum.storage.ledger_bounds`, athenaeum#4171): on a single-user
install, and under an ``access:`` block when the caller is the local owner and
the store does not write ``audit_reads: true``
(:meth:`AccessAuthorizer.summarises_own_read`). Every other decision is a row of
its own.

The module is named ``authorization`` so that its name does not shadow the
facade function ``athenaeum.access.authorizer``, which lives here.

Layering: L3 (access). Imports the storage seam, the tier-0 request context and
the access package's own modules.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from athenaeum.access import admin
from athenaeum.access.audit import (
    DEFAULT_CHAIN,
    UNSEALED_CAUTION,
    AuditUnsealed,
    AuditUnwritable,
    append_decision,
    log_decision,
    note_unlogged,
    should_log,
)
from athenaeum.access.decision import LOCAL_CHANNELS, AccessContext, decide
from athenaeum.access.policy import Policy, PolicyError, load_policy
from athenaeum.access.principals import PrincipalRegistry, PrincipalsError
from athenaeum.access.source import stamper
from athenaeum.access.vocab import Authorship, Channel, IdentityProof, PrincipalKind, Reason, Right
from athenaeum.config import resolve_access_own_reads
from athenaeum.request_context import RequestContext
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    Bounds,
    DefaultAuthorizer,
    Segments,
    StorageAdapter,
    available_adapters,
    count_read,
    countable_read,
    flush_counts,
    is_own_read,
    local,
    note_unlogged_refusal,
    using_authorizer,
    using_stamper,
)
from athenaeum.storage import AuthzDecision as Decision

_LOGGER = logging.getLogger(__name__)

#: Decisions the log did not take cleanly in this process, by ``(cache dir, failure,
#: whether the row was written)``. Each key is warned about once and counted after
#: that (athenaeum#4159, athenaeum#4160).
_UNLOGGED: dict[tuple[str, str, bool], int] = {}
_UNLOGGED_LOCK = threading.RLock()


def _warn_unlogged(cache_dir: Path | str | None, exc: AuditUnwritable) -> None:
    """Count one decision the log did not seal; warn at the first one only."""
    written = isinstance(exc, AuditUnsealed)
    if not written:
        _note_lost("access decision log", cache_dir, type(exc).__name__)
    key = (str(cache_dir), str(exc), written)
    with _UNLOGGED_LOCK:
        count = _UNLOGGED[key] = _UNLOGGED.get(key, 0) + 1
    if count != 1:
        return
    if written:
        _LOGGER.warning(
            "access decision recorded but not sealed: %s. Run `athenaeum access log "
            "verify` to check the log, then `athenaeum access log reseal` to list the "
            "rows and `athenaeum access log reseal --apply` to seal them. %s Later "
            "decisions recorded the same way are counted and reported at exit.",
            exc,
            UNSEALED_CAUTION,
        )
    else:
        _LOGGER.warning(
            "access decision not logged: %s. Run `athenaeum access log verify` to "
            "check the log. Later decisions lost the same way are counted and "
            "reported at exit.",
            exc,
        )


#: Rows of an access ledger lost for the local owner in this process, by
#: ``(cache dir, ledger)`` (athenaeum#4160). Counted, warned about once.
_LOST: dict[tuple[str, str], int] = {}


def _record_lost(cache_dir: Path, detail: str) -> None:
    """Leave the note ``doctor`` reads, in the hooks' degradation ledger. Never raises.

    Written here because this layer may not import :mod:`athenaeum.hook_status`,
    which reads it (``read_recent_events``).
    """
    row = {
        "ts": datetime.now(UTC).isoformat(),
        "hook": "access",
        "event": "access_row_lost",
        "detail": detail,
    }
    try:
        local.ledger("hook_degradation", cache_dir=cache_dir).append_line(json.dumps(row) + "\n")
    except (OSError, local.LocalRefusal):
        pass


def _note_lost(ledger: str, cache_dir: Path | str | None, why: str) -> None:
    """Count one lost row; at the first, warn and leave a note for ``doctor``."""
    key = (str(cache_dir), ledger)
    with _UNLOGGED_LOCK:
        count = _LOST[key] = _LOST.get(key, 0) + 1
    if count == 1:
        _record_lost(local.cache_root(cache_dir), f"{ledger}: {why}")


def _report_lost() -> None:
    """At exit, note how many rows each ledger lost in this process."""
    with _UNLOGGED_LOCK:
        lost = dict(_LOST)
    for (cache_dir, ledger), count in lost.items():
        if ledger != "access decision log":  # _report_unlogged says that one
            _LOGGER.warning("%s: %d row(s) not written in this run", ledger, count)
        _record_lost(Path(cache_dir), f"{ledger}: {count} row(s) in one run")


atexit.register(_report_lost)


def _forget_unlogged(cache_dir: Path | str | None) -> None:
    """Drop the exit report for decisions not logged: a later summary recorded them."""
    with _UNLOGGED_LOCK:
        for key in [k for k in _UNLOGGED if k[0] == str(cache_dir) and not k[2]]:
            del _UNLOGGED[key]


def _report_unlogged() -> None:
    """Warn with the final count of each failure; runs at interpreter exit."""
    with _UNLOGGED_LOCK:
        counted = list(_UNLOGGED.items())
        _UNLOGGED.clear()
    for (_, problem, written), count in counted:
        if count > 1:
            what = "were recorded unsealed" if written else "were not logged"
            _LOGGER.warning("%d access decisions %s: %s", count, what, problem)


atexit.register(_report_unlogged)
# Registered after it, so it runs before it: a flush that cannot write is reported.
atexit.register(flush_counts)

#: How long a registry a server read at start-up is trusted before the file is
#: looked at again, in seconds. An identity removed from the file, or revoked in
#: it, stops resolving within this time, without a restart.
REGISTRY_RECHECK_SECONDS = 5.0


@dataclass
class _Preloaded:
    """A registry a server read while it started, and how to read it again."""

    registry: PrincipalRegistry | None
    #: ``(mtime_ns, size, inode)`` of the file when it was read; ``None`` when absent.
    stamp: tuple[int | None, int | None, int | None] | None
    checked: float
    #: Runs a function as the operator; given by the entry point that preloaded.
    as_operator: Callable[[Callable[[], None]], None] | None


#: Registries a server read while it started, by principals file path
#: (:meth:`AccessAuthorizer.preload_principals`).
_PRELOADED: dict[str, _Preloaded] = {}
_PRELOADED_LOCK = threading.Lock()


def _file_stamp(path: Path) -> tuple[int | None, int | None, int | None] | None:
    """What identifies the file's current content without reading it; ``None`` when absent."""
    try:
        found = local.probe(path)
    except (OSError, local.LocalRefusal):
        return None
    return (found.mtime_ns, found.size, found.ino) if found.exists else None

#: ``(caller, location) -> bool``: the per-caller vault read predicate, as storage takes it.
VaultReadCheck = Callable[[RequestContext, str], bool]

__all__ = [
    "OP_RIGHTS",
    "ActVerdict",
    "SYSTEM_PRINCIPALS",
    "AccessAuthorizer",
    "authorizer",
    "authorizing",
]

#: The right each storage operation needs. The dotted names are the issue's
#: names for the same operations (``get`` is ``read``, ``pages.put`` is ``put``,
#: ``queue.answer`` is ``answer``); ``config.put`` is a write of the policy.
OP_RIGHTS: Mapping[str, Right] = {
    "get": Right.READ,
    "read": Right.READ,
    "list": Right.READ,
    "recall": Right.READ,
    "history.read": Right.READ,
    "sync.fetch": Right.READ,
    "put": Right.COMPILE,
    "pages.put": Right.COMPILE,
    "append": Right.COMPILE,
    "delete": Right.COMPILE,
    "move": Right.COMPILE,
    "history.commit": Right.COMPILE,
    "sync.push": Right.COMPILE,
    "answer": Right.APPROVE,
    "queue.answer": Right.APPROVE,
    "erase": Right.ERASE,
    "config.put": Right.MANAGE_POLICY,
}

#: The storage operation today's checks are asked about, for an issue-named alias.
_BASE_OP: Mapping[str, str] = {
    "get": "read",
    "pages.put": "put",
    "queue.answer": "answer",
    "config.put": "put",
}

#: What each system caller name is: the operator, the store's librarian, or anonymous.
SYSTEM_PRINCIPALS: Mapping[str, str] = {
    "cli": "operator",
    "hook": "operator",
    "hand-edit": "operator",
    "scheduled": "librarian",
    "librarian": "librarian",
    "unattributed": "anonymous",
    "serve": "anonymous",
}

#: The principal id the store's librarian is known by.
LIBRARIAN_ID = "service:librarian"
#: The principal id of the operator when the policy names none.
OWNER_ID = "owner"

_SYSTEM_CHANNEL: Mapping[str, Channel] = {
    "cli": Channel.CLI,
    "hook": Channel.CLI,
    "hand-edit": Channel.HAND_EDIT,
    "scheduled": Channel.SCHEDULED,
    "librarian": Channel.SCHEDULED,
}

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]*")
_KEY_PART = re.compile(r"[\x21-\x7e]{1,256}")


def _ident(value: object, limit: int = 128) -> str | None:
    """*value* as a decision-log identifier: kept when it is one, else a digest."""
    if value is None:
        return None
    text = re.sub(r"\[(\d+)\]", r".\1", str(value))
    if len(text) <= limit and _IDENTIFIER.fullmatch(text):
        return text
    return "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:32]


def _key(value: object) -> str | tuple[str, ...] | None:
    """*value* as a decision-log identity key: parts kept when printable, else a digest."""
    if value is None:
        return None
    parts = tuple(value) if isinstance(value, (tuple, list)) else (value,)
    out = tuple(
        p if isinstance(p, str) and _KEY_PART.fullmatch(p) else _ident(p) or "_" for p in parts[:4]
    )
    if not out:
        return None
    return out if isinstance(value, (tuple, list)) else out[0]


def _member(enum: Any, value: object, default: Any) -> Any:
    try:
        return enum(value) if value is not None else default
    except (ValueError, TypeError):
        return default


@dataclass(frozen=True)
class ActVerdict:
    """The answer to "may this actor perform this act now?".

    ``actor`` is the principal id the act is attributed to (an agent for a stdio
    call, the operator for the CLI), ``on_behalf_of`` the person an agent acts
    for, ``proof`` how strongly the actor was identified and ``channel`` the route
    the act arrived by. ``message`` is what a refused caller is told.
    """

    allowed: bool
    reason: Reason
    message: str
    actor: str | None = None
    kind: str | None = None
    on_behalf_of: str | None = None
    proof: str | None = None
    channel: str | None = None


@dataclass(frozen=True)
class _Resolved:
    """A caller resolved against the policy and the principal registry."""

    ctx: AccessContext
    kind: PrincipalKind
    principal: str | tuple[str, ...] | None


class AccessAuthorizer:
    """The access module's storage ``Authorizer``. Build it with :func:`authorizer`."""

    def __init__(
        self,
        config: dict[str, Any] | None,
        root: Path | str,
        *,
        vault_read_allowed: VaultReadCheck | None = None,
        cache_dir: Path | str | None = None,
        policy: Policy | PolicyError | None = None,
        principals: PrincipalRegistry | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._config = config
        self._clock = clock
        self._root = Path(root)
        # Fixed here, as a store fixes its own: the decision log, its head record and
        # locks stay beside the audit log when the environment changes (athenaeum#3181).
        self._cache_dir = local.cache_root(cache_dir)
        self._base = DefaultAuthorizer(config, self._root, vault_read_allowed=vault_read_allowed)
        self._adapters: dict[str, StorageAdapter] = available_adapters(config)
        if policy is None:
            try:
                policy = load_policy(config)
            except PolicyError as exc:
                policy = exc
        self.policy: Policy | PolicyError = policy
        self._bounds = Bounds.from_config(config)
        self._counts = resolve_access_own_reads(config) == "counts"
        self._principals = principals
        self._principals_given = principals is not None
        self._principals_loaded = False

    # -- the caller ----------------------------------------------------------

    @property
    def single_user(self) -> bool:
        """True when there is no ``access:`` block: today's checks are the whole answer."""
        return isinstance(self.policy, Policy) and self.policy.is_single_owner

    def _principals_path(self) -> Path:
        from athenaeum.config import resolve_principals_path

        # The authorizer is built while its store is opened, so it holds the
        # knowledge-root folder, not a store (athenaeum#3919).
        return resolve_principals_path(self._root.expanduser(), self._config)

    def _registry(self) -> PrincipalRegistry | None:
        if self._principals_given:
            return self._principals
        path = self._principals_path()
        with _PRELOADED_LOCK:
            shared = _PRELOADED.get(str(path))
        if shared is not None:
            return self._current(path, shared)
        if not self._principals_loaded:
            self._principals_loaded = True
            from athenaeum.access.principals import load_principals

            try:
                self._principals = load_principals(path)
            except (PrincipalsError, OSError):
                self._principals = None
        return self._principals

    def _current(self, path: Path, shared: _Preloaded) -> PrincipalRegistry | None:
        """The preloaded registry, read again when its file has changed.

        The file is looked at (never read) at most once every
        :data:`REGISTRY_RECHECK_SECONDS`. When it changed it is read again as
        the operator. A file that is gone, or no longer valid, resolves nobody
        from then on, and a warning says so.
        """
        now = time.monotonic()
        with _PRELOADED_LOCK:
            due = now - shared.checked >= REGISTRY_RECHECK_SECONDS
            if due:
                shared.checked = now
        if due and _file_stamp(path) != shared.stamp:
            if shared.as_operator is None:
                self._reload(path, shared.as_operator)
            else:
                shared.as_operator(lambda: self._reload(path, shared.as_operator))
            with _PRELOADED_LOCK:
                shared = _PRELOADED.get(str(path), shared)
        return shared.registry

    def _reload(
        self, path: Path, as_operator: Callable[[Callable[[], None]], None] | None
    ) -> None:
        from athenaeum.access.principals import load_principals

        stamp = _file_stamp(path)
        registry: PrincipalRegistry | None
        problem: str | None = None
        try:
            registry = load_principals(path) if stamp is not None else None
            if stamp is None:
                problem = "the file is gone"
        except Exception as exc:  # noqa: BLE001 - whatever stops the read, nobody resolves
            # Not only a parse or OS error: a file replaced by a link out of the
            # knowledge root is refused by the store with its own error. Any
            # failure must end the old registry, never leave it resolving.
            registry, problem = None, f"{type(exc).__name__}: {exc}"
        with _PRELOADED_LOCK:
            previous = _PRELOADED.get(str(path))
            _PRELOADED[str(path)] = _Preloaded(registry, stamp, time.monotonic(), as_operator)
        if problem is not None and previous is not None and previous.registry is not None:
            _LOGGER.warning(
                "the principals registry %s can no longer be read (%s): no caller "
                "resolves to a person or service until it is fixed",
                path,
                problem,
            )

    def preload_principals(
        self, as_operator: Callable[[Callable[[], None]], None] | None = None
    ) -> None:
        """Read the principals registry now, for every authorizer of this root in the process.

        The registry is the engine's own file, read to find out who is calling.
        Read lazily it is read as the caller being resolved, and that read is
        refused for every caller ``anyone`` does not already let read the store:
        nobody a ``person:`` or ``service:`` grant names would ever resolve. A
        server calls this once while it starts, running as the operator, so a
        request never has to read the file. The identities in it are never
        returned to a caller. A registry that cannot be read resolves nobody
        (fail closed).

        The file is looked at again every :data:`REGISTRY_RECHECK_SECONDS` and
        read again when it changed, so removing or revoking an identity takes
        effect within that time. *as_operator* runs that later read as the
        operator: the entry point passes it, because only an entry point may
        start work as a system caller. Without it the later read runs as
        whoever is calling then, and a caller who may not read the store makes
        the registry resolve nobody.
        """
        self._reload(self._principals_path(), as_operator)

    def _operator_id(self) -> str:
        policy = self.policy
        if isinstance(policy, Policy) and policy.operator:
            return policy.operator
        return OWNER_ID

    def _is_operator(self, principal_id: str | None) -> bool:
        """Whether a caller resolved to *principal_id* is the policy's ``operator``.

        ``operator: me`` and ``operator: person:me`` name the same registry
        principal (:func:`athenaeum.access.decision.names_operator`). With no
        ``operator:`` in the policy nobody the registry lists is the owner: the
        owner is then the local account only, whatever a registry id spells.
        """
        from athenaeum.access.decision import names_operator

        policy = self.policy
        if not isinstance(policy, Policy) or not policy.operator:
            return False
        return names_operator(principal_id, policy.operator)

    def _lookup(self, key: tuple[str, ...] | None) -> tuple[str | None, str | None]:
        """``(principal id, kind)`` *key* resolves to in the registry, or ``(None, None)``."""
        registry = self._registry()
        if registry is None or not key:
            return None, None
        try:
            # ``_resolve_at`` is ``resolve``: the storage-boundary lint (rule R2)
            # reads any ``.resolve()`` call as a filesystem path resolution.
            found = registry._resolve_at(tuple(key))
        except (TypeError, ValueError):
            return None, None
        return (found.grant_id, found.kind) if found is not None else (None, None)

    def _registered_host(self, caller: RequestContext) -> tuple[str | None, str | None]:
        """``(host id, client type)`` of the policy's registered host this client matches.

        The client id is the OAuth client of the token (``host_application``),
        matched against each ``hosts.<id>.client``. A client no host names gets
        ``(None, None)``: it is unregistered. A ``host`` or ``client_type`` the
        caller itself asserted is never trusted over HTTP.
        """
        policy = self.policy
        client = caller.host_application
        if not isinstance(policy, Policy) or not client:
            return None, None
        for host_id, entry in policy.hosts.items():
            if entry.get("client") == client:
                return host_id, entry.get("type")
        return None, None

    def resolve_caller(self, caller: RequestContext) -> _Resolved | None:
        """Resolve *caller*; ``None`` for a system caller whose name is unknown."""
        policy = self.policy
        name = caller.system_name if caller.transport == "system" else None
        if caller.transport == "system" and name is not None:
            what = SYSTEM_PRINCIPALS.get(name)
            if what is None:
                return None
            channel = _member(Channel, caller.channel, _SYSTEM_CHANNEL.get(name, Channel.CLI))
            if what == "anonymous":
                ctx = AccessContext(policy=policy, channel=channel)
                return _Resolved(ctx, PrincipalKind.ANONYMOUS, caller.principal)
            librarian = what == "librarian"
            kind = PrincipalKind.LIBRARIAN if librarian else PrincipalKind.PERSON
            ctx = AccessContext(
                policy=policy,
                principal_id=LIBRARIAN_ID if librarian else self._operator_id(),
                kind=kind,
                known=True,
                active=True,
                is_owner=True,
                channel=channel,
                proof=IdentityProof.LOCAL_ACCOUNT,
            )
            return _Resolved(ctx, kind, ctx.principal_id)

        # A request. A missing or unknown channel is HTTP: never a local channel.
        channel = _member(Channel, caller.channel, Channel.HTTP)
        proof = _member(IdentityProof, caller.proof, IdentityProof.NONE)
        common: dict[str, Any] = {
            "policy": policy,
            "channel": channel,
            "proof": proof,
            "host": caller.host,
            "client_type": caller.client_type,
            "scopes": caller.delegation_ceiling,
        }
        if channel is Channel.HTTP:
            common["host"], common["client_type"] = self._registered_host(caller)
        kind = _member(PrincipalKind, caller.kind, PrincipalKind.ANONYMOUS)
        person_key = caller.principal if isinstance(caller.principal, tuple) else None
        if kind is PrincipalKind.AGENT:
            if channel is Channel.STDIO:
                person_id: str | None = self._operator_id()
                person_owner = True
            else:
                person_id, _ = self._lookup(person_key)
                person_owner = self._is_operator(person_id)
            own_id, _ = self._lookup(caller.identity_key)
            agent_id = own_id or "agent:" + "/".join(caller.identity_key or ("unknown",))
            # Known exactly when its person is: an unlisted client is that
            # person's agent, an agent of nobody resolved is unknown.
            known = person_id is not None
            ctx = AccessContext(
                principal_id=agent_id,
                kind=PrincipalKind.AGENT,
                known=known,
                active=known,
                person_id=person_id,
                person_known=person_id is not None,
                person_active=person_id is not None,
                person_is_owner=person_owner,
                **common,
            )
            return _Resolved(ctx, PrincipalKind.AGENT, agent_id)
        principal_id, found_kind = self._lookup(person_key or caller.identity_key)
        if principal_id is None:
            ctx = AccessContext(**common)
            return _Resolved(ctx, PrincipalKind.ANONYMOUS, caller.principal)
        resolved_kind = _member(PrincipalKind, found_kind, PrincipalKind.PERSON)
        ctx = AccessContext(
            principal_id=principal_id,
            kind=resolved_kind,
            known=True,
            active=True,
            is_owner=self._is_operator(principal_id),
            **common,
        )
        return _Resolved(ctx, resolved_kind, principal_id)

    # -- the check -----------------------------------------------------------

    def check_intake(self, caller: RequestContext, location: str) -> Decision:
        """Whether *caller* may create a new raw-intake item on *location*.

        ``write`` is the right to write raw intake (``docs/design/access.md``,
        section 3), so a caller who holds it may. ``compile`` has always let a
        caller put anything on the location, new intake included, and still does.
        The storage facade asks this instead of :meth:`check` for a ``put`` that
        must create its raw item; every other write is a ``put`` as before.
        """
        return self.check(caller, "put", location, _intake=True)

    def check(
        self, caller: RequestContext, op: str, location: str, *, _intake: bool = False
    ) -> Decision:
        right = OP_RIGHTS.get(op)
        if right is None:
            return Decision.deny(f"unknown operation {op!r}")
        resolved = self.resolve_caller(caller)
        advisories: tuple[str, ...] = ()
        reason_ref: str | None = None
        if resolved is None:
            decision = Decision.deny(f"unknown system caller {caller.system_name!r}")
            return self._logged(caller, None, right, location, decision, Reason.UNKNOWN_PRINCIPAL)
        resource = "policy" if op == "config.put" else f"loc:{location}"
        base = self._base.check(caller, _BASE_OP.get(op, op), location)
        grant: str | None = None
        if not base.allowed:
            reason = _base_reason(base.reason)
            decision = base
        elif self.single_user:
            reason, decision = Reason.GRANTED, base
            grant = "owner" if resolved.ctx.is_owner else None
        else:
            ctx, held = self._with_break_glass(resolved.ctx, right)
            verdict = decide(ctx, right, resource)
            if _intake and not verdict.allowed:
                # Not held through ``compile``: new raw intake needs only ``write``.
                as_write = decide(ctx, Right.WRITE, resource)
                if as_write.allowed:
                    right, verdict = Right.WRITE, as_write
            reason, grant = verdict.reason, verdict.grant
            decision = Decision.allow() if verdict.allowed else Decision.deny(verdict.message)
            advisories = verdict.advisories
            if reason is Reason.GRANTED_BREAK_GLASS and grant is not None:
                reason_ref = next((ref for _, gid, ref in held if grant.endswith(gid)), None)
        return self._logged(
            caller,
            resolved,
            right,
            location,
            decision,
            reason,
            grant,
            resource=resource,
            advisories=advisories,
            reason_ref=reason_ref,
            op=op,
        )

    def _with_break_glass(
        self, ctx: AccessContext, right: Right
    ) -> tuple[AccessContext, tuple[tuple[str, str, str], ...]]:
        """*ctx* with the break-glass grants in force for its person, for a read.

        Only a read consults them (a grant is read-only), and an agent carries its
        person's. Expiry is judged here, against the clock, at decision time.
        """
        if right is not Right.READ:
            return ctx, ()
        person = ctx.person_id if ctx.kind is PrincipalKind.AGENT else ctx.principal_id
        held = admin.active_for(person, cache_dir=self._cache_dir, now=self._now())
        if not held:
            return ctx, ()
        return replace(ctx, break_glass=tuple((s, g) for s, g, _ in held)), held

    def _now(self) -> datetime:
        return self._clock() if self._clock is not None else datetime.now(UTC)

    # -- acts ------------------------------------------------------------------

    def check_act(
        self,
        caller: RequestContext,
        right: Right,
        location: str = DEFAULT_ADAPTER_NAME,
        *,
        resource: str | None = None,
        reason_ref: str | None = None,
    ) -> ActVerdict:
        """Whether *caller* may perform an act needing *right*, and log the decision.

        Unlike :meth:`check`, a single-user install is asked too: the caller must
        still be the owner (or an agent acting for it) arriving by a local channel,
        so an HTTP caller is refused in every configuration. *resource* names the
        resource when it is not ``loc:<location>`` (a break-glass grant names
        ``store:<name>``); *reason_ref* is carried into the log row.
        """
        resolved = self.resolve_caller(caller)
        if resolved is None:
            deny = Decision.deny(f"unknown system caller {caller.system_name!r}")
            self._logged(caller, None, right, location, deny, Reason.UNKNOWN_PRINCIPAL)
            return ActVerdict(False, Reason.UNKNOWN_PRINCIPAL, "not-permitted")
        return self._act_verdict(caller, resolved, right, location, resource, reason_ref)

    def check_recorded(
        self,
        actor: Mapping[str, Any] | None,
        right: Right,
        location: str = DEFAULT_ADAPTER_NAME,
        *,
        request_id: str | None = None,
    ) -> ActVerdict:
        """Whether the *recorded* actor of an answer may perform the act, checked at ingestion.

        Scheduled ingestion runs as the librarian but the answer it applies was
        given by someone else; the right checked is that actor's. *actor* is the
        attribution an answer carries (``id``, ``kind``, ``proof``, ``channel``,
        ``on_behalf_of``); ``None`` is an edit with no recorded actor (a hand edit
        of a queue file), attributed to the operator at ``local-account``. An attribution
        that is there but malformed (an unrecognised channel or proof, an empty or
        ``unattributed`` id, an unknown kind) is refused, never upgraded; so is an actor
        who recorded a channel that is not local, and an unknown actor.
        """
        operator = self._operator_id()
        policy = self.policy
        attributed = bool(actor)
        record = dict(actor or {})
        if not attributed:
            # No attribution block at all: a hand edit of a queue file here, the operator's.
            recorded_channel, proof = Channel.HAND_EDIT, IdentityProof.LOCAL_ACCOUNT
            ident, kind = "", PrincipalKind.PERSON.value
        else:
            # A block that is there must be well formed. Nothing in it is guessed or
            # upgraded: an unrecognised channel or proof, an empty or placeholder id
            # and an unknown kind are refused.
            ident = str(record.get("id") or "").strip()
            kind = str(record.get("kind") or "")
            try:
                recorded_channel = Channel(record.get("channel"))
                proof = IdentityProof(record.get("proof"))
            except ValueError:
                return self._refused_record(right, caller_id=ident, request_id=request_id)
            if (
                not ident
                or ident == "unattributed"
                or kind not in (PrincipalKind.PERSON.value, PrincipalKind.AGENT.value)
            ):
                return self._refused_record(right, caller_id=ident, request_id=request_id)
        # Ingestion is a local route; the actor's own recorded channel must be too.
        channel = Channel.SCHEDULED if recorded_channel in LOCAL_CHANNELS else recorded_channel
        common: dict[str, Any] = {"policy": policy, "channel": channel, "proof": proof}
        if kind == PrincipalKind.AGENT.value:
            person = str(record.get("on_behalf_of") or "").strip()
            person_id = self._known_person(person)
            known = person_id is not None
            ctx = AccessContext(
                principal_id=ident or "agent:unknown",
                kind=PrincipalKind.AGENT,
                known=known,
                active=known,
                person_id=person_id,
                person_known=known,
                person_active=known,
                person_is_owner=person_id is not None and person_id == operator,
                **common,
            )
            resolved_kind = PrincipalKind.AGENT
        else:
            if not attributed or ident in ("owner", "operator", operator):
                person_id = operator
            else:
                person_id = self._known_person(ident)
            known = person_id is not None
            ctx = AccessContext(
                principal_id=person_id if known else None,
                kind=PrincipalKind.PERSON if known else PrincipalKind.ANONYMOUS,
                known=known,
                active=known,
                is_owner=known and person_id == operator,
                **common,
            )
            resolved_kind = PrincipalKind.PERSON if known else PrincipalKind.ANONYMOUS
        caller = RequestContext(
            principal=ctx.principal_id,
            kind=resolved_kind.value,
            proof=proof.value,
            channel=channel.value,
            act_authorship=Authorship.LOCAL_ACCOUNT.value,
            request_id=request_id,
            on_behalf_of=str(record["on_behalf_of"]) if record.get("on_behalf_of") else None,
        )
        resolved = _Resolved(ctx, resolved_kind, ctx.principal_id)
        verdict = self._act_verdict(caller, resolved, right, location)
        if recorded_channel not in LOCAL_CHANNELS and verdict.allowed:
            return ActVerdict(False, Reason.ACT_CHANNEL, Reason.ACT_CHANNEL.value)
        return verdict

    def _refused_record(
        self, right: Right, *, caller_id: str, request_id: str | None
    ) -> ActVerdict:
        """The refusal of a malformed attribution block (never upgraded to the operator)."""
        reason = Reason.UNKNOWN_PRINCIPAL
        ctx = AccessContext(policy=self.policy, channel=Channel.SCHEDULED)
        caller = RequestContext(
            principal=caller_id or None,
            kind=PrincipalKind.ANONYMOUS.value,
            channel=Channel.SCHEDULED.value,
            request_id=request_id,
        )
        resolved = _Resolved(ctx, PrincipalKind.ANONYMOUS, caller_id or None)
        self._logged(
            caller,
            resolved,
            right,
            DEFAULT_ADAPTER_NAME,
            Decision.deny("not-permitted"),
            reason,
        )
        return ActVerdict(False, reason, "not-permitted")

    def _known_person(self, ident: str) -> str | None:
        """*ident* when it is the operator or a person the principals registry lists."""
        if not ident:
            return None
        if ident == self._operator_id():
            return ident
        registry = self._registry()
        if registry is None:
            return None
        found = registry.get(ident)
        if found is None:
            # Only the ``person:`` prefix is a spelling of a registry person; any
            # other prefix (``service:``, ``agent:``, a typo) is not stripped.
            prefix, sep, bare = ident.partition(":")
            found = registry.get(bare) if sep and prefix == "person" and bare else None
        if found is None or found.kind != PrincipalKind.PERSON.value:
            return None
        # A service is never a recorded person.
        return found.grant_id

    def _act_verdict(
        self,
        caller: RequestContext,
        resolved: _Resolved,
        right: Right,
        location: str,
        resource: str | None = None,
        reason_ref: str | None = None,
    ) -> ActVerdict:
        resource = resource or f"loc:{location}"
        verdict = decide(resolved.ctx, right, resource)
        decision = Decision.allow() if verdict.allowed else Decision.deny(verdict.message)
        final = self._logged(
            caller,
            resolved,
            right,
            location,
            decision,
            verdict.reason,
            verdict.grant,
            resource=resource,
            advisories=verdict.advisories,
            reason_ref=reason_ref,
        )
        allowed, reason, message = verdict.allowed, verdict.reason, verdict.message
        if allowed and not final.allowed:
            allowed, reason, message = False, Reason.AUDIT_UNWRITABLE, Reason.AUDIT_UNWRITABLE.value
        ctx = resolved.ctx
        actor = resolved.principal
        return ActVerdict(
            allowed,
            reason,
            message,
            actor=("/".join(actor) if isinstance(actor, tuple) else actor),
            kind=resolved.kind.value,
            on_behalf_of=ctx.person_id if resolved.kind is PrincipalKind.AGENT else None,
            proof=ctx.proof.value,
            channel=ctx.channel.value,
        )

    def _logged(
        self,
        caller: RequestContext,
        resolved: _Resolved | None,
        right: Right,
        location: str,
        decision: Decision,
        reason: Reason,
        grant: str | None = None,
        *,
        resource: str | None = None,
        advisories: tuple[str, ...] = (),
        reason_ref: str | None = None,
        op: str | None = None,
    ) -> Decision:
        try:
            self._log(
                caller,
                resolved,
                right,
                location,
                decision,
                reason,
                grant,
                resource,
                advisories,
                reason_ref,
                op,
            )
        except AuditUnwritable as exc:
            if self.single_user or _local_owner(resolved):
                # Today's answer stands: a single-user install keeps every right,
                # and under a policy so does its owner working on this machine. A
                # policy written to let someone else in must not make the log a
                # condition of the owner's own local work. The lost row is warned
                # about once and counted. Everyone else is refused below.
                _warn_unlogged(self._cache_dir, exc)
                return decision
            note_unlogged_refusal(location)
            return Decision.deny(Reason.AUDIT_UNWRITABLE.value)
        return decision

    def is_local_owner(self, caller: RequestContext) -> bool:
        """Whether *caller* is the owner working on the machine that holds the store."""
        return _local_owner(self.resolve_caller(caller))

    def acts_for_owner(self, caller: RequestContext) -> bool:
        """Whether *caller* is the install's owner, or an agent of theirs, by any channel."""
        resolved = self.resolve_caller(caller)
        if resolved is None:
            return False
        ctx = resolved.ctx
        if ctx.kind is PrincipalKind.AGENT:
            return ctx.person_is_owner and ctx.person_known and ctx.person_active
        return ctx.is_owner and ctx.known and ctx.active

    def covers(self, location: str) -> bool:
        """Whether the policy names *location*, so that a grant on it can be given."""
        return self.single_user or self._store_name(location) is not None

    def lost_row(self, ledger: str, cache_dir: Path | str | None, exc: Exception) -> None:
        """Count a row of *ledger* that the local owner's work went on without."""
        key = (str(cache_dir), ledger)
        if key not in _LOST:
            _LOGGER.warning(
                "%s not written (%s): local work goes on and the lost rows are counted. "
                "`athenaeum doctor` shows the state.",
                ledger,
                type(exc).__name__,
            )
        _note_lost(ledger, cache_dir, type(exc).__name__)

    def _store_name(self, location: str) -> str | None:
        policy = self.policy
        if not isinstance(policy, Policy):
            return None
        for name, block in policy.stores.items():
            if block.get("location") == location:
                return name
        return None

    def _audit_reads(self, store: str | None) -> bool:
        policy = self.policy
        if not isinstance(policy, Policy) or policy.is_single_owner:
            return False
        if store is not None:
            value = policy.stores[store].get("audit_reads")
            if isinstance(value, bool):
                return value
        return True

    def _rows_asked(self, location: str) -> bool:
        """Whether the policy asks for a row per read of *location*.

        Only an ``audit_reads: true`` that is written counts: unset records the
        read, as a count where the read may be counted.
        """
        policy = self.policy
        if not isinstance(policy, Policy):
            return True
        return any(
            block.get("location") == location and block.get("audit_reads") is True
            for block in policy.stores.values()
        )

    def summarises_own_read(self, caller: RequestContext, op: str, location: str) -> bool:
        """Whether *caller*'s granted *op* on *location* may be recorded in a count.

        One answer for both ledgers (athenaeum#4171): the decision log asks it
        here and the storage facade asks it for ``access_audit``. True only for
        the engine's own read (:func:`athenaeum.storage.is_own_read`) on a
        single-user install, or, under a policy, made by the local owner
        (:func:`_local_owner`) under an ordinary grant on a location that does not
        ask for rows. A break-glass read and a read with an advisory are rows.
        """
        if not self._counts or not is_own_read(caller, op) or OP_RIGHTS.get(op) is not Right.READ:
            return False
        if self.single_user:
            return True
        resolved = self.resolve_caller(caller)
        if resolved is None or not _local_owner(resolved) or self._rows_asked(location):
            return False
        ctx, _ = self._with_break_glass(resolved.ctx, Right.READ)
        verdict = decide(ctx, Right.READ, f"loc:{location}")
        return verdict.allowed and verdict.reason is Reason.GRANTED and not verdict.advisories

    def _log(
        self,
        caller: RequestContext,
        resolved: _Resolved | None,
        right: Right,
        location: str,
        decision: Decision,
        reason: Reason,
        grant: str | None,
        resource: str | None = None,
        advisories: tuple[str, ...] = (),
        reason_ref: str | None = None,
        op: str | None = None,
    ) -> None:
        adapter = self._adapters.get(location)
        sensitive = bool(adapter is not None and adapter.sensitive)
        vault = bool(adapter is not None and not adapter.corpus_policy.in_corpus)
        store = self._store_name(location)
        policy = self.policy
        principal = resolved.principal if resolved is not None else caller.principal
        kind = resolved.kind if resolved is not None else PrincipalKind.ANONYMOUS
        if resolved is not None:
            channel: Channel | None = resolved.ctx.channel
        else:
            channel = _member(Channel, caller.channel, None)
        audit_reads = bool(advisories) or self._audit_reads(store)
        fields: dict[str, Any] = {
            "right": right,
            "outcome": "granted" if decision.allowed else "denied",
            "reason": reason,
            "principal": _key(principal) if isinstance(principal, tuple) else _ident(principal),
            "identity_key": _key(caller.identity_key),
            "kind": kind,
            "on_behalf_of": _key(caller.on_behalf_of),
            "host": _ident(resolved.ctx.host if resolved is not None else caller.host),
            "resource": _ident(resource or f"loc:{location}", 256),
            "store_id": _ident(store or location),
            "request_id": _ident(caller.request_id),
            "policy_version": policy.version_hash if isinstance(policy, Policy) else None,
            "grant": _ident(grant),
            "act_authorship": (
                _member(Authorship, caller.act_authorship, Authorship.UNKNOWN)
                if right in Right.ACTS
                else None
            ),
            "channel": channel,
        }
        # athenaeum#4171: the engine's own granted reads are counted, not written one
        # by one. Under an ``access:`` block only the local owner's: it keeps its
        # answer when a row cannot be written. Anyone else is refused then, which a
        # count cannot do.
        if (
            op is not None
            and decision.allowed
            and right is Right.READ
            and reason is Reason.GRANTED
            and not advisories
            and reason_ref is None
            and self.summarises_own_read(caller, op, location)
            and countable_read(Segments(self._cache_dir, DEFAULT_CHAIN).id)
            and should_log(
                right, "granted", vault=vault, sensitive=sensitive, audit_reads=audit_reads
            )
        ):
            self._count(op, fields)
            return
        log_decision(
            vault=vault,
            sensitive=sensitive,
            # a decision that carried an advisory is always written: the log is
            # where a host condition that stdio could not enforce is recorded
            audit_reads=audit_reads,
            reason_ref=reason_ref or (advisories[0] if advisories else None),
            cache_dir=self._cache_dir,
            # a single-user install, and the local owner under a policy, keep
            # their answer when the log is unsealed, so the row says what it was
            stands_unsealed=self.single_user or _local_owner(resolved),
            bounds=self._bounds,
            **fields,
        )

    def _count(self, op: str, fields: dict[str, Any]) -> None:
        """Count one read of the run: one summary row per distinct *fields* and *op*."""
        ledger = Segments(self._cache_dir, DEFAULT_CHAIN)
        cache_root, bounds = ledger.id[1], self._bounds

        noted = 0  # reads already in the run's unlogged tally

        def write(count: int, since: str) -> None:
            nonlocal noted
            try:
                append_decision(
                    **fields,
                    reason_ref=f"own-reads/op:{op}/count:{count}/since:{since}",
                    cache_dir=cache_root,
                    stands_unsealed=True,
                    bounds=bounds,
                    archive=False,
                )
            except AuditUnsealed as exc:  # the row is on disk
                _warn_unlogged(cache_root, exc)
                note_unlogged(-noted)
            except AuditUnwritable as exc:
                # append_decision tallied one; the tally is of reads, each once
                note_unlogged(count - noted - 1)
                noted = count
                _warn_unlogged(cache_root, exc)
                raise
            else:
                if noted:  # recorded after all
                    note_unlogged(-noted)
                    _forget_unlogged(cache_root)
            noted = 0

        key = tuple(str(fields[name]) for name in sorted(fields))
        count_read((ledger.id, op, *key), write)


def _local_owner(resolved: _Resolved | None) -> bool:
    """Whether *resolved* is the install's owner working on the machine that holds the store.

    The operator at the command line or a hook, the store's librarian, and an
    agent a local stdio server runs for the owner. Never a caller over HTTP,
    whoever it resolves to, and never anyone who is not the owner.
    """
    if resolved is None:
        return False
    ctx = resolved.ctx
    if ctx.channel not in LOCAL_CHANNELS or not (ctx.known and ctx.active):
        return False
    if ctx.kind is PrincipalKind.AGENT:
        return ctx.person_is_owner and ctx.person_known and ctx.person_active
    return ctx.is_owner


def _base_reason(text: str | None) -> Reason:
    """The decision-log reason for a refusal by today's checks."""
    if text == "unknown location":
        return Reason.UNKNOWN_RESOURCE
    if text and text.startswith("unknown system caller"):
        return Reason.UNKNOWN_PRINCIPAL
    return Reason.NO_GRANT


def authorizer(
    config: dict[str, Any] | None,
    root: Path | str,
    *,
    vault_read_allowed: VaultReadCheck | None = None,
    cache_dir: Path | str | None = None,
) -> AccessAuthorizer:
    """The authorizer to pass to ``open_store(authorizer=...)`` for *config* and its root.

    *root* is the directory the store will be opened on. The authorizer is an input to
    opening that store, so there is no store yet to pass (athenaeum#3919).
    """
    return AccessAuthorizer(
        config, root, vault_read_allowed=vault_read_allowed, cache_dir=cache_dir
    )


@contextmanager
def authorizing() -> Iterator[None]:
    """Give every store opened in the block, unless given ``authorizer=``, :func:`authorizer`.

    The same stores get :func:`athenaeum.access.source.stamper` unless given
    ``stamper=``, so every raw item they write or adopt carries the engine-written
    source label (athenaeum#3293).

    An entry point runs its work as ``with acting_as(caller), access.authorizing():``;
    the caller comes from :mod:`athenaeum.access.context`. Running as a caller stays
    in the entry point (a surface), never in the access package.
    """
    with using_authorizer(authorizer), using_stamper(stamper):
        yield
