# SPDX-License-Identifier: Apache-2.0
"""Where the attribution files are kept, and moving old ones there.

The attribution files are the key that protects the hashes of contact values, the parked
values themselves, and the ledgers beside them (:mod:`athenaeum.pii_attribution` writes
and reads all of them). They are private: they never belong in ``wiki/``, which is
indexed, recalled and committed.

:func:`attribution_place` answers where they go: the location ``storage.mapping.pii``
names, or the built-in ``excluded`` location when that would be ``wiki/``. Only these
files fall back. The contact *records* of an unmapped ``pii`` class still resolve to
``wiki/``, because every guard that refuses to write until the operator maps ``pii``
(:func:`athenaeum.pii.is_pii_class_excluded`) relies on it.

Nobody chose the fallback, so its attribution files are left out of commits
(:mod:`athenaeum.storage.keep_local`). A location the operator chose is committed as
before.

Files that an earlier version left in ``wiki/`` are moved by the same call, before a key
could be minted beside them. The move copies, then erases the source, one file at a time
with the key first, so a crash leaves each file in at least one of the two places and the
next call finishes. It never overwrites: a file that differs from the one already in the
private location is kept beside it under another name.

Every function takes the *surface_class* whose location holds the contacts (the
``storage.mapping`` key ``"pii"``): the storage package names no class of its own.

Layering: tier 3, storage group.
"""

from __future__ import annotations

import fcntl
import logging
import os
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.config_core import ConfigFileError, UnusableConfig
from athenaeum.storage import keep_local, local
from athenaeum.storage.attribution_key import KEY_NAME, AttributionKeyError
from athenaeum.storage.backend import BackendKeyError, ConflictError
from athenaeum.storage.backends.git import has_repository, repository
from athenaeum.storage.backends.gitexec import HistoryError
from athenaeum.storage.config_file import require_usable_config_file
from athenaeum.storage.facade import AccessDenied, StorageFacade
from athenaeum.storage.filestore import atomic_write_bytes
from athenaeum.storage.loading import load_config
from athenaeum.storage.paths import is_within_path
from athenaeum.storage.place import Destination, location_destination, record_destination
from athenaeum.storage.presence import why_away
from athenaeum.storage.routing import EXCLUDED, available_adapters, chosen_private_root
from athenaeum.storage.wiki_dir import (
    append_file,
    dir_view,
    erase_file,
    in_memory,
    read_file,
    remove_file,
)

__all__ = [
    "ATTRIBUTION_LEDGERS",
    "AttributionFiles",
    "AttributionKeyError",
    "attribution_place",
    "attribution_roots_for_read",
    "describe_attribution_files",
    "mark",
    "mark_cards",
    "move_old_attribution_files",
    "own_config",
    "settle_cards",
    "unmark",
]

log = logging.getLogger(__name__)

_FOLDER = keep_local.FOLDER

#: The attribution ledgers, one JSON row a line, beside the ``_attribution/`` folder.
ATTRIBUTION_LEDGERS = keep_local.LEDGERS

_MOVE_ERRORS = (OSError, BackendKeyError, ConflictError, local.LocalRefusal, UnicodeDecodeError)
_MAX_ATTEMPTS = 100
#: How long a move waits for another process that is moving the same file.
_LOCK_SECONDS = 30.0


def _same(one: Path, other: Path) -> bool:
    return local.probe(one).resolved == local.probe(other).resolved


def _root(place: Destination | Path) -> Path:
    return place.root if isinstance(place, Destination) else Path(place)


def own_config(store: StorageFacade) -> dict[str, Any]:
    """The configuration in *store*'s own file, for a caller that carries none."""
    return load_config(store.directory(), enforce_spend_ledger=False)


def _configured(
    store: StorageFacade, config: dict[str, Any] | None, surface_class: str
) -> tuple[Destination, bool]:
    """``(place, whether it is the fallback)`` for *store*.

    With no *config* (``None`` or empty; a loaded one always holds the defaults) the
    store's own file answers: a caller that carries no configuration must not put a second
    key beside the one a mapped store already has.
    """
    settings = config or own_config(store)
    place = record_destination(store, settings, page_type=surface_class)
    chosen = chosen_private_root(settings, store.directory(), surface_class=surface_class)
    if chosen is not None:
        return place, False
    return location_destination(store, settings, location=EXCLUDED.name), True


def _require_settings(store: StorageFacade, config: dict[str, Any] | None) -> None:
    """Refuse to say where the files belong from defaults that stand in for the settings."""
    if isinstance(config, UnusableConfig):
        raise ConfigFileError(config.reason)
    require_usable_config_file(store.directory())


def mark(folder: Path) -> None:
    """Keep the attribution files of *folder* out of commits. Idempotent.

    An ignore file somebody else wrote keeps its lines; one this makes ignores itself.
    """

    def marked(text: str | None) -> str | None:
        if keep_local.MARK in (text or "").splitlines():
            return text
        lines = [keep_local.MARK, *keep_local.PATTERNS]
        if text is None:
            lines.append(keep_local.OWN_FILE_PATTERN)
        before = text or ""
        if before and not before.endswith("\n"):
            before += "\n"
        return before + "\n".join(lines) + "\n"

    _rewrite(folder, marked)


def unmark(folder: Path) -> None:
    """Undo :func:`mark`, for a folder the operator has since chosen. Idempotent."""

    def unmarked(text: str | None) -> str | None:
        lines = (text or "").splitlines()
        if keep_local.MARK not in lines:
            return text
        ours = (*keep_local.PATTERNS, keep_local.OWN_FILE_PATTERN)
        at = end = lines.index(keep_local.MARK)
        end += 1
        while end < len(lines) and lines[end] in ours:
            end += 1
        kept = lines[:at] + lines[end:]
        return "\n".join(kept) + "\n" if kept else None

    _rewrite(folder, unmarked)


def mark_cards(folder: Path, name: str) -> None:
    """Keep the withheld values of the rule *name* in *folder* out of a commit made by hand.
    Idempotent. The user's own files beside them are not listed."""
    _rewrite(folder, lambda text: _with_cards(text, {name}, lambda _name: True))


def settle_cards(folder: Path) -> None:
    """List in the ignore file of *folder* the withheld values that stay out of commits, and
    no others: a setting may have chosen the folder for some since, or stopped to."""
    if in_memory(folder):
        return

    def held(name: str) -> bool:
        return keep_local.cards_held(folder, name)

    there = {name for name in keep_local.card_names(folder) if held(name)}
    _rewrite(folder, lambda text: _with_cards(text, there, held))


def _with_cards(
    text: str | None, wanted: set[str], keep: Callable[[str], bool]
) -> str | None:
    """*text* with one block for each name in *wanted*, and without the blocks of names that
    *keep* refuses. Every line that is not in a block stays as it is."""
    lines = (text or "").split("\n")
    if not lines[-1]:
        lines.pop()
    kept: list[str] = []
    listed: set[str] = set()
    missing = set(wanted)
    at = 0
    while at < len(lines):
        below = lines[at + 1] if at + 1 < len(lines) else ""
        name = below.split("/")[2] if below.count("/") == 3 else ""
        patterns = keep_local.card_patterns(name)
        if lines[at] != keep_local.CARDS_MARK or below not in patterns:
            kept.append(lines[at])
            at += 1
            continue
        end = at + 1
        for pattern in patterns:  # somebody may have taken one out
            end += end < len(lines) and lines[end] == pattern
        if keep(name) and name not in listed:
            if end - at > len(patterns):
                kept += lines[at:end]
                listed.add(name)
            else:
                missing.add(name)
        at = end
    for name in sorted(missing - listed):
        kept += [keep_local.CARDS_MARK, *keep_local.card_patterns(name)]
    if kept == lines:
        return text
    return "\n".join(kept) + "\n" if kept else None


def _rewrite(folder: Path, change: Callable[[str | None], str | None]) -> None:
    """Replace the ignore file of *folder* with what *change* makes of its text (``None``:
    no file). A plain write: the file is git's, not store content, and what two processes
    make of it at once is the same."""
    if in_memory(folder):
        return  # nothing git could commit
    text = keep_local.ignore_text(folder)
    new = change(text)
    if new == text:
        return
    if new is None:
        (folder / keep_local.IGNORE_FILE).unlink(missing_ok=True)
    else:
        atomic_write_bytes(folder / keep_local.IGNORE_FILE, keep_local.ignore_bytes(new))


def attribution_place(
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    surface_class: str,
    given: Destination | Path | None = None,
) -> Destination | Path:
    """Where *store*'s attribution files are, with every old one moved there.

    *given* is the contacts location a caller already resolved, or a folder an operator
    named (``--contacts-root``). A folder that is neither the store's own contacts location
    nor its ``wiki/`` is answered as it is, and nothing is moved into it.

    A file that cannot be moved is reported in the log and left where it is: it stays out
    of commits there too, and the next call tries again. A key is the exception: with none
    in the new place yet the caller would make a second one, so
    :class:`AttributionKeyError` is raised.
    """
    _require_settings(store, config)
    place, fallback = _configured(store, config, surface_class)
    wiki = store.directory("wiki")
    if given is not None and not _same(_root(given), wiki):
        if not _same(_root(given), place.root):
            return given
    home = store.directory()
    if why_away(home, config or own_config(store), place.location, cache_dir=store._cache_dir):
        return place  # nothing is written or moved there now (athenaeum#4580)
    try:
        if fallback:
            mark(place.root)  # before anything private is written there
        elif keep_local.is_marked(place.root):
            unmark(place.root)  # the operator has chosen it since
    except OSError as exc:
        _warn_ignore_file(place.root, exc)
    for source in _old_roots(store, place.root):
        _move(source, place.root)
    stuck = [folder for folder in _old_places(store, place.root) if _has_key(folder)]
    if stuck and not _has_key(place.root):
        raise AttributionKeyError(
            stuck[0] / KEY_NAME, f"it could not be moved to {place.root}, where it belongs"
        )
    return place


def _warn_ignore_file(folder: Path, exc: OSError) -> None:
    log.warning(
        "attribution files: %s could not be changed (%s), so a commit made by hand may "
        "not treat the files in that folder as it should",
        folder / keep_local.IGNORE_FILE,
        type(exc).__name__,
    )


def move_old_attribution_files(
    store: StorageFacade, config: dict[str, Any] | None, surface_class: str
) -> None:
    """:func:`attribution_place` for a run about to commit, and after a sync: does nothing,
    and writes nothing, when no old file is there and the ignore file is as it should be.
    The lines for withheld values (:func:`settle_cards`) are put right by the same call."""
    fallback_root = EXCLUDED.resolve_root(store.directory())
    try:
        settle_cards(fallback_root)
    except OSError as exc:
        _warn_ignore_file(fallback_root, exc)
    place, fallback = _configured(store, config, surface_class)
    marked = keep_local.is_marked(place.root)
    unmarked = fallback and not marked and bool(_names(place.root))
    chosen_since = marked and not fallback  # its lines go before the first commit
    if unmarked or chosen_since or _old_places(store, place.root):
        attribution_place(store, config, surface_class=surface_class)


def _old_places(store: StorageFacade, root: Path) -> list[Path]:
    """The folders other than *root* where attribution files of *store* could be: ``wiki/``,
    and the fallback (the operator chose another place since). Looks without listing, so a
    caller with no right on a location in other use is not refused for asking."""
    fallback = EXCLUDED.resolve_root(store.directory())
    old = [store.directory("wiki")]
    if not _same(fallback, root):
        old.append(fallback)
    return [
        folder
        for folder in old
        if any(_there(folder, name) for name in (_FOLDER, *ATTRIBUTION_LEDGERS))
    ]


def _there(folder: Path, name: str) -> bool:
    if in_memory(folder):
        return True  # only a listing can say
    return local.probe(folder / name).exists


def _has_key(folder: Path) -> bool:
    if in_memory(folder):
        return dir_view(folder).files.meta(KEY_NAME) is not None
    return local.probe(folder / KEY_NAME).exists


def _old_roots(store: StorageFacade, root: Path) -> list[Path]:
    """The folders of :func:`_old_places` that hold files this caller may see."""
    found = []
    for folder in _old_places(store, root):
        try:
            if _names(folder):
                found.append(folder)
        except AccessDenied as exc:
            log.warning("attribution files: those in %s were left there (%s)", folder, exc)
    return found


def _names(folder: Path) -> list[str]:
    """The attribution files under *folder*, the key first."""
    if not local.probe(folder).is_dir:
        return []
    files = dir_view(folder).files
    listed = [meta.key.name for meta in files.list(f"{_FOLDER}/")]
    return sorted(listed) + [name for name in ATTRIBUTION_LEDGERS if files.meta(name) is not None]


def attribution_roots_for_read(
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    surface_class: str,
    given: Destination | Path | None = None,
) -> list[Path]:
    """The folders to look for a parked value in, best first. Moves and writes nothing."""
    place, _fallback = _configured(store, config, surface_class)
    if given is not None and not _same(_root(given), store.directory("wiki")):
        if not _same(_root(given), place.root):
            return [_root(given)]
    old = _old_roots(store, place.root)
    return [place.root, *old] if local.probe(place.root).is_dir or not old else old


def _move(source: Path, root: Path) -> None:
    moved = 0
    for name in _names(source):
        try:
            with _alone_with(source / name) as there:
                if not there:
                    continue  # another process moved it
                step = _add_rows if name in ATTRIBUTION_LEDGERS else _copy
                kept_as = step(source, root, name)
                _remove(source / name)
        except _MOVE_ERRORS as exc:
            log.warning(
                "attribution files: one file could not be moved from %s to %s (%s); it stays "
                "there, out of commits, and is moved on the next run",
                source,
                root,
                type(exc).__name__,
            )
            continue
        moved += 1
        if kept_as != name:
            log.warning(
                "attribution files: %s already held a different file, which stays in use; "
                "the one from %s is kept beside it as %s",
                root,
                source,
                Path(kept_as).name if kept_as.startswith(f"{_FOLDER}/_key") else "another name",
            )
    if moved:
        log.info("attribution files: moved %d file(s) from %s to %s", moved, source, root)
    view = dir_view(source)
    for folder in (f"{_FOLDER}/suspects", _FOLDER):
        try:
            view.remove_empty_dir(folder)
        except _MOVE_ERRORS:
            pass  # something is still in it


@contextmanager
def _alone_with(path: Path) -> Iterator[bool]:
    """Hold *path* against another process that moves it or appends to it; ``False`` when
    it is gone by then.

    Two movers that both read a ledger before either wrote would each add its rows. The
    lock is on the file being moved, which is the one an append takes too, so no row is
    added between the copy and the removal.
    """
    if in_memory(path.parent):
        yield True
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        yield False
        return
    try:
        deadline = time.monotonic() + _LOCK_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path} is in use") from None
                time.sleep(0.01)
        try:
            there = os.path.samestat(os.fstat(fd), os.stat(path))
        except FileNotFoundError:
            there = False
        yield there
    finally:
        os.close(fd)  # and with it the lock


def _remove(path: Path) -> None:
    """Erase *path*, leaving no undo copy: the bytes are private. A caller who may write
    but not erase deletes it instead, with the copy a delete keeps for a while."""
    try:
        erase_file(path)
    except PermissionError:
        remove_file(path)


def _copy(source: Path, root: Path, name: str) -> str:
    """Copy *name* to *root* without replacing anything; the name it has there."""
    data = read_file(source / name)
    if data is None:
        return name  # another process moved it
    files = dir_view(root).files
    stem, dot, suffix = name, "", ""
    if name.endswith(".md"):
        stem, dot, suffix = name[: -len(".md")], ".", "md"
    for attempt in range(_MAX_ATTEMPTS):
        extra = "" if attempt == 0 else f".from-{source.name}"
        extra += f"-{attempt}" if attempt > 1 else ""
        target = f"{stem}{extra}{dot}{suffix}"
        present = files.read(target)
        if present is None:
            try:
                files.put(target, data, expect=None, mode=0o600)
            except ConflictError:
                present = files.read(target)  # another process wrote it first
            else:
                present = data
        if present == data:
            return target
    raise ConflictError(f"no free name for an attribution file in {root}")


def _add_rows(source: Path, root: Path, name: str) -> str:
    """Append the rows of the ledger *name* that *root*'s copy lacks; *name*."""
    old = read_file(source / name) or b""
    present = set((read_file(root / name) or b"").splitlines())
    missing = [row for row in old.splitlines() if row.strip() and row not in present]
    if missing:
        append_file(
            root / name, b"\n".join(missing) + b"\n", mode=0o600, whole_lines=True
        )
    return name


@dataclass(frozen=True)
class AttributionFiles:
    """What :func:`describe_attribution_files` found. Counts and folders, never a value."""

    root: Path
    #: Nobody configured a private location, so the files stay out of commits.
    fallback: bool
    #: Attribution files in :attr:`root`.
    files: int
    #: Attribution files still in ``wiki/``.
    in_wiki: int
    #: Keys kept beside the one in use because they differed from it.
    kept_keys: int
    #: Attribution paths under ``wiki/`` that some commit holds.
    in_history: int
    #: Attribution files in the fallback that git already tracks.
    tracked: int
    #: Attribution paths under the fallback that some commit holds.
    fallback_in_history: int
    #: The fallback's ignore file is in place, so a commit made by hand leaves them out too.
    ignored: bool
    #: A chosen place that lies in the store's own repository: every commit includes it.
    committed: bool
    #: The folder in ``excluded`` for withheld values.
    cards_root: Path
    #: Files of withheld values (:mod:`athenaeum.storage.withheld`) in ``excluded`` that
    #: stay out of commits, those of them git already tracks, and those some commit holds.
    cards: int = 0
    cards_tracked: int = 0
    cards_in_history: int = 0
    #: Folders whose git could not be read, so the counts from git may be short.
    git_unread: tuple[Path, ...] = ()
    #: ``(ignore file, count)``: private files in a place the settings chose that git
    #: ignores, so no commit includes them.
    skipped: tuple[tuple[Path, int], ...] = ()
    #: Folders whose repository is a shallow clone, so older commits were not looked at.
    shallow: tuple[Path, ...] = ()


def describe_attribution_files(
    store: StorageFacade, config: dict[str, Any] | None, surface_class: str
) -> AttributionFiles:
    """Where the attribution files are and what git holds of them. Changes nothing."""
    _require_settings(store, config)
    place, fallback = _configured(store, config, surface_class)
    wiki = store.directory("wiki")
    names = _names(place.root)
    in_history = tracked = fallback_in_history = 0
    cards_tracked = cards_in_history = 0
    under = f"{EXCLUDED.surface_root}/"
    unread: list[Path] = []
    shallow: list[Path] = []
    for folder in dict.fromkeys((wiki, store.directory())):
        if not has_repository(folder):
            continue
        try:
            repo = repository(folder)
            if repo is None or not is_within_path(repo.root, folder):
                unread.append(folder)
                continue
            repo.committed_files()  # raises when HEAD cannot be read
            if repo.is_shallow():
                shallow.append(folder)
            prefix = "" if folder == wiki else "wiki/"
            at, withheld = f"{prefix}{_FOLDER}", f"{under}{keep_local.CARDS_FOLDER}/"
            kept = f"{EXCLUDED.surface_root}/{_FOLDER}"
            # Every commit is walked for this, so it is asked once (athenaeum#4575).
            wanted = [at] if folder == wiki else [at, withheld, *([kept] if fallback else [])]
            added = repo.added_paths(*(f":(icase){start}*" for start in wanted))

            def below(start: str, added: list[str] = added) -> list[str]:
                return [path for path in added if path.casefold().startswith(start.casefold())]

            in_history += len(below(at))
            if folder != wiki:
                cards_tracked = len(_cards(store.directory(), repo.tracked_paths()))
                cards_in_history = len(_cards(store.directory(), below(withheld)))
            if fallback and folder != wiki:
                tracked = sum(
                    1
                    for path in keep_local.held_paths(store.directory(), repo.tracked_paths())
                    if path.casefold().startswith(under) and not keep_local.is_card_path(path)
                )
                fallback_in_history = len(
                    keep_local.held_paths(store.directory(), below(kept))
                )
        except AccessDenied:
            raise
        except (HistoryError, OSError):
            unread.append(folder)
    skipped, unasked = _skipped(store, config or own_config(store), place.root, fallback)
    unread += [folder for folder in unasked if folder not in unread]
    return AttributionFiles(
        root=place.root,
        fallback=fallback,
        files=len(names),
        in_wiki=len(_names(wiki)),
        kept_keys=sum(1 for name in names if name.startswith(f"{_FOLDER}/_key.from-")),
        in_history=in_history,
        tracked=tracked,
        fallback_in_history=fallback_in_history,
        ignored=keep_local.is_marked(place.root),
        committed=not fallback
        and has_repository(store.directory())
        and not has_repository(place.root)
        and is_within_path(place.root, store.directory()),
        cards_root=EXCLUDED.resolve_root(store.directory()) / keep_local.CARDS_FOLDER,
        cards=len(_cards(store.directory(), keep_local.files_in(store.directory()))),
        cards_tracked=cards_tracked,
        cards_in_history=cards_in_history,
        git_unread=tuple(unread),
        skipped=skipped,
        shallow=tuple(shallow),
    )


def _to_be_committed(
    store: StorageFacade, config: dict[str, Any], root: Path, fallback: bool
) -> dict[Path, list[Path]]:
    """The private files athenaeum writes that no hold keeps out of its commits, by the
    folder they are in: the attribution files of a chosen *root*, and the cards of every
    name the settings chose a place for."""
    found: dict[Path, list[Path]] = {}
    if not fallback and not in_memory(root):
        # the contact records themselves are in the place the settings chose too
        records = [root / m.key.name for m in dir_view(root).pages.list(hidden=True)]
        found[root] = [*(root / name for name in _names(root)), *records]
    folders = [EXCLUDED.resolve_root(store.directory())]
    folders += [
        adapter.resolve_root(store.directory())
        for adapter in available_adapters(config).values()
        if adapter.sensitive and not adapter.corpus_policy.in_corpus
    ]
    for folder in {local.probe(each).resolved: each for each in folders}.values():
        for name in keep_local.card_names(folder):
            if keep_local.cards_held(folder, name):
                continue
            cards = folder / keep_local.CARDS_FOLDER / name
            found.setdefault(folder, []).extend(
                Path(directory) / file
                for directory, _dirs, files in os.walk(cards)
                for file in files
                if keep_local.is_card_file(file)
            )
    return {folder: files for folder, files in found.items() if files}


def _skipped(
    store: StorageFacade, config: dict[str, Any], root: Path, fallback: bool
) -> tuple[tuple[tuple[Path, int], ...], list[Path]]:
    """``((ignore file, count), ...)`` of :func:`_to_be_committed` that git ignores, and the
    folders git could not be asked about."""
    counts: dict[Path, int] = {}
    unasked: list[Path] = []
    mine = store.directory()
    for folder, files in _to_be_committed(store, config, root, fallback).items():
        try:
            # A location may be a link into another repository: ask where it leads.
            there = local.probe(folder).resolved
            # athenaeum commits into the store's repository, or the location's own.
            holder = next((p for p in (there, *there.parents) if has_repository(p)), None)
            if holder is None or not (is_within_path(mine, holder) or _one_place(holder, there)):
                continue
            repo = repository(there)
            if repo is None or not _one_place(repo.root, holder):
                unasked.append(folder)
                continue
            inside = [there / file.relative_to(folder) for file in files]
            for source in repo.ignored_by(inside).values():
                counts[source] = counts.get(source, 0) + 1
        except AccessDenied:
            raise
        except (HistoryError, OSError, ValueError):
            unasked.append(folder)
    return tuple(sorted(counts.items())), unasked


def _one_place(one: Path, other: Path) -> bool:
    return is_within_path(one, other) and is_within_path(other, one)


def _cards(root: Path, listed: Iterable[str]) -> list[str]:
    """The paths in *listed* of withheld values that stay out of the commits of *root*. The
    index of a folder holds no value."""
    values = [
        rel
        for rel in listed
        if keep_local.is_card_path(rel)
        and not rel.rsplit("/", 1)[-1].lstrip(".").casefold().startswith("_index.jsonl")
    ]
    return keep_local.held_paths(root, values)
