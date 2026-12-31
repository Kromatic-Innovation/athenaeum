# SPDX-License-Identifier: Apache-2.0
"""Config loading and entity-index loading (storage epic athenaeum#3221).

The entry points that read files on behalf of :mod:`athenaeum.config` and
:mod:`athenaeum.models` live here, so those two modules stay pure and storage
imports them one way only:

* :func:`load_config` reads ``athenaeum.yaml`` and calls
  :func:`athenaeum.config_core.parse_config`.
* :func:`load_entity_index` walks a :class:`PageLocator`'s pages and builds an
  :class:`~athenaeum.models.EntityIndex` with
  :meth:`~athenaeum.models.EntityIndex.from_page_records`.
* :class:`PageLocator` finds a page by uid or name across indexed surfaces.
* :func:`load_schema_list` reads a page through a
  :class:`~athenaeum.models.ContentReader` and hands the text to the pure parser
  :func:`~athenaeum.models.parse_schema_list` (athenaeum#3486).

Resolved lazily through :mod:`athenaeum.storage` (``from athenaeum.storage import
load_config``), which imports nothing at module scope.
"""

from __future__ import annotations

import copy
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import yaml

from athenaeum import privacy_rules
from athenaeum.config import check_extra_intake_roots
from athenaeum.config_core import UnusableConfig, config_or_stand_in, parse_config_checked
from athenaeum.models import (
    AmbiguousPageUidError,
    ContentReader,
    EntityIndex,
    PageIndexRecord,
    decode_text,
    parse_schema_list,
    underscore_segment_excluded,
)
from athenaeum.pass_memo import once
from athenaeum.privacy_rules import PrivacyRuleError
from athenaeum.spend_settings import check_spend_per_day_needs_ledger
from athenaeum.storage import paths
from athenaeum.storage.config_file import read_settings
from athenaeum.storage.rule_files import RULES_FOLDER
from athenaeum.storage.wiki_dir import dir_view, in_memory, scan_checks
from athenaeum.storage_settings import resolve_privacy_rules

__all__ = [
    "PageLocator",
    "load_config",
    "root_config",
    "entity_index_of",
    "load_entity_index",
    "load_schema_list",
]


def load_config(
    knowledge_root: Path | None = None, *, enforce_spend_ledger: bool = True
) -> dict[str, Any]:
    """Load athenaeum config from *knowledge_root*/athenaeum.yaml.

    Falls back to ``~/knowledge/athenaeum.yaml`` if *knowledge_root* is None.
    A *knowledge_root* with no such file that a live store keeps in memory has the
    configuration that store was opened with (athenaeum#3221).
    Returns defaults merged with any values found in the file. A file that is there and
    cannot be read or parsed is a warning, and the defaults come back as an
    :class:`~athenaeum.config_core.UnusableConfig`: a run, a commit and a write to the
    store refuse to go on with those. One that is not UTF-8, or holds an impossible value,
    raises :class:`~athenaeum.config_core.ConfigFileError`. Raises
    :class:`~athenaeum.config_core.StorageConfigError` for a configured absolute
    ``recall.extra_intake_roots`` entry that is missing or is not a directory
    (athenaeum#3544), and for a per-day spending limit set while
    ``spend.ledger_enabled`` is false (athenaeum#3373). ``athenaeum doctor`` passes
    ``enforce_spend_ledger=False`` so it can report that case instead of stopping.
    Each ``privacy-rules/*.yaml`` file is added to ``privacy.rules``, and a bad
    privacy rule raises :class:`~athenaeum.privacy_rules.PrivacyRuleError`
    (athenaeum#3998).
    """
    if knowledge_root is None:
        knowledge_root = Path.home() / "knowledge"

    text, unread = read_settings(knowledge_root)
    from_memory = False
    if text is None:
        # athenaeum#3221: the root of a store kept in memory holds no file; its
        # configuration is the one the live store was opened with.
        facade = sys.modules.get("athenaeum.storage.facade")
        opened_with = None if facade is None else facade._memory_config(knowledge_root)
        if opened_with is not None:
            text, unread = yaml.safe_dump(opened_with, sort_keys=False), None
            from_memory = True

    # One answer pass reads the same file many times over.
    config, why = copy.deepcopy(
        once(
            ("config", str(knowledge_root), text),
            lambda: parse_config_checked(text, knowledge_root),
        )
    )
    config = config_or_stand_in(knowledge_root, config, unread or why)
    check_extra_intake_roots(config)
    # A memory-kept configuration was merged when its store was opened. Beside settings that
    # cannot be used the rules may name a location nobody knows: the settings are the reason.
    if not from_memory and not isinstance(config, UnusableConfig):
        _merge_rule_files(config, knowledge_root)
    if resolve_privacy_rules(config) is not None:
        # Parses every rule, so a malformed one is refused here. The checks that
        # need storage locations are made by ``configured_routes``.
        privacy_rules.page_rules(config)
        privacy_rules.warn_rules_without_detectors(config)
    if enforce_spend_ledger:
        check_spend_per_day_needs_ledger(config)
    return config


def _read_rule_file(path: Path, name: str) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PrivacyRuleError(
            f"{name} could not be read ({type(exc).__name__}). Fix or remove the file; "
            "nothing was written."
        ) from exc


def _is_note(name: str) -> bool:
    """Whether *name* is plainly not a rule.

    A hidden file, what an editor or the Finder leaves behind (``name~``,
    ``#name#``, a name of digits only, ``Icon``), or a README that is not YAML.
    """
    return (
        name.startswith(".")
        or name.endswith("~")
        or (len(name) > 1 and name.startswith("#") and name.endswith("#"))
        or (name.isascii() and name.isdigit())
        or name == "Icon\r"
        or (name.upper().startswith("README") and not name.lower().endswith((".yaml", ".yml")))
    )


def _not_a_rule(folder: Path, path: Path, why: str) -> PrivacyRuleError:
    return PrivacyRuleError(
        f"{RULES_FOLDER}/{path.relative_to(folder).as_posix()} {why}, so it would not be "
        f"read as a rule. Put each rule in a .yaml or .yml file directly in "
        f"{RULES_FOLDER}/, or move it out of that folder."
    )


def _rule_paths(folder: Path) -> list[Path]:
    """The rule files of *folder*; refuse anything that could be a rule nobody reads."""

    def stop(exc: OSError) -> None:
        raise exc

    found: list[Path] = []
    for path in sorted(folder.iterdir()):
        if path.name.startswith("."):
            continue
        if path.is_dir():
            if path.is_symlink():
                raise _not_a_rule(folder, path, "is a link to a folder")
            for top, folders, files in os.walk(path, onerror=stop):
                folders[:] = sorted(f for f in folders if not f.startswith("."))
                for name in folders:
                    if (Path(top) / name).is_symlink():
                        raise _not_a_rule(folder, Path(top) / name, "is a link to a folder")
                for name in sorted(files):
                    if not _is_note(name):
                        raise _not_a_rule(folder, Path(top) / name, "is in a subfolder")
        elif path.suffix.lower() in (".yaml", ".yml"):
            found.append(path)
        elif not _is_note(path.name):
            raise _not_a_rule(folder, path, "does not end in .yaml or .yml")
    return found


def _merge_rule_files(config: dict[str, Any], knowledge_root: Path) -> None:
    """Add one rule per file of ``privacy-rules/`` to ``config["privacy"]["rules"]``.

    ``privacy.rule_files`` records which positions came from which file, for messages.
    A file that cannot be read refuses the load: it is never treated as no rule.
    So does any entry that is not a ``.yaml`` or ``.yml`` file, apart from what
    :func:`_is_note` names, which would otherwise be a rule nobody reads.
    """
    block = resolve_privacy_rules(config)
    if isinstance(block, dict) and "rule_files" in block:
        raise PrivacyRuleError("privacy has unknown key(s) ['rule_files']. It takes rules.")
    folder = knowledge_root / RULES_FOLDER
    if not folder.exists() and not folder.is_symlink():
        return
    try:
        paths_found = _rule_paths(folder)
    except OSError as exc:
        raise PrivacyRuleError(
            f"{RULES_FOLDER}/ could not be read ({type(exc).__name__})."
        ) from exc
    if not paths_found:
        return
    if block is None:
        block = {}
        config.update(privacy=block)
    rules = block.get("rules") if isinstance(block, dict) else None
    if not isinstance(block, dict) or not (rules is None or isinstance(rules, list)):
        raise PrivacyRuleError(
            f"privacy.rules must be a list before the files of {RULES_FOLDER}/ can be added."
        )
    merged = list(rules or [])
    files: dict[str, str] = {}
    for path in paths_found:
        name = f"{RULES_FOLDER}/{path.name}"
        files[str(len(merged))] = name
        merged.append(_read_rule_file(path, name))
    block["rules"] = merged
    block["rule_files"] = files


def load_entity_index(
    store: Any,
    surfaces: "Iterable[Any]" = (),
    *,
    reader: ContentReader,
    location: str | None = None,
    observe: "Callable[[Path, PageIndexRecord], None] | None" = None,
    read_records: (Callable[[PageLocator], Iterable[tuple[Path, PageIndexRecord]]] | None) = None,
    wiki: bool = True,
) -> EntityIndex:
    """Index every page of *store*'s wiki (and any extra *surfaces*) for name/alias lookup.

    *store* is the :class:`~athenaeum.storage.facade.StorageFacade` the pages live in
    and *location* the wiki location within it (``None``: the default wiki); the
    folder walked is ``store.directory("wiki", location=location)``. The index
    carries both (:attr:`~athenaeum.models.EntityIndex.store`, athenaeum#3919), so a
    caller that later needs the store from an index (the create-name gate's retired
    name and short-name checks in :mod:`athenaeum.tiers`) never turns a folder into
    one. There is no folder form: pass the store you hold.

    By default it covers the wiki only. Given *surfaces* (see :class:`PageLocator`)
    it also registers their pages, and a uid held on two different surfaces raises
    :class:`~athenaeum.models.AmbiguousPageUidError`. *wiki* is the locator's.

    *read_records* reads the pages the locator visits in place of a full scan
    (:func:`athenaeum.entity_index_cache.reusing_records`).

    *observe* is called with every page read, in the order read, so a caller that
    needs the same facts does not read the pages a second time (athenaeum#4190).
    """
    locator = PageLocator(
        store.directory("wiki", location=location), surfaces, reader=reader, wiki=wiki
    )
    records = _read_page_records(locator, reader) if read_records is None else read_records(locator)
    if observe is not None:
        records = _observed(records, observe)
    return EntityIndex.from_page_records(store, records, locator, location=location)


def _observed(
    records: "Iterable[tuple[Path, PageIndexRecord]]",
    observe: "Callable[[Path, PageIndexRecord], None]",
) -> "Iterator[tuple[Path, PageIndexRecord]]":
    for path, record in records:
        observe(path, record)
        yield path, record


def entity_index_of(
    store: Any,
    records: "Iterable[tuple[Path, PageIndexRecord]]" = (),
    *,
    location: str | None = None,
) -> EntityIndex:
    """An index of *store*'s wiki holding only *records*; lists and reads nothing.

    For a caller that knows which pages can answer its question, including the
    case that none can (athenaeum#4184).
    """
    locator = PageLocator(store.directory("wiki", location=location))
    return EntityIndex.from_page_records(store, records, locator, location=location)


def _read_page_records(
    locator: "PageLocator", reader: ContentReader
) -> "Iterator[tuple[Path, PageIndexRecord]]":
    """Yield ``(path, record)`` for every page *locator* visits that the index keeps."""
    once: dict[Any, Any] = {}  # building an index is one scan of the pages
    for _key, fpath in locator.iter_pages():
        with scan_checks(once):
            parsed = EntityIndex.read_page_record(
                fpath, reader=reader, keys=EntityIndex._INDEX_KEYS
            )
        if parsed is None:
            continue
        yield fpath, parsed[0]


class PageLocator:
    """The ONE way the read path finds a page by uid or name across indexed surfaces.

    Built from the default ``wiki/`` directory plus the extra indexed surfaces
    the search index builder includes
    (:func:`athenaeum.storage.routing.resolve_indexed_surfaces`, via
    :func:`athenaeum.storage.routing.resolve_locator_surfaces`). *surfaces* is any
    sequence of objects with ``prefix`` and ``root`` attributes; a surface that
    is not in that list is never visited, so a non-indexed surface's pages can
    never be returned. With no surfaces it is exactly the historical wiki-only
    walk (``wiki/*.md``, ``_``-prefixed names skipped).

    Wiki pages are keyed by their bare filename; a surface page by
    ``<prefix>/<relative path>``, mirroring the search index's naming, so a
    surface cannot collide with the wiki or another surface.

    *wiki* ``False`` leaves the wiki's own pages out, for a caller who may read a
    surface and not the wiki.
    """

    WIKI_SURFACE = "wiki"

    def __init__(
        self,
        wiki_root: Path,
        surfaces: "Iterable[Any]" = (),
        *,
        reader: ContentReader | None = None,
        wiki: bool = True,
    ) -> None:
        self._wiki = wiki
        # *reader* serves only :meth:`index`, :meth:`locate_uid` and
        # :meth:`locate_name`, which read pages. Walking the pages reads nothing.
        self._reader = reader
        self.wiki_root = Path(wiki_root)
        self._specs = tuple(surfaces)
        self.surfaces: tuple[tuple[str, Path], ...] = tuple(
            (str(s.prefix), Path(s.root)) for s in self._specs
        )

    def iter_pages(self) -> "Iterator[tuple[str, Path]]":
        """Yield ``(key, path)`` for every candidate page: wiki first, then each surface."""
        if not self._wiki:
            yield from self.iter_surface_pages()
            return
        if in_memory(self.wiki_root):
            names = dir_view(self.wiki_root).files.list(recursive=False, pattern="*.md")
            candidates = [self.wiki_root / meta.key.name for meta in names]
        else:
            candidates = sorted(self.wiki_root.glob("*.md"))
        for fpath in candidates:
            # ``_`` names are engine files; ``.`` names (an AppleDouble ``._x.md``, an
            # editor lock) are in no namespace of the store and are never pages.
            if fpath.name.startswith(("_", ".")):
                continue
            yield fpath.name, fpath
        yield from self.iter_surface_pages()

    def iter_surface_pages(self) -> "Iterator[tuple[str, Path]]":
        """Yield ``(key, path)`` for the pages on the extra surfaces only.

        A page under a ``_``-prefixed directory of a surface (such as
        ``_store/``) is never yielded, the same segment rule the wiki scan
        applies (:func:`underscore_segment_excluded`).
        """
        for prefix, root in self.surfaces:
            if in_memory(root):
                names = dir_view(root).files.list(pattern="*.md")
                candidates = [root / meta.key.name for meta in names]
            elif root.is_dir():
                candidates = sorted(root.rglob("*.md"))
            else:
                continue
            for fpath in candidates:
                rel = fpath.relative_to(root)
                if fpath.name.startswith("_") or any(p.startswith(".") for p in rel.parts):
                    continue
                if underscore_segment_excluded(rel.parent.parts):
                    continue
                yield f"{prefix}/{rel.as_posix()}", fpath

    def surface_of(self, path: Path) -> str:
        """The surface name *path* lives on (``wiki`` unless under a surface root)."""
        for prefix, root in self.surfaces:
            try:
                inside = paths.is_within_path(path, root) and path != root
            except (paths.PathRefused, OSError):
                continue  # not provably on this surface; the uid check falls back to wiki
            if inside:
                return prefix
        return self.WIKI_SURFACE

    def check_uid_unique(self, uid: str, existing: Path | None, new: Path) -> None:
        """Raise :class:`AmbiguousPageUidError` when *uid* is already held on ANOTHER surface.

        Two pages with one uid inside a single surface keep the historical
        last-write-wins behaviour; only a cross-surface collision is an error.
        """
        if existing is None or existing == new:
            return
        a, b = self.surface_of(existing), self.surface_of(new)
        if a != b:
            raise AmbiguousPageUidError(uid, {a: existing, b: new})

    def index(self) -> "EntityIndex":
        """A full :class:`EntityIndex` over this locator's pages."""
        if self._reader is None:
            raise TypeError(
                "this PageLocator was built without a reader, so it cannot read pages; "
                "pass PageLocator(..., reader=store.content_reader())"
            )
        # A locator holds folders, not a store, so its index carries none
        # (:attr:`EntityIndex.store` is ``None``). It serves :meth:`locate_uid` and
        # :meth:`locate_name`; code that needs the store from an index builds it with
        # :func:`load_entity_index` instead.
        return EntityIndex.from_page_records(None, _read_page_records(self, self._reader), self)

    def locate_uid(self, uid: str) -> Path | None:
        """The page whose frontmatter ``uid`` is *uid* on any indexed surface, else ``None``."""
        return self.index().get_by_uid(uid)

    def locate_name(self, name: str) -> Path | None:
        """The page carrying *name* (or an alias) on any indexed surface, else ``None``."""
        hit = self.index().lookup(name)
        return hit.path if hit is not None else None


def load_schema_list(reader: ContentReader, schema_path: Path, filename: str) -> list[str]:
    """Load a list of valid values from a schema markdown table, read through *reader*.

    ``[]`` when the file is absent or *schema_path* is not a directory. A store
    refusal propagates. The table is parsed by
    :func:`athenaeum.models.parse_schema_list`.
    """
    try:
        text = decode_text(reader.read(schema_path / filename))
    except (FileNotFoundError, NotADirectoryError):
        return []
    return parse_schema_list(text)


def root_config(store: Any) -> dict[str, Any]:
    """The configuration at *store*'s knowledge root, as a command loads it (athenaeum#4490).

    Not a method of the store: what a caller may reach through one is only its content.
    """
    return load_config(Path(store._knowledge_root))
