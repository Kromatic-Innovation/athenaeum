# SPDX-License-Identifier: Apache-2.0
"""A persisted, stat-validated cache for :class:`~athenaeum.models.EntityIndex`.

Building an ``EntityIndex`` parses the frontmatter of every ``wiki/*.md``
page. On a corpus of tens of thousands of pages that is most of the wall time
of a one-shot CLI call that only needs one uid's page. This module keeps the
per-page facts the index is built from (:class:`~athenaeum.models.PageIndexRecord`)
on disk, and re-parses only the pages whose file changed.

**Correctness first.** Every load lists the wiki exactly as
:meth:`EntityIndex._load` does (``sorted(wiki_root.glob("*.md"))``, skipping
``_``-prefixed names) and ``stat``s every page. A cached record is reused only
when ``(st_mtime_ns, st_ctime_ns, st_size, st_ino)`` all match. Anything else
is re-read through :meth:`EntityIndex.read_page_record`, the same function the
full scan uses. Pages that disappeared are dropped. Records are then applied in
sorted path order, because name and alias keys are last-write-wins. A directory
mtime check alone is not enough: an in-place edit does not change it. The page
is ``stat``-ed BEFORE it is read, so a write racing the read leaves an old stat
on the cached entry and is re-read next time. The cache can only cost a re-parse,
never change an answer.

**Missing or corrupt cache:** any read, decode, version or shape problem
discards the whole cache and rebuilds from the pages. It never raises because
of the cache, and a failed cache write only costs the next call a rebuild.

**Concurrency:** writes go through :func:`athenaeum.storage.filestore.atomic_write_text`
(a unique same-directory temp file, then ``os.replace``). Several processes may
load and rebuild at once. Readers see a complete old or new file, never a torn
one. A slower writer may replace a newer snapshot with an older one, which is
still correct because every entry is re-validated against ``stat`` on the
next load.

**What is stored, and its mode:** only identity fields: uid, name, resolved
type and aliases, keyed by page filename. No body text and no other
frontmatter. Contact data lives on the excluded surface, and this cache never
reads it. The file is written ``0600`` inside a ``0700`` directory under the
athenaeum cache dir. That is the same posture as the search indexes, which
already hold full page text there. The cache of a person registry kept outside the
wiki (:func:`person_pages_by_uid`) holds file names and uids only. A page deleted
from the wiki leaves the cache at the next load of this cache.

Opt-in: nothing builds an ``EntityIndex`` through here unless the caller
passes a cache dir. ``athenaeum.storage.load_entity_index`` is unchanged.

**The single-uid fast path** (issue athenaeum#2179, broadened to a shared helper
by athenaeum#2181): :func:`page_by_uid_filename`, :func:`locate_entity_page` and
:func:`entity_index_for_uid` are the ONE implementation of "a page named
``<uid>-*.md``/``<uid>.md`` whose frontmatter confirms *uid*, used only when
exactly one such page qualifies, else fall back to the persisted cache above."
Originally private to :mod:`athenaeum.identity_resolution`
(``_page_by_uid_filename``/``_locate_page``), moved here rather than copied
into each of the three single-uid readers that now share it
(:func:`athenaeum.recall_service.entity_read`, :func:`athenaeum.pii.read_entity`,
:func:`athenaeum.pii.read_identifier_facts`) — this module already owns the
cache-fallback tier these functions complete, is L2 (below both ``pii`` and
``identity_resolution``), and needs no import neither of those two modules
would otherwise require.

Layering: L2. Imports :mod:`athenaeum.models` (L1) and the storage package (names
resolve lazily to :mod:`athenaeum.storage.loading` and ``storage.local``); the
caller resolves the cache dir.

**Store arguments** (athenaeum#3919): the entry points take a store and an optional
*location* name. A store gives its wiki folder through ``directory("wiki", location=...)``.
The store is typed by the :class:`WikiStore` protocol, not by naming the facade, because
the module that defines the facade sits in the ``pii`` import cycle and this module is
kept out of it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from athenaeum.models import ContentReader, EntityIndex, PageIndexRecord
from athenaeum.person_registry import UNREADABLE_PAGE, person_file_names, read_person_entry
from athenaeum.request_context import AccessDenied
from athenaeum.storage import (
    DirView,
    PageLocator,
    dir_view,
    local,
    scan_checks,
)
from athenaeum.storage import load_entity_index as _scan_entity_index


class WikiStore(Protocol):
    """The part of a ``StorageFacade`` this module asks for: the folder of its wiki.

    Declared here, not imported, because naming the facade would add an import edge into
    the ``pii`` cycle (see the module docstring).
    """

    def directory(
        self, namespace: Literal["wiki", "raw"] | None = None, *, location: str | None = None
    ) -> Path: ...


log = logging.getLogger(__name__)

#: Bump when the on-disk shape or the per-page indexing rules change, so an
#: old cache is discarded instead of being read under new rules.
CACHE_FORMAT = 2

#: Subdirectory of the athenaeum cache dir that holds the cache files.
CACHE_SUBDIR = "entity-index"

_Stamp = tuple[int, int, int, int]


@dataclass(frozen=True)
class LoadStats:
    """What one :func:`load_with_stats` call did (for tests and timing)."""

    pages: int
    reparsed: int
    removed: int
    cache_was_valid: bool
    wrote: bool


def cache_path(wiki_dir: Path, cache_dir: Path) -> Path:
    """The cache file for *wiki_dir*: one file per resolved wiki directory."""
    return _area(cache_dir).locate(_cache_name(wiki_dir))


def _resolved(path: Path | str) -> Path:
    """*path* made absolute with its symlinks followed (it need not exist)."""
    return local.probe(path).resolved


def _area(cache_dir: Path) -> local.Area:
    return local.area("entity_index", cache_dir=cache_dir)


def _cache_name(wiki_dir: Path) -> str:
    digest = hashlib.sha256(str(_resolved(wiki_dir)).encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json"


def _people_cache_name(root: Path) -> str:
    return f"people-{_cache_name(root)}"


def _stamp(path: Path) -> _Stamp | None:
    """What identifies this state of the file at *path*; ``None`` when it cannot be examined."""
    found = local.probe(path)
    if not found.exists:
        return None
    assert found.mtime_ns is not None and found.ctime_ns is not None
    assert found.size is not None and found.ino is not None
    return (found.mtime_ns, found.ctime_ns, found.size, found.ino)


def _read_cache(
    cache_dir: Path, wiki_dir: Path
) -> dict[str, tuple[_Stamp, PageIndexRecord | None]] | None:
    """Parse the cache file, or ``None`` when it is missing or malformed in any way."""
    path = cache_path(wiki_dir, cache_dir)
    try:
        raw = json.loads(_area(cache_dir).read(_cache_name(wiki_dir)).decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("entity index cache %s unreadable (%s); rebuilding", path, exc)
        return None
    try:
        if raw["format"] != CACHE_FORMAT or raw["wiki_root"] != str(_resolved(wiki_dir)):
            return None
        pages: dict[str, tuple[_Stamp, PageIndexRecord | None]] = {}
        for name, entry in raw["pages"].items():
            stamp_raw, rec_raw = entry
            stamp = tuple(int(v) for v in stamp_raw)
            if len(stamp) != 4 or not isinstance(name, str):
                raise ValueError("bad stamp")
            record: PageIndexRecord | None = None
            if rec_raw is not None:
                uid, rname, rtype, aliases, folded_into = rec_raw
                if not all(isinstance(v, str) for v in (uid, rname, rtype)) or not rname:
                    raise ValueError("bad record")
                if not isinstance(aliases, list) or not all(
                    isinstance(a, str) and a for a in aliases
                ):
                    raise ValueError("bad aliases")
                if not isinstance(folded_into, str | None):
                    raise ValueError("bad folded_into")
                record = PageIndexRecord(uid, rname, rtype, tuple(aliases), folded_into)
            pages[name] = (stamp, record)
        return pages
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("entity index cache %s malformed (%s); rebuilding", path, exc)
        return None


def _write_cache(
    cache_dir: Path, wiki_dir: Path, pages: dict[str, tuple[_Stamp, PageIndexRecord | None]]
) -> bool:
    payload: dict[str, Any] = {
        "format": CACHE_FORMAT,
        "wiki_root": str(_resolved(wiki_dir)),
        "pages": {
            name: [
                list(stamp),
                None if rec is None else [*rec[:3], list(rec.aliases), rec.folded_into],
            ]
            for name, (stamp, rec) in pages.items()
        },
    }
    path = cache_path(wiki_dir, cache_dir)
    try:
        # A private area narrows its directory (0o700) and writes the file 0o600 on every call.
        _area(cache_dir).put(
            _cache_name(wiki_dir), json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        return True
    except OSError as exc:
        log.warning("entity index cache %s not written (%s)", path, exc)
        return False


def load_with_stats(
    store: WikiStore,
    cache_dir: Path,
    surfaces: "Sequence[Any]" = (),
    *,
    reader: ContentReader,
    location: str | None = None,
    stop: Callable[[], bool] | None = None,
    skipped: Callable[[Path, Exception], None] | None = None,
    found: list[tuple[Path, PageIndexRecord]] | None = None,
    wiki: bool = True,
    partial: bool = False,
) -> tuple[EntityIndex, LoadStats]:
    """Build an :class:`EntityIndex` for *store*'s wiki, re-parsing only changed pages.

    *store* is a store and *location* names which of its wiki locations to index.

    *surfaces* (athenaeum#2617) are extra indexed surfaces, walked through the
    same :class:`~athenaeum.storage.PageLocator` as the full scan; their pages
    are cached under ``<prefix>/<relpath>`` so a wiki-only cache stays valid.
    Re-parsed pages are read through *reader* (athenaeum#3486).

    A page that cannot be read goes to *skipped* and one not reached before *stop* is
    left out; both are read by a later call, and a refusal of the caller is raised.
    With *found*, every record is appended to it, two pages of one uid both, and the
    index returned is empty (athenaeum#4229).

    *partial* says *surfaces* are only the ones this caller may read (*wiki* ``False``:
    and not the wiki): what the cache holds of the others stays as it is.
    """
    wiki_root = store.directory("wiki", location=location)
    locator = PageLocator(wiki_root, surfaces, reader=reader, wiki=wiki)
    cached = _read_cache(cache_dir, wiki_root)
    cache_was_valid = cached is not None
    old = cached or {}

    fresh, ordered, reparsed = _records_reusing(locator, old, reader, stop, skipped)
    pages = len(fresh)
    if partial:
        walked = {prefix for prefix, _root in locator.surfaces} | ({""} if wiki else set())
        fresh.update(
            (key, entry)
            for key, entry in old.items()
            if (key.partition("/")[0] if "/" in key else "") not in walked
        )
    removed = len(set(old) - set(fresh))
    wrote = False
    if not cache_was_valid or reparsed or removed:
        wrote = _write_cache(cache_dir, wiki_root, fresh)

    if found is not None:
        found.extend(ordered)
        ordered = []
    index = EntityIndex.from_page_records(store, ordered, locator, location=location)
    return index, LoadStats(
        pages=pages,
        reparsed=reparsed,
        removed=removed,
        cache_was_valid=cache_was_valid,
        wrote=wrote,
    )


#: ``page key -> (stat stamp, record)``: what a caller keeps between loads.
PageMemo = dict[str, tuple[_Stamp, "PageIndexRecord | None"]]


def reusing_records(
    memo: PageMemo, reader: ContentReader
) -> Callable[[PageLocator], list[tuple[Path, PageIndexRecord]]]:
    """A ``read_records`` for :func:`athenaeum.storage.load_entity_index`.

    *memo* holds the records in memory and is updated in place, so the next call
    re-reads only the pages whose file changed since this one. For a pass that
    rebuilds its index after its own writes (athenaeum#4197).
    """

    def read(locator: PageLocator) -> list[tuple[Path, PageIndexRecord]]:
        fresh, ordered, _reparsed = _records_reusing(locator, memo, reader)
        memo.clear()
        memo.update(fresh)
        return ordered

    return read


def page_records(
    store: WikiStore,
    cache_dir: Path,
    surfaces: "Sequence[Any]" = (),
    *,
    reader: ContentReader,
    location: str | None = None,
    stop: Callable[[], bool],
    skipped: Callable[[Path, Exception], None],
) -> list[tuple[Path, PageIndexRecord]]:
    """Every indexable page's record, two pages of one uid both, through the cache.

    :func:`load_with_stats` with *found*, for a caller that wants no index.
    """
    found: list[tuple[Path, PageIndexRecord]] = []
    load_with_stats(
        store,
        cache_dir,
        surfaces,
        reader=reader,
        location=location,
        stop=stop,
        skipped=skipped,
        found=found,
    )
    return found


def _records_reusing(
    locator: PageLocator,
    old: PageMemo,
    reader: ContentReader,
    stop: Callable[[], bool] | None = None,
    skipped: Callable[[Path, Exception], None] | None = None,
) -> tuple[PageMemo, list[tuple[Path, PageIndexRecord]], int]:
    """Every page *locator* visits, reading only those whose stamp changed."""
    fresh: PageMemo = {}
    ordered: list[tuple[Path, PageIndexRecord]] = []
    reparsed = 0
    once: dict[Any, Any] = {}  # the pages to re-parse are one scan of the wiki
    for key, fpath in locator.iter_pages():
        stamp = _stamp(fpath)
        if stamp is None:
            # Unstat-able (a broken symlink, a race with a delete): the full
            # scan's read would fail too and skip it. Not cached, so it is
            # retried next load.
            continue
        prior = old.get(key)
        if prior is not None and prior[0] == stamp:
            record = prior[1]
        else:
            # Issue athenaeum#2178: this call site only ever reads
            # ``parsed[0]`` (the PageIndexRecord) below -- never ``meta`` --
            # so it is safe to opt into the selective parse EntityIndex's
            # own ``_load`` uses, unlike callers that unpack ``meta`` too.
            if stop is not None and stop():
                continue
            try:
                with scan_checks(once):
                    parsed = EntityIndex.read_page_record(
                        fpath, reader=reader, keys=EntityIndex._INDEX_KEYS
                    )
            except AccessDenied:
                raise
            except (OSError, ValueError, RecursionError) as exc:
                refused = isinstance(exc.__cause__, AccessDenied)
                if skipped is None or refused:
                    raise
                skipped(fpath, exc)
                continue
            record = parsed[0] if parsed is not None else None
            reparsed += 1
        fresh[key] = (stamp, record)
        if record is not None:
            ordered.append((fpath, record))

    return fresh, ordered, reparsed


def load_entity_index(
    store: WikiStore,
    cache_dir: Path,
    surfaces: "Sequence[Any]" = (),
    *,
    reader: ContentReader,
    location: str | None = None,
    wiki: bool = True,
    partial: bool = False,
) -> EntityIndex:
    """:func:`load_with_stats` without the stats."""
    return load_with_stats(
        store, cache_dir, surfaces, reader=reader, location=location, wiki=wiki, partial=partial
    )[0]


#: A uid safe to splice into a filename glob: no path separator, no glob
#: metacharacter. Anything else skips the filename fast path.
_FILENAME_SAFE_UID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def page_by_uid_filename(
    store: WikiStore, uid: str, *, reader: ContentReader, location: str | None = None
) -> Path | None:
    """The one page named ``<uid>-*.md`` / ``<uid>.md`` whose frontmatter carries *uid*.

    Returns a path only when EXACTLY one such page exists and it indexes as an
    entity page (readable, a ``name:``, and a frontmatter ``uid:`` equal to
    *uid*: what :meth:`EntityIndex.has_entity_format` guarantees). Zero hits
    (a page whose filename does not carry its uid) or several hits return
    ``None`` so the caller falls back to a full index. Reads only the
    candidate pages.
    """
    wiki_root = store.directory("wiki", location=location)
    if not _FILENAME_SAFE_UID.fullmatch(uid):
        return None
    view = dir_view(wiki_root).files
    candidates = [
        wiki_root / meta.key.name
        for meta in view.list(f"{uid}-", recursive=False, pattern=f"{uid}-*.md")
    ]
    if view.meta(f"{uid}.md") is not None:
        candidates.append(wiki_root / f"{uid}.md")
    verified: list[Path] = []
    once: dict[Any, Any] = {}  # the caller reads the page it takes again, as a read of its own
    for fpath in candidates:
        with scan_checks(once):
            parsed = EntityIndex.read_page_record(fpath, reader=reader)
        if parsed is not None and parsed[0].uid == uid:
            verified.append(fpath)
    return verified[0] if len(verified) == 1 else None


def locate_entity_page(
    store: WikiStore,
    uid: str,
    *,
    entity_index: EntityIndex | None = None,
    cache_dir: Path | None = None,
    surfaces: "Sequence[Any]" = (),
    reader: ContentReader,
    location: str | None = None,
) -> Path | None:
    """Resolve a known *uid* to its entity page, or ``None`` (orphan).

    *surfaces* (athenaeum#2617): extra indexed surfaces to look on as well as
    ``wiki/``. With any, the filename fast path is skipped (it cannot see a
    second page carrying the same uid) and a uid held on two surfaces raises
    :class:`~athenaeum.models.AmbiguousPageUidError`.

    - *entity_index* given: that index decides, exactly as before.
    - *cache_dir* given (and *entity_index* not): the filename fast path
      (:func:`page_by_uid_filename`), then the persisted index above when the
      fast path is not conclusive.
    - neither: a fresh full :class:`EntityIndex`, the pre-cache behaviour.
    """
    if entity_index is None and cache_dir is not None:
        fast = (
            None
            if surfaces
            else page_by_uid_filename(store, uid, reader=reader, location=location)
        )
        if fast is not None:
            return fast
        entity_index = load_entity_index(
            store, cache_dir, surfaces, reader=reader, location=location
        )
    index = (
        entity_index
        if entity_index is not None
        else _scan_entity_index(
            store, surfaces, reader=reader, location=location
        )
    )
    page_path = index.get_by_uid(uid)
    if (
        page_path is None
        or not local.probe(page_path).exists
        or not index.has_entity_format(page_path)
    ):
        return None
    return page_path


def _read_people_cache(cache_dir: Path, root: Path) -> dict[str, tuple[_Stamp, str]] | None:
    """``file name -> (stamp, uid)`` as last kept, or ``None`` when missing or malformed."""
    try:
        raw = json.loads(_area(cache_dir).read(_people_cache_name(root)).decode("utf-8"))
        if raw["format"] != CACHE_FORMAT or raw["root"] != str(_resolved(root)):
            return None
        kept: dict[str, tuple[_Stamp, str]] = {}
        for name, (stamp_raw, uid) in raw["people"].items():
            mtime, ctime, size, ino = (int(v) for v in stamp_raw)
            if not isinstance(uid, str):
                raise ValueError("bad uid")
            kept[name] = ((mtime, ctime, size, ino), uid)
        return kept
    except FileNotFoundError:
        return None
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        log.warning("person page cache unreadable (%s); rebuilding", type(exc).__name__)
        return None


def person_pages_by_uid(
    folder: DirView,
    cache_dir: Path,
    *,
    stop: Callable[[], bool] | None = None,
    once: dict[Any, Any] | None = None,
) -> dict[str, list[Path]]:
    """``uid -> pages`` of the person registry in *folder*, re-reading only changed files.

    For a registry kept outside the wiki folder (athenaeum#4295): the same files as
    ``PersonRegistry`` reads there, in its order, and the same rule for what a person
    page is. Nothing says the caller may read a page named here from the cache:
    :func:`person_page_for_uid` asks. Only uids and file names are kept, since that can
    be any folder. A file that cannot be read is passed over, as the registry does, and
    not remembered, so a refusal of one caller never answers another. One not reached
    before *stop* is left for a later call.
    """
    root = folder.root
    old = _read_people_cache(cache_dir, root)
    fresh: dict[str, tuple[_Stamp, str]] = {}
    found: dict[str, list[Path]] = {}
    changed = old is None
    once = {} if once is None else once  # the files to read again are one scan of the folder
    for name in person_file_names(folder):
        stamp = _stamp(root / name)  # before the read, so a racing write is seen next time
        prior = (old or {}).get(name)
        if prior is not None and prior[0] == stamp:
            uid = prior[1]
        else:
            if stop is not None and stop():
                continue
            try:
                with scan_checks(once):
                    entry = read_person_entry(folder, name)
            except UNREADABLE_PAGE:
                continue
            uid = entry.uid if entry is not None else ""
            changed = True
        if stamp is not None:
            fresh[name] = (stamp, uid)
        if uid:
            found.setdefault(uid, []).append(root / name)
    if changed or set(old or {}) != set(fresh):
        payload = {"format": CACHE_FORMAT, "root": str(_resolved(root)), "people": fresh}
        try:
            _area(cache_dir).put(
                _people_cache_name(root),
                json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            )
        except OSError as exc:
            log.warning("person page cache not written (%s)", type(exc).__name__)
    return found


def person_page_for_uid(folder: DirView, uid: str, cache_dir: Path) -> Path | None:
    """The page of *uid* a ``PersonRegistry`` over *folder* names, parsing only what changed.

    The page the cache names is read as the caller, so one the caller may not read is
    not found, as when every file was read; the last readable one of a uid is taken.
    """
    once: dict[Any, Any] = {}  # finding the page is one scan of the folder
    found = person_pages_by_uid(folder, cache_dir, once=once).get(uid, [])
    for page in reversed(found):
        try:
            with scan_checks(once):
                entry = read_person_entry(folder, page.name)
        except UNREADABLE_PAGE:
            continue
        if entry is not None and entry.uid == uid:
            return page
    return None


#: ``(store, uid, location) -> index or None``: see :func:`sharing_entity_index`.
SharedIndexLookup = Callable[[WikiStore, str, "str | None"], "EntityIndex | None"]

_SHARED_LOOKUP: ContextVar[SharedIndexLookup | None] = ContextVar(
    "athenaeum_shared_entity_index", default=None
)


@contextmanager
def sharing_entity_index(lookup: SharedIndexLookup) -> Iterator[None]:
    """Let :func:`entity_index_for_uid` answer from an index the caller holds.

    Inside the block a by-uid lookup that would otherwise build a full index
    (no *cache_dir*, no extra surfaces) asks *lookup* first; ``None`` from it
    builds one as before. For a pass that makes many such lookups on one corpus
    (athenaeum#4184). The caller keeps the index current with its own writes.
    """
    token = _SHARED_LOOKUP.set(lookup)
    try:
        yield
    finally:
        _SHARED_LOOKUP.reset(token)


def entity_index_for_uid(
    store: WikiStore,
    uid: str,
    *,
    cache_dir: Path | None = None,
    surfaces: "Sequence[Any]" = (),
    reader: ContentReader,
    location: str | None = None,
    every_page: bool = False,
    wiki: bool = True,
    partial: bool = False,
) -> EntityIndex:
    """An :class:`EntityIndex` whose ``get_by_uid(uid)`` answers correctly,
    built as cheaply as the fast-path/cache mechanism allows (issue athenaeum#2181).

    For a caller that needs an actual index object rather than a bare path —
    :func:`athenaeum.recall_service.entity_read` and :func:`athenaeum.pii.read_entity`
    both pass the result onward to code that calls ``.get_by_uid`` again, and
    the former also registers a non-wiki-root fallback hit (issue athenaeum#1394)
    directly into the returned index's ``_by_uid`` map.

    - *cache_dir* given and exactly one filename-fast-path match verifies for
      *uid*: returns a single-entry index built with
      :meth:`EntityIndex.from_page_records` (no directory scan beyond the one
      glob, no frontmatter parse beyond that one page) — this is the case
      AC2 pins as "no full ``EntityIndex`` build on a fast-path hit".
    - *cache_dir* given and the fast path is not conclusive: the persisted,
      stat-validated cache (:func:`load_entity_index`).
    - *cache_dir* ``None``: a fresh full :class:`EntityIndex`, the pre-cache
      behaviour, byte-identical to callers that have not opted in.

    *every_page* is for a read whose records are the pages themselves: it must
    know every page carrying *uid* (``pages_by_uid``), which the filename fast
    path cannot, so the persisted cache answers it.

    *partial* and *wiki* are for a caller who may not read every surface: see
    :func:`load_with_stats`.
    """
    lookup = _SHARED_LOOKUP.get()
    if lookup is not None and cache_dir is None and not surfaces:
        shared = lookup(store, uid, location)
        if shared is not None:
            return shared
    wiki_root = store.directory("wiki", location=location)
    if cache_dir is not None:
        # With extra surfaces the fast path is skipped: it cannot see a second
        # page carrying the same uid, and that must be a loud error (athenaeum#2617).
        fast = (
            None
            if surfaces or every_page or partial
            else page_by_uid_filename(store, uid, reader=reader, location=location)
        )
        if fast is not None:
            parsed = EntityIndex.read_page_record(fast, reader=reader)
            if parsed is not None:
                return EntityIndex.from_page_records(
                    store,
                    [(fast, parsed[0])],
                    PageLocator(wiki_root, reader=reader),
                    location=location,
                )
        return load_entity_index(
            store,
            cache_dir,
            surfaces,
            reader=reader,
            location=location,
            wiki=wiki,
            partial=partial,
        )
    return _scan_entity_index(store, surfaces, reader=reader, location=location, wiki=wiki)
