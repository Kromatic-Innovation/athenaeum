# SPDX-License-Identifier: Apache-2.0
"""Which raw files a caller of the server is shown (athenaeum#4486).

``recall`` and the listing of entities also find raw files: memory files, and notes that wait
to be compiled. One that a privacy rule for whole pages picks, or whose type is kept outside
the index (athenaeum#3174), is shown to those who may read the store it belongs in, as its
page would be. Its readers ask here before they rank, count or cut anything.

Under ``privacy.labels`` with an order (athenaeum#4490), a file stricter than text with no
label, or whose label cannot be told, or that waits for the private location, is shown to those
who may read ``private_part.store``. A page rule that picks the file comes first.

What the decision needs from a file is saved with the search index, by the file's stamp
(:func:`save_raw_labels`). It is not the answer: who asks is not in it.

A raw file that says no label is shown, also while a rule for a label keeps it out of commits
because its page may turn out to be private, as long as this machine has the list of what its
runs found. Once a run has found that a note is about a
private page, or needs a private store that is away, it is shown to those who may read every
private store.

Layering: tier 4, records.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import time
from collections.abc import Callable, Iterable
from importlib.metadata import version
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config_core import UnusableConfig
from athenaeum.page_labels import Labels, labels_of
from athenaeum.storage import IndexedRoot, as_indexed_surface
from athenaeum.stuck_ledger import (
    has_private_list,
    load_stuck_ledger,
    notes_about_private_pages,
    notes_not_placed,
)

__all__ = ["raw_files_shown", "save_raw_labels"]

log = logging.getLogger(__name__)

#: The file kind of the saved labels, and the version of its layout.
_SAVED_KIND = "raw_labels"
_SAVED_FORMAT = 1

#: How much of a file is read for its frontmatter.
_HEAD_BYTES = 1 << 16


@functools.lru_cache(maxsize=1 << 16)
def _stores_of(
    path: str,
    stamp: Any,
    rules: Any,
    types: tuple[tuple[str, str], ...],
    labels: Labels | None,
    ref: str,
) -> frozenset[str] | None:
    """The private stores the file at *path*, whose stamp is *stamp*, belongs in by *rules*, by
    a type it says, of the *types* a setting keeps off the index, or by the order of *labels*;
    ``None`` when it cannot be read. *ref* is its path below the raw folder."""
    try:
        data = storage.read_file(path, _HEAD_BYTES)
        if data is not None and len(data) >= _HEAD_BYTES:
            data = storage.read_file(path)  # the frontmatter may go on, and have the label
    except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
        return None
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:  # nobody can tell what it says it is
        return frozenset({*(rule.store for rule in rules.rules), *(to for _kind, to in types)})
    picked = storage.raw_file_rules(rules, Path(path).name, text)
    said, readable = storage.raw_file_types(ref, text)
    named = {*(rule.store for rule in picked), *(to for kind, to in types if kind in said)}
    if not named and not readable:
        # It may say any type, and is kept out of commits for that when it is compiled.
        named.update(to for _kind, to in types)
    # A type or a page rule comes before the order of labels, as in the compile.
    if not named and labels is not None and labels.restricts(labels.read(text)):
        named.add(labels.store)
    return frozenset(named)


def _folders(indexed_roots: Iterable[IndexedRoot]) -> dict[str, Path]:
    return {s.prefix: s.root for s in map(as_indexed_surface, indexed_roots) if s.intake}


def _settings(config: dict[str, Any] | None) -> tuple[Any, tuple[Any, ...], Labels | None, bool]:
    """``(page rules, types off the index, order of labels, whether the order can be read)``."""
    rules = storage.label_rules(config)
    try:
        labels, told = labels_of(config), True
    except storage.StorageConfigError:
        labels, told = None, False
    try:
        types = tuple(sorted(storage.types_off_the_index(config).items()))
    except storage.StorageConfigError:
        types = ()  # settings that cannot be read are reported elsewhere
    return rules, types, labels, told


def _fingerprint(rules: Any, types: tuple[Any, ...], labels: Labels | None) -> str:
    """What the saved stores of a file depend on, besides the file: the settings, and the
    version of athenaeum that read it."""
    said = repr((version("athenaeum"), rules, types, labels))
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


def _stamp_key(stamp: Any) -> list[int] | None:
    """*stamp* as it is saved: ``[mtime_ns, ctime_ns, size, inode]``."""
    if isinstance(stamp, storage.Stamp):
        return [stamp.mtime_ns, stamp.ctime_ns, stamp.size, stamp.ino]
    return list(stamp) if isinstance(stamp, tuple) else None


def _load_saved(cache_dir: Path, fingerprint: str) -> dict[str, Any]:
    """The saved entries made with these settings; ``{}`` when there are none to trust."""
    try:
        found = storage.local.state(_SAVED_KIND, cache_dir=cache_dir).get()
    except (OSError, ValueError, RecursionError, storage.local.LocalRefusal):
        return {}
    value = found.value if found is not None else None
    if not isinstance(value, dict) or value.get("format") != _SAVED_FORMAT:
        return {}
    files = value.get("files")
    return files if value.get("settings") == fingerprint and isinstance(files, dict) else {}


def _saved_stores(entry: Any, key: list[int] | None) -> frozenset[str] | None:
    """The stores a saved *entry* gives for the file with the stamp *key*, else ``None``."""
    if key is None or not isinstance(entry, dict) or entry.get("stamp") != key:
        return None
    stores = entry.get("stores")
    if not isinstance(stores, list) or not all(isinstance(s, str) for s in stores):
        return None
    return frozenset(stores)


def save_raw_labels(
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot] | None,
    cache_dir: Path,
    *,
    only_update: bool = False,
) -> None:
    """Keep with the search index what :func:`raw_files_shown` reads from each raw file, and
    the stamp of the file, so that a process that has just started reads none of those that
    did not change (athenaeum#4526). A file that did not change since the last save is not
    read. One whose time is too close to now to tell a second write apart is left out, as is
    one that cannot be read. With *only_update*, for a build that lists no folder, nothing
    is done unless there is a saved list to bring up to date. A failure is logged only."""
    if config is None or isinstance(config, UnusableConfig) or indexed_roots is None:
        return
    try:
        rules, types, labels, told = _settings(config)
        if not told or not (rules or types or labels):
            return
        fingerprint = _fingerprint(rules, types, labels)
        earlier = _load_saved(cache_dir, fingerprint)
        if only_update and not earlier:
            return
        files: dict[str, Any] = {}
        now = time.time_ns()
        for prefix, root in _folders(indexed_roots).items():
            view = storage.dir_view(root)
            if not view.present():
                continue
            stamps = view.pages.stamps(lambda *_: None, leave_out_links=True) or {}
            for rest, stamp in stamps.items():
                name, key = f"{prefix}/{rest}", _stamp_key(stamp)
                if _saved_stores(earlier.get(name), key) is not None:
                    files[name] = earlier[name]
                    continue
                if key is None or now - max(key[:2]) < storage.RACY_WINDOW_NS:
                    continue
                stores = _stores_of(str(root / rest), stamp, rules, types, labels, name)
                if stores is not None:
                    files[name] = {"stamp": key, "stores": sorted(stores)}
        if files != earlier:
            value = {"format": _SAVED_FORMAT, "settings": fingerprint, "files": files}
            storage.local.state(_SAVED_KIND, cache_dir=cache_dir).put(value, expect=storage.ANY)
    except (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal) as exc:
        log.warning("the labels of raw files were not saved (%s)", type(exc).__name__)


def raw_files_shown(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot],
    *,
    private_notes: bool = True,
    cache_dir: Path | None = None,
) -> Callable[[str], bool] | None:
    """Whether the ambient caller is shown the indexed file with a given name; ``None`` when
    no private store keeps any from them. A name outside the raw folders is always shown.
    Without *private_notes* the caller is shown none of any private store, whatever the store
    itself says: one without an ``access:`` policy refuses nobody. With *cache_dir*, a file
    that :func:`save_raw_labels` saved there with the stamp it has now is not read."""
    if isinstance(config, UnusableConfig):  # nobody knows which notes the rules keep back
        return lambda name: name.partition("/")[0] not in _folders(indexed_roots)
    rules, types, labels, told = _settings(config)
    if not told:
        return lambda name: name.partition("/")[0] not in _folders(indexed_roots)
    named = {*storage.whole_page_stores(store, config), *(to for _kind, to in types)}
    closed = {n for n in named if not private_notes or store.would_refuse_read(n)}
    label_closed = labels is not None and (
        not private_notes or store.would_refuse_read(labels.store)
    )
    if not closed and not label_closed:
        return None
    ledger = load_stuck_ledger(store)
    waiting = set(notes_about_private_pages(ledger)) if closed else set()
    # Without the list of this machine nobody knows which notes a run found to be about a
    # private page: until the next run no note is shown, only memory files are. A label is
    # read from the note itself and needs no list.
    known = not closed or has_private_list(store)
    if labels is not None and label_closed:
        closed.add(labels.store)
        waiting |= notes_not_placed(ledger)
    folders = _folders(indexed_roots)
    saved = (
        {} if cache_dir is None else _load_saved(cache_dir, _fingerprint(rules, types, labels))
    )
    once: dict[Any, Any] = {}

    @functools.cache
    def listed(prefix: str, inner: str) -> tuple[Any, Any]:
        """The files of the folder *inner* of a raw folder, and the stamps that one listing
        gives of them."""
        view = storage.dir_view(folders[prefix] / inner)
        return view.files, view.pages.stamps() or {}

    @functools.cache
    def shown(name: str) -> bool:
        prefix, _, rest = name.partition("/")
        if not rest or prefix not in folders:
            return True
        path = folders[prefix] / rest
        if f"{prefix}/{path.name}" in waiting:
            return False
        if not known and "auto-memory" not in name.split("/"):
            return False
        try:
            with storage.scan_checks(once):
                files, stamps = listed(prefix, rest.rpartition("/")[0])
                stamp = stamps.get(path.name) or files.stamp(path.name)
                stores = _saved_stores(saved.get(name), _stamp_key(stamp))
                if stores is None:
                    stores = _stores_of(str(path), stamp, rules, types, labels, name)
        except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
            return False
        return stores is not None and stores.isdisjoint(closed)

    return shown
