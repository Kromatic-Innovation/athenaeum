# SPDX-License-Identifier: Apache-2.0
"""The sensitivity classifier: finds private values, decides nothing about them (athenaeum#3523).

:class:`SensitivityClassifier` is the storage facade's
:class:`~athenaeum.storage.Classifier`: it finds the spans of a text that a
configured sensitivity class recognises. :func:`routed_classes_in` names the classes
a screen would act on in a note, never a value, and :func:`class_read_authorized`
is the class-level read gate of the facade's vault join.

What happens to a value it finds -- a vault record, a pointer, a discard marker --
is decided in :mod:`athenaeum.storage` alone: the store's write seam
(:mod:`athenaeum.storage.screen`) and, for callers that hold text rather than a
store object, :mod:`athenaeum.storage.value_routing`. The legacy write-side screen
that lived here (``route_sensitive_values``, ``screen_intake_content``,
``screen_raw_for_compile`` and their vault writer) moved there in athenaeum#3523,
and the formats are defined once, in :mod:`athenaeum.storage.markers`. The design
is ``docs/design/sensitivity-value-routing.md``.

Dark by default: with ``sensitivity.routing.enabled`` unset or false the classifier
finds nothing. :class:`SensitivityRoutingError` (raised on an invalid configuration
or a match that cannot be placed in the text) is the storage package's, re-exported
here under the name callers have always caught.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from typing import Any, NamedTuple

from athenaeum.config import resolve_sensitivity_routing
from athenaeum.models import parse_frontmatter
from athenaeum.sensitivity import (
    SensitivityConfigError,
    available_classes,
    classify,
)
from athenaeum.storage import (
    POINTER_PREFIX,
    SENSITIVITY_ROUTED_FLAG,
    SensitivityRoutingError,
    StorageConfigError,
    class_routing_action,
    field_class_name,
    pointer_pattern,
    route_for,
)

__all__ = [
    "POINTER_PREFIX",
    "SENSITIVITY_ROUTED_FLAG",
    "SensitivityClassifier",
    "SensitivityRoutingError",
    "Span",
    "class_read_authorized",
    "refuse_unrouted_value_classes",
    "routed_classes_in",
]

#: The pointer parser (:data:`athenaeum.storage.markers.POINTER_RE`), by the name it has
#: always had here.
_POINTER_RE = pointer_pattern()


def refuse_unrouted_value_classes(config: dict[str, Any] | None) -> None:
    """Refuse a class that value routing would route but no rule places (athenaeum#3168).

    The check is the storage package's
    (:func:`athenaeum.storage.value_routing.refuse_unrouted_value_classes`); it is
    looked up on the package at call time, because that module imports the storage
    routing this module's own imports sit above (the import graph is pinned acyclic).
    Raises :class:`SensitivityRoutingError` naming the rule to write.
    """
    importlib.import_module("athenaeum.storage").refuse_unrouted_value_classes(config)


class Span(NamedTuple):
    """One classified stretch of text; the shape :class:`athenaeum.storage.Span` has.

    Defined here rather than imported: the storage seam owns the facade's own
    ``Span``, and this module must not import it (the import graph is pinned).
    """

    cls: str
    start: int
    end: int


class SensitivityClassifier:
    """The facade's :class:`~athenaeum.storage.Classifier` over this module's recognisers.

    Finds the free-text spans value routing acts on
    (athenaeum#3239): pure, no file I/O. What happens to a span -- vault record,
    pointer, discard marker -- is the storage package's decision
    (:mod:`athenaeum.storage.screen` and :mod:`athenaeum.storage.value_routing`, in
    the formats of :mod:`athenaeum.storage.markers`). Returns ``[]`` while
    ``sensitivity.routing.enabled`` is off. Fails closed with
    :class:`SensitivityRoutingError` on an invalid configuration or a match it
    cannot place in the text.
    """

    def __init__(self, config: dict[str, Any] | None) -> None:
        self._config = config

    def classify(
        self,
        text: str,
        *,
        page_type: str | None,
        source: str | None,
        frontmatter: Mapping[str, Any] | None = None,
    ) -> list[Span]:
        try:
            routing_cfg = resolve_sensitivity_routing(self._config)
        except ValueError as exc:
            raise SensitivityRoutingError(
                f"sensitivity.routing config is invalid: {exc}"
            ) from exc
        if not routing_cfg.get("enabled", False):
            return []
        # As value routing does, before any scan: a class value routing
        # would route but no rule places is refused whether or not this text matches it.
        refuse_unrouted_value_classes(self._config)
        # The frontmatter value routing hands every recogniser: the note's own
        # metadata. The declared page type is added when the caller knows one the
        # metadata does not carry.
        meta: dict[str, Any] | None = dict(frontmatter) if frontmatter else None
        if page_type and (meta is None or not meta.get("type")):
            meta = {**(meta or {}), "type": page_type}
        try:
            matches = classify(text=text, frontmatter=meta, config=self._config)
        except SensitivityConfigError as exc:
            raise SensitivityRoutingError(
                f"sensitivity classification config is invalid: {exc}"
            ) from exc
        spans: list[Span] = []
        for m in matches:
            if class_routing_action(m.sensitivity_class, routing_cfg) != "route":
                continue
            if m.match.span is None:
                raise SensitivityRoutingError(
                    f"a sensitivity match in class {m.sensitivity_class!r} has no text span "
                    "(frontmatter-field match); failing closed rather than leaving the "
                    "value unredacted"
                )
            spans.append(Span(m.sensitivity_class, m.match.span[0], m.match.span[1]))
        return spans


def routed_classes_in(
    content: str, *, config: dict[str, Any] | None
) -> list[str]:
    """Names of the classes a screen would act on in *content*, never a value (athenaeum#3178).

    The free-text classes value routing would route or discard, and one
    ``field_<type>`` name per declared field a ``storage.routes`` rule routes or
    discards for the note's ``type``. Sorted, de-duplicated; ``[]`` when nothing
    applies. For a reader that must say what a file holds without quoting it.
    """
    meta, body = parse_frontmatter(content)
    found: set[str] = set()
    raw_type = str(meta.get("type") or "").strip()
    if raw_type:
        try:
            if not route_for(raw_type, config=config).discarded:
                for key, value in meta.items():
                    if isinstance(value, str) and _POINTER_RE.fullmatch(value.strip()):
                        continue  # already a pointer
                    decision = route_for(raw_type, str(key), config=config)
                    if decision.rule is not None and (decision.discarded or decision.targets):
                        found.add(field_class_name(raw_type))
        except StorageConfigError:
            pass
    try:
        routing_cfg = resolve_sensitivity_routing(config)
        if routing_cfg.get("enabled", False):
            for m in classify(text=body, frontmatter=meta, config=config):
                if class_routing_action(m.sensitivity_class, routing_cfg) == "route":
                    found.add(m.sensitivity_class)
    except (ValueError, SensitivityConfigError):
        pass
    return sorted(found)


def class_read_authorized(
    sensitivity_class: str,
    config: dict[str, Any] | None,
    *,
    unrestricted: bool,
) -> bool:
    """Whether values of *sensitivity_class* may be read, by the class's ``read_policy``.

    The class-level gate of the storage facade's vault join (``store.vault.resolve``).
    *unrestricted* is the install's owner (and a server whose own access decision is the
    only gate): authorized for every class the configuration defines. Anyone else reads
    only a class whose resolved ``read_policy.access`` is ``open``. A class the
    configuration does not define, or a configuration that cannot be resolved, is
    refused. A built-in class with no read policy (athenaeum#3304) is allowed here; the
    vault location's grant is the gate that remains.
    """
    try:
        sensitivity_class_obj = available_classes(config).get(sensitivity_class)
    except SensitivityConfigError:
        return False
    if sensitivity_class_obj is None:
        return False
    policy = sensitivity_class_obj.read_policy
    if policy is None:
        # A built-in class has no read policy (athenaeum#3304): nothing at the
        # class level limits the read; the location's own gate still decides.
        return True
    return unrestricted or policy.access.strip().lower() == "open"
