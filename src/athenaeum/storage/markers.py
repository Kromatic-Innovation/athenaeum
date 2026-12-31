# SPDX-License-Identifier: Apache-2.0
"""The one definition of every routed-value format (athenaeum#3523).

The pointer that stands in for a routed value, the marker that replaces a
discarded one, the vault record a routed value is stored in, the record id
both are keyed by, and the error a routing failure raises. Every writer and
reader imports them from here:
:mod:`athenaeum.storage.screen` (the store's write seam),
:mod:`athenaeum.storage.value_routing` (intake and the compile read) and
:mod:`athenaeum.sensitivity_routing` (the classifier, which reads pointers).

A leaf: it imports only :mod:`athenaeum.models`, so any module may import it
without joining an import cycle.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from athenaeum.models import render_frontmatter

__all__ = [
    "SensitivityRoutingError",
    "class_routing_action",
    "POINTER_PREFIX",
    "POINTER_RE",
    "RECORD_ID_NAMESPACE",
    "SENSITIVITY_ROUTED_FLAG",
    "discard_marker",
    "field_class_name",
    "field_record_id_for",
    "field_text",
    "missing_rule_message",
    "placeholder_spans",
    "pointer_pattern",
    "pointer_text",
    "pointer_view",
    "pointers_in",
    "record_id_for",
    "render_vault_record",
    "value_mark_pattern",
    "withheld_marker",
]


class SensitivityRoutingError(Exception):
    """Raised when a detected sensitive value cannot be safely routed (athenaeum#1023).

    Fail closed by contract (:mod:`athenaeum.storage.value_routing`). The message never
    includes a matched value or raw content; callers log it verbatim.
    """


def class_routing_action(sensitivity_class: str, routing_cfg: dict[str, Any]) -> str:
    """One class's resolved routing action: ``"route"`` (default) or ``"off"``."""
    per_class = routing_cfg.get("classes", {})
    block = per_class.get(sensitivity_class, {})
    return block.get("action", "route")


#: Marker key on a vault record: excluded by the flag, not only by its location.
SENSITIVITY_ROUTED_FLAG = "sensitivity_routed"

#: The pointer's leading token (see :func:`pointer_text`).
POINTER_PREFIX = "sensitive"

#: Fixed namespace of the deterministic ``uuid5`` record ids. A constant, never
#: regenerated: changing it would mint a new id for every routed value.
RECORD_ID_NAMESPACE = uuid.UUID("6f2b8b53-7c2e-4f1a-9b0e-6a2d6a9b6d1a")

#: Matches a pointer of either wording (see :func:`pointer_text`): the class and
#: record id are captured; everything after the id up to ``]`` is prose. It holds no ``[``,
#: so text that only starts like a pointer does not swallow a real one inside it.
POINTER_RE = re.compile(rf"\[{POINTER_PREFIX}:([A-Za-z0-9_-]+):([0-9a-f]{{32}}) [^\[\]]*\]")


#: What stands for a private value in a text, in any letter case (some texts are folded):
#: with an id for a pointer, without one for a value that has none.
_VALUE_MARK_RE = re.compile(
    rf"\[{POINTER_PREFIX}:([\w-]+)(?::([0-9a-f]{{32}}))?[^\[\]]*\]", re.IGNORECASE
)


def value_mark_pattern() -> re.Pattern[str]:
    """:data:`_VALUE_MARK_RE`: a pointer, or the marker for a value that has none."""
    return _VALUE_MARK_RE


def pointer_pattern() -> re.Pattern[str]:
    """:data:`POINTER_RE`, for a caller outside the storage package (which imports names,
    not constants, from :mod:`athenaeum.storage`)."""
    return POINTER_RE


#: A pointer in a text that is served, whole or cut short with an ellipsis. A line break may
#: stand after the id, and a quotation mark ends it: the text can be JSON.
_SERVED_POINTER_RE = re.compile(
    rf"\[{POINTER_PREFIX}:([A-Za-z0-9_-]+):"
    r"(?:[0-9a-f]{32}\s[^\[\]\"…]*\]|[0-9a-f]+(?:\s[^\[\]\"…]*)?…|[0-9a-f]+)"
)


def pointers_in(text: str) -> set[tuple[str, str]]:
    """``(name, record id)`` of every pointer in *text*, also of one that is cut short or
    folded over two lines."""
    return {
        (found[1], found[0].split(":", 2)[2][:32]) for found in _SERVED_POINTER_RE.finditer(text)
    }


def pointer_view(shown: Callable[[str], bool]) -> Callable[[Any], Any]:
    """What a reader is served for a text, or for the lists and mappings that hold texts.

    One value has one pointer wherever it stands, so two equal pointers say that two
    withheld values are equal, also to a reader who may not read either (athenaeum#4510).
    Each pointer whose rule or class *shown* answers false for becomes
    :func:`withheld_marker`, the same for every value. A cut, a comparison, a count or a
    hash is made after this, not before.
    """

    def text_shown(text: str) -> str:
        return _SERVED_POINTER_RE.sub(
            lambda found: found[0] if shown(found[1]) else withheld_marker(found[1]), text
        )

    def view(node: Any) -> Any:
        if isinstance(node, str):
            return text_shown(node)
        if isinstance(node, (list, tuple)):
            return [view(item) for item in node]
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for name, value in node.items():
                key = first = view(name)
                while key in out:  # two names can get one marker
                    key = f"{key} {first}"
                out[key] = view(value)
            return out
        return node

    return view


def record_id_for(raw_ref: str, sensitivity_class: str, start: int, end: int) -> str:
    """Deterministic record id, derived from metadata only, never the value."""
    return uuid.uuid5(RECORD_ID_NAMESPACE, f"{raw_ref}|{sensitivity_class}|{start}|{end}").hex


def field_record_id_for(raw_ref: str, sensitivity_class: str, key: str) -> str:
    """Deterministic record id of routed frontmatter field *key*, from metadata only."""
    base = record_id_for(raw_ref, sensitivity_class, 0, 0)
    return uuid.uuid5(RECORD_ID_NAMESPACE, f"{base}|field|{key}").hex


def missing_rule_message(sensitivity_class: str) -> str:
    """The refusal for a class value routing would route but no rule places (athenaeum#3168)."""
    return (
        f"sensitivity class {sensitivity_class!r} has value routing switched on "
        "(sensitivity.routing.enabled) and no storage.routes rule. Write one: "
        f"`- sensitivity_class: {sensitivity_class}` with `to: [<location>]` to keep the "
        "value in a location outside the corpus, or `to: []` to discard it; or set "
        f"sensitivity.routing.classes.{sensitivity_class}.action to `off`"
    )


def pointer_text(sensitivity_class: str, record_id: str) -> str:
    """The resolvable, non-leaking pointer substituted for a routed value.

    Names the read a tool caller can make: ``read_entity`` with
    ``include_sensitive=true`` (athenaeum#3163). Pointers minted before that change
    named the record reader instead; both shapes match :data:`POINTER_RE`.
    """
    return (
        f"[{POINTER_PREFIX}:{sensitivity_class}:{record_id} — value withheld; "
        "read this page with include_sensitive=true to resolve]"
    )


def _older_pointer_text(sensitivity_class: str, record_id: str) -> str:
    """The wording of :func:`pointer_text` before athenaeum#3163. Pages still hold it."""
    return (
        f"[{POINTER_PREFIX}:{sensitivity_class}:{record_id} — value withheld; "
        "resolve via athenaeum.sensitivity_routing.resolve_sensitive_record()]"
    )


def placeholder_spans(text: str) -> list[tuple[int, int, str]]:
    """Where *text* has a pointer or a discard marker exactly as this module writes them.

    ``(start, end, name)`` for each, *name* being the class or rule it names. The name is
    the one part somebody could have put a value in: the caller checks that it knows it.
    :data:`POINTER_RE` alone allows any prose after the record id.
    """
    pointers = [
        (*m.span(), m.group(1))
        for m in POINTER_RE.finditer(text)
        if m.group(0) in (pointer_text(*m.groups()), _older_pointer_text(*m.groups()))
    ]
    markers = [
        (*m.span(), m.group(1))
        for m in _DISCARD_MARKER_RE.finditer(text)
        if m.group(0) == discard_marker(m.group(1))
    ]
    return sorted([*pointers, *markers])


_DISCARD_MARKER_RE = re.compile(rf"\[{POINTER_PREFIX}:([A-Za-z0-9_-]+) [^\[\]]*\]")


def discard_marker(sensitivity_class: str) -> str:
    """The fixed text that replaces a discarded value: the class, and that it was not stored.

    Carries nothing derived from the value, the source or the span.
    """
    return f"[{POINTER_PREFIX}:{sensitivity_class} — value not stored (discarded)]"


def withheld_marker(sensitivity_class: str) -> str:
    """What a reader is shown in place of a value that has no pointer. Never stored on a page."""
    return f"[{POINTER_PREFIX}:{sensitivity_class} — value withheld]"


def render_vault_record(
    *, record_id: str, sensitivity_class: str, source_ref: str, value: str
) -> str:
    """The vault record of one routed value."""
    meta: dict[str, Any] = {
        "record_id": record_id,
        "sensitivity_class": sensitivity_class,
        SENSITIVITY_ROUTED_FLAG: True,
        "source_ref": source_ref,
        "created": date.today().isoformat(),
    }
    body = (
        f"Sensitive value routed off raw intake {source_ref!r} to the secret "
        "vault (issue athenaeum#1023). This record is outside the corpus: "
        "not embedded, recalled, or merge-eligible.\n\n"
        f"{value}\n"
    )
    return render_frontmatter(meta) + "\n" + body


def field_class_name(page_type: str) -> str:
    """The class a routed frontmatter field of *page_type* is stored under."""
    return f"field_{re.sub(r'[^A-Za-z0-9_-]', '_', page_type)}"


def field_text(value: Any) -> str:
    """A routed field's value as the text stored in its record."""
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
