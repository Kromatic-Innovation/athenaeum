"""One placement table: every setting that places information, compiled (athenaeum#3526).

Several settings say where a piece of information lives: ``storage.mapping`` (a page
type, or a class of value found in text), ``storage.routes`` (a page type, some
fields of it, or a class of value), ``access.contact_details: protect`` (a shorthand
for a class-of-value route), ``off_corpus.adapter`` (where erasure-class records go),
and the default rule for the fields the contact writers place. This module compiles
them into one table keyed by *what* is placed, with one destination each, and refuses
a configuration in which two settings place the same thing in different places.

Placement is the user's: whole records (by page type), single fields, and classes of
value are all keys of the same kind. Nothing here treats one kind of information as
special. The fields the default rule names come from :mod:`athenaeum.storage_settings`, which
owns that list; this module holds none.

**Resolution order** for a value in field ``F`` of page type ``T`` (most specific
first): the rule for ``(T, F)``; then the rule for ``F`` on every page type; then the
rule for the whole of ``T``; then the value stays on the page. An explicit field rule
therefore wins over its page type's rule for that field. A class-of-value rule places
text that no field rule placed, and is asked for by class.

The module is pure: it reads parsed rules and the configuration, touches no file, and
imports only the settings modules. :func:`athenaeum.storage.routing.compile_placement`
and :func:`athenaeum.storage.routing.placement_for` are the entry points that parse the
rules first.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from athenaeum.config_core import StorageConfigError
from athenaeum.storage_settings import (
    ALL_PAGE_TYPES,
    SCOPE_ANY,
    SCOPE_WRITTEN,
    class_shorthand_rules,
    default_field_rules,
    resolve_off_corpus_adapter_name,
    resolve_off_corpus_enabled,
    resolve_storage_mapping,
)

__all__ = [
    "Placement",
    "PlacementConflictError",
    "PlacementEntry",
    "PlacementTable",
    "build_placement_table",
]

#: The kinds of key the table holds.
RECORD = "record"
FIELD = "field"
VALUE_CLASS = "value_class"
ERASURE = "erasure"

#: The one key of the erasure kind.
_ERASURE_KEY = ("erasure-class records",)


class PlacementConflictError(StorageConfigError):
    """Two settings place the same information in different locations.

    Raised at load (by :func:`athenaeum.storage.routing.configured_routes`). The
    message names both settings and both locations, and says nothing was moved.
    """


class _Route(Protocol):
    """The parsed ``storage.routes`` rule this module reads (``StorageRoute``)."""

    @property
    def to(self) -> tuple[str, ...]: ...

    @property
    def page_type(self) -> str | None: ...

    @property
    def sensitivity_class(self) -> str | None: ...

    @property
    def fields(self) -> tuple[str, ...] | None: ...

    @property
    def rule_name(self) -> str: ...


@dataclass(frozen=True)
class PlacementEntry:
    """One placement: what is placed (*kind*, *key*), where, and the setting that says so.

    *key* is ``(page_type,)`` for a record, ``(page_type, field)`` for a field (the page
    type is ``*`` for every page type), ``(class,)`` for a class of value and one fixed
    name for erasure-class records. *location* is ``None`` for a rule that stores the
    value nowhere (``to: []``).
    """

    kind: str
    key: tuple[str, ...]
    location: str | None
    setting: str
    scope: str = SCOPE_ANY


@dataclass(frozen=True)
class Placement:
    """The answer to "where does this go".

    *location* is the one destination; ``None`` with *rule* ``None`` means the value stays
    on the page, and ``None`` with a *rule* means a rule discards it. *rule* is the setting
    that decided. *origin* is which kind of entry did: ``field``, ``all-types field``,
    ``record``, ``value_class``, ``erasure`` or ``page`` (nothing placed it).
    """

    location: str | None
    rule: str | None
    origin: str

    @property
    def stays_on_page(self) -> bool:
        return self.rule is None

    @property
    def discarded(self) -> bool:
        return self.location is None and self.rule is not None


_STAYS = Placement(None, None, "page")


def _slot(kind: str, key: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    """What a placement is found by. A page type is the same whatever its letter case."""
    return kind, ((key[0].casefold(), *key[1:]) if kind in (RECORD, FIELD) else key)


def _describe(kind: str, key: tuple[str, ...]) -> str:
    if kind == RECORD:
        return f"whole page type {key[0]!r}"
    if kind == FIELD:
        if key[0] == ALL_PAGE_TYPES:
            return f"field {key[1]!r} of every page type"
        return f"field {key[1]!r} of page type {key[0]!r}"
    if kind == VALUE_CLASS:
        return f"value class {key[0]!r}"
    return key[0]


def _where(location: str | None) -> str:
    return "nowhere (a discard rule)" if location is None else repr(location)


@dataclass(frozen=True)
class PlacementTable:
    """Every placement, one destination per key. Build it with :func:`build_placement_table`."""

    entries: tuple[PlacementEntry, ...]

    def _find(self, kind: str, key: tuple[str, ...]) -> PlacementEntry | None:
        wanted = _slot(kind, key)
        for entry in self.entries:
            if entry.kind == kind and _slot(kind, entry.key) == wanted:
                return entry
        return None

    def placement_for(
        self,
        *,
        page_type: str | None = None,
        field: str | None = None,
        value_class: str | None = None,
        erasure: bool = False,
        on_page: bool = False,
    ) -> Placement:
        """Where the thing named goes. At most one question per call.

        With *on_page*, the question is about a value already in a page's frontmatter:
        a field rule whose scope is :data:`~athenaeum.storage_settings.SCOPE_WRITTEN` (the default
        rule for engine-written values) is skipped, so the value stays on its page.

        * ``erasure=True``: where erasure-class records go.
        * ``value_class=C``: where a value of class ``C`` found in text goes.
        * ``page_type=T, field=F``: the resolution order of the module docstring. With
          no page type (a uid with no page) only a rule for every page type applies.
        * ``page_type=T``: where the whole of ``T`` goes.
        * nothing placed it: the value stays on the page.
        """
        if erasure:
            return self._answer(self._find(ERASURE, _ERASURE_KEY), ERASURE)
        if value_class is not None:
            return self._answer(self._find(VALUE_CLASS, (value_class,)), VALUE_CLASS)
        page = (page_type or "").strip() or None
        if field is not None:
            if page is not None:
                hit = self._find(FIELD, (page, field))
                if hit is not None:
                    return self._answer(hit, FIELD)
            hit = self._find(FIELD, (ALL_PAGE_TYPES, field))
            if hit is not None and not (on_page and hit.scope == SCOPE_WRITTEN):
                return self._answer(hit, "all-types field")
        if page is not None:
            return self._answer(self._find(RECORD, (page,)), RECORD)
        return _STAYS

    @staticmethod
    def _answer(entry: PlacementEntry | None, origin: str) -> Placement:
        if entry is None:
            return _STAYS
        return Placement(entry.location, entry.setting, origin)


def _destination(route: _Route) -> str | None:
    return route.to[0] if route.to else None


def _entries(routes: Sequence[_Route], config: dict[str, Any] | None) -> list[PlacementEntry]:
    out: list[PlacementEntry] = []
    for name, location in resolve_storage_mapping(config).items():
        setting = f"storage.mapping.{name}"
        # A mapping key names a page type and a class of value alike.
        out.append(PlacementEntry(RECORD, (name,), location, setting))
        out.append(PlacementEntry(VALUE_CLASS, (name,), location, setting))
    for route in routes:
        setting = route.rule_name
        destination = _destination(route)
        if route.sensitivity_class is not None:
            out.append(
                PlacementEntry(VALUE_CLASS, (route.sensitivity_class,), destination, setting)
            )
        elif route.fields is None:
            assert route.page_type is not None
            if route.page_type == ALL_PAGE_TYPES:
                raise StorageConfigError(
                    f"{setting} names page type {ALL_PAGE_TYPES!r} without fields; a rule for "
                    "every page type must name the fields it places"
                )
            out.append(PlacementEntry(RECORD, (route.page_type,), destination, setting))
        else:
            assert route.page_type is not None
            for name in route.fields:
                out.append(PlacementEntry(FIELD, (route.page_type, name), destination, setting))
    try:
        shorthands = class_shorthand_rules(config)
    except ValueError:
        # A malformed choice is reported where it is acted on, not by every route read.
        shorthands = ()
    for value_class, location, setting in shorthands:
        out.append(PlacementEntry(VALUE_CLASS, (value_class,), location, setting))
    for names, location, setting, scope in default_field_rules(config):
        for name in names:
            out.append(PlacementEntry(FIELD, (ALL_PAGE_TYPES, name), location, setting, scope))
    if resolve_off_corpus_enabled(config):
        adapter = resolve_off_corpus_adapter_name(config)
        # An enabled switch with no adapter is refused where off-corpus is used.
        if adapter is not None:
            out.append(PlacementEntry(ERASURE, _ERASURE_KEY, adapter, "off_corpus.adapter"))
    return out


def _conflict(first: PlacementEntry, second: PlacementEntry) -> PlacementConflictError:
    what = _describe(first.kind, first.key)
    return PlacementConflictError(
        f"{first.setting} places {what} at {_where(first.location)}, but {second.setting} "
        f"places it at {_where(second.location)}. One piece of information has one place, so "
        "two settings may not place it in different locations. Nothing was moved. Remove one of "
        "the two settings, or point both at the same location."
    )


def build_placement_table(
    routes: Sequence[_Route], config: dict[str, Any] | None
) -> PlacementTable:
    """Compile *routes* (parsed ``storage.routes`` rules) and the other settings into a table.

    Raises:
        PlacementConflictError: two settings place the same key in different locations.
        StorageConfigError: a rule for every page type that names no fields.
    """
    entries = _entries(routes, config)
    first_seen: dict[tuple[str, tuple[str, ...]], PlacementEntry] = {}
    for entry in entries:
        slot = _slot(entry.kind, entry.key)
        earlier = first_seen.setdefault(slot, entry)
        if earlier is entry or earlier.setting == entry.setting:
            continue
        if earlier.location != entry.location:
            raise _conflict(earlier, entry)
        if earlier.scope == SCOPE_WRITTEN and entry.scope == SCOPE_ANY:
            # The same place from a rule that also covers a value on a page: that one wins.
            first_seen[slot] = entry
    return PlacementTable(tuple(first_seen.values()))
