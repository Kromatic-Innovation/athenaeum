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
a merge, the pages an audit names. Never from an entity's name, which two pages can share,
and never from the text of a question, which can say anything: what the text names can
only hold an item back.

A page can move after an item was written, so it is looked for where the item says it is
and wherever a page of that name or uid is now. The caller must be able to read them all,
and a page found nowhere is one that cannot be placed.

Layering: tier 4, records. :mod:`athenaeum.decisions` takes a reader as an argument and
does not import this module.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.answers import (
    PendingQuestion,
    address_not_looked_up,
    engine_text,
    parse_pending_questions,
)
from athenaeum.calibration import AUDIT_KIND, read_calibration_ledger
from athenaeum.note_rights import NOT_LOOKED_UP
from athenaeum.page_labels import PUBLIC_REF_PREFIX, QUESTION_PREFIX, STRICTER_NOTE
from athenaeum.pending_merges import PendingMerge, parse_pending_merges
from athenaeum.pii import has_masked_address
from athenaeum.privacy_rules import DEFAULT_RULE_NAME
from athenaeum.request_context import internal_listing
from athenaeum.verdicts import page_id_for_path

__all__ = ["RULE_PROPOSAL", "NotToldRemotely", "QueueReader"]

#: The type of the item for a capture rule somebody proposed.
RULE_PROPOSAL = "relevance-policy-edit"

#: The back-reference a widen question carries to the merge it is about.
_PROPOSAL_REF_RE = re.compile(r"\(proposal ([0-9a-f]{6,})\)")
#: The compared pairs a batched question lists in its machine-readable marker.
_PAIR_RE = re.compile(r'"pair":\s*"([^"]+)"')

#: The uid a page's file name starts with (:func:`athenaeum.models.generate_uid`).
_UID_RE = re.compile(r"(?:[0-9a-f]{8}|[0-9a-f]{16})(?=-|$)")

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


def _file_keys(stem: str) -> set[str]:
    """What a page's file is recognised by after a move: its name, and its uid if it has one."""
    stem = stem.lower()
    uid = _UID_RE.match(stem)
    return {stem} if uid is None else {stem, uid.group()}


#: How the source of a question begins that stands for text in a private store.
_ABOUT_PRIVATE_TEXT = (QUESTION_PREFIX, PUBLIC_REF_PREFIX)


def _texts(node: Any) -> Iterator[str]:
    """Every text of a queue item but the page a merge would write, which is no text about it."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, Mapping):
        for name, value in node.items():
            if not str(name).startswith("draft_"):
                yield from _texts(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _texts(value)


class NotToldRemotely:
    """Whether an item, or an answer that names one, is left out for a caller over HTTP.

    A proposed capture rule is, unless the caller holds the right to manage the policy
    (*policy*). So is a question about an address nobody looked up
    (:mod:`athenaeum.note_rights`) and one about a withheld value
    (:mod:`athenaeum.privacy_questions`), unless the caller signed in and may read the values
    of the privacy rule it is about (*values*, by the rule's name). An item of any kind that
    names an address half masked (:func:`athenaeum.pii.mask_contact_address`) needs the right
    to read contact details: it says whose the address may be. A question of a note that
    is kept private, or that gave text to a page that is, is one for those who are shown such
    notes (*notes*). Each is asked when
    there is such an item. Whoever proposed the rule or wrote the note has the reply to that.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        *,
        location: str | None = None,
        policy: Callable[[], bool] = lambda: False,
        values: Callable[[str], bool] = lambda _rule: False,
        notes: Callable[[], bool] = lambda: False,
    ) -> None:
        self._wiki = storage.side_view(store, "wiki", location=location).root
        self._may_manage = functools.cache(policy)
        self._may_read = functools.cache(values)
        self._may_see_notes = functools.cache(notes)

    @functools.cached_property
    def _asked(self) -> dict[str, bool]:
        """By id, whether the caller is told of a question. Answered ones included."""
        files = ("_pending_questions.md", "_pending_questions_archive.md")
        return {
            pq.id: not self.question(pq)
            for name in files
            for pq in parse_pending_questions(self._wiki / name)
        }

    def question(self, pq: PendingQuestion) -> bool:
        return self._is_left_out(
            pq.conflict_type, pq.source, address_not_looked_up(pq)
        ) or self._names_an_address(pq.raw_block)

    def merge(self, pm: PendingMerge) -> bool:
        return self._names_an_address(pm.merge_target_name, pm.rationale)

    def _names_an_address(self, *texts: str) -> bool:
        return any(map(has_masked_address, texts)) and not self._may_read(DEFAULT_RULE_NAME)

    def _is_left_out(self, conflict_type: str, source: str, address: bool) -> bool:
        if source.startswith(_ABOUT_PRIVATE_TEXT) and not self._may_see_notes():
            return True
        if conflict_type.startswith("privacy-"):  # its source is ``privacy:<rule>:<record>``
            rule = (source.split(":") + [""])[1]
            return not (rule and self._may_read(rule))
        return address and not self._may_read(DEFAULT_RULE_NAME)

    def __call__(self, item: Mapping[str, Any]) -> bool:
        kind = item.get("type")
        if kind == RULE_PROPOSAL:
            return not self._may_manage()
        if self._names_an_address(*_texts(item)):
            return True
        if kind not in ("question", "coordinate", "confirmation"):
            return False
        payload = item.get("payload")
        if isinstance(payload, Mapping) and "question" in payload:
            conflict_type = str(payload.get("conflict_type") or "")
            return self._is_left_out(
                conflict_type,
                str(payload.get("source") or ""),
                conflict_type == "classification_failed"
                and NOT_LOOKED_UP in str(payload["question"]),
            )
        told = self._asked.get(str(item.get("id")))
        return not (self._may_read(DEFAULT_RULE_NAME) if told is None else told)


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
        self._placed: dict[str, _Places] = {}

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
    def reads_notes(self) -> bool:
        """Whether the caller may read where a stricter note is kept (athenaeum#4490).

        Only such a caller is shown, or told of, a question such a note raised. When the
        settings no longer say where that is, only the owner is.
        """
        try:
            places = storage.read_locations(STRICTER_NOTE, storage.root_config(self._store))
        except storage.StorageConfigError:
            places = ()
        return all(map(self.may_read, places)) if places else self.owner

    @functools.cached_property
    def reads_everything(self) -> bool:
        """Whether the caller may read every location that holds pages."""
        return all(self.may_read(name) for name in storage.page_locations(self._store))

    @functools.cached_property
    def _refused_folders(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in self._store.locations()
            if name != storage.DEFAULT_ADAPTER_NAME and not self.may_read(name)
        )

    def _names_a_refused_folder(self, text: str) -> bool:
        """Whether *text* spells a path in a location the caller may not read."""
        return any(
            storage.spells_path_in(self._store, text, name) for name in self._refused_folders
        )

    @functools.cached_property
    def _pages(self) -> tuple[dict[str, set[str]], dict[str, set[str]]] | None:
        """``(places by id, places by file name)`` of every page; ``None`` if one is not listed.

        The ids of a page are its file stem, each part of the stem before or after a hyphen
        (a uid, a slug) and its :func:`~athenaeum.verdicts.page_id_for_path`. The file names
        are its stem and the uid the stem starts with. Listed as the owner: only which
        location a page is in is taken from it.
        """
        by_id: dict[str, set[str]] = {}
        by_file: dict[str, set[str]] = {}
        try:
            with internal_listing():
                listed = [
                    (Path(page).stem, name)
                    for name in storage.page_locations(self._store)
                    for page in storage.page_file_names(self._store, name)
                ]
        except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
            return None
        for stem, name in listed:
            hyphens = [at for at, char in enumerate(stem) if char == "-"]
            ids = {stem, page_id_for_path(Path(stem))}
            ids.update(stem[:at] for at in hyphens)
            ids.update(stem[at + 1 :] for at in hyphens)
            for page_id in ids:
                by_id.setdefault(page_id, set()).add(name)
            for key in _file_keys(stem):
                by_file.setdefault(key, set()).add(name)
        return by_id, by_file

    def _place_id(self, page_id: str) -> _Places:
        """Every location with a page called *page_id*: its id, its uid or its slug.

        A page two names could mean is taken to be in both places.
        """
        found = self._pages[0].get(page_id) if page_id and self._pages is not None else None
        return [*found] if found else [None]

    def _place(self, path: str) -> _Places:
        """Where the page or raw note at *path* is, by the path and by its file name.

        A relative path is relative to the wiki.
        """
        if path not in self._placed:
            self._placed[path] = self._look_for(self._wiki / Path(path).expanduser())
        return self._placed[path]

    def _look_for(self, path: Path) -> _Places:
        recorded = storage.locations_of_path(self._store, path)
        if storage.is_raw_path(self._store, path):
            return [*recorded] or [None]
        if self._pages is None:
            return [None]
        now = {place for key in _file_keys(path.stem) for place in self._pages[1].get(key, ())}
        # Found nowhere: deleted, or moved under a name that does not say so.
        return [*(recorded | now)] if now else [None]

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
        if pq.source.startswith(QUESTION_PREFIX) and not self.reads_notes:
            return False
        if self.reads_everything:
            return True
        if pq.source.startswith(PUBLIC_REF_PREFIX):  # it does not say in which location
            return False
        if self._names_a_refused_folder(pq.raw_block):
            return False
        places: _Places = [
            name if name in self._store.locations() else None for name in pq.page_locations
        ]
        if pq.compiled_page:
            places += self._place(pq.compiled_page)
        ids = [part.partition("=")[0] for part in pq.pages_as_asked.split()]
        if pq.source.startswith("comparator:"):
            ids += pq.source.removeprefix("comparator:").split("+")
        named = [i for pair in _PAIR_RE.findall(pq.description) for i in pair.split("+")]
        if pq.decision_kind == "coordinate":
            # The engine's own list; a pair quoted beside it only adds to it.
            ids += named
        places += [place for page_id in ids for place in self._place_id(page_id)]
        if pq.source.startswith("/") and not storage.is_raw_path(self._store, pq.source):
            places += self._place(pq.source)
        # What the text names can hold the question back and never lets it through.
        mentioned = [place for page_id in named for place in self._place_id(page_id)]
        for ref in _PROPOSAL_REF_RE.findall(engine_text(pq)):
            mentioned += self._proposal_places(ref)
        return self._allows(places) and (not mentioned or self._allows(mentioned))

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
        payload = item.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        source = str(payload.get("source") or "")
        if source.startswith(QUESTION_PREFIX) and not self.reads_notes:
            return False
        if self.reads_everything:
            return True
        kind, item_id = item.get("type"), str(item.get("id"))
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
            # About a raw note; those are all in the default location.
            return self.may_read(storage.DEFAULT_ADAPTER_NAME)
        # A proposal, a retraction or another store's item names no page that can be placed.
        return False
