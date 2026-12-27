# SPDX-License-Identifier: Apache-2.0
"""Loading ``registry.json`` and matching a source handle against it.

Shared by the corrections applier (:mod:`athenaeum.corrections`), which resolves what a
correction writes to, and by recall (:mod:`athenaeum.identity_resolution`), which only
looks a handle up. It lives apart from the applier so a look-up does not load it
(athenaeum#3329).

:func:`load_registry` returns the compiled file as it is. :func:`load_target_registry`
returns a map whose matches are checked against the live pages first.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from athenaeum.registry import build_registry, collect_handles
from athenaeum.storage import BackendKeyError, StorageFacade, dir_view, local

#: What a degrading read swallows: the old ``OSError`` plus the storage refusals
#: for a name or location it will not read.
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)

#: The handle key resolved through the PII/contacts surface rather than
#: through ``registry.json`` (issue athenaeum#884).
#:
#: It is deliberately NOT a :data:`~athenaeum.registry.SOURCE_HANDLE_KEYS`
#: member and must never become one. ``registry.json`` is compiled from WIKI
#: frontmatter, and the athenaeum#502/#507 migrator scans every frontmatter value,
#: preserves only ``DURABLE_IDENTIFIER_FIELDS``, and explicitly folds
#: ``alt_emails`` onto the excluded record — so an email seeded as a registry
#: handle is migrated off the page on the next ``storage migrate-pii`` run and
#: its registry entry evaporates. The address lives on the PII surface by
#: design (athenaeum#427/#437), which is why the resolution has to read it there.
EMAIL_HANDLE_KEY = "email"
#: Handle keys whose value is an address. A target using one is looked up as an
#: ``email`` target is, and never creates a page. ``alt_emails`` is also a page
#: handle, but an address moved off its page stands on the contact record only.
ADDRESS_HANDLE_KEYS = frozenset({EMAIL_HANDLE_KEY, "alt_emails"})
#: Page handle keys holding an address, which may stand on the excluded record
#: only: a page without one says nothing about ``registry.json`` being wrong.
_OFF_PAGE_HANDLE_KEYS = frozenset({"alt_emails"})


def load_registry(
    store: StorageFacade,
) -> dict[str, Any]:
    """Load the store's ``registry.json`` ``entities`` map.

    Returns ``{}`` when the file is missing, unreadable, or malformed — a
    handle-shaped target simply cannot resolve (§3.3: "a target that
    resolves to zero entities... does not fail. It is a correction whose
    entity identity needs reasoning, so it goes up the ladder"), never a
    crash. A read-only look-up uses this map as it is; a correction's target
    is matched through :func:`load_target_registry`.
    """
    try:
        data = dir_view(store.directory()).files.read("registry.json")
        if data is None:
            return {}
        raw = json.loads(data.decode("utf-8"))
    except (*_READ_ERRORS, ValueError):
        return {}
    entities = raw.get("entities") if isinstance(raw, dict) else None
    return entities if isinstance(entities, dict) else {}


def load_target_registry(store: StorageFacade) -> dict[str, Any]:
    """:func:`load_registry` for resolving what a correction writes to.

    Its handle matches are checked against the live pages, which reads every
    page once when first needed.
    """
    return _Registry(load_registry(store), store)


def handle_matches(
    registry_entities: dict[str, Any], key: str, value: str, declared_type: str = ""
) -> list[str]:
    """The registry uids whose ``handles.<key>`` carries *value* — shared by
    :func:`resolve_target` and :func:`resolve_target_for_apply` so the two
    can never drift on what "matches" means (issue athenaeum#865).

    Where several types carry one handle (a person page naming the company it
    works at), *declared_type* picks the pages of that type. A map from
    :func:`load_registry` is matched exactly as it stands. ``registry.json``
    is compiled separately and goes out of date both ways, so for a correction
    target (:func:`load_target_registry`) the pages as they are come first.
    """
    if not isinstance(registry_entities, _Registry):
        matches = _carrying(registry_entities, key, value)
        return _typed(registry_entities, matches, declared_type) or matches
    from athenaeum import contact_patterns

    # Spaces around a handle are not part of it, and an address matches
    # whatever its case, as on the contact records.
    said: Callable[[str], str] = str.strip
    if key in ADDRESS_HANDLE_KEYS:
        said = contact_patterns.normalize_identifier
    value = said(value)
    live = registry_entities.current()
    found = _carrying(live, key, value, said=said)
    if typed := _typed(live, found, declared_type):
        return typed
    # Listed only in the compiled file. A page that was read says itself which
    # handles it carries, except for an address, which is moved off pages.
    listed = {
        uid: entry
        for uid, entry in registry_entities.items()
        if uid not in found
        and (
            key in _OFF_PAGE_HANDLE_KEYS
            or (uid not in live and uid not in registry_entities.read)
        )
    }
    more = _carrying(listed, key, value, said=said)
    return _typed(listed, more, declared_type) or found + more


def _typed(entries: dict[str, Any], uids: list[str], declared_type: str) -> list[str]:
    return [uid for uid in uids if _is_of(entries[uid], declared_type)]


def _is_of(entity: dict[str, Any], declared_type: str) -> bool:
    """Whether a registry entry may be what a target of *declared_type* names."""
    return not declared_type or str(entity.get("type", "")) == declared_type


def _carrying(
    registry_entities: dict[str, Any],
    key: str,
    value: str,
    *,
    said: Callable[[str], str] | None = None,
) -> list[str]:
    """The uids carrying *value*, compared as *said* reads both sides."""
    matches: list[str] = []
    for candidate_uid, entity in registry_entities.items():
        if not isinstance(entity, dict):
            continue
        handles = entity.get("handles")
        if not isinstance(handles, dict):
            continue
        hv = handles.get(key)
        held = hv if isinstance(hv, list) else [hv]
        if any(isinstance(v, str) and (said(v) if said else v) == value for v in held):
            matches.append(candidate_uid)
    return matches


class _Registry(dict[str, Any]):
    """``registry.json``'s entities, matched against the live pages of its store."""

    def __init__(self, entries: dict[str, Any], store: StorageFacade) -> None:
        super().__init__(entries)
        self._store = store
        self._current: dict[str, Any] | None = None
        #: The uid of every page read, with a handle or without.
        self.read: set[str] = set()
        #: What this run wrote, or would write, since the pages were read.
        self._written: dict[str, Any] = {}

    def current(self) -> dict[str, Any]:
        """The entities as the pages stand, read once and then kept up to date."""
        if self._current is None:
            entities = build_registry(self._store, uids_read=self.read)["entities"]
            self._current = {**entities, **self._written}
        return self._current

    def note(self, uid: str, entry: dict[str, Any]) -> None:
        """This run wrote the page *uid*."""
        self[uid] = self._written[uid] = entry
        if self._current is not None:
            self._current[uid] = entry


def note_written(registry_entities: dict[str, Any], meta: dict[str, Any]) -> None:
    """Let a later record of this run find the page just written by its handles."""
    uid = str(meta.get("uid") or "")
    handles = collect_handles(meta)
    if not uid or not (handles or uid in registry_entities):
        return
    entry = {
        "type": str(meta.get("type") or ""),
        "name": str(meta.get("name") or ""),
        "handles": handles,
    }
    if isinstance(registry_entities, _Registry):
        registry_entities.note(uid, entry)
    else:
        registry_entities[uid] = entry
