# SPDX-License-Identifier: Apache-2.0
"""Consult-only person registry (issue athenaeum#1183).

17,050 of 23,545 wiki pages are ``type: person`` — overwhelmingly CRM
imports (Apollo/Streak) rather than pages any live session actually reads or
edits. Treating a CRM contact record as an ordinary wiki ENTITY is what lets
it be matched by :func:`athenaeum.tiers.tier1_programmatic_match` and folded
into a full-page LLM rewrite by :func:`athenaeum.tiers.tier3_merge` — the
correctness and PII-blast-radius problem this module fixes.

This module demotes ``type: person`` pages out of the general wiki-entity
surface into a separate, consult-only registry:

- Historically, :class:`athenaeum.models.EntityIndex` withheld a person
  page's name/alias keys (``DEMOTED_NAME_MATCH_TYPES`` in that module,
  since removed — athenaeum#1597 AC1 follow-on), so
  :func:`~athenaeum.tiers.tier1_programmatic_match` could never match one.
  It can again; see that name's historical-note comment in
  ``athenaeum.models`` for why the demotion came out and what still keeps
  the tier-0 consult below running first regardless.
- A raw file naming a known person is still resolved against
  :class:`PersonRegistry` — see
  :func:`athenaeum.identity_resolution.resolve_person_mention` and
  :func:`athenaeum.identity_resolution.match_person_mentions` — but the
  match no longer writes anything itself (issue athenaeum#1866 removed
  ``athenaeum.intake.attribute_person_observation``, the deterministic
  whole-file claim it used to make). It becomes a bounded HINT
  (``athenaeum.compile_file.process_one``'s tier-0 block) the tier-2 classifier
  decides whether to act on, and tier-3 ``tier3_merge`` verifies before
  writing.
- The ``person_registry=`` keyword on :func:`athenaeum.intake.tier0_passthrough`
  and :func:`athenaeum.tier0_marks.tier0_handle_upsert` routes a ``type: person``
  raw through THIS registry instead of the general *wiki_root*/*index*: a
  NEW person page is placed under ``person_registry.root`` and registered
  here, and an EXISTING person's uid/name resolution (for a handle-seed
  upsert) is looked up here instead of the index. Neither caller routes a
  structured field update through this module — each merges and writes the
  page's frontmatter itself; this module stays read/consult-only.
- A ``type: person`` target is NOT refused by the tier-3 full-page-rewrite
  entry points (:func:`athenaeum.tiers.tier3_merge`, ``tier3_merge_full``,
  ``tier3_create``) — operator ruling on athenaeum#1600 withdrew that refusal
  guard and it was removed (athenaeum#1597 AC1); a person page goes through
  the same LLM tiers as any other entity type now.

**NOT the source-handle registry.** :mod:`athenaeum.registry` compiles an
UNRELATED ``registry.json`` — entity uid -> external adapter handles
(Slack/GitHub/LinkedIn usernames etc.) for the fact-mining pipeline. This
module is deliberately named ``person_registry`` (never ``registry``,
``Registry``, ``build_registry``, or ``collect_handles`` — those names are
``athenaeum.registry``'s) so the two cannot be confused. A person page's
source-handle frontmatter (``linkedin_url``, ``apollo_organization_id``, …)
keeps compiling into ``registry.json`` via ``athenaeum.registry`` exactly as
it did before this module existed; this module governs where a person page's
NAME is matched and resolved, not the handle compile.

**Demotion, not deletion — and backward compatible with an unmigrated
corpus.** Nothing here deletes a page or a field; every person record stays
on disk and stays queryable by uid through the ordinary reader paths
(:mod:`athenaeum.pii`'s excluded-read join,
:func:`athenaeum.identity_resolution.resolve_handle_query`,
:meth:`athenaeum.models.EntityIndex.get_by_uid`) exactly as before. The
one-time physical relocation of person pages in a live corpus is issue
athenaeum#1247 (blocked by this one) — :func:`resolve_person_registry_root`
defaults to the WIKI ROOT itself, so a corpus that has not yet undergone that
relocation degrades sanely: :class:`PersonRegistry` finds every person page
exactly where it already lives today. Once athenaeum#1247 physically moves
person pages elsewhere, pointing ``person_registry.root`` at the new location
is a config change, not a code change.

Layering: L2 (data-model consult service, peer to
:mod:`athenaeum.identity_resolution`). Imports only :mod:`athenaeum.models`
(L1) for ``parse_frontmatter``/``resolve_page_type`` — this module never
writes to disk itself. Deliberately does NOT import any LLM client/provider
module — nothing in this module can make an LLM call even by accident.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum.models import PageIndexRecord, identity_of, parse_frontmatter, resolve_page_type
from athenaeum.storage import BackendKeyError, DirView, dir_view, local, scan_checks

log = logging.getLogger(__name__)

#: The one page type this registry consults. A future consult-only class
#: (were one ever added) would extend this, but athenaeum#1183 scopes to
#: `person` only — see DEMOTED_NAME_MATCH_TYPES in athenaeum.models.
PERSON_TYPE = "person"


class PersonRegistryEntry(NamedTuple):
    """One indexed person page: identity + on-disk location.

    *aliases* defaults to ``()`` so every pre-existing positional/keyword
    construction (this module's own ``_load``, every caller before this
    field existed) stays valid — only :meth:`PersonRegistry.register`
    reads it, and only when a caller actually populates it.
    """

    uid: str
    path: Path
    name: str
    aliases: tuple[str, ...] = ()


#: What a file that cannot be read raises, a refusal of the caller included.
UNREADABLE_PAGE = (OSError, UnicodeDecodeError, BackendKeyError, local.LocalRefusal)


def person_file_names(folder: DirView) -> list[str]:
    """The names in the registry *folder* that may be person pages, in reading order."""
    # A not-yet-created root lists as empty (matches EntityIndex's tolerance of
    # one, e.g. a fresh `athenaeum init` before any person page exists).
    if not folder.present():
        log.warning("person registry folder %s does not exist: 0 people", folder.root)
    names = [meta.key.name for meta in folder.files.list(recursive=False, pattern="*.md")]
    return [name for name in names if not name.startswith("_")]


def read_person_entry(folder: DirView, name: str) -> PersonRegistryEntry | None:
    """The person page called *name* in the registry *folder*, or ``None`` if it is not one.

    Raises one of :data:`UNREADABLE_PAGE` for a file that cannot be read.
    """
    path = folder.root / name
    raw = folder.files.read(name)
    if raw is None:
        return None
    meta, _ = parse_frontmatter(raw.decode("utf-8"))
    if not meta or resolve_page_type(meta) != PERSON_TYPE:
        return None
    page_name = meta.get("name", "")
    uid, aliases = identity_of(path, meta)
    if not uid or not page_name:
        return None
    assert isinstance(page_name, str)
    return PersonRegistryEntry(uid=uid, path=path, name=page_name, aliases=tuple(aliases))


class PersonRegistry:
    """Consult-only index of ``type: person`` wiki pages.

    Mirrors :class:`athenaeum.models.EntityIndex`'s name/alias/uid lookup
    shape (deliberately — callers that already know that API should feel at
    home here) but indexes ONLY ``type: person`` pages found under *root*,
    and carries no create/update-classification machinery, or any write
    primitive, of its own — this is a pure read/consult index. A caller that
    needs to write a person page merges and writes the frontmatter itself
    (:func:`athenaeum.intake.tier0_passthrough`,
    :func:`athenaeum.tier0_marks.tier0_handle_upsert`), not through this class.
    """

    def __init__(
        self,
        root: Path,
        records: "Iterable[tuple[Path, PageIndexRecord]] | None" = None,
    ) -> None:
        """Index the person pages of *root*.

        *records* are pages the caller has just read for its entity index; with
        them no page is read again (athenaeum#4190). Those outside *root* itself,
        and those that are not people, are ignored.
        """
        self.root = root
        self._by_name: dict[str, PersonRegistryEntry] = {}
        self._by_uid: dict[str, PersonRegistryEntry] = {}
        if records is None:
            self._load()
            return
        for path, record in records:
            if path.parent == root and record.type == PERSON_TYPE and record.uid:
                self.register(PersonRegistryEntry(record.uid, path, record.name, record.aliases))

    def _load(self) -> None:
        once: dict[Any, Any] = {}  # loading the registry is one scan of the pages
        folder = dir_view(self.root)
        for name in person_file_names(folder):
            try:
                with scan_checks(once):
                    entry = read_person_entry(folder, name)
            except UNREADABLE_PAGE:
                continue
            if entry is not None:
                self.register(entry)

    def lookup(self, name: str) -> PersonRegistryEntry | None:
        """Look up a person by name or alias (case-insensitive)."""
        return self._by_name.get(name.strip().lower())

    def get_by_uid(self, uid: str) -> PersonRegistryEntry | None:
        """Look up a person by uid."""
        return self._by_uid.get(uid)

    def register(self, entry: PersonRegistryEntry) -> None:
        """Add a newly written person record to the in-memory index.

        Mirrors :meth:`athenaeum.models.EntityIndex.register` — called after
        a tier-0 write so a later raw file in the same run's batch can match
        against the record that was just created. Issue athenaeum#1183 (Sentry
        review finding): *entry.aliases* is indexed too, not just
        *entry.name* — a caller that constructs *entry* without aliases
        (the pre-existing default, ``()``) is unaffected; the gap this
        closes is a NEW person created via :func:`athenaeum.intake.
        tier0_passthrough` with aliases in the SAME run whose alias lookup
        would otherwise only start working on the NEXT run, once
        :meth:`_load` re-reads the page from disk.
        """
        self._by_uid[entry.uid] = entry
        self._by_name[entry.name.lower()] = entry
        for alias in entry.aliases:
            if alias:
                self._by_name[alias.lower()] = entry

    def __len__(self) -> int:
        return len(self._by_uid)

    def items(self) -> "Iterable[tuple[str, PersonRegistryEntry]]":
        """Iterate over ``(name_or_alias_key, PersonRegistryEntry)`` pairs."""
        return self._by_name.items()
