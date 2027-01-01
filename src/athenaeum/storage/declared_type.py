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

__all__ = [
    "AUTO_MEMORY_FILE_RE",
    "AUTO_MEMORY_SKIP_NAMES",
    "RAW_FILE_RE",
    "auto_memory_type_from_frontmatter",
    "declared_types",
    "fold_type",
    "memory_kind",
    "raw_file_types",
    "type_needs_processing",
]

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


#: A line of a block that starts a field: a plain key, at the start of the line.
_FIELD_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?: +(.*))?")
#: A type that is one plain word: no quote, mark, comment, anchor, tag or second word.
_PLAIN_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
#: Words YAML reads as something else than a text.
_NO_TEXT = frozenset({"null", "true", "false", "yes", "no", "on", "off", "y", "n"})
#: What opens a value that may go on below its line, and how such a value ends.
_CLOSED_BY = {'"': '"', "'": "'", "[": "]", "{": "}"}
#: ``type`` as the end of a key, wherever it stands. Space can stand between it and the quote
#: that closes the key, and a comment can part it from its colon.
_ANY_TYPE_KEY = re.compile(r"type\s*[\"']?(?:\s|#[^\n]*\n)*:")
#: An anchor or an alias: with one, a key can be written without its letters.
_ANCHOR_OR_ALIAS = re.compile(r"(?:^|[\s\[{,:?-])[&*][^\s,\[\]{}]")
#: What YAML takes for the end of a line beside ``\n``.
_OTHER_LINE_ENDS = re.compile("[\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


def _gives_one_plain_type(unread: str) -> bool:
    """Whether the block *unread*, which YAML cannot read, still leaves no doubt about its
    type (athenaeum#4576): an unquoted ``description:`` with ``: `` in it, say, above
    ``type: concept``.

    Only for a closed block of plain lines that says ``type:`` once in all, at the start of a
    line, with one plain word. Anything that could say another type, or hide where a value
    ends, leaves the block unread, and so private.
    """
    lines = [line.removesuffix("\r") for line in unread.lstrip().split("\n")]
    ends = [n for n, line in enumerate(lines) if n and line.startswith("---")]
    if lines[0] != "---" or not ends or lines[ends[0]] != "---":
        return False
    inner = lines[1 : ends[0]]
    if _OTHER_LINE_ENDS.search("\n".join(inner)):
        return False
    folded = "".join(
        char for char in unicodedata.normalize("NFKC", "\n".join(inner)) if not _is_invisible(char)
    ).casefold()
    # In any place and spelling, `entity_type` and a type inside another field included.
    # A backslash can spell a key in a way this does not see.
    if "\\" in folded or _ANCHOR_OR_ALIAS.search(folded) is not None:
        return False
    if len(_ANY_TYPE_KEY.findall(folded)) != 1:
        return False
    found = False
    after_type = False
    for line in inner:
        if not line.strip() or line.startswith("#"):
            continue
        if line[0] in " \t":
            if after_type:
                return False  # the value goes on
            continue
        field = _FIELD_LINE.fullmatch(line)
        if field is None:
            return False
        name, value = field[1], (field[2] or "").rstrip(" ")
        if value[:1] == "!":
            return False  # a tag, before a value that may go on
        closed_by = _CLOSED_BY.get(value[:1])
        if closed_by is not None and (len(value) < 2 or not value.endswith(closed_by)):
            return False
        after_type = name == "type"
        if after_type:
            found = _PLAIN_TYPE.fullmatch(value) is not None and value.casefold() not in _NO_TEXT
    if not found:
        return False
    # Another block below it may say more, or cannot be read either. It can have the end of
    # this one as its start.
    below = "\n".join(lines[ends[0] + 1 :])
    return all(note_blocks(text) == ([], None) for text in (below, f"---\n{below}"))


def declared_types(content: str) -> tuple[set[str], dict[str, Any], bool]:
    """``(the types a note says it is, its frontmatter, whether these are all its types)``.

    The last is so when every block can be read, and for one that cannot but gives its type
    beyond doubt (:func:`_gives_one_plain_type`)."""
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
    sure = unread is None or _gives_one_plain_type(unread)
    return found, meta if isinstance(meta, dict) else {}, sure


def raw_file_types(name: str, text: str) -> tuple[set[str], bool]:
    """``(the types the raw file *name* with *text* gives, whether it gives no other)``.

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


#: File names auto-memory discovery never reads.
AUTO_MEMORY_SKIP_NAMES: frozenset[str] = frozenset({"MEMORY.md"})

# Raw file naming: {timestamp}-{uuid8}.md or (issue athenaeum#797) {timestamp}-{uuid8}.jsonl
# -- the same filename convention a correction batch uses
# (docs/design/field-corrections.md §3.1), widened here so a batch's timestamp/uuid
# still parse like any other raw-intake file. The extension is NOT what
# decides whether a .jsonl is claimed by the correction phase -- shape
# (parse_batch_envelope on the first line) decides that, in the caller below.
RAW_FILE_RE = re.compile(r"^(\d{8}T\d{6}Z?)-([0-9a-f]{8})\.(?:md|jsonl)$", re.IGNORECASE)

# Auto-memory file naming: <prefix>_<slug>.md where prefix is one of
# feedback|project|reference|user|Recall. Slug is underscore-separated
# lowercase, but the regex only constrains the prefix — typo bodies
# (e.g. project_foo_bar.md) must still match so C2 clustering
# can dedupe them downstream. The ``Recall`` prefix is capitalized in
# production (see raw/auto-memory/.../Recall_architecture.md); lowercase
# ``recall_`` is also accepted defensively.
AUTO_MEMORY_FILE_RE = re.compile(
    r"^(feedback|project|reference|user|Recall|recall)_(.+)\.md$"
)

#: Auto-memory types accepted from a file's OWN FRONTMATTER when its filename
#: misses :data:`AUTO_MEMORY_FILE_RE`. Same closed vocabulary as that regex's
#: prefix group -- the frontmatter fallback widens WHERE the type may be
#: declared, never WHICH types are legal.
#:
#: Claude Code's memory writer names files ``<kebab-slug>.md`` and records the
#: type as ``metadata.type`` in frontmatter rather than as a filename prefix.
#: Measured on the live store 2026-08-25: 2 of 188 files carried a conforming
#: filename, so 186 real memories were silently invisible to every discovery
#: path -- the exact failure athenaeum#836's audit exists to surface, and the
#: count grew every session.
_AUTO_MEMORY_FRONTMATTER_TYPES: frozenset[str] = frozenset(
    {"feedback", "project", "reference", "user", "recall"}
)


def auto_memory_type_from_frontmatter(meta: dict[str, Any] | None) -> str | None:
    """Return the auto-memory type declared in *meta*, or ``None``.

    Reads ``metadata.type`` (the shape Claude Code's memory writer emits),
    falling back to a top-level ``memory_type``. Returns ``None`` for any
    value outside :data:`_AUTO_MEMORY_FRONTMATTER_TYPES`, so an arbitrary
    ``type:`` (``person``, ``company``, ...) never turns an entity-schema
    page into auto-memory intake.

    Shared by :func:`athenaeum.intake.discover_auto_memory_files` and
    :mod:`athenaeum.intake_audit` so discovery and the audit that backstops
    it cannot drift apart on what counts as claimed.
    """
    if not isinstance(meta, dict):
        return None
    block = meta.get("metadata")
    if isinstance(block, dict):
        declared = block.get("type")
    elif isinstance(block, str):
        # Observed in the live store: a handful of files collapse the block to
        # a scalar (`metadata: feedback`) instead of `metadata: {type: ...}`.
        declared = block
    else:
        declared = None
    if declared is None:
        declared = meta.get("memory_type")
    if not isinstance(declared, str):
        return None
    value = declared.strip().lower()
    return value if value in _AUTO_MEMORY_FRONTMATTER_TYPES else None


def memory_kind(name: str, meta: dict[str, Any] | None) -> str | None:
    """The kind of the memory file *name* in a scope folder; ``None`` for a file that is
    none, such as an entity note parked there."""
    if name in AUTO_MEMORY_SKIP_NAMES:
        return None
    named = AUTO_MEMORY_FILE_RE.match(name)
    if named is not None:
        return named.group(1).lower()
    # The filename misses the convention -- fall back to the type the file declares about
    # ITSELF. A file that declares no recognised type is still skipped, so this widens the
    # claim predicate without loosening it.
    return None if RAW_FILE_RE.match(name) else auto_memory_type_from_frontmatter(meta)
