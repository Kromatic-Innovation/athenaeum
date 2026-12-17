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

Every target-surface rule lives in :func:`validate_move_target`: the one place
to add a further refusal (for example a read-only surface).

This module does not touch the search index: the caller (the CLI) reindexes
after an apply or an undo, because page names in the index change with the
surface.

Layering: L4 domain module. Imports :mod:`athenaeum.storage`,
:mod:`athenaeum.storage.filestore`, :mod:`athenaeum.store_links`, :mod:`athenaeum.models`.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import resolve_cache_dir
from athenaeum.models import parse_frontmatter
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    BackendKeyError,
    ConflictError,
    HistoryError,
    PageLocator,
    ReadOnlySurfaceError,
    Repository,
    StorageAdapter,
    available_adapters,
    dir_view,
    local,
    open_store,
    read_file,
    repository,
    resolve_locator_surfaces,
    routed_storage_mapping,
)
from athenaeum.store_links import LinkViolation, scan_links_after_move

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
    store: storage.StoreArg | None,
    target_name: str,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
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
    res = storage.merge_legacy(store, knowledge_root=knowledge_root)
    root_path = storage.legacy_path(res, "knowledge_root")
    root = storage.location_destination(res.store, config, location=target_name).root
    wiki_root = local.probe(storage.legacy_path(res, "wiki_root")).resolved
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
    store: storage.StoreArg | None,
    entity_type: str,
    target_name: str,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> MovePlan:
    """Plan moving every wiki page of *entity_type* to *target_name* (read-only)."""
    entity_type = entity_type.strip()
    if not entity_type:
        raise MoveRefused("an entity type is required")
    res = storage.merge_legacy(store, knowledge_root=knowledge_root)
    target = validate_move_target(config, res.store, target_name)
    wiki_root = storage.legacy_path(res, "wiki_root")
    locator = PageLocator(
        wiki_root, resolve_locator_surfaces(storage.legacy_path(res, "knowledge_root"), config)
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
            storage.legacy_path(res, "knowledge_root"), {m.src: target_name for m in moves}, config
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
    store: storage.StoreArg | None = None,
    *,
    cache_dir: Path | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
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
