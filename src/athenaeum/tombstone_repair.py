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
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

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
    #: targets, or an unfamiliar shape): (uid, file names). Stacked mode puts the
    #: reason the page was refused where the uid goes.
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
    stacked: bool = False,
    location: str | None = None,
) -> TombstoneRepairReport:
    """Restore ``status: folded`` on every page with ``folded_into:`` but another status.

    With *stacked*, the same walk instead merges a block stacked on a page back into
    the page's own block where nothing would be lost (athenaeum#4151, athenaeum#4198).
    """
    report = TombstoneRepairReport()
    wiki_path = store.directory("wiki", location=location)
    view = dir_view(wiki_path)
    if not view.present():
        return report
    for name in _names(view):
        report.pages_scanned += 1
        for attempt in range(_MAX_RETRIES):
            try:
                found, meta, body = _read(view, name)
                raw = view.pages.read(name) if stacked else None
            except _READ_ERRORS as exc:
                report.errors.append((name, str(exc)))
                break
            if raw is not None:
                text = raw.decode("utf-8")
                if not has_stacked_frontmatter(text):
                    break
                fixed, reason = _unstack(text)
                if fixed is None:
                    report.unresolved.append((reason, (name,)))
                    break
                # A page still stacked after the merge is reported, not counted.
                done: list = report.unresolved if reason else report.unstacked
                change: object = (reason, (name,)) if reason else name
            else:
                target = meta.get(FOLDED_INTO_FIELD)
                if (
                    not isinstance(target, str)
                    or not target.strip()
                    or meta.get("status") in TOMBSTONE_STATUSES
                ):
                    break
                new_meta = dict(meta)
                new_meta["status"] = TOMBSTONE_STATUS
                fixed = render_frontmatter(new_meta) + body
                done, change = report.status_changes, (name, meta.get("status"))
            if not apply:
                done.append(change)
                break
            require_writable_paths([wiki_path / name], wiki_path.parent, op="tombstone repair")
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
            done.append(change)
            break
    return report


#: The keys a fold stacked on top of a page (athenaeum#4151). Both hold names.
_STACKED_KEYS = ("aliases", "merge_rejected_with")

#: The keys that make a block a page's own frontmatter.
_IDENTITY_KEYS = ("uid", "type", "name")


def _as_names(value: object) -> list[str] | None:
    """*value* of a names key as text, a single value being a list of one, or ``None``
    when an item cannot be kept as text (a mapping, a list, a boolean, a date-time)."""
    items = value if isinstance(value, list) else [] if value is None else [value]
    if any(type(item) not in (str, int, float, date) for item in items):
        return None
    return [str(item) for item in items]


def _same(a: object, b: object) -> bool:
    """Equal and of one type all the way down, so ``1`` is not ``true``."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return a == b


def _rewrite_loss(node: yaml.Node, key: str = "") -> str | None:
    """Why dumping the parsed *node* again would not give its values back, or ``None``."""
    if isinstance(node, yaml.MappingNode):
        keys: set[str] = set()
        for name, value in node.value:
            label = str(name.value) if isinstance(name, yaml.ScalarNode) else key
            if label in keys:
                return f"a block repeats the key {label!r}"
            keys.add(label)
            reason = _rewrite_loss(name, label) or _rewrite_loss(value, label)
            if reason:
                return reason
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            reason = _rewrite_loss(item, key)
            if reason:
                return reason
    elif (
        isinstance(node, yaml.ScalarNode)
        and node.style is None
        and node.tag not in ("tag:yaml.org,2002:str", "tag:yaml.org,2002:null")
    ):
        # An unquoted number, boolean or date: `01234` would come back as `668`.
        if yaml.safe_dump(yaml.safe_load(node.value)).split("\n")[0] != node.value:
            return f"a value under {key!r} would be rewritten differently"
    return None


def _block_loss(text: str, body: str) -> str | None:
    """:func:`_rewrite_loss` of the frontmatter block *text* holds above *body*."""
    lines = text[: len(text) - len(body)].strip().split("\n")[1:-1]
    try:
        node = yaml.compose("\n".join(lines), Loader=yaml.SafeLoader)
        return None if node is None else _rewrite_loss(node)
    except (yaml.YAMLError, RecursionError):
        # A merge key or a self-referencing anchor: this page only, not the walk.
        return "a block uses YAML this repair cannot rewrite"


def _is_part_of_a_stack(meta: object) -> bool:
    """Whether a block can sit under a fold's block: it names a page or holds names."""
    return isinstance(meta, dict) and any(k in meta for k in (*_IDENTITY_KEYS, *_STACKED_KEYS))


def _unstack(text: str) -> tuple[str | None, str]:
    """*text* with each block a fold stacked merged into the one below it, as
    ``(merged, "")``, or ``(None, reason)`` when a merge could lose or change
    something. A merge that leaves a block still stacked under the page's own
    returns ``(merged, reason)``. Line breaks come out as LF.

    A fold's block has ``aliases`` or ``merge_rejected_with`` and no ``uid``,
    ``type`` or ``name``; one holding other keys too must share a key with the
    block below it. The stack ends at the first block that is not such a block,
    or whose next block neither names a page nor holds names; everything under
    it is body and stays as it is. Shared keys must hold equal values or lists,
    which are unioned (athenaeum#4151, athenaeum#4198).
    """
    text = text.replace("\r\n", "\n")
    meta, body = parse_frontmatter(text)
    uppers: list[dict] = []
    stop = "the top block is not one a fold stacked on a page"
    while has_stacked_frontmatter(text):
        if not isinstance(meta, dict) or not meta:
            return None, "a stacked block is empty or not a readable mapping"
        if any(k in meta for k in _IDENTITY_KEYS):
            stop = "the top block names a page itself"
            break
        if not any(k in meta for k in _STACKED_KEYS):
            stop = "the top block holds no names, so it is not one a fold stacked on a page"
            break
        rest = body.lstrip()
        below, below_body = parse_frontmatter(rest)
        if not _is_part_of_a_stack(below):
            stop = "the block below is neither a page nor a fold's block"
            break
        if not (set(meta) <= set(_STACKED_KEYS) or set(meta) & set(below)):
            stop = "the top block and the block below share no key"
            break
        loss = _block_loss(text, body)
        if loss:
            return None, loss
        uppers.append(meta)
        text, meta, body = rest, below, below_body
    if not uppers:
        return None, stop
    loss = _block_loss(text, body)
    if loss:
        return None, loss
    merged = dict(meta)
    for upper in uppers:
        for key, value in upper.items():
            if key in _STACKED_KEYS:
                first, more = _as_names(merged.get(key)), _as_names(value)
                if first is None or more is None:
                    return None, f"{key!r} holds a value that is not a name"
                merged[key] = list(dict.fromkeys(first + more))
            elif key not in merged:
                merged[key] = value
            else:
                kept = merged[key]
                if isinstance(kept, list) and isinstance(value, list):
                    extra = [v for v in value if not any(_same(v, k) for k in kept)]
                    merged[key] = kept + extra
                elif not _same(kept, value):
                    return None, f"differing values for shared key {key!r}"
    # The parser drops the blank lines under the last block: put them back.
    head = text[: len(text) - len(body)]
    gap = head[len(head.rstrip()) :].partition("\n")[2]
    result = render_frontmatter(merged) + gap + body
    if not _same(parse_frontmatter(result)[0], merged):
        return None, "the merged block would not read back the same"
    # The union can give the page a key the block under it has: a second run
    # must not take that block for one more stacked block.
    if _unstack(result)[0] is not None:
        return None, "the block under the page could be another stacked block or an example"
    if has_stacked_frontmatter(result):
        return result, (
            "partly merged: a block still sits under the page's own, either an example "
            "or one to merge by hand"
        )
    return result, ""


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
    location: str | None = None,
) -> TombstoneRepairReport:
    """Drop the unprefixed duplicate of each both-tombstone same-uid pair (see module doc)."""
    report = TombstoneRepairReport()
    wiki_path = store.directory("wiki", location=location)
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

    try:
        for dup, kept in removals:
            if not apply:
                report.removed.append((dup, kept))
                _plan_repoints(view, dup, kept, report)
                continue
            _apply_removal(view, store, dup, kept, report, location=location)
    finally:
        if apply and removals:  # athenaeum#4241: once, after the removals
            from athenaeum.registry import prune_body_email_index

            prune_body_email_index(wiki_path, [dup for dup, _kept in report.removed])
    renames = {Path(d).stem: Path(k).stem for d, k in report.removed}
    if renames and apply:
        try:
            report.ledger_records_updated = _rewrite_ledger_canonical_slugs(
                store, renames, apply=True, location=location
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
    *,
    location: str | None = None,
) -> None:
    """Repoint every ``folded_into`` naming *dup*'s stem, then delete *dup*."""
    wiki_path = store.directory("wiki", location=location)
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
