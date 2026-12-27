# SPDX-License-Identifier: Apache-2.0
"""Whether the thing an answer is about is really gone (athenaeum#4242).

Closing an answer, or sending a lost note's text back into intake, cannot be
taken back, and a file that is not where it was is usually not gone: a volume is
away, a folder is half synced, a page was renamed. So nothing is called gone
until the same absence has been seen on two passes at least
:data:`SIGHTING_HOURS` apart while every place it could be still holds nearly
everything it held the first time, and nearly the most it has ever held
(athenaeum#4304). Anything that cannot be seen clearly is unknown, which never
counts.

The first sighting is written into the held line of the answer itself. The most
files each place has held is kept per machine, in the cache folder; a place that
was already half synced when it was first counted looks like a small one.

``raw/`` and the extra intake folders are queues: a compile takes files out of
them. What this machine took is known from the undo area, which has a copy of
each file the engine removed, and is not expected to be there any more
(athenaeum#4412). A file that is gone in any other way is missing.

Layering: L3; imports storage, models, the settings and the store boundary.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.clock import now_epoch
from athenaeum.config import (
    StorageConfigError,
    resolve_cache_dir,
    resolve_extra_intake_roots,
)
from athenaeum.contact_index_cache import load_with_stats
from athenaeum.erasure import key_source_from_config
from athenaeum.models import aliases_of, has_unreadable_frontmatter, parse_frontmatter, slugify
from athenaeum.storage import local
from athenaeum.store_boundary import extra_surface_roots

log = logging.getLogger(__name__)

SIGHTING_HOURS = 24
#: A first sighting older than this comes from a wrong clock, and is taken again.
_STALE_SIGHTING = timedelta(days=365)
#: The share of the files a place held, at the first sighting and at its fullest,
#: that it must still hold.
KEPT_SHARE = 0.9
#: A place that stays below that share of its fullest this long really shrank.
SHRUNK_AFTER = timedelta(days=30)

_SIGHTING_RE = re.compile(r"seen missing since (?P<since>\S+) \(files (?P<counts>[^)]*)\)")
_UID_SLUG_RE = re.compile(r"^(?P<uid>[0-9a-f]{6,})-(?P<rest>.+)$")
_UID_ONLY_RE = re.compile(r"^[0-9a-f]{6,}$")
# A uid as it is written: YAML reads an unquoted one with a leading zero as a number.
_RAW_UID_RE = re.compile(r"^uid:[ \t]*['\"]?(?P<uid>[^'\"\s#]+)", re.MULTILINE)
# Where the engine's own notes go: they grow, so they say nothing about loss.
_ENGINE_FOLDERS = ("answers/", "question-answers/")
_UNREADABLE = (storage.BackendKeyError, local.LocalRefusal, OSError, UnicodeDecodeError)


class _FullestCounts:
    """The most files each place has held, kept between passes (athenaeum#4304).

    One record per folder: ``largest``; while the folder is short of it,
    ``lower``, the count it is short at, and ``since``, when that began; and
    ``settled``, when a lower count last became the largest. A record that cannot
    be read or saved only means that less is remembered.

    A queue also has ``names``, a digest of each file name last seen in it, and
    ``listed``, when that was. A file that has gone since then and that the
    engine removed is taken off ``largest``, and ``taken`` lists when and how
    many. With no names, or the undo copies purged, all that is gone is missing.
    """

    def __init__(self, raw: Path, cache_dir: Path | None) -> None:
        home = str(local.probe(raw.parent).resolved)
        key = hashlib.sha256(home.encode("utf-8")).hexdigest()[:16]
        self._cache_dir = cache_dir
        self._state = local.state("place_counts", key=key, cache_dir=cache_dir)
        self._records: dict[str, dict[str, Any]] | None = None
        self._changed = False

    def _all(self) -> dict[str, dict[str, Any]]:
        if self._records is None:
            value: Any = None
            try:
                stored = self._state.get()
                value = stored.value if stored is not None else {}
            except (OSError, ValueError, RecursionError, local.LocalRefusal) as exc:
                log.warning("answers: the file counts cannot be read: %s", type(exc).__name__)
            self._records = {
                place: record
                for place, record in (value.items() if isinstance(value, dict) else ())
                if isinstance(record, dict) and type(record.get("largest")) is int
            }
        return self._records

    def largest(self, place: Path) -> int:
        """The most files *place* has held, or ``0`` when it was never counted."""
        record = self._all().get(str(place))
        return record["largest"] if record else 0

    def drained(self, place: Path) -> bool:
        """Whether *place* is empty because the engine took all it held."""
        record = self._all().get(str(place), {})
        return record.get("largest") == 0 and bool(_taken_in(record))

    def taken_since(self, place: Path, seen: str) -> int:
        """How many files the engine took out of *place* after *seen*."""
        since = _when(seen)
        ages = [(_age(at, since), n) for at, n in _taken_in(self._all().get(str(place), {}))]
        return sum(n for age, n in ages if age is not None and age > timedelta(0))

    def _take(self, place: Path, old: dict[str, Any], names: set[str], now: str) -> dict[str, Any]:
        """*old* without the files the engine has taken out of *place* since."""
        before, listed = old.get("names"), old.get("listed")
        if not isinstance(before, list) or not isinstance(listed, int | float):
            return old
        gone = {name for name in before if isinstance(name, str)} - names
        if not gone:
            return old
        number = len(gone & _removed_from(place, listed, self._cache_dir))
        if not number:
            return old
        new = {**old, "largest": max(old["largest"] - number, 0)}
        if type(old.get("lower")) is int:
            new["lower"] = max(old["lower"] - number, 0)
        # The last one stays however old it is: it says why the place is empty.
        kept = [
            [at, n]
            for at, n in _taken_in(old)
            if (age := _age(now, _when(at))) is not None and age <= SHRUNK_AFTER
        ]
        new["taken"] = [*kept, [now, number]]
        return new

    def note(
        self,
        place: Path,
        count: int,
        now: str,
        *,
        names: Iterable[str] | None = None,
        listed: float = 0.0,
    ) -> None:
        """Take in that *place* holds *count* files at *now*.

        For a queue, *names* are those files and *listed* is the machine's time
        just before they were listed.
        """
        old = self._all().get(str(place), {"largest": count})
        kept: tuple[str, ...] = ("largest", "settled")
        if names is not None:
            digests = {_digest(name) for name in names}
            old = {**self._take(place, old, digests, now), "names": sorted(digests)}
            old["listed"] = listed
            kept += ("names", "listed", "taken")
        new = {k: v for k, v in old.items() if k in kept}
        if count < KEPT_SHARE * old["largest"]:
            lower, began = old.get("lower"), _when(str(old.get("since")))
            age = _age(now, began)
            # It starts again when files keep arriving, not when more are lost:
            # a folder still filling up has not settled, one that empties and
            # fills (raw/ does) must not be waited for without end.
            if (
                type(lower) is not int
                or age is None
                or not timedelta(0) <= age <= _STALE_SIGHTING
                or lower < KEPT_SHARE * count
            ):
                new.update(lower=count, since=now)
            elif age < SHRUNK_AFTER:
                new.update(lower=lower, since=old["since"])
            else:
                # What was missing is not waited for any more, so nor is what was taken.
                new = {k: v for k, v in new.items() if k in ("names", "listed")}
                new.update(largest=max(lower, count), settled=now)
                if count < KEPT_SHARE * new["largest"]:
                    new.update(lower=count, since=now)
        else:
            new["largest"] = max(old["largest"], count)
        self._put(place, new)

    def raise_to(self, place: Path, count: int, seen: str) -> None:
        """Take in that *place* held *count* files at *seen*, an earlier time.

        Not when a lower count has become its largest since then.
        """
        old = self._all().get(str(place), {"largest": 0})
        count -= self.taken_since(place, seen)
        settled = _when(str(old.get("settled")))
        age = _age(seen, settled)
        if count > old["largest"] and (settled is None or (age is not None and age > timedelta(0))):
            self._put(place, {**old, "largest": count})

    def _put(self, place: Path, record: dict[str, Any]) -> None:
        records = self._all()
        if records.get(str(place)) != record:
            records[str(place)] = record
            self._changed = True

    def save(self) -> None:
        """Write what changed. Only a pass that holds the run lock calls this."""
        if not self._changed:
            return
        try:
            self._state.put(self._all(), expect=local.ANY)
        except (OSError, ValueError, local.LocalRefusal) as exc:
            log.warning("answers: the file counts cannot be saved: %s", type(exc).__name__)
            return
        self._changed = False


class Places:
    """Everywhere an answer's subject could be, as it stood before the pass wrote.

    *raw* and *wiki* are the store's two folders. Whether each place is there is
    decided now, once; what it holds is listed only if something is missing.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        config: dict[str, Any] | None,
        *,
        raw: Path,
        wiki: Path,
        location: str | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self.raw, self.wiki = raw, wiki
        self._store, self._config = store, config
        self._cache_dir = cache_dir
        roots = {"raw": raw, "wiki": wiki}
        for number, root in enumerate(extra_surface_roots(store, config, location=location)):
            roots[f"surface{number}"] = root
        for number, root in enumerate(resolve_extra_intake_roots(raw.parent, config)):
            roots[f"intake{number}"] = root
        self.intake = [root for name, root in roots.items() if name.startswith("intake")]
        # (the place it matters to, what to call it)
        self._away = [(name, name) for name, root in roots.items() if not _listable(root)]
        for root in resolve_extra_intake_roots(raw.parent, config, include_missing=True):
            # A folder inside raw/ that is not there yet is normal; one outside it
            # that cannot be read may hold the note (a volume that is away).
            if raw not in root.parents and not _listable(root):
                self._away.append(("raw", f"the intake folder {root.name}"))
        # A declared surface that is not indexed is still a place a page can be.
        # The pages of a sensitive one are never read, only their file names.
        sensitive: set[str] = set()
        for surface in storage.declared_surfaces(raw.parent, config):
            root = surface.root
            if root == wiki or wiki in root.parents:
                continue
            name = next((n for n, r in roots.items() if r == root), f"surface-{surface.name}")
            if surface.sensitive:
                sensitive.add(name)
                if surface.made_when_used and not local.probe(root).exists:
                    continue
            if name not in roots:
                roots[name] = root
                if not _listable(root):
                    self._away.append((name, name))
        self._sensitive = sensitive
        self._records: tuple[set[str], str] | None = None
        self._roots = roots
        self._files: dict[str, list[str]] = {}
        self._listed: dict[str, float] = {}
        self._unlisted: set[str] = set()
        self._counted: dict[str, list[str]] = {}
        self._pages: tuple[dict[str, set[Path]], dict[str, set[Path]], str] | None = None
        self._fullest = _FullestCounts(raw, cache_dir)

    def note_counts(self, now: str) -> None:
        """Remember how many files each place holds (athenaeum#4304).

        Every pass that may close something calls this first, whether or not
        anything is missing: only a place once seen full can be seen half synced.
        What was listed is dropped, so a later look sees what the pass wrote.
        """
        self._note(self._roots, now)
        self._files.clear()
        self._counted.clear()

    def _note(self, names: Iterable[str], now: str) -> None:
        """Remember how many files the places called *names* hold, if they can be listed."""
        for name in names:
            root = self._roots[name]
            try:
                count = len(self.files(name)) if _listable(root) else None
            except (*_UNREADABLE, storage.AccessDenied) as exc:
                log.warning("answers: %s not counted: %s", name, type(exc).__name__)
                continue
            if count is not None and name not in self._unlisted:
                queue = name == "raw" or name.startswith("intake")
                self._fullest.note(
                    root,
                    count,
                    now,
                    names=self.files(name) if queue else None,
                    listed=self._listed.get(name, 0.0),
                )
        self._fullest.save()

    def learn_from(self, raw_block: str) -> None:
        """Take in the counts of the first sighting written in *raw_block*.

        It may be older than the kept counts, or come from another machine.
        """
        if seen := _sighting_in(raw_block):
            for name, count in _counts_in(seen).items():
                if name in self._roots:
                    self._fullest.raise_to(self._roots[name], count, seen.group("since"))
            self._fullest.save()

    def every_file(self, name: str) -> list[str]:
        """The relative paths of every file under the place called *name*."""
        if name not in self._files:
            root = self._roots.get(name)
            found: list[str] = []
            self._listed[name] = now_epoch()
            if root is not None and _listable(root):
                try:
                    listed = storage.dir_view(root).files.list(recursive=True)
                    found = [meta.key.name for meta in listed]
                except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
                    raise
                except OSError:
                    # A folder under it cannot be listed, so nothing is missing.
                    self._away.append((name, f"part of {name}"))
                    self._unlisted.add(name)
            self._files[name] = found
        return self._files[name]

    def files(self, name: str) -> list[str]:
        """:meth:`every_file`, without what comes and goes of the engine's own accord."""
        if name not in self._counted:
            found = self.every_file(name)
            if name == "raw":
                found = [f for f in found if not f.startswith(_ENGINE_FOLDERS)]
            elif name == "wiki" or name.startswith("surface"):
                found = [f for f in found if f.endswith(".md") and not f.startswith("_")]
            self._counted[name] = found
        return self._counted[name]

    def _places_of(self, pages: bool) -> list[str]:
        """The places a page, or else a note, could be."""
        if pages:
            return [n for n in self._roots if n == "wiki" or n.startswith("surface")]
        return list(self._roots)

    def _said(self, name: str) -> str:
        """The place called *name* as a reader can find it."""
        if name in ("raw", "wiki"):
            return name
        return f"{name} (the folder {self._roots[name].name})"

    def _short_since(self, first: dict[str, int], since: str) -> str:
        """Which place holds too little of what it held at *since*, or ``""``.

        *first* is what each place held then; what the engine took is not missed.
        """
        for name, held in first.items():
            root = self._roots.get(name)
            if root is None:
                if not held:
                    continue
                return f"{name} is not one of the folders any more"
            expected = held - self._fullest.taken_since(root, since)
            count = len(self.files(name))
            if count < KEPT_SHARE * expected:
                return (
                    f"{self._said(name)} holds {count} of the {expected} files expected "
                    f"there ({expected - count} missing)"
                )
        return ""

    def unclear(self, *, pages: bool) -> str:
        """Why nothing can be called missing just now, or ``""``.

        A page is looked for in the wiki and the surfaces; a note everywhere.
        """
        wanted = self._places_of(pages)
        for name in wanted:  # listing is what finds a folder that cannot be listed
            self.every_file(name)
        if away := [said for place, said in self._away if place in wanted]:
            return f"{', '.join(away)} cannot be read"
        needed = "wiki" if pages else "raw"
        if not self.files(needed) and not self._fullest.drained(self._roots[needed]):
            return f"{needed} is empty"
        for name in wanted:
            expected = self._fullest.largest(self._roots[name])
            count = len(self.files(name))
            if count < KEPT_SHARE * expected:
                return (
                    f"{self._said(name)} holds less than {KEPT_SHARE:.0%} of the {expected} "
                    f"files expected there ({expected - count} missing), and may be half "
                    f"synced; after {SHRUNK_AFTER.days} days like that it counts as whole"
                )
        return ""

    def note_state(self, refs: list[str], roots: list[Path]) -> str:
        """``""`` when every ref is absent everywhere, else why it may not be."""
        if why := self.unclear(pages=False):
            return why
        names = set()
        for ref in (Path(r.strip()) for r in refs if r.strip()):
            names.add(ref.name)
            bases = [*roots, *self.intake]
            for candidate in [ref] if ref.is_absolute() else [base / ref for base in bases]:
                if why := _path_unclear(candidate):
                    return why
        if not names:
            return "it names no file"
        wanted = names | {f".{name}.icloud" for name in names}
        for place in self._roots:
            for found in self.every_file(place):
                if place == "raw" and found.startswith(_ENGINE_FOLDERS):
                    continue
                last = found.rsplit("/", 1)[-1]
                if last in wanted or any(last.endswith(f"__{name}") for name in names):
                    return f"a file of that name is at {found}"
        return ""

    def _page_index(self) -> tuple[dict[str, set[Path]], dict[str, set[Path]], str]:
        """What every page could be found by, built once.

        ``(ids, names, why_not)``: each file stem and frontmatter ``uid`` with
        every ``-`` prefix of a stem; the slugs of stems, names and aliases, each
        with the pages that answer to it; and why a page could be among them
        unseen, or ``""``.
        """
        if self._pages is None:
            ids: dict[str, set[Path]] = {}
            names: dict[str, set[Path]] = {}
            why_not = ""
            for place in self._places_of(pages=True):
                if place in self._sensitive:
                    continue  # its records are looked up by id, see _record_ids
                view = storage.dir_view(self._roots[place])
                for found in self.files(place):
                    page = self._roots[place] / found
                    stem = Path(found).stem
                    parts = stem.split("-")
                    for n in range(1, len(parts) + 1):
                        ids.setdefault("-".join(parts[:n]), set()).add(page)
                    names.setdefault(slugify(stem), set()).add(page)
                    try:
                        raw = view.files.read(found)
                        text = None if raw is None else raw.decode("utf-8")
                    except _UNREADABLE:
                        text = None
                    if text is None or has_unreadable_frontmatter(text):
                        why_not = "a page cannot be read, and it may be that one"
                        continue
                    meta, _ = parse_frontmatter(text)
                    for uid in _uids_in(text, meta):
                        ids.setdefault(uid, set()).add(page)
                    for said in [str(meta.get("name") or ""), *aliases_of(meta)]:
                        if said:
                            names.setdefault(slugify(said), set()).add(page)
            self._pages = ids, names, why_not
        return self._pages

    def _record_ids(self) -> tuple[set[str], str]:
        """The ids on the sensitive surfaces, and why one may be missing from them.

        Read through the persisted record index. Nothing of a record is kept but
        its id, and nothing of one is shown or logged.
        """
        if self._records is None:
            ids: set[str] = set()
            unread: list[Path] = []
            why_not = ""
            cache_dir = resolve_cache_dir(self._cache_dir)
            for place in sorted(self._sensitive & set(self._roots)):
                if not self.files(place):
                    continue
                root = self._roots[place]
                try:
                    key_source = key_source_from_config(
                        self._config, self._store, cache_dir=cache_dir
                    )
                except StorageConfigError as exc:
                    log.warning("answers: sensitive records not looked up: %s", exc)
                    why_not = f"the erasure key source is not usable ({exc})"
                    break
                index, _ = load_with_stats(
                    root,
                    cache_dir,
                    key_source=key_source,
                    uid_only=True,
                    skipped=lambda path, _exc: unread.append(path),
                )
                known: set[str] = set()
                for uid in index.uids():
                    ids.add(uid)
                    # A number may be a uid written with a leading zero.
                    if not uid.isdigit():
                        known.update(str(p) for p in index.all_by_uid(uid))
                view = storage.dir_view(root)
                for found in self.files(place):
                    stem = Path(found).stem
                    parts = stem.split("-")
                    ids.update("-".join(parts[:n]) for n in range(1, len(parts) + 1))
                    if str(root / found) in known:
                        continue
                    try:
                        raw = view.files.read(found)
                        text = None if raw is None else raw.decode("utf-8")
                    except _UNREADABLE:
                        text = None
                    meta = {} if text is None else parse_frontmatter(text)[0]
                    # An empty record, or one with no front matter, may be half synced.
                    if not meta or has_unreadable_frontmatter(text or ""):
                        why_not = f"a record on {place} cannot be read, and it may be that one"
                        continue
                    ids.update(_uids_in(text or "", meta))
            if unread:
                why_not = "a sensitive record cannot be read, and it may be that one"
            self._records = ids, why_not
        return self._records

    def holds_pages_at(self, path: Path) -> bool:
        """Whether *path* lies in the wiki or a surface."""
        return any(self._roots[n] in path.parents for n in self._places_of(pages=True))

    def source_state(self, path: Path, *, ignore: Collection[Path] = ()) -> str:
        """``""`` when the file at *path* is gone, else why it may not be.

        A page is judged as :meth:`page_state` judges it, anything else as
        :meth:`note_state` does. *ignore* names pages known to be others.
        """
        if not self.holds_pages_at(path):
            return self.note_state([str(path)], [])
        return _path_unclear(path) or self.page_state(path.stem, ignore=ignore)

    def page_state(self, wanted: str, *, ignore: Collection[Path] = ()) -> str:
        """``""`` when no page anywhere could be *wanted* (a uid or a fold id).

        A page named in *ignore* is not taken for it.
        """
        if why := self.unclear(pages=True):
            return why
        split = _UID_SLUG_RE.match(wanted)
        uid = split.group("uid") if split else wanted
        slugs = {slugify(wanted), slugify(split.group("rest"))} if split else {slugify(wanted)}
        ids, names, why_not = self._page_index()
        others = set(ignore)
        if ids.get(uid, set()) - others:
            return f"a page of id {uid} may be it"
        if any(names.get(slug, set()) - others for slug in slugs):
            return "a page still answers to its name"
        if why_not or not any(self.files(n) for n in self._sensitive & set(self._roots)):
            return why_not
        # A sensitive record is found by its id only, so only an id can rule it out.
        if not (split or _UID_ONLY_RE.match(wanted)):
            return "a sensitive surface holds records, and it names no id to look for"
        record_ids, why_not = self._record_ids()
        return f"a record of id {uid} may be it" if uid in record_ids else why_not

    def judge(
        self,
        raw_block: str,
        what: str,
        unclear: Callable[[], str],
        now: str,
        *,
        pages: bool,
    ) -> tuple[bool, str]:
        """``(gone, reason)`` for *what*, given what was said before in *raw_block*.

        *unclear* says why it may not be missing (``""`` when it is); it is not
        asked within a day of the first sighting, when nothing could close yet.
        *reason* is written into the held line, or says why it is now called gone.
        """
        seen = _sighting_in(raw_block)
        age = _age(now, _when(seen.group("since"))) if seen else None
        if age is not None and age > _STALE_SIGHTING:
            seen = age = None
        if seen and age is not None and age < timedelta(hours=SIGHTING_HOURS):
            return False, _waiting(what, seen.group("since"), seen.group("counts"))
        self.learn_from(raw_block)
        self._note(self._places_of(pages), now)
        if why := unclear():
            return False, f"cannot tell whether {what} is gone: {why}"
        counts = {name: len(self.files(name)) for name in self._places_of(pages)}
        again = ""
        if seen and age is not None and (first := _counts_in(seen)):
            again = self._short_since(first, seen.group("since"))
            if not again:
                return True, f"{what} has been missing since {seen.group('since')}"
        said = ",".join(f"{name}={count}" for name, count in counts.items())
        waiting = _waiting(what, now, said)
        return False, f"{waiting}; the wait began again: {again}" if again else waiting


def _digest(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def _removed_from(place: Path, since: float, cache_dir: Path | None) -> set[str]:
    """The digest of each file under *place* the engine removed from *since* on."""
    try:
        removed = storage.removed_paths(since, cache_dir=cache_dir)
        roots = {f"{place}/", f"{local.probe(place).resolved}/"}
    except (OSError, local.LocalRefusal) as exc:
        log.warning("answers: what was removed cannot be read: %s", type(exc).__name__)
        return set()
    return {_digest(path[len(r) :]) for path in removed for r in roots if path.startswith(r)}


def _taken_in(record: dict[str, Any]) -> list[tuple[str, int]]:
    """When and how many files were taken, as *record* says; damaged entries left out."""
    taken = record.get("taken")
    return [
        (entry[0], entry[1])
        for entry in (taken if isinstance(taken, list) else ())
        if isinstance(entry, list)
        and len(entry) == 2
        and isinstance(entry[0], str)
        and type(entry[1]) is int
    ]


def _waiting(what: str, since: str, counts: str) -> str:
    return (
        f"{what} is not found; seen missing since {since} (files {counts}); closed if "
        f"still missing after {SIGHTING_HOURS} hours"
    )


def _sighting_in(raw_block: str) -> re.Match[str] | None:
    """The first sighting written in the held line of *raw_block*."""
    held = [line for line in raw_block.splitlines() if line.startswith("**Write-back**: held")]
    return _SIGHTING_RE.search("\n".join(held))


def _counts_in(seen: re.Match[str]) -> dict[str, int]:
    """The file counts a sighting names; ``{}`` when they are not as written."""
    counts = {}
    for part in seen.group("counts").split(","):
        name, _, count = part.partition("=")
        if not (count.isascii() and count.isdigit()):
            return {}
        counts[name] = int(count)
    return counts


def _age(now: str, since: datetime | None) -> timedelta | None:
    """How long before *now* *since* was; ``None`` when either is no time."""
    at = _when(now)
    if at is None or since is None or (at.tzinfo is None) != (since.tzinfo is None):
        return None
    return at - since


def _when(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _uids_in(text: str, meta: dict[str, Any]) -> set[str]:
    """The uid of a page, as YAML reads it and as it is written."""
    found = {str(meta.get("uid") or "").strip()}
    if written := _RAW_UID_RE.search(text):
        found.add(written.group("uid"))
    return found - {""}


def _listable(root: Path) -> bool:
    try:
        return local.probe(root, listable=True).listable is True
    except (local.LocalRefusal, storage.AccessDenied, storage.BackendKeyError):
        raise
    except OSError:
        return False


def _path_unclear(path: Path) -> str:
    """Why *path* cannot be called absent, or ``""``."""
    try:
        if "\0" in str(path):
            return "it names a file the system cannot hold"
        for part in [path, *path.parents]:
            seen = local.probe(part)
            if seen.is_symlink and not seen.exists:
                return f"{part.name} is a link that leads nowhere"
        if local.probe(path).exists:
            return f"{path.name} is there"
        folder = path.parent
        while not local.probe(folder).exists and folder != folder.parent:
            folder = folder.parent
        if not _listable(folder):
            return f"the folder {folder.name} cannot be listed"
    except (local.LocalRefusal, storage.AccessDenied, storage.BackendKeyError):
        raise
    except OSError:
        return f"{path.name} cannot be looked at"
    return ""
