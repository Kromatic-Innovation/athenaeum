# SPDX-License-Identifier: Apache-2.0
"""Apply an operator's answer to a comparator-raised question (athenaeum#4158).

A question the comparator raises carries ``comparator:<pair>`` as its source,
which names two pages and no file, so there is nothing to write an answer back
to. The answer is applied to the pages instead, and recorded in the verdict
ledger so the pair is not raised again while both pages are unchanged:

- "no conflict" records ``distinct``;
- "A supersedes B" (or the reverse) retires a side through
  :func:`athenaeum.supersession.enact_supersession`, the path automatic
  supersession uses;
- "A" / "B" to a direction question writes ``refines:`` on that side.

:func:`athenaeum.answers.ingest_answers` is handed
:func:`apply_comparator_answer` by its caller: this module imports the effect
layer, which ``answers`` must not.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.answers import PendingQuestion, _answer_body, parse_pending_questions
from athenaeum.comparator import (
    COEXIST_SEPARATOR,
    HUMAN_RULING_VERSION,
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_SPECIALIZATION,
    ComparatorPage,
    CompareOutcome,
    ledger_outcome,
    page_from_path,
)
from athenaeum.models import is_retired, is_tombstone
from athenaeum.storage import RunLock
from athenaeum.supersession import SUPERSESSION_APPLIED, SupersessionDecision
from athenaeum.verdict_effects import (
    CONTRADICTION_STATUS_FLAGGED,
    _enact_applied_supersession,
    _rewrite_frontmatter,
    write_refines_declaration,
)
from athenaeum.verdicts import page_id_for_path

log = logging.getLogger(__name__)

_PREFIX = "comparator:"

_SIDE_RE = re.compile(r"^Side (?P<side>[AB]): (?P<id>\S+)\s*$", re.MULTILINE)
# The variant raised when the specific side is known but its path was not.
_NAMED_SPECIFIC_RE = re.compile(
    r"Side [ab] is the more specific claim \(general: (?P<general>[^)\s]+)\)"
)
_PASSAGES_RE = re.compile(
    r"^Located conflicting passages:\n(?P<items>.*?)(?=^Blocked by:|^Answer with|\Z)",
    re.MULTILINE | re.DOTALL,
)

# The first line of an answer, normalised by :func:`_first_line`. Closed on
# purpose: an answer outside it is held, never guessed at.
_NO_CONFLICT_RE = re.compile(r"^(?:no|not a) (?:conflict|contradiction)\b")
_SUPERSEDES_RE = re.compile(r"^(?:side )?([ab]) supersedes (?:side )?([ab])\b")
_KEEP_RE = re.compile(r"^keep ([ab])\b")
_DIRECTION_RE = re.compile(
    r"^(?:side )?([ab])(?: is (?:the )?(?:more )?specific(?: claim| side)?"
    r"| refines (?:side )?[ab])?(?:$|\s*[.,;:(])"
)
_CONFIRM_RE = re.compile(r"^(?:ratify|approve|yes|done|added)\b")


@dataclass(frozen=True)
class _Side:
    page_id: str
    path: Path | None
    page: ComparatorPage | None


def _first_line(answer_body: str) -> str:
    for line in answer_body.splitlines():
        if line.strip():
            return " ".join(line.strip().strip("*\"'`").replace("_", " ").split()).lower()
    return ""


def _find_sides(wiki_dir: Path, page_ids: list[str]) -> list[_Side]:
    """The live page behind each id; a missing, retired or folded page has no path."""
    found: dict[str, tuple[Path, ComparatorPage]] = {}
    for info in storage.dir_view(wiki_dir).pages.list(hidden=True):
        path = wiki_dir / info.key.name
        page_id = page_id_for_path(path)
        if page_id not in page_ids or page_id in found:
            continue
        page = page_from_path(path)
        if not (is_retired(page.meta) or is_tombstone(page.meta)):
            found[page_id] = (path, page)
    return [_Side(i, *found.get(i, (None, None))) for i in page_ids]


def _passages(description: str) -> list[str]:
    block = _PASSAGES_RE.search(description)
    if block is None:
        return []
    items: list[str] = []
    for line in block.group("items").splitlines():
        if line.startswith("- "):
            items.append(line[2:].strip())
        elif line.strip() and items:
            items[-1] = f"{items[-1]} {line.strip()}"
    return items


def _clear_contested(pq: PendingQuestion, sides: list[_Side], pending_path: Path) -> None:
    """Lift the contested flag from each side no other open question still names."""
    open_blocks = [
        other.raw_block
        for other in parse_pending_questions(pending_path)
        if not other.answered and other.id != pq.id and other.conflict_type != "duplicate"
        and not other.source.startswith("coordinate-batch:")
    ]

    def _clear(meta: dict[str, Any]) -> None:
        meta.pop("contradictions_detected", None)
        if meta.get("status") == CONTRADICTION_STATUS_FLAGGED:
            del meta["status"]

    for side in sides:
        if side.path is None:
            continue
        named = re.compile(rf"(?<![\w-]){re.escape(side.page_id)}(?![\w-])")
        if any(named.search(block) for block in open_blocks):
            continue
        assert side.page is not None
        if (
            "contradictions_detected" in side.page.meta
            or side.page.meta.get("status") == CONTRADICTION_STATUS_FLAGGED
        ):
            _rewrite_frontmatter(side.path, _clear)


def _record(
    store: storage.StorageFacade,
    sides: list[_Side],
    outcome: CompareOutcome,
    *,
    pq: PendingQuestion,
    lock: RunLock,
    location: str | None,
) -> None:
    """Ledger the ruling against the pages as they read AFTER the edits."""
    pages = [page_from_path(s.path) for s in sides if s.path is not None]
    outcome.comparator_version = HUMAN_RULING_VERSION
    ledger_outcome(
        store,
        pages[0],
        pages[1],
        outcome,
        lock=lock,
        authority_basis=f"human:{pq.id}",
        decided_by=f"human:{pq.id}",
        location=location,
    )


def apply_comparator_answer(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    pending_path: Path,
    lock: RunLock,
    location: str | None = None,
) -> tuple[str, str]:
    """Apply one answered comparator question. Never raises.

    Returns ``("applied", what_was_done)`` or ``("held", why_not)``.
    """
    try:
        return _apply(pq, store, pending_path=pending_path, lock=lock, location=location)
    except Exception as exc:  # noqa: BLE001 -- one bad block must not abort the batch
        log.exception("comparator question %s: could not apply the answer", pq.id)
        return "held", f"unexpected error: {type(exc).__name__}: {exc}"


def _apply(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    pending_path: Path,
    lock: RunLock,
    location: str | None,
) -> tuple[str, str]:
    ids = pq.source.removeprefix(_PREFIX).strip().split("+")
    if len(ids) != 2 or not all(ids):
        return "held", f"malformed pair reference {pq.source!r}"
    # The pair key is sorted; only the Side lines say which page was A.
    named = {m.group("side"): m.group("id") for m in _SIDE_RE.finditer(pq.description)}
    if set(named) == {"A", "B"}:
        ids = [named["A"], named["B"]]
    sides = _find_sides(store.directory("wiki", location=location), ids)
    missing = [s.page_id for s in sides if s.path is None]
    answer = _first_line(_answer_body(pq))

    specific_named = _NAMED_SPECIFIC_RE.search(pq.description)
    is_direction = "Which side is the more specific claim?" in pq.description
    is_contradiction = "actually conflict" in pq.description
    accepted = ['"no conflict"']
    if is_contradiction:
        accepted += ['"A supersedes B"', '"B supersedes A"']
    elif is_direction:
        accepted += ['"A"', '"B" (the more specific side)']
    elif specific_named:
        accepted += ['"yes" (write the declaration)']

    if _NO_CONFLICT_RE.match(answer) and " supersedes " not in answer:
        if missing:
            return "applied", f"no conflict; {', '.join(missing)} is gone, so nothing to record"
        _clear_contested(pq, sides, pending_path)
        _record(
            store,
            sides,
            CompareOutcome(verdict=VERDICT_DISTINCT, separator=[COEXIST_SEPARATOR]),
            pq=pq,
            lock=lock,
            location=location,
        )
        return "applied", "no conflict; recorded, and not raised again while both pages are unchanged"

    winner: int | None = None
    specific: int | None = None
    if is_contradiction:
        match = _SUPERSEDES_RE.match(answer)
        if match and match.group(1) != match.group(2):
            winner = "ab".index(match.group(1))
        elif keep := _KEEP_RE.match(answer):
            winner = "ab".index(keep.group(1))
    elif is_direction:
        if match := _DIRECTION_RE.match(answer):
            specific = "ab".index(match.group(1))
    elif specific_named and _CONFIRM_RE.match(answer):
        general = specific_named.group("general")
        if general in ids:
            specific = 1 - ids.index(general)

    if winner is None and specific is None:
        return "held", (
            f"the answer is not one this question accepts; answer {' or '.join(accepted)}"
        )
    if missing:
        return "held", f"page {', '.join(missing)} no longer exists"

    if specific is not None:
        general_side = sides[1 - specific]
        target = sides[specific]
        assert target.path is not None
        write_refines_declaration(target.path, general_side.page_id)
        _clear_contested(pq, sides, pending_path)
        _record(
            store,
            sides,
            CompareOutcome(verdict=VERDICT_SPECIALIZATION),
            pq=pq,
            lock=lock,
            location=location,
        )
        return "applied", f"{target.page_id} now refines {general_side.page_id}"

    assert winner is not None
    passages = _passages(pq.description)
    loser = sides[1 - winner]
    assert loser.page is not None and sides[winner].page is not None
    decision = SupersessionDecision(
        action=SUPERSESSION_APPLIED,
        winner_id=sides[winner].page_id,
        loser_id=loser.page_id,
        located_passages=passages,
        conditions={},
        blocked_by=[],
        reason=f"operator answer to question {pq.id}",
    )
    page_a, page_b = sides[0].page, sides[1].page
    assert page_a is not None and page_b is not None
    _enacted, failure, unrecorded = _enact_applied_supersession(
        decision,
        page_a,
        page_b,
        sides[0].path,
        sides[1].path,
        store=store,
        location=location,
        now=None,
    )
    if failure is not None and not unrecorded:
        return "held", f"supersession of {loser.page_id} failed: {failure}"
    _clear_contested(pq, sides, pending_path)
    _record(
        store,
        sides,
        CompareOutcome(verdict=VERDICT_CONTRADICTION, conflicting_passages=passages),
        pq=pq,
        lock=lock,
        location=location,
    )
    detail = f"{sides[winner].page_id} supersedes {loser.page_id}"
    if unrecorded:
        detail += f" (the supersession ledger row was not written: {failure})"
    return "applied", detail
