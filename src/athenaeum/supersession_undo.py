# SPDX-License-Identifier: Apache-2.0
"""Take back a supersession: ``athenaeum decisions unfold`` on a superseded page.

A supersession comes from the answer "A supersedes B" to a question, or from the engine. An
answer does more than retire the page: it lifts the contested flag that came with the
question from both pages, and records a ruling in the verdict ledger.
:func:`take_back` undoes all of it, in this order:

1. **The page.** The three ``superseded_*`` fields go. If this supersession replaced an
   earlier one that still stands, the page gets that one back.
2. **The question.** The pair is asked about again, in a question made from the pages as they
   are now. It has an id of its own, so no answer given before is applied to it.
3. **The contested flag.** It goes back on the pages it was lifted from, where it was. It says
   that a question about the page is open, and only the answer to one lifts it, so it is
   not put back when the question is not.
4. **The record.** A ``reversed`` row in the supersession ledger says how far this came.
5. **The ruling.** The verdict that the supersession left is marked stale, so the next
   comparison decides the pair afresh. The engine does not supersede the pair by itself
   again (:func:`athenaeum.supersession.records_between`).

Whatever could not be undone is named with the reason. What somebody changed since is
settled: it is theirs now. Anything else that is left makes the result ``partial``: the same
command goes on where it stopped, also after an interruption, because it goes by the ledger
and not by the page alone.

Nothing is taken over from the archived question or its answers, as what they say may have
been redacted since. A passage from the ledger is used only while the pages still hold it. A
question about a page that fewer people may read than usual shows no text at all.

Layering: tier 6 (routines).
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
from athenaeum.answers import PendingQuestion, answer_body, parse_pending_questions
from athenaeum.comparator import (
    AGENT_RULING_VERSION,
    HUMAN_RULING_VERSION,
    VERDICT_CONTRADICTION,
    page_from_path,
    passages_located,
)
from athenaeum.comparator_answers import ANSWER_SUPERSEDES, read_answer
from athenaeum.contact_patterns import is_pii_flagged
from athenaeum.coordinate_record import verdict_ref
from athenaeum.coordinate_undo import (
    _ATTEMPTS,
    _BUSY,
    _CHANGED,
    _FOLDED,
    _NO_PAGE,
    _names,
    _Pages,
)
from athenaeum.models import (
    ACCESS_LEVELS,
    is_tombstone,
    parse_audience,
    parse_frontmatter,
    parse_superseded_by,
    render_frontmatter,
    slugify,
)
from athenaeum.queue_tombstones import withdraw_items
from athenaeum.resolution_claims import default_resolution_claims_path
from athenaeum.supersession import (
    CLAIM_WITHHELD,
    SUPERSESSION_APPLIED,
    SUPERSESSION_LEDGER_NAME,
    SUPERSESSION_REVERSED,
    append_supersession_record,
    claim_for,
    is_claim_of,
    names_page,
    read_supersession_records,
    uids_of,
)
from athenaeum.verdict_effects import CONTRADICTION_STATUS_FLAGGED, ask_contradiction
from athenaeum.verdicts import (
    iter_live_entries,
    lookup_pair,
    make_pair_key,
    mark_pairs_stale,
    page_id_for_path,
)

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from athenaeum.storage import RunLock, StorageFacade
    from athenaeum.verdicts import VerdictEntry

__all__ = ["NothingToTakeBack", "TakeBackNotPossible", "superseded_by", "take_back"]

_KEYS = ("superseded_by", "superseded_claim", "superseded_at")
_FLAG = ("status", "contradictions_detected")
_RULINGS = (HUMAN_RULING_VERSION, AGENT_RULING_VERSION)
#: How an answered supersession names its question, in the ledger row and in the verdict.
_ANSWER_RE = re.compile(r"(?:answer to question |^human:|-answer:)(?P<id>[0-9a-f]{12})$")
#: What :func:`ask_contradiction` writes when an earlier answer was taken back.
_ASKED_AGAIN_RE = re.compile(r"^Asked again: .*\((?P<ids>[0-9a-f, ]+)\)\.$", re.MULTILINE)

# Why something was not undone. Fixed text: it may never carry a value.
_LATER_RULING = "a later ruling decided the pair"
_PRIVATE = "a page holds private data now, so nothing about it goes into the queue"
_REDACTED = "the pages do not hold its passages any more"
_AGAIN = "the question was opened again before, and has been answered or withdrawn since"
_HIDDEN = "not everybody may read this page, so the question does not show its text"
_WINNER_GONE = (
    "it is superseded again, as before, by a page that was not found; run the command again "
    "to take that back as well"
)
_UNRECORDED = (
    "the answer was applied before this was recorded; if the page had the contested flag, "
    "set it by hand"
)
_DAMAGED = (
    f"its record in wiki/{SUPERSESSION_LEDGER_NAME} is missing or damaged, or does not fit the "
    "page; check the contested flags of both pages, or repair the file, and run the command again"
)
_NOT_IN_LEDGER = "the supersession before this one is not in the ledger, so its text is not known"

#: What is left belongs to somebody else now. Anything else that is left can still be undone.
_SETTLED = frozenset({_CHANGED, _LATER_RULING, _PRIVATE, _REDACTED, _AGAIN, _HIDDEN, _WINNER_GONE})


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
    #: The page has the mark of a supersession that the ledger does not hold.
    lost: bool = False

    @property
    def damaged(self) -> bool:
        """Whether something about it is missing from the ledger that should be there."""
        rows = [*self.rows, *([self.begun] if self.begun else [])]
        return self.lost or any(row.get("damaged") for row in rows)

    @property
    def passages(self) -> list[str]:
        """The passages it was decided on, from the newest record that has them."""
        rows = [*([self.begun] if self.begun else []), *reversed(self.rows)]
        return next((row["located_passages"] for row in rows if row["located_passages"]), [])

    @property
    def recorded(self) -> bool:
        """Whether the ledger says which flags were lifted."""
        return any("lifted" in row for row in self.rows)

    @property
    def replaced(self) -> dict[str, Any] | None:
        """The mark the page had before (``{}`` for none); ``None`` if nothing says so."""
        return next((dict(row["replaced"]) for row in self.rows if "replaced" in row), None)


def _question_of(text: object) -> str:
    match = _ANSWER_RE.search(str(text or ""))
    return match.group("id") if match else ""


def _is_lifted(value: object) -> bool:
    """Whether *value* can be what ``comparator_answers`` records as lifted."""
    if not isinstance(value, Mapping):
        return False
    for page_id, fields in value.items():
        if not isinstance(page_id, str) or not isinstance(fields, list):
            return False
        for entry in fields:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("after"), str):
                return False
            held = entry.get("value", "")
            if entry.get("field") == "status":
                valid = held == CONTRADICTION_STATUS_FLAGGED
            else:
                valid = entry.get("field") == "contradictions_detected" and (
                    held is None or isinstance(held, int)
                )
            if not valid:
                return False
    return True


def _is_replaced(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    fields = value.get("fields")
    return not value or (
        isinstance(value.get("by"), str)
        and bool(value["by"])
        and isinstance(fields, list)
        and all(name in _KEYS for name in fields)
    )


def _checked(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*rows* without what is damaged: a row that names no two pages goes, and of any other
    the damaged part, and the row says so. So nothing fails half-way."""
    out = []
    for row in rows:
        if not all(isinstance(row.get(k), str) and row[k] for k in ("winner_id", "loser_id")):
            continue
        uids, passages = row.get("uids", {}), row.get("located_passages")
        clean = {**row, "uids": uids_of(row)}
        damaged = not isinstance(uids, Mapping) or not all(
            isinstance(uid, str) for uid in uids.values()
        )
        applied = row.get("action") == SUPERSESSION_APPLIED
        if not isinstance(passages, list) or not all(isinstance(p, str) for p in passages):
            clean["located_passages"] = []
            damaged = damaged or applied or passages is not None
        elif applied and not passages:
            damaged = True
        checks = {
            "lifted": _is_lifted,
            "replaced": _is_replaced,
            "question": lambda value: isinstance(value, str),
        }
        for name, valid in checks.items():
            if name in row and not valid(row[name]):
                del clean[name]
                damaged = True
        out.append({**clean, "damaged": damaged or row.get("damaged") is True})
    return out


def _rows_about(
    store: StorageFacade, location: str | None, path: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(every row, those about the page at *path* as the loser)``, under any name it had."""
    # A ledger that cannot be read raises here: taken for an empty one, it would say that
    # nothing else was changed.
    try:
        store.ledgers.read(SUPERSESSION_LEDGER_NAME, location=location)
    except storage.NotFoundError:
        return [], []
    rows = _checked(read_supersession_records(store, location=location))
    meta = page_from_path(path).meta
    page_id, uid = page_id_for_path(path), str(meta.get("uid") or "")
    by, claim, at = parse_superseded_by(meta), meta.get("superseded_claim"), meta.get(_KEYS[2])

    def about(row: dict[str, Any]) -> bool:
        if names_page(row, row["loser_id"], page_id, uid):
            return True
        # A page without a uid that was renamed is known by the mark it has, or by the row
        # of the run that began to take it back.
        if not uid and row.get("now") == page_id:
            return True
        if not (
            row.get("action") == SUPERSESSION_APPLIED
            and at is not None
            and _names(by, row["winner_id"])
            and str(at) == str(row.get("at"))
            and (row["loser_id"] == page_id or is_claim_of(claim, row["located_passages"]))
        ):
            return False
        if uid and uids_of(row).get(row["loser_id"]):
            row["damaged"] = True  # it is this mark, but the row gives the page another uid
        return True

    names = {row["loser_id"] for row in rows if about(row)} if not uid else set()
    return rows, [row for row in rows if row["loser_id"] in names or about(row)]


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
    question: str
    ruling: VerdictEntry | None = None  #: the newest one that stands
    later: bool = False  #: another supersession of the pair was applied after this one
    restored: list[dict[str, Any]] = field(default_factory=list)
    kept: list[dict[str, Any]] = field(default_factory=list)
    opened: bool = False

    def __post_init__(self) -> None:
        self.pages = _Pages(self.store, self.location)
        wiki = default_resolution_claims_path(self.store, location=self.location).parent
        self.pending = wiki / "_pending_questions.md"
        self.archive = wiki / "_pending_questions_archive.md"
        self.uids: dict[str, str] = {}
        for row in [*self.applied.rows, *([self.applied.begun] if self.applied.begun else [])]:
            self.uids.update(uids_of(row))
        meta = self.pages.meta(self.path)
        claim = meta.get("superseded_claim")
        #: The passages; for want of a record, the ones that the mark on the page shows.
        self.passages = self.applied.passages
        if (
            not self.passages
            and _names(parse_superseded_by(meta), self.applied.winner)
            and isinstance(claim, list)
            and all(isinstance(p, str) for p in claim)
            and CLAIM_WITHHELD not in claim
        ):
            self.passages = claim
        winner, reason = self.find(self.applied.winner)
        self.damaged = self.applied.damaged or reason == _DAMAGED
        #: The pair as the pages are named now, and as the ledger knows it.
        self.pairs = {
            make_pair_key(page_id_for_path(self.path), page_id_for_path(winner))
            if winner is not None
            else "",
            make_pair_key(self.page_id, self.applied.winner),
        } - {""}

    def uids_now(self) -> dict[str, str]:
        """The uids of the pair, by the names the ledger has, with those given since."""
        found = {k: v for k, v in self.uids.items() if k != self.page_id}
        for page_id in (self.page_id, self.applied.winner):
            path, _reason = self.find(page_id)
            if path is not None and not found.get(page_id) and (uid := self.pages.uid(path)):
                found[page_id] = uid
        return found

    def find(self, page_id: str) -> tuple[Path | None, str]:
        """The page that the ledger calls *page_id*, or the reason why there is none."""
        if page_id == self.page_id:
            return self.path, ""
        path, reason = self.pages.find(page_id, self.uids.get(page_id, ""))
        if path is None and self.uids.get(page_id) and self.pages.find(page_id, "")[0]:
            reason = _DAMAGED  # there is a page of that name, with another uid
        return path, reason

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
        # A question can be asked again on the same day under the same id, so the id alone
        # does not say which of its answers a ruling comes from.
        if self.later:
            return False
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
        if self.pages.find(known.winner, uids_of(row).get(known.winner, ""))[0] is None:
            mark = {"superseded_by": row["winner_id"], "superseded_at": row.get("at")}
            return mark, _WINNER_GONE
        mark = {
            "superseded_by": row["winner_id"],
            "superseded_claim": passages,
            "superseded_at": row.get("at"),
        }
        claim = self._still_said(passages, row)
        if claim:
            return {**mark, "superseded_claim": claim}, ""
        del mark["superseded_claim"]
        return mark, _REDACTED if passages else _DAMAGED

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

    def _still_said(self, passages: list[str], row: Mapping[str, Any]) -> list[str]:
        """The *passages* of the earlier supersession *row* as this page may hold them;
        ``[]`` when the two pages do not hold them any more."""
        winner = str(row["winner_id"])
        other, _reason = self.pages.find(winner, uids_of(row).get(winner, ""))
        if other is None:
            return []
        sides = [page_from_path(path) for path in (self.path, other)]
        if any(is_pii_flagged(side.meta) for side in sides) or not passages_located(
            passages, sides[0].body, sides[1].body
        ):
            return []
        return claim_for(sides[0].meta, sides[0].body, sides[1].meta, passages)

    # -- the question -------------------------------------------------------------------------

    def _blocks(self, path: Path) -> list[PendingQuestion]:
        """The questions in the file at *path* about which of the two supersedes the other."""
        sources = {f"comparator:{pair}" for pair in self.pairs}
        return [
            pq
            for pq in parse_pending_questions(path)
            if pq.source.strip() in sources and pq.conflict_type != "duplicate"
        ]

    def why_not_yet(self) -> str:
        """Why nothing may be done yet: ``ingest-answers`` was stopped before it had finished
        with an answer that retires the page, or has not begun, or holds it. ``""`` if none."""
        for pq in self._blocks(self.pending):
            held = re.search(r"^\*\*Write-back\*\*: (held|waived)", pq.raw_block, re.MULTILINE)
            state = held.group(1) if held else ""
            if not pq.answered or state == "waived":
                continue
            said = read_answer(pq.source, pq.description, answer_body(pq)).verdict
            if pq.id != self.question and said != ANSWER_SUPERSEDES:
                continue
            if state == "held":
                return (
                    f"question {pq.id} has an answer that `ingest-answers` holds. To go on "
                    f'without it, change "held" to "waived" in its block in '
                    f"wiki/{self.pending.name} and run this again"
                )
            return (
                f"question {pq.id} has an answer that is not applied yet; run "
                "`athenaeum ingest-answers`, then this again"
            )
        return ""

    def open_question(self) -> None:
        """Ask about the pair again, unless something says otherwise."""
        reason = "" if self.ours else _LATER_RULING
        asked = [pq for pq in self._blocks(self.pending) if not pq.answered]
        if not reason and any(pq.id == self.question for pq in asked):
            # The old answer would be applied to it.
            why = {self.question: "its answer was taken back; the pair is asked about anew"}
            withdraw_items(storage.dir_view(self.pending.parent), why)
            asked = [pq for pq in asked if pq.id != self.question]
        if not reason and not asked:
            reason = self._ask()
        if reason:
            self._keep(reason, question=self.question)
            return
        self.opened = True
        if not asked:
            self.restored.append({"question": self.question})

    def _ask(self) -> str:
        """Queue the question; returns the reason when it is not."""
        before = [*self._blocks(self.pending), *self._blocks(self.archive)]
        if (self.applied.begun or {}).get("opened") is True or any(
            self.question in match.group("ids").split(", ")
            for pq in before
            if (match := _ASKED_AGAIN_RE.search(pq.description))
        ):
            return _AGAIN
        sides = []
        for page_id in (self.applied.winner, self.page_id):
            path, reason = self.find(page_id)
            if path is None:
                return reason
            page = page_from_path(path)
            if is_tombstone(page.meta):
                return _FOLDED
            if is_pii_flagged(page.meta):
                return _PRIVATE
            sides.append(page)
        passages = self.passages
        if not passages:
            return _DAMAGED
        if not passages_located(passages, sides[0].body, sides[1].body):
            return _REDACTED
        hidden = [side for side in sides if _is_restricted(side.meta)]
        ask_contradiction(
            self.store,
            sides[0],
            sides[1],
            passages,
            taken_back=[self.question],
            hide_text=bool(hidden),
            location=self.location,
        )
        for side in hidden:
            self._keep(_HIDDEN, page=side.id, fields=[])
        return ""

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
                path, reason = self.find(page_id)
                if path is None or not set(_FLAG) <= set(self.pages.meta(path)):
                    damaged = _DAMAGED if self.damaged else ""
                    why = closed or reason or damaged or _UNRECORDED
                    self._keep(why, page=page_id, fields=list(_FLAG))
        for page_id, fields in lifted.items():
            item = {"page": page_id, "fields": [str(f["field"]) for f in fields]}
            path, reason = self.find(page_id)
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


def _is_restricted(meta: Mapping[str, Any]) -> bool:
    """Whether fewer people may read a page with *meta* than one that says nothing."""
    access = meta.get("access")
    return (
        (access is not None and str(access).strip().lower() != ACCESS_LEVELS[0])
        or bool(meta.get("audience"))
        or bool(parse_audience(dict(meta)))
        or meta.get("embedded") is False
    )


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
    _all, rows = _rows_about(store, location, path)
    stack, done = _standing(rows)
    stamped = parse_superseded_by(meta)
    # Only `enact_supersession` writes the other two fields, and it adds a row to the ledger.
    marked = any(name in meta for name in _KEYS[1:])
    if not stack:
        return _Applied(slugify(stamped), "", lost=marked) if stamped else None, None, done
    # Always the last one, also when the page has the mark of an earlier one, or none: then
    # a run was interrupted, or left something, after it had written the page.
    last = stack[-1]
    known = {s.winner for s in stack} | {str((last.replaced or {}).get("by") or "")} - {""}
    if stamped and last.begun is None and not any(_names(stamped, name) for name in known):
        return _Applied(slugify(stamped), "", lost=marked), None, done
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
    asked), ``left`` (how much is left to undo), ``superseded_by`` (who supersedes the page
    now, ``""`` for nobody), ``marked_stale`` and the lists ``restored``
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
    question = applied.question
    if not question and not applied.recorded:
        ruling = lookup_pair(store, pair, location=location)
        if ruling is not None and ruling.verdict == VERDICT_CONTRADICTION:
            question = _question_of(ruling.basis.authority_basis)
    # By its place in the ledger: a question may have been answered twice under one id.
    every, _about = _rows_about(store, location, path)
    last = applied.rows[-1] if applied.rows else None
    place = max((i for i, row in enumerate(every) if row == last), default=len(every))
    run = _Run(
        store=store,
        location=location,
        path=path,
        page_id=known_as,
        applied=applied,
        earlier=earlier,
        question=question,
    )
    run.later = any(
        row.get("action") == SUPERSESSION_APPLIED
        and make_pair_key(row["winner_id"], row["loser_id"]) in run.pairs
        for row in every[place + 1 :]
    )
    # The pair may have been ruled on under the new name of a page that was renamed.
    rulings = [
        entry
        for _month, entry in iter_live_entries(store, location=location)
        if entry.pair in run.pairs and not entry.stale
    ]
    ruling = max(enumerate(rulings), key=lambda e: (e[1].at, e[0]))[1] if rulings else None
    run.ruling = ruling
    recorded = any(row["located_passages"] for row in applied.rows)
    if why := run.why_not_yet():
        raise TakeBackNotPossible(why)
    base: dict[str, Any] = {
        "action": SUPERSESSION_REVERSED,
        "winner_id": applied.winner,
        "loser_id": known_as,
        # Only where the record of the supersession itself has none.
        "located_passages": [] if recorded else run.passages,
        "question": question,
        "uids": run.uids_now(),
        "now": page_id_for_path(path),
    }

    def record(**said: Any) -> None:
        stamped_at = (now or datetime.now().astimezone()).isoformat(timespec="seconds")
        append_supersession_record(store, {**base, **said, "at": stamped_at}, location=location)

    if run.damaged and applied.begun is None:
        # Said once, whatever else comes of it. And the mark is about to go from the page,
        # which is then all that is known: with this row, a second run can go on.
        run.kept.append({"file": f"wiki/{SUPERSESSION_LEDGER_NAME}", "reason": _DAMAGED})
        record(complete=False, opened=False, verdict="")
    run.restore_page()
    if question:
        run.open_question()
        run.restore_flags()
    said = {
        "complete": not run.left,
        "opened": run.opened or bool((applied.begun or {}).get("opened")),
        "verdict": verdict_ref(ruling)
        if ruling is not None and run.ours
        else (applied.begun or {}).get("verdict", ""),
    }
    if applied.begun is None or any(applied.begun.get(k) != v for k, v in {**base, **said}.items()):
        record(**said)
    # After the row: a pair that is compared again must find it.
    marked = 0
    if ruling is not None and not ruling.stale and run.ours:
        marked = mark_pairs_stale(
            store,
            dict.fromkeys(run.pairs, "the supersession was taken back"),
            lock=lock,
            location=location,
        )
    return {
        "ok": not run.left,
        "status": "partial" if run.left else "restored",
        "winner": applied.winner,
        "question": question,
        "left": run.left,
        "superseded_by": parse_superseded_by(run.pages.meta(path)),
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
                "superseded_by": "",
                "marked_stale": mark_pairs_stale(store, reason, lock=lock, location=location),
                "restored": [],
                "kept": [],
            }
    raise NothingToTakeBack(f"{path.name} is not superseded; nothing to restore")
