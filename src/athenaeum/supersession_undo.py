# SPDX-License-Identifier: Apache-2.0
"""Take back a supersession: ``athenaeum decisions unfold`` on a superseded page.

A supersession comes from the answer "A supersedes B" to a question, or from the engine. An
answer does more than retire the page: it lifts the contested flag that came with the
question from both pages, and records a ruling in the verdict ledger.
:func:`take_back` undoes all of it, in this order:

1. **The page.** The three ``superseded_*`` fields go. If this supersession replaced an
   earlier one that still stands, the page gets that one back.
2. **The question.** It is taken from the archive and opened again. The answers given before
   are refused by it, so the next ``ingest-answers`` does not retire the page again.
3. **The contested flag.** It goes back on the pages it was lifted from, where it was. It says
   that a question about the page is open, and only the answer to one lifts it, so it is
   not put back when the question is not.
4. **The record.** A ``reversed`` row in the supersession ledger says how far this came.
5. **The ruling.** The verdict that the supersession left is marked stale, so the next
   comparison decides the pair afresh. The engine does not supersede the pair by itself
   again (:func:`athenaeum.supersession.reversals_of`).

Whatever could not be undone is named with the reason. What somebody changed since is
settled: it is theirs now. Anything else that is left makes the result ``partial``: the same
command goes on where it stopped, also after an interruption, because it goes by the ledger
and not by the page alone.

The ledger names the fields of the flag, whose values are not private. No text comes back
from a copy unless the pages still hold it: a passage or a title that is gone from its page
may have been redacted.

Layering: tier 7 (orchestration): it opens a question again with the code that does so when
an answer is refused.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.answer_ingest import asked_again
from athenaeum.answers import (
    PendingQuestion,
    join_question_blocks,
    parse_block,
    parse_pending_questions,
    read_versioned,
    split_question_blocks,
    write_text,
)
from athenaeum.comparator import (
    AGENT_RULING_VERSION,
    HUMAN_RULING_VERSION,
    VERDICT_CONTRADICTION,
    page_from_path,
    passages_located,
)
from athenaeum.contact_patterns import is_pii_flagged
from athenaeum.coordinate_record import verdict_ref
from athenaeum.coordinate_undo import (
    _ANSWERED,
    _ATTEMPTS,
    _BUSY,
    _CHANGED,
    _FOLDED,
    _NO_PAGE,
    _names,
    _Pages,
)
from athenaeum.decision_answers import answer_file_names
from athenaeum.models import (
    is_tombstone,
    parse_frontmatter,
    parse_superseded_by,
    render_frontmatter,
    slugify,
)
from athenaeum.resolution_claims import default_resolution_claims_path
from athenaeum.supersession import (
    SUPERSESSION_APPLIED,
    SUPERSESSION_LEDGER_NAME,
    SUPERSESSION_REVERSED,
    append_supersession_record,
    read_supersession_records,
)
from athenaeum.verdict_effects import _title, passages_of
from athenaeum.verdicts import lookup_pair, make_pair_key, mark_pairs_stale, page_id_for_path

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from athenaeum.storage import RunLock, StorageFacade
    from athenaeum.verdicts import VerdictEntry

__all__ = ["NothingToTakeBack", "TakeBackNotPossible", "superseded_by", "take_back"]

_KEYS = ("superseded_by", "superseded_claim", "superseded_at")
_FLAG = ("status", "contradictions_detected")
_RULINGS = (HUMAN_RULING_VERSION, AGENT_RULING_VERSION)
#: How an answered supersession names its question, in the ledger row and in the verdict.
_ANSWER_RE = re.compile(r"(?:answer to question |^human:|-answer:)(?P<id>[0-9a-f]{12})$")
_ARCHIVE_LINES = ("**Archived**:", "**Write-back**:")

# Why something was not undone. Fixed text: it may never carry a value.
_LATER_RULING = "a later ruling decided the pair"
_RENAMED = "a page has another name now, so the question no longer fits"
_PRIVATE = "a page holds private data now, so nothing about it goes into the queue"
_REDACTED = "the pages do not hold its passages any more"
_AGAIN = "the question was opened again before, and has been answered or withdrawn since"
_NO_QUESTION = "the question was not found in the archive"
_UNRECORDED = (
    "the answer was applied before this was recorded; if the page had the contested flag, "
    "set it by hand"
)
_NOT_IN_LEDGER = "the supersession before this one is not in the ledger, so its text is not known"

#: What is left belongs to somebody else now. Anything else that is left can still be undone.
_SETTLED = frozenset({_CHANGED, _LATER_RULING, _RENAMED, _PRIVATE, _REDACTED, _AGAIN})


class NothingToTakeBack(ValueError):
    """The page is not superseded, and no supersession of it is half undone."""


class TakeBackNotPossible(RuntimeError):
    """It cannot be done now; nothing was changed, so it can be repeated."""


@dataclass
class _Applied:
    """One supersession of the page: the rows of the ledger about it."""

    winner: str
    question: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: An earlier run has begun to take it back: its row.
    begun: dict[str, Any] | None = None

    @property
    def recorded(self) -> bool:
        """Whether the ledger says what else was changed."""
        return any("uids" in row for row in self.rows)

    @property
    def replaced(self) -> dict[str, Any] | None:
        """The mark the page had before (``{}`` for none); ``None`` if nothing says so."""
        return next((dict(row["replaced"]) for row in self.rows if "replaced" in row), None)


def _question_of(text: object) -> str:
    match = _ANSWER_RE.search(str(text or ""))
    return match.group("id") if match else ""


def _rows_about(
    store: StorageFacade, location: str | None, page_id: str, uid: str
) -> list[dict[str, Any]]:
    """The rows about the page as the loser, under this name or, by its uid, another one."""
    # A ledger that cannot be read raises here: taken for an empty one, it would say that
    # nothing else was changed.
    try:
        store.ledgers.read(SUPERSESSION_LEDGER_NAME, location=location)
    except storage.NotFoundError:
        return []
    return [
        row
        for row in read_supersession_records(store, location=location)
        if row.get("loser_id") == page_id
        or (uid and (row.get("uids") or {}).get(str(row.get("loser_id"))) == uid)
    ]


def _standing(rows: list[dict[str, Any]]) -> tuple[list[_Applied], dict[str, Any] | None]:
    """The supersessions of one page that were not taken back in full, oldest first, and the
    last row that took one back in full."""
    stack: list[_Applied] = []
    done: dict[str, Any] | None = None
    for row in rows:
        winner = str(row.get("winner_id") or "")
        question = str(row.get("question") or "") or _question_of(row.get("reason"))
        same = [s for s in stack if s.winner == winner and question in ("", s.question)]
        if row.get("action") == SUPERSESSION_APPLIED:
            if same and same[-1] is stack[-1] and same[-1].begun is None and question:
                same[-1].rows.append(row)  # an interrupted answer that was applied again
                continue
            stack = [s for s in stack if not (s in same and s.begun)]
            stack.append(_Applied(winner, question, [row]))
        elif row.get("action") == SUPERSESSION_REVERSED:
            if row.get("complete", True):
                done = row
                if same:
                    stack.remove(same[-1])
            elif same:
                same[-1].begun = row
            else:
                stack.append(_Applied(winner, question, [], row))
    return stack, done


@dataclass
class _Run:
    """One run of the command."""

    store: StorageFacade
    location: str | None
    path: Path
    page_id: str  #: the name the ledger knows the page by
    applied: _Applied
    earlier: _Applied | None
    ruling: VerdictEntry | None
    question: str
    restored: list[dict[str, Any]] = field(default_factory=list)
    kept: list[dict[str, Any]] = field(default_factory=list)
    opened: bool = False

    def __post_init__(self) -> None:
        self.pages = _Pages(self.store, self.location)
        wiki = default_resolution_claims_path(self.store, location=self.location).parent
        self.pending = wiki / "_pending_questions.md"
        self.archive = wiki / "_pending_questions_archive.md"
        self.uids: dict[str, str] = {}
        for row in self.applied.rows:
            self.uids.update({k: str(v or "") for k, v in (row.get("uids") or {}).items()})

    @property
    def ours(self) -> bool:
        """Whether the ruling that counts for the pair is the one this supersession left, or
        the engine's own that led to it. Anybody else's stands."""
        entry = self.ruling
        if entry is None or entry.stale:
            return True
        if entry.verdict != VERDICT_CONTRADICTION:
            return False
        if entry.basis.comparator_version not in _RULINGS:
            return True
        return bool(self.question) and _question_of(entry.basis.authority_basis) == self.question

    def _keep(self, reason: str, **item: Any) -> None:
        self.kept.append({**item, "reason": reason})

    # -- the page ---------------------------------------------------------------------------

    def _mark_before(self) -> tuple[dict[str, Any], str]:
        """``(the superseded_* fields from before, why some of them are missing)``."""
        replaced = self.applied.replaced
        if replaced == {}:
            return {}, ""  # also when the ledger has an earlier one: somebody had cleared it
        known = self.earlier if self.earlier is not None and self.earlier.rows else None
        if replaced and not (known and _names(replaced["by"], known.winner)):
            lost = [name for name in replaced["fields"] if name != "superseded_by"]
            return {"superseded_by": replaced["by"]}, _NOT_IN_LEDGER if lost else ""
        if known is None:
            return {}, ""
        row = known.rows[-1]
        passages = list(row.get("located_passages") or [])
        mark = {
            "superseded_by": row["winner_id"],
            "superseded_claim": passages,
            "superseded_at": row.get("at"),
        }
        if self._still_said(passages, row):
            return mark, ""
        del mark["superseded_claim"]
        return mark, _REDACTED

    def restore_page(self) -> None:
        """Remove the mark, or put the one back that it replaced."""
        earlier, missing = self._mark_before()

        def put_back(meta: dict[str, Any]) -> str:
            by = parse_superseded_by(meta)
            if not by or (
                _names(by, str(earlier.get("superseded_by") or ""))
                and str(meta.get("superseded_at")) == str(earlier.get("superseded_at"))
            ):
                return ""  # an earlier run did it
            if not _names(by, self.applied.winner):
                return _CHANGED
            for name in _KEYS:
                if name in earlier:
                    meta[name] = earlier[name]
                else:
                    meta.pop(name, None)
            return ""

        changed, reason = _edit(self.path, put_back)
        item = {"page": page_id_for_path(self.path), "fields": list(_KEYS)}
        if reason:
            self._keep(reason, **item)
        elif changed:
            self.restored.append(item)
        if missing and not reason:
            lost = [name for name in _KEYS if name not in earlier]
            self._keep(missing, **{**item, "fields": lost})

    def _still_said(self, passages: list[str], row: Mapping[str, Any]) -> bool:
        """Whether the pages of the earlier supersession *row* still hold its *passages*."""
        winner = str(row["winner_id"])
        uid = str((row.get("uids") or {}).get(winner) or "")
        other, _reason = self.pages.find(winner, uid)
        if other is None:
            return False
        sides = [page_from_path(path) for path in (self.path, other)]
        return not any(is_pii_flagged(side.meta) for side in sides) and passages_located(
            passages, sides[0].body, sides[1].body
        )

    # -- the question -------------------------------------------------------------------------

    def in_queue(self) -> PendingQuestion | None:
        """The block of the question that is in the queue now."""
        found = [pq for pq in parse_pending_questions(self.pending) if pq.id == self.question]
        return found[-1] if found else None

    def open_question(self) -> None:
        """Open the answered question again, unless something says otherwise."""
        if self.in_queue() is not None:
            self.opened = True
            return
        reason, block = self._why_not()
        if not reason:
            files = answer_file_names(self.store, self.question)
            reason = self._put_in_queue(block, files)
        if reason:
            self._keep(reason, question=self.question)
            return
        self.opened = True
        self.restored.append({"question": self.question})

    def _why_not(self) -> tuple[str, PendingQuestion | None]:
        """``("", its archived block)``, or the reason why the question stays closed."""
        if not self.ours:
            return _LATER_RULING, None
        if (self.applied.begun or {}).get("opened"):
            return _AGAIN, None
        # Newest first.
        found = [pq for pq in parse_pending_questions(self.archive) if pq.id == self.question]
        if not found:
            return _NO_QUESTION, None
        sides = []
        for page_id in found[0].source.removeprefix("comparator:").strip().split("+"):
            path, reason = self.pages.find(page_id, self.uids.get(page_id, ""))
            if path is None:
                return reason, None
            page = page_from_path(path)
            if is_tombstone(page.meta):
                return _FOLDED, None
            if page.id != page_id:
                return _RENAMED, None
            if is_pii_flagged(page.meta):
                return _PRIVATE, None
            sides.append(page)
        # The block quotes the pages. It may not bring back what has gone from them.
        passages = passages_of(found[0].description)
        said = " ".join(found[0].question.split())
        if (
            len(sides) != 2
            or (passages and not passages_located(passages, sides[0].body, sides[1].body))
            or not all(f'"{" ".join(_title(side).split())}"' in said for side in sides)
        ):
            return _REDACTED, None
        return "", found[0]

    def _put_in_queue(self, block: PendingQuestion | None, answer_files: list[str]) -> str:
        assert block is not None
        text = "\n".join(
            line for line in block.raw_block.split("\n") if not line.startswith(_ARCHIVE_LINES)
        )
        clean = parse_block(text, block_index=1)
        if clean is None:
            return _NO_QUESTION
        opened = asked_again(
            clean,
            clean.pages_as_asked,
            answer_files,
            why="somebody undid it with `athenaeum decisions unfold`, so please answer again",
            became="taken back",
        )
        for _attempt in range(_ATTEMPTS):
            queued, version = read_versioned(self.pending)
            if queued is not None and queued.strip():
                blocks = [*split_question_blocks(queued), opened]
            else:
                blocks = [opened]
            body = join_question_blocks(["# Pending Questions", *(b.rstrip("\n") for b in blocks)])
            try:
                write_text(self.pending, body, expect=version)
            except storage.ConflictError:
                continue
            return ""
        return _BUSY

    # -- the contested flag --------------------------------------------------------------------

    def restore_flags(self) -> None:
        """Put the contested flag back on the pages that the answer lifted it from."""
        lifted: dict[str, list[dict[str, Any]]] = {}
        for row in self.applied.rows:
            for page_id, fields in (row.get("lifted") or {}).items():
                lifted.setdefault(page_id, fields)
        closed = next(
            (str(k["reason"]) for k in self.kept if k.get("question") == self.question), ""
        )
        if not self.applied.recorded:
            for page_id in make_pair_key(self.page_id, self.applied.winner).split("+", 1):
                path, reason = self.pages.find(page_id, "")
                if path is None or not set(_FLAG) <= set(self.pages.meta(path)):
                    why = closed or reason or _UNRECORDED
                    self._keep(why, page=page_id, fields=list(_FLAG))
        for page_id, fields in lifted.items():
            item = {"page": page_id, "fields": [str(f["field"]) for f in fields]}
            path, reason = self.pages.find(page_id, self.uids.get(page_id, ""))
            changed = False
            if path is not None and not self.opened:
                reason = closed
            elif path is not None:
                changed, reason = _edit(path, partial(_set_fields, fields))
            if reason:
                self._keep(reason, **item)
            elif changed:
                self.restored.append(item)

    @property
    def left(self) -> int:
        """How much is left that the command could still undo."""
        return sum(1 for item in self.kept if item["reason"] not in _SETTLED)


def _set_fields(fields: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    """Add *fields* to *meta*, each after the field it came after."""
    for entry in fields:
        name, after = str(entry["field"]), str(entry.get("after") or "")
        if name in meta:
            if meta[name] != entry["value"]:
                return _CHANGED
            continue
        if entry["value"] is None:
            return _UNRECORDED
        items = list(meta.items())
        names = [key for key, _value in items]
        at = names.index(after) + 1 if after in names else len(items) if after else 0
        items.insert(at, (name, entry["value"]))
        meta.clear()
        meta.update(items)
    return ""


def _edit(path: Path, change: Callable[[dict[str, Any]], str]) -> tuple[bool, str]:
    """Apply *change* to the frontmatter of the page at *path*, against the version read.

    *change* returns a reason to write nothing. Returns ``(written, reason)``.
    """
    files = storage.dir_view(path.parent).files
    for _attempt in range(_ATTEMPTS):
        found = files.meta(path.name)
        data = files.read(path.name) if found is not None else None
        if found is None or data is None:
            return False, _NO_PAGE
        parsed, body = parse_frontmatter(data.decode("utf-8"))
        before = dict(parsed) if isinstance(parsed, dict) else {}
        if is_tombstone(before):
            return False, _FOLDED
        meta = dict(before)
        reason = change(meta)
        if reason or list(meta.items()) == list(before.items()):
            return False, reason
        try:
            files.put(
                path.name, (render_frontmatter(meta) + body).encode("utf-8"), expect=found.version
            )
        except storage.ConflictError:
            continue  # the page changed since it was read: plan it again
        return True, ""
    return False, _BUSY


def _find(
    store: StorageFacade, path: Path, location: str | None
) -> tuple[_Applied | None, _Applied | None, dict[str, Any] | None]:
    """``(the supersession to take back, the one it replaced, the last one taken back)``."""
    meta = page_from_path(path).meta
    rows = _rows_about(store, location, page_id_for_path(path), str(meta.get("uid") or ""))
    stack, done = _standing(rows)
    stamped = parse_superseded_by(meta)
    if not stack:
        return _Applied(slugify(stamped), "") if stamped else None, None, done
    # Always the last one, also when the page has the mark of an earlier one, or none: then
    # a run was interrupted, or left something, after it had written the page.
    last = stack[-1]
    known = {s.winner for s in stack} | {str((last.replaced or {}).get("by") or "")} - {""}
    if stamped and last.begun is None and not any(_names(stamped, name) for name in known):
        return _Applied(slugify(stamped), ""), None, done  # the ledger does not know it
    return last, next((s for s in reversed(stack[:-1]) if s.begun is None), None), done


def superseded_by(store: StorageFacade, page_path: Path, *, location: str | None = None) -> str:
    """The winner of the supersession that :func:`take_back` would undo; ``""`` for none."""
    applied, _earlier, _done = _find(store, Path(page_path), location)
    return "" if applied is None else applied.winner


def take_back(
    store: StorageFacade,
    page_path: Path,
    *,
    lock: RunLock,
    location: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Take back the supersession that retired the page at *page_path*.

    Returns ``ok``, ``status``, ``winner``, ``question`` (the id, ``""`` when nobody was
    asked), ``left`` (how much is left to undo), ``marked_stale`` and the lists ``restored``
    and ``kept``, which name pages, fields and questions and never hold a value. ``status``
    is ``restored`` when nothing of it is left, except what somebody changed since, and
    ``partial`` when something is: see ``kept``, and run it again. ``ok`` is then ``False``.

    Raises :class:`NothingToTakeBack`, or :class:`TakeBackNotPossible` with nothing changed.
    """
    path = Path(page_path)
    applied, earlier, done = _find(store, path, location)
    if applied is None:
        return _finish_done(store, done, path, lock=lock, location=location)
    known_as = str(applied.rows[-1]["loser_id"]) if applied.rows else page_id_for_path(path)
    pair = make_pair_key(known_as, applied.winner)
    ruling = lookup_pair(store, pair, location=location)
    question = applied.question
    if not question and not applied.recorded and ruling is not None:
        if ruling.verdict == VERDICT_CONTRADICTION:
            question = _question_of(ruling.basis.authority_basis)
    run = _Run(
        store=store,
        location=location,
        path=path,
        page_id=known_as,
        applied=applied,
        earlier=earlier,
        ruling=ruling,
        question=question,
    )
    if question:
        queued = run.in_queue()
        if queued is not None and queued.answered:
            raise TakeBackNotPossible(f"question {question}: {_ANSWERED}")
    run.restore_page()
    if question:
        run.open_question()
        run.restore_flags()
    row: dict[str, Any] = {
        "action": SUPERSESSION_REVERSED,
        "winner_id": applied.winner,
        "loser_id": known_as,
        "located_passages": [],
        "complete": not run.left,
        "opened": run.opened or bool((applied.begun or {}).get("opened")),
        "question": question,
        "verdict": verdict_ref(ruling) if ruling is not None and run.ours else "",
    }
    if applied.begun is None or any(applied.begun.get(k) != v for k, v in row.items()):
        stamped_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
        append_supersession_record(store, {**row, "at": stamped_at}, location=location)
    # After the row: a pair that is compared again must find it.
    marked = 0
    if ruling is not None and not ruling.stale and run.ours:
        marked = mark_pairs_stale(
            store, {pair: "the supersession was taken back"}, lock=lock, location=location
        )
    return {
        "ok": not run.left,
        "status": "partial" if run.left else "restored",
        "winner": applied.winner,
        "question": question,
        "left": run.left,
        "marked_stale": marked,
        "restored": run.restored,
        "kept": run.kept,
    }


def _finish_done(
    store: StorageFacade,
    done: dict[str, Any] | None,
    path: Path,
    *,
    lock: RunLock,
    location: str | None,
) -> dict[str, Any]:
    """Mark the ruling stale when an earlier run was interrupted just before it did."""
    if done is not None and done.get("verdict"):
        pair = make_pair_key(str(done["loser_id"]), str(done["winner_id"]))
        entry = lookup_pair(store, pair, location=location)
        if entry is not None and not entry.stale and verdict_ref(entry) == done["verdict"]:
            reason = {pair: "the supersession was taken back"}
            return {
                "ok": True,
                "status": "restored",
                "winner": str(done["winner_id"]),
                "question": str(done.get("question") or ""),
                "left": 0,
                "marked_stale": mark_pairs_stale(store, reason, lock=lock, location=location),
                "restored": [],
                "kept": [],
            }
    raise NothingToTakeBack(f"{path.name} is not superseded; nothing to restore")
