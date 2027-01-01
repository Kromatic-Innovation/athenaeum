# SPDX-License-Identifier: Apache-2.0
"""Reversible retirement of wiki pages: ``status: retired`` and its restore (athenaeum#3560).

``athenaeum retire`` (:mod:`athenaeum.retire_pages`) ``git rm``s a page, so
recovery is git-only and a fold canonical's tombstones are left pointing at a
removed page. An operator who rules a whole content class out of scope needs a
retirement that keeps the file and can be undone. This module is that mode
(``athenaeum retire --mode tombstone``) and its inverse (``--restore``).

**The marker.** A retired page carries ``status: retired`` plus ``embedded:
false`` (the existing per-page corpus-exclusion override), ``retired_reason``,
``retired_at`` and ``retired_prior``. :func:`athenaeum.models.is_tombstone`
honours ``retired`` as a tombstone kind, so recall, the comparator,
name-collision proposals and ``uid-collision-lint`` skip it through the paths
that already skip a fold tombstone.

**Byte-identical restore.** The edit is done on the frontmatter TEXT, not on a
re-rendered mapping: an existing ``status:`` / ``embedded:`` line is replaced in
place and its original line is kept verbatim in ``retired_prior`` (a one-line
JSON flow mapping, ``null`` where the key was absent); the other keys are
appended before the closing fence. :func:`restore_text` puts each original line
back at the same position and deletes what was appended, so the page returns
byte for byte.

**Fold canonicals carry their tombstones.** Retiring a page also retires every
page folded into it, transitively (a ``folded_into`` chain), so ``fold-lint``
does not report dangling targets. A retired page leaves the fold graph whole.

**Pending items.** Pending merges naming a retired page are withdrawn through
:func:`athenaeum.pending_merges.withdraw_pending_merges_for_retired_pages`.
Pending questions and ``coordinate`` items are closed when everything they
name is retired; a coordinate batch that still names a live pair is left, and
reported.

Layering: L4 domain/pipeline, beside :mod:`athenaeum.retire_pages`, whose
resolution types and policy-protection check it reuses.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.clock import now_iso
from athenaeum.decay_sweep import _READ_ERRORS, _repository_at
from athenaeum.models import (
    RETIRED_STATUS,
    is_retired,
    match_frontmatter,
    parse_frontmatter,
    slugify,
)
from athenaeum.pending_merges import (
    WithdrawnMergeProposal,
    withdraw_pending_merges_for_retired_pages,
)
from athenaeum.queue_tombstones import PageStates, is_pair_item, withdraw_items
from athenaeum.relevance_policy import RelevancePolicyError
from athenaeum.retire_pages import (
    RetireCandidate,
    describe_protection,
    find_policy_protected,
)
from athenaeum.storage import HistoryError, local, refuse_read_only_write
from athenaeum.verdict_effects import parse_coordinate_batch_members
from athenaeum.verdicts import page_id_for_path

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

_KEY_LINE = re.compile(r"^(status|embedded)\s*:")
_OWN_KEYS = ("retired_reason", "retired_at", "retired_prior")
_OWN_LINE = re.compile(r"^(" + "|".join(_OWN_KEYS) + r")\s*:")


class RetireTextError(ValueError):
    """The page's frontmatter cannot be edited reversibly."""


def _split_block(text: str) -> tuple[re.Match[str], list[str]]:
    m = match_frontmatter(text)
    if m is None:
        raise RetireTextError("page has no frontmatter block")
    return m, m.group(1).split("\n")


def _eol(lines: list[str]) -> str:
    return "\r" if lines and lines[0].endswith("\r") else ""


def _check_single_line(lines: list[str], index: int, key: str) -> None:
    nxt = lines[index + 1] if index + 1 < len(lines) else ""
    if nxt[:1] in (" ", "\t"):
        raise RetireTextError(f"`{key}:` spans several lines; not edited")


def retire_text(text: str, reason: str, at: str) -> str:
    """The page *text* with the retirement stamped (see the module docstring)."""
    m, lines = _split_block(text)
    meta, _body = parse_frontmatter(text)
    if is_retired(meta) or any(k in meta for k in _OWN_KEYS):
        raise RetireTextError("page already carries retirement keys")
    eol = _eol(lines)
    prior: dict[str, str | None] = {"status": None, "embedded": None}
    new_lines: list[str] = []
    for idx, line in enumerate(lines):
        km = _KEY_LINE.match(line)
        if km is None:
            new_lines.append(line)
            continue
        key = km.group(1)
        _check_single_line(lines, idx, key)
        if prior[key] is not None:
            raise RetireTextError(f"`{key}:` appears twice")
        prior[key] = line
        new_lines.append(f"{key}: {RETIRED_STATUS if key == 'status' else 'false'}{eol}")
    if prior["status"] is None:
        new_lines.append(f"status: {RETIRED_STATUS}{eol}")
    if prior["embedded"] is None:
        new_lines.append(f"embedded: false{eol}")
    new_lines.append(f"retired_reason: {json.dumps(reason, ensure_ascii=False)}{eol}")
    new_lines.append(f"retired_at: {json.dumps(at, ensure_ascii=False)}{eol}")
    new_lines.append(f"retired_prior: {json.dumps(prior, ensure_ascii=False)}{eol}")
    return text[: m.start(1)] + "\n".join(new_lines) + text[m.end(1) :]


def restore_text(text: str) -> str:
    """Reverse :func:`retire_text`, byte for byte."""
    m, lines = _split_block(text)
    meta, _body = parse_frontmatter(text)
    prior = meta.get("retired_prior")
    if not is_retired(meta) or not isinstance(prior, dict):
        raise RetireTextError("page is not a reversibly retired page")
    out: list[str] = []
    for line in lines:
        if _OWN_LINE.match(line):
            continue
        km = _KEY_LINE.match(line)
        if km is not None:
            original = prior.get(km.group(1))
            if isinstance(original, str):
                out.append(original)
            continue
        out.append(line)
    return text[: m.start(1)] + "\n".join(out) + text[m.end(1) :]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


@dataclass
class TombstoneEntry:
    """One page to retire (or restore)."""

    path: Path
    uid: str
    #: The slug of the named page this entry was carried with (a tombstone
    #: folded into it); ``None`` for a page the operator named.
    carried_with: str | None = None


@dataclass
class TombstonePlan:
    """Everything a tombstone-mode run would do, computed read-only."""

    entries: list[TombstoneEntry] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    forced_protected: list[tuple[RetireCandidate, Any]] = field(default_factory=list)
    withdrawn_merges: list[WithdrawnMergeProposal] = field(default_factory=list)
    withdrawn_items: list[str] = field(default_factory=list)
    left_items: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return bool(self.errors or self.refused)


@dataclass
class _Page:
    path: Path
    meta: dict[str, Any]
    uid: str


def _scan(view: storage.DirView) -> list[_Page]:
    out: list[_Page] = []
    if not view.present():
        return out
    for found in view.files.list("", recursive=False, pattern="*.md"):
        path = view.root / found.key.name
        if path.name.startswith("_"):
            continue
        try:
            raw = view.pages.read(path.name)
            text = raw.decode("utf-8") if raw is not None else ""
        except (*_READ_ERRORS, UnicodeDecodeError):
            continue
        meta, _body = parse_frontmatter(text)
        uid = meta.get("uid") if isinstance(meta, dict) else None
        out.append(
            _Page(path, meta if isinstance(meta, dict) else {}, uid if isinstance(uid, str) else "")
        )
    return out


def _resolve_token(token: str, pages: list[_Page]) -> tuple[_Page | None, str | None]:
    """One token (a uid or a filename stem, ``page:`` prefix allowed) to one page."""
    raw = token.strip()
    head, sep, tail = raw.partition(":")
    if sep and head in ("contact", "off-corpus"):
        return None, f"{raw}: tombstone mode retires wiki pages only"
    ident = tail if sep and head == "page" else raw
    stem = ident[:-3] if ident.endswith(".md") else ident
    by_uid = [p for p in pages if p.uid and p.uid == ident]
    by_stem = [p for p in pages if p.path.stem == stem]
    found = {p.path: p for p in [*by_uid, *by_stem]}
    if not found:
        return None, f"{raw}: unknown - no wiki page carries this uid or filename stem"
    if len(found) > 1:
        names = ", ".join(sorted(p.name for p in found))
        return None, f"{raw}: ambiguous - matches {names}"
    return next(iter(found.values())), None


def _carry(named: list[_Page], pages: list[_Page]) -> list[tuple[_Page, str]]:
    """Every page folded (transitively) into a named page: ``(page, named slug)``."""
    children: dict[str, list[_Page]] = {}
    for p in pages:
        # Read ``folded_into`` directly rather than through ``tombstone_target``:
        # a fold tombstone whose ``status`` was later overwritten still points
        # at its canonical, and must be carried with it.
        target = p.meta.get("folded_into")
        if isinstance(target, str) and target.strip():
            children.setdefault(slugify(target), []).append(p)
    seen = {p.path for p in named}
    carried: list[tuple[_Page, str]] = []
    for root in named:
        root_slug = slugify(root.path.stem)
        stack = [root_slug]
        while stack:
            for child in sorted(children.get(stack.pop(), []), key=lambda c: c.path.name):
                if child.path in seen:
                    continue
                seen.add(child.path)
                carried.append((child, root_slug))
                stack.append(slugify(child.path.stem))
    return carried


def _names_of(page: _Page) -> set[str]:
    names = {page_id_for_path(page.path)}
    name = page.meta.get("name")
    if isinstance(name, str) and name.strip():
        names.add(slugify(name))
    return names


def _pending_items(
    wiki_dir: Path, retired: list[_Page]
) -> tuple[list[tuple[str, str]], list[str]]:
    """``(closable (id, why), left)`` pending-question items naming retired pages."""
    path = wiki_dir / "_pending_questions.md"
    if not local.probe(path).exists:
        return [], []
    ids = {page_id_for_path(p.path) for p in retired}
    names = {n for p in retired for n in _names_of(p)}
    closable: list[tuple[str, str]] = []
    left: list[str] = []
    states = PageStates(storage.dir_view(path.parent), retiring=ids)
    for pq in parse_pending_questions(path):
        if pq.answered:
            continue
        if pq.source.startswith("comparator:"):
            # athenaeum#4154: a comparator question names its pages in the pair
            # key, not in the entity (which is the two titles joined).
            pair = pq.source.removeprefix("comparator:").strip()
            if any(i in ids for i in pair.split("+", 1)):
                why = states.settled(pair)
                if why is not None:
                    closable.append((pq.id, why))
                else:
                    left.append(f"{pq.id}: question also names a live page; left pending")
            continue
        members = parse_coordinate_batch_members(pq.description)
        if members:
            pairs = [str(m["pair"]).split("+", 1) for m in members]
            hit = [any(i in ids for i in pair) for pair in pairs]
            if all(hit):
                closable.append((pq.id, "every pair names a retired page"))
            elif any(hit):
                left.append(f"{pq.id}: coordinate item also names live pairs; left pending")
            continue
        entity = slugify(pq.entity) if pq.entity else ""
        if (entity and entity in names) or any(slugify(a) in names for a in pq.also_affects):
            closable.append((pq.id, f"entity {pq.entity!r} was retired"))
    return closable, left


def plan_tombstone_retirement(
    store: StorageFacade,
    tokens: list[str],
    config: dict[str, Any] | None,
    *,
    force: bool = False,
) -> TombstonePlan:
    """Resolve *tokens* (uids or filename stems), carry tombstones, preview withdrawals."""
    kdir = store.directory()
    wiki_dir = kdir / "wiki"
    plan = TombstonePlan()
    pages = _scan(storage.dir_view(wiki_dir))
    named: list[_Page] = []
    seen: set[Path] = set()
    for token in tokens:
        page, err = _resolve_token(token, pages)
        if err is not None:
            plan.errors.append(err)
        elif page is not None and page.path not in seen:
            seen.add(page.path)
            if is_retired(page.meta):
                plan.already.append(page.path.name)
            else:
                named.append(page)
    carried = [(p, s) for p, s in _carry(named, pages) if not is_retired(p.meta)]
    for p in named:
        plan.entries.append(TombstoneEntry(p.path, p.uid))
    for p, slug in carried:
        plan.entries.append(TombstoneEntry(p.path, p.uid, carried_with=slug))
    for e in plan.entries:
        refusal = refuse_read_only_write(e.path, kdir, config, op="retire")
        if refusal is not None:
            plan.refused.append(f"{e.path.name}: refused - {refusal}")
    cands = [RetireCandidate(uid=p.uid, path=p.path) for p in named if p.uid]
    try:
        protected = find_policy_protected(store, cands, config)
    except RelevancePolicyError as exc:  # an invalid policy fails closed
        plan.errors.append(f"relevance policy could not be read: {exc}")
        protected = []
    if protected and not force:
        plan.refused.extend(
            f"{describe_protection(c, r)} (use --force-retire to override)" for c, r in protected
        )
    plan.forced_protected = protected if force else []
    if plan.entries and not plan.blocked:
        paths = [e.path for e in plan.entries]
        plan.withdrawn_merges = withdraw_pending_merges_for_retired_pages(
            wiki_dir / "_pending_merges.md", paths, store=store, reason="", apply=False
        ).withdrawn
        closable, plan.left_items = _pending_items(
            wiki_dir, [p for p in pages if p.path in set(paths)]
        )
        plan.withdrawn_items = [f"{i}: {why}" for i, why in closable]
    return plan


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


@dataclass
class TombstoneReport:
    changed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    withdrawn_merges: list[WithdrawnMergeProposal] = field(default_factory=list)
    withdrawn_items: list[str] = field(default_factory=list)
    committed: bool = False
    errors: list[str] = field(default_factory=list)


_ATTEMPTS = 5


def _edit_page(path: Path, edit: Any) -> bool:
    """Read-modify-write *path* through the store seam; ``False`` when *edit* is a no-op."""
    pages = storage.dir_view(path.parent).pages
    for _ in range(_ATTEMPTS):
        found = pages.meta(path.name)
        raw = pages.read(path.name) if found is not None else None
        if found is None or raw is None:
            raise FileNotFoundError(str(path))
        text = raw.decode("utf-8")
        new = edit(text)
        if new == text:
            return False
        try:
            pages.put(path.name, new.encode("utf-8"), expect=found.version)
        except storage.ConflictError:
            continue
        return True
    raise storage.ConflictError(f"{path} kept changing; not edited")


def _commit(kdir: Path, rels: list[str], message: str, report: TombstoneReport) -> None:
    repo = _repository_at(kdir)
    if repo is None:
        return
    try:
        report.committed = repo.commit_paths(rels, message) is not None
    except HistoryError as exc:
        report.errors.append(f"commit failed: {exc} (the edits are on disk, uncommitted)")


def _rel(kdir: Path, path: Path) -> str:
    return str(local.probe(path).resolved.relative_to(local.probe(kdir).resolved))


def apply_tombstone_retirement(
    store: StorageFacade,
    plan: TombstonePlan,
    *,
    reason: str,
    config: dict[str, Any] | None = None,
    index_rebuilder: Callable[[StorageFacade], None] | None = None,
) -> TombstoneReport:
    """Stamp every entry of *plan*, withdraw the pending items, commit once.

    *index_rebuilder*, when given (the CLI passes ``wiki_index.rebuild_index``, which
    this lower tier cannot import), rebuilds ``wiki/_index.md`` without the retired
    pages and its change joins the commit. It is handed *store*, whose default wiki
    is the ``wiki/`` folder retired from (athenaeum#3919).
    """
    report = TombstoneReport()
    if plan.blocked:
        report.errors.append("plan is blocked - nothing retired")
        return report
    kdir = store.directory()
    wiki_dir = kdir / "wiki"
    at = now_iso()
    done: list[Path] = []
    try:
        for e in plan.entries:
            if _edit_page(e.path, lambda t: retire_text(t, reason, at)):
                done.append(e.path)
                report.changed.append(e.path.name)
    except (RetireTextError, OSError, storage.ConflictError) as exc:
        report.errors.append(f"{exc}; {len(done)} page(s) already stamped (restore reverses them)")
        return report
    paths = [e.path for e in plan.entries]
    extra: list[str] = []
    merges_path = wiki_dir / "_pending_merges.md"
    try:
        withdrawal = withdraw_pending_merges_for_retired_pages(
            merges_path, paths, store=store, reason=reason, apply=True
        )
    except OSError as exc:
        report.errors.append(f"pending-merge withdrawal failed: {exc}")
        return report
    report.withdrawn_merges = withdrawal.withdrawn
    if withdrawal.applied:
        extra.append(_rel(kdir, merges_path))
        archive = merges_path.parent / "_pending_merges_archive.md"
        if local.probe(archive).exists:
            extra.append(_rel(kdir, archive))
    pages = [p for p in _scan(storage.dir_view(wiki_dir)) if p.path in set(paths)]
    closable, _left = _pending_items(wiki_dir, pages)
    pending = wiki_dir / "_pending_questions.md"
    # athenaeum#4154: a comparator question or coordinate batch is archived
    # unanswered. Answering it would send it to the fold applier or to source
    # write-back, neither of which can read "withdrawn".
    pair_ids = (
        {q.id for q in parse_pending_questions(pending) if is_pair_item(q)}
        if closable
        else set()
    )
    moved = withdraw_items(
        storage.dir_view(wiki_dir),
        {i: f"withdrawn: {why}; retired: {reason}" for i, why in closable if i in pair_ids},
    )
    report.withdrawn_items.extend(moved)
    if moved:
        archive = wiki_dir / "_pending_questions_archive.md"
        extra.append(_rel(kdir, archive))
    for item_id, why in closable:
        if item_id in pair_ids:
            continue
        res = resolve_by_id(pending, item_id, f"withdrawn: {why}; retired: {reason}")
        if res.get("ok"):
            report.withdrawn_items.append(item_id)
        else:
            report.errors.append(f"{item_id}: could not be withdrawn: {res.get('message')}")
    if report.withdrawn_items:
        extra.append(_rel(kdir, pending))
    if index_rebuilder is not None:
        try:
            index_rebuilder(store)
            extra.append(_rel(kdir, wiki_dir / "_index.md"))
        except OSError as exc:
            report.errors.append(f"wiki index rebuild failed: {exc}")
    forced = plan.forced_protected
    note = ""
    if forced:
        note = "\n\nForced past relevance-policy protection (--force-retire):\n" + "".join(
            f"- {describe_protection(c, r)}\n" for c, r in forced
        )
    _commit(
        kdir,
        [_rel(kdir, p) for p in done] + extra,
        f"chore(retire): retire {len(done)} page(s) reversibly: {reason} (athenaeum#3560)" + note,
        report,
    )
    if forced:
        from athenaeum.relevance_policy_edit import record_removal_override

        try:
            record_removal_override(
                store, [(c.uid, r) for c, r in forced], command="retire"
            )
        except OSError as exc:
            log.warning("retire: override audit record not written: %s", exc)
    return report


def plan_restore(
    store: StorageFacade,
    tokens: list[str],
) -> TombstonePlan:
    """Resolve *tokens* to retired pages; a named fold canonical restores its carried tombstones."""
    kdir = store.directory()
    wiki_dir = kdir / "wiki"
    plan = TombstonePlan()
    pages = _scan(storage.dir_view(wiki_dir))
    named: list[_Page] = []
    seen: set[Path] = set()
    for token in tokens:
        page, err = _resolve_token(token, pages)
        if err is not None:
            plan.errors.append(err)
        elif page is not None and page.path not in seen:
            seen.add(page.path)
            if not is_retired(page.meta):
                plan.already.append(page.path.name)
            elif not isinstance(page.meta.get("retired_prior"), dict):
                plan.errors.append(f"{page.path.name}: carries no retired_prior; cannot restore")
            else:
                named.append(page)
    for p in named:
        plan.entries.append(TombstoneEntry(p.path, p.uid))
    for p, slug in _carry(named, pages):
        if is_retired(p.meta) and isinstance(p.meta.get("retired_prior"), dict):
            plan.entries.append(TombstoneEntry(p.path, p.uid, carried_with=slug))
    return plan


def apply_restore(
    store: StorageFacade,
    plan: TombstonePlan,
    *,
    index_rebuilder: Callable[[StorageFacade], None] | None = None,
) -> TombstoneReport:
    """Restore every entry of *plan* byte for byte and commit once."""
    report = TombstoneReport()
    if plan.blocked:
        report.errors.append("plan is blocked - nothing restored")
        return report
    kdir = store.directory()
    wiki_dir = kdir / "wiki"
    done: list[Path] = []
    try:
        for e in plan.entries:
            if _edit_page(e.path, restore_text):
                done.append(e.path)
                report.changed.append(e.path.name)
    except (RetireTextError, OSError, storage.ConflictError) as exc:
        report.errors.append(str(exc))
        return report
    extra: list[str] = []
    if index_rebuilder is not None:
        try:
            index_rebuilder(store)
            extra.append(_rel(kdir, wiki_dir / "_index.md"))
        except OSError as exc:
            report.errors.append(f"wiki index rebuild failed: {exc}")
    _commit(
        kdir,
        [_rel(kdir, p) for p in done] + extra,
        f"chore(retire): restore {len(done)} retired page(s) (athenaeum#3560)",
        report,
    )
    return report
