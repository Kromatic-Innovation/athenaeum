# SPDX-License-Identifier: Apache-2.0
"""Which queue items a caller of the server is shown.

The review queue is one set of files beside the wiki, whatever location the pages it
asks about are in. The rule for reading it back: an item about a page is shown only to
a caller who may read every location that item's pages are in. When the pages of an item
cannot be placed, only a caller who may read every location that holds pages is shown it.

:class:`QueueReader` answers for one caller and one call. The server builds it and hands
it to the listings, which apply it before they count or cut anything. Code with no caller
to answer for (the command line, the nightly run) passes none and reads the whole queue.

The pages of an item are taken from what the engine wrote down: the page a question was
raised over, the location stamped on it, the page ids of a compared pair, the sources of
a merge, the pages an audit names. Never from an entity's name, which two pages can share.

Layering: tier 4, records. :mod:`athenaeum.decisions` takes a reader as an argument and
does not import this module.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.answers import PendingQuestion, parse_pending_questions
from athenaeum.calibration import AUDIT_KIND, read_calibration_ledger
from athenaeum.pending_merges import PendingMerge, parse_pending_merges
from athenaeum.request_context import internal_listing
from athenaeum.verdicts import page_id_for_path

__all__ = ["QueueReader"]

#: The back-reference a widen question carries to the merge it is about.
_PROPOSAL_REF_RE = re.compile(r"\(proposal ([0-9a-f]{6,})\)")
#: The compared pairs a batched question lists in its machine-readable marker.
_PAIR_RE = re.compile(r'"pair":\s*"([^"]+)"')

#: ``None`` stands for a page whose location is not known.
_Places = list["str | None"]


def _outline_uids(outline: Any) -> list[str]:
    """The other pages the outline of a page-recompile plan names, by uid.

    ``""`` (a page that cannot be placed) for one named without its uid.
    """
    if not isinstance(outline, Mapping):
        return []
    rulings = outline.get("never_merge_rulings") or []
    uids = [str(r.get("target_uid") or "") if isinstance(r, Mapping) else "" for r in rulings]
    # An action is written ``<verb>:<uid>`` or ``<verb>:<uid>:<more>``.
    uids += [str(a).partition(":")[2].partition(":")[0] for a in outline.get("page_actions") or []]
    # Text moved to a page that exists is a group with that page's uid and no name.
    uids += [
        str(g.get("key") or "")
        for g in outline.get("groups") or []
        if isinstance(g, Mapping) and g.get("name") == g.get("key")
    ]
    return uids


class QueueReader:
    """What one caller may be shown of the queue of *store*'s wiki at *location*.

    *owner* says the caller is, or acts for, the install's owner. *covered* says whether
    the access policy names a location at all: one it does not name can be granted to
    nobody, so the owner is not refused an item for it. ``None``: every location is.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        *,
        location: str | None = None,
        owner: bool = False,
        covered: Any = None,
    ) -> None:
        self.owner = owner
        self._store = store
        self._location = location or storage.DEFAULT_ADAPTER_NAME
        self._wiki = store.directory("wiki", location=location)
        self._covered = covered
        self._answers: dict[str, bool] = {}

    # -- locations ----------------------------------------------------------------

    def may_read(self, location: str | None) -> bool:
        """Whether the caller may read *location*; ``None`` (not known) needs them all."""
        if location is None:
            return self.reads_everything
        if location not in self._answers:
            allowed = self._store.read_refusal(location) is None
            if not allowed and self.owner and self._covered is not None:
                allowed = not self._covered(location)
            self._answers[location] = allowed
        return self._answers[location]

    @functools.cached_property
    def reads_everything(self) -> bool:
        """Whether the caller may read every location that holds pages."""
        return all(self.may_read(name) for name in storage.page_locations(self._store))

    def _place(self, path: str) -> _Places:
        """Where *path* is; a relative one is relative to the wiki."""
        return [*storage.locations_of_path(self._store, self._wiki / Path(path).expanduser())] or [
            None
        ]

    def _names_a_refused_folder(self, text: str) -> bool:
        """Whether *text* spells a path in a location the caller may not read."""
        return any(
            str(self._store.directory("wiki", location=name)).rstrip("/") + "/" in text
            for name in self._store.locations()
            if name != storage.DEFAULT_ADAPTER_NAME and not self.may_read(name)
        )

    @functools.cached_property
    def _pages(self) -> list[tuple[str, str]] | None:
        """``(page file stem, location)`` of every page, or ``None`` if one cannot be listed.

        Listed as the owner: only which location a page id is in is taken from it.
        """
        found: list[tuple[str, str]] = []
        try:
            with internal_listing():
                for name in storage.page_locations(self._store):
                    view = storage.dir_view(self._store.directory("wiki", location=name))
                    if view.present():
                        found += [
                            (Path(m.key.name).stem, name) for m in view.files.list(pattern="*.md")
                        ]
        except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
            return None
        return found

    def _place_id(self, page_id: str) -> _Places:
        """Every location with a page called *page_id*: its id, its uid or its slug."""
        if not page_id or self._pages is None:
            return [None]
        # A page two names could mean is taken to be in both places.
        return [
            place
            for stem, place in self._pages
            if stem == page_id
            or stem.startswith(f"{page_id}-")
            or stem.endswith(f"-{page_id}")
            or page_id_for_path(Path(stem)) == page_id
        ] or [None]

    def _allows(self, places: _Places) -> bool:
        return all(self.may_read(place) for place in places or [None])

    # -- items ---------------------------------------------------------------------

    @functools.cached_property
    def _questions(self) -> dict[str, list[PendingQuestion]]:
        by_id: dict[str, list[PendingQuestion]] = {}
        for pq in parse_pending_questions(self._wiki / "_pending_questions.md"):
            by_id.setdefault(pq.id, []).append(pq)
        return by_id

    @functools.cached_property
    def _merges(self) -> dict[str, list[PendingMerge]]:
        by_id: dict[str, list[PendingMerge]] = {}
        for name in ("_pending_merges.md", "_pending_merges_archive.md"):
            for pm in parse_pending_merges(self._wiki / name):
                by_id.setdefault(pm.id, []).append(pm)
        return by_id

    @functools.cached_property
    def _audits(self) -> dict[str, list[Mapping[str, Any]]]:
        by_id: dict[str, list[Mapping[str, Any]]] = {}
        for rec in read_calibration_ledger(self._store, location=self._location):
            if rec.get("kind") == AUDIT_KIND:
                by_id.setdefault(str(rec.get("id")), []).append(rec)
        return by_id

    def _merge_places(self, pm: PendingMerge) -> _Places:
        return [place for source in pm.sources for place in self._place(source)] or [None]

    def _proposal_places(self, proposal_id: str) -> _Places:
        found = self._merges.get(proposal_id, [])
        return [place for pm in found for place in self._merge_places(pm)] or [None]

    def shows_question(self, pq: PendingQuestion) -> bool:
        """Whether the caller is shown *pq*."""
        if self.reads_everything:
            return True
        if self._names_a_refused_folder(pq.raw_block):
            return False
        if pq.decision_kind == "confirmation":
            # Asked by an agent about its own work in a repository: about no page.
            return self.may_read(self._location)
        places: _Places = [
            name if name in self._store.locations() else None for name in pq.page_locations
        ]
        stamped = bool(places)
        if pq.compiled_page:
            places += self._place(pq.compiled_page)
        pairs = _PAIR_RE.findall(pq.description)
        if pq.source.startswith("comparator:"):
            pairs.append(pq.source.removeprefix("comparator:"))
        ids = [page_id for pair in pairs for page_id in pair.split("+")]
        ids += [part.partition("=")[0] for part in pq.pages_as_asked.split()]
        for page_id in ids:
            found = self._place_id(page_id)
            # The stamp answers for a page that is gone since.
            places += [p for p in found if p is not None or not stamped]
        for ref in _PROPOSAL_REF_RE.findall(pq.description):
            places += self._proposal_places(ref)
        if pq.source.startswith("/"):
            places += self._place(pq.source)
        return self._allows(places)

    def shows_merge(self, pm: PendingMerge) -> bool:
        """Whether the caller is shown *pm*: every page it would merge is one they may read."""
        return self.reads_everything or (
            self._allows(self._merge_places(pm))
            and not self._names_a_refused_folder(f"{pm.rationale}\n{pm.draft_merged_body}")
        )

    def shows_audit(self, rec: Mapping[str, Any]) -> bool:
        """Whether the caller is shown the audit record *rec*, or a count that has it in."""
        if self.reads_everything:
            return True
        places = [p for source in rec.get("sources") or [] for p in self._place(str(source))]
        places += [p for uid in rec.get("uids") or [] for p in self._place_id(str(uid))]
        return self._allows(places or self._proposal_places(str(rec.get("proposal_id", ""))))

    def shows_audit_id(self, audit_id: str) -> bool:
        """:meth:`shows_audit` for the audit item called *audit_id*."""
        found = self._audits.get(audit_id, [])
        return self._each(self.shows_audit, found)

    def shows_page(self, name: str) -> bool:
        """Whether the caller may read every page called *name* (an id, a uid or a slug)."""
        return self.reads_everything or self._allows(self._place_id(name))

    def _each(self, shows: Any, found: Iterable[Any]) -> bool:
        """Whether *shows* holds for all of *found*; nothing found is an item not placed."""
        found = list(found)
        return all(shows(one) for one in found) if found else self.reads_everything

    def shows(self, item: Mapping[str, Any]) -> bool:
        """Whether the caller is shown *item*, one entry of the unified decision queue."""
        if self.reads_everything:
            return True
        kind, item_id = item.get("type"), str(item.get("id"))
        payload = item.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        if kind in ("question", "confirmation", "coordinate"):
            return self._each(self.shows_question, self._questions.get(item_id, []))
        if kind == "merge":
            return self._each(self.shows_merge, self._merges.get(item_id, []))
        if kind == "audit":
            return self.shows_audit_id(item_id)
        if kind == "page-recompile":
            uids = [str(payload.get("uid") or ""), *_outline_uids(payload.get("outline"))]
            return self._allows([place for uid in uids for place in self._place_id(uid)])
        if kind == "quarantine":
            # About a raw note, which it names by its path.
            raw = self._store.directory("raw")
            return self._allows(self._place(str(raw / str(payload.get("original_path") or ""))))
        # A proposal, a retraction or another store's item names no page that can be placed.
        return False
