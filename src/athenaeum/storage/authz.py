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
  ``system:scheduled``    allowed: the system itself, as today's ungated jobs
  ``system:librarian``    allowed: the compile run reads every vault, as it always has
  ``system:unattributed`` refused: an anonymous caller holds no read grant
  ``system:serve``        refused: a server outside any request is not the owner
  any other caller        asked of the per-caller predicate the entry point
                          supplies (``vault_read_gate.caller_vault_read_check``
                          for a served request); refused when none was supplied
  ======================  =====================================================

  The predicate receives the *caller*, so one facade serves many requests and no
  request's answers (or per-vault cache) reach another;
* a system caller must have a known name.

Layering: the storage seam (tier 3). It must not import an access module.
"""

from __future__ import annotations

from collections.abc import Callable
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
OWNER_CALLERS: frozenset[str] = frozenset({"cli", "hook", "scheduled", "librarian"})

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
#: ``cli`` and ``hook`` are the install's owner, ``scheduled`` is the system
#: itself, ``serve`` is a server process outside any one request (never the
#: owner), ``librarian`` is the nightly compile run (``librarian.run``: the install's owner,
#: because the run reads and rewrites every vault today and a narrower grant would stop it
#: compiling a restricted page; its audit rows name ``system:librarian``) and
#: ``unattributed`` is an anonymous caller. Any other name is refused.
SYSTEM_CALLERS: frozenset[str] = frozenset(
    {"cli", "hook", "scheduled", "librarian", "serve", "unattributed"}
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


class AccessDenied(PermissionError):
    """The authorizer refused an operation; no backend was called."""

    def __init__(self, op: str, location: str, reason: str | None) -> None:
        detail = f": {reason}" if reason else ""
        super().__init__(f"{op} refused on location {location!r}{detail}")
        self.op = op
        self.location = location
        self.reason = reason


@runtime_checkable
class Authorizer(Protocol):
    """Decides whether *caller* may perform *op* on *location*."""

    def check(self, caller: RequestContext, op: str, location: str) -> Decision: ...


@runtime_checkable
class SourceStamper(Protocol):
    """Stamps the source of a raw item as it is written or adopted (athenaeum#3239)."""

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
