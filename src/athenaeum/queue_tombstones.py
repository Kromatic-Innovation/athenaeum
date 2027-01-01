# SPDX-License-Identifier: Apache-2.0
"""Retire queue items about pages that are no longer live (athenaeum#4154).

``coordinate`` batches and comparator-raised questions (fold questions and
contradiction questions) name a PAIR of pages. Once a side has been folded
there is nothing left to decide: the page state alone settles it.

**The rule.** A pair is settled when either side is folded (``folded_into`` or
``status: folded``), or when both sides are tombstones of any kind. A pair of
one reversibly ``retired`` page and one live page stays pending
(athenaeum#3560). A page id that matches no wiki page is not known to be a
tombstone, so its pair stays pending; an id matching several pages needs every
one of them to be a tombstone.

A retired item is moved to ``_pending_questions_archive.md`` with a
``**Retired**:`` reason. Nothing is answered, so no fold is attempted, no
``merge_rejected_with`` is written and no source is written back. A batch that
still holds a live pair keeps its id and loses only the settled pairs.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from athenaeum import queue_file, storage
from athenaeum.answers import (
    PendingQuestion,
    join_question_blocks,
    parse_block,
    split_question_blocks,
)
from athenaeum.clock import now_iso
from athenaeum.models import is_tombstone, parse_frontmatter, slugify, tombstone_target
from athenaeum.storage import DirView, RunLock
from athenaeum.storage.local import LocalRefusal
from athenaeum.tombstone_sources import is_folded
from athenaeum.verdict_effects import parse_coordinate_batch_members
from athenaeum.verdicts import mark_pairs_stale, page_id_for_path

log = logging.getLogger(__name__)

PENDING_FILENAME = "_pending_questions.md"
ARCHIVE_FILENAME = "_pending_questions_archive.md"
_PAIR_PREFIX = "comparator:"
_ATTEMPTS = 5
_MEMBERS_COMMENT_RE = re.compile(r"(<!--\s*[\w:-]+\s*)(\[.*?\])(\s*-->)", re.DOTALL)


@dataclass(frozen=True)
class _State:
    dead: bool
    folded: bool
    target: str


_LIVE = _State(dead=False, folded=False, target="")


class PageStates:
    """Tombstone state by comparator page id, reading only the pages asked about."""

    def __init__(
        self,
        wiki: DirView,
        *,
        names: Iterable[str] | None = None,
        retiring: Collection[str] = (),
    ) -> None:
        """*names* is the wiki's page filenames when the caller already listed
        them (athenaeum#4162). *retiring* holds ids about to be retired, which
        count as tombstones."""
        self._view = wiki
        self._names = None if names is None else list(names)
        self._retiring = set(retiring)
        self._index: dict[str, list[str]] | None = None
        self._states: dict[str, _State] = {}

    def _paths(self, page_id: str) -> list[str]:
        if self._index is None:
            if self._names is None:
                self._names = (
                    [m.key.name for m in self._view.files.list("", recursive=False)]
                    if self._view.present()
                    else []
                )
            self._index = {}
            for name in self._names:
                if name.endswith(".md") and not name.startswith("_"):
                    self._index.setdefault(page_id_for_path(Path(name)), []).append(name)
        return self._index.get(page_id, [])

    def state(self, page_id: str) -> _State:
        if page_id not in self._states:
            found: list[_State] = []
            for name in self._paths(page_id):
                try:
                    raw = self._view.files.read(name)
                    meta = parse_frontmatter(raw.decode("utf-8"))[0] if raw else {}
                except (OSError, ValueError, storage.BackendKeyError, LocalRefusal):
                    meta = {}
                found.append(
                    _State(is_tombstone(meta), is_folded(meta), tombstone_target(meta) or "")
                )
            state = _LIVE
            if found:
                state = _State(
                    dead=all(s.dead for s in found),
                    folded=all(s.folded for s in found),
                    target=found[0].target,
                )
            if page_id in self._retiring:
                state = _State(True, state.folded, state.target)
            self._states[page_id] = state
        return self._states[page_id]

    def _final_target(self, target: str) -> str:
        """Follow a ``folded_into`` chain to the page that is not itself folded."""
        seen: set[str] = set()
        while target not in seen:
            seen.add(target)
            state = self.state(slugify(target))
            if not (state.folded and state.target):
                break
            target = state.target
        return target

    def settled(self, pair: str) -> str | None:
        """Why the pair ``<id>+<id>`` needs no decision, or ``None`` if it does."""
        ids = pair.split("+", 1)
        if len(ids) != 2:
            return None
        states = [self.state(i) for i in ids]
        if not (any(s.folded for s in states) or all(s.dead for s in states)):
            return None
        parts: list[str] = []
        for page_id, state in zip(ids, states):
            if state.folded and state.target:
                parts.append(f"{page_id} folded into {self._final_target(state.target)}")
            elif state.folded:
                parts.append(f"{page_id} folded")
            elif state.dead:
                parts.append(f"{page_id} retired")
        return "; ".join(parts)


@dataclass(frozen=True)
class QueueItemRetirement:
    """One item retired whole, or one batch trimmed (``removed`` pairs)."""

    id: str
    type: str  # "coordinate" | "fold" | "question"
    reason: str
    removed: tuple[str, ...] = ()
    pairs: tuple[str, ...] = ()  # the settled pair keys


@dataclass
class QueueRetirementResult:
    retired: list[QueueItemRetirement] = field(default_factory=list)
    trimmed: list[QueueItemRetirement] = field(default_factory=list)
    applied: bool = False

    def counts(self) -> dict[str, int]:
        """Items retired, by type (plus the batches that only lost pairs)."""
        out = {"coordinate": 0, "fold": 0, "question": 0}
        for item in self.retired:
            out[item.type] += 1
        out["coordinate_pairs"] = sum(len(i.removed) for i in self.trimmed)
        return out


def judge(
    pq: PendingQuestion, states: PageStates
) -> tuple[QueueItemRetirement | None, QueueItemRetirement | None]:
    """``(retire, trim)`` for one pending block; both ``None`` leaves it alone."""
    if pq.answered or pq.decision_kind == "confirmation":
        return None, None
    members = parse_coordinate_batch_members(pq.description)
    if members:
        pairs = [str(m["pair"]) for m in members]
        reasons = {p: r for p in pairs if (r := states.settled(p)) is not None}
        if not reasons:
            return None, None
        reason = "; ".join(dict.fromkeys(reasons.values()))
        settled_pairs = tuple(reasons)
        item = QueueItemRetirement(pq.id, "coordinate", reason, settled_pairs, settled_pairs)
        return (item, None) if all(p in reasons for p in pairs) else (None, item)
    if not pq.source.startswith(_PAIR_PREFIX):
        return None, None
    pair = pq.source.removeprefix(_PAIR_PREFIX).strip()
    settled = states.settled(pair)
    if settled is None:
        return None, None
    kind = "fold" if pq.conflict_type == "duplicate" else "question"
    return QueueItemRetirement(pq.id, kind, settled, pairs=(pair,)), None


def _trim(block: str, item: QueueItemRetirement) -> str:
    """*block* without the batch members named in ``item.removed``."""
    for pair in item.removed:
        block = re.sub(rf"^- {re.escape(pair)}: .*\n", "", block, flags=re.MULTILINE)

    def rewrite(match: re.Match[str]) -> str:
        kept = [m for m in json.loads(match.group(2)) if m.get("pair") not in item.removed]
        note = (
            f"Removed {len(item.removed)} pair(s) that need no decision: {item.reason}.\n"
        )
        return f"{note}{match.group(1)}{json.dumps(kept, sort_keys=True)}{match.group(3)}"

    return _MEMBERS_COMMENT_RE.sub(rewrite, block, count=1)


def _archive(wiki: DirView, entries: list[tuple[str, str]], ts: str) -> None:
    """Prepend each ``(raw_block, reason)`` to the answered-questions archive.

    A block already there is skipped, so repeating an interrupted sweep adds nothing.
    """
    files = wiki.files
    for attempt in range(_ATTEMPTS):
        meta = files.meta(ARCHIVE_FILENAME)
        text = queue_file.read_from(files, ARCHIVE_FILENAME) if meta is not None else None
        existing = text or ""
        section = "\n\n---\n\n".join(
            f"{block.rstrip()}\n\n**Retired**: {reason}\n\n**Archived**: {ts}\n"
            for block, reason in entries
            if f"{block.rstrip()}\n\n**Retired**:" not in existing
        )
        if not section:
            return
        rest = existing.removeprefix("# Answered Questions").lstrip()
        text = "# Answered Questions\n\n" + section
        if rest:
            text += "\n\n---\n\n" + rest
        try:
            files.put(
                ARCHIVE_FILENAME,
                text.encode("utf-8"),
                expect=meta.version if meta is not None else None,
            )
            return
        except storage.ConflictError:
            if attempt == _ATTEMPTS - 1:
                raise


def retire_tombstoned_items(
    wiki: DirView,
    *,
    apply: bool = False,
    now: datetime | None = None,
    states: PageStates | None = None,
    before_rewrite: Callable[[QueueRetirementResult], object] | None = None,
) -> QueueRetirementResult:
    """Retire every pending item in *wiki* that names a tombstone.

    Dry-run unless *apply*. On apply the archive entries are written first, then
    *before_rewrite* runs, then the pending file is rewritten, so a run killed
    part way leaves the item pending and a re-run finishes it.
    """
    states = states or PageStates(wiki)
    return _sweep(
        wiki,
        lambda pq: judge(pq, states),
        apply=apply,
        now=now,
        before_rewrite=before_rewrite,
    )


def is_pair_item(pq: PendingQuestion) -> bool:
    """Whether *pq* is a comparator-raised question or a ``coordinate`` batch."""
    return pq.source.startswith(_PAIR_PREFIX) or bool(
        parse_coordinate_batch_members(pq.description)
    )


def withdraw_items(
    wiki: DirView, reasons: Mapping[str, str], *, now: datetime | None = None
) -> list[str]:
    """Archive the pending items named in *reasons* (id -> why), unanswered.

    For ``athenaeum retire``, which has its own rule for what to close. Returns
    the ids actually moved.
    """

    def decide(
        pq: PendingQuestion,
    ) -> tuple[QueueItemRetirement | None, QueueItemRetirement | None]:
        if pq.answered or pq.id not in reasons:
            return None, None
        kind = "coordinate" if pq.decision_kind == "coordinate" else "question"
        return QueueItemRetirement(pq.id, kind, reasons[pq.id]), None

    return [item.id for item in _sweep(wiki, decide, apply=True, now=now).retired]


def withdraw_pairs(
    wiki: DirView, pairs: Mapping[str, Collection[str]], reason: str
) -> list[str]:
    """Take *pairs* (item id -> pair keys) out of open coordinate items; an item with no
    pair left is archived, the others keep their id. Returns the ids changed."""

    def decide(
        pq: PendingQuestion,
    ) -> tuple[QueueItemRetirement | None, QueueItemRetirement | None]:
        members = [str(m["pair"]) for m in parse_coordinate_batch_members(pq.description)]
        gone = tuple(pair for pair in members if pair in pairs.get(pq.id, ()))
        if pq.answered or not gone:
            return None, None
        item = QueueItemRetirement(pq.id, "coordinate", reason, gone, gone)
        return (item, None) if len(gone) == len(members) else (None, item)

    result = _sweep(wiki, decide, apply=True, now=None)
    return [item.id for item in (*result.retired, *result.trimmed)]


def _sweep(
    wiki: DirView,
    decide: Callable[
        [PendingQuestion], tuple[QueueItemRetirement | None, QueueItemRetirement | None]
    ],
    *,
    apply: bool,
    now: datetime | None,
    before_rewrite: Callable[[QueueRetirementResult], object] | None = None,
) -> QueueRetirementResult:
    result = QueueRetirementResult()
    if not wiki.present():
        return result
    for attempt in range(_ATTEMPTS):
        queue_file.require(wiki.root / PENDING_FILENAME)
        meta = wiki.files.meta(PENDING_FILENAME)
        raw = (
            queue_file.read_from(wiki.files, PENDING_FILENAME) if meta is not None else None
        )
        if meta is None or raw is None:
            return result
        result = QueueRetirementResult()
        kept: list[str] = []
        archived: list[tuple[str, str]] = []
        for index, block in enumerate(split_question_blocks(raw), start=1):
            pq = parse_block(block, block_index=index)
            retire, trim = decide(pq) if pq is not None else (None, None)
            if pq is not None and retire is not None:
                result.retired.append(retire)
                archived.append((pq.raw_block, retire.reason))
            elif trim is not None:
                result.trimmed.append(trim)
                kept.append(_trim(block, trim))
            else:
                kept.append(block)
        if not apply or not (result.retired or result.trimmed):
            return result
        text = join_question_blocks(["# Pending Questions", *kept])
        if archived:
            _archive(wiki, archived, now_iso(now))
        if before_rewrite is not None:
            before_rewrite(result)
        try:
            wiki.files.put(PENDING_FILENAME, text.encode("utf-8"), expect=meta.version)
        except storage.ConflictError:
            if attempt == _ATTEMPTS - 1:
                raise
            continue
        break
    result.applied = True
    log.info("queue: retired tombstoned items: %s", result.counts())
    return result


def reopen_pairs(
    store: storage.StorageFacade,
    result: QueueRetirementResult,
    *,
    lock: RunLock,
    location: str | None = None,
) -> int:
    """Stale-mark the ledgered verdicts of every pair *result* settled.

    A fresh verdict is never re-compared, so without this an unfolded page's
    pair would not be raised again (athenaeum#4154). The comparator skips
    tombstones, so the mark has no effect while the page stays folded.
    """
    reasons = {
        pair: f"queue item retired: {item.reason}"
        for item in (*result.retired, *result.trimmed)
        for pair in item.pairs
    }
    return mark_pairs_stale(store, reasons, lock=lock, location=location)


def hidden_item_ids(wiki: DirView, *, names: Iterable[str] | None = None) -> set[str]:
    """Ids the queue must not list: every pair they name is settled. Read-only."""
    if not wiki.present():
        return set()
    swept = retire_tombstoned_items(wiki, states=PageStates(wiki, names=names))
    return {item.id for item in swept.retired}
