# SPDX-License-Identifier: Apache-2.0
"""Config loading and entity-index loading (storage epic athenaeum#3221).

The entry points that read files on behalf of :mod:`athenaeum.config` and
:mod:`athenaeum.models` live here, so those two modules stay pure and storage
imports them one way only:

* :func:`load_config` reads ``athenaeum.yaml`` and calls
  :func:`athenaeum.config.parse_config`.
* :func:`load_entity_index` walks a :class:`PageLocator`'s pages and builds an
  :class:`~athenaeum.models.EntityIndex` with
  :meth:`~athenaeum.models.EntityIndex.from_page_records`.
* :class:`PageLocator` finds a page by uid or name across indexed surfaces.
* :func:`load_schema_list`, :func:`is_page_authorized_at` and
  :func:`all_sources_authorized` read pages through a
  :class:`~athenaeum.models.ContentReader` and hand the text to the pure parsers
  :func:`~athenaeum.models.parse_schema_list` and
  :func:`~athenaeum.models.is_page_authorized` (athenaeum#3486).

Resolved lazily through :mod:`athenaeum.storage` (``from athenaeum.storage import
load_config``), which imports nothing at module scope.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from athenaeum.config import (
    check_extra_intake_roots,
    check_spend_per_day_needs_ledger,
    parse_config,
)
from athenaeum.models import (
    AmbiguousPageUidError,
    ContentReader,
    EntityIndex,
    PageIndexRecord,
    decode_text,
    is_page_authorized,
    parse_frontmatter,
    parse_schema_list,
    underscore_segment_excluded,
)
from athenaeum.storage import paths

__all__ = [
    "PageLocator",
    "all_sources_authorized",
    "is_page_authorized_at",
    "load_config",
    "load_entity_index",
    "load_schema_list",
]


def load_config(
    knowledge_root: Path | None = None, *, enforce_spend_ledger: bool = True
) -> dict[str, Any]:
    """Load athenaeum config from *knowledge_root*/athenaeum.yaml.

    Falls back to ``~/knowledge/athenaeum.yaml`` if *knowledge_root* is None.
    Returns defaults merged with any values found in the file. Raises
    :class:`~athenaeum.config.StorageConfigError` for a configured absolute
    ``recall.extra_intake_roots`` entry that is missing or is not a directory
    (athenaeum#3544), and for a per-day spending limit set while
    ``spend.ledger_enabled`` is false (athenaeum#3373). ``athenaeum doctor`` passes
    ``enforce_spend_ledger=False`` so it can report that case instead of stopping.
    """
    if knowledge_root is None:
        knowledge_root = Path.home() / "knowledge"

    config_path = knowledge_root / "athenaeum.yaml"
    text: str | None = None

    if config_path.is_file():
        try:
            text = config_path.read_text(encoding="utf-8")
        except OSError:
            pass  # fall back to defaults

    config = parse_config(text, knowledge_root)
    check_extra_intake_roots(config)
    if enforce_spend_ledger:
        check_spend_per_day_needs_ledger(config)
    return config


def load_entity_index(
    wiki_root: Path, surfaces: "Iterable[Any]" = (), *, reader: ContentReader
) -> EntityIndex:
    """Index every page under *wiki_root* (and any extra *surfaces*) for name/alias lookup.

    By default it covers ``wiki/`` only. Given *surfaces* (see
    :class:`PageLocator`) it also registers their pages, and a uid held on two
    different surfaces raises :class:`~athenaeum.models.AmbiguousPageUidError`.
    """
    locator = PageLocator(wiki_root, surfaces, reader=reader)
    return EntityIndex.from_page_records(wiki_root, _read_page_records(locator, reader), locator)


def _read_page_records(
    locator: "PageLocator", reader: ContentReader
) -> "Iterator[tuple[Path, PageIndexRecord]]":
    """Yield ``(path, record)`` for every page *locator* visits that the index keeps."""
    for _key, fpath in locator.iter_pages():
        parsed = EntityIndex.read_page_record(fpath, reader=reader, keys=EntityIndex._INDEX_KEYS)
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
    """

    WIKI_SURFACE = "wiki"

    def __init__(
        self,
        wiki_root: Path,
        surfaces: "Iterable[Any]" = (),
        *,
        reader: ContentReader | None = None,
    ) -> None:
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
        for fpath in sorted(self.wiki_root.glob("*.md")):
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
            if not root.is_dir():
                continue
            for fpath in sorted(root.rglob("*.md")):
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
        return load_entity_index(self.wiki_root, self._specs, reader=self._reader)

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


def is_page_authorized_at(
    reader: ContentReader,
    source: str | Path,
    caller_audience: set[str] | None,
    *,
    base: str | Path | None = None,
) -> bool:
    """Fail-closed authorize a caller against a page identified by PATH (athenaeum#538).

    The path-resolving counterpart to :func:`athenaeum.models.is_page_authorized`,
    used by the MCP pending-decision list tools (``list_pending_merges`` /
    ``list_pending_decisions`` / ``list_pending_questions``) to apply the exact
    same read predicate ``recall`` applies, so no tool returns page content a
    restricted caller could not get from ``recall``.

    ``caller_audience=None`` is the owner: authorized for everything, and the
    file is never even read. A non-None (restricted) caller is authorized iff
    the page at ``source`` is readable through *reader* AND
    :func:`~athenaeum.models.is_page_authorized` passes on its frontmatter.
    Fail-closed on every failure mode a restricted caller must not be able to
    route around: a missing, refused, unreadable or mis-encoded file, or one with
    no parseable frontmatter, is WITHHELD (returns ``False``), so an attacker
    cannot widen scope by pointing at a path we cannot authorize.

    ``base`` (optional) is joined to a relative ``source`` before reading; an
    absolute ``source`` is used as-is (matching ``decisions.source_info``).
    """
    if caller_audience is None:
        return True
    path = Path(source).expanduser()
    if base is not None and not path.is_absolute():
        path = Path(base).expanduser() / path
    try:
        text = decode_text(reader.read(path))
    except (OSError, UnicodeDecodeError):
        return False  # fail closed: an unreadable or refused page is never authorized
    meta, _ = parse_frontmatter(text)
    return is_page_authorized(meta if isinstance(meta, dict) else None, caller_audience)


def all_sources_authorized(
    reader: ContentReader,
    sources: "Iterable[str | Path]",
    caller_audience: set[str] | None,
    *,
    base: str | Path | None = None,
) -> bool:
    """True iff a restricted caller may read EVERY page in ``sources`` (athenaeum#538).

    The fail-closed predicate the MCP pending-decision list tools apply to
    withhold any pending item whose underlying source pages a restricted caller
    could not read via ``recall``. Owner (``caller_audience=None``) is always
    authorized. For a restricted caller an EMPTY ``sources`` returns ``False``:
    there is nothing to authorize against, so the item is withheld rather
    than shown on a vacuous ``all([])``.
    """
    if caller_audience is None:
        return True
    sources = list(sources)
    if not sources:
        return False
    return all(is_page_authorized_at(reader, s, caller_audience, base=base) for s in sources)
