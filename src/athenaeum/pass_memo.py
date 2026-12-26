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
