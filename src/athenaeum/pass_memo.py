# SPDX-License-Identifier: Apache-2.0
"""What one answer pass has already worked out from a text it read.

A pass reads the same large files once per answer. Inside :func:`one_pass`, work
done on a text is kept by the text itself, so a file that was rewritten is worked
out again and one that was not is not. Outside it, everything is computed each
time.

Layering: L0, imports nothing from athenaeum.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

_Result = TypeVar("_Result")

_MEMO: ContextVar[dict[Hashable, Any] | None] = ContextVar("athenaeum_pass_memo", default=None)


@contextmanager
def one_pass() -> Iterator[None]:
    """Within this context :func:`once` works each key out a single time."""
    if _MEMO.get() is not None:
        yield
        return
    token = _MEMO.set({})
    try:
        yield
    finally:
        _MEMO.reset(token)


def once(key: Hashable, compute: Callable[[], _Result]) -> _Result:
    """``compute()``, or what it returned for *key* earlier in this pass.

    *key* must carry everything the result depends on. The result is shared:
    the caller must not change it.
    """
    memo = _MEMO.get()
    if memo is None:
        return compute()
    if key not in memo:
        memo[key] = compute()
    return memo[key]


_LOOKED: ContextVar[dict[Hashable, Any] | None] = ContextVar("athenaeum_looked", default=None)


@contextmanager
def only_looking() -> Iterator[None]:
    """For a command that changes nothing and answers for one caller, as ``doctor`` does:
    within this context :func:`looked` keeps what was read, whatever happens to the file
    meanwhile (athenaeum#4575). Not for a command that writes, nor for a server."""
    token = _LOOKED.set({})
    try:
        yield
    finally:
        _LOOKED.reset(token)


def looked(key: Hashable, read: Callable[[], _Result]) -> _Result:
    """``read()``, or what it returned for *key* before within :func:`only_looking`. An
    error is not kept. The result is shared: the caller must not change it."""
    memo = _LOOKED.get()
    if memo is None:
        return read()
    if key not in memo:
        memo[key] = read()
    return memo[key]


# A file that each answer rewrites has a new text every time, so what is worked
# out from a large text is kept for the latest texts only, file by file.
_SLOT: ContextVar[str] = ContextVar("athenaeum_pass_memo_slot", default="")
#: Texts kept per file, and for texts no file is named for.
_KEPT = 2


@contextmanager
def reading(path: str) -> Iterator[None]:
    """Within this context the texts :func:`latest` keeps belong to *path*."""
    token = _SLOT.set(path)
    try:
        yield
    finally:
        _SLOT.reset(token)


def latest(kind: str, text: str, compute: Callable[[], _Result]) -> _Result:
    """:func:`once` for a large text: only the latest few per file are kept."""
    memo = _MEMO.get()
    if memo is None:
        return compute()
    slots = memo.setdefault(("latest", kind), {})
    mine = slots.setdefault(_SLOT.get(), {})
    for held in slots.values():
        if text in held:
            value = held[text]
            break
    else:
        value = compute()
    mine.pop(text, None)
    mine[text] = value
    while len(mine) > _KEPT:
        del mine[next(iter(mine))]
    return value


def kept(kind: str) -> list[Any]:
    """What is held for the texts of *kind*, most recent per file last."""
    memo = _MEMO.get()
    slots = memo.get(("latest", kind), {}) if memo is not None else {}
    return [value for held in slots.values() for value in held.values()]
