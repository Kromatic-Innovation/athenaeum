# SPDX-License-Identifier: Apache-2.0
"""Link direction across stores: write-boundary guard + lint (athenaeum#2619).

The operator's rule: a link from a page on a more widely shared surface to a
page on a more private one is refused; the other direction is allowed (see
:mod:`athenaeum.store_boundary` for the rank/predicate). This module finds a
page's links, resolves each target's surface through the multi-surface
:class:`~athenaeum.models.EntityIndex` / :class:`~athenaeum.storage.PageLocator`
(athenaeum#2617), and applies the rule in two places:

* :func:`guard_entity_store_links` -- the page write boundary, called next to
  the type / field-constraint guards in :mod:`athenaeum.librarian`. A refused
  write is parked under ``<wiki_root>/_store_link_rejected/`` and ledgered in
  ``<wiki_root>/_store_link_rejected.jsonl``; the log line names both page uids
  and both surfaces.
* :func:`scan_store_links` -- the read-only lint behind
  the ``store-link-lint`` subcommand: every EXISTING link that breaks the rule.

A "link" is any of the four shapes the corpus uses (the ones
``page_recompile_undo.find_inbound_links`` already scans): a
``related:`` row's ``uid``, the ``parent:`` key, a ``[[wikilink]]`` and a
markdown ``[label](page.md)`` link. A link whose target does not resolve to a
page is not judged. With no extra surface configured, or a source page on a
rank-0 surface, nothing can be forbidden and the work is skipped.

Layering: tier 6 (routines). Imports :mod:`athenaeum.queue_privacy`,
:mod:`athenaeum.store_boundary`, :mod:`athenaeum.models`,
:mod:`athenaeum.storage`, :mod:`athenaeum.storage.filestore`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.models import ContentReader, EntityIndex, parse_frontmatter
from athenaeum.privacy_rules import awake_rules
from athenaeum.queue_privacy import QueuePrivacy
from athenaeum.storage import (
    PageLocator,
    content_reader_for,
    load_config,
    load_entity_index,
    local,
    resolve_locator_surfaces,
    surface_visibility,
    vault_page_roots,
    whole_page_folders,
)
from athenaeum.store_boundary import (
    StoreBoundaryLinkError,
    link_forbidden,
    surface_name_of,
)

log = logging.getLogger(__name__)

#: The corpus' wikilink and markdown-inline-link grammar, restated exactly as
#: :mod:`athenaeum.page_recompile_undo` states it (the convention every reader
#: of this grammar follows; importing that L4 module would be an import cycle
#: with the write paths that call this guard).
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|\n]+?)(?:\|[^\[\]\n]*)?\]\]")
_MD_LINK_RE = re.compile(r"\]\(\s*<?([^)<>\s]+)>?\s*\)")
#: The same links with the words they show, which can be the name of the target.
_WHOLE_LINK_RE = re.compile(
    r"!?\[\[[^\[\]\n]+\]\]|!?\[(?:[^\[\]]|\[[^\[\]]*\])*\]\([^()\n]*\)"
)

STORE_LINK_REJECTED_DIR_NAME = "_store_link_rejected"
STORE_LINK_REJECTED_LEDGER_NAME = "_store_link_rejected.jsonl"
WITHHELD = "(withheld)"


@dataclass(frozen=True)
class LinkViolation:
    """One link from a page to a page on a more private surface."""

    source_uid: str
    source_page: str
    source_surface: str
    target_uid: str
    target_page: str
    target_surface: str
    kind: str
    ref: str

    def describe(self) -> str:
        return (
            f"{self.source_uid or self.source_page} [{self.source_surface}] -> "
            f"{self.target_uid or self.target_page} [{self.target_surface}] "
            f"({self.kind}: {self.ref})"
        )


def extract_link_refs(meta: Mapping[str, Any], body: str) -> list[tuple[str, str]]:
    """Every ``(kind, ref)`` link a page makes, in a stable order, deduped."""
    refs: list[tuple[str, str]] = []
    related = meta.get("related")
    for row in related if isinstance(related, list) else []:
        if isinstance(row, dict) and isinstance(row.get("uid"), str) and row["uid"]:
            refs.append(("related-row", row["uid"]))
    parent = meta.get("parent")
    if isinstance(parent, str) and parent:
        refs.append(("parent-key", parent))
    for m in _WIKILINK_RE.finditer(body):
        refs.append(("wikilink", m.group(1).strip()))
    for m in _MD_LINK_RE.finditer(body):
        target = m.group(1).strip()
        if not target or "://" in target or target.startswith("#"):
            continue
        target = target.split("#", 1)[0].split("?", 1)[0]
        if target:
            refs.append(("markdown-link", PurePosixPath(target).name))
    return list(dict.fromkeys(refs))


class _TargetResolver:
    """Resolve a link ref to the page file it names, across every surface."""

    def __init__(self, index: EntityIndex) -> None:
        self.index = index
        self._by_file: dict[str, Path] = {}
        for key, path in index.locator.iter_pages():
            for k in (PurePosixPath(key).name, PurePosixPath(key).stem):
                self._by_file.setdefault(k, path)  # wiki is iterated first

    def target_for(self, ref: str) -> Path | None:
        path = self.index.get_by_uid(ref)
        if path is not None:
            return path
        entry = self.index.lookup(ref)
        if entry is not None:
            return Path(entry.path)
        return self._by_file.get(ref) or self._by_file.get(PurePosixPath(ref).stem)


def _resolved(path: Path) -> Path:
    try:
        return local.probe(path).resolved
    except OSError:  # pragma: no cover - defensive
        return path


def _page_text(path: Path) -> str | None:
    """The page's text, or ``None`` when it is absent or cannot be read as a page."""
    try:
        data = storage.dir_view(path.parent).pages.read(path.name)
        return None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError, local.LocalRefusal, storage.BackendKeyError):
        return None


def _page_uid(path: Path) -> str:
    text = _page_text(path)
    if text is None:
        return ""
    meta, _ = parse_frontmatter(text)
    return str(meta.get("uid") or "") if isinstance(meta, dict) else ""


def _public_page_has(
    store: storage.StorageFacade,
    uid: str,
    index: EntityIndex | None,
    wiki: PageLocator,
    reader: ContentReader,
    location: str | None,
) -> bool:
    """Whether a page of the wiki at *location*, which *wiki* looks through, carries *uid*."""
    from athenaeum.entity_index_cache import page_by_uid_filename

    if not uid:
        return False
    if index is not None and index.get_by_uid(uid) is not None:
        return True
    if page_by_uid_filename(store, uid, reader=reader, location=location) is not None:
        return True
    return index is None and wiki.locate_uid(uid) is not None


def _starts_public_copy(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    page_path: Path,
    meta: Mapping[str, Any],
    wiki_dir: Path,
    location: str | None,
) -> bool:
    """Whether writing *page_path* would start a page in the wiki that belongs elsewhere."""
    if location not in (None, storage.DEFAULT_ADAPTER_NAME) or not isinstance(meta, dict):
        return False
    if _resolved(page_path.parent) != _resolved(wiki_dir) or local.probe(page_path).exists:
        return False
    try:
        place = storage.place_of_new_page(store, config, meta)
        return place is not None and place.private
    except storage.ReadOnlySurfaceError:
        return True


def _page_present(open_view: Callable[[], storage.DirView], name: str) -> bool:
    """Whether the directory *open_view* opens holds the page *name* (a name that is no page
    is not there).

    A refusal is never read as absence: this decides whether a link into a vault is
    refused, so ``AccessDenied`` propagates and ``LocalRefusal`` counts as present."""
    try:
        return open_view().pages.meta(name) is not None
    except storage.AccessDenied:
        raise
    except local.LocalRefusal:
        return True  # fail closed: a refused page may exist, so a link to it is judged
    except (OSError, storage.BackendKeyError):
        return False


def _violations_for(
    *,
    source_path: Path,
    meta: Mapping[str, Any],
    body: str,
    index: EntityIndex,
    resolver: _TargetResolver,
    config: dict[str, Any] | None,
    skip: set[tuple[str, str]] | None = None,
    surface_override: Mapping[Path, str] | None = None,
    involving: set[Path] | None = None,
) -> list[LinkViolation]:
    locator = index.locator
    override = surface_override or {}

    def surface_of(path: Path) -> str:
        return override.get(_resolved(path)) or surface_name_of(locator, path)

    source_surface = surface_of(source_path)
    if surface_visibility(source_surface, config) <= 0:
        return []  # nothing is more private than rank 0
    found: list[LinkViolation] = []
    for kind, ref in extract_link_refs(meta, body):
        if skip and (kind, ref) in skip:
            continue
        target = resolver.target_for(ref)
        if target is None:
            continue
        if involving is not None and not (
            _resolved(source_path) in involving or _resolved(target) in involving
        ):
            continue
        target_surface = surface_of(target)
        if link_forbidden(source_surface, target_surface, config):
            found.append(
                LinkViolation(
                    source_uid=str(meta.get("uid") or ""),
                    source_page=source_path.name,
                    source_surface=source_surface,
                    target_uid=_page_uid(target),
                    target_page=target.name,
                    target_surface=target_surface,
                    kind=kind,
                    ref=ref,
                )
            )
    return found


def guard_entity_store_links(
    store: storage.StorageFacade,
    filename: str,
    rendered: str,
    meta: dict[str, Any],
    *,
    page_path: Path,
    index: EntityIndex,
    config: dict[str, Any] | None,
    previous_text: str | None = None,
    source: str = "unknown",
    location: str | None = None,
) -> bool:
    """Admit (``True``) or refuse (``False``) a page write by its link directions.

    *page_path* is where the page is being written (its surface is the link
    source's). *previous_text*, for an update to an existing page, limits the
    judgement to links the write ADDS: a pre-existing bad link is the lint's
    business, not a reason to block an unrelated edit. A refusal parks
    *rendered* under ``_store_link_rejected/``, appends a ledger record, and
    logs both uids and both surface names; the caller skips its write. *location* names
    the location whose wiki the refusal is parked in (``None``: the default wiki).
    """
    if not index.locator.surfaces:
        return True
    skip: set[tuple[str, str]] | None = None
    if previous_text:
        prev_meta, prev_body = parse_frontmatter(previous_text)
        skip = set(extract_link_refs(prev_meta if isinstance(prev_meta, dict) else {}, prev_body))
    _, body = parse_frontmatter(rendered)
    violations = _violations_for(
        source_path=page_path,
        meta=meta,
        body=body,
        index=index,
        resolver=_TargetResolver(index),
        config=config,
        skip=skip,
    )
    if not violations:
        return True
    _refuse_write(store, filename, rendered, violations, source, location=location)
    return False


def _without_names(text: str, names: Collection[str], config: dict[str, Any] | None) -> str:
    """*text* without *names*, each link that has one, and each value a rule flags that has
    one: what is left of a value is no longer found as one."""
    places = [m.span() for name in names for m in re.finditer(re.escape(name), text)]
    whole = [m.span() for m in _WHOLE_LINK_RE.finditer(text)]
    found = storage.flagged_spans(awake_rules(config), text, None, config).spans
    whole += [(s.start, s.end) for s in found]
    while more := [p for p in whole if any(p[0] < b and a < p[1] for a, b in places)]:
        places += more
        whole = [p for p in whole if p not in more]
    out: list[str] = []
    at = 0
    for start, end in sorted(places):
        if start >= at:
            out += [text[at:start], WITHHELD]
        at = max(at, end)
    return "".join([*out, text[at:]])


def _refuse_write(
    store: storage.StorageFacade,
    filename: str,
    rendered: str,
    violations: list[LinkViolation],
    source: str,
    *,
    location: str | None = None,
) -> None:
    """Park *rendered*, ledger the *violations* and log them (the refusal's side effects)."""
    wiki_dir = store.directory("wiki", location=location)
    view = storage.dir_view(wiki_dir)
    # The target is on a more private surface than the page: nothing under the wiki
    # says which page it is.
    told = {
        text
        for v in violations
        for text in (v.ref, v.target_uid, v.target_page, PurePosixPath(v.target_page).stem)
        if text
    }
    rendered = _without_names(rendered, told, storage.root_config(store))
    # The names first: with a pointer in one, the rest of it would stay.
    parked = QueuePrivacy(store, None, location=location).note(rendered)
    view.files.put(f"{STORE_LINK_REJECTED_DIR_NAME}/{filename}", parked.encode("utf-8"))
    for v in violations:
        log.warning(
            "write REFUSED (%s): page %s on surface %r links to page %s on the "
            "more private surface %r (%s %s)",
            StoreBoundaryLinkError.__name__,
            v.source_uid or v.source_page,
            v.source_surface,
            v.target_uid or v.target_page,
            v.target_surface,
            v.kind,
            v.ref,
        )
    record = {
        "ts": now_iso(),
        "filename": filename,
        "source": source,
        "violations": [
            {**v.__dict__, "target_uid": WITHHELD, "target_page": WITHHELD, "ref": WITHHELD}
            for v in violations
        ],
    }
    view.files.append(
        STORE_LINK_REJECTED_LEDGER_NAME,
        (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
        whole_lines=True,
    )


def _vault_link_violations(
    page_path: Path,
    meta: Mapping[str, Any],
    body: str,
    vault_roots: Mapping[str, Path],
    reader: ContentReader,
    *,
    whole: Sequence[tuple[str, Path]] = (),
    skip: Collection[tuple[str, str]] = (),
    has_public_page: Callable[[str], bool] = lambda uid: False,
) -> list[LinkViolation]:
    """Links from a page outside every vault to a page inside one (athenaeum#3174).

    A vault page is outside every index, so the surface-rank rule never
    resolves a link to it. The pull request for athenaeum#3174 chose to
    REFUSE such a link rather than render the uid without a title: even a bare
    uid tells every reader of the main store that a withheld record exists and
    which one. A page inside a vault may link anywhere.

    *whole* names the folders with the pages a privacy rule sent to a vault
    (athenaeum#4486); with none the other two arguments decide nothing. *skip* holds the
    links the page has already: a page that linked to another before that one moved can
    still be written. A rule may name a vault that holds the contact records of public
    pages. A link to one of those (*has_public_page* of its uid) leads to the public page.
    """
    resolved = _resolved(page_path)
    if any(_resolved(root) in resolved.parents for root in vault_roots.values()):
        return []
    found: list[LinkViolation] = []
    every = extract_link_refs(meta, body)
    tops = [(name, root, False) for name, root in vault_roots.items()]
    for name, root, moved in [*tops, *((name, path, True) for name, path in whole)]:
        refs = [ref for ref in every if not (moved and ref in skip)]
        if not refs or not local.probe(root).is_dir:
            continue
        # A vault is walked as a folder: the lookup needs its pages, not its store.
        index = PageLocator(root, reader=reader).index()
        for kind, ref in refs:
            target = index.get_by_uid(ref)
            if target is None:
                entry = index.lookup(ref)
                target = Path(entry.path) if entry is not None else None
            if target is None:
                target = next(
                    (
                        root / name
                        for name in (ref, f"{PurePosixPath(ref).stem}.md")
                        if _page_present(lambda: storage.dir_view(root), name)
                    ),
                    None,
                )
            if target is None:
                continue
            if whole and not moved and has_public_page(_page_uid(target)):
                continue
            found.append(
                LinkViolation(
                    source_uid=str(meta.get("uid") or ""),
                    source_page=page_path.name,
                    source_surface="wiki",
                    target_uid=_page_uid(target),
                    target_page=target.name,
                    target_surface=name,
                    kind=kind,
                    ref=ref,
                )
            )
    return found


def link_index_for(
    store: storage.StorageFacade,
    locator: PageLocator,
    page_paths: Iterable[Path],
    *,
    location: str | None = None,
) -> EntityIndex | None:
    """The index :func:`admit_page_write` would build for a write to one of *page_paths*.

    Building it reads the whole wiki, so a run that writes many pages builds it once and
    passes it as ``index``. *locator* is the one of the wiki at *location*
    (:func:`~athenaeum.store_boundary.locator_for`). ``None``, and no page is read, when
    every one of the pages is on a rank-0 surface, where the guard needs no index.
    """
    if not locator.surfaces:
        return None
    knowledge_root = locator.wiki_root.parent
    cfg = load_config(knowledge_root)
    if all(surface_visibility(surface_name_of(locator, p), cfg) <= 0 for p in page_paths):
        return None
    return load_entity_index(
        store,
        resolve_locator_surfaces(knowledge_root, cfg),
        reader=content_reader_for(knowledge_root, cfg),
        location=location,
    )


def admit_page_write(
    store: storage.StorageFacade,
    page_path: Path,
    content: str,
    *,
    index: EntityIndex | None = None,
    config: Mapping[str, Any] | None = None,
    source: str = "unknown",
    location: str | None = None,
    text_from: Iterable[str] = (),
) -> bool:
    """The ONE call every page-writing path makes before it writes (athenaeum#2619).

    ``False`` also for a page that is not there and would start a public copy of one a
    privacy rule keeps in a private store (athenaeum#4486): the page may have moved after the
    write was prepared. That text is not parked, because the parked copy would be public.

    ``True`` admits the write; ``False`` refuses it (parked, ledgered and logged
    by :func:`guard_entity_store_links`) and the caller must skip it -- and, if
    the write came from a raw intake file, retain that raw rather than delete
    it. Reads the page's current bytes itself, so only links the write ADDS are
    judged. *text_from* is the text of the other pages this write takes text from (a merge,
    a split): a link one of them had into a vault is not a new one. Cheap when it cannot
    matter: no extra surface configured, or a page
    on a rank-0 surface, returns before any index is built.

    A page that would have a value nobody cleared is refused first (athenaeum#4002).
    """
    # The store reports the hold. The text is not parked: the place for refused pages is
    # as public as the page.
    if store.would_hold(page_path, content.encode("utf-8")):
        return False
    wiki_dir = store.directory("wiki", location=location)
    cfg: dict[str, Any] | None = dict(config) if config is not None else None
    knowledge_root = store.directory()
    if cfg is None:
        cfg = load_config(knowledge_root)
    surfaces = (
        index.locator.surfaces if index is not None and index.locator.surfaces else None
    )
    vault_roots = vault_page_roots(cfg, knowledge_root)
    if vault_roots:
        _vmeta, _vbody = parse_frontmatter(content)
        _whole = whole_page_folders(cfg, knowledge_root)
        if _starts_public_copy(store, cfg, page_path, _vmeta, wiki_dir, location):
            log.warning(
                "write REFUSED (%s): the page is in a private store, or belongs in one", source
            )
            return False
        _reader = content_reader_for(knowledge_root, cfg)
        _had: set[tuple[str, str]] = set()
        for _old in (_page_text(page_path) or "", *text_from) if _whole else ():
            _old_meta, _old_body = parse_frontmatter(_old)
            _had.update(
                extract_link_refs(_old_meta if isinstance(_old_meta, dict) else {}, _old_body)
            )
        vault_violations = _vault_link_violations(
            page_path,
            _vmeta if isinstance(_vmeta, dict) else {},
            _vbody,
            vault_roots,
            _reader,
            whole=_whole,
            skip=_had,
            has_public_page=lambda uid: _public_page_has(
                store, uid, index, PageLocator(wiki_dir, reader=_reader), _reader, location
            ),
        )
        if vault_violations:
            _refuse_write(
                store, page_path.name, content, vault_violations, source, location=location
            )
            return False
    specs = resolve_locator_surfaces(knowledge_root, cfg)
    if not specs:
        return True
    reader = content_reader_for(knowledge_root, cfg)
    locator = PageLocator(wiki_dir, specs, reader=reader)
    if surface_visibility(surface_name_of(locator, page_path), cfg) <= 0:
        return True
    if surfaces is None:
        index = load_entity_index(
            store, specs, reader=reader, location=location
        )
    assert index is not None
    previous = _page_text(page_path)
    meta, _ = parse_frontmatter(content)
    return guard_entity_store_links(
        store,
        page_path.name,
        content,
        meta if isinstance(meta, dict) else {},
        page_path=page_path,
        index=index,
        config=cfg,
        previous_text=previous,
        source=source,
        location=location,
    )


@dataclass(frozen=True)
class StoreLinkReport:
    pages_scanned: int
    violations: tuple[LinkViolation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations


def _scan(
    store: storage.StorageFacade,
    config: dict[str, Any],
    surface_override: Mapping[Path, str] | None,
    involving: set[Path] | None = None,
) -> StoreLinkReport:
    knowledge_dir = store.directory()
    index = load_entity_index(
        store,
        resolve_locator_surfaces(knowledge_dir, config),
        reader=content_reader_for(knowledge_dir, config),
    )
    resolver = _TargetResolver(index)
    override = {_resolved(p): s for p, s in (surface_override or {}).items()}
    scanned = 0
    found: list[LinkViolation] = []
    for _key, path in index.locator.iter_pages():
        scanned += 1
        source_surface = override.get(_resolved(path)) or surface_name_of(index.locator, path)
        if surface_visibility(source_surface, config) <= 0:
            continue
        text = _page_text(path)
        if text is None:
            continue
        meta, body = parse_frontmatter(text)
        found.extend(
            _violations_for(
                source_path=path,
                meta=meta if isinstance(meta, dict) else {},
                body=body,
                index=index,
                resolver=resolver,
                config=config,
                surface_override=override,
                involving=involving,
            )
        )
    return StoreLinkReport(pages_scanned=scanned, violations=tuple(found))


def scan_store_links(
    store: storage.StorageFacade,
    config: dict[str, Any] | None = None,
) -> StoreLinkReport:
    """Every existing link that breaks the visibility rule (read-only)."""
    if config is None:
        config = load_config(store.directory())
    return _scan(store, config, None)


def scan_links_after_move(
    store: storage.StorageFacade,
    moves: Mapping[Path, str],
    config: dict[str, Any] | None = None,
) -> StoreLinkReport:
    """The links that WOULD break the visibility rule once *moves* happened (athenaeum#2620).

    *moves* maps each page that is about to move to the name of the surface it
    will live on afterwards. Every page is judged with moved pages taken at
    their post-move surface -- the same resolution and rule as
    :func:`scan_store_links` -- and only violations that involve a moved page
    (as source or target) are returned: a link that is already bad and untouched
    by the move is the lint's business. Read-only.
    """
    if config is None:
        config = load_config(store.directory())
    return _scan(store, config, moves, involving={_resolved(p) for p in moves})
