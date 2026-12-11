# SPDX-License-Identifier: Apache-2.0
"""The directory types: who is in which group, and who is still active (athenaeum#3288).

Layering: tier 3, access group (imports nothing above tier 0).

A directory answers two questions about an identity key, each with a value or
a :class:`DirectoryUnavailable`:

* ``groups(key)``: the set of group names the identity belongs to;
* ``active(key)``: whether the identity is still a live member of the
  organisation.

An identity the directory does not know is not an error: ``groups`` is the
empty set and ``active`` is ``False``. The exception is ``oidc-claims``, which
answers ``DirectoryUnavailable`` for an identity whose in-bound token it has not
seen (the conformance kit allows both). ``DirectoryUnavailable`` means "could not
find out", and a caller must treat it as a refusal
(:attr:`~athenaeum.access.vocab.Reason.DIRECTORY_UNAVAILABLE`), never as an
empty answer.

:class:`CachingDirectory` wraps any directory with ``cache_ttl`` and
``max_offline``. Time comes from an injectable ``clock`` so tests never sleep.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from athenaeum.access.vocab import Reason

__all__ = [
    "DEFAULT_CACHE_TTL",
    "DEFAULT_MAX_GROUP_STALENESS",
    "DEFAULT_MAX_OFFLINE",
    "CachingDirectory",
    "DirectoryNotFound",
    "DirectoryUnavailable",
    "GroupDirectory",
    "IdentityKey",
    "denial_for",
    "parse_duration",
]

IdentityKey = tuple[str, ...]

#: Seconds a successful lookup stays fresh.
DEFAULT_CACHE_TTL = 300.0
#: Seconds a last-good value may be served while the backend is unreachable.
DEFAULT_MAX_OFFLINE = 3600.0
#: Seconds: the longest token lifetime ``oidc-claims`` accepts (15 minutes).
DEFAULT_MAX_GROUP_STALENESS = 900.0


@dataclass(frozen=True)
class DirectoryUnavailable:
    """The directory could not answer. Falsy so a careless ``if result`` fails closed."""

    reason: str = "directory unavailable"

    def __bool__(self) -> bool:
        return False


class DirectoryNotFound(Exception):
    """Raised by a network transport when the backend says the identity does not exist."""


@runtime_checkable
class GroupDirectory(Protocol):
    """Groups and active status for an identity key."""

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable: ...

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable: ...


_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)


def parse_duration(value: object) -> float:
    """Seconds for a policy duration: a non-negative int, or text like ``'12h'``.

    The same shapes :mod:`athenaeum.access.policy` accepts (``s``, ``m``, ``h``
    and ``d`` units; a bare number is seconds). Raises ``ValueError``.
    """
    if isinstance(value, bool):
        raise ValueError(f"invalid duration {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"invalid duration {value!r}: must not be negative")
        return float(value)
    if isinstance(value, str):
        found = _DURATION.match(value)
        if found:
            return float(found.group(1)) * _UNITS[found.group(2).lower() or "s"]
    raise ValueError(f"invalid duration {value!r}: expected seconds or text like '12h'")


def denial_for(directory: GroupDirectory, identity_key: IdentityKey) -> Reason | None:
    """``None`` when the identity is active, else the reason to refuse it.

    An inactive or removed identity is ``principal-inactive``; a directory that
    cannot answer is ``directory-unavailable`` (fail closed).
    """
    state = directory.active(identity_key)
    if isinstance(state, DirectoryUnavailable):
        return Reason.DIRECTORY_UNAVAILABLE
    return None if state is True else Reason.PRINCIPAL_INACTIVE


class CachingDirectory:
    """Cache another directory's answers, and fail closed when it stays away.

    * A successful answer is fresh for ``cache_ttl`` seconds.
    * After that the backend is asked again. A changed answer (a removal, so
      ``active`` turns ``False``) therefore shows within ``cache_ttl``.
    * When the backend is unavailable the last good answer is served until it
      is ``max_offline`` seconds old (measured per entry from its last
      successful fetch), then :class:`DirectoryUnavailable` is returned.
    """

    def __init__(
        self,
        inner: GroupDirectory,
        *,
        cache_ttl: float = DEFAULT_CACHE_TTL,
        max_offline: float = DEFAULT_MAX_OFFLINE,
        clock: Callable[[], float],
    ) -> None:
        if cache_ttl < 0 or max_offline < 0:
            raise ValueError("cache_ttl and max_offline must not be negative")
        if max_offline < cache_ttl:
            raise ValueError(
                f"max_offline ({max_offline:g}s) must be at least cache_ttl ({cache_ttl:g}s)"
            )
        self._inner = inner
        self._ttl = float(cache_ttl)
        self._max_offline = float(max_offline)
        self._clock = clock
        self._entries: dict[tuple[str, IdentityKey], tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _lookup(self, kind: str, key: IdentityKey, fetch: Callable[[], object]) -> object:
        slot = (kind, tuple(key))
        now = self._clock()
        with self._lock:
            held = self._entries.get(slot)
        if held is not None and 0 <= now - held[0] < self._ttl:
            return held[1]
        fresh = fetch()
        if not isinstance(fresh, DirectoryUnavailable):
            with self._lock:
                self._entries[slot] = (now, fresh)
            return fresh
        if held is not None and 0 <= now - held[0] <= self._max_offline:
            return held[1]
        return fresh

    def groups(self, identity_key: IdentityKey) -> frozenset[str] | DirectoryUnavailable:
        got = self._lookup("groups", identity_key, lambda: self._inner.groups(identity_key))
        assert isinstance(got, (frozenset, DirectoryUnavailable))
        return got

    def active(self, identity_key: IdentityKey) -> bool | DirectoryUnavailable:
        got = self._lookup("active", identity_key, lambda: self._inner.active(identity_key))
        assert isinstance(got, (bool, DirectoryUnavailable))
        return got


def as_group_set(values: Iterable[object]) -> frozenset[str]:
    """The non-empty string members of *values* as a frozenset."""
    return frozenset(v for v in values if isinstance(v, str) and v)
