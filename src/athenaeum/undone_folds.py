# SPDX-License-Identifier: Apache-2.0
"""Which executed folds were undone, read from the merge ledger and the pages (athenaeum#4462).

``wiki/_merge_provenance.jsonl`` says which pages a fold made one, and a folded page says
where it went. So a fold that no longer holds shows without a record of its own: two pages
that it made one lead to two different pages again. That is true from the moment an unfold
makes the page live, whatever stopped it afterwards, and for a fold undone by hand.

What rests on it: a merge or a question about such pages gets a new id, so an answer given
before the undo cannot match it (:func:`was_undone`, :func:`undone_between`), and nothing
but a person folds them together again (``undone_between(..., through=True)``).

A page is told by its ``uid`` where the fold recorded one, else by its file name. A page
that is gone, cannot be read, or leads nowhere does not count as separated.

Layering: tier 4, records.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from athenaeum import storage
from athenaeum.merge_provenance import read_merge_provenance
from athenaeum.models import parse_frontmatter, slugify, tombstone_target
from athenaeum.tombstone_sources import is_folded

#: The error code of a fold that would make pages one again whose merge was undone.
ERROR_UNDONE_BEFORE = "merge_undone_before"
UNDONE_BEFORE_MESSAGE = (
    "a merge of these pages was undone before, so a person has to decide this one"
)

_UNREADABLE = (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal)

#: A redirect chain longer than this is a loop.
_MAX_HOPS = 20


class PageRef(NamedTuple):
    """How a page is recognized: the slug of its file name, and its ``uid`` if it has one."""

    slug: str
    uid: str

    def is_page(self, other: PageRef) -> bool:
        """Whether both name one page. Two uids decide it; else the file name does."""
        if self.uid and other.uid:
            return self.uid == other.uid
        return self.slug == other.slug


def page_ref(slug: str, meta: Mapping[str, object] | None) -> PageRef:
    """The :class:`PageRef` of the page *slug* with the frontmatter *meta*."""
    return PageRef(slugify(slug), str((meta or {}).get("uid") or "").strip())


class _Pages:
    """The pages the ledger names, each read once."""

    def __init__(self, wiki_dir: Path) -> None:
        self._wiki = Path(wiki_dir)
        self._metas: dict[Path, dict[str, Any] | None] = {}
        self._names: list[str] | None = None

    def meta(self, path: Path) -> dict[str, Any] | None:
        """The frontmatter of the page at *path*, or ``None`` when there is no such page."""
        if path not in self._metas:
            try:
                raw = storage.dir_view(path.parent).pages.read(path.name)
                found = parse_frontmatter(raw.decode("utf-8"))[0] if raw is not None else None
            except _UNREADABLE:
                found = None
            self._metas[path] = found
        return self._metas[path]

    def recorded(self, raw: str) -> Path | None:
        """The page a ledger path names; a moved store is found by the file name."""
        named = Path(raw)
        places = [named] if named.is_absolute() else []
        for place in (*places, self._wiki / named, self._wiki / named.name):
            if self.meta(place) is not None:
                return place
        return None

    def at_slug(self, slug: str) -> Path | None:
        """The page a ``folded_into`` value names: a file name stem, or an older bare slug."""
        direct = self._wiki / f"{slug}.md"
        if self.meta(direct) is not None:
            return direct
        if self._names is None:
            try:
                listed = storage.dir_view(self._wiki).pages.list(hidden=True)
                self._names = sorted(m.key.name for m in listed if "/" not in m.key.name)
            except _UNREADABLE:
                self._names = []
        return next((self._wiki / n for n in self._names if n.endswith(f"-{slug}.md")), None)

    def end(self, path: Path) -> Path | None:
        """The page that *path* leads to now, through every fold; ``None`` if that is lost."""
        for _hop in range(_MAX_HOPS):
            if not is_folded(self.meta(path)):
                return path
            target = tombstone_target(self.meta(path))
            onward = self.at_slug(target) if target else None
            if onward is None:
                return None
            path = onward
        return None

    def ref(self, path: Path) -> PageRef:
        return page_ref(path.stem, self.meta(path))


class _Member(NamedTuple):
    """One page of an executed fold: as recorded, and where it leads to now (``None``: gone)."""

    then: PageRef
    now: PageRef | None


def _executed_folds(wiki_dir: Path) -> list[dict[str, Any]]:
    return [
        record
        for record in read_merge_provenance(wiki_dir)
        if record.get("write_kind") == "fold-into-existing"
        and record.get("applied") is not False
        and isinstance(record.get("folded_sources"), list)
        and str(record.get("merge_id") or "")
    ]


def _members(record: Mapping[str, Any], pages: _Pages) -> list[_Member]:
    uids = {
        slugify(str(entry.get("page") or "")): str(entry.get("uid") or "").strip()
        for entry in record.get("page_uids") or []
        if isinstance(entry, dict)
    }
    out: list[_Member] = []
    canonical = str(record.get("canonical_slug") or "")
    paths = [(Path(str(raw)).stem, pages.recorded(str(raw))) for raw in record["folded_sources"]]
    if canonical:
        paths.append((canonical, pages.at_slug(canonical)))
    for stem, path in paths:
        slug = slugify(stem)
        uid = uids.get(slug, "")
        if path is not None:
            found = pages.ref(path)
            uid = uid or found.uid
            then = PageRef(slug, uid)
            if then.is_page(found):
                end = pages.end(path)
                now = pages.ref(end) if end is not None else None
            else:
                now = then  # another page has the file name by now
        else:
            # Gone, or renamed: with a uid it can still be recognized.
            then = PageRef(slug, uid)
            now = then if uid else None
        out.append(_Member(then, now))
    return out


def _apart(a: _Member, b: _Member) -> bool:
    return a.now is not None and b.now is not None and not a.now.is_page(b.now)


def was_undone(wiki_dir: Path, merge_id: str) -> bool:
    """Whether the merge *merge_id* folded pages, and two of them are apart again."""
    pages = _Pages(wiki_dir)
    for record in _executed_folds(wiki_dir):
        if record["merge_id"] != merge_id:
            continue
        members = _members(record, pages)
        if any(_apart(a, b) for i, a in enumerate(members) for b in members[i + 1 :]):
            return True
    return False


def undone_between(
    wiki_dir: Path, refs: Iterable[PageRef], *, through: bool = False
) -> list[str]:
    """The ids of the undone merges that had made two of the pages *refs* one, sorted.

    With *through*, a page of *refs* also stands for the pages since folded into it: a merge
    of it brings them along.
    """
    asked = list(dict.fromkeys(refs))
    pages = _Pages(wiki_dir)
    found: set[str] = set()
    for record in _executed_folds(wiki_dir):
        held: list[_Member] = []
        for member in _members(record, pages):
            seen = member.now if through else member.then
            if seen is not None and any(seen.is_page(ref) for ref in asked):
                held.append(member)
        if any(_apart(a, b) for i, a in enumerate(held) for b in held[i + 1 :]):
            found.add(str(record["merge_id"]))
    return sorted(found)


def undone_between_pages(wiki_dir: Path, paths: Iterable[Path | None]) -> list[str]:
    """:func:`undone_between` for the pages at *paths*, with what was folded into them."""
    pages = _Pages(wiki_dir)
    refs = [pages.ref(Path(path)) for path in paths if path is not None]
    return undone_between(wiki_dir, refs, through=True)


__all__ = [
    "ERROR_UNDONE_BEFORE",
    "UNDONE_BEFORE_MESSAGE",
    "PageRef",
    "page_ref",
    "undone_between",
    "undone_between_pages",
    "was_undone",
]
