# SPDX-License-Identifier: Apache-2.0
"""The page types a raw note says it is of (athenaeum#3174).

A note that says it is of a type kept in a private place must be recognised however it says
so: in another spelling, in a list, twice, in rows of JSON. The screen that holds a raw note
out of commits and the placement of its page read the type here, so they cannot disagree.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

import yaml

from athenaeum.models import note_blocks, opens_frontmatter, parse_frontmatter

__all__ = ["declared_types", "fold_type", "raw_file_types", "type_needs_processing"]

_TYPE_KEYS = frozenset({"type", "entity_type"})
#: What can stand between two types in one text: a mark that no type has, or a word for and.
_BETWEEN_TYPES = re.compile(r"[^\w\s-]+|\s+(?:and|or|und|oder)\s+", re.IGNORECASE)
_TYPE_LINE = re.compile(r"^[\"']?([^\s\"':]+)[\"']?[ \t]*:[ \t]*(.*)$", re.MULTILINE)


def fold_type(value: Any) -> str:
    """A type as it is compared: compatibility forms, invisible characters, space and letter
    case do not matter. Letters of another alphabet that look alike are other letters."""
    text = unicodedata.normalize("NFKC", str(value))
    return "".join(char for char in text if not _is_invisible(char)).strip().casefold()


def _is_invisible(char: str) -> bool:
    """Whether *char* shows nothing: every format character, the joiner, the selectors of a
    variant, the fillers of Hangul and the vowel signs that are not written."""
    return (
        unicodedata.category(char) == "Cf"
        or char in "\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0"
        or "\u180b" <= char <= "\u180f"
        or "\ufe00" <= char <= "\ufe0f"
        or "\U000e0100" <= char <= "\U000e01ef"
    )


def _values(value: Any) -> Iterable[str]:
    if isinstance(value, dict):
        for key, each in value.items():
            yield from _values(key)
            yield from _values(each)
    elif isinstance(value, list | tuple | set):
        for each in value:
            yield from _values(each)
    elif value is not None:
        yield fold_type(value)
        # Several types in one value: each of them counts.
        yield from filter(None, map(fold_type, _BETWEEN_TYPES.split(str(value))))


def _types_in(meta: Any) -> set[str]:
    """Every type *meta* gives: under any spelling of ``type`` or ``entity_type``, also in
    ``metadata``."""
    found: set[str] = set()
    for key, value in meta.items() if isinstance(meta, dict) else ():
        if fold_type(key) in _TYPE_KEYS:
            found.update(_values(value))
        elif fold_type(key) == "metadata":
            found |= _types_in(value)
    return found


def declared_types(content: str) -> tuple[set[str], dict[str, Any], bool]:
    """``(the types a note says it is, its frontmatter, whether that can be read)``."""
    blocks, unread = note_blocks(content)
    found: set[str] = set()
    for block in blocks:
        found |= _types_in(block)
    if not opens_frontmatter(content):  # text, or records of JSON
        return found, {}, unread is None
    meta, _body = parse_frontmatter(content)
    # Where a block cannot be read, or gives a key twice, its lines say more.
    lines = unread if blocks and unread is not None else content
    lines = lines[lines.find("---") :]
    end = lines.find("\n---", 3)
    for key, value in _TYPE_LINE.findall(lines[3 : end if end > 0 else None]):
        if fold_type(key) in _TYPE_KEYS:  # a key given twice: YAML keeps the last one only
            try:
                found.update(_values(yaml.safe_load(value)))
            except yaml.YAMLError:
                found.update(_values(value))
    return found, meta if isinstance(meta, dict) else {}, unread is None


def raw_file_types(name: str, text: str) -> tuple[set[str], bool]:
    """``(the types the raw file *name* with *text* gives, whether all of it can be read)``.

    The one answer for the compile, the screen that holds raw files out of commits, and the
    readers of raw files. *name* is the path below the raw folder; the start of a memory
    file's name is a type it gives."""
    said, _meta, readable = declared_types(text)
    folders, _, file = name.rpartition("/")
    if "auto-memory" in folders.split("/") and "_" in file:
        said.add(fold_type(file.partition("_")[0]))
    return said, readable


def type_needs_processing(text: str, name: str, whole: frozenset[str]) -> bool:
    """Whether the raw file *name* gives no type, or one of *whole*, the types that are routed
    or discarded whole, or cannot be read."""
    said, readable = raw_file_types(name, text)
    meta, _body = parse_frontmatter(text)
    first = meta if isinstance(meta, dict) else {}
    return (
        not readable
        or not str(first.get("type") or "").strip()
        or not said.isdisjoint(whole)
    )
