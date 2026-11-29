# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the storage-wave acceptance and end-to-end tests (athenaeum#3242).

The tests here are FAILING tests that define done for the storage wave
(storage epic athenaeum#3221); every one is marked ``storage_wave``, which
``addopts`` deselects. A lane removes the marker from its own acceptance test
when it lands. Nothing in this module is a lane's to edit.

Caller: the issue asks for ``Caller.system("test")``, but ``SYSTEM_CALLERS``
(``athenaeum.storage.authz``) holds only ``cli``, ``hook``, ``scheduled``,
``serve`` and ``unattributed``, so ``DefaultAuthorizer`` refuses every call from
``system:test``. :data:`TEST_CALLER` is the caller the root ``tests/conftest.py``
installs for every test; :data:`OWNER_CALLER` (``system:cli``) is the install's
owner, needed to read a sensitive vault.
"""

from __future__ import annotations

import builtins
import io
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tests.storage_wave.test_storage_boundary import (
    REPO,
    _load_script,
    scan_tree,
)

SRC = REPO / "src" / "athenaeum"
STORAGE_DIR = SRC / "storage"

#: Caller the root conftest installs for every test (not the owner).
TEST_CALLER_ARGS = {"principal": "test", "transport": "test"}


def test_caller() -> Any:
    from athenaeum.request_context import RequestContext

    return RequestContext(**TEST_CALLER_ARGS)


def owner_caller() -> Any:
    from athenaeum.request_context import Caller

    return Caller.system("cli")


# -- lane data ---------------------------------------------------------------


def lane_modules(lane: str) -> list[str]:
    """Modules the wave assigns to *lane* (``module_lanes.csv``)."""
    lanes = _load_script("storage_wave_owners").read_module_lanes()
    modules = sorted(m for m, owner in lanes.items() if owner == lane)
    assert modules, f"no module is assigned to lane {lane!r} in module_lanes.csv"
    return modules


def lane_hits(lane: str) -> list[str]:
    """Boundary-lint hits across every module of *lane*, one line each."""
    tree = scan_tree()
    return [f"{m}: {hit}" for m in lane_modules(lane) for hit in tree.get(m, ())]


def assert_lane_clean(lane: str) -> None:
    """Fail with the first lint hits of *lane* until its modules go through storage."""
    hits = lane_hits(lane)
    assert not hits, (
        f"lane {lane}: {len(hits)} direct file/git/subprocess access(es) outside "
        f"athenaeum.storage; first: " + " | ".join(hits[:5])
    )


# -- the no-disk, no-subprocess guard ----------------------------------------


class Guard:
    """Records file, directory and process calls made by code outside ``athenaeum.storage``.

    A call counts only when its nearest ``athenaeum`` frame is outside
    ``src/athenaeum/storage/``, so the storage package and test code are never
    blamed. Import what you need before entering the guard.
    """

    _OS_CALLS = (
        "mkdir",
        "makedirs",
        "replace",
        "rename",
        "remove",
        "unlink",
        "rmdir",
        "listdir",
        "scandir",
        "stat",
        "lstat",
        "open",
    )

    def __init__(self) -> None:
        self.disk: list[str] = []
        self.processes: list[str] = []
        self.git: list[str] = []
        self._tls = threading.local()

    def _culprit(self) -> str | None:
        frame = sys._getframe(2)
        while frame is not None:
            name = frame.f_code.co_filename
            if name.startswith(str(SRC) + os.sep):
                if name.startswith(str(STORAGE_DIR) + os.sep):
                    return None
                return f"{Path(name).relative_to(SRC)}:{frame.f_lineno}"
            frame = frame.f_back  # type: ignore[assignment]
        return None

    def _wrap(self, label: str, real: Callable[..., Any], sink: list[str]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not getattr(self._tls, "busy", False):
                self._tls.busy = True
                try:
                    where = self._culprit()
                    if where is not None:
                        shown = args[0] if args else kwargs.get("path", "")
                        sink.append(f"{label}({str(shown)[:80]}) at {where}")
                finally:
                    self._tls.busy = False
            return real(*args, **kwargs)

        return wrapper

    @contextmanager
    def active(self) -> Iterator[Guard]:
        saved: list[tuple[Any, str, Any]] = []

        def patch(obj: Any, name: str, label: str, sink: list[str]) -> None:
            real = getattr(obj, name)
            saved.append((obj, name, real))
            setattr(obj, name, self._wrap(label, real, sink))

        patch(builtins, "open", "open", self.disk)
        patch(io, "open", "io.open", self.disk)
        for name in self._OS_CALLS:
            patch(os, name, f"os.{name}", self.disk)

        real_popen = subprocess.Popen
        guard = self

        class SpyPopen(real_popen):  # type: ignore[misc, valid-type]
            def __init__(self, args: Any, *a: Any, **kw: Any) -> None:
                where = guard._culprit()
                if where is not None:
                    text = args if isinstance(args, str) else " ".join(map(str, args))
                    guard.processes.append(f"subprocess({text[:80]}) at {where}")
                    if text.split()[:1] == ["git"] or "/git " in f"{text} ":
                        guard.git.append(text[:80])
                super().__init__(args, *a, **kw)

        subprocess.Popen = SpyPopen  # type: ignore[misc]
        try:
            yield self
        finally:
            subprocess.Popen = real_popen  # type: ignore[misc]
            for obj, name, real in reversed(saved):
                setattr(obj, name, real)


def run_entry(fn: Callable[[], Any]) -> str | None:
    """Run a pipeline entry point; return its exception text instead of raising.

    The test then reports what the entry point touched, which is the real
    answer; an exception on the way is shown in the failure message.
    """
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - the failure is the answer
        return f"{type(exc).__name__}: {exc}"
    return None


def memory_config() -> dict[str, Any]:
    """The configuration that selects the memory backend for the main store.

    The facade builds a memory location only for a named surface adapter today;
    the main store has no such switch. The lane that adds one (athenaeum#3243
    onwards) edits this one function.
    """
    return {"storage": {"history": "none", "backend": "memory"}}


def files_no_git_config() -> dict[str, Any]:
    return {"storage": {"history": "none"}}
