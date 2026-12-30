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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.models import has_unreadable_frontmatter, parse_frontmatter

__all__ = [
    "LabelConfigError",
    "Labels",
    "STRICTER_NOTE",
    "is_withheld",
    "withhold",
    "labels_of",
    "may_join",
    "parse_labels",
]

#: The name the cards and pointers of kept-off notes go under. No privacy rule may have it.
STRICTER_NOTE = "stricter-note"

#: Refs of notes this process saw that are stricter than text with no label.
_WITHHELD_REFS: set[str] = set()


def withhold(ref: str) -> None:
    """Note that no log line may repeat the text of the note *ref*."""
    _WITHHELD_REFS.add(ref)


def is_withheld(ref: str) -> bool:
    return ref in _WITHHELD_REFS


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
class Labels:
    """The configured rule. ``order`` and ``unlabelled`` are compared without case."""

    key: str
    order: tuple[str, ...]
    unlabelled: str
    store: str

    def of(self, text: str) -> str | None:
        """The label of the page or note *text*; ``None`` when it cannot be told."""
        if has_unreadable_frontmatter(text):
            return None
        meta, _ = parse_frontmatter(text)
        if not isinstance(meta, Mapping):
            return None
        raw = meta.get(self.key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return self.unlabelled
        if not isinstance(raw, str):
            return None
        return _norm(raw) if _norm(raw) in self.order else None

    def of_meta(self, meta: Mapping[str, object]) -> str | None:
        """:meth:`of` for a page's parsed frontmatter."""
        value = meta.get(self.key)
        if value is None or value == "":
            return self.unlabelled
        if not isinstance(value, str) or value.strip().casefold() not in self.order:
            return None
        return value.strip().casefold()

    def joins(self, note_text: str, page_text: str) -> bool:
        """Whether the note *note_text* may join the page *page_text*."""
        return may_join(self.of(note_text), self.of(page_text), self.order)

    def accepts_unlabelled(self, page_text: str) -> bool:
        """Whether text that carries no label of its own may join the page."""
        return may_join(self.unlabelled, self.of(page_text), self.order)

    def same(self, first: str, second: str) -> bool:
        """Whether two pages have one label, so that they may be merged."""
        label = self.of(first)
        return label is not None and label == self.of(second)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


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
    return Labels(key, order, _norm(unlabelled), store)


def labels_of(config: Mapping[str, Any] | None) -> Labels | None:
    """The rule of *config*, or ``None``. Raises as :func:`parse_labels`."""
    block = (config or {}).get("privacy")
    return parse_labels(block) if isinstance(block, Mapping) else None
