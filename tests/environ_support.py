# SPDX-License-Identifier: Apache-2.0
"""Environments whose values pytest does not print (athenaeum#4559, athenaeum#4587)."""

from __future__ import annotations

import functools
import os
import subprocess
from collections.abc import Callable, Mapping
from typing import Any


class ChildEnviron(dict[str, str]):
    """An environment for a child process that prints as its names.

    pytest prints the arguments of the functions in a traceback. When a spawn raises,
    the environment it was given is one of them.
    """

    def __repr__(self) -> str:
        return f"<environment of {len(self)}: {', '.join(sorted(map(str, self)))}>"

    def copy(self) -> ChildEnviron:
        return ChildEnviron(self)

    def __or__(self, other: Mapping[str, str]) -> ChildEnviron:  # type: ignore[override]
        return ChildEnviron({**self, **other})

    def __ror__(self, other: Mapping[str, str]) -> ChildEnviron:  # type: ignore[override]
        return ChildEnviron({**other, **self})


def child_environ(base: Mapping[str, str] | None, **more: str) -> ChildEnviron:
    """*base* and *more* as an environment for a child process.

    ``None`` is the environment of this process, as it is for ``subprocess``.
    The one way a test builds such an environment: ``tests/test_4587_child_environ.py``
    finds any other.
    """
    return ChildEnviron({**(os.environ if base is None else base), **more})


def hide_spawned_environs(init: Callable[..., None]) -> Callable[..., None]:
    """``Popen.__init__`` that holds its ``env`` as a :class:`ChildEnviron`.

    For the environments that athenaeum itself builds: its spawns run inside the tests too.
    """

    @functools.wraps(init)
    def hidden(self: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
        __tracebackhide__ = True
        if isinstance(kwargs.get("env"), Mapping):
            # A plain copy: bytes names and bad values are for Popen to judge.
            kwargs["env"] = ChildEnviron(kwargs["env"])
        init(self, *args, **kwargs)

    return hidden


def changed_names(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """The names that were added, removed or given another value."""
    return sorted(k for k in {*before, *after} if before.get(k) != after.get(k))
