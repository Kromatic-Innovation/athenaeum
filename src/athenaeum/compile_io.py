# SPDX-License-Identifier: Apache-2.0
"""One-path file helpers the compile and its routines share.

Code that holds only a path reaches it through the storage package: metadata through
``local.probe``, bytes through ``storage.read_file`` / ``write_file``, pages through a
directory view. Every refusal a storage door can raise is an ``OSError`` here, so an
``except OSError`` around a call holds (athenaeum#3272 to athenaeum#3274). They sit below
:mod:`athenaeum.librarian` so a routine it calls can use them too (athenaeum#3348).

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
    except STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc


def resolved_path(path: Path) -> Path:
    """*path* with symlinks followed and made absolute (no filesystem read)."""
    return _storage_local.probe(path).resolved
