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
* :func:`removed_paths` lists the paths removed since a time, for a reader that has to
  tell what Athenaeum took away from what went missing.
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

import contextlib
import contextvars
import json
import logging
import os
import re
import secrets
import stat
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import yaml

from athenaeum.clock import now_epoch
from athenaeum.models import frontmatter_start
from athenaeum.storage import local
from athenaeum.storage.paths import PathRefused, is_within_path
from athenaeum.storage.routing import Discard, Ref


class StorageFacade(Protocol):
    """What this module uses of :class:`athenaeum.storage.facade.StorageFacade`.

    A protocol rather than an import: the facade imports this module to file the undo
    copy of every replace and delete (athenaeum#3790), so an edge back would be a cycle.
    """

    @property
    def _locations(self) -> Any: ...

    @property
    def _serial(self) -> int: ...

    def _resolve(self, ref: Ref, field: str | None) -> Any: ...

    def read(
        self, ref: Ref, field: str | None = None, *, max_bytes: int | None = None
    ) -> bytes: ...

    def put(
        self, ref: Ref, data: bytes, *, expect: Any = ..., field: str | None = None
    ) -> dict[str, str]: ...

    def ref_for_path(self, path: Any) -> Ref: ...

__all__ = [
    "UNDO_AREA_KIND",
    "UNDO_DIRNAME",
    "UndoCopyError",
    "UndoError",
    "UndoFiled",
    "find_undo",
    "every_copy",
    "find_undo_for_path",
    "forget_matching",
    "forget_undo",
    "forget_undo_for",
    "purge_undo",
    "undo_copies_below",
    "put_undo",
    "put_undo_file",
    "put_undo_for_path",
    "read_undo",
    "removed_paths",
    "restore_undo",
    "undo_filed",
    "undo_operation",
]

log = logging.getLogger(__name__)

#: The :mod:`athenaeum.storage.local` kind of the shared undo area.
UNDO_AREA_KIND = "undo_area"

#: The directory under the cache directory the ``undo_area`` kind names.
UNDO_DIRNAME = "undo"

_SUFFIX = ".undo"
_ID = re.compile(r"^(?P<ms>\d{15})-(?P<tag>[0-9a-f]{8})$")
_DAY_SECONDS = 86400.0


class UndoError(Exception):
    """An undo call refused: a malformed or unknown id, or a ref that stores nowhere."""


class UndoCopyError(UndoError):
    """The storage layer could not file the undo copy, so the write was refused.

    Raised by a replace, delete or overwriting move through the storage layer
    (athenaeum#3790) before the backend is called: the object is unchanged.
    """


@dataclass
class UndoFiled:
    """The undo entries the storage layer filed inside an :func:`undo_filed` block."""

    #: ``(reference or None, path text, undo id)`` per entry, in filing order.
    entries: list[tuple[Ref | None, str, str]] = field(default_factory=list)

    @property
    def ids(self) -> list[str]:
        return [undo_id for _ref, _path, undo_id in self.entries]

    def for_ref(self, ref: Ref) -> str | None:
        """The id filed for *ref* (the first one), or ``None``."""
        for found, _path, undo_id in self.entries:
            if found == ref:
                return undo_id
        return None

    def for_path(self, path: Path | str) -> str | None:
        """The id filed for the absolute *path* (the first one), or ``None``."""
        wanted = os.path.abspath(os.fspath(path))
        for _ref, text, undo_id in self.entries:
            if text == wanted:
                return undo_id
        return None


#: The open :func:`undo_filed` recorders, innermost last.
_RECORDERS: contextvars.ContextVar[tuple[UndoFiled, ...]] = contextvars.ContextVar(
    "athenaeum_undo_recorders", default=()
)
#: The open :func:`undo_operation` scope: object identity -> the id filed for it.
_OPERATION: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "athenaeum_undo_operation", default=None
)


@contextlib.contextmanager
def undo_filed() -> Iterator[UndoFiled]:
    """Record the undo entries the storage layer files inside the block.

    The scoped accessor for a caller that keeps the id of the copy a write took (a
    recompile ledger row, a fold stub): the write files the copy, the caller reads its
    id here instead of filing its own.
    """
    recorder = UndoFiled()
    token = _RECORDERS.set((*_RECORDERS.get(), recorder))
    try:
        yield recorder
    finally:
        _RECORDERS.reset(token)


@contextlib.contextmanager
def undo_operation() -> Iterator[None]:
    """One logical operation: each object replaced inside it is copied once.

    The first replace, delete or overwriting move of an object files its pre-operation
    bytes; a later write of the same object in the block files nothing more. A
    transaction commit is one operation; a caller with a retry or rollback loop wraps
    the loop. Nested blocks share the outermost one.
    """
    if _OPERATION.get() is not None:
        yield
        return
    token = _OPERATION.set({})
    try:
        yield
    finally:
        _OPERATION.reset(token)


def _header(
    ref: Ref | None,
    path: str,
    mode: int | None,
    when: float,
    size: int,
    *,
    replaced: bool = False,
) -> dict[str, Any]:
    return {
        "ref": None
        if ref is None
        else {
            "namespace": ref.namespace,
            "name": ref.name,
            "page_type": ref.page_type,
            "location": ref.location,
        },
        "path": path,
        "mode": mode,
        "time": when,
        "size": size,
        # Only a copy the storage layer took of an object it then wrote again says so.
        **({"replaced": True} if replaced else {}),
    }


def _put_entry(
    header: dict[str, Any], data: bytes, cache_dir: Path | str | None, when: float
) -> str:
    undo_id = f"{int(when * 1000):015d}-{secrets.token_hex(4)}"
    payload = json.dumps(header, sort_keys=True).encode("utf-8") + b"\n" + data
    _area(cache_dir).put(undo_id + _SUFFIX, payload, create_only=True)
    return undo_id


def file_copy(
    identity: str,
    data: bytes,
    *,
    ref: Ref | None,
    path: str,
    mode: int | None,
    cache_dir: Path | str | None,
    replaced: bool = False,
) -> str:
    """File *data* (the bytes about to be replaced or removed) and return the entry id.

    Storage-internal: the write paths of the facade, the directory view and the
    transaction call it before the backend acts (athenaeum#3790). *identity* names the
    object (location and key, or the absolute path) for :func:`undo_operation`: inside
    one operation a second copy of the same object is not filed and the first id is
    returned. *replaced* says the object stays, with other bytes, so that
    :func:`removed_paths` does not report it (athenaeum#4412). Any failure raises
    :class:`UndoCopyError`; the caller refuses the write.
    """
    scope = _OPERATION.get()
    if scope is not None and identity in scope:
        return scope[identity]
    when = now_epoch()
    try:
        header = _header(ref, path, mode, when, len(data), replaced=replaced)
        undo_id = _put_entry(header, data, cache_dir, when)
    except Exception as exc:
        raise UndoCopyError(
            f"the undo copy of {path} could not be filed ({type(exc).__name__}: {exc}); "
            "the write is refused and the object is unchanged"
        ) from exc
    if scope is not None:
        scope[identity] = undo_id
    for recorder in _RECORDERS.get():
        recorder.entries.append((ref, path, undo_id))
    return undo_id


def forget_undo(
    ref: Ref,
    *,
    cache_dir: Path | str | None = None,
    path: str | os.PathLike[str] | None = None,
    uids: Collection[str] = (),
) -> list[str]:
    """Remove every entry recorded for *ref*, or for the on-disk *path* when given; return
    the removed ids.

    For erasure and redaction (athenaeum#3790): an entry holds the bytes from before the
    erasure, so it must not outlive it, and one filed by path alone has no reference.
    Raises :class:`UndoError` when an entry cannot be read, since the erasure could then
    not confirm that no copy is left.
    """
    return forget_undo_for(
        ref, None if path is None else os.fspath(path), cache_dir=cache_dir, uids=uids
    )


_UID_LINE = re.compile(rb"^uid:[ \t]*([\"']?)([^\s\"'#]+)", re.MULTILINE)


def page_uid(data: bytes | None) -> str:
    """The ``uid:`` in the frontmatter of the page *data*, or ``""``: the text of the value
    YAML reads, as every index has it (a plain ``01234567`` is the number 342391)."""
    if data and not data.startswith(b"---"):
        text = data.decode("utf-8", errors="replace")
        data = text[frontmatter_start(text) :].encode("utf-8")
    if not data or not data.startswith(b"---"):
        return ""
    found = _UID_LINE.search(data[: max(data.find(b"\n---", 3), 0)])
    if found is None:
        return ""
    uid = found.group(2).decode("utf-8", errors="replace")
    if not found.group(1):
        with contextlib.suppress(yaml.YAMLError, ValueError):
            value = yaml.safe_load(uid)
            return "" if value is None else str(value)
    return uid


def forget_undo_for(
    ref: Ref | None,
    path: str | None,
    *,
    cache_dir: Path | str | None = None,
    uids: Collection[str] = (),
) -> list[str]:
    """Remove every entry recorded for *ref* (when given), for the absolute *path* (when
    given) or for a page with one of *uids*; return the removed ids.

    A page keeps its uid when it is renamed, so the copies filed under its earlier names go
    as well (athenaeum#4359). Only copies of pages are matched that way: a raw note that
    carries the uid is another object. When another page shares the uid, its copies go too,
    since they may be this page's from before a rename; the log then names that page.

    For an erasure or redaction (athenaeum#3790): an entry may have been filed with the
    reference or by path alone, so both are matched. An entry that cannot be read raises
    :class:`UndoError` after the readable matches are removed: the caller must not report
    that no copy is left.
    """
    if ref is None and path is None:
        raise ValueError("forget_undo_for needs a reference or a path")
    area = _area(cache_dir)
    wanted = os.path.realpath(path) if path is not None else None
    removed: list[str] = []
    unreadable: list[str] = []
    shared: set[str] = set()
    for name in sorted(area.list()):
        if not name.endswith(_SUFFIX) or _ID.match(name[: -len(_SUFFIX)]) is None:
            continue
        undo_id = name[: -len(_SUFFIX)]
        try:
            header, data = _read_entry(undo_id, cache_dir)
        except (UndoError, OSError, local.LocalRefusal) as exc:
            unreadable.append(f"{undo_id} ({exc})")
            continue
        same_ref = ref is not None and header["ref"] == {
            "namespace": ref.namespace,
            "name": ref.name,
            "page_type": ref.page_type,
            "location": ref.location,
        }
        recorded = header.get("path")
        same_path = (
            wanted is not None
            and isinstance(recorded, str)
            and os.path.realpath(recorded) == wanted
        )
        same_uid = (
            bool(uids)
            and (header["ref"] or {}).get("namespace") == "pages"
            and page_uid(data) in uids
        )
        if same_ref or same_path or same_uid:
            if not (same_ref or same_path) and _still_a_page(recorded, page_uid(data)):
                shared.add(os.path.basename(str(recorded)))
            area.delete(name)
            removed.append(undo_id)
    if shared:
        log.warning(
            "undo: the erased page shares its uid with %s; the undo copies of that page were "
            "removed as well",
            ", ".join(sorted(shared)),
        )
    if unreadable:
        raise UndoError(
            "the undo area holds entries that could not be read, so it cannot be confirmed "
            f"that no copy of the erased object is left: {', '.join(unreadable)}"
        )
    return removed


def forget_matching(
    matches: Callable[[Mapping[str, Any] | None, bytes], bool],
    *,
    cache_dir: Path | str | None = None,
) -> None:
    """Remove every copy *matches* says yes to, and every half-written one a killed process
    left (athenaeum#4486).

    *matches* gets the recorded reference (``None`` for a copy without one, and for a
    half-written copy, whose bytes then start with the header) and the bytes. A copy that
    cannot be read raises :class:`UndoError` after the others are done.
    """
    area = _area(cache_dir)
    unreadable: list[str] = []
    for name in area.list():
        undo_id = name.removesuffix(_SUFFIX)
        if not name.endswith(_SUFFIX) or _ID.match(undo_id) is None:
            continue
        try:
            header, data = _read_entry(undo_id, cache_dir)
        except (UndoError, OSError, local.LocalRefusal) as exc:
            unreadable.append(f"{undo_id} ({exc})")
            continue
        if matches(header["ref"], data):
            area.delete(name)
    area.sweep_temps(lambda data: matches(None, data))
    if unreadable:
        raise UndoError(f"undo copies that could not be read: {', '.join(unreadable)}")


def _still_a_page(path: object, uid: str) -> bool:
    """Whether the file at *path* is there and carries *uid*."""
    from athenaeum.storage.wiki_dir import read_file

    if not isinstance(path, str) or not os.path.isabs(path):
        return False
    try:
        return page_uid(read_file(path)) == uid
    except (OSError, local.LocalRefusal):
        return False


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
    path = physical if physical is not None else f"{ref.namespace}:{ref.name}"
    undo_id = _put_entry(
        _header(ref, path, _mode_of(physical), when, len(data)), data, cache_dir, when
    )
    _note_filed(_identity(store, ref, physical), undo_id)
    return undo_id


def _identity(store: StorageFacade, ref: Ref, physical: str | None) -> str:
    """The object identity :func:`file_copy` uses for the same object (see there)."""
    if physical is not None:
        return os.path.realpath(physical)
    targets = store._resolve(ref, None)
    location, key = ("", ref) if isinstance(targets, Discard) else targets[0]
    return f"{store._serial}:{location}:{key.namespace}:{key.name}"


def _note_filed(identity: str, undo_id: str) -> None:
    """Inside an :func:`undo_operation`, a copy filed explicitly is the operation's copy: the
    storage layer's own hook does not file a second one for the same object."""
    scope = _OPERATION.get()
    if scope is not None:
        scope.setdefault(identity, undo_id)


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
    undo_id = _put_entry(
        _header(None, target, _mode_of(target), when, len(data)), data, cache_dir, when
    )
    _note_filed(os.path.realpath(target), undo_id)
    return undo_id


def put_undo_for_path(
    store: StorageFacade,
    path: Path | str,
    *,
    cache_dir: Path | str | None = None,
    now: float | None = None,
    refuse_outside: bool = False,
) -> str:
    """Copy the file at the absolute *path* into the undo area and return the entry id.

    Through :func:`put_undo` when a namespace of *store* owns the path (the copy is read
    through the facade and keeps its reference), through :func:`put_undo_file` when none
    does (a store's own root). With *refuse_outside*, a path no namespace of *store*
    owns raises ``ValueError`` instead and nothing is copied: the caller keeps the file
    (athenaeum#3919).
    """
    try:
        ref = store.ref_for_path(path)
    except ValueError:
        if refuse_outside:
            raise
        return put_undo_file(path, cache_dir=cache_dir, now=now)
    return put_undo(store, ref, cache_dir=cache_dir, now=now)


def _read_entry(undo_id: str, cache_dir: Path | str | None) -> tuple[dict[str, Any], bytes]:
    area = _area(cache_dir)
    name = _entry_id(undo_id) + _SUFFIX
    if not area.present(name):
        raise UndoError(f"no undo entry {undo_id!r} (purged, or never written)")
    return _parse_entry(undo_id, area.read(name))


def _parse_entry(undo_id: str, raw: bytes) -> tuple[dict[str, Any], bytes]:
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


def every_copy(*, cache_dir: Path | str | None = None) -> Iterator[tuple[str, bytes] | None]:
    """``(the name it was made from, bytes)`` of every copy in the area, also of one half
    written by a process that was killed; ``None`` for each that is damaged or cannot be
    read, so that a caller who must see them all knows it has not (athenaeum#4516).

    Raises ``OSError`` or a local refusal when the area itself cannot be listed.
    """
    area = _area(cache_dir)
    temps: list[bytes] = []

    def keep(data: bytes) -> bool:
        temps.append(data)
        return False  # nothing is removed

    def copy(undo_id: str, raw: bytes) -> tuple[str, bytes] | None:
        try:
            header, body = _parse_entry(undo_id, raw)
        except UndoError:
            return None
        ref = header["ref"]
        return str(ref["name"] if ref else header["path"]), body

    for name in area.list():
        undo_id = name.removesuffix(_SUFFIX)
        if not name.endswith(_SUFFIX) or _ID.match(undo_id) is None:
            yield None
            continue
        try:
            raw = area.read(name)
        except FileNotFoundError:
            continue  # purged since the listing
        except (OSError, local.LocalRefusal):
            yield None
            continue
        yield copy(undo_id, raw)
    area.sweep_temps(keep)
    for raw in temps:
        yield copy("a half-written copy", raw)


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


def find_undo_for_path(
    store: StorageFacade, path: Path | str, *, cache_dir: Path | str | None = None
) -> list[str]:
    """:func:`find_undo` for the reference *store* gives the absolute *path*, by its text.

    Raises ``ValueError`` for a path no namespace of *store* owns (athenaeum#3919).
    """
    return find_undo(store.ref_for_path(path), cache_dir=cache_dir)


def undo_copies_below(
    root: Path | str, *, cache_dir: Path | str | None = None
) -> Iterator[tuple[Path, float, bytes]]:
    """``(recorded path, when (epoch), bytes)`` of each copy of a file below *root*. An entry
    that cannot be read is passed over."""
    for name in _area(cache_dir).list():
        match = _ID.match(name[: -len(_SUFFIX)]) if name.endswith(_SUFFIX) else None
        if match is None:
            continue
        try:
            header, data = _read_entry(name[: -len(_SUFFIX)], cache_dir)
            path = str(header.get("path") or "")
            below = os.path.isabs(path) and is_within_path(path, root)
        except (UndoError, OSError, local.LocalRefusal, PathRefused):
            continue
        if below:
            yield Path(path), int(match.group("ms")) / 1000, data


def removed_paths(since: float, *, cache_dir: Path | str | None = None) -> set[str]:
    """The recorded paths of what was removed on this machine from *since* (epoch) on.

    Each removal leaves an entry here, so this is the record of what Athenaeum itself took
    away (athenaeum#4412). The newest entry of a path decides: one whose last copy is of an
    object that was written again is left out. An entry that cannot be read is passed over.
    An entry filed by a caller before it removes an object says nothing about whether the
    removal then happened: check that the object is gone. Purged entries are not known, so
    nothing older than the undo window is.
    """
    first = int(since * 1000)
    newest: dict[str, tuple[int, bool]] = {}
    for name in _area(cache_dir).list():
        match = _ID.match(name[: -len(_SUFFIX)]) if name.endswith(_SUFFIX) else None
        if match is None or int(match.group("ms")) < first:
            continue
        try:
            header, _data = _read_entry(name[: -len(_SUFFIX)], cache_dir)
        except (UndoError, OSError, local.LocalRefusal):
            continue
        path = header.get("path")
        if isinstance(path, str):
            entry = (int(match.group("ms")), header.get("replaced") is True)
            newest[path] = max(newest.get(path, entry), entry)
    return {path for path, (_ms, replaced) in newest.items() if not replaced}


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
    from athenaeum.storage.hold_net import shown_openly

    header, data = _read_entry(undo_id, cache_dir)
    if header["ref"] is None:
        from athenaeum.storage.wiki_dir import write_file

        target = header["path"]
        with shown_openly((os.path.basename(target), data)):  # the page had these names
            write_file(target, data)
        mode = header.get("mode")
        if isinstance(mode, int) and not isinstance(mode, bool):
            try:
                os.chmod(target, mode & 0o777)
            except OSError:
                pass
        return None
    ref = Ref(**header["ref"])
    with shown_openly((ref.name, data)):  # the page had these names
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
    before: Callable[[int], object] | None = None,
) -> list[str]:
    """Remove entries older than the window and nothing newer; return the purged ids.

    The window is *window_days* when given, else the one shared setting
    (:func:`athenaeum.config.resolve_undo_window_days`). Idempotent: a second call finds
    nothing left to remove. A name in the area that is not an entry name is left alone.
    *before* is told how many go, before the first does, when there is one.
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
        purged.append(name[: -len(_SUFFIX)])
    if purged and before is not None:
        before(len(purged))
    area.delete_all(undo_id + _SUFFIX for undo_id in purged)
    return purged
