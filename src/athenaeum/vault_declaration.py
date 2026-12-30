# SPDX-License-Identifier: Apache-2.0
"""Undeclared vault data: the record scan and the rules that reproduce the old default.

Nothing is private unless the operator declares it (athenaeum#3170). Until that
release a class mapped to a location outside the corpus got a field list it
never wrote: the contact fields ``emails``, ``phones``, ``former_emails`` and
``alt_emails`` for the ``pii`` class, and every field on the record for any
other class. That default is gone. An installation that relied on it is
stopped before it writes, and told exactly what to declare.

Two halves:

* the configuration half, :func:`athenaeum.storage.undeclared_vault_mappings`,
  needs no file access and runs when a writing command starts and on a
  sensitive read;
* the record scan, :func:`scan_undeclared_fields`, reads the records held
  outside the corpus and runs in ``athenaeum doctor`` and ``athenaeum storage
  status``, not on every run.

:func:`suggested_routes` rebuilds the previous effective field list with the
rules that were removed, so the printed ``storage.routes`` entries reproduce the
previous behaviour exactly. Athenaeum never edits the configuration: it prints.
Nothing here moves, rewrites or deletes a record.

A field the scan reports either gets an entry that covers it
(:func:`covering_routes`) or a sentence saying why there is none and what to do
(athenaeum#4481). The fields athenaeum itself writes on a record
(:data:`athenaeum.pii.OWN_RECORD_FIELDS`) are never reported.

Layering: L3 service. Imports :mod:`athenaeum.pii` (L3) and
:mod:`athenaeum.storage` / :mod:`athenaeum.config` below it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum import pii, storage
from athenaeum.models import has_unreadable_frontmatter
from athenaeum.schemas import WikiBase
from athenaeum.storage import (
    PREVIOUS_READ_MAPPING,
    SUGGEST_ROUTES_COMMAND,
    StorageConfigError,
    UndeclaredMapping,
    UndeclaredVaultDataError,
    available_adapters,
    configured_routes,
    local,
    routes_yaml,
    undeclared_vault_mappings,
)

__all__ = [
    "EXIT_UNDECLARED_VAULT_DATA",
    "SuggestedRoute",
    "UncoveredField",
    "UnroutableField",
    "covering_routes",
    "previous_field_list",
    "refusal_message",
    "refuse_if_undeclared",
    "require_declared_vault_data",
    "scan_undeclared_fields",
    "suggested_routes",
    "suggested_routes_text",
    "undeclared_report",
]


@dataclass(frozen=True)
class SuggestedRoute:
    """One ``storage.routes`` entry that reproduces the previous behaviour.

    Attributes:
        page_type: The page type the rule names.
        fields: The previous effective field list, in its previous order;
            ``None`` for a whole-page rule.
        location: The location the class mapped to.
        surface_class: The ``storage.mapping`` key the rule stands in for.
        replaces: Configuration keys the rule cannot sit beside and replaces
            (for example ``storage.mapping.<type>``); empty for the common case.
    """

    page_type: str
    fields: tuple[str, ...] | None
    location: str
    surface_class: str
    replaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class UncoveredField:
    """A field held in a location outside the corpus that no rule covers.

    Counts and names only: never a value. ``page_types`` holds the ``type`` of
    the records that name one; a contact record names none.
    """

    location: str
    field: str
    records: int
    page_types: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnroutableField:
    """An uncovered field no printed entry can cover: why, and what to do instead."""

    location: str
    field: str
    reason: str


def _record_meta(path: Path) -> dict[str, Any]:
    return pii.read_bounce_record(path)


def _is_page_root(root: Path, store: storage.StorageFacade) -> bool:
    """True when *root* is the wiki tree or inside it: it holds pages, not records."""
    try:
        wiki = local.probe(store.directory("wiki")).resolved
        resolved = local.probe(root).resolved
    except OSError:
        return False
    return resolved == wiki or wiki in resolved.parents


def previous_field_list(
    surface_class: str,
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> tuple[str, ...]:
    """The field list the previous release used for *surface_class*.

    The four contact fields for the ``pii`` class, else the field names actually present on the
    class's records (first-seen order over the records in sorted path order,
    bookkeeping keys left out). Reads the records only for the last case.
    """
    if surface_class == pii.PII_ENTITY_CLASS:
        return pii.BUILTIN_CONTACT_FIELDS
    root = storage.records_root_for_read(store, config, surface_class=surface_class)
    if _is_page_root(root, store):
        return ()
    names: dict[str, None] = {}
    for path in pii.iter_contact_records(root):
        for name in _record_meta(path):
            key = str(name)
            if key not in pii.EXCLUDED_RECORD_BOOKKEEPING_FIELDS:
                names.setdefault(key, None)
    return tuple(names)


def _page_types_for_surface(surface_class: str) -> list[str]:
    """The page types whose excluded fields are read from *surface_class*."""
    table = PREVIOUS_READ_MAPPING
    types = [p for p, s in table.items() if s == surface_class and p != surface_class]
    if not types and table.get(surface_class, surface_class) == surface_class:
        types = [surface_class]
    return types


def suggested_routes(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    mappings: tuple[UndeclaredMapping, ...] | None = None,
) -> tuple[SuggestedRoute, ...]:
    """The ``storage.routes`` entries that reproduce the previous behaviour.

    A class read through other page types (``pii``, read by ``person``) gets a
    field rule per page type. A class that is itself the page type
    (``storage.mapping.<type>``) gets a whole-page rule that replaces the
    mapping entry, so its pages keep their location and corpus policy; when
    the location is a vault holding records with fields, a field rule is added
    so the read of those fields is unchanged too.
    """
    if mappings is None:
        mappings = undeclared_vault_mappings(config)
    adapters = available_adapters(config)
    out: list[SuggestedRoute] = []
    for mapping in mappings:
        fields = previous_field_list(mapping.surface_class, config, store)
        sensitive = bool(getattr(adapters.get(mapping.location), "sensitive", False))
        for page_type in _page_types_for_surface(mapping.surface_class):
            replaces: list[str] = []
            if page_type == mapping.surface_class:
                replaces.append(f"storage.mapping.{page_type}")
                out.append(
                    SuggestedRoute(
                        page_type=page_type,
                        fields=None,
                        location=mapping.location,
                        surface_class=mapping.surface_class,
                        replaces=tuple(replaces),
                    )
                )
                if not (fields and sensitive):
                    continue
            elif not fields:
                continue
            out.append(
                SuggestedRoute(
                    page_type=page_type,
                    fields=fields,
                    location=mapping.location,
                    surface_class=mapping.surface_class,
                    replaces=tuple(replaces),
                )
            )
    return tuple(out)


def suggested_routes_text(routes: tuple[SuggestedRoute, ...]) -> str:
    """*routes* as YAML to paste into ``athenaeum.yaml`` (append to an existing list)."""
    return routes_yaml([(r.page_type, r.fields, r.location) for r in routes])


CHOOSE_OTHERWISE = (
    "To choose otherwise: delete a field from a printed rule to keep it on the page "
    "from now on (values already stored stay in the location, and `athenaeum storage "
    "status` lists them); or move it to its own rule with an empty target, "
    "`- {page_type: <type>, fields: [<field>], to: []}`, to stop storing it. "
    "Athenaeum does not edit athenaeum.yaml."
)


def refusal_message(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    mappings: tuple[UndeclaredMapping, ...] | None = None,
) -> str:
    """The full refusal: what is undeclared, the exact rules, and the choices."""
    if mappings is None:
        mappings = undeclared_vault_mappings(config)
    routes = suggested_routes(config, store, mappings)
    lines = [
        "Undeclared vault data. These storage.mapping entries send records to a "
        "location outside the corpus, but no rule says which fields are kept there:",
    ]
    for mapping in mappings:
        lines.append(f"  storage.mapping.{mapping.surface_class} -> {mapping.location}")
    lines.append(
        "Athenaeum no longer assumes a built-in list of private fields. Nothing was "
        "written. To keep the previous behaviour, add these entries to storage.routes "
        "in athenaeum.yaml:"
    )
    lines.append("")
    if routes:
        lines.append(suggested_routes_text(routes))
    else:
        lines.append("  (no stored field to declare)")
    replaced = sorted({key for route in routes for key in route.replaces})
    if replaced:
        lines.append("")
        lines.append("and remove these keys, which the rules replace: " + ", ".join(replaced))
    suggested = {route.surface_class for route in routes}
    empty = [m for m in mappings if m.surface_class not in suggested]
    for mapping in empty:
        lines.append("")
        lines.append(
            f"storage.mapping.{mapping.surface_class} -> {mapping.location} holds no "
            "field: add a rule for the fields you mean to keep there, or remove the entry."
        )
    lines.append("")
    lines.append(CHOOSE_OTHERWISE)
    lines.append(f"The same rules are printed by `{SUGGEST_ROUTES_COMMAND}`.")
    return "\n".join(lines)


def require_declared_vault_data(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> None:
    """Refuse to start a writing command on undeclared vault data (athenaeum#3170).

    The configuration half only (no file access) decides; the rules in the
    message are rebuilt from the records only when it refuses.

    Raises:
        UndeclaredVaultDataError: with :func:`refusal_message` as its message.
    """
    mappings = undeclared_vault_mappings(config)
    if mappings:
        raise UndeclaredVaultDataError(refusal_message(config, store, mappings), mappings)


def _covered_fields(config: dict[str, Any] | None) -> dict[str, set[str]]:
    """Location -> the field names some rule keeps there."""
    covered: dict[str, set[str]] = {}
    for route in configured_routes(config):
        if route.fields is None:
            continue
        for location in route.to:
            covered.setdefault(location, set()).update(route.fields)
    return covered


def _whole_page_types(config: dict[str, Any] | None) -> dict[str, set[str]]:
    """Location -> the page types a rule sends there whole."""
    whole: dict[str, set[str]] = {}
    for route in configured_routes(config):
        if route.page_type is None or route.fields is not None or route.discard:
            continue
        for location in route.to:
            whole.setdefault(location, set()).add(route.page_type)
    return whole


def scan_undeclared_fields(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    unread: list[str] | None = None,
) -> tuple[UncoveredField, ...]:
    """Every field held outside the corpus that no rule covers, with its record count.

    Scans each location outside the corpus. A record whose ``type`` a rule
    sends there whole is a page, covered as a whole. The fields athenaeum's own
    writers put on the record (:func:`athenaeum.pii.own_record_fields`) never
    count. Names and counts only. Read-only.

    With *unread*, a location, folder or record that cannot be read or parsed is added
    to it by name and passed over; without it, a read that fails raises.
    """
    covered = _covered_fields(config)
    whole = _whole_page_types(config)
    out: list[UncoveredField] = []
    roots_seen: set[Path] = set()
    for name, adapter in sorted(available_adapters(config).items()):
        if adapter.corpus_policy.in_corpus:
            continue
        root = adapter.resolve_root(store.directory())
        try:
            seen = local.probe(root)
        except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
            raise
        except PermissionError:  # not known to be absent
            if unread is not None:
                unread.append(name)
            continue
        except OSError:
            continue
        resolved = seen.resolved
        if resolved in roots_seen or not seen.is_dir or _is_page_root(root, store):
            continue
        roots_seen.add(resolved)
        counts: dict[str, int] = {}
        types: dict[str, set[str]] = {}
        try:
            records = pii.iter_contact_records(root)
        except (storage.AccessDenied, storage.BackendKeyError):
            raise
        except local.LocalRefusal:
            # one location that cannot be examined has the others refused too
            if unread is None:
                raise
            unread.append(name)
            continue
        except PermissionError as exc:
            # the file system's refusals carry an errno; the store's own are not ours
            if unread is None or not exc.errno:
                raise
            unread.append(f"{name} (a folder that could not be listed)")
            continue
        for path in records:
            try:
                meta = _record_meta(path)
                if not meta and unread is not None:
                    data = storage.dir_view(path.parent).pages.read(path.name) or b""
                    if has_unreadable_frontmatter(data.decode("utf-8")):
                        unread.append(f"{name}/{path.relative_to(root)}")
            except (storage.AccessDenied, storage.BackendKeyError):
                raise
            except (local.LocalRefusal, OSError, UnicodeDecodeError) as exc:
                if unread is None or (isinstance(exc, PermissionError) and not exc.errno):
                    raise
                unread.append(f"{name}/{path.relative_to(root)}")
                continue
            page_type = str(meta.get("type") or "")
            if page_type in whole.get(name, set()):
                continue
            own = pii.own_record_fields(meta)
            for field, value in meta.items():
                key = str(field)
                if key in own:
                    continue
                if key in covered.get(name, set()):
                    continue
                if value is None or value == [] or value == "":
                    continue
                counts[key] = counts.get(key, 0) + 1
                if page_type:
                    types.setdefault(key, set()).add(page_type)
        for field, records in sorted(counts.items()):
            out.append(
                UncoveredField(
                    location=name,
                    field=field,
                    records=records,
                    page_types=tuple(sorted(types.get(field, ()))),
                )
            )
    return tuple(out)


#: Fields a page needs on it: what names the entity, what every page may carry
#: about itself, and its access label. No entry is printed for one of these, since
#: a rule would take it off every page of that type.
_PAGE_ONLY_FIELDS: frozenset[str] = (
    pii.DURABLE_IDENTIFIER_FIELDS | frozenset(WikiBase.model_fields) | {"access"}
)

#: A field name that reads back unchanged from the printed YAML list.
_PLAIN_FIELD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_YAML_WORDS = frozenset({"yes", "no", "on", "off", "true", "false", "null", "y", "n"})

_REMOVE_INSTEAD = "delete the field from those records if you do not need it there"


def _field_rule_types(config: dict[str, Any] | None) -> dict[str, tuple[str, ...]]:
    """Location -> the page types that already have a field rule to it, sorted."""
    found: dict[str, set[str]] = {}
    for route in configured_routes(config):
        if route.fields is None or route.page_type in (None, "*"):
            continue
        for location in route.to:
            found.setdefault(location, set()).add(str(route.page_type))
    return {location: tuple(sorted(types)) for location, types in found.items()}


def _with_rule(
    config: dict[str, Any] | None, page_type: str, field: str, location: str
) -> dict[str, Any]:
    """*config* with one more field rule, as if the operator had pasted it."""
    merged = dict(config or {})
    table = dict(merged.get("storage") or {})
    rule = {"page_type": page_type, "fields": [field], "to": [location]}
    table["routes"] = [*(table.get("routes") or []), rule]
    merged["storage"] = table
    return merged


def _no_route_reason(
    item: UncoveredField, page_types: tuple[str, ...], config: dict[str, Any] | None
) -> str | None:
    """Why no entry covers *item*, with what to do instead; ``None`` when one does."""
    if item.field in _PAGE_ONLY_FIELDS:
        return (
            "it belongs on the page, and a rule would take it off every page of that "
            f"type; {_REMOVE_INSTEAD}"
        )
    if not _PLAIN_FIELD_RE.fullmatch(item.field) or item.field.lower() in _YAML_WORDS:
        return (
            "its name needs quoting in YAML; write the rule by hand with the name in "
            f"quotes, or {_REMOVE_INSTEAD}"
        )
    if len(page_types) != 1 or not set(item.page_types) <= set(page_types):
        named = (
            "no page type has a field rule to that location"
            if not page_types
            else "the location has field rules for " + ", ".join(page_types)
        )
        held = (
            f" and the records are of type {', '.join(item.page_types)}" if item.page_types else ""
        )
        return (
            f"{named}{held}, so the page type to name is not known; write "
            f"`- {{page_type: <type>, fields: [{item.field}], to: [{item.location}]}}` "
            f"with the type whose pages hold it, or {_REMOVE_INSTEAD}"
        )
    try:
        configured_routes(_with_rule(config, page_types[0], item.field, item.location))
    except StorageConfigError as exc:
        return f"another setting already places it ({exc}); {_REMOVE_INSTEAD}"
    return None


def covering_routes(
    config: dict[str, Any] | None, uncovered: tuple[UncoveredField, ...]
) -> tuple[tuple[SuggestedRoute, ...], tuple[UnroutableField, ...]]:
    """The entries that cover *uncovered*, and the fields that get none, with why.

    An entry is given only when the configuration leaves one answer: exactly one
    page type already has a field rule to the location, and *config* with the
    entry added is one athenaeum accepts. Reads the configuration only.
    """
    types = _field_rule_types(config)
    fields: dict[tuple[str, str], list[str]] = {}
    left: list[UnroutableField] = []
    for item in uncovered:
        candidates = types.get(item.location, ())
        reason = _no_route_reason(item, candidates, config)
        if reason is None:
            fields.setdefault((candidates[0], item.location), []).append(item.field)
        else:
            left.append(UnroutableField(item.location, item.field, reason))
    routes = tuple(
        SuggestedRoute(
            page_type=page_type,
            fields=tuple(names),
            location=location,
            surface_class=page_type,
        )
        for (page_type, location), names in fields.items()
    )
    return routes, tuple(left)


def undeclared_report(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
    *,
    unread: list[str] | None = None,
) -> dict[str, Any]:
    """Both halves as one plain dict, for ``doctor`` and ``storage status``.

    ``undeclared`` is true when either half finds something. Every uncovered
    field is in ``covering_routes`` or in ``no_route``, except one in a location
    whose mapping has no rule yet: ``suggested_routes`` comes first there.
    """
    mappings = undeclared_vault_mappings(config)
    uncovered = scan_undeclared_fields(config, store, unread=unread)
    try:
        routes = suggested_routes(config, store, mappings)
    except (local.LocalRefusal, OSError, UnicodeDecodeError) as exc:
        # what the scan could not read cannot be suggested from either
        if not unread or (isinstance(exc, PermissionError) and not exc.errno):
            raise
        routes = ()
    unmapped = {m.location for m in mappings}
    covering, no_route = covering_routes(
        config, tuple(u for u in uncovered if u.location not in unmapped)
    )
    return {
        "undeclared": bool(mappings or uncovered),
        "mappings": [{"surface_class": m.surface_class, "location": m.location} for m in mappings],
        "uncovered_fields": [
            {"location": u.location, "field": u.field, "records": u.records} for u in uncovered
        ],
        "suggested_routes": [
            {
                "page_type": r.page_type,
                "fields": list(r.fields) if r.fields is not None else None,
                "to": [r.location],
                "replaces": list(r.replaces),
            }
            for r in routes
        ],
        "suggested_routes_text": suggested_routes_text(routes) if routes else "",
        "covering_routes": [
            {"page_type": r.page_type, "fields": list(r.fields or ()), "to": [r.location]}
            for r in covering
        ],
        "covering_routes_text": suggested_routes_text(covering) if covering else "",
        "no_route": [
            {"location": n.location, "field": n.field, "reason": n.reason} for n in no_route
        ],
    }


#: Exit status of a command refused for undeclared vault data.
EXIT_UNDECLARED_VAULT_DATA = 2


def refuse_if_undeclared(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> int | None:
    """For a writing command: print the refusal to stderr and return its exit status.

    Returns ``None`` when the installation declares all its vault data, so the
    command goes on. Call it after loading the configuration and before taking
    a lock or writing anything.
    """
    import sys

    try:
        require_declared_vault_data(config, store)
    except UndeclaredVaultDataError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_UNDECLARED_VAULT_DATA
    return None
