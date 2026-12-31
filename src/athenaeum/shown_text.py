# SPDX-License-Identifier: Apache-2.0
"""What a text is to a remote caller: the ids of the engine are left out.

Queue items, pages and the search index use the same function, so what such a caller reads
is what a search for them looks at.

Layering: tier 4 (records).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from athenaeum import storage

__all__ = ["ID_WITHHELD", "searched_marks", "searched_text", "text_view", "uncompiled_view"]

#: What stands for an id in a text.
ID_WITHHELD = "[id withheld]"
#: And in what a search looks at: a word nobody searches for.
_NO_WORD = "zqxidqxz"

#: What no text shows a remote caller: each hexadecimal word of 12 characters or more,
#: whatever it is, and a shorter one where the engine writes an id. The result depends on
#: the text alone, never on what the store holds. The uid of a page has 16 characters (older
#: ones 8), so a word of 16 stays where it is written as one: in a link, a file name, a pair
#: of pages or after ``uid``. No other id is.
_UID_WRITTEN = (
    r"(?:(?<=\[\[)|(?<=\+)|(?<=\bmoved from )|(?<=\buid: )|(?<=\buid=)"
    r"|(?<=\buid: [\"'])|(?<=\buid[\"']: [\"'])"
    r"|(?<!-)(?=[0-9a-f]{16}(?:-(?![0-9a-f]{8}\b)\w|\+|\.md\b)))"
    r"[0-9a-f]{16}(?![0-9A-Za-z])"
)
_NO_TEXT = re.compile(
    # A pointer to a withheld value holds a random number, and resolves only as a whole.
    rf"(?P<pointer>{storage.pointer_pattern().pattern})"
    rf"|(?<![0-9A-Za-z])(?!{_UID_WRITTEN})[0-9a-f]{{12,}}(?![0-9A-Za-z])"
    r"|(?:(?<=\bquestion-answers/\d{8}T\d{6}Z-)|(?<=\bCorrection ID: )|(?<=\bSuspect id: )"
    r"|(?<=\battribution-suspect:)|(?<=\bcoordinate-batch:)|(?<=\(proposal ))"
    r"[0-9a-f]{6,11}(?![0-9A-Za-z])",
    re.IGNORECASE,
)

_no_pointers = storage.pointer_view(lambda _rule: False)

#: Fields of a page whose whole value, or each value of a list, can be the uid of a page.
_PAGE_FIELDS = frozenset({"parent", "superseded_by", "supersedes", "refines", "folded_into"})
_UID = re.compile(r"[0-9a-f]{16}")
#: The smallest number with 12 digits.
_LONG_NUMBER = 10**11


def text_view(node: Any) -> Any:
    """What a text, or the lists and mappings that hold texts, is to a remote caller: one
    fixed marker stands for each word that can be an id."""
    if isinstance(node, str):
        return _NO_TEXT.sub(lambda found: found["pointer"] or ID_WITHHELD, node)
    if isinstance(node, (list, tuple)):
        return [text_view(part) for part in node]
    if isinstance(node, dict):
        out: dict[Any, Any] = {}
        for name, value in node.items():
            shown = first = text_view(name)
            count = 1
            while shown in out:  # two names can get one marker
                count += 1
                shown = f"{first} ({count})"
            out[shown] = _field_view(name, value)
        return out
    if isinstance(node, int) and abs(node) >= _LONG_NUMBER:  # an id of digits only
        return ID_WITHHELD
    return node


def _field_view(name: Any, value: Any) -> Any:
    if name == "uid":
        return value
    if name in _PAGE_FIELDS:
        if isinstance(value, str) and _UID.fullmatch(value):
            return value
        if isinstance(value, list):
            return [_field_view(name, part) for part in value]
    return text_view(value)


def uncompiled_view(
    shown_as: Callable[[Any], Any], config: dict[str, Any] | None
) -> Callable[[Any], Any]:
    """*shown_as* for a note that waits for the compile: nobody has decided about the values
    in it yet, so one fixed marker stands for each that a privacy rule flags."""

    def without(node: Any) -> Any:
        if isinstance(node, str):
            return storage.without_values(node, config)
        if isinstance(node, (list, tuple)):
            return [without(part) for part in node]
        if isinstance(node, dict):
            return {
                without(name): without(value) for name, value in node.items()
            }
        if isinstance(node, int) and not isinstance(node, bool) and abs(node) >= 10**6:
            changed = storage.without_values(str(node), config)
            return node if changed == str(node) else changed
        return node

    return lambda node: shown_as(without(node))


def searched_text(text: str) -> str:
    """*text* as a search for a remote caller looks at it: as :func:`text_view` shows it,
    with one word for each id, so that a page keeps its number of words, and the marker
    such a caller sees for each pointer to a withheld value."""

    without = _no_pointers(text)
    return _NO_TEXT.sub(lambda found: found["pointer"] or _NO_WORD, without)


def searched_marks(node: Any) -> Any:
    """*node*, a :func:`text_view`, with the word a search has for each marker in it."""
    if isinstance(node, str):
        return node.replace(ID_WITHHELD, _NO_WORD)
    if isinstance(node, list):
        return [searched_marks(part) for part in node]
    if isinstance(node, dict):
        return {searched_marks(name): searched_marks(value) for name, value in node.items()}
    return node
