# SPDX-License-Identifier: Apache-2.0
"""Whether text from a note may join a page, by the configured order of labels (athenaeum#4490).

``privacy.labels`` names a frontmatter key and an order of its values, least strict first.
A note with a stricter value than a page does not join that page. The label is operator
configuration that selects this rule; it says nothing about who may read a page, and
nothing here writes it on a page that exists.

This module only answers questions about text. :mod:`athenaeum.stricter_note` acts on the
answers.

Layering: tier 2 (policy).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from athenaeum.config_core import StorageConfigError
from athenaeum.models import (
    frontmatter_block,
    has_stacked_frontmatter,
    has_unreadable_frontmatter,
    parse_frontmatter,
    render_frontmatter,
)

__all__ = [
    "LabelConfigError",
    "LabelRead",
    "Labels",
    "STRICTER_NOTE",
    "QUESTION_PREFIX",
    "POINTER_REFUSED",
    "PAGE_NOT_WRITTEN",
    "WITHHELD",
    "QUESTIONS_HEADING",
    "NOTE_FILE_HEADING",
    "split_note_card",
    "labels_of",
    "may_join",
    "parse_labels",
]

#: The name the cards and pointers of kept-off notes go under. No privacy rule may have it.
STRICTER_NOTE = "stricter-note"
#: What the queue calls the note of a question a stricter note raised; the id of its card follows.
QUESTION_PREFIX = f"{STRICTER_NOTE}-question:"
#: The stuck-ledger reason for a note whose pointer a page refused.
POINTER_REFUSED = "PointerRefused"
#: The stuck-ledger reason for a note whose page could not be written.
PAGE_NOT_WRITTEN = "PageNotWritten"
#: What a ledger or a log says in place of a name that only a stricter note gave.
WITHHELD = "(withheld)"
#: The headings a note's card adds after the note's text.
QUESTIONS_HEADING = "Questions about this note"
NOTE_FILE_HEADING = "Note file"


def split_note_card(value: str) -> tuple[str, str]:
    """``(the note's ref, its text)`` for the card text *value*. The ref is ``""`` when the
    card does not name its note."""
    text, found, name = value.rpartition(f"\n## {NOTE_FILE_HEADING}\n\n")
    if not found:
        return "", value
    head, found, asked = text.rstrip().rpartition(f"\n## {QUESTIONS_HEADING}\n\n")
    if found and all(line.startswith("- page: ") for line in asked.splitlines()):
        text = head
    return name.strip(), text.rstrip() + "\n"

log = logging.getLogger(__name__)

_KEY = "access"
_BLOCK_KEYS = ("key", "order", "unlabelled", "private_part")
_JOIN_KEYS = ("order", "unlabelled", "private_part")


class LabelConfigError(StorageConfigError):
    """``privacy.labels`` cannot be accepted. Raised at load; nothing is written."""


def _norm(value: str) -> str:
    return value.strip().casefold()


def may_join(note_label: str | None, page_label: str | None, order: Sequence[str]) -> bool:
    """Whether a note labelled *note_label* may join a page labelled *page_label*.

    ``None``, or a value *order* does not list, is a label that is not known. A note with
    one counts as the strictest. A page with one accepts no note.
    """
    if not order or page_label not in order:
        return False
    note = order.index(note_label) if note_label in order else len(order) - 1
    return note <= order.index(page_label)


@dataclass(frozen=True)
class LabelRead:
    """What :meth:`Labels.read` found on a note or a page.

    ``label`` is a label of the order, or ``None`` when it cannot be known: an unlisted
    value, or a label that is hidden or unreadable. Such text counts as the strictest.
    ``written`` is the one unlisted value the text shows, to be copied as it is written.
    """

    label: str | None
    written: str | None = None


def _visible(text: str) -> str:
    """*text* without invisible characters, which would hide a fence or a key."""
    return "".join(c for c in text if unicodedata.category(c) != "Cf")


#: How a note of JSON records opens. Prose that opens with a bracket or a brace does not.
_RECORDS_OPEN = re.compile(r'\s*(?:\{\s*(?:"|$)|\[\s*(?:\{|$))')


def _records(text: str) -> list[Mapping[str, Any] | None]:
    """The records of a structured note: an array, one object, or an object to a line.
    Comment lines before them are passed over. ``None`` stands for a record that cannot
    be parsed. Empty when *text* is not a note of records."""
    lines = text.splitlines()
    while lines and (not lines[0].strip() or lines[0].lstrip().startswith(("#", "//"))):
        del lines[0]
    if not lines or not lines[0].lstrip().startswith(("{", "[")):
        return []
    try:
        whole = json.loads("\n".join(lines))
    except (ValueError, RecursionError):
        values: list[Any] = []
        unread = False
        for line in lines:
            record = line.strip().rstrip(",")
            if record in ("", "[", "]") or record.startswith(("#", "//")):
                continue
            try:
                values.append(json.loads(record))
            except (ValueError, RecursionError):
                unread = True
        if unread and _RECORDS_OPEN.match(lines[0]):
            values.append(None)
    else:
        values = [whole]
    found: list[Mapping[str, Any] | None] = []
    for value in values:
        found.extend(v for v in (value if isinstance(value, list) else [value])
                     if v is None or isinstance(v, Mapping))
    return found


def _is_text(block: str) -> bool:
    """Whether the frontmatter *block* is readable and is no set of fields."""
    try:
        node = yaml.compose(block, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return False
    return node is not None and not isinstance(node, yaml.MappingNode)


def _top_keys(block: str) -> list[str] | None:
    """The top-level keys of the frontmatter *block*, a key as often as it is written;
    ``None`` when the block is no mapping."""
    try:
        node = yaml.compose(block, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return None
    if node is None:
        return []
    if not isinstance(node, yaml.MappingNode):
        return None
    return [str(k.value) for k, _v in node.value if isinstance(k, yaml.ScalarNode)]


@dataclass(frozen=True)
class Labels:
    """The configured rule. ``order`` and ``unlabelled`` are compared without case."""

    key: str
    order: tuple[str, ...]
    unlabelled: str
    store: str

    def read(self, text: str) -> LabelRead:
        """The label of the page or note *text*.

        A label is what stands under the key at the top level of the frontmatter the text
        opens with, or of the records of a structured note. Anything else is text. A
        frontmatter block that cannot be read, has the key twice or is followed directly
        by a second block makes the label unknown. A block that is a sentence, a list or
        a number is the writer's text (athenaeum#4543) and carries no label, unless a
        line in it begins with the key: then nobody can tell.
        """
        shown = _visible(text)
        body = shown.lstrip(" \t\r\n")
        if not body.startswith("---"):
            found = [
                LabelRead(None) if r is None else self._of_value(r, list(r))
                for r in _records(body)
            ]
            return self._strictest(found or [LabelRead(self.unlabelled)])
        block = frontmatter_block(body)
        if block is not None and _is_text(block) and not has_stacked_frontmatter(body):
            if self._begins_a_line(block):
                return LabelRead(None)
            return LabelRead(self.unlabelled)
        # The readers take a block only at the very start: one that follows blank lines
        # is one they cannot read.
        if block is None or has_unreadable_frontmatter(shown) or has_stacked_frontmatter(body):
            return LabelRead(None)
        keys = _top_keys(block)
        if keys is None or sum(_norm(k) == _norm(self.key) for k in keys) > 1:
            return LabelRead(None)
        return self._of_value(parse_frontmatter(body)[0], keys)

    def _begins_a_line(self, block: str) -> bool:
        """Whether a line of *block* begins with the key, indented, quoted or listed."""
        start = rf"""(?mi)^[\s>"'`*\[{{-]*{re.escape(self.key)}(?!\w)"""
        return re.search(start, _visible(block)) is not None

    def _of_value(self, fields: Mapping[str, Any], keys: Sequence[str]) -> LabelRead:
        """The label of one set of *fields*, whose keys are written as *keys*."""
        nested = fields.get("metadata")
        if isinstance(nested, Mapping):
            # ``metadata.<key>`` is a label as ``metadata.type`` is a type; with both, the
            # stricter one.
            inner = {k: v for k, v in nested.items() if _norm(str(k)) == _norm(self.key)}
            if inner:
                found = [self._of_value(inner, list(inner))]
                rest = {k: v for k, v in fields.items() if k != "metadata"}
                if any(_norm(str(k)) == _norm(self.key) for k in [*keys, *rest]):
                    found.append(self._of_value(rest, keys))
                return self._strictest(found)
        # The parsed fields too: a YAML merge key brings a key that is not written here.
        near = [k for k in [*keys, *fields] if _norm(str(k)) == _norm(self.key)]
        if not near:
            return LabelRead(self.unlabelled)
        if self.key not in fields:
            return LabelRead(None)  # written in another case: no reader takes it
        value = fields[self.key]
        if value is None or (isinstance(value, str) and not value.strip()):
            return LabelRead(self.unlabelled)
        if not isinstance(value, str):
            return LabelRead(None)
        if _norm(value) not in self.order:
            return LabelRead(None, value.strip())
        return LabelRead(_norm(value))

    def _strictest(self, found: Sequence[LabelRead]) -> LabelRead:
        unknown = [read for read in found if read.label is None]
        if unknown:
            written = {read.written for read in unknown}
            return LabelRead(None, written.pop() if len(written) == 1 else None)
        return max(found, key=lambda read: self.order.index(read.label or self.order[-1]))

    def of(self, text: str) -> str | None:
        """The label of *text*; ``None`` when it cannot be known."""
        return self.read(text).label

    def joins(self, note_text: str, page_text: str) -> bool:
        """Whether the note *note_text* may join the page *page_text*."""
        return may_join(self.of(note_text), self.of(page_text), self.order)

    def accepts_unlabelled(self, page_text: str) -> bool:
        """Whether text that carries no label of its own may join the page."""
        return may_join(self.unlabelled, self.of(page_text), self.order)

    def restricts(self, found: LabelRead) -> bool:
        """Whether text with the label *found* is stricter than text with none."""
        return not may_join(found.label, self.unlabelled, self.order)

    def same(self, first: str, second: str) -> bool:
        """Whether two pages have one label, so that they may be merged."""
        label = self.of(first)
        return label is not None and label == self.of(second)

    def no_looser(self, rendered: str, source: LabelRead) -> str:
        """*rendered*, a new page made from text with the label *source*, with a label no
        looser than that. A label of *rendered* that the order does not list stays, unless
        the source has one of its own, which is then copied as it is written."""
        page = self.read(rendered).label
        if page is None:
            return rendered
        if source.written is None and may_join(source.label, page, self.order):
            return rendered
        meta, body = parse_frontmatter(rendered)
        meta = dict(meta)
        meta[self.key] = source.written or source.label or self.order[-1]
        return render_frontmatter(meta) + "\n" + body


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


#: Levels athenaeum itself writes on notes and pages, under ``access``.
_OWN_LEVELS = ("internal", "confidential", "personal")
_warned: set[tuple[str, ...]] = set()


def _warn_of_missing_levels(labels: Labels) -> None:
    """Say once when the order leaves out a level athenaeum itself uses: a page with it
    takes no note."""
    missing = [level for level in _OWN_LEVELS if level not in labels.order]
    if labels.key != _KEY or not missing or labels.order in _warned:
        return
    _warned.add(labels.order)
    log.warning(
        "privacy.labels.order lacks %s, which athenaeum itself writes: a page labelled so "
        "takes no note, and a note labelled so counts as the strictest",
        ", ".join(missing),
    )


def held_back(config: Mapping[str, Any] | None, text: str) -> bool:
    """Whether the raw note *text* is stricter than text with no label, so that it is never
    committed where it lies. Rules that cannot be read hold every note."""
    try:
        labels = labels_of(config)
    except StorageConfigError:
        return True
    return labels is not None and labels.restricts(labels.read(text))


_UNSTATED = "\x00unstated"


def unordered_rule(config: Mapping[str, Any] | None) -> Labels:
    """The rule to read a written label by where no order is configured: the levels
    athenaeum itself writes. Only for keeping a label that is already there."""
    block = (config or {}).get("privacy")
    return _by_written_key(block if isinstance(block, Mapping) else {})


def _by_written_key(block: Mapping[str, Any]) -> Labels:
    """:func:`unordered_rule` for the ``privacy`` *block*, whose ``labels.key`` counts
    here also without an order."""
    raw = block.get("labels")
    key = _text(raw.get("key")) if isinstance(raw, Mapping) else None
    # The level under all others stands for "states nothing", so that a stated ``open``
    # is told apart from no label and is kept too.
    order = (_UNSTATED, "open", *_OWN_LEVELS)
    return Labels(key or _KEY, order, _UNSTATED, "")


def names_label(text: str, key: str) -> bool:
    """Whether *text* writes *key* as a frontmatter line or a record's field."""
    name = re.escape(key)
    written = rf"""(?mi)^\s*["']?{name}["']?\s*:|[{{,]\s*"{name}"\s*:"""
    return re.search(written, _visible(text)) is not None


def labelled(config: Mapping[str, Any] | None) -> bool:
    """Whether a label rule is configured; an unreadable one reads as configured."""
    try:
        return labels_of(config) is not None
    except StorageConfigError:
        return True


def parse_labels(block: Mapping[str, Any]) -> Labels | None:
    """The rule of the ``privacy`` *block*; ``None`` when it asks for none.

    Raises:
        LabelConfigError: the block is malformed or incomplete.
    """
    raw = block.get("labels")
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise LabelConfigError(f"privacy.labels must be a mapping, got {type(raw).__name__}.")
    unknown = sorted(str(k) for k in raw if k not in _BLOCK_KEYS)
    if unknown:
        raise LabelConfigError(
            f"privacy.labels has unknown key(s) {unknown}. It takes key, order, unlabelled "
            "and private_part."
        )
    key = _KEY if "key" not in raw else _text(raw["key"])
    if key is None:
        raise LabelConfigError("privacy.labels.key must name a frontmatter key.")
    if not any(name in raw for name in _JOIN_KEYS):
        return None
    missing = [name for name in _JOIN_KEYS if raw.get(name) in (None, "", [], {})]
    if missing:
        raise LabelConfigError(
            "privacy.labels needs order, unlabelled and private_part. Missing: "
            f"{', '.join(missing)}."
        )
    listed = raw["order"]
    if not isinstance(listed, list) or not all(_text(v) for v in listed):
        raise LabelConfigError(
            "privacy.labels.order must be a list of labels, least strict first. Quote a word "
            "that YAML reads as true or false."
        )
    order = tuple(_norm(v) for v in listed)
    if len(set(order)) != len(order):
        raise LabelConfigError("privacy.labels.order lists a label twice.")
    unlabelled = _text(raw["unlabelled"])
    if unlabelled is None or _norm(unlabelled) not in order:
        raise LabelConfigError("privacy.labels.unlabelled must be one of the order.")
    part = raw["private_part"]
    store = _text(part.get("store")) if isinstance(part, Mapping) else None
    if store is None or set(part) != {"store"}:
        raise LabelConfigError(
            "privacy.labels.private_part must be {store: <location>}: the private location "
            "that keeps a note's private part."
        )
    labels = Labels(key, order, _norm(unlabelled), store)
    _warn_of_missing_levels(labels)
    return labels


def labels_of(config: Mapping[str, Any] | None) -> Labels | None:
    """The rule of *config*, or ``None``. Raises as :func:`parse_labels`."""
    block = (config or {}).get("privacy")
    return parse_labels(block) if isinstance(block, Mapping) else None
