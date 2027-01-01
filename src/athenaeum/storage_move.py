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
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import cached_property, partial
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file, storage
from athenaeum.answers import split_question_blocks
from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.decision_framing import asks_about_values_of, names_asked_about
from athenaeum.fold_bodies import FOLD_BODY_UNDO_FIELD, is_body_stripped
from athenaeum.models import opens_frontmatter, parse_frontmatter
from athenaeum.pending_merges import split_merge_blocks
from athenaeum.privacy_rules import PageRules, label_key, page_rules
from athenaeum.questions_aside import keep_questions
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    FOLDED_TEXT_PREFIX,
    BackendError,
    BackendKeyError,
    ConflictError,
    HistoryError,
    NotFoundError,
    PageLocator,
    ReadOnlySurfaceError,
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
    resolve_adapter_for_class,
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
#: So many words in a row, also on a page, are a quote of it. A text of fewer words is quoted
#: only whole.
_QUOTE_WORDS = 6
#: Frontmatter whose value says nothing about the page that a question about it would not.
_NOT_QUOTED = frozenset({"uid", "type", "name", "aliases"})
_CHANGED = "it changed while it was moved"
#: Another version under the page's uid is in the private store.
_OTHER_VERSION = "{store!r} already holds another version of it ({name})"


@dataclass(frozen=True)
class RuledPage:
    """A page of the wiki that a privacy rule keeps in the location *target*."""

    uid: str
    name: str
    title: str
    rule: str
    target: str
    #: Its file name there, when that is another one: the name was taken, or it was there.
    file: str = ""
    #: Rules that select it too and name another store, as a text for the report.
    also: str = ""
    #: Other private stores a rule names that hold a page with its uid, for the report.
    copies: str = ""

    @property
    def there(self) -> str:
        """Its ``pages`` name in the private store."""
        return whole_page_name(self.file or self.name)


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
    #: The names of the rules that select no page, here or already moved: a typing mistake?
    unused: tuple[str, ...] = ()


@dataclass
class RuledReport:
    """What a move did. ``unfinished`` says what still holds a moved page's text because a
    step failed; the next run does those steps again."""

    moved: list[RuledPage] = field(default_factory=list)
    left: list[LeftPage] = field(default_factory=list)
    links: list[LinkToMoved] = field(default_factory=list)
    #: See :attr:`RuledPlan.unused`.
    unused: list[str] = field(default_factory=list)
    #: Moves an earlier run had started, and this one finished.
    finished: int = 0
    #: Queue items that quoted a moved page, now kept beside it.
    questions: int = 0
    #: For a page that had been folded into another one: where its text from before is now.
    folded: list[str] = field(default_factory=list)
    #: Ledgers that still quote a moved page. They are records and are not rewritten.
    quoted_in: list[str] = field(default_factory=list)
    unfinished: list[str] = field(default_factory=list)
    #: Whether the wiki's repository has commits that hold a moved page; ``None`` when git
    #: could not say.
    earlier_commits: bool | None = False
    #: The file with this report, when a page was moved.
    kept_as: str = ""

    @property
    def silent(self) -> bool:
        return not (self.moved or self.left or self.finished or self.unfinished or self.unused)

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
            "unused_rules": len(self.unused),
        }


def _page_names(store: StorageFacade, location: str, folder: str = "") -> list[str]:
    """The names of the pages in *folder* of *location*, not those below it."""
    names = (listed.meta.key.name for listed in store.pages.list(folder, location=location))
    here = (name for name in names if "/" not in name[len(folder) :] and name.endswith(".md"))
    return sorted(name for name in here if not name[len(folder) :].startswith(("_", ".")))


def _split(data: bytes) -> tuple[dict[str, Any], str]:
    meta, body = parse_frontmatter(data.decode("utf-8"))
    return (meta if isinstance(meta, dict) else {}), body


def _tells_nothing(meta: Mapping[str, Any], data: bytes) -> bool:
    """Whether the page *data* has frontmatter that cannot be read."""
    return not meta and opens_frontmatter(data.decode("utf-8", "replace"))


class _Held:
    """The whole pages that are in one private location already."""

    def __init__(self, store: StorageFacade, location: str, rules: PageRules) -> None:
        self.by_uid: dict[str, str] = {}
        self.by_hash: dict[tuple[str, str | None], str] = {}
        #: The rules that select one of them.
        self.rules: set[str] = set()
        folder = whole_page_name("")
        for name in _page_names(store, location, folder):
            file = name[len(folder) :]
            with contextlib.suppress(*_UNREADABLE):
                data = _read_page(store, name, location)
                meta, _body = _split(data or b"")
                uid = str(meta.get("uid") or "").strip()
                self.by_uid.setdefault(uid or file, file)
                self.by_hash.setdefault((uid, _hash(data)), file)
                self.rules.update(rule.name for rule in rules.rules_for(meta))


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
    refused: dict[str, str] = {}
    held: dict[str, _Held] = {}
    used: set[str] = set()
    for location in dict.fromkeys(rule.store for rule in rules.rules):
        try:
            storage.require_whole_page_place(store, config, location=location)
            held[location] = _Held(store, location, rules)
            used |= held[location].rules
        except (*_MOVE_ERRORS, local.LocalRefusal) as exc:
            refused[location] = f"{location!r} cannot take it: {exc}"
            # What is there is not known, so nothing is said about these rules.
            used.update(rule.name for rule in rules.rules if rule.store == location)
    seen: set[str] = set()
    names = _page_names(store, DEFAULT_ADAPTER_NAME)
    for name in names:
        try:
            data = _read_page(store, name, DEFAULT_ADAPTER_NAME)
            meta, _body = _split(data or b"")
        except _UNREADABLE:
            left.append(LeftPage(name, "", "it cannot be read, so no rule can be asked"))
            continue
        if data is None:
            continue
        if _tells_nothing(meta, data):
            left.append(LeftPage(name, "", "its frontmatter cannot be read"))
            continue
        chosen = rules.rules_for(meta)
        if not chosen:
            continue
        rule = chosen[0]
        used.update(each.name for each in chosen)
        uid = str(meta.get("uid") or "").strip()
        if not uid:
            left.append(LeftPage(name, "", "it has no uid, so it could not be read there"))
            continue
        reason = refused.get(rule.store)
        file = ""
        if reason is None and uid in seen:
            reason = "another page with its uid moves"
        if reason is None:
            there = held[rule.store]
            file = there.by_hash.get((uid, _hash(data)), "")
            if not file and uid in there.by_uid:
                reason = _OTHER_VERSION.format(store=rule.store, name=there.by_uid[uid])
        if reason is not None:
            left.append(LeftPage(name, uid, reason))
            continue
        seen.add(uid)
        others = [f"{r.name!r} for {r.store!r}" for r in chosen[1:] if r.store != rule.store]
        title = str(meta.get("name") or "").strip()
        pages.append(
            RuledPage(
                uid, name, title, rule.name, rule.store,
                file="" if file == name else file,
                also=", ".join(others),
                copies=", ".join(
                    repr(other)
                    for other, there in held.items()
                    if other != rule.store and uid in there.by_uid
                ),
            )
        )  # fmt: skip
    for left_page, selecting in _out_of_reach(config, store, rules, set(names)):
        left.append(left_page)
        used.update(selecting)
    unused = tuple(rule.name for rule in rules.rules if rule.name not in used)
    return RuledPlan(tuple(pages), tuple(left), _links_to(store, pages), unused)


def _out_of_reach(
    config: dict[str, Any] | None, store: StorageFacade, rules: PageRules, pages: set[str]
) -> list[tuple[LeftPage, list[str]]]:
    """The files a rule selects that no move takes, each with the rules that select it.

    In the wiki, all that is not one of *pages*: a link to a file elsewhere, a file in a
    folder, one whose name starts with a dot. And the pages of the other searchable stores.
    """
    found: list[tuple[LeftPage, list[str]]] = []

    def judge(name: str, read: Callable[[], bytes | None], why: str) -> None:
        with contextlib.suppress(*_UNREADABLE, NotFoundError, BackendError):
            meta, _body = _split(read() or b"")
            selecting = [rule.name for rule in rules.rules_for(meta)]
            if selecting:
                uid = str(meta.get("uid") or "").strip()
                found.append((LeftPage(name, uid, why), selecting))

    for name, read, why in _beside_the_pages(config, store, pages):
        if read is None:
            found.append((LeftPage(name, "", why), []))
        else:
            judge(name, read, why)
    for name, location in _in_other_searchable_stores(config, store):
        read = partial(_read_page, store, name, location)
        judge(name, read, f"it is in {location!r}; only wiki/ pages move")
    return found


def _in_other_searchable_stores(
    config: dict[str, Any] | None, store: StorageFacade
) -> Iterator[tuple[str, str]]:
    """``(name, location)`` of the pages of each searchable store but the wiki."""
    adapters = available_adapters(config)
    for location in store.locations():
        policy = adapters[location].corpus_policy if location in adapters else None
        if location == DEFAULT_ADAPTER_NAME or policy is None or not policy.in_corpus:
            continue
        with contextlib.suppress(*_UNREADABLE):
            for name in [x.meta.key.name for x in store.pages.list("", location=location)]:
                if name.endswith(".md"):
                    yield name, location


def _beside_the_pages(
    config: dict[str, Any] | None, store: StorageFacade, pages: set[str]
) -> Iterator[tuple[str, Callable[[], bytes | None] | None, str]]:
    """``(name, how to read it, why no move takes it)`` of each file of the wiki that is not
    one of *pages*; nothing to read it with for a link to a file that cannot be read."""
    seen = set(pages)
    _found, wiki, home = compile_wiki(store, None)
    view = dir_view(wiki).pages
    for meta in view.list(hidden=True):
        name = meta.key.name
        if name in seen or name.split("/", 1)[0].startswith("_"):
            continue
        seen.add(name)
        why = "it is in a folder of wiki/" if "/" in name else "its name starts with a dot"
        yield name, partial(view.read, name), f"{why}; only pages directly in wiki/ move"
    reader = storage.content_reader_for(home, config)
    for name, path in PageLocator(wiki, reader=reader).iter_pages():
        if name in seen:
            continue
        try:
            text = reader.read(path)
        except (*_UNREADABLE, NotFoundError, BackendError):
            why = "it is a link to a file elsewhere, so no rule can be asked; it stays public"
            yield name, None, why
        else:
            yield name, partial(bytes, text), "it is a link; only files move"


@dataclass(frozen=True)
class KeptElsewhere:
    """The public files that a setting keeps in another location, as counts: what the
    setting says of the page and the location -> how many."""

    pages: Mapping[tuple[str, str], int]
    #: ``(file, type, location)`` of each whose type is written in a way that no setting
    #: matches, such as ``[person]``, but that compile takes for that type in a note.
    otherwise: tuple[tuple[str, str, str], ...] = ()
    #: Files no setting can be asked about, because their frontmatter cannot be read.
    unread: int = 0


def settings_of_kept_pages(config: dict[str, Any] | None) -> str:
    """A mark of the settings that keep whole pages in another location; ``""`` with none.

    Raises :class:`StorageConfigError` for settings that do not resolve."""
    rules = page_rules(config)
    routed = {
        name: to
        for name, to in routed_storage_mapping(config).items()
        if to != DEFAULT_ADAPTER_NAME
    }
    if not rules and not routed:
        return ""
    said = [[r.label, r.page_type, r.store] for r in rules.rules]
    text = json.dumps([rules.key if rules else "", said, sorted(routed.items())], default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _public_files(
    config: dict[str, Any] | None,
    store: StorageFacade,
    text_of: Callable[[str], str | None] | None = None,
) -> Iterator[tuple[str, str, Callable[[], bytes | None] | None]]:
    """``(name, location, how to read it)`` of each page :func:`plan_ruled_pages` looks at.
    A page *text_of* has the text of is not read again."""

    def known(name: str) -> bytes | None:
        text = None if text_of is None else text_of(name)
        if text is None:
            return _read_page(store, name, DEFAULT_ADAPTER_NAME)
        return text.encode("utf-8")

    names = _page_names(store, DEFAULT_ADAPTER_NAME)
    for name in names:
        yield name, DEFAULT_ADAPTER_NAME, partial(known, name)
    for name, read, _why in _beside_the_pages(config, store, set(names)):
        yield name, DEFAULT_ADAPTER_NAME, read
    for name, location in _in_other_searchable_stores(config, store):
        yield name, location, partial(_read_page, store, name, location)


def pages_kept_elsewhere(
    config: dict[str, Any] | None,
    store: StorageFacade,
    text_of: Callable[[str], str | None] | None = None,
) -> KeptElsewhere:
    """The public files that belong in another location: by a privacy rule, which is asked as
    :func:`plan_ruled_pages` asks it, or by where new pages of their type go. Read-only;
    reads nothing when no setting keeps pages elsewhere, and no wiki page *text_of* gives."""
    if not settings_of_kept_pages(config):
        return KeptElsewhere({})
    rules = page_rules(config)
    routed = routed_storage_mapping(config)
    named = {label_key(name): name for name in routed}
    folded = {
        storage.fold_type(name): (name, to)
        for name, to in routed.items()
        if to != DEFAULT_ADAPTER_NAME
    }
    found: Counter[tuple[str, str]] = Counter()
    otherwise: list[tuple[str, str, str]] = []
    unread = 0
    for name, here, read in _public_files(config, store, text_of):
        try:
            data = None if read is None else read()
            meta, _body = _split(data or b"")
        except (*_UNREADABLE, NotFoundError, BackendError):
            unread += 1
            continue
        if data is None:
            unread += read is None  # otherwise it is gone since
            continue
        if _tells_nothing(meta, data):
            unread += 1
            continue
        rule = rules.rule_for(meta)
        kind = str(meta.get("type") or "")
        if rule is not None:
            target = rule.store
            what = (
                f"with the label {rule.label!r}"
                if rule.label is not None
                else f"of type {rule.page_type!r}"
            )
        else:
            target = resolve_adapter_for_class(kind, config).name
            own = named.get(label_key(kind))
            what = "of another type" if own is None else f"of type {own!r}"
        if target != DEFAULT_ADAPTER_NAME:
            if target != here:
                public = "" if here == DEFAULT_ADAPTER_NAME else f" in {here!r}"
                found[what + public, target] += 1
            continue
        said, readable = storage.raw_file_types(name, data.decode("utf-8"))
        may_be = sorted(folded[each] for each in said & folded.keys() if folded[each][1] != here)
        if may_be:
            otherwise.append((name, *may_be[0]))
        elif not readable:
            unread += 1
    return KeptElsewhere(dict(found), tuple(otherwise), unread)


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
        name = page.there if moved else page.name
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


class _OtherVersion(Exception):
    """The private store has another version of the page already."""


class _RuledMover:
    """Moves the pages of one plan, and finishes the moves an earlier run left open.

    The copy in the private store is written and read back first; only then does the page
    leave the wiki. So a stopped move leaves both, or the private one.
    """

    def __init__(
        self,
        config: dict[str, Any] | None,
        store: StorageFacade,
        cache_dir: Path | None,
        on_step: Callable[[str], None] | None,
    ) -> None:
        self.config, self.store = config, store
        self.step = on_step or (lambda label: None)
        #: Where the store files its undo copies, and where the caller's search index is.
        #: One folder, unless the caller works with another.
        self.undo_cache = storage.store_cache_dir(store)
        self.cache = self.undo_cache if cache_dir is None else resolve_cache_dir(cache_dir)
        self.records = local.area(MOVE_RECORD_DIR_NAME, cache_dir=self.cache)
        self.report = RuledReport()
        #: What is in the private store alone by now and still has to be cleaned up after.
        self.arrived: list[_Open] = []
        #: A step of the clean-up failed, so the records stay open.
        self.failed = False
        #: The uids of folded pages whose text could not be kept yet: only their undo copy
        #: has it, so that one stays.
        self.unkept: set[str] = set()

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

    def _record(self, move: _Open) -> _Open:
        raw = {
            **asdict(move.page),
            "sha256": move.sha256,
            "arrived": move.arrived,
            "store": storage.store_key(self.store),
        }
        self.records.put(move.key, (json.dumps(raw, sort_keys=True) + "\n").encode("utf-8"))
        return move

    def _close(self, move: _Open) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.records.delete(move.key)

    # -- one page -----------------------------------------------------------------

    def _there(self, page: RuledPage) -> bytes | None:
        return _read_page(self.store, page.there, page.target)

    def _leave(self, page: RuledPage, reason: str) -> bool:
        self.report.left.append(LeftPage(page.name, page.uid, reason))
        return False

    def _free_name(self, target: str, file: str, data: bytes, *, but: set[str], uid: str) -> str:
        """The first of *file*, ``<file>-2``, ``<file>-3``, ... in *target* that is free or has
        the bytes *data* already. *but* are names a write found taken. Raises
        :class:`_OtherVersion` for one with *uid*."""
        stem = file.removesuffix(".md")
        for number in count(1):
            name = file if number == 1 else f"{stem}-{number}.md"
            there = _read_page(self.store, whole_page_name(name), target)
            if there is None and name in but:
                continue  # taken, though it cannot be read: another case of the letters
            if there is None or there == data:
                return name
            if uid and page_uid(there) == uid:
                raise _OtherVersion(_OTHER_VERSION.format(store=target, name=name))
        raise AssertionError("count() has no end")

    def _keep(self, page: RuledPage, data: bytes, *, beside: bool = False) -> _Open:
        """Write *data* to the private store under a name that is free, or find it there.

        Nothing is replaced: whoever has the name keeps it. The name is recorded before the
        file is written, so a run that is stopped here is finished under that name. With
        *beside* another version of the page is no reason not to keep this one."""
        taken: set[str] = set()
        while True:
            file = self._free_name(
                page.target, page.file or page.name, data, but=taken, uid="" if beside else page.uid
            )
            page = replace(page, file="" if file == page.name else file)
            move = self._record(_Open(page, hashlib.sha256(data).hexdigest()))
            self.step("recorded")
            if self._there(page) != data:
                try:
                    self.store.pages.put(page.there, data, expect=None, location=page.target)
                except ConflictError:
                    taken.add(file)
                    continue
            return move

    def move(self, page: RuledPage, *, again: bool = True, over: str | None = None) -> bool:
        """Move *page*; whether it is in the private store alone now.

        *over* is the version of an older copy this mover itself left in the private store,
        which the page as it is now takes the place of.
        """
        meta = self.store.pages.meta(page.name, location=DEFAULT_ADAPTER_NAME)
        data = _read_page(self.store, page.name, DEFAULT_ADAPTER_NAME)
        if meta is None or data is None:
            return False
        try:
            if over is None:
                move = self._keep(page, data)
            else:  # recorded after: until then the older copy there is known as ours
                self.store.pages.put(page.there, data, expect=over, location=page.target)
                move = self._record(_Open(page, hashlib.sha256(data).hexdigest()))
        except _OtherVersion as exc:
            return self._leave(page, str(exc))
        except ConflictError:
            return self._leave(page, _CHANGED)
        self.step("step:0")
        if self._there(move.page) != data:
            self._close(move)
            return self._leave(page, f"the copy in {page.target!r} was changed by another writer")
        with contextlib.suppress(ConflictError):  # written again: decided below
            self.store.pages.delete(page.name, expect=meta.version, location=DEFAULT_ADAPTER_NAME)
        self.step("step:1")
        return self.settle(move, again=again)

    def settle(self, move: _Open, *, again: bool = True) -> bool:
        """Bring *move* to one copy, from what is on disk now; whether it is the private one."""
        page = move.page
        here = _read_page(self.store, page.name, DEFAULT_ADAPTER_NAME)
        there = self._there(page)
        ours = _hash(there) == move.sha256
        if here is None:
            if ours and not move.arrived:
                move = self._record(replace(move, arrived=True))
            if ours or (move.arrived and there is not None):  # or edited there since
                self._note_arrival(move)
                return True
            return self._bring_back(move)
        if not ours:
            self._close(move)  # stopped before the copy was made: the plan has the page again
            return False
        if not again:
            return self._leave(page, _CHANGED)
        if _hash(here) == move.sha256:
            return self.move(page, again=False)
        meta = self.store.pages.meta(page.there, location=page.target)
        return self.move(page, again=False, over=None if meta is None else meta.version)

    def _note_arrival(self, move: _Open) -> None:
        """*move*'s page is in the private store alone. Its undo copies go at once: they are
        whole copies of it. The rest is for :meth:`clean_up`, also the copies under its uid."""
        self.arrived.append(move)
        try:
            self._keep_folded_text(move.page)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the only copy stays
            self.failed = True
            self.unkept.add(move.page.uid)
            self.report.unfinished.append(
                f"the text that {move.page.name} had before its fold ({type(exc).__name__}: {exc})"
            )
            return
        pages = self.store.pages
        try:
            self.store.forget_undo(pages.ref(move.page.name))
            self.store.forget_undo(pages.ref(move.page.name, location=DEFAULT_ADAPTER_NAME))
        except UndoError as exc:
            self.failed = True
            self.report.unfinished.append(f"undo copies ({exc})")

    def _keep_folded_text(self, page: RuledPage) -> None:
        """Write the text a folded page had beside it, before its undo copies go: the page
        itself is only a stub by then, and no other copy need exist."""
        meta, body = _split(self._there(page) or b"")
        if not is_body_stripped(meta, body):
            return
        file = f"{FOLDED_TEXT_PREFIX}{page.name}"
        try:
            data = read_undo(str(meta[FOLD_BODY_UNDO_FIELD]), cache_dir=self.undo_cache)
        except UndoError:
            kept_before = _folded_texts(self.store, page.target, page.uid)
            where = (
                f"An earlier move kept {', '.join(kept_before)} in {page.target!r}"
                if kept_before
                else "It may be in the history of the wiki"
            )
            self.report.folded.append(
                f"{page.name} had been folded, and its text from before is not in the undo "
                f"folder of this machine. {where}"
            )
            return
        kept = whole_page_name(self._free_name(page.target, file, data, but=set(), uid=""))
        if _read_page(self.store, kept, page.target) is None:
            self.store.pages.put(kept, data, expect=None, location=page.target)
        if _read_page(self.store, kept, page.target) != data:
            raise ConflictError(f"{kept} in {page.target!r} was changed by another writer")
        self.report.folded.append(
            f"{page.name} had been folded; its text from before is in {kept} of {page.target!r}"
        )

    def _bring_back(self, move: _Open) -> bool:
        """The page is in neither place: another writer took the private copy away or replaced
        it, after it was read back. The undo copy of the wiki page is kept in the private store
        again, under a free name; never in the wiki, which may refuse it by now."""
        page = move.page
        refs = [
            self.store.pages.ref(page.name, location=DEFAULT_ADAPTER_NAME),
            self.store.pages.ref(page.name),
        ]
        for undo_id in (i for ref in refs for i in find_undo(ref, cache_dir=self.undo_cache)):
            data = read_undo(undo_id, cache_dir=self.undo_cache)
            if _hash(data) == move.sha256:
                return self.settle(self._keep(page, data, beside=True))
        self.report.unfinished.append(
            f"the page with uid {page.uid} is in neither place and no copy of it was found; "
            f"look for {page.name} in the history of the wiki"
        )
        return False

    # -- what else holds the page ---------------------------------------------------

    def clean_up(self) -> None:
        """Take the arrived pages out of everything outside the private store. A step that
        fails is reported, and the records stay open, so the next run does all of them."""
        if not self.arrived:
            return
        for what, step in (
            ("versions a write check refused", self._set_parked_aside),
            ("the queue of questions", self._set_questions_aside),
            ("wiki/_index.md and the page lists", self._refresh_lists),
            ("the search index", self._drop_from_search),
            ("undo copies", self._forget_copies),
        ):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - one step must not keep back the others
                self.failed = True
                self.report.unfinished.append(f"{what} ({type(exc).__name__}: {exc})")

    def finish(self) -> None:
        """Say what the clean-up leaves, keep the report, and close the records. What cannot
        be found out only changes the report."""
        if self.arrived or page_rules(self.config):
            uids = [move.page.uid for move in self.arrived]
            try:
                storage.remember_private_pages(self.store, self.config, moved=uids)
            except (*_MOVE_ERRORS, local.LocalRefusal) as exc:
                self.failed = True
                self.report.unfinished.append(f"the list of pages in private stores ({exc})")
        if not self.arrived:
            return
        report = self.report
        try:
            report.links.extend(
                _links_to(self.store, [move.page for move in self.arrived], moved=True)
            )
        except Exception as exc:  # noqa: BLE001 - the pages are moved, whatever links to them
            report.unfinished.append(f"the list of links to the pages ({type(exc).__name__})")
        try:
            repo = self.store.repository(DEFAULT_ADAPTER_NAME)
            _found, wiki, _home = compile_wiki(self.store, None)
            report.earlier_commits = repo is not None and any(
                [bool(repo.first_commit(wiki / move.page.name)) for move in self.arrived]
            )
        except Exception:  # noqa: BLE001 - git trouble, or a repository without a commit
            report.earlier_commits = None
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        name = f"{REPORT_PREFIX}{stamp}-{uuid.uuid4().hex[:6]}.json"
        report.kept_as = str(self.cache / MOVE_RECORD_DIR_NAME / name)
        text = json.dumps(asdict(report), indent=2, sort_keys=True) + "\n"
        self.records.put(name, text.encode("utf-8"))
        if not self.failed:
            for move in self.arrived:
                self._close(move)

    def _quotes(self) -> dict[str, _Quotes]:
        out = {}
        for move in self.arrived:
            data = self._there(move.page)
            if data is not None:
                out[move.page.name] = _Quotes(move.page, data, self._names_that_stay)
        return out

    @cached_property
    def _names_that_stay(self) -> set[str]:
        """The titles and aliases of the pages of the wiki. One of them says nothing about a
        private page that has it too."""
        found = set()
        for name in _page_names(self.store, DEFAULT_ADAPTER_NAME):
            with contextlib.suppress(*_UNREADABLE):
                meta, _body = _split(_read_page(self.store, name, DEFAULT_ADAPTER_NAME) or b"")
                aliases = meta.get("aliases")
                found.add(_folded(str(meta.get("name") or "")))
                found.update(
                    _folded(str(each)) for each in (aliases if isinstance(aliases, list) else ())
                )
        return found

    def _set_parked_aside(self) -> None:
        """Keep each refused version of an arrived page beside it: it may say what the page
        does not. One with the page's own bytes is dropped. None takes another's place."""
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
            if data != self._there(page):
                file = name.replace("/", "-")  # "_type_rejected-<page>"
                kept = whole_page_name(
                    self._free_name(page.target, file, data, but=set(), uid="")
                )
                if _read_page(self.store, kept, page.target) is None:
                    self.store.pages.put(kept, data, expect=None, location=page.target)
            self.store.delete(ref)
            self.store.forget_undo(ref)

    def _set_questions_aside(self) -> None:
        """Move the queue items that name or quote an arrived page beside it, and note the ledgers
        that do. An item is kept word for word, so its answer is not lost."""
        quotes = self._quotes()
        queues = self.store.queue
        if (closed := queue_file.problem(queues)) is not None:
            raise closed
        for queue in _QUEUES:
            meta = queues.meta(queue, location=DEFAULT_ADAPTER_NAME)
            if meta is None:
                continue
            text = queue_file.read_from(queues, queue, location=DEFAULT_ADAPTER_NAME) or ""
            split = split_merge_blocks if "merges" in queue else split_question_blocks
            taken: dict[str, list[str]] = {}
            rest = text
            for block in split(text):
                page = next(
                    (q.page for q in quotes.values() if q.names(block) or q.in_text(block)), None
                )
                if page is not None and (shorter := _without(rest, block)) is not None:
                    rest = shorter
                    taken.setdefault(page.target, []).append(block.strip())
            if not taken:
                continue
            for target, blocks in taken.items():
                keep_questions(self.store, target, blocks)
            queues.put(
                queue, rest.encode("utf-8"), expect=meta.version, location=DEFAULT_ADAPTER_NAME
            )
            self.report.questions += sum(map(len, taken.values()))
        found = set()
        for space in (queues, self.store.ledgers, self.store.quarantine, self.store.state):
            for listed in space.list("", location=DEFAULT_ADAPTER_NAME):
                name = listed.meta.key.name
                with contextlib.suppress(UnicodeDecodeError, FileNotFoundError, NotFoundError):
                    ref = space.ref(name, location=DEFAULT_ADAPTER_NAME)
                    text = self.store.read(ref).decode("utf-8")
                    if any(q.names(text) or q.in_text(text) for q in quotes.values()):
                        found.add(name)
        self.report.quoted_in = sorted(found)

    def _forget_copies(self) -> None:
        """Remove the undo copies that hold text of an arrived page: refused versions of it,
        queues that quoted it, and what a killed run left half written."""
        quotes = self._quotes()
        uids = {move.page.uid for move in self.arrived}

        def ours(ref: Mapping[str, Any] | None, data: bytes) -> bool:
            if ref is not None and ref["namespace"] in ("pages", "quarantine"):
                return page_uid(data) in uids - self.unkept
            if ref is not None and ref["namespace"] != "queue":
                return False
            text = data.decode("utf-8", "replace")
            if ref is None and any(f"uid: {uid}" in text for uid in uids):
                return True
            if ref is not None and any(q.names(text) for q in quotes.values()):
                return True  # a queue
            return any(quote.in_text(text) for quote in quotes.values())

        storage.forget_matching(ours, cache_dir=self.undo_cache)

    def _refresh_lists(self) -> None:
        from athenaeum.entity_index_cache import page_records
        from athenaeum.registry import prune_body_email_index

        index = self.store.state.ref("_index.md", location=DEFAULT_ADAPTER_NAME)
        if self.store.meta(index) is not None:
            rebuild_index(self.store, config=self.config)
            self.store.forget_undo(index)
        _found, wiki, home = compile_wiki(self.store, None)
        prune_body_email_index(wiki, [move.page.name for move in self.arrived])
        # The machine's list of pages by uid and name reads the wiki as it is now.
        for cache in {self.cache, self.undo_cache}:
            page_records(
                self.store,
                cache,
                resolve_locator_surfaces(home, self.config),
                reader=storage.content_reader_for(home, self.config),
                stop=lambda: False,
                skipped=lambda path, exc: None,
            )

    def _drop_from_search(self) -> None:
        from athenaeum.search import index_is_of_another_wiki, remove_pages_derived_data

        for cache in {self.cache, self.undo_cache}:
            if not index_is_of_another_wiki(self.store, cache):
                remove_pages_derived_data(cache, [move.page.name for move in self.arrived])


def _folded_texts(store: StorageFacade, location: str, wanted: str) -> list[str]:
    """The ``pages`` names in *location* of the texts that a folded page had, by the uid or
    the file name of the page. More than one when it was folded again."""
    file = f"{FOLDED_TEXT_PREFIX}{wanted.removesuffix('.md')}.md"
    start = whole_page_name(FOLDED_TEXT_PREFIX)
    names = [listed.meta.key.name for listed in store.pages.list(start, location=location)]
    uid = page_uid(_read_page(store, whole_page_name(file), location)) or wanted
    return [name for name in sorted(names) if page_uid(_read_page(store, name, location)) == uid]


def find_folded_texts(
    config: dict[str, Any] | None, store: StorageFacade, wanted: str
) -> tuple[str, list[str]] | None:
    """``(location, names there)`` of the texts that a folded page had before a privacy rule
    moved its stub to a private store; ``None`` as well once the page beside is whole again.
    *wanted* is the uid or the file name of the page. For
    the owner's own commands: nobody else may learn that such a page exists."""
    for location in sorted(storage.whole_page_stores(store, config)):
        with contextlib.suppress(*_UNREADABLE, NotFoundError, BackendError, ReadOnlySurfaceError):
            names = _folded_texts(store, location, wanted)
            uid = page_uid(_read_page(store, names[0], location)) if names else ""
            page = storage.private_page_with(store, config, uid)
            data = None if page is None else dir_view(page.parent).pages.read(page.name)
            if names and (data is None or is_body_stripped(*_split(data))):
                return location, names
    return None


class _Quotes:
    """Whether a text names a page and says something the page says.

    That is several words in a row from its body or from one frontmatter value; for a body or
    a value of fewer words, all of them, two at least. A shorter quote is not found, nor one
    in a text that does not name the page by its title, alias, uid or file name.
    """

    def __init__(self, page: RuledPage, data: bytes, public: set[str]) -> None:
        self.page = page
        meta, body = _split(data)
        aliases = meta.get("aliases")
        said = [page.title, *(str(x) for x in (aliases if isinstance(aliases, list) else ()))]
        titles = [_folded(name.strip()) for name in said if name.strip()]
        #: Its title and aliases that no page of the wiki has.
        self._titles = {name for name in titles if name not in public}
        self._names = [_folded(page.uid), _folded(page.name.removesuffix(".md")), *titles]
        self._names = [name for name in self._names if name]
        title = _words(page.title)
        lines = [line for line in body.splitlines() if _words(line) != title]
        said = [
            each
            for key, value in meta.items()
            if key not in _NOT_QUOTED
            for each in (value if isinstance(value, list) else [value])
            if isinstance(each, str)
        ]
        #: Length -> the runs of so many words.
        self._runs: dict[int, set[tuple[str, ...]]] = {}
        for words in map(_words, ["\n".join(lines), *said]):
            size = min(len(words), _QUOTE_WORDS)
            if size >= 2 and not all(word.isdigit() for word in words):  # no date
                self._runs.setdefault(size, set()).update(_runs_of(words, size))

    def names(self, text: str) -> bool:
        """Whether an item of a queue in *text* names the page: its uid or file name anywhere,
        or its title or an alias, whole, as what the item is about. Such a name does not count
        when a page of the wiki has it too."""
        folded = _folded(_plain(text))
        uid, stem = map(_folded, (self.page.uid, self.page.name.removesuffix(".md")))
        # A short number can be a year, and one word can be any word.
        before = "" if len(uid) > 4 or not uid.isdigit() else r"uid\W{0,3}"
        after = "" if re.search(r"[-\d]", stem) else r"\.md"
        if re.search(rf"(?<!\w){before}{re.escape(uid)}(?!\w)", folded) or re.search(
            rf"(?<![\w-]){re.escape(stem)}{after}(?![\w-])", folded
        ):
            return True
        return any(
            name in self._titles or any(_lists(name, title) for title in self._titles)
            for name in names_asked_about(folded)
        ) or any(
            " " in title and re.search(rf"(?<!\w){re.escape(title)}(?!\w)", source)
            for source in re.findall(r"(?m)^## .*\(from (.*)\)$", folded)
            for title in self._titles
        )

    def in_text(self, text: str) -> bool:
        if asks_about_values_of(text, self.page.uid):
            return True  # it quotes nothing, and says what is on the page
        folded = _folded(_plain(text))
        if not any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)", folded) for n in self._names):
            return False
        words = _words(folded)
        return any(not runs.isdisjoint(_runs_of(words, n)) for n, runs in self._runs.items())


def _lists(names: str, name: str) -> bool:
    """Whether *name* is one of *names*, a list with commas. A name can have a comma too."""
    return re.search(rf"(?:^|, ){re.escape(name)}(?:, |$)", names) is not None


def _folded(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", _folded(text))


def _runs_of(words: Sequence[str], size: int) -> Iterable[tuple[str, ...]]:
    return zip(*(words[start:] for start in range(size)), strict=False)


def _plain(text: str) -> str:
    """*text* with each line that is a JSON object replaced by the texts in it: JSON writes
    a letter with an accent, and a line break, as an escape."""

    def texts(value: object) -> Iterable[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for key, each in value.items():
                yield str(key)
                yield from texts(each)
        elif isinstance(value, list):
            for each in value:
                yield from texts(each)

    lines = []
    for line in text.splitlines():
        if line.startswith("{"):
            with contextlib.suppress(ValueError, RecursionError):
                line = "\n".join(texts(json.loads(line)))
        lines.append(line)
    return "\n".join(lines)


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
    *cache_dir* is where the caller's search index is, when that is not the store's own
    machine folder; both are cleaned. *on_step* is called between the steps of a page, for a
    test that stands in for a crash.
    """
    mover = _RuledMover(config, store, cache_dir, on_step)
    report = mover.report
    started = mover.open_records()
    if not page_rules(config) and not started:
        return report
    for move in started:
        try:
            storage.require_whole_page_place(store, config, location=move.page.target)
            report.finished += int(mover.settle(move))
        except (*_MOVE_ERRORS, UndoError) as exc:
            report.unfinished.append(f"the move of the page with uid {move.page.uid}: {exc}")
    plan = plan_ruled_pages(config, store)
    report.unused.extend(plan.unused)
    settled = {(page.name, page.uid) for page in report.left}
    report.left.extend(p for p in plan.left if (p.name, p.uid) not in settled)
    for page in plan.pages:
        try:
            if mover.move(page):
                report.moved.append(mover.arrived[-1].page)
                storage.note_vault_page(page.target)
        except (*_MOVE_ERRORS, UndoError) as exc:
            report.unfinished.append(f"the move of the page with uid {page.uid}: {exc}")
    mover.clean_up()
    mover.finish()
    return report
