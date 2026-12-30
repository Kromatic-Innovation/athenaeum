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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import yaml

from athenaeum.config_core import StorageConfigError
from athenaeum.models import (
    has_unreadable_frontmatter,
    parse_frontmatter,
    render_frontmatter,
)

__all__ = [
    "LabelConfigError",
    "LabelRead",
    "Labels",
    "STRICTER_NOTE",
    "labels_of",
    "may_join",
    "parse_labels",
]

#: The name the cards and pointers of kept-off notes go under. No privacy rule may have it.
STRICTER_NOTE = "stricter-note"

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


#: A line a frontmatter block can have: a key, an indented line, a list item, a comment or
#: the end of a flow value.
_YAML_LINE_RE = re.compile(
    r"""^(\s+\S.*|-(\s.*)?|#.*|[\[\]{}].*|["']?[\w .\-]+["']?\s*:(\s.*)?)$"""
)


def _block_lines(lines: list[str], start: int) -> list[int]:
    """The lines from *start* that read as frontmatter, up to a fence or to prose."""
    found: list[int] = []
    for i in range(start, len(lines)):
        line = lines[i]
        if line.strip() == "---":
            break
        if line.strip() and not _YAML_LINE_RE.match(line):
            break
        found.append(i)
    return found


def _sign_lines(lines: list[str]) -> set[int]:
    """The lines of every block that reads as frontmatter: after any fence, and, where a
    fence follows it, at the start of a text that has no opening one."""
    fences = [i for i, line in enumerate(lines) if line.strip() == "---"]
    within: set[int] = set()
    for i in fences:
        within.update(_block_lines(lines, i + 1))
    head = _block_lines(lines, 0)
    first = next((lines[i] for i in head if lines[i].strip()), "")
    if first and not first.startswith("#") and head[-1] + 1 in fences:
        within.update(head)
    return within


def _json_rows(lines: list[str]) -> list[Any]:
    rows: list[Any] = []
    for line in lines:
        if line.lstrip().startswith("{"):
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append(line)
    return rows


@dataclass(frozen=True)
class Labels:
    """The configured rule. ``order`` and ``unlabelled`` are compared without case."""

    key: str
    order: tuple[str, ...]
    unlabelled: str
    store: str

    def _has_key(self, value: Any) -> bool:
        if isinstance(value, Mapping):
            return any(
                _norm(str(k)) == _norm(self.key) or self._has_key(v) for k, v in value.items()
            )
        if isinstance(value, list):
            return any(map(self._has_key, value))
        return isinstance(value, str) and re.search(self._inline(), value) is not None

    def _inline(self) -> str:
        return rf"""(?i)[{{,]\s*["']?{re.escape(self.key)}["']?\s*:"""

    def read(self, text: str) -> LabelRead:
        """The label of the page or note *text*.

        A label counts as written only when it is one top-level entry of the block the
        text opens with. Anywhere else a sign of the key makes the label unknown, unless
        it repeats that entry.
        """
        body = text.lstrip("\ufeff")
        lines = body.splitlines()
        key = re.escape(self.key)
        sign = re.compile(rf"""(?i)^\s*(?:-\s+)?(["']?)\s*{key}\s*\1\s*:(\s+(.*))?$""")
        signs: dict[int, str] = {}
        for i in sorted(_sign_lines(lines)):
            found = sign.match(lines[i])
            if found:
                signs[i] = (found.group(3) or "").strip()
            elif re.search(self._inline(), lines[i]):
                signs[i] = lines[i]
        rows = body.lstrip().startswith("{") and any(map(self._has_key, _json_rows(lines)))
        unreadable = has_unreadable_frontmatter(text)
        meta: Any = None if unreadable else parse_frontmatter(text)[0]
        entry = isinstance(meta, Mapping) and self.key in meta
        if not signs and not rows and not entry:
            return LabelRead(None if unreadable else self.unlabelled)

        values = [self._scalar(v) for v in signs.values()]
        unlisted = {v for v in values if v and _norm(v) not in self.order}
        other = LabelRead(None, unlisted.pop() if len(unlisted) == 1 else None)
        if rows or not entry or not text.startswith("---"):
            return other
        close = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
        first = [i for i in signs if 0 < i < close]
        if len(first) != 1 or not re.match(rf"{key}\s*:", lines[first[0]]):
            return other
        value = meta[self.key]
        if value is None or (isinstance(value, str) and not value.strip()):
            value = self.unlabelled
        if not isinstance(value, str):
            return other
        if any(_norm(v or self.unlabelled) != _norm(value) for v in values):
            return other
        if _norm(value) not in self.order:
            return LabelRead(None, value.strip())
        return LabelRead(_norm(value))

    @staticmethod
    def _scalar(written: str) -> str | None:
        """The text a ``key: value`` line gives, or ``None`` when it gives no one text."""
        try:
            value = yaml.safe_load(written) if written else None
        except yaml.YAMLError:
            return None
        return value.strip() if isinstance(value, str) and value.strip() else None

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
