# SPDX-License-Identifier: Apache-2.0
"""The shared rolling undo area (athenaeum#3617, epic athenaeum#3582).

Policy: ``docs/design/undo-window.md``. Backup and long-term undo belong to the storage
medium; Athenaeum keeps one short rolling undo. This module is that undo: one local area
under the cache directory, never part of any store, purged once an entry is older than the
one window setting (``librarian.undo_window_days``, default 7 days).

* :func:`put_undo` copies what is about to be lost (the bytes, the original reference and
  path, the file mode, the time) into the area and returns an id. It reads through the
  store facade, so the read is authorized and routed like any other.
* :func:`put_undo_for_path` is the one call for a caller that has a path: the reference
  when a namespace owns it, the path alone when none does.
* :func:`put_undo_file` is the same for a file by its path alone, for one that lies in no
  namespace of any store (a store's own root); the entry records the path and no
  reference.
* :func:`read_undo` returns an entry's bytes without writing them anywhere, for a
  restore that re-queues the content rather than putting it back where it was.
* :func:`restore_undo` writes an entry back through the store facade (an entry recorded
  by path is written back to that path) and re-applies the recorded mode.
* :func:`find_undo` lists the entry ids recorded for one reference, newest first, so a
  restore command that knows only what was removed can find its copy.
* :func:`purge_undo` removes entries older than the window and nothing newer. It is
  idempotent and takes no path: it acts on entry names inside the area only, and refuses
  anything that is not an entry name.

Nothing here asks whether the store is git, a synced folder or a plain directory: the
behaviour is the same on every medium. The area is the ``undo_area`` kind of
:mod:`athenaeum.storage.local`: private (``0600`` files, ``0700`` directories) and refused
inside a store location, so an undo copy is never staged, committed or synced with the
store.

An entry is one file ``<epoch-ms>-<8 hex>.undo``: a JSON header line, a newline, then the
raw bytes. The age of an entry is read from its name, so a purge reads no content.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.clock import now_epoch
from athenaeum.storage import local
from athenaeum.storage.routing import Discard, Ref

if TYPE_CHECKING:
    from athenaeum.storage.facade import StorageFacade

__all__ = [
    "UNDO_AREA_KIND",
    "UNDO_DIRNAME",
    "UndoError",
    "find_undo",
    "purge_undo",
    "put_undo",
    "put_undo_file",
    "put_undo_for_path",
    "read_undo",
    "restore_undo",
]

#: The :mod:`athenaeum.storage.local` kind of the shared undo area.
UNDO_AREA_KIND = "undo_area"

#: The directory under the cache directory the ``undo_area`` kind names.
UNDO_DIRNAME = "undo"

_SUFFIX = ".undo"
_ID = re.compile(r"^(?P<ms>\d{15})-(?P<tag>[0-9a-f]{8})$")
_DAY_SECONDS = 86400.0


class UndoError(Exception):
    """An undo call refused: a malformed or unknown id, or a ref that stores nowhere."""


def _area(cache_dir: Path | str | None) -> local.Area:
    return local.area(UNDO_AREA_KIND, cache_dir=cache_dir)


def _entry_id(undo_id: str) -> str:
    if not isinstance(undo_id, str) or _ID.match(undo_id) is None:
        raise UndoError(f"{undo_id!r} is not an undo id; nothing outside the undo area is touched")
    return undo_id


def _physical(store: StorageFacade, ref: Ref) -> str | None:
    """The on-disk path of *ref* when its location is a directory on disk, else ``None``."""
    targets = store._resolve(ref, None)
    if isinstance(targets, Discard):
        raise UndoError(f"{ref.name} is discarded by routing and stored nowhere")
    location, key = targets[0]
    backend = store._locations[location].backend
    root = getattr(backend, "root", None)
    rel_path = getattr(backend, "rel_path", None)
    if not isinstance(root, str) or rel_path is None:
        return None
    return os.path.join(root, str(rel_path(key)))


def _mode_of(path: str | None) -> int | None:
    if path is None:
        return None
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else None


def put_undo(
    store: StorageFacade,
    ref: Ref,
    *,
    cache_dir: Path | str | None = None,
    now: float | None = None,
) -> str:
    """Copy the object at *ref* into the undo area and return the entry id.

    Call it before an operation removes or replaces the object. The bytes are read through
    *store*; the entry records the original reference and path, the file mode (when the
    location is a directory on disk) and the time.
    """
    data = store.read(ref)
    when = now_epoch() if now is None else now
    physical = _physical(store, ref)
    header = {
        "ref": {
            "namespace": ref.namespace,
            "name": ref.name,
            "page_type": ref.page_type,
            "location": ref.location,
        },
        "path": physical if physical is not None else f"{ref.namespace}:{ref.name}",
        "mode": _mode_of(physical),
        "time": when,
        "size": len(data),
    }
    undo_id = f"{int(when * 1000):015d}-{secrets.token_hex(4)}"
    payload = json.dumps(header, sort_keys=True).encode("utf-8") + b"\n" + data
    _area(cache_dir).put(undo_id + _SUFFIX, payload, create_only=True)
    return undo_id


def put_undo_file(
    path: Path | str,
    *,
    cache_dir: Path | str | None = None,
    now: float | None = None,
) -> str:
    """Copy the file at *path* into the undo area and return the entry id.

    For a file that has no :class:`~athenaeum.storage.routing.Ref`, because it lies in no
    namespace of any store. The entry records the absolute path, the file mode and the
    time, and no reference; :func:`restore_undo` writes it back to that path.
    """
    from athenaeum.storage.wiki_dir import read_file

    target = os.path.abspath(os.fspath(path))
    data = read_file(target)
    if data is None:
        raise UndoError(f"{target} does not exist; there is nothing to copy")
    when = now_epoch() if now is None else now
    header = {
        "ref": None,
        "path": target,
        "mode": _mode_of(target),
        "time": when,
        "size": len(data),
    }
    undo_id = f"{int(when * 1000):015d}-{secrets.token_hex(4)}"
    payload = json.dumps(header, sort_keys=True).encode("utf-8") + b"\n" + data
    _area(cache_dir).put(undo_id + _SUFFIX, payload, create_only=True)
    return undo_id


def put_undo_for_path(
    store: StorageFacade,
    path: Path | str,
    *,
    cache_dir: Path | str | None = None,
    now: float | None = None,
) -> str:
    """Copy the file at the absolute *path* into the undo area and return the entry id.

    Through :func:`put_undo` when a namespace of *store* owns the path (the copy is read
    through the facade and keeps its reference), through :func:`put_undo_file` when none
    does (a store's own root).
    """
    try:
        ref = store.ref_for_path(path)
    except ValueError:
        return put_undo_file(path, cache_dir=cache_dir, now=now)
    return put_undo(store, ref, cache_dir=cache_dir, now=now)


def _read_entry(undo_id: str, cache_dir: Path | str | None) -> tuple[dict[str, Any], bytes]:
    area = _area(cache_dir)
    name = _entry_id(undo_id) + _SUFFIX
    if not area.present(name):
        raise UndoError(f"no undo entry {undo_id!r} (purged, or never written)")
    raw = area.read(name)
    head, sep, body = raw.partition(b"\n")
    if not sep:
        raise UndoError(f"undo entry {undo_id!r} is damaged: no header")
    try:
        header = json.loads(head)
        recorded = header["ref"]
        ref_fields = (
            None
            if recorded is None
            else {k: recorded[k] for k in ("namespace", "name", "page_type", "location")}
        )
        if recorded is None and not isinstance(header["path"], str):
            raise TypeError("a path entry records its path")
    except (ValueError, KeyError, TypeError) as exc:
        raise UndoError(f"undo entry {undo_id!r} is damaged: bad header") from exc
    header["ref"] = ref_fields
    return header, body


def find_undo(ref: Ref, *, cache_dir: Path | str | None = None) -> list[str]:
    """The ids of the entries recorded for *ref*, newest first; empty when there is none.

    An entry matches when the original reference it recorded equals *ref*. A name in the
    area that is not an entry, and an entry that cannot be read, are skipped: a lookup
    never raises for a damaged neighbour. Purged entries are not listed.
    """
    area = _area(cache_dir)
    found: list[str] = []
    for name in sorted(area.list(), reverse=True):
        if not name.endswith(_SUFFIX) or _ID.match(name[: -len(_SUFFIX)]) is None:
            continue
        undo_id = name[: -len(_SUFFIX)]
        try:
            header, _data = _read_entry(undo_id, cache_dir)
        except (UndoError, OSError, local.LocalRefusal):
            continue
        if header["ref"] is not None and header["ref"] == {
            "namespace": ref.namespace,
            "name": ref.name,
            "page_type": ref.page_type,
            "location": ref.location,
        }:
            found.append(undo_id)
    return found


def read_undo(undo_id: str, *, cache_dir: Path | str | None = None) -> bytes:
    """The bytes of entry *undo_id*; nothing is written. Raises :class:`UndoError` for an
    unknown, purged or damaged entry."""
    return _read_entry(undo_id, cache_dir)[1]


def restore_undo(
    store: StorageFacade,
    undo_id: str,
    *,
    cache_dir: Path | str | None = None,
) -> Ref | None:
    """Write entry *undo_id* back to its original reference through *store*.

    Re-applies the recorded file mode. The entry is kept: it ages out with the window.
    Returns the :class:`~athenaeum.storage.routing.Ref` written, or ``None`` for an entry
    :func:`put_undo_file` recorded by path, which is written back to that path.
    """
    header, data = _read_entry(undo_id, cache_dir)
    if header["ref"] is None:
        from athenaeum.storage.wiki_dir import write_file

        target = header["path"]
        write_file(target, data)
        mode = header.get("mode")
        if isinstance(mode, int) and not isinstance(mode, bool):
            try:
                os.chmod(target, mode & 0o777)
            except OSError:
                pass
        return None
    ref = Ref(**header["ref"])
    store.put(ref, data)
    mode = header.get("mode")
    physical = _physical(store, ref)
    if isinstance(mode, int) and not isinstance(mode, bool) and physical is not None:
        try:
            if stat.S_ISREG(os.lstat(physical).st_mode):
                os.chmod(physical, mode & 0o777)
        except OSError:
            pass  # the object is not a plain file on this medium; the mode has no meaning
    return ref


def purge_undo(
    config: dict[str, Any] | None = None,
    *,
    window_days: int | None = None,
    cache_dir: Path | str | None = None,
    now: float | None = None,
) -> list[str]:
    """Remove entries older than the window and nothing newer; return the purged ids.

    The window is *window_days* when given, else the one shared setting
    (:func:`athenaeum.config.resolve_undo_window_days`). Idempotent: a second call finds
    nothing left to remove. A name in the area that is not an entry name is left alone.
    """
    if window_days is None:
        from athenaeum.config import resolve_undo_window_days

        window_days = resolve_undo_window_days(config)
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days <= 0:
        raise UndoError(f"the undo window must be a positive number of days, not {window_days!r}")
    cutoff_ms = int(((now_epoch() if now is None else now) - window_days * _DAY_SECONDS) * 1000)
    area = _area(cache_dir)
    purged: list[str] = []
    for name in area.list():
        if not name.endswith(_SUFFIX):
            continue
        match = _ID.match(name[: -len(_SUFFIX)])
        if match is None or int(match.group("ms")) >= cutoff_ms:
            continue
        area.delete(name)
        purged.append(name[: -len(_SUFFIX)])
    return purged
