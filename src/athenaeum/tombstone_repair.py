# SPDX-License-Identifier: Apache-2.0
"""``athenaeum repair --tombstone-status`` / ``--tombstone-pairs`` (issue athenaeum#3541).

Two repairs for fold tombstones that drifted from the shape a fold stamps:

* **Status** (:func:`repair_tombstone_status`): a page that carries a
  ``folded_into:`` target but whose ``status:`` is not a tombstone status (a
  post-compile pass once overwrote ``folded`` with ``contradiction-flagged``)
  gets ``status: folded`` back. Only ``status`` is rewritten.
* **Same-uid pairs** (:func:`repair_tombstone_pairs`): the uid-prefix filename
  migration left an unprefixed ``<slug>.md`` next to ``<uid>-<slug>.md``. When
  BOTH files are tombstones of one page (the same fold target), the
  unprefixed copy is removed, the prefixed file is kept, and any other
  ``folded_into`` naming the removed stem is repointed to the kept one. A pair
  with a live file, a pair whose tombstones disagree on their target, and any
  other shape of shared uid (two different pages) are only REPORTED: a genuine
  collision is never auto-resolved (athenaeum#2993).

Both are dry-run by default; ``apply=True`` writes (the CLI takes the run
lock first). Layering: L4, beside :mod:`athenaeum.fold_target_repair`, whose
ledger rewrite it reuses.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum.fold_target_repair import _rewrite_ledger_canonical_slugs
from athenaeum.models import (
    FOLDED_INTO_FIELD,
    TOMBSTONE_STATUS,
    TOMBSTONE_STATUSES,
    has_stacked_frontmatter,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    tombstone_target,
)
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    DirView,
    NoCallerError,
    dir_view,
    local,
    require_writable_paths,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

_READ_ERRORS = (OSError, local.LocalRefusal, UnicodeDecodeError, BackendKeyError)
_REFUSALS = (AccessDenied, NoCallerError, local.LocalRefusal)
_MAX_RETRIES = 5


@dataclass
class TombstoneRepairReport:
    """Result of one repair pass (either mode)."""

    pages_scanned: int = 0
    #: Status mode: (page name, old status) restored (or that would be).
    status_changes: list[tuple[str, object]] = field(default_factory=list)
    #: Pairs mode: (removed name, kept name) for each duplicate dropped (or that would be).
    removed: list[tuple[str, str]] = field(default_factory=list)
    #: Pairs mode: (page name, old folded_into, new folded_into).
    repointed: list[tuple[str, str, str]] = field(default_factory=list)
    #: Pairs with a live file: reported, never removed. Each is the file names.
    live_pairs: list[tuple[str, ...]] = field(default_factory=list)
    #: Shared-uid groups this pass will not touch (genuine collisions, divergent
    #: targets, or an unfamiliar shape): (uid, file names).
    unresolved: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    ledger_records_updated: int = 0
    #: Stacked mode: pages merged back into one block (or that would be).
    unstacked: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def actionable(self) -> int:
        return len(self.status_changes) + len(self.removed) + len(self.unstacked)


def _names(view: DirView) -> list[str]:
    return sorted(
        m.key.name
        for m in view.pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith("_")
    )


def _read(view: DirView, name: str):
    found = view.pages.meta(name)
    raw = view.pages.read(name) if found is not None else None
    if found is None or raw is None:
        raise FileNotFoundError(name)
    meta, body = parse_frontmatter(raw.decode("utf-8"))
    return found, (meta if isinstance(meta, dict) else {}), body


def repair_tombstone_status(
    store: StorageFacade,
    *,
    apply: bool = False,
) -> TombstoneRepairReport:
    """Restore ``status: folded`` on every page with ``folded_into:`` but another status."""
    report = TombstoneRepairReport()
    wiki_path = store.directory("wiki")
    view = dir_view(wiki_path)
    if not view.present():
        return report
    for name in _names(view):
        report.pages_scanned += 1
        for attempt in range(_MAX_RETRIES):
            try:
                found, meta, body = _read(view, name)
            except _READ_ERRORS as exc:
                report.errors.append((name, str(exc)))
                break
            target = meta.get(FOLDED_INTO_FIELD)
            if (
                not isinstance(target, str)
                or not target.strip()
                or meta.get("status") in TOMBSTONE_STATUSES
            ):
                break
            old = meta.get("status")
            if not apply:
                report.status_changes.append((name, old))
                break
            require_writable_paths([wiki_path / name], wiki_path.parent, op="tombstone repair")
            new_meta = dict(meta)
            new_meta["status"] = TOMBSTONE_STATUS
            try:
                view.pages.put(
                    name,
                    (render_frontmatter(new_meta) + body).encode("utf-8"),
                    expect=found.version,
                )
            except ConflictError as exc:
                if attempt == _MAX_RETRIES - 1:
                    report.errors.append((name, str(exc)))
                continue
            except _REFUSALS:
                raise
            except OSError as exc:
                report.errors.append((name, str(exc)))
                break
            report.status_changes.append((name, old))
            break
    return report


#: The only keys a fold ever stacked on top of a page (athenaeum#4151).
_STACKED_KEYS = ("aliases", "merge_rejected_with")


def _unstack(text: str) -> str | None:
    """*text* with each stacked block merged into the one below it, or ``None`` when
    the stack is not the shape a fold left. Line breaks come out as LF."""
    text = text.replace("\r\n", "\n")
    meta, body = parse_frontmatter(text)
    carried: dict[str, list] = {}
    while has_stacked_frontmatter(text):
        if not meta or set(meta) - set(_STACKED_KEYS):
            return None
        for key, value in meta.items():
            if not isinstance(value, list):
                return None
            carried.setdefault(key, []).extend(value)
        text = body.lstrip()
        meta, body = parse_frontmatter(text)
    if not carried or not any(k in meta for k in ("uid", "type", "name")):
        return None
    merged = dict(meta)
    for key, values in carried.items():
        existing = merged.get(key)
        items = list(existing) if isinstance(existing, list) else []
        items += [v for v in values if v not in items]
        merged[key] = items
    return render_frontmatter(merged) + body


def repair_stacked_frontmatter(
    store: StorageFacade,
    *,
    apply: bool = False,
) -> TombstoneRepairReport:
    """Merge a stacked ``aliases:``-only block into the page's own block (athenaeum#4151)."""
    report = TombstoneRepairReport()
    wiki_path = store.directory("wiki")
    view = dir_view(wiki_path)
    if not view.present():
        return report
    for name in _names(view):
        report.pages_scanned += 1
        for attempt in range(_MAX_RETRIES):
            try:
                found = view.pages.meta(name)
                raw = view.pages.read(name) if found is not None else None
                if found is None or raw is None:
                    break
                text = raw.decode("utf-8")
            except _READ_ERRORS as exc:
                report.errors.append((name, str(exc)))
                break
            if not has_stacked_frontmatter(text):
                break
            fixed = _unstack(text)
            if fixed is None:
                report.unresolved.append(("stacked", (name,)))
                break
            if apply:
                require_writable_paths([wiki_path / name], wiki_path.parent, op="repair")
                try:
                    view.pages.put(name, fixed.encode("utf-8"), expect=found.version)
                except ConflictError as exc:
                    if attempt == _MAX_RETRIES - 1:
                        report.errors.append((name, str(exc)))
                    continue
                except _REFUSALS:
                    raise
                except OSError as exc:
                    report.errors.append((name, str(exc)))
                    break
            report.unstacked.append(name)
            break
    return report


def _target_key(target: str | None, uids: set[str]) -> str | None:
    """A fold target with any leading ``<uid>-`` of a page in this wiki dropped,
    so a bare slug and its uid-prefixed filename stem compare equal."""
    if not target:
        return None
    key = target.strip().lower()
    head, sep, rest = key.partition("-")
    return rest if sep and head in uids else key


def repair_tombstone_pairs(
    store: StorageFacade,
    *,
    apply: bool = False,
) -> TombstoneRepairReport:
    """Drop the unprefixed duplicate of each both-tombstone same-uid pair (see module doc)."""
    report = TombstoneRepairReport()
    wiki_path = store.directory("wiki")
    view = dir_view(wiki_path)
    if not view.present():
        return report
    by_uid: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for name in _names(view):
        report.pages_scanned += 1
        try:
            _found, meta, _body = _read(view, name)
        except _READ_ERRORS as exc:
            report.errors.append((name, str(exc)))
            continue
        uid = meta.get("uid")
        if isinstance(uid, str) and uid.strip():
            by_uid[uid.strip().lower()].append((name, meta))

    removals: list[tuple[str, str]] = []  # (unprefixed, kept)
    for uid, pages in sorted(by_uid.items()):
        if len(pages) < 2:
            continue
        files = tuple(n for n, _m in pages)
        pair = _as_prefixed_pair(uid, pages)
        if pair is None:
            report.unresolved.append((uid, files))
            continue
        (kept, kept_meta), (dup, dup_meta) = pair
        if not (is_tombstone(kept_meta) or is_tombstone(dup_meta)):
            report.unresolved.append((uid, files))
        elif not (is_tombstone(kept_meta) and is_tombstone(dup_meta)):
            report.live_pairs.append(files)
        else:
            uids = set(by_uid)
            key = _target_key(tombstone_target(kept_meta), uids)
            self_keys = {_target_key(Path(kept).stem, uids), _target_key(Path(dup).stem, uids)}
            if (
                key is None
                or key != _target_key(tombstone_target(dup_meta), uids)
                or key in self_keys
            ):
                report.unresolved.append((uid, files))
            else:
                removals.append((dup, kept))

    for dup, kept in removals:
        if not apply:
            report.removed.append((dup, kept))
            _plan_repoints(view, dup, kept, report)
            continue
        _apply_removal(view, store, dup, kept, report)
    renames = {Path(d).stem: Path(k).stem for d, k in report.removed}
    if renames and apply:
        try:
            report.ledger_records_updated = _rewrite_ledger_canonical_slugs(
                store, renames, apply=True
            )
        except _REFUSALS:
            raise
        except (OSError, ConflictError) as exc:
            report.errors.append(("_merge_provenance.jsonl", str(exc)))
    return report


def _plan_repoints(view: DirView, dup: str, kept: str, report: TombstoneRepairReport) -> None:
    """Dry run: record the ``folded_into`` repoints an apply would make."""
    old, new = Path(dup).stem, Path(kept).stem
    for name in _names(view):
        if name == dup:
            continue
        try:
            _found, meta, _body = _read(view, name)
        except _READ_ERRORS:
            continue
        if meta.get(FOLDED_INTO_FIELD) == old:
            report.repointed.append((name, old, new))


def _as_prefixed_pair(uid: str, pages: list[tuple[str, dict]]):
    """``((prefixed, meta), (unprefixed, meta))`` when *pages* is exactly the
    ``<uid>-<slug>.md`` / ``<slug>.md`` shape, else ``None``."""
    if len(pages) != 2:
        return None
    for (a, a_meta), (b, b_meta) in (pages, pages[::-1]):
        if a.lower() == f"{uid}-{b}".lower():
            return (a, a_meta), (b, b_meta)
    return None


def _apply_removal(
    view: DirView,
    store: StorageFacade,
    dup: str,
    kept: str,
    report: TombstoneRepairReport,
) -> None:
    """Repoint every ``folded_into`` naming *dup*'s stem, then delete *dup*."""
    wiki_path = store.directory("wiki")
    old, new = Path(dup).stem, Path(kept).stem
    require_writable_paths(
        [wiki_path / dup, wiki_path / kept], wiki_path.parent, op="tombstone repair"
    )
    failed = False
    for name in _names(view):
        if name == dup:
            continue
        for attempt in range(_MAX_RETRIES):
            try:
                found, meta, body = _read(view, name)
            except _READ_ERRORS as exc:
                report.errors.append((name, str(exc)))
                failed = True
                break
            if meta.get(FOLDED_INTO_FIELD) != old:
                break
            new_meta = dict(meta)
            new_meta[FOLDED_INTO_FIELD] = new
            try:
                view.pages.put(
                    name,
                    (render_frontmatter(new_meta) + body).encode("utf-8"),
                    expect=found.version,
                )
            except ConflictError as exc:
                if attempt == _MAX_RETRIES - 1:
                    report.errors.append((name, str(exc)))
                    failed = True
                continue
            report.repointed.append((name, old, new))
            break
    if failed:
        # A page still names *dup*: deleting it would leave a dangling folded_into.
        report.errors.append((dup, "not removed: a folded_into repoint failed"))
        report.unresolved.append((Path(dup).stem, (dup, kept)))
        return
    try:
        found = view.pages.meta(dup)
        if found is not None:
            view.pages.delete(dup, expect=found.version)
    except _REFUSALS:
        raise
    except (OSError, ConflictError) as exc:
        report.errors.append((dup, str(exc)))
        return
    report.removed.append((dup, kept))
