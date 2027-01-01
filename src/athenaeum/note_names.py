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
import logging
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from athenaeum.storage import copies_of_removed_notes, local, note_is_private, raw_hold

__all__ = ["NOTE_ID", "WITHHELD_TEXT", "id_of", "is_note_id", "public_ref", "removed_notes"]

log = logging.getLogger(__name__)

#: Before the id, in the place of ``<source>/<file name>``.
NOTE_ID = "withheld-note:"
#: In the place of a text from such a note.
WITHHELD_TEXT = "(withheld: the note belongs, or may belong, in a private place)"
#: Letters only, so that no detector takes a part of an id for a number.
_LETTERS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_KEY_LIST = "_note_names.json"
_KEY = re.compile(r"[0-9a-f]{64}")


def _key(store: Any, *, make: bool) -> str | None:
    area, name = raw_hold.own_list(store, _KEY_LIST)
    try:
        key = area.read(name).decode("ascii")
    except FileNotFoundError:
        if not make:
            return None
        key = secrets.token_hex(32)
        area.put(name, key.encode("ascii"))
    return key if _KEY.fullmatch(key) else None


def _usable_key(store: Any, *, make: bool) -> str | None:
    try:
        return _key(store, make=make)
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("the key for the ids of private notes cannot be used (%s)", type(exc).__name__)
        return None


def _id(key: str | None, ref: str) -> str:
    if key is None:
        return f"{NOTE_ID}no-id"
    digest = hmac.new(key.encode("ascii"), ref.encode("utf-8", "surrogateescape"), hashlib.sha256)
    return NOTE_ID + digest.hexdigest()[:24].translate(_LETTERS)


def id_of(store: Any, ref: str) -> str:
    """The id for the note *ref*. Without a key, one that is the same for every note."""
    return _id(_usable_key(store, make=False), ref)


def is_note_id(ref: str) -> bool:
    return ref.startswith(NOTE_ID)


def public_ref(store: Any, ref: str, content: str = "") -> str:
    """What a record in the wiki calls the note *ref* with the text *content*."""
    if not note_is_private(store, ref, content):
        return ref
    return _id(_usable_key(store, make=True), ref)


def removed_notes(
    store: Any, wanted: Mapping[str, float], *, cache_dir: Path | str | None = None
) -> dict[str, tuple[str, str]]:
    """``{wanted: (its ref, its text)}`` of removed notes. *wanted* has the ref or the id of
    each, and when it was removed (epoch): of several undo copies the nearest one counts. A note
    without a copy is left out."""
    key = _usable_key(store, make=False)
    near: dict[str, float] = {}
    found: dict[str, tuple[str, str]] = {}
    for own, when, data in copies_of_removed_notes(store, cache_dir=cache_dir):
        for name in (own, _id(key, own)):
            if name not in wanted:
                continue
            away = abs(when - wanted[name])
            if name not in near or away < near[name]:
                near[name], found[name] = away, (own, data.decode("utf-8", "replace"))
    return found
