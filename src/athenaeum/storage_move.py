# SPDX-License-Identifier: Apache-2.0
"""Move every page of one entity type into another configured surface (athenaeum#2620).

``athenaeum storage move-type <type> --to <surface>`` relocates the existing
pages of a type from the default ``wiki/`` surface into a configured, indexed
surface that lives in its OWN git repository -- the step that turns a per-type
store (athenaeum#2618 routes NEW pages, athenaeum#2617 locates pages across
surfaces) into the home of pages that already exist.

Three guarantees, each a seam of its own:

* **Plan first** (:func:`plan_move`). Read-only. Lists every page that would
  move and every link that would break the store-link rule of athenaeum#2619
  once the pages sit on the target surface's visibility rank. The link
  resolution and the rule are those of :mod:`athenaeum.store_links`
  (:func:`~athenaeum.store_links.scan_links_after_move`); nothing is
  re-implemented here. A plan with any such link, any destination collision,
  or nothing to move cannot be applied (:attr:`MovePlan.can_apply`).
* **Apply is reversible** (:func:`apply_move`). Both repositories -- the
  wiki's and the target surface's own -- are committed first (the restore
  points), the files are moved byte-for-byte (so every page uid is
  unchanged), and each repository gets a commit. A failure part-way restores
  both. A :class:`MoveRecord` carrying the before/after SHAs is written to
  the cache directory.
* **Undo** (:func:`undo_move`) resets both repositories to the restore points,
  and refuses when either repository has moved on since the apply.

A second mover shares this module: :func:`move_ruled_pages` moves the pages a privacy rule
keeps in a private store (athenaeum#4486), one storage transaction for each.

Every target-surface rule of ``move-type`` lives in :func:`validate_move_target`: the one place
to add a further refusal (for example a read-only surface).

This module does not touch the search index: the caller (the CLI) reindexes
after an apply or an undo, because page names in the index change with the
surface.

Layering: L4 domain module. Imports :mod:`athenaeum.storage`,
:mod:`athenaeum.storage.filestore`, :mod:`athenaeum.store_links`, :mod:`athenaeum.models`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.answers import split_question_blocks
from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import split_merge_blocks
from athenaeum.privacy_rules import page_rules
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    BackendError,
    BackendKeyError,
    ConflictError,
    HistoryError,
    Key,
    NotFoundError,
    PageLocator,
    ReadOnlySurfaceError,
    Ref,
    Repository,
    StorageAdapter,
    UndoError,
    available_adapters,
    compile_wiki,
    dir_view,
    find_undo,
    local,
    open_store,
    page_uid,
    read_file,
    read_undo,
    repository,
    resolve_locator_surfaces,
    routed_storage_mapping,
    whole_page_name,
)
from athenaeum.store_links import LinkViolation, extract_link_refs, scan_links_after_move
from athenaeum.wiki_index import rebuild_index

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Where move records live under the cache directory.
MOVE_RECORD_DIR_NAME = "storage_moves"


class MoveRefused(ValueError):
    """The move cannot proceed; the message says why and what to do."""


@dataclass(frozen=True)
class MoveTarget:
    """A validated target surface: its adapter, root, and the two repositories."""

    adapter: StorageAdapter
    root: Path
    repo: Path
    wiki_repo: Path


@dataclass(frozen=True)
class PlannedMove:
    uid: str
    src: Path
    dst: Path


@dataclass(frozen=True)
class MovePlan:
    entity_type: str
    target_name: str
    target: MoveTarget
    moves: tuple[PlannedMove, ...]
    #: Destination files that already exist (the move would overwrite them).
    collisions: tuple[Path, ...]
    #: Links that break the store-link rule once the pages have moved.
    violations: tuple[LinkViolation, ...]
    #: ``True`` when ``storage.mapping`` already routes the type to the target.
    mapping_routes_type: bool

    @property
    def can_apply(self) -> bool:
        return bool(self.moves) and not self.collisions and not self.violations


@dataclass(frozen=True)
class MoveRecord:
    """What an apply did: enough to undo it. Serialised as JSON."""

    record_id: str
    entity_type: str
    target_name: str
    created_at: str
    #: ``{"wiki"|"target": {"repo": path, "before": sha, "after": sha}}``
    repos: dict[str, dict[str, str]]
    moved: tuple[str, ...]
    #: Pages left in place because they changed between being read and being moved.
    skipped: tuple[str, ...] = ()

    def to_json(self) -> str:
        return json.dumps(
            {
                "record_id": self.record_id,
                "entity_type": self.entity_type,
                "target_name": self.target_name,
                "created_at": self.created_at,
                "repos": self.repos,
                "moved": list(self.moved),
                "skipped": list(self.skipped),
            },
            indent=2,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, text: str) -> MoveRecord:
        raw = json.loads(text)
        return cls(
            record_id=raw["record_id"],
            entity_type=raw["entity_type"],
            target_name=raw["target_name"],
            created_at=raw["created_at"],
            repos=raw["repos"],
            moved=tuple(raw["moved"]),
            skipped=tuple(raw.get("skipped", ())),
        )


class ReadOnlyMoveRefused(MoveRefused, ReadOnlySurfaceError):
    """A move whose target surface is declared ``read_only`` (athenaeum#2621):
    both the move-type refusal and the named read-only error."""


def _history(repo: Path, role: str) -> Repository:
    """The history handle of the repository at *repo*, or :class:`MoveRefused`."""
    handle = repository(repo)
    if handle is None:
        raise MoveRefused(f"the {role} repository {repo} is not a git repository")
    return handle


def _refuse_read_only_target(config: dict[str, Any] | None, target_name: str) -> None:
    adapter = available_adapters(config).get(target_name)
    if adapter is not None and adapter.read_only:
        raise ReadOnlyMoveRefused(
            f"surface {target_name!r} is declared read_only (a shared mount this "
            "install never writes); move-type cannot move pages into it or undo a "
            "move that touched it"
        )


def validate_move_target(
    config: dict[str, Any] | None,
    store: StorageFacade,
    target_name: str,
) -> MoveTarget:
    """Resolve *target_name* to a surface a type can be moved into, or raise
    :class:`MoveRefused`.

    The target must be a configured surface that is indexed
    (``embedded: true``), sits outside ``wiki/``, and lives in its OWN git
    repository (not the wiki's); the wiki must itself be in a git repository.
    Every rule about where pages may be moved belongs here.
    """
    _refuse_read_only_target(config, target_name)
    adapters = available_adapters(config)
    adapter = adapters.get(target_name)
    if adapter is None or target_name == DEFAULT_ADAPTER_NAME:
        raise MoveRefused(
            f"surface {target_name!r} is not a configured target surface; "
            f"configured: {sorted(n for n in adapters if n != DEFAULT_ADAPTER_NAME)}. "
            "Define it under storage.adapters first."
        )
    if not adapter.corpus_policy.embedded:
        raise MoveRefused(
            f"surface {target_name!r} is not indexed (embedded: false); moving pages "
            "to a surface recall cannot see is not supported"
        )
    root_path = store.directory()
    root = storage.location_destination(store, config, location=target_name).root
    wiki_root = local.probe(root_path / "wiki").resolved
    resolved_root = local.probe(root).resolved
    if resolved_root == wiki_root or wiki_root in resolved_root.parents:
        raise MoveRefused(
            f"surface {target_name!r} lives inside wiki/, so it is not a separate store"
        )
    opened = open_store(config, root_path)
    wiki_repo = opened.surface_repo(DEFAULT_ADAPTER_NAME)
    if wiki_repo is None:
        raise MoveRefused(
            "the wiki is not in a git repository, so there is no restore point to "
            "take before the move; put it under git first"
        )
    repo = opened.surface_repo(target_name)
    if repo is None or local.probe(repo).resolved == local.probe(wiki_repo).resolved:
        raise MoveRefused(
            f"surface {target_name!r} is not in its own git repository (root {root}); "
            "give it one (git init in the surface root) so the move has its own "
            "restore point and the store can be shared"
        )
    return MoveTarget(adapter=adapter, root=root, repo=repo, wiki_repo=wiki_repo)


def plan_move(
    config: dict[str, Any] | None,
    store: StorageFacade,
    entity_type: str,
    target_name: str,
) -> MovePlan:
    """Plan moving every wiki page of *entity_type* to *target_name* (read-only)."""
    entity_type = entity_type.strip()
    if not entity_type:
        raise MoveRefused("an entity type is required")
    target = validate_move_target(config, store, target_name)
    locator = PageLocator(
        store.directory() / "wiki", resolve_locator_surfaces(store.directory(), config)
    )
    moves: list[PlannedMove] = []
    for key, path in locator.iter_pages():
        if "/" in key:  # a page already on an extra surface
            continue
        try:
            raw = read_file(path)
            if raw is None:
                continue
            meta, _ = parse_frontmatter(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError):
            continue
        if not isinstance(meta, dict) or str(meta.get("type") or "").strip() != entity_type:
            continue
        moves.append(
            PlannedMove(uid=str(meta.get("uid") or ""), src=path, dst=target.root / path.name)
        )
    collisions = tuple(m.dst for m in moves if local.probe(m.dst).exists)
    violations: tuple[LinkViolation, ...] = ()
    if moves:
        violations = scan_links_after_move(
            store, {m.src: target_name for m in moves}, config
        ).violations
    mapped = routed_storage_mapping(config).get(entity_type) == target_name
    return MovePlan(
        entity_type=entity_type,
        target_name=target_name,
        target=target,
        moves=tuple(moves),
        collisions=collisions,
        violations=violations,
        mapping_routes_type=mapped,
    )


def record_path(record_id: str, cache_dir: Path | None = None) -> Path:
    return resolve_cache_dir(cache_dir) / MOVE_RECORD_DIR_NAME / f"{record_id}.json"


def apply_move(
    plan: MovePlan,
    config: dict[str, Any] | None,
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
) -> MoveRecord:
    """Apply *plan*: snapshot both repos, move the pages, commit both repos.

    Raises :class:`MoveRefused` when the plan cannot be applied (links that
    break the store rule, collisions, nothing to move) or a repository has no
    commit to restore to. If moving fails part-way both repositories are
    restored to their snapshots before the error propagates.
    """
    # Re-checked against the CURRENT config, before any repository is touched
    # (a plan may be applied after the surface became read-only).
    _refuse_read_only_target(config, plan.target_name)
    if plan.violations:
        raise MoveRefused(
            f"{len(plan.violations)} link(s) would break the store-link rule; "
            "fix them (or move the linked pages too) and re-run"
        )
    if plan.collisions:
        raise MoveRefused(
            f"{len(plan.collisions)} destination file(s) already exist on "
            f"{plan.target_name!r}; nothing was moved"
        )
    if not plan.moves:
        raise MoveRefused(f"no page of type {plan.entity_type!r} on the wiki surface to move")
    repos = {"wiki": plan.target.wiki_repo, "target": plan.target.repo}
    histories = {role: _history(repo, role) for role, repo in repos.items()}
    label = f"athenaeum: snapshot before storage move-type {plan.entity_type} -> {plan.target_name}"
    before: dict[str, str] = {}
    for role, history in histories.items():
        history.snapshot(label)
        sha = history.head()
        if sha is None:
            raise MoveRefused(f"the {role} repository {repos[role]} has no commit to restore to")
        before[role] = sha
    done = f"athenaeum: storage move-type {plan.entity_type} -> {plan.target_name}"
    after: dict[str, str] = {}
    skipped: list[str] = []
    try:
        # One page at a time: written to the target (create-only, so a page that
        # appeared there since the plan is never overwritten), then removed from
        # the source. A failure part-way is undone by the restore below.
        target_files = dir_view(plan.target.root).files
        for m in plan.moves:
            source_files = dir_view(m.src.parent).files
            found = source_files.read_versioned(m.src.name)
            stamp = source_files.stamp(m.src.name)
            if found is None:
                raise FileNotFoundError(2, "No such file or directory", str(m.src))
            data, version = found
            # The copy keeps the source's mode and modified time.
            copied = target_files.put(
                m.dst.name,
                data,
                expect=None,
                # A symlinked page has no stamp of its own: it is copied as before, with
                # the mode and time a new file gets.
                mode=None if stamp is None else stamp.mode,
                modified=None if stamp is None else stamp.mtime_ns / 1_000_000_000,
            )
            try:
                source_files.delete(m.src.name, expect=version)
            except ConflictError:
                # The page was written after it was read: that write is not ours to
                # discard. Take the copy back and leave the page where it is.
                target_files.delete(m.dst.name, expect=copied)
                skipped.append(m.src.name)
        for role, history in histories.items():
            history.snapshot(done)
            head = history.head()
            if head is None:
                raise MoveRefused(
                    f"the {role} repository {repos[role]} has no HEAD after the commit"
                )
            after[role] = head
    except BaseException:
        # Any failure (a move, a commit hook, identity or lock trouble) puts
        # BOTH repositories back at their snapshots; no record is written.
        for role, history in histories.items():
            history.restore(before[role])
        raise
    from athenaeum.registry import prune_body_email_index

    for wiki in {m.src.parent for m in plan.moves}:  # athenaeum#4241
        moved = [m.src.name for m in plan.moves if m.src.parent == wiki]
        prune_body_email_index(wiki, [name for name in moved if name not in skipped])
    record = MoveRecord(
        record_id=f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}",
        entity_type=plan.entity_type,
        target_name=plan.target_name,
        created_at=datetime.now(UTC).isoformat(),
        repos={
            role: {"repo": str(repo), "before": before[role], "after": after[role]}
            for role, repo in repos.items()
        },
        moved=tuple(m.src.name for m in plan.moves if m.src.name not in skipped),
        skipped=tuple(skipped),
    )
    local.area(MOVE_RECORD_DIR_NAME, cache_dir=cache_dir).put(
        f"{record.record_id}.json", (record.to_json() + "\n").encode("utf-8")
    )
    return record


def load_record(ref: str, cache_dir: Path | None = None) -> MoveRecord:
    """Load a record by id (looked up in the cache dir) or by file path."""
    candidate = Path(ref).expanduser()
    named = local.probe(candidate).is_file
    path = candidate if named else record_path(ref, cache_dir)
    try:
        if named:
            raw = local.export(candidate).read()
        else:
            raw = local.area(MOVE_RECORD_DIR_NAME, cache_dir=cache_dir).read(f"{ref}.json")
        return MoveRecord.from_json(raw.decode("utf-8"))
    except (OSError, ValueError, KeyError, local.LocalRefusal) as exc:
        raise MoveRefused(f"cannot read move record {ref!r} ({path}): {exc}") from exc


def undo_move(
    record: MoveRecord,
    *,
    force: bool = False,
    config: dict[str, Any] | None = None,
) -> None:
    """Restore both repositories to the snapshots *record* took before the move.

    Refuses (nothing is changed) unless each repository is still at the commit
    the apply left and has a clean tree -- later work would otherwise be
    discarded. ``force=True`` skips that check and resets regardless.

    With *config*, an undo of a move into a surface that is NOW declared
    ``read_only`` is refused (even under ``force``): the reset would rewrite a
    mount this install never writes (athenaeum#2621).
    """
    if config is not None:
        _refuse_read_only_target(config, record.target_name)
    repos = {
        role: (_history(Path(info["repo"]), role), Path(info["repo"]), info)
        for role, info in record.repos.items()
    }
    if not force:
        for role, (history, repo, info) in repos.items():
            if history.head() != info["after"]:
                raise MoveRefused(
                    f"the {role} repository {repo} has moved on since the apply "
                    f"(expected HEAD {info['after']}); undoing would discard later "
                    "commits. Re-run with --force to reset anyway."
                )
            if not history.is_clean():
                raise MoveRefused(
                    f"the {role} repository {repo} has uncommitted changes; commit or "
                    "discard them, or re-run with --force to reset anyway."
                )
    try:
        for history, _repo, info in repos.values():
            history.restore(info["before"])
    except HistoryError as exc:
        raise MoveRefused(f"restoring a repository failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Pages a privacy rule keeps in a private store (athenaeum#4486)
# ---------------------------------------------------------------------------
#
# ``move-type`` moves one type between two shared stores and undoes it with both
# repositories. A page rule moves single pages into a location that is private, may have no
# repository, and whose old copies must go too. So each page is one storage transaction,
# recorded before it starts: a stopped run is finished by the next one from what it finds
# on disk, never from what the record hoped for.

#: The open record of one page under :data:`MOVE_RECORD_DIR_NAME`. It is there from before
#: the page is moved until nothing of it is left outside the private store.
_OPEN_PREFIX = "page-"
#: The report of one move, under the same folder. It names pages and holds no text of them.
REPORT_PREFIX = "private-"
#: Where questions that quote a moved page are kept, beside the page.
SET_ASIDE_NAME = "_questions.md"
#: The queue files, whose items may quote a page.
_QUEUES = (
    "_pending_questions.md",
    "_pending_questions_archive.md",
    "_pending_merges.md",
    "_pending_merges_archive.md",
)
#: The folders of the wiki with copies of pages a write check refused.
_PARKED_DIRS = (
    "_type_rejected",
    "_field_constraint_rejected",
    "_store_link_rejected",
)
#: What a page's move may fail with; the other pages go on.
_MOVE_ERRORS = (OSError, ValueError, BackendError, StorageConfigError, ReadOnlySurfaceError)
#: What reading one page may fail with; the other pages are still read.
_UNREADABLE = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)
#: So many words in a row, also on a page, are a quote of it.
_QUOTE_WORDS = 6


@dataclass(frozen=True)
class RuledPage:
    """A page of the wiki that a privacy rule keeps in the location *target*."""

    uid: str
    name: str
    title: str
    rule: str
    target: str


@dataclass(frozen=True)
class LeftPage:
    """A page that stays where it is although a rule selects it, or may, and why."""

    name: str
    uid: str
    reason: str


@dataclass(frozen=True)
class LinkToMoved:
    """A link on the page *source*, which stays, to the page with uid *target_uid*."""

    source: str
    source_uid: str
    target_uid: str
    kind: str
    ref: str


@dataclass(frozen=True)
class RuledPlan:
    pages: tuple[RuledPage, ...] = ()
    left: tuple[LeftPage, ...] = ()
    links: tuple[LinkToMoved, ...] = ()


@dataclass
class RuledReport:
    """What a move did. ``unfinished`` says what still holds a moved page's text because a
    step failed; the next run does those steps again."""

    moved: list[RuledPage] = field(default_factory=list)
    left: list[LeftPage] = field(default_factory=list)
    links: list[LinkToMoved] = field(default_factory=list)
    #: Moves an earlier run had started, and this one finished.
    finished: int = 0
    #: Queue items that quoted a moved page, now kept beside it.
    questions: int = 0
    #: Ledgers that still quote a moved page. They are records and are not rewritten.
    quoted_in: list[str] = field(default_factory=list)
    unfinished: list[str] = field(default_factory=list)
    #: The wiki's repository has commits that hold a moved page.
    earlier_commits: bool = False
    #: The file with this report, when a page was moved.
    kept_as: str = ""

    @property
    def silent(self) -> bool:
        return not (self.moved or self.left or self.finished or self.unfinished)

    def counts(self) -> dict[str, int]:
        """Counts only: for a log or a summary, which must not name a private page."""
        return {
            "moved": len(self.moved),
            "finished": self.finished,
            "left": len(self.left),
            "links": len(self.links),
            "questions": self.questions,
            "quoted_in": len(self.quoted_in),
            "unfinished": len(self.unfinished),
        }


def _page_names(store: StorageFacade, location: str, folder: str = "") -> list[str]:
    """The names of the pages in *folder* of *location*, not those below it."""
    names = (listed.meta.key.name for listed in store.pages.list(folder, location=location))
    here = (name for name in names if "/" not in name[len(folder) :] and name.endswith(".md"))
    return sorted(name for name in here if not name[len(folder) :].startswith(("_", ".")))


def _split(data: bytes) -> tuple[dict[str, Any], str]:
    meta, body = parse_frontmatter(data.decode("utf-8"))
    return (meta if isinstance(meta, dict) else {}), body


def _held_in(store: StorageFacade, location: str) -> dict[str, str]:
    """uid -> file name of the whole pages already in the private *location*."""
    found: dict[str, str] = {}
    folder = whole_page_name("")
    for name in _page_names(store, location, folder):
        file = name[len(folder) :]
        with contextlib.suppress(UnicodeDecodeError):
            uid = str(_split(_read_page(store, name, location) or b"")[0].get("uid") or "").strip()
            found.setdefault(uid or file, file)
    return found


def plan_ruled_pages(config: dict[str, Any] | None, store: StorageFacade) -> RuledPlan:
    """The wiki pages the privacy rules of *config* move, those they leave, and the links to
    the pages that move. Read-only; reads nothing when no rule selects pages.

    Only pages of the default wiki move. A page in another searchable store may be other
    people's too, so it is only reported.
    """
    rules = page_rules(config)
    if not rules:
        return RuledPlan()
    pages: list[RuledPage] = []
    left: list[LeftPage] = []
    refused: dict[str, str | None] = {}
    held: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    for name in _page_names(store, DEFAULT_ADAPTER_NAME):
        try:
            data = _read_page(store, name, DEFAULT_ADAPTER_NAME)
            meta, _body = _split(data or b"")
        except _UNREADABLE:
            left.append(LeftPage(name, "", "it cannot be read, so no rule can be asked"))
            continue
        if data is None:
            continue
        if not meta and data.startswith(b"---"):
            left.append(LeftPage(name, "", "its frontmatter cannot be read"))
            continue
        rule = rules.rule_for(meta)
        if rule is None:
            continue
        uid = str(meta.get("uid") or "").strip()
        if not uid:
            left.append(LeftPage(name, "", "it has no uid, so it could not be read there"))
            continue
        if rule.store not in refused:
            try:
                storage.require_whole_page_place(store, config, location=rule.store)
                held[rule.store] = _held_in(store, rule.store)
                refused[rule.store] = None
            except (*_MOVE_ERRORS, local.LocalRefusal) as exc:
                refused[rule.store] = f"{rule.store!r} cannot take it: {exc}"
        reason = refused[rule.store]
        if reason is None and uid in seen:
            reason = "another page with its uid moves"
        if reason is None:
            there = held[rule.store]
            twin = there.get(uid) or (name if name in there.values() else None)
            if twin is not None and _read_page(store, whole_page_name(twin), rule.store) != data:
                reason = f"{rule.store!r} already holds another version of it ({twin})"
        if reason is not None:
            left.append(LeftPage(name, uid, reason))
            continue
        seen.add(uid)
        title = str(meta.get("name") or "").strip()
        pages.append(RuledPage(uid, name, title, rule.name, rule.store))
    adapters = available_adapters(config)
    for location in store.locations():
        policy = adapters[location].corpus_policy if location in adapters else None
        if location == DEFAULT_ADAPTER_NAME or policy is None or not policy.in_corpus:
            continue
        with contextlib.suppress(*_UNREADABLE):
            names = [found.meta.key.name for found in store.pages.list("", location=location)]
            for name in (n for n in names if n.endswith(".md")):
                with contextlib.suppress(*_UNREADABLE):
                    meta, _body = _split(_read_page(store, name, location) or b"")
                    if rules.rule_for(meta) is not None:
                        uid = str(meta.get("uid") or "").strip()
                        why = f"it is in {location!r}; only wiki/ pages move"
                        left.append(LeftPage(name, uid, why))
    return RuledPlan(tuple(pages), tuple(left), _links_to(store, pages))


def _links_to(
    store: StorageFacade, pages: Sequence[RuledPage], *, moved: bool = False
) -> tuple[LinkToMoved, ...]:
    """The links to *pages* on the wiki pages that stay, by uid, file name, title or alias.

    *moved* says that the pages are in their private store by now."""
    if not pages:
        return ()
    going = {page.name for page in pages}
    by_ref: dict[str, str] = {}
    for page in pages:
        name = whole_page_name(page.name) if moved else page.name
        data = _read_page(store, name, page.target if moved else DEFAULT_ADAPTER_NAME)
        meta, _body = _split(data or b"")
        aliases = meta.get("aliases")
        for ref in (
            page.uid,
            page.name,
            page.name.removesuffix(".md"),
            page.title,
            *(aliases if isinstance(aliases, list) else ()),
        ):
            if ref:
                by_ref.setdefault(str(ref).strip().casefold(), page.uid)
    found: list[LinkToMoved] = []
    for name in _page_names(store, DEFAULT_ADAPTER_NAME):
        if name in going:
            continue
        try:
            meta, body = _split(_read_page(store, name, DEFAULT_ADAPTER_NAME) or b"")
        except _UNREADABLE:
            continue
        for kind, ref in extract_link_refs(meta, body):
            target = by_ref.get(ref.casefold())
            if target is not None:
                source_uid = str(meta.get("uid") or "")
                found.append(LinkToMoved(name, source_uid, target, kind, ref))
    return tuple(found)


def _read_page(store: StorageFacade, name: str, location: str) -> bytes | None:
    try:
        return store.pages.read(name, location=location)
    except (FileNotFoundError, NotFoundError):
        return None


def _hash(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _Open:
    """One open record: a page whose move was started. Holds no text of it.

    ``arrived`` is set once the page was read back from the private store. Before that, a
    file there with the page's uid may be another version that was there first.
    """

    page: RuledPage
    sha256: str
    arrived: bool = False

    @property
    def key(self) -> str:
        name = hashlib.sha256(f"{self.page.target}\0{self.page.name}".encode()).hexdigest()
        return f"{_OPEN_PREFIX}{name[:32]}.json"


class _RuledMover:
    """Moves the pages of one plan, and finishes the moves an earlier run left open."""

    def __init__(
        self,
        config: dict[str, Any] | None,
        store: StorageFacade,
        cache_dir: Path | None,
        on_step: Callable[[str], None] | None,
    ) -> None:
        self.config, self.store, self.on_step = config, store, on_step
        self.cache = resolve_cache_dir(cache_dir)
        self.records = local.area(MOVE_RECORD_DIR_NAME, cache_dir=cache_dir)
        self.report = RuledReport()
        #: What is in the private store alone by now and still has to be cleaned up after.
        self.arrived: list[_Open] = []
        #: A step of the clean-up failed, so the records stay open.
        self.failed = False

    # -- records ------------------------------------------------------------------

    def open_records(self) -> list[_Open]:
        home = storage.store_key(self.store)
        found = []
        for name in sorted(self.records.list()):
            if not name.startswith(_OPEN_PREFIX) or not name.endswith(".json"):
                continue
            try:
                raw = json.loads(self.records.read(name))
                if raw.pop("store") != home:
                    continue  # another knowledge folder that shares this cache
                sha256, arrived = raw.pop("sha256"), raw.pop("arrived") is True
                found.append(_Open(RuledPage(**raw), sha256, arrived))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self.report.unfinished.append(f"the move record {name} cannot be read")
        return found

    def _record(self, move: _Open) -> None:
        raw = {
            **asdict(move.page),
            "sha256": move.sha256,
            "arrived": move.arrived,
            "store": storage.store_key(self.store),
        }
        self.records.put(move.key, (json.dumps(raw, sort_keys=True) + "\n").encode("utf-8"))

    def _close(self, move: _Open) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.records.delete(move.key)

    # -- one page -----------------------------------------------------------------

    def move(
        self, page: RuledPage, *, replacing: str | None = None, again: bool = True
    ) -> bool:
        """Move *page*; whether it is in the private store alone now.

        *replacing* is the version of an older copy this mover itself left in the private
        store, which the page as it is now takes the place of.
        """
        meta = self.store.pages.meta(page.name, location=DEFAULT_ADAPTER_NAME)
        data = _read_page(self.store, page.name, DEFAULT_ADAPTER_NAME)
        if meta is None or data is None:
            return False
        move = _Open(page, hashlib.sha256(data).hexdigest())
        self._record(move)
        target = whole_page_name(page.name)
        twin = replacing is None and _read_page(self.store, target, page.target) == data
        try:
            with self.store.transaction(on_step=self.on_step) as txn:
                if not twin:
                    txn.put(page.target, Key("pages", target), data, expect=replacing)
                txn.delete(DEFAULT_ADAPTER_NAME, Key("pages", page.name), expect=meta.version)
        except ConflictError:
            pass  # another writer was there: what is on disk decides below
        return self.settle(move, again=again)

    def settle(self, move: _Open, *, again: bool = True) -> bool:
        """Bring *move* to one copy, from what is on disk now; whether it is the private one.

        A stopped or disturbed transaction can leave the page in both places, or, when
        another file took its name in the private store, in neither.
        """
        page = move.page
        target = whole_page_name(page.name)
        here = _read_page(self.store, page.name, DEFAULT_ADAPTER_NAME)
        meta = self.store.pages.meta(target, location=page.target)
        there = _read_page(self.store, target, page.target)
        if here is None:
            if _hash(there) == move.sha256:
                if not move.arrived:
                    move = replace(move, arrived=True)
                    self._record(move)
                self._note_arrival(move, there)
                return True
            if move.arrived and there is not None:  # it arrived, and was edited there since
                self._note_arrival(move, there)
                return True
            return self._bring_back(move, free=there is None)
        if _hash(there) == move.sha256 and meta is not None:
            # Ours, and the page is still in the wiki: as it was, or written again since.
            if again:
                same = _hash(here) == move.sha256
                return self.move(page, replacing=None if same else meta.version, again=False)
        else:
            self._close(move)  # no copy of this mover is there: a later run plans the page
        self.report.left.append(LeftPage(page.name, page.uid, "it changed while it was moved"))
        return False

    def _note_arrival(self, move: _Open, there: bytes | None) -> None:
        """*move*'s page is in the private store alone. Its undo copies go at once: they are
        whole copies of it. The rest is for :meth:`clean_up`."""
        self.arrived.append(move)
        pages = self.store.pages
        try:
            self.store.forget_undo(pages.ref(move.page.name), pages=[there])
            self.store.forget_undo(pages.ref(move.page.name, location=DEFAULT_ADAPTER_NAME))
        except UndoError as exc:
            self.failed = True
            self.report.unfinished.append(f"undo copies ({exc})")

    def _bring_back(self, move: _Open, *, free: bool) -> bool:
        """The page is in neither place: put back the copy the delete filed."""
        page = move.page
        refs = [
            self.store.pages.ref(page.name, location=DEFAULT_ADAPTER_NAME),
            self.store.pages.ref(page.name),
        ]
        for undo_id in (i for ref in refs for i in find_undo(ref, cache_dir=self.cache)):
            data = read_undo(undo_id, cache_dir=self.cache)
            if _hash(data) != move.sha256:
                continue
            if free:
                name, location = whole_page_name(page.name), page.target
            else:
                name, location = page.name, DEFAULT_ADAPTER_NAME
            self.store.pages.put(name, data, expect=None, location=location)
            if free:
                return self.settle(move)
            self._close(move)
            reason = f"{page.target!r} already holds another page under its name"
            self.report.left.append(LeftPage(page.name, page.uid, reason))
            return False
        self.report.unfinished.append(
            f"the page with uid {page.uid} is in neither place and no copy of it was found; "
            f"look for {page.name} in the history of the wiki"
        )
        return False

    # -- what else holds the page ---------------------------------------------------

    def clean_up(self) -> None:
        """Take the arrived pages out of everything outside the private store, then close
        their records. A step that fails is reported, and its records stay open."""
        if not self.arrived:
            return
        for what, step in (
            ("versions a write check refused", self._set_parked_aside),
            ("the queue of questions", self._set_questions_aside),
            ("wiki/_index.md and the page lists", self._refresh_lists),
            ("the search index", self._drop_from_search),
        ):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - one step must not keep back the others
                self.failed = True
                self.report.unfinished.append(f"{what} ({type(exc).__name__}: {exc})")
        if not self.failed:
            for move in self.arrived:
                self._close(move)

    def _texts(self) -> dict[str, _Quotes]:
        out = {}
        for move in self.arrived:
            data = _read_page(self.store, whole_page_name(move.page.name), move.page.target)
            if data is not None:
                meta, body = _split(data)
                said = [value for value in meta.values() if isinstance(value, str)]
                out[move.page.name] = _Quotes(move.page, "\n".join([body, *said]))
        return out

    def _set_parked_aside(self) -> None:
        """Keep each refused version of an arrived page beside it: it may say what the page
        does not. One with the page's own bytes is dropped."""
        parked = self.store.quarantine
        pages = {move.page.uid: move.page for move in self.arrived}
        for listed in parked.list("", location=DEFAULT_ADAPTER_NAME):
            name = listed.meta.key.name
            if name.split("/", 1)[0] not in _PARKED_DIRS:
                continue
            ref = parked.ref(name, location=DEFAULT_ADAPTER_NAME)
            data = self.store.read(ref)
            page = pages.get(page_uid(data))
            if page is None:
                continue
            if data != _read_page(self.store, whole_page_name(page.name), page.target):
                kept = whole_page_name(f"{name.replace('/', '-')}")  # "_type_rejected-<page>"
                self.store.pages.put(kept, data, location=page.target)
                self.store.forget_undo(self.store.pages.ref(kept, location=page.target))
            self.store.delete(ref)
            self.store.forget_undo(ref)

    def _set_questions_aside(self) -> None:
        """Move the queue items that quote an arrived page beside it, and note the ledgers
        that do. An item is kept word for word, so its answer is not lost."""
        quotes = self._texts()
        queues = self.store.queue
        present = [
            name
            for name in _QUEUES
            if queues.meta(name, location=DEFAULT_ADAPTER_NAME) is not None
        ]
        for queue in present:
            meta = queues.meta(queue, location=DEFAULT_ADAPTER_NAME)
            text = queues.read(queue, location=DEFAULT_ADAPTER_NAME).decode("utf-8")
            split = split_merge_blocks if "merges" in queue else split_question_blocks
            taken: dict[str, list[str]] = {}
            rest = text
            for block in split(text):
                page = next((q.page for q in quotes.values() if q.in_text(block)), None)
                if page is not None and (shorter := _without(rest, block)) is not None:
                    rest = shorter
                    taken.setdefault(page.target, []).append(block.strip())
            if meta is None or not taken:
                continue
            for target, blocks in taken.items():
                self._keep_blocks(target, blocks)
            queues.put(
                queue, rest.encode("utf-8"), expect=meta.version, location=DEFAULT_ADAPTER_NAME
            )
            self.report.questions += sum(map(len, taken.values()))
        for queue in present:  # also after a stopped run: an old copy may quote it
            ref = queues.ref(queue, location=DEFAULT_ADAPTER_NAME)
            self._forget_quoting_copies(ref, quotes.values())
        found = set()
        for space in (queues, self.store.ledgers, self.store.quarantine, self.store.state):
            for listed in space.list("", location=DEFAULT_ADAPTER_NAME):
                name = listed.meta.key.name
                with contextlib.suppress(UnicodeDecodeError, FileNotFoundError, NotFoundError):
                    ref = space.ref(name, location=DEFAULT_ADAPTER_NAME)
                    text = self.store.read(ref).decode("utf-8")
                    if any(quote.in_text(text) for quote in quotes.values()):
                        found.add(name)
        self.report.quoted_in = sorted(found)

    def _forget_quoting_copies(self, ref: Ref, quotes: Iterable[_Quotes]) -> None:
        texts = [
            read_undo(undo_id, cache_dir=self.cache).decode("utf-8", "replace")
            for undo_id in find_undo(ref, cache_dir=self.cache)
        ]
        if any(quote.in_text(text) for quote in quotes for text in texts):
            self.store.forget_undo(ref)

    def _keep_blocks(self, target: str, blocks: Sequence[str]) -> None:
        name = whole_page_name(SET_ASIDE_NAME)
        meta = self.store.pages.meta(name, location=target)
        old = _read_page(self.store, name, target)
        text = (
            "# Questions about pages in this folder\n" if old is None else old.decode("utf-8")
        )
        for block in blocks:
            if block not in text:
                text = f"{text.rstrip()}\n\n---\n\n{block}\n"
        self.store.pages.put(
            name,
            text.encode("utf-8"),
            expect=None if meta is None else meta.version,
            location=target,
        )
        # Private text: no copy of an older version belongs in the machine's undo folder.
        self.store.forget_undo(self.store.pages.ref(name, location=target))

    def _refresh_lists(self) -> None:
        from athenaeum.entity_index_cache import page_records
        from athenaeum.registry import prune_body_email_index

        index = self.store.state.ref("_index.md", location=DEFAULT_ADAPTER_NAME)
        if self.store.stat(index) is not None:
            rebuild_index(self.store, config=self.config)
            self.store.forget_undo(index)
        _found, wiki, home = compile_wiki(self.store, None)
        prune_body_email_index(wiki, [move.page.name for move in self.arrived])
        # The machine's list of pages by uid and name reads the wiki as it is now.
        page_records(
            self.store,
            self.cache,
            resolve_locator_surfaces(home, self.config),
            reader=storage.content_reader_for(home, self.config),
            stop=lambda: False,
            skipped=lambda path, exc: None,
        )

    def _drop_from_search(self) -> None:
        from athenaeum.search import index_is_of_another_wiki, remove_pages_derived_data

        if not index_is_of_another_wiki(self.store, self.cache):
            remove_pages_derived_data(self.cache, [move.page.name for move in self.arrived])


class _Quotes:
    """Whether a text names a page and holds several words in a row from it."""

    def __init__(self, page: RuledPage, body: str) -> None:
        self.page = page
        self._runs = _word_runs(body)
        names = (page.uid, page.name.removesuffix(".md"), page.title)
        self._names = [name.casefold() for name in names if name]

    def in_text(self, text: str) -> bool:
        folded = text.casefold()
        return any(name in folded for name in self._names) and not self._runs.isdisjoint(
            _word_runs(text)
        )


def _word_runs(text: str) -> frozenset[tuple[str, ...]]:
    words = re.findall(r"\w+", text.casefold())
    last = max(len(words) - _QUOTE_WORDS + 1, 1)
    return frozenset(tuple(words[i : i + _QUOTE_WORDS]) for i in range(last) if words)


def _without(text: str, block: str) -> str | None:
    """*text* without *block* and one divider; ``None`` when *block* is not in it as given."""
    block = block.strip()
    at = text.find(block)
    if at < 0:
        return None
    before, after = text[:at].rstrip(), text[at + len(block) :].lstrip()
    if before.endswith("\n---"):
        before = before[: -len("---")].rstrip()
    elif after.startswith("---\n"):
        after = after[len("---\n") :].lstrip()
    return f"{before}\n\n{after}" if after else f"{before}\n"


def move_ruled_pages(
    config: dict[str, Any] | None,
    store: StorageFacade,
    *,
    cache_dir: Path | None = None,
    on_step: Callable[[str], None] | None = None,
) -> RuledReport:
    """Move every page a privacy rule keeps in a private store there, whole.

    First finishes what an earlier, stopped run left open. The caller holds the run lock.
    With no page rule and no open record nothing is read or written. A page's bytes are not
    changed, so its label is not either. What was done is kept as a file in the machine's
    move records (:attr:`RuledReport.kept_as`): the page names must not go into a log.
    *on_step* is the transaction's hook, for a test that stands in for a crash.
    """
    mover = _RuledMover(config, store, cache_dir, on_step)
    report = mover.report
    if not page_rules(config) and not mover.open_records():
        return report
    # Taking the lease afresh replays a transaction that a killed run left half done.
    store.lease("txn").release()
    for move in mover.open_records():
        try:
            storage.require_whole_page_place(store, config, location=move.page.target)
            report.finished += int(mover.settle(move))
        except (*_MOVE_ERRORS, UndoError) as exc:
            report.unfinished.append(f"the move of the page with uid {move.page.uid}: {exc}")
    plan = plan_ruled_pages(config, store)
    settled = {(page.name, page.uid) for page in report.left}
    report.left.extend(p for p in plan.left if (p.name, p.uid) not in settled)
    for page in plan.pages:
        try:
            if mover.move(page):
                report.moved.append(page)
                storage.note_vault_page(page.target)
        except (*_MOVE_ERRORS, UndoError) as exc:
            report.unfinished.append(f"the move of the page with uid {page.uid}: {exc}")
    if mover.arrived:
        report.links.extend(_links_to(store, [move.page for move in mover.arrived], moved=True))
        repo = store.repository(DEFAULT_ADAPTER_NAME)
        _found, wiki, _home = compile_wiki(store, None)
        report.earlier_commits = repo is not None and any(
            repo.first_commit(wiki / move.page.name) for move in mover.arrived
        )
    mover.clean_up()
    if mover.arrived:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        name = f"{REPORT_PREFIX}{stamp}-{uuid.uuid4().hex[:6]}.json"
        report.kept_as = str(resolve_cache_dir(cache_dir) / MOVE_RECORD_DIR_NAME / name)
        text = json.dumps(asdict(report), indent=2, sort_keys=True) + "\n"
        mover.records.put(name, text.encode("utf-8"))
    return report
