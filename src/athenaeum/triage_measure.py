# SPDX-License-Identifier: Apache-2.0
"""Measure how often the triage researcher agrees with the operator (athenaeum#4360).

Three things are done here, and :mod:`athenaeum.triage_agreement` counts them:

- :func:`collect_labels` finds the items that are open in a *snapshot*, an
  earlier copy of the store, and that a person has answered in the live store
  since. The operator reads the list and deletes what does not belong.
- :func:`measure` runs the researcher on those items against the snapshot, where
  the pages do not yet show what the answer was, and stores one row per item in
  the live store.
- :func:`live_comparison` compares a stored recommendation with the person's
  later answer. Those rows can only count against the researcher.

**Which answer counts.** An answer file is never deleted, applied or not, so the
queue says which one was applied: the resolved block's time and its recorded
outcome. The newest file given by then must match that outcome. Where that
leaves a doubt about who answered, or what, the item is left out and counted.

**The snapshot** is opened with an authorizer that refuses every write, and with
fixed settings, never its own. The queue listing is not used on it, because a
listing writes. Its proposals hold the live store's paths, so a page is looked
for by name in the snapshot only.

**Nothing is left out quietly.** Every answer of the store's own record that a
run did not measure gets a row that says so: waiting, or left out of the labels
file. The report counts them.

Layering: tier 7 (orchestration).
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.answer_ingest import _COORDINATE_APPLIED_PREFIXES
from athenaeum.answers import (
    WRITEBACK_STATUS_RE,
    PendingQuestion,
    answer_body,
    parse_pending_questions_text,
)
from athenaeum.clock import now_iso
from athenaeum.comparator_answers import ANSWER_SPECIFIC, ANSWER_SUPERSEDES, read_answer
from athenaeum.config import (
    resolve_decisions_max_item_context_tokens,
    resolve_decisions_max_sources_per_merge,
)
from athenaeum.decision_answers import (
    ANSWERER_HUMAN,
    DecisionAnswer,
    MalformedDecisionAnswer,
    _answer_md_files,
    _answer_order_key,
    _answers_present,
    _from_a_person,
    _given_since,
    _load_decision_answer,
    answer_file_names,
)
from athenaeum.decision_framing import (
    DISMISS_VERDICT,
    SHORT_NAME_ESCALATED_CONFLICT_TYPE,
    frame_decision,
    is_coordinate_dismissal,
    match_widen_candidate,
    read_merge_verdict,
    widen_candidates,
)
from athenaeum.decisions import (
    SubjectResolver,
    coordinate_to_decision,
    merge_to_decision,
    question_to_decision,
)
from athenaeum.merge import RunDeadlineExceeded
from athenaeum.pending_merges import (
    PendingMerge,
    parse_pending_merges_text,
    resolve_source_path,
)
from athenaeum.storage import LeaseLostError
from athenaeum.store_boundary import extra_surface_roots
from athenaeum.triage_agreement import (
    AGREE,
    DECLINED,
    DISAGREE,
    LEFT_OUT,
    NOT_MEASURABLE,
    SOURCE_LABELS,
    SOURCE_LIVE,
    UNMEASURED,
    WITHDRAWN,
    agreement_row,
    append_agreement,
    ledger_lines,
    read_evidence,
)
from athenaeum.triage_kinds import (
    KIND_COORDINATE,
    KIND_MERGE,
    KIND_QUESTION_CONTRADICTION,
    KIND_QUESTION_DIRECTION,
    KIND_QUESTION_SHORT_NAME,
    KIND_QUESTION_WIDEN,
    answer_class,
    item_kind,
)
from athenaeum.triage_merge_safety import merge_is_small_and_safe
from athenaeum.triage_recommendations import (
    RECOMMENDATIONS_FILENAME,
    PageMap,
    TriageDecline,
    TriageNotReached,
    TriageReadFailed,
    TriageRecommendation,
)
from athenaeum.triage_settled import read_settled

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Never counted as one item's failure: these end the run.
_PASS_FATAL = (storage.AccessDenied, RunDeadlineExceeded, LeaseLostError)

#: The settings a snapshot is opened with, whatever its own file says.
_SNAPSHOT_CONFIG: dict[str, Any] = {"storage": {"history": "none"}}

_QUESTIONS = ("_pending_questions.md", "_pending_questions_archive.md")
_MERGES = ("_pending_merges.md", "_pending_merges_archive.md")

#: Write-back states of an answered block whose answer was not applied.
_NOT_APPLIED = frozenset({"held", "waived", "refused", "unrecoverable"})
#: The tag triage once put on a free-text answer.
_AGENT_TAG = re.compile(r"\(decided_by:\s*agent:")
_ARCHIVED_LINE = re.compile(r"^\s*\*\*Archived\*\*:")
_NAME_TIME = re.compile(r"(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)Z")
#: What a record says in place of a name.
_NO_NAME = frozenset({"", "unattributed"})

#: The surfaces a person can answer at without a name being recorded: the
#: terminal, the question window of a chat host, and a file written by hand. Any
#: other one is a tool's, so an answer from it needs a recorded person.
_PERSONS_SURFACES = frozenset({"", "tty", "question-ui"})
_MCP_ADAPTER = "athenaeum-mcp"

# Why an item that is open in the snapshot is not listed.
SKIP_OPEN = "still_open"
SKIP_NOT_ANSWERED = "no_applied_answer"
SKIP_NOT_A_PERSON = "not_answered_by_a_person"
SKIP_TOOL_CHANNEL = "came_through_a_tool_and_names_no_person"
SKIP_UNCLEAR = "unclear_which_answer"
SKIP_CHANGED = "item_changed_since_snapshot"
SKIP_BEFORE = "answered_before_snapshot"

#: Why an agreement is withdrawn whose item was answered again.
REPLACED = "replaced_by_a_later_answer"


class SnapshotRefused(ValueError):
    """The snapshot cannot be used; the message says why."""


# -- The snapshot -------------------------------------------------------------


class _ReadOnly:
    """An authorizer that allows what the default one does, and no write."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def check(self, caller: Any, op: str, location: str) -> Any:
        if op in storage.WRITE_OPERATIONS:
            return storage.AuthzDecision.deny("a snapshot is opened read-only")
        return self._inner.check(caller, op, location)


@contextmanager
def open_snapshot(root: Path, live: StorageFacade) -> Iterator[StorageFacade]:
    """The store copy at *root*, read-only. Raises :class:`SnapshotRefused`."""
    if not storage.local.probe(root / "wiki").is_dir:
        raise SnapshotRefused(f"{root} is not a copy of a store: it has no wiki folder")
    if not all(storage.is_within_path(root / name, root) for name in ("wiki", "raw")):
        raise SnapshotRefused("the snapshot's wiki or raw folder is a link that leaves it")
    live_root = live.directory()
    if storage.is_within_path(root, live_root) or storage.is_within_path(live_root, root):
        raise SnapshotRefused("the snapshot must be a separate copy, outside the live store")
    snapshot = storage.open_facade(
        _SNAPSHOT_CONFIG,
        root,
        authorizer=_ReadOnly(storage.DefaultAuthorizer(_SNAPSHOT_CONFIG, root)),
    )
    try:
        yield snapshot
    finally:
        storage.close_facade(snapshot)


def _refuse_outside_pages(snapshot: StorageFacade) -> None:
    """Refuse a snapshot whose own settings name a page folder outside it."""
    root = snapshot.directory()
    try:
        extra = extra_surface_roots(snapshot)
    except ValueError as exc:
        raise SnapshotRefused(f"the snapshot's athenaeum.yaml cannot be used: {exc}") from None
    if not all(storage.is_within_path(place, root) for place in extra):
        raise SnapshotRefused(
            "the snapshot's athenaeum.yaml names a page folder outside the snapshot; "
            "remove it from the copy"
        )


# -- The queue of a store, without listing it ----------------------------------

_Block = PendingQuestion | PendingMerge


def _queue_text(store: StorageFacade, name: str) -> str:
    try:
        text = store.queue.read(name).decode("utf-8")
    except storage.NotFoundError:
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_resolved(block: _Block) -> bool:
    if isinstance(block, PendingQuestion):
        return block.answered
    # A proposal closed as already merged goes to the archive with no decision.
    return block.resolved or bool(block.archived_at)


def _resolved_at(block: _Block) -> str:
    if isinstance(block, PendingMerge) and not block.resolved:
        return block.archived_at
    return block.answered_at


@dataclass
class _Queue:
    """The blocks of a store's queue and archives, by id."""

    open: dict[str, list[_Block]] = field(default_factory=dict)
    resolved: dict[str, list[_Block]] = field(default_factory=dict)

    @classmethod
    def of(cls, store: StorageFacade) -> _Queue:
        found = cls()
        parsers: tuple[tuple[tuple[str, str], Callable[[str], Iterable[_Block]]], ...] = (
            (_QUESTIONS, parse_pending_questions_text),
            (_MERGES, parse_pending_merges_text),
        )
        for (pending, archive), parse in parsers:
            for name in (pending, archive):
                for block in parse(_queue_text(store, name)):
                    if _is_resolved(block):
                        found.resolved.setdefault(block.id, []).append(block)
                    elif name == pending:
                        found.open.setdefault(block.id, []).append(block)
        return found


def _bare_item(block: _Block) -> dict[str, Any]:
    """*block* as a queue item without anything read from a page."""
    if isinstance(block, PendingMerge):
        return {"type": "merge", "id": block.id, "payload": {}}
    if block.decision_kind == "coordinate":
        return coordinate_to_decision(block)
    return {
        "type": block.decision_kind,
        "id": block.id,
        "payload": {
            "entity": block.entity,
            "source": block.source,
            "question": block.question,
            "conflict_type": block.conflict_type,
            "description": block.description,
        },
    }


def _asked(block: _Block) -> tuple[Any, ...]:
    """What *block* asks, without what answering or archiving it changes."""
    if isinstance(block, PendingMerge):
        return (
            block.merge_target_name,
            block.sources,
            block.write_kind,
            block.created_at,
            # Names the draft of a scanned proposal; an archive drops the draft.
            block.rationale,
        )
    return (
        block.entity,
        block.source,
        block.question,
        block.conflict_type,
        block.description,
        block.created_at,
    )


# -- Which answer was applied ---------------------------------------------------


def _moment(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _given_at(answer: DecisionAnswer) -> str:
    """When *answer* was given: its own record, else the time in its file name."""
    if answer.resolved_at:
        return answer.resolved_at
    named = _NAME_TIME.match(answer.path.name)
    return "{}-{}-{}T{}:{}:{}Z".format(*named.groups()) if named else ""


def _by_a_person(answer: DecisionAnswer) -> bool:
    """Whether nothing on *answer* says that an agent, or something unknown, gave it."""
    return (
        _from_a_person(answer)
        and answer.acted_by.get("kind", "person") == "person"
        and answer.channel.get("surface") != "triage"
        and _AGENT_TAG.search(f"{answer.verdict}\n{answer.note}") is None
    )


def _names_a_person(answer: DecisionAnswer) -> bool:
    who = answer.answerer.get("id", "") if answer.answerer_kind == ANSWERER_HUMAN else ""
    return any(name.strip().lower() not in _NO_NAME for name in (who, answer.actor))


def _through_a_tool(answer: DecisionAnswer) -> bool:
    """Whether *answer* came through a tool and records no person."""
    channel = answer.channel
    return not _names_a_person(answer) and (
        channel.get("surface", "") not in _PERSONS_SURFACES
        or channel.get("adapter") == _MCP_ADAPTER
    )


def _channel(answer: DecisionAnswer) -> str:
    """Where *answer* was given, as recorded: ``host/surface``, or ``""``."""
    return "/".join(part for name in ("host", "surface") if (part := answer.channel.get(name, "")))


def _said(block: PendingQuestion) -> list[str]:
    lines = (line.strip() for line in answer_body(block).splitlines())
    return [line for line in lines if line and not _ARCHIVED_LINE.match(line)]


def _matches(answer: DecisionAnswer, block: _Block) -> bool:
    """Whether the outcome recorded on *block* is what *answer* leads to."""
    verdict = answer.verdict.strip()
    if isinstance(block, PendingMerge):
        decision, _ = read_merge_verdict(verdict)
        if block.resolved:
            return decision == block.decision and not block.auto_applied
        return decision == "already-merged" and block.archive_reason.startswith("already merged")
    said = _said(block)
    first = said[0] if said else ""
    if block.decision_kind == "coordinate":
        recorded, dismissed = _COORDINATE_APPLIED_PREFIXES
        return first.startswith(dismissed if is_coordinate_dismissal(verdict) else recorded)
    if block.conflict_type == SHORT_NAME_ESCALATED_CONFLICT_TYPE:
        if verdict.lower() == DISMISS_VERDICT:
            return first.startswith("dismissed (out of scope)")
        return first.split(";")[0] == f"attached to page uid={verdict}"
    return said == [line.strip() for line in verdict.splitlines() if line.strip()]


@dataclass(frozen=True)
class _Applied:
    """The answer behind a resolved block, or ``skipped``: why it does not count.

    An answer that came through a tool is given with its reason: it is not known
    to be a person's, but it may be, so it can still count against the researcher.
    """

    block: _Block | None = None
    answer: DecisionAnswer | None = None
    skipped: str = ""


class AppliedAnswers:
    """The answers of a store that are in force, one per decision."""

    def __init__(self, store: StorageFacade) -> None:
        self.queue = _Queue.of(store)
        self._files: dict[str, list[DecisionAnswer]] = {}
        for path in _answer_md_files(store) if _answers_present(store) else []:
            try:
                answer = _load_decision_answer(path)
            except MalformedDecisionAnswer:
                continue
            if answer is not None:
                self._files.setdefault(answer.decision_id, []).append(answer)
        for files in self._files.values():
            files.sort(key=lambda a: _answer_order_key(a.path, a))

    def file_names(self, decision_id: str) -> set[str]:
        return {a.path.name for a in self._files.get(decision_id, [])}

    def of(self, decision_id: str) -> _Applied:
        """The one answer that was applied to *decision_id*, if that is certain."""
        if decision_id in self.queue.open:
            return _Applied(skipped=SKIP_OPEN)
        blocks = self.queue.resolved.get(decision_id, [])
        if not blocks:
            return _Applied(skipped=SKIP_NOT_ANSWERED)
        # An id is used again when the same thing is asked again.
        block = max(blocks, key=_resolved_at)
        if isinstance(block, PendingQuestion):
            states = {m["state"].lower() for m in WRITEBACK_STATUS_RE.finditer(block.raw_block)}
            if states & _NOT_APPLIED:
                return _Applied(skipped=SKIP_NOT_ANSWERED)
            if block.answered_by_agent or block.answerer_unknown:
                return _Applied(skipped=SKIP_NOT_A_PERSON)
        applied_at = _moment(_resolved_at(block))
        wanted = "merge"
        if isinstance(block, PendingQuestion):
            wanted = "coordinate" if block.decision_kind == "coordinate" else "question"
        files = [a for a in self._files.get(decision_id, []) if a.decision_type == wanted]
        if not files:
            return _Applied(skipped=SKIP_NOT_ANSWERED)
        times = [_moment(_given_at(a)) for a in files]
        if applied_at is None or None in times:
            return _Applied(skipped=SKIP_UNCLEAR)
        # A file given later was refused: the item was settled by then. One older
        # than the item answered it when the same thing was asked before.
        raised = getattr(block, "raised_at", "") or block.created_at
        given = [
            a
            for a, at in zip(files, times, strict=True)
            if at and at <= applied_at and _given_since(a, raised)
        ]
        if not given:
            return _Applied(skipped=SKIP_NOT_ANSWERED)
        newest = given[-1]
        persons = [a for a in given if _by_a_person(a)]
        if wanted == "question" and persons and not _by_a_person(newest):
            # On a question a person's answer goes first. The block names an
            # agent it took, but blocks from before that do not.
            if any(_matches(a, block) for a in given if not _by_a_person(a)):
                return _Applied(skipped=SKIP_NOT_A_PERSON)
            newest = persons[-1]
        if not _by_a_person(newest):
            return _Applied(skipped=SKIP_NOT_A_PERSON)
        if not _matches(newest, block):
            return _Applied(skipped=SKIP_UNCLEAR)
        return _Applied(
            block=block,
            answer=newest,
            skipped=SKIP_TOOL_CHANNEL if _through_a_tool(newest) else "",
        )


# -- Labels ----------------------------------------------------------------------


@dataclass(frozen=True)
class Label:
    """One item the operator answered: a line of the labels file."""

    id: str
    kind: str
    answer: str
    answered_at: str
    names_a_person: bool
    channel: str

    def line(self) -> str:
        return json.dumps(self.__dict__, sort_keys=True, ensure_ascii=False)


@dataclass
class LabelSet:
    labels: list[Label] = field(default_factory=list)
    #: ``{reason: items}`` for what is open in the snapshot and not listed.
    skipped: dict[str, int] = field(default_factory=dict)

    def text(self) -> str:
        return "".join(label.line() + "\n" for label in self.labels)


def collect_labels(live: StorageFacade, snapshot: StorageFacade) -> LabelSet:
    """Every item open in *snapshot* that a person has since answered in *live*.

    Reads both stores and writes to neither.
    """
    answers, before = AppliedAnswers(live), AppliedAnswers(snapshot)
    labels: list[Label] = []
    skipped: Counter[str] = Counter()
    for decision_id, asked in sorted(before.queue.open.items()):
        kind = item_kind(_bare_item(asked[0]))
        if kind is None:
            continue  # the researcher is never asked about this type
        found = answers.of(decision_id)
        if found.skipped or found.block is None or found.answer is None:
            skipped[found.skipped] += 1
        elif len(asked) != 1 or _asked(asked[0]) != _asked(found.block):
            skipped[SKIP_CHANGED] += 1
        elif found.answer.path.name in before.file_names(decision_id) or any(
            _resolved_at(old) == _resolved_at(found.block)
            for old in before.queue.resolved.get(decision_id, [])
        ):
            skipped[SKIP_BEFORE] += 1
        else:
            labels.append(
                Label(
                    id=decision_id,
                    kind=kind,
                    answer=found.answer.verdict,
                    answered_at=_given_at(found.answer),
                    names_a_person=_names_a_person(found.answer),
                    channel=_channel(found.answer),
                )
            )
    return LabelSet(labels, dict(sorted(skipped.items())))


@dataclass
class Accepted:
    """What a labels file holds: the store's own lines, and what else was found."""

    labels: list[Label]
    #: Lines that are not the store's own record.
    refused: int
    #: Items of the store's own record that no line names.
    deleted: int


def accepted_labels(text: str, own: LabelSet) -> Accepted:
    """The lines of a labels file that are the store's own.

    A line is taken only when it says exactly what *own*, collected again from
    the store, says. A repeated line is taken once.
    """
    known = {label.id: label for label in own.labels}
    accepted: dict[str, Label] = {}
    refused = 0
    named: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            given = json.loads(line)
        except (ValueError, RecursionError):
            given = None
        decision_id = str(given.get("id")) if isinstance(given, dict) else ""
        named.add(decision_id)
        label = known.get(decision_id)
        # ``1 == True`` in Python, so the flag is compared as JSON.
        if label is None or json.dumps(given, sort_keys=True) != json.dumps(
            label.__dict__, sort_keys=True
        ):
            refused += 1
        else:
            accepted[label.id] = label
    return Accepted(list(accepted.values()), refused, len(known.keys() - named))


# -- Do two answers agree -----------------------------------------------------------


def _spoken(value: Any) -> str:
    """*value* for comparing: case and spacing do not count."""
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return " ".join(text.split()).casefold()


def _coordinates(value: str) -> dict[tuple[str, str], dict[str, str]] | None:
    """``{(pair, dimension): {page id: value}}``, or ``None`` when it repeats one."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for entry in json.loads(value)["answers"]:
        for dimension, values in entry["dimensions"].items():
            key = (entry["pair"], dimension)
            if key in found:
                return None
            found[key] = {page: _spoken(v) for page, v in values.items()}
    return found


def _same_coordinates(one: str, other: str) -> bool:
    if is_coordinate_dismissal(one) or is_coordinate_dismissal(other):
        return is_coordinate_dismissal(one) and is_coordinate_dismissal(other)
    a, b = _coordinates(one), _coordinates(other)
    if a is None or b is None or a.keys() != b.keys():
        return False
    for key, values in a.items():
        others = b[key]
        if values.keys() != others.keys():
            return False
        if (len(set(values.values())) == 1) != (len(set(others.values())) == 1):
            return False
        if key[1] != "subject" and values != others:
            return False
    return True


def _choice(item: Mapping[str, Any], kind: str, value: str) -> Any:
    """What *value* picks where its class leaves that open.

    ``A supersedes B`` and ``B supersedes A`` are one class, and so are any two
    values, or any two pages, that a question offers.
    """
    payload = item.get("payload") or {}
    description = str(payload.get("description") or "")
    if kind == KIND_MERGE:
        return read_merge_verdict(value)
    if kind in (KIND_QUESTION_CONTRADICTION, KIND_QUESTION_DIRECTION):
        reading = read_answer(str(payload.get("source") or ""), description, value)
        chosen = reading.verdict in (ANSWER_SUPERSEDES, ANSWER_SPECIFIC)
        return reading.side if chosen else None
    if kind == KIND_QUESTION_WIDEN:
        return match_widen_candidate(value, widen_candidates(description) or [])
    if kind == KIND_QUESTION_SHORT_NAME:
        return _spoken(value)
    return None


def _class_of(item: Mapping[str, Any], value: str, config: dict[str, Any] | None) -> str | None:
    """The class of *value* as an answer that *item* has accepted.

    :func:`~athenaeum.triage_kinds.answer_class` cannot tell a page uid without
    a digit from free text. Here the value is one the applier took, or one that
    was checked against the item's pages, so it is a page.
    """
    if item_kind(item) == KIND_QUESTION_SHORT_NAME and value.strip():
        return "dismiss" if value.strip().lower() == DISMISS_VERDICT else "same"
    return answer_class(item, value, config=config)


def compare_answers(
    item: Mapping[str, Any], recommended: str, answered: str, config: dict[str, Any] | None
) -> str:
    """:data:`AGREE`, :data:`DISAGREE` or :data:`NOT_MEASURABLE` for two answers to *item*."""
    kind = item_kind(item)
    classes = [_class_of(item, value, config) for value in (recommended, answered)]
    if kind is None or None in classes:
        return NOT_MEASURABLE
    if kind == KIND_COORDINATE:
        return AGREE if _same_coordinates(recommended, answered) else DISAGREE
    same = classes[0] == classes[1] and (
        _choice(item, kind, recommended) == _choice(item, kind, answered)
    )
    return AGREE if same else DISAGREE


# -- Stored recommendations ------------------------------------------------------------


class _Recommendations:
    """The recommendations a store has held, whoever made them.

    ``results`` are all rows, with the declines.
    """

    def __init__(self, *stores: StorageFacade) -> None:
        self.results: dict[str, list[dict[str, Any]]] = {}
        self.rows: dict[str, list[dict[str, Any]]] = {}
        self._damaged: list[str] = []
        for store in stores:
            for line in ledger_lines(store, RECOMMENDATIONS_FILENAME):
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    row = None
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    self._damaged.append(line)
                    continue
                self.results.setdefault(row["id"], []).append(row)
                if "decline_reason" not in row:
                    self.rows.setdefault(row["id"], []).append(row)

    def seen_by(self, decision_id: str, answered_at: str) -> bool:
        """Whether one was held for *decision_id* by *answered_at*, or may have been."""
        answered = _moment(answered_at)
        times = [_moment(row.get("at")) for row in self.rows.get(decision_id, [])]
        return any(at is None or answered is None or at <= answered for at in times) or any(
            decision_id in line for line in self._damaged
        )


def live_comparison(
    live: StorageFacade, *, config: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """The rows the live store's own answers add to its agreement ledger.

    One for each recommendation a person answered after it was stored, always
    marked as seen. An answer applies only to the item as it then was, so it is
    compared with what each researcher version last said by then, and not when
    the ledger shows that the item had changed since. A change no pass has seen
    is not in the ledger. The answer is compared all the same, since such a row
    can only count against the researcher.

    And one that withdraws an earlier agreement when the answer that was
    measured is no longer one that ``labels`` would list, for whatever reason. A
    withdrawn agreement does not come back.
    """
    recommendations = _Recommendations(live).results
    known = read_evidence(live).rows
    agreed = [r for r in known if r["outcome"] == AGREE]
    if not recommendations and not agreed:
        return []
    answers = AppliedAnswers(live)
    have = {(r["source"], r["id"], r["answered_at"], r["researcher_version"]) for r in known}
    gone = {(r["id"], r["answered_at"]) for r in known if r["outcome"] == WITHDRAWN}
    rows: list[dict[str, Any]] = []
    for decision_id, stored in recommendations.items():
        found = answers.of(decision_id)
        if found.block is None or found.answer is None:
            continue
        answered_at = _given_at(found.answer)
        answered = _moment(answered_at)
        latest: dict[str, dict[str, Any]] = {}
        state = ""
        for row in stored:  # oldest first
            at = _moment(row.get("at"))
            if at is not None and answered is not None and at <= answered:
                latest[str(row.get("researcher_version") or "")] = row
                state = str(row.get("state_digest") or "")
        item = _bare_item(found.block)
        for version, row in latest.items():
            if (SOURCE_LIVE, decision_id, answered_at, version) in have:
                continue
            if "decline_reason" in row or str(row.get("state_digest") or "") != state:
                continue
            value = str(row.get("value") or "")
            rows.append(
                agreement_row(
                    at=now_iso(),
                    source=SOURCE_LIVE,
                    decision_id=decision_id,
                    kind=item_kind(item) or "",
                    researcher_version=version,
                    answer_class=_class_of(item, value, config) or "",
                    confidence=str(row.get("confidence") or ""),
                    outcome=compare_answers(item, value, found.answer.verdict, config),
                    answered_at=answered_at,
                    seen_before_answering=True,
                    names_a_person=_names_a_person(found.answer),
                )
            )
    for old in agreed:
        key = (old["id"], old["answered_at"])
        if key in gone or not (reason := _superseded(answers, old)):
            continue
        gone.add(key)
        rows.append({**old, "at": now_iso(), "outcome": WITHDRAWN, "reason": reason})
    return rows


def _superseded(answers: AppliedAnswers, row: Mapping[str, Any]) -> str:
    """Why the answer behind *row* no longer counts, or ``""``.

    Any reason to skip the item will do, so a reason added later does too.
    """
    found = answers.of(row["id"])
    if found.skipped or found.answer is None:
        return found.skipped or SKIP_NOT_ANSWERED
    return "" if _given_at(found.answer) == row["answered_at"] else REPLACED


def save_live_comparison(live: StorageFacade, *, config: dict[str, Any] | None = None) -> int:
    """Store the rows of :func:`live_comparison`; returns how many."""
    rows = live_comparison(live, config=config)
    for row in rows:
        append_agreement(live, row)
    return len(rows)


def save_before_settled(
    live: StorageFacade, *, config: dict[str, Any] | None = None
) -> frozenset[str]:
    """:func:`save_live_comparison`, when an answer settled without a person is waiting.

    Such an answer is applied only while the bar is met (athenaeum#4361), so a person's
    answer that lowers the figure has to be on record before the answer files are walked.
    Returns the answer files to leave for another pass: those of the waiting ones when
    the comparison could not be made.
    """
    try:
        settled = read_settled(live.directory("wiki"))
    except (ValueError, KeyError, TypeError, OSError):
        return frozenset()  # the applier refuses each of them
    waiting = settled.keys() & _Queue.of(live).open.keys() if settled else set()
    try:
        if waiting:
            save_live_comparison(live, config=config)
    except _PASS_FATAL:
        raise
    except Exception as exc:  # noqa: BLE001 - every other answer is applied all the same
        log.warning("triage: settled answers wait, no comparison (%s)", type(exc).__name__)
        return frozenset(name for i in waiting for name in answer_file_names(live, i))
    return frozenset()


# -- Measuring -----------------------------------------------------------------------------


class _SnapshotItems:
    """The open items of a snapshot as the queue would show them.

    Built from the queue text, as a listing builds them, with every page looked
    for in the snapshot only.
    """

    def __init__(self, snapshot: StorageFacade, config: dict[str, Any] | None) -> None:
        self._snapshot = snapshot
        self._root = snapshot.directory()
        self._config = config
        self._open = _Queue.of(snapshot).open
        self._subjects = _SnapshotSubjects(snapshot, self._own)

    def _own(self, source: str) -> str:
        """*source* as this store names it, when it is a path of another copy."""
        named = Path(source)
        if not named.is_absolute():
            return source
        folders = named.parent.parts
        at = max((n for n, part in enumerate(folders) if part in ("wiki", "raw")), default=-1)
        if at >= 0 and folders[at] == "raw":
            return str(self._root.joinpath(*folders[at:], named.name))
        # A page this copy does not have is named all the same, and not found.
        found = resolve_source_path(named.name, store=self._snapshot)
        return str(found or self._root / "wiki" / named.name)

    def framed(self, decision_id: str) -> dict[str, Any]:
        block = self._open[decision_id][0]
        if isinstance(block, PendingMerge):
            item = merge_to_decision(
                replace(block, sources=[self._own(s) for s in block.sources]),
                max_sources=resolve_decisions_max_sources_per_merge(self._config),
                may_read=self._subjects.may_read,
                resolve=lambda s: resolve_source_path(s, store=self._snapshot),
            )
        else:
            item = question_to_decision(
                replace(block, source=self._own(block.source)), resolver=self._subjects
            )
        return frame_decision(
            item, max_context_tokens=resolve_decisions_max_item_context_tokens(self._config)
        )


class _SnapshotSubjects(SubjectResolver):
    """Names an item's pages from the snapshot, and opens no file outside it."""

    def __init__(self, snapshot: StorageFacade, own: Callable[[str], str]) -> None:
        super().__init__(None)
        self._root = snapshot.directory()
        self.wiki_root = snapshot.directory("wiki")
        self._resolve = lambda s: resolve_source_path(s, store=snapshot)
        self._own = own

    def may_read(self, source: str) -> bool:
        return storage.is_within_path(source, self._root)

    def proposal_sources(self, proposal_id: str) -> list[str]:
        return [self._own(s) for s in super().proposal_sources(proposal_id)]


@dataclass
class MeasureReport:
    """What one :func:`measure` run did."""

    listed: int = 0
    refused_lines: int = 0
    deleted_lines: int = 0
    already_measured: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)
    failed: int = 0
    not_reached: int = 0
    live_rows: int = 0
    items_read: int = 0
    cost_usd: float = 0.0
    cost_billed: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "listed": self.listed,
            "refused_lines": self.refused_lines,
            "deleted_lines": self.deleted_lines,
            "already_measured": self.already_measured,
            "agree": self.outcomes[AGREE],
            "disagree": self.outcomes[DISAGREE],
            "declined": self.outcomes[DECLINED],
            "not_measurable": self.outcomes[NOT_MEASURABLE],
            "failed": self.failed,
            "not_reached": self.not_reached,
            "live_rows": self.live_rows,
            "items_read": self.items_read,
            "cost_usd": round(self.cost_usd, 6),
            "cost_billed": self.cost_billed,
        }


def measure(
    live: StorageFacade,
    snapshot: StorageFacade,
    labels_text: str,
    *,
    build_reader: Callable[[PageMap], Any],
    researcher_version: str,
    config: dict[str, Any] | None = None,
) -> MeasureReport:
    """Run the researcher on the labelled items of *snapshot*, a row per item in *live*.

    *build_reader* makes the :class:`~athenaeum.triage_researcher.PageReader`
    over a page listing of the snapshot; it is not called when no line is left
    to measure. *researcher_version* is that reader's, and *config* the live
    store's. Each row is stored as soon as its item is read, so a run that stops
    can be repeated: an item with a result for this version and this answer is
    not read again.
    """
    _refuse_outside_pages(snapshot)
    own = collect_labels(live, snapshot)
    accepted = accepted_labels(labels_text, own)
    report = MeasureReport(
        listed=len(accepted.labels),
        refused_lines=accepted.refused,
        deleted_lines=accepted.deleted,
    )
    report.live_rows = save_live_comparison(live, config=config)
    pages = PageMap(snapshot)
    reader = build_reader(pages) if accepted.labels else None
    if reader is not None and reader.version != researcher_version:
        raise ValueError("the page reader is not the version to be measured")
    recommendations = _Recommendations(live, snapshot)

    def store_row(label: Label, **fields: Any) -> None:
        append_agreement(
            live,
            agreement_row(
                at=now_iso(),
                source=SOURCE_LABELS,
                decision_id=label.id,
                kind=label.kind,
                researcher_version=researcher_version,
                answered_at=label.answered_at,
                seen_before_answering=recommendations.seen_by(label.id, label.answered_at),
                names_a_person=label.names_a_person,
                **fields,
            ),
        )

    standing = {
        (row["id"], row["answered_at"]): row["outcome"]
        for row in read_evidence(live).rows
        if row["source"] == SOURCE_LABELS and row["researcher_version"] == researcher_version
    }
    # Said first, so that a run that is cut short does not look complete.
    kept = {label.id for label in accepted.labels}
    for label in own.labels:
        state = UNMEASURED if label.id in kept else LEFT_OUT
        before = standing.get((label.id, label.answered_at))
        if before in (None, UNMEASURED, LEFT_OUT) and before != state:
            store_row(label, outcome=state)
    if reader is None:
        return report
    items = _SnapshotItems(snapshot, config)
    measured = {key for key, outcome in standing.items() if outcome not in (UNMEASURED, LEFT_OUT)}
    try:
        for label in accepted.labels:
            if (label.id, label.answered_at) in measured:
                report.already_measured += 1
                continue
            row = _measured_row(label, items, reader, snapshot, pages, config, report)
            if row is None:
                continue
            store_row(label, **row)
            report.outcomes[row["outcome"]] += 1
    finally:
        reader.finish()
        report.items_read = reader.items_read
        report.cost_usd = reader.cost_usd
        report.cost_billed = reader.cost_billed
    return report


def _small_and_safe(
    item: Mapping[str, Any], snapshot: StorageFacade, pages: PageMap
) -> bool | None:
    """:func:`merge_is_small_and_safe`, or ``None`` when it could not be judged.

    The answer is paid for by then. Losing it here, and asking again, could turn
    a disagreement into an agreement.
    """
    try:
        return merge_is_small_and_safe(item, snapshot, pages=pages)
    except Exception as exc:  # noqa: BLE001 - whatever it is, the outcome is kept
        log.warning("triage measure: cannot judge %s (%s)", item.get("id"), type(exc).__name__)
        return None


def _measured_row(
    label: Label,
    items: _SnapshotItems,
    reader: Any,
    snapshot: StorageFacade,
    pages: PageMap,
    config: dict[str, Any] | None,
    report: MeasureReport,
) -> dict[str, Any] | None:
    """What one item's row says of the researcher; ``None`` when there is no result."""
    try:
        item = items.framed(label.id)
        if _class_of(item, label.answer, config) is None:
            return {"outcome": NOT_MEASURABLE}  # nothing to compare with, so not paid for
        result = reader(item, snapshot, config=config)
        if isinstance(result, TriageDecline):
            return {"outcome": DECLINED}
        if not isinstance(result, TriageRecommendation):
            # Settled from the pages' own values without the model.
            return {"outcome": NOT_MEASURABLE}
        return {
            "outcome": compare_answers(item, result.value, label.answer, config),
            "answer_class": _class_of(item, result.value, config) or "",
            "confidence": result.confidence,
            "small_and_safe": (
                _small_and_safe(item, snapshot, pages) if label.kind == KIND_MERGE else None
            ),
        }
    except _PASS_FATAL:
        raise
    except TriageNotReached:
        report.not_reached += 1
    except TriageReadFailed as failed:
        log.warning("triage measure: no result for %s (%s)", label.id, failed.reason)
        report.failed += 1
    except Exception as exc:  # noqa: BLE001 - one bad item must not stop the run
        log.warning("triage measure: failed on %s (%s)", label.id, type(exc).__name__)
        report.failed += 1
    return None


__all__ = [
    "Accepted",
    "AppliedAnswers",
    "Label",
    "LabelSet",
    "MeasureReport",
    "SnapshotRefused",
    "accepted_labels",
    "collect_labels",
    "compare_answers",
    "live_comparison",
    "measure",
    "open_snapshot",
    "save_before_settled",
    "save_live_comparison",
]
