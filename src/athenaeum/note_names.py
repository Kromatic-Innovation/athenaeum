# SPDX-License-Identifier: Apache-2.0
"""What a record in the wiki calls a raw note.

The name of a note's file can say what the note is about. Records such as the drop ledger are
files of the wiki, so a note that belongs in a private place, or may
(:func:`athenaeum.storage.note_is_private`), has an id there. It is made with a key that is kept
in the cache of this machine, beside the undo copies of removed notes: the same note has the same
id in every record, and with the copies the owner can find the note again.

Layering: tier 4, records.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
from collections.abc import Collection, Iterable, Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from athenaeum.storage import copies_of_removed_notes, local, note_is_private, raw_hold

__all__ = [
    "NO_ID",
    "NOTE_ID",
    "WITHHELD_TEXT",
    "epoch",
    "id_of",
    "is_note_id",
    "keep_note",
    "keep_rows",
    "new_id",
    "public_ref",
    "refs_of",
    "removed_notes",
]

log = logging.getLogger(__name__)

#: Before the id, in the place of ``<source>/<file name>``.
NOTE_ID = "withheld-note:"
#: The id of every note while the key cannot be read or written.
NO_ID = f"{NOTE_ID}no-id"
#: In the place of a text from such a note.
WITHHELD_TEXT = "(withheld: the note belongs, or may belong, in a private place)"
#: Letters only, so that no detector takes a part of an id for a number.
_LETTERS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_KEY_LIST = "_note_names.json"
_ROWS_LIST = "_note_rows.json"
_KEY = re.compile(r"[0-9a-f]{64}")


def _key(store: Any, *, make: bool) -> str | None:
    area, name = raw_hold.own_list(store, _KEY_LIST)
    try:
        key = area.read(name).decode("ascii", "replace")
    except FileNotFoundError:
        key = ""
    if _KEY.fullmatch(key):
        return key
    if key:
        log.warning(
            "the key for the ids of private notes is damaged: the records of earlier notes "
            "cannot be matched with them on this machine any more%s",
            ". A new one was made" if make else "",
        )
    if not make:
        return None
    key = secrets.token_hex(32)
    area.put(name, key.encode("ascii"))
    return key


def _usable_key(store: Any, *, make: bool) -> str | None:
    try:
        return _key(store, make=make)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("the key for the ids of private notes cannot be used (%s)", type(exc).__name__)
        return None


def _id(key: str | None, ref: str) -> str:
    if key is None:
        return NO_ID
    digest = hmac.new(key.encode("ascii"), ref.encode("utf-8", "surrogateescape"), hashlib.sha256)
    return NOTE_ID + digest.hexdigest()[:24].translate(_LETTERS)


def epoch(ts: str) -> float:
    """The time *ts* of a row as seconds; 0 when it cannot be read."""
    try:
        when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return 0.0
    return when.replace(tzinfo=timezone.utc).timestamp()


def id_of(store: Any, ref: str) -> str:
    """The id for the note *ref*. Without a key, one that is the same for every note."""
    return _id(_usable_key(store, make=False), ref)


def is_note_id(ref: str) -> bool:
    return ref.startswith(NOTE_ID)


def public_ref(store: Any, ref: str, content: str = "") -> str:
    """What a record in the wiki calls the note *ref* with the text *content*."""
    if is_note_id(ref) or not note_is_private(store, ref, content):
        return ref
    return new_id(store, ref)


def new_id(store: Any, ref: str) -> str:
    """The id for the note *ref*, which is known to be private. Makes the key when there is none."""
    return _id(_usable_key(store, make=True), ref)


def refs_of(store: Any, wanted: Collection[str], refs: Iterable[str]) -> dict[str, str]:
    """``{id: ref}`` for each id of *wanted* that one of *refs* has on this machine."""
    key = _usable_key(store, make=False) if wanted else None
    if key is None:
        return {}
    return {name: ref for ref in refs if (name := _id(key, ref)) in wanted}


def keep_rows(store: Any, rows: Iterable[tuple[str, str, str]]) -> None:
    """Put ``(ref, time, text)`` of older rows about private notes in the cache of this machine,
    where :func:`removed_notes` finds them. The wiki gets their ids only."""
    area, name = raw_hold.own_list(store, _ROWS_LIST)
    kept = _kept_rows(store)
    new = [list(row) for row in rows if list(row) not in kept]
    if new:
        area.put(name, json.dumps(kept + new).encode("utf-8"))


def keep_note(store: Any, ref: str, text: str) -> None:
    """The same for the whole *text* of the note *ref*, which the newest of its rows is about."""
    times = [when for own, when, _text in _kept_rows(store) if own == ref]
    keep_rows(store, [(ref, max(times, default=""), text)])


def _kept_rows(store: Any) -> list[list[str]]:
    area, name = raw_hold.own_list(store, _ROWS_LIST)
    try:
        rows = json.loads(area.read(name))
    except FileNotFoundError:
        return []
    return [row for row in rows if isinstance(row, list) and len(row) == 3]


def _rows_as_copies(store: Any) -> Iterator[tuple[str, float, bytes]]:
    try:
        # Of two texts for one row the longer one is first, and so the one that is taken.
        for ref, when, text in sorted(_kept_rows(store), key=lambda row: -len(row[2])):
            yield ref, epoch(when), text.encode("utf-8")
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("older rows about private notes cannot be read (%s)", type(exc).__name__)


def removed_notes(
    store: Any, wanted: Mapping[str, float], *, cache_dir: Path | str | None = None
) -> dict[str, tuple[str, str]]:
    """``{wanted: (its ref, its text)}`` of removed notes. *wanted* has the ref or the id of
    each, and when it was removed (epoch): of several undo copies the nearest one counts. A note
    without a copy is left out, unless an older row had the start of its text
    (:func:`keep_rows`)."""
    key = _usable_key(store, make=False)
    copies = _nearest(copies_of_removed_notes(store, cache_dir=cache_dir), wanted, key)
    return {**_nearest(_rows_as_copies(store), wanted, key), **copies}


def _nearest(
    copies: Iterable[tuple[str, float, bytes]], wanted: Mapping[str, float], key: str | None
) -> dict[str, tuple[str, str]]:
    near: dict[str, float] = {}
    found: dict[str, tuple[str, str]] = {}
    for own, when, data in copies:
        for name in (own, *(() if key is None else (_id(key, own),))):
            if name not in wanted:
                continue
            away = abs(when - wanted[name])
            if name not in near or away < near[name]:
                near[name], found[name] = away, (own, data.decode("utf-8", "replace"))
    return found
