# SPDX-License-Identifier: Apache-2.0
"""The one authorization point of the storage facade (athenaeum#3237).

The facade asks :meth:`Authorizer.check` once per ``(operation, location)`` of
every call, before it touches any backend. An :class:`Authorizer` is *injected*:
this module imports no access module, so a later access module supplies its own
and storage never learns about it.

:class:`DefaultAuthorizer` is a transitional adapter over the checks that exist
today (removed by athenaeum#3225):

* a location declared ``read_only`` refuses every write;
* a location whose store declaration does not grant compile refuses every write
  (:func:`athenaeum.storage.routing.declared_compile_refusal`, the same check the
  legacy store's write gate makes);
* a read of a gated location -- a sensitive one, or any location outside the
  corpus, exactly the set :func:`athenaeum.storage.routing.surface_read_permitted`
  gates today -- is decided by WHO is asking (athenaeum#3449):

  ======================  =====================================================
  caller                  vault read
  ======================  =====================================================
  ``system:cli``/``hook`` allowed: the install's owner, as today's command line
  ``system:hand-edit``    allowed: the owner editing a file on this machine
  ``system:scheduled``    allowed: the system itself, as today's ungated jobs
  ``system:librarian``    allowed: the compile run reads every vault, as it always has
  ``system:unattributed`` refused: an anonymous caller holds no read grant
  ``system:serve``        refused: a server outside any request is not the owner
  any other caller        asked of the per-caller predicate the entry point
                          supplies (``vault_grant.caller_vault_read_check``
                          for a served request); refused when none was supplied
  ======================  =====================================================

  The predicate receives the *caller*, so one facade serves many requests and no
  request's answers (or per-vault cache) reach another;
* a system caller must have a known name.

**The entry point's authorizer (athenaeum#3292).** An entry point that opens no
store itself still decides which authorizer every store opened under it uses:
:func:`using_authorizer` installs a factory, and :func:`~athenaeum.storage.open_store`
called without ``authorizer=`` builds its authorizer with that factory instead of
:class:`DefaultAuthorizer`. The factory lives in a :mod:`contextvars` variable,
so storage still imports no access module: the access module hands its factory in.

Layering: the storage seam (tier 3). It must not import an access module.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from athenaeum.request_context import RequestContext
from athenaeum.storage.routing import (
    StorageAdapter,
    available_adapters,
    declared_compile_refusal,
)

__all__ = [
    "AccessDenied",
    "AuthorizerFactory",
    "AuthzDecision",
    "StamperFactory",
    "current_authorizer_factory",
    "current_stamper_factory",
    "using_authorizer",
    "using_stamper",
    "VaultReadCheck",
    "Authorizer",
    "DefaultAuthorizer",
    "Decision",
    "NoStamper",
    "OPERATIONS",
    "OWNER_CALLERS",
    "READ_OPERATIONS",
    "SYSTEM_CALLERS",
    "SourceStamper",
    "WRITE_OPERATIONS",
]

#: Decides whether *caller* may read the vault *location*: ``(caller, location) -> bool``.
VaultReadCheck = Callable[[RequestContext, str], bool]

#: System callers that are the install itself and read vaults as the command line does.
OWNER_CALLERS: frozenset[str] = frozenset({"cli", "hook", "hand-edit", "scheduled", "librarian"})

#: Operations that return data from a location.
READ_OPERATIONS: frozenset[str] = frozenset(
    {"read", "list", "recall", "history.read", "sync.fetch"}
)
#: Operations that change a location. ``answer`` is a write of its own so a
#: decision can be answered by someone who may not otherwise write the queue.
WRITE_OPERATIONS: frozenset[str] = frozenset(
    {"put", "append", "delete", "move", "answer", "erase", "history.commit", "sync.push"}
)
OPERATIONS: frozenset[str] = READ_OPERATIONS | WRITE_OPERATIONS

#: The names :class:`DefaultAuthorizer` resolves for ``Caller.system(name)``:
#: ``cli``, ``hook`` and ``hand-edit`` (an edit of a file on the machine that holds
#: the store, athenaeum#3292) are the install's owner, ``scheduled`` is the system
#: itself, ``serve`` is a server process outside any one request (never the
#: owner), ``librarian`` is the nightly compile run (``librarian.run``: the install's owner,
#: because the run reads and rewrites every vault today and a narrower grant would stop it
#: compiling a restricted page; its audit rows name ``system:librarian``) and
#: ``unattributed`` is an anonymous caller. Any other name is refused.
SYSTEM_CALLERS: frozenset[str] = frozenset(
    {"cli", "hook", "hand-edit", "scheduled", "librarian", "serve", "unattributed"}
)


@dataclass(frozen=True)
class Decision:
    """An authorizer's answer. *reason* explains a refusal; never a value."""

    allowed: bool
    reason: str | None = None

    @classmethod
    def allow(cls) -> Decision:
        return cls(True)

    @classmethod
    def deny(cls, reason: str) -> Decision:
        return cls(False, reason)


#: :class:`Decision` under the name ``athenaeum.storage`` exports it by (athenaeum#3292).
AuthzDecision = Decision


class AccessDenied(PermissionError):
    """The authorizer refused an operation; no backend was called."""

    def __init__(self, op: str, location: str, reason: str | None) -> None:
        detail = f": {reason}" if reason else ""
        super().__init__(f"{op} refused on location {location!r}{detail}")
        self.op = op
        self.location = location
        self.reason = reason


#: The refusals made for want of a log row in the call being watched.
_UNLOGGED_REFUSALS: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "athenaeum_unlogged_refusals", default=None
)


@contextmanager
def noting_unlogged_refusals() -> Iterator[list[str]]:
    """Collect the locations refused because the decision log could not take a row.

    Code that looks through a store skips what it is refused, so such a refusal in
    the middle of a call reads as "nothing there". A caller that answers or keeps
    a result checks this first (athenaeum#4229).
    """
    outer = _UNLOGGED_REFUSALS.get()
    noted: list[str] = []
    token = _UNLOGGED_REFUSALS.set(noted)
    try:
        yield noted
    finally:
        _UNLOGGED_REFUSALS.reset(token)
        if outer is not None:
            outer.extend(noted)


def note_unlogged_refusal(location: str) -> None:
    """Tell a watching caller that *location* was refused for want of a log row."""
    noted = _UNLOGGED_REFUSALS.get()
    if noted is not None:
        noted.append(location)


@runtime_checkable
class Authorizer(Protocol):
    """Decides whether *caller* may perform *op* on *location*."""

    def check(self, caller: RequestContext, op: str, location: str) -> Decision: ...


@runtime_checkable
class SourceStamper(Protocol):
    """Stamps the source of a raw item as it is written or adopted (athenaeum#3239).

    A stamper may also define ``holds_drop(context, ref) -> bool``. When it answers true
    for a dropped file about to be adopted, the facade does not adopt it (athenaeum#3293).
    """

    def stamp(self, context: RequestContext, ref: Any, data: bytes) -> bytes: ...


class NoStamper:
    """The default stamper: returns *data* unchanged."""

    def stamp(self, context: RequestContext, ref: Any, data: bytes) -> bytes:
        return data


class DefaultAuthorizer:
    """Today's checks behind the :class:`Authorizer` protocol (transitional)."""

    def __init__(
        self,
        config: dict[str, Any] | None,
        knowledge_root: Path,
        *,
        vault_read_allowed: VaultReadCheck | None = None,
    ) -> None:
        self._config = config
        self._knowledge_root = knowledge_root
        self._vault_read_allowed = vault_read_allowed
        self._adapters: dict[str, StorageAdapter] = available_adapters(config)

    def check(self, caller: RequestContext, op: str, location: str) -> Decision:
        if op not in OPERATIONS:
            return Decision.deny(f"unknown operation {op!r}")
        name = caller.system_name
        if name is not None and name not in SYSTEM_CALLERS:
            return Decision.deny(f"unknown system caller {name!r}")
        adapter = self._adapters.get(location)
        if adapter is None:
            return Decision.deny("unknown location")
        if op in WRITE_OPERATIONS:
            if adapter.read_only:
                return Decision.deny("the location is declared read_only")
            reason = declared_compile_refusal(location, self._config, self._knowledge_root)
            if reason:
                return Decision.deny(reason)
            return Decision.allow()
        # Gate every location outside the corpus, not only a sensitive one: an
        # excluded-but-not-sensitive archive stays gated as surface_read_permitted
        # gates it today (athenaeum#3161 keeps that behaviour for such a location).
        if (adapter.sensitive or not adapter.corpus_policy.in_corpus) and not self._may_read_vault(
            caller, location
        ):
            return Decision.deny("the caller holds no read grant on this vault")
        return Decision.allow()

    def _may_read_vault(self, caller: RequestContext, location: str) -> bool:
        # A system name is honoured only on a caller built by ``RequestContext.system``
        # (transport ``system``); a request that merely carries a ``system:`` principal
        # string is an ordinary principal and goes to the predicate.
        if caller.transport == "system" and caller.system_name is not None:
            return caller.system_name in OWNER_CALLERS
        if self._vault_read_allowed is None:
            return False
        return bool(self._vault_read_allowed(caller, location))


#: Builds the authorizer of a store opened with no ``authorizer=``:
#: ``factory(config, knowledge_root, *, vault_read_allowed=..., cache_dir=...)``.
AuthorizerFactory = Callable[..., Authorizer]

_FACTORY: contextvars.ContextVar[AuthorizerFactory | None] = contextvars.ContextVar(
    "athenaeum_authorizer_factory", default=None
)


def current_authorizer_factory() -> AuthorizerFactory | None:
    """The factory set by the innermost :func:`using_authorizer`, or ``None``."""
    return _FACTORY.get()


@contextmanager
def using_authorizer(factory: AuthorizerFactory | None) -> Iterator[AuthorizerFactory | None]:
    """Open every store in the block, unless given ``authorizer=``, with *factory*'s authorizer.

    ``None`` restores :class:`DefaultAuthorizer` for the block.
    """
    token = _FACTORY.set(factory)
    try:
        yield factory
    finally:
        _FACTORY.reset(token)


#: Builds the stamper of a store opened with no ``stamper=``:
#: ``factory(config, knowledge_root)`` (athenaeum#3293).
StamperFactory = Callable[..., SourceStamper]

_STAMPER_FACTORY: contextvars.ContextVar[StamperFactory | None] = contextvars.ContextVar(
    "athenaeum_stamper_factory", default=None
)


def current_stamper_factory() -> StamperFactory | None:
    """The factory set by the innermost :func:`using_stamper`, or ``None``."""
    return _STAMPER_FACTORY.get()


@contextmanager
def using_stamper(factory: StamperFactory | None) -> Iterator[StamperFactory | None]:
    """Open every store in the block, unless given ``stamper=``, with *factory*'s stamper.

    ``None`` restores :class:`NoStamper` for the block.
    """
    token = _STAMPER_FACTORY.set(factory)
    try:
        yield factory
    finally:
        _STAMPER_FACTORY.reset(token)
