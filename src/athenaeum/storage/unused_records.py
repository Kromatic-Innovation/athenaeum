# SPDX-License-Identifier: Apache-2.0
"""Removes the private record of a withheld value once nothing points to it (athenaeum#4516).

A record is ``sensitivity/<name>/<record id>.md`` in a private location: the card of a privacy
rule (:mod:`athenaeum.storage.cards`) or the record of a sensitivity class
(:func:`athenaeum.storage.markers.render_vault_record`). Nothing removes one when a page is
deleted, because the page can be moved, restored or synced back. :func:`clean_unused_records`
reads every place that can hold its pointer. A record found in none of them is marked with the
time, and removed only when a later reading still finds none and the mark is old enough.

The search is for the 32 characters of the record id in the bytes of a file, not for a
well-formed pointer, so a pointer that was cut short or wrapped over lines still counts. Every
file of the knowledge directory, of each location, of each intake folder and of the local
places that hold page text is read. When one of them cannot be read, or a folder that should be
there is not, no record is removed and no mark is written.

Nothing returned or logged here names a value, a file or a record: counts and locations only.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.models import parse_frontmatter
from athenaeum.storage import local
from athenaeum.storage.backend import BackendError, ConflictError, Key
from athenaeum.storage.cards import remove_records
from athenaeum.storage.intake_roots import intake_roots_status
from athenaeum.storage.markers import SENSITIVITY_ROUTED_FLAG
from athenaeum.storage.place import location_destination, private_names_away
from athenaeum.storage.routing import available_adapters
from athenaeum.storage.screen import RECORD_ID_RE, VAULT_RECORD_DIR
from athenaeum.storage.txn import TXN_LEASE
from athenaeum.storage.wiki_dir import dir_view, in_memory
from athenaeum.storage.withheld import ASKED, STATE_OWNER_SAID, Card, card_from, held_value

if TYPE_CHECKING:
    from athenaeum.storage.facade import StorageFacade

__all__ = ["UnusedRecords", "clean_unused_records"]

log = logging.getLogger(__name__)

_STATE_KIND = "unused_records"
_INDEX_NAME = "_index.jsonl"
_QUEUE_NAME = "_pending_questions.md"
#: Local places that can hold the text of a page or the id of a record.
_LOCAL_KINDS = (
    "undo_area",
    "pending_batches",
    "note_cards",
    "raw_screened",
    "storage_moves",
    "legacy_drop_ledger",
    "legacy_drop_quarantine",
)
#: Files that are never text. Their bytes are searched as they are.
_BINARY_SUFFIXES = frozenset(
    ".png .jpg .jpeg .gif .webp .heic .tif .tiff .bmp .ico .pdf .mp3 .mp4 .m4a .wav .mov "
    ".woff .woff2 .ttf .db .sqlite .sqlite3 .pyc .ots .tsr".split()
)
_BINARY_NAMES = frozenset({".DS_Store", "Thumbs.db"})
#: The first bytes of a compressed file: what is in it cannot be searched.
_PACKED = (b"\x1f\x8b", b"PK\x03\x04", b"\x28\xb5\x2f\xfd", b"\xfd7zXZ\x00", b"BZh9")
#: What may break up an id that still says which record it is.
_BREAKS = re.compile(rb"\\[nrt]|[\s\\>-]")
_HEX_RUN = re.compile(rb"[0-9a-f]{32,}")
_CUT_POINTER = re.compile(rb"\[sensitive:[a-z0-9_-]+:([0-9a-f]{4,31})(?![0-9a-f])")

#: A record: its location, the folder under ``sensitivity/`` and its id.
_At = tuple[str, str, str]


@dataclass
class UnusedRecords:
    """What a reading found, as counts."""

    records: int = 0
    in_use: int = 0
    #: Kept because a contact record that has the value is named by the record.
    on_contact: int = 0
    #: Kept because an answer or an open question waits on it.
    waiting_on_owner: int = 0
    #: In no place, and marked for less than the wait, or not marked yet.
    unused: int = 0
    #: In no place for the whole wait: what ``--apply`` removes.
    ready: int = 0
    removed: int = 0
    #: Ready, and not removed: changed at that moment, or the location refused the write.
    not_removed: int = 0
    #: Why nothing may be removed, one line each, with no name of a file.
    problems: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {name: value for name, value in vars(self).items() if name != "problems"}


@dataclass
class _Record:
    version: str
    data: bytes
    card: Card | None


@dataclass
class _Reading:
    records: dict[_At, _Record] = field(default_factory=dict)
    #: The records some place that is no record of its own names.
    named: set[_At] = field(default_factory=set)
    #: The records each record names.
    refs: dict[_At, set[_At]] = field(default_factory=dict)
    #: The text of the open questions.
    questions: list[bytes] = field(default_factory=list)
    unread: dict[str, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    #: The folders of private locations that hold files.
    folders: set[str] = field(default_factory=set)

    def failed(self, place: str) -> None:
        self.unread[place] = self.unread.get(place, 0) + 1


def _files(root: Path, reading: _Reading, place: str, skip: set[str]) -> Iterator[Path]:
    """Every regular file below *root*, following links; what cannot be listed or followed is
    counted under *place*."""
    seen: set[tuple[int, int]] = set()
    todo = [root]
    while todo:
        folder = todo.pop()
        try:
            found = os.stat(folder)
            if (found.st_dev, found.st_ino) in seen or os.path.realpath(folder) in skip:
                continue
            seen.add((found.st_dev, found.st_ino))
            with os.scandir(folder) as entries:
                listed = sorted(entries, key=lambda e: e.name)
        except OSError:
            reading.failed(place)
            continue
        for entry in listed:
            if entry.name == ".git":
                continue
            try:
                mode = entry.stat().st_mode
            except OSError:  # gone, or a link that leads nowhere
                if entry.is_symlink() or os.path.lexists(entry.path):
                    reading.failed(place)
                continue
            if entry.name.endswith(".icloud"):
                reading.failed(place)  # only a stand-in of a file is here
            if stat.S_ISDIR(mode):
                todo.append(Path(entry.path))
            elif stat.S_ISREG(mode):
                yield Path(entry.path)


def _readable(data: bytes, name: str) -> bool:
    """Whether a search of *data* says what it names."""
    if data.startswith(_PACKED):
        return False
    if name in _BINARY_NAMES or os.path.splitext(name)[1].lower() in _BINARY_SUFFIXES:
        return True
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _named_in(data: bytes, ids: dict[bytes, list[_At]]) -> set[_At]:
    """The records of *ids* that *data* names."""
    low = data.lower()
    joined = _BREAKS.sub(b"", low)
    found: set[_At] = set()
    for run in _HEX_RUN.finditer(joined):
        text = run.group()
        for start in range(len(text) - 31):
            found.update(ids.get(text[start : start + 32], ()))
    for source in (low, joined):
        for cut in _CUT_POINTER.finditer(source):
            prefix = cut.group(1)
            for record_id, at in ids.items():
                if record_id.startswith(prefix):
                    found.update(at)
    return found


def _record_of(parts: tuple[str, ...]) -> tuple[str, str] | None:
    """``(folder, record id)`` when the path *parts* is that of a record."""
    if len(parts) < 3 or parts[-3] != VAULT_RECORD_DIR or not parts[-1].endswith(".md"):
        return None
    record_id = parts[-1].removesuffix(".md")
    return (parts[-2], record_id) if RECORD_ID_RE.match(record_id) else None


def _is_index(parts: tuple[str, ...]) -> bool:
    """Whether *parts* is the index beside the records, or a piece of it."""
    return any(
        part.lstrip(".").startswith(_INDEX_NAME) and parts[at - 2 : at - 1] == (VAULT_RECORD_DIR,)
        for at, part in enumerate(parts)
        if at >= 2
    )


def _private_roots(
    store: StorageFacade, config: dict[str, Any] | None, reading: _Reading
) -> dict[str, str]:
    """``{real path of its folder: name}`` of each location outside the corpus."""
    found: dict[str, str] = {}
    for name, adapter in available_adapters(config).items():
        if adapter.corpus_policy.in_corpus or name not in store.locations():
            continue
        try:
            root = location_destination(store, config, location=name).root
            found.setdefault(os.path.realpath(root), name)
        except (OSError, ValueError, BackendError):
            reading.failed(f"location {name!r}")
    return found


def _declared_places(
    store: StorageFacade, config: dict[str, Any] | None, reading: _Reading
) -> list[tuple[str, Path]]:
    """``(what to call it, folder)`` of every folder that is read, and what is away."""
    from athenaeum.config import resolve_extra_intake_roots

    home = store.directory()
    places: list[tuple[str, Path]] = []
    adapters = available_adapters(config)
    storage = (config or {}).get("storage") or {}
    declared = storage.get("adapters") or {}
    for name, adapter in adapters.items():
        root = adapter.resolve_root(home)
        if in_memory(root):
            reading.problems.append(f"location {name!r} is not a folder on this machine")
        elif root.is_dir():
            places.append((f"location {name!r}", root))
        elif name in declared or os.path.islink(root):
            reading.problems.append(f"location {name!r} is not there")
    status = intake_roots_status(config, home)
    for found in (*(item for item, _why in status.unusable), *status.unlinked):
        reading.problems.append(f"an intake folder is not there or not usable ({found.link})")
    if status.undeclared or status.nested:
        reading.problems.append("a linked folder under raw/ is not a declared intake folder")
    for extra in resolve_extra_intake_roots(home, config, include_missing=True):
        if extra.is_dir():
            places.append(("an intake folder", extra))
        elif not extra.is_relative_to(home):  # one below the store may just be empty
            reading.problems.append("an extra intake folder is not there")
    places.append(("the knowledge folder", home))
    return places


def _undo_header(data: bytes) -> tuple[tuple[str, ...], bytes] | None:
    """The path parts an undo copy was made from, and its bytes; ``None`` when damaged."""
    head, split, body = data.partition(b"\n")
    try:
        header = json.loads(head)
        ref = header["ref"]
        name = str(ref["name"] if ref else header["path"])
    except (ValueError, KeyError, TypeError):
        return None
    return (Path(name).parts, body) if split else None


def _read_places(
    store: StorageFacade, config: dict[str, Any] | None, cache_dir: Path | str | None
) -> _Reading:
    """Read every place once."""
    reading = _Reading()
    if private_names_away(store, config):
        reading.problems.append("a private store of whole pages is not there")
    private = _private_roots(store, config, reading)
    cache = os.path.realpath(local.cache_root(cache_dir))
    for root, location in private.items():
        folder = os.path.join(root, VAULT_RECORD_DIR)
        if not os.path.isdir(folder):
            continue
        for path in _files(Path(folder), reading, f"location {location!r}", set()):
            at = _record_of((VAULT_RECORD_DIR, *path.relative_to(folder).parts))
            if at is None:
                continue
            name = f"{VAULT_RECORD_DIR}/{at[0]}/{at[1]}.md"
            try:
                meta = dir_view(Path(root)).pages.meta(name)
                data = dir_view(Path(root)).pages.read(name)
                if meta is None or data is None:
                    continue
                front, _ = parse_frontmatter(data.decode("utf-8"))
                card = card_from(data.decode("utf-8"), at[0])
            except (OSError, ValueError, BackendError, local.LocalRefusal):
                reading.failed(f"location {location!r}")
                continue
            # A file that does not say it is a record is left alone.
            if front.get("record_id") == at[1] and front.get(SENSITIVITY_ROUTED_FLAG) is True:
                reading.records[location, at[0], at[1]] = _Record(meta.version, data, card)
    ids: dict[bytes, list[_At]] = {}
    for record in reading.records:
        ids.setdefault(record[2].encode("ascii"), []).append(record)

    def take(data: bytes, parts: tuple[str, ...], location: str | None) -> None:
        """Note what *data* names, being the file *parts* or a copy of it."""
        if _is_index(parts):
            return
        named = _named_in(data, ids)
        own = _record_of(parts)
        if own is None:
            reading.named |= named
            if parts and parts[-1] == _QUEUE_NAME:
                reading.questions.append(data)
            return
        for other in named:
            if other[2] == own[1]:
                continue
            owners = [r for r in ids.get(own[1].encode("ascii"), ()) if r[1] == own[0]]
            if location is None or not owners:
                reading.named.add(other)
            for owner in owners:
                reading.refs.setdefault(owner, set()).add(other)

    def read(path: Path, place: str) -> bytes | None:
        try:
            with open(path, "rb") as handle:
                return handle.read()
        except FileNotFoundError:
            return None
        except OSError:
            reading.failed(place)
            return None

    seen: set[tuple[int, int]] = set()

    def new(path: Path) -> bool:
        try:
            found = os.stat(path)
        except OSError:
            return True  # reading it says what is wrong
        if (found.st_dev, found.st_ino) in seen:
            return False
        seen.add((found.st_dev, found.st_ino))
        return True

    for place, folder_path in _declared_places(store, config, reading):
        real = os.path.realpath(folder_path)
        owner = private.get(real)
        for path in _files(folder_path, reading, place, {cache}):
            if not new(path) or (data := read(path, place)) is None:
                continue
            if owner is not None:
                reading.folders.add(real)
                if (inner := path.relative_to(folder_path).parts)[1:]:
                    reading.folders.add(os.path.join(real, inner[0]))
            if not _readable(data, path.name):
                reading.failed(place)
                continue
            take(data, path.relative_to(folder_path).parts, owner)
    for kind_name in _LOCAL_KINDS:
        kept_at, is_folder = local.kind_path(kind_name, cache_dir=cache_dir)
        where = "undo copies" if kind_name == "undo_area" else "the local cache"
        if not os.path.lexists(kept_at):
            continue
        held = _files(kept_at, reading, where, set()) if is_folder else iter([kept_at])
        for path in held:
            if (data := read(path, where)) is None:
                continue
            parts: tuple[str, ...] = (path.name,)
            if kind_name == "undo_area":
                copy = _undo_header(data)
                if copy is None:
                    reading.failed(where)
                    continue
                parts, data = copy
            if not _readable(data, parts[-1] if parts else path.name):
                reading.failed(where)
                continue
            take(data, parts, None)
    reading.problems += [
        f"{count} file(s) or folder(s) of {place} could not be read"
        for place, count in sorted(reading.unread.items())
    ]
    return reading


def _on_contact(
    store: StorageFacade, config: dict[str, Any] | None, record: _Record
) -> bool:
    """Whether the card names a contact record that still has its value, or may."""
    if record.card is None or record.card.held_in is None:
        return False
    front, _ = parse_frontmatter(record.data.decode("utf-8"))
    try:
        dest = location_destination(store, config, location=record.card.held_in.location)
        pages = dir_view(dest.root).pages
        return (
            held_value(front, read=pages.read, names=lambda: [m.key.name for m in pages.list("")])
            is not None
        )
    except (OSError, ValueError, BackendError, local.LocalRefusal):
        return True


def _sort(
    store: StorageFacade, config: dict[str, Any] | None, reading: _Reading, result: UnusedRecords
) -> list[_At]:
    """Count the records of *reading* and give those nothing keeps."""
    on_contact = {at for at, r in reading.records.items() if _on_contact(store, config, r)}
    waiting = {
        at
        for at, r in reading.records.items()
        if r.card is not None
        and any(
            status == STATE_OWNER_SAID
            or (
                status.startswith(ASKED)
                and any(status.removeprefix(ASKED).encode() in q for q in reading.questions)
            )
            for status in r.card.statuses.values()
        )
    }
    in_use = set(reading.named & reading.records.keys())
    more = in_use | on_contact | waiting
    kept: set[_At] = set()
    while more:
        kept |= more
        more = {other for at in more for other in reading.refs.get(at, ())} - kept
    result.records = len(reading.records)
    result.on_contact = len(on_contact - in_use)
    result.waiting_on_owner = len(waiting - in_use - on_contact)
    result.in_use = len(kept) - result.on_contact - result.waiting_on_owner
    return sorted(reading.records.keys() - kept)


def _state_of(
    store: StorageFacade, cache_dir: Path | str | None
) -> tuple[Any, dict[str, str], set[str]]:
    """The state file, the marks and the folders that held files. A damaged file is nothing."""
    home = os.path.realpath(store.directory())
    key = hashlib.sha256(home.encode("utf-8")).hexdigest()[:16]
    state = local.state(_STATE_KIND, key=key, cache_dir=cache_dir)
    try:
        stored = state.get()
        value = stored.value if stored is not None else {}
        marks = {str(k): str(v) for k, v in value.get("unused", {}).items()}
        folders = {str(f) for f in value.get("folders", [])}
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, local.LocalRefusal):
        log.warning("unused records: the marks cannot be read, so the wait starts again")
        return state, {}, set()
    return state, marks, folders


def _age_of(mark: str | None, now: datetime) -> timedelta | None:
    try:
        return None if mark is None else now - datetime.fromisoformat(mark)
    except (ValueError, TypeError):
        return None


def _one_reading(
    store: StorageFacade,
    config: dict[str, Any] | None,
    cache_dir: Path | str | None,
    folders: Iterable[str],
) -> tuple[_Reading, UnusedRecords, list[_At]]:
    result = UnusedRecords()
    reading = _read_places(store, config, cache_dir)
    gone = [f for f in folders if f not in reading.folders]
    if gone:
        reading.problems.append(
            f"{len(gone)} private folder(s) that held files are empty or gone"
        )
    unused = _sort(store, config, reading, result)
    result.problems = reading.problems
    return reading, result, unused


def clean_unused_records(
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    apply: bool,
    wait_days: int,
    now: datetime,
    cache_dir: Path | str | None = None,
) -> UnusedRecords:
    """Count the records nothing points to; with *apply*, mark them and remove the ripe ones.

    A record is ripe when every reading since its mark, *wait_days* or more ago, found it in no
    place. The caller holds the run lock when *apply* is set. Without *apply* nothing is
    written. When the result has ``problems``, nothing was written either.
    """
    if apply:
        try:  # a write that was not finished is finished first: its journal has page text
            store.lease(TXN_LEASE).release()
        except (BackendError, OSError):
            return UnusedRecords(problems=["an unfinished write could not be finished"])
    state, marks, folders = _state_of(store, cache_dir)
    reading, result, unused = _one_reading(store, config, cache_dir, folders)
    if result.problems:
        return result
    wait = timedelta(days=wait_days)
    ripe = [
        at
        for at in unused
        if (age := _age_of(marks.get("/".join(at)), now)) is not None and age >= wait
    ]
    result.unused, result.ready = len(unused) - len(ripe), len(ripe)
    if not apply:
        return result
    if ripe:
        # Read once more, directly before removing: a page can have moved while the
        # places were read one after the other.
        reading, again, still = _one_reading(store, config, cache_dir, folders)
        if again.problems:
            return again
        ripe = [at for at in ripe if at in still]
        unused = [at for at in unused if at in still]
    kept_marks = {"/".join(at): marks.get("/".join(at)) or now.isoformat() for at in unused}
    groups: dict[tuple[str, str], list[_At]] = {}
    for at in ripe:
        groups.setdefault(at[:2], []).append(at)
    for (location, folder), records in groups.items():
        try:
            remove_records(
                store,
                location,
                f"{VAULT_RECORD_DIR}/{folder}",
                [
                    (
                        at[2],
                        Key("pages", f"{VAULT_RECORD_DIR}/{folder}/{at[2]}.md"),
                        reading.records[at].version,
                    )
                    for at in records
                ],
                cards=any(
                    (card := reading.records[at].card) is not None and card.rule_field
                    for at in records
                ),
            )
        except (ConflictError, BackendError, OSError, PermissionError, RuntimeError) as exc:
            result.not_removed += len(records)
            log.warning("unused records: records of a location are kept (%s)", type(exc).__name__)
            continue
        result.removed += len(records)
        for at in records:
            kept_marks.pop("/".join(at), None)
    state.put(
        {"unused": kept_marks, "folders": sorted(reading.folders)},
        expect=local.ANY,
    )
    return result
