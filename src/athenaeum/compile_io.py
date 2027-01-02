# SPDX-License-Identifier: Apache-2.0
"""One-path file helpers, and the run's locations, that the compile and its routines share.

Code that holds only a path reaches it through the storage package: metadata through
``local.probe``, bytes through ``storage.read_file`` / ``write_file``, pages through a
directory view. Every refusal a storage door can raise is an ``OSError`` here, so an
``except OSError`` around a call holds (athenaeum#3272 to athenaeum#3274). They sit below
:mod:`athenaeum.librarian` so a routine it calls can use them too (athenaeum#3348).

:func:`run_wiki` and :func:`run_raw` read a run context's wiki and raw directory as a store
and a location in it, :func:`run_knowledge_store` its knowledge root and
:func:`run_subdir` the folder of raw intake it is limited to (athenaeum#3919).

Layering: tier 4 records.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum import storage as _storage
from athenaeum.storage import MISSING
from athenaeum.storage import local as _storage_local

STORAGE_REFUSALS = (
    _storage.BackendKeyError,
    _storage.ConflictError,
    _storage_local.LocalRefusal,
)


def require_given(function: str, **given: Any) -> None:
    """Raise ``TypeError`` as Python does for a required argument left at ``MISSING``.

    A parameter after a converted one gets the ``MISSING`` default so the old call
    forms (the root passed by its old keyword) keep working (athenaeum#3917).
    """
    missing = [name for name, value in given.items() if value is MISSING]
    if missing:
        names = ", ".join(repr(name) for name in missing)
        raise TypeError(f"{function}() missing required argument(s): {names}")


def path_exists(path: Path) -> bool:
    """Whether *path* exists (symlinks followed)."""
    return _storage_local.probe(path).exists


def read_bytes(path: Path) -> bytes:
    """The bytes of the file at *path*; ``OSError`` when it is absent or refused."""
    try:
        data = _storage.read_file(path)
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return data


def read_text(path: Path) -> str:
    """The text of the file at *path* (UTF-8, universal newlines, as ``read_text``)."""
    text = read_bytes(path).decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def write_text(path: Path, text: str) -> None:
    """Atomically replace the file at *path* with *text* (parents created)."""
    try:
        _storage.write_file(path, text.encode("utf-8"))
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc


def write_page_text(path: Path, text: str) -> None:
    """Atomically replace the page at *path* with *text*, byte for byte."""
    name = path.name
    if not name.endswith(".md") or name.startswith(("_", ".")):
        write_text(path, text)
        return
    try:
        _storage.dir_view(path.parent).pages.put(name, text.encode("utf-8"))
    except _storage.PageChanged:
        raise  # an OSError already, and the run has to tell it apart (athenaeum#4593)
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc


def resolved_path(path: Path) -> Path:
    """*path* with symlinks followed and made absolute (no filesystem read)."""
    return _storage_local.probe(path).resolved


def run_wiki(ctx: Any) -> _storage.Resolved:
    """The run's wiki as the store that holds it and the location in it (athenaeum#3919).

    A callee that takes a store and a location reaches the run's wiki whatever it is: the
    default wiki of the store or a surface of it. :func:`athenaeum.librarian.run`
    always sets it; a context without it raises :class:`TypeError` rather than turning the
    wiki folder into a store.
    """
    return run_resolved(ctx, "wiki_res")


def run_resolved(ctx: Any, name: str) -> _storage.Resolved:
    """*ctx*'s ``knowledge_res``, ``wiki_res`` or ``raw_res``; ``TypeError`` when unset."""
    res = getattr(ctx, name, None)
    if res is None:
        raise TypeError(
            f"the run context has no {name}: build it with the run's store and locations "
            "(athenaeum#3919)"
        )
    return res


def run_raw(ctx: Any) -> _storage.Resolved:
    """The run's raw directory as a store and location; see :func:`run_wiki`."""
    return run_resolved(ctx, "raw_res")


def file_stamp(path: Path) -> Any:
    """The ``size`` / ``mtime_ns`` stamp of the regular file at *path*; ``OSError`` if none."""
    try:
        found = _storage.dir_view(path.parent).files.stamp(path.name)
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if found is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    return found


def remove_path(path: Path) -> None:
    """Remove the file at *path*; a missing file is an error as for ``unlink``."""
    try:
        removed = _storage.remove_file(path)
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if not removed:
        raise FileNotFoundError(2, "No such file or directory", str(path))


def run_subdir(ctx: Any) -> str | None:
    """The folder of the run's raw intake the run is limited to, ``None`` for all of it.

    athenaeum#3919: the walks for entity intake, shape rules, the intake audit,
    corrections and the retention check take it beside :func:`run_raw`, so refs and
    ledger keys stay the ones a run over all of the intake gives.
    """
    return getattr(ctx, "raw_folder", None)


def run_knowledge_store(ctx: Any) -> Any:
    """The run's knowledge root as a store (athenaeum#3919).

    For a callee that is handed the wiki's and the raw side's store and location apart
    from it, so the wiki need not be ``<knowledge root>/wiki``.
    """
    return run_resolved(ctx, "knowledge_res").store
