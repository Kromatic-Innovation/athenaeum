# SPDX-License-Identifier: Apache-2.0
"""Shared helpers for the storage-wave acceptance and end-to-end tests (athenaeum#3242).

The tests here define done for the storage wave (storage epic athenaeum#3221).
They are marked ``storage_wave``, which runs in the default selection since
athenaeum#3225. Nothing in this module is a lane's to edit.

Caller: the issue asks for ``Caller.system("test")``, but ``SYSTEM_CALLERS``
(``athenaeum.storage.authz``) holds only ``cli``, ``hook``, ``scheduled``,
``serve`` and ``unattributed``, so ``DefaultAuthorizer`` refuses every call from
``system:test``. :data:`TEST_CALLER` is the caller the root ``tests/conftest.py``
installs for every test; :data:`OWNER_CALLER` (``system:cli``) is the install's
owner, needed to read a sensitive vault.
"""

from __future__ import annotations

import builtins
import importlib.util
import io
import os
import subprocess
import sys
import threading
import zoneinfo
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

#: A request principal that is NOT the owner (the root conftest installs the owner).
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


_LEGACY_LANE = "legacy-removal"


def _module_lanes() -> dict[str, str]:
    return _load_script("storage_wave_owners").read_module_lanes()


def _module_name(rel: Path) -> str:
    """The ``module_lanes.csv`` name of a path under ``src/athenaeum`` (dotted below the top)."""
    parts = rel.with_suffix("").parts
    if parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    return ".".join(parts)


# -- the no-disk, no-subprocess guard ----------------------------------------


def _is_tracer_frame(filename: str) -> bool:
    """Whether *filename* is the coverage measurement tool's own code."""
    parts = Path(filename).parts
    return "coverage" in parts and "site-packages" in parts


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _time_zone_roots() -> tuple[str, ...]:
    """Where the standard library reads time zones from: ``TZPATH`` and ``tzdata``."""
    spec = importlib.util.find_spec("tzdata")
    package = list(spec.submodule_search_locations or ()) if spec is not None else []
    return tuple(os.path.normpath(root) for root in (*zoneinfo.TZPATH, *package))


def _is_read(label: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
    if label in ("os.stat", "os.lstat", "os.listdir", "os.scandir"):
        return True
    if label in ("open", "io.open"):
        mode = args[1] if len(args) > 1 else kwargs.get("mode", "r")
        return not set("wax+") & set(mode)
    if label == "os.open":
        flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
        return not flags & _WRITE_FLAGS
    return False


class Guard:
    """Records file, directory and process calls made by code outside ``athenaeum.storage``.

    A call counts only when its nearest ``athenaeum`` frame is outside
    ``src/athenaeum/storage/``, so the storage package and test code are never
    blamed. Import what you need before entering the guard.

    A read of a time zone file is not recorded: ``zoneinfo`` reads one only the first
    time a process asks for that zone, so a test would pass or fail by its place in the
    run (athenaeum#4533).

    With *lane*, a call is recorded only when the culprit frame's module belongs to
    that lane in ``module_lanes.csv`` (athenaeum#3520): a lane answers for its own
    modules and for nothing else. A module no lane owns is never blamed under a lane
    filter. Without *lane* every module is blamed (the whole-pipeline form).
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

    def __init__(self, lane: str | None = None) -> None:
        self.lane = lane
        self._lane_modules = frozenset(lane_modules(lane)) if lane is not None else None
        self.disk: list[str] = []
        self.processes: list[str] = []
        self.git: list[str] = []
        self._tls = threading.local()
        self._zone_roots = _time_zone_roots()

    def _reads_a_time_zone(
        self, label: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> bool:
        path = args[0] if args else kwargs.get("path", kwargs.get("file"))
        if not isinstance(path, (str, bytes, os.PathLike)) or not _is_read(label, args, kwargs):
            return False
        name = os.path.normpath(os.fsdecode(path))
        return any(name == root or name.startswith(root + os.sep) for root in self._zone_roots)

    def _culprit(self) -> str | None:
        """The ``athenaeum`` frame to blame for the call being made, or ``None``.

        Unfiltered: the nearest ``athenaeum`` frame outside ``storage/``. With a lane,
        a frame of a module no lane owns (``__init__`` and the like) is looked
        through: the walk goes on and blames the next frame that belongs to the lane,
        so ``lane -> __init__ -> open`` is the lane's. A frame of another lane's
        module ends the walk: that lane answers for it.
        """
        frame = sys._getframe(2)
        while frame is not None:
            name = frame.f_code.co_filename
            if _is_tracer_frame(name):
                # The coverage tracer resolves a file's path the first time a function in
                # it runs; that I/O is the measuring tool's, not the code's (athenaeum#3225:
                # these tests run under ``--cov`` in CI since they joined the default run).
                return None
            if name.startswith(str(SRC) + os.sep):
                if name.startswith(str(STORAGE_DIR) + os.sep):
                    return None
                rel = Path(name).relative_to(SRC)
                if self._lane_modules is None:
                    return f"{rel}:{frame.f_lineno}"
                module = _module_name(rel)
                if module in self._lane_modules:
                    return f"{rel}:{frame.f_lineno}"
                if _module_lanes().get(module, _LEGACY_LANE) != _LEGACY_LANE:
                    return None
            frame = frame.f_back  # type: ignore[assignment]
        return None

    def _wrap(self, label: str, real: Callable[..., Any], sink: list[str]) -> Callable[..., Any]:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not getattr(self._tls, "busy", False):
                self._tls.busy = True
                try:
                    where = self._culprit()
                    if where is not None and not self._reads_a_time_zone(label, args, kwargs):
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

    The main store honours this value since athenaeum#3517: a phase opens a facade
    on it, so the knowledge root token never exists on disk.
    """
    return {"storage": {"history": "none", "backend": "memory"}}


def files_no_git_config() -> dict[str, Any]:
    return {"storage": {"history": "none"}}
