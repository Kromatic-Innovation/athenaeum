# SPDX-License-Identifier: Apache-2.0
"""Take private values out of queue files written before :mod:`athenaeum.queue_privacy`.

``athenaeum decisions scrub-pii`` runs this. Without ``apply`` it only counts. A value that
nobody cleared goes to its rule's private place and a pointer stands in for it, as in a new
question. A question keeps its id: when its header or question line changes, the id it had
is written between them (:data:`athenaeum.answers.KEPT_ID_PREFIX`).

Left as they are, and counted: what a person typed as an answer, a question whose answer
was not applied yet, and the names and paths the engine reads back from a question.
``wiki/_quarantine/`` holds whole notes that go back to ``raw/`` as they were, and
``_corrections_parked.json`` corrections a compile run tries again, which may not look up a
withheld value; neither is changed here. Git history keeps what was committed before.

Each file is written once, when all of it is ready. A run that is stopped leaves the file
as it was, and the next one uses the cards that were made.

Layering: tier 7 (orchestration).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from athenaeum import pii_attribution, queue_file, storage
from athenaeum.answers import (
    KEPT_ID_PREFIX,
    PendingQuestion,
    parse_block,
    split_question_blocks,
)
from athenaeum.fingerprint import RESOLVED_CONTRADICTIONS_RELPATH
from athenaeum.merge_privacy import withhold_in_merges
from athenaeum.models import parse_frontmatter
from athenaeum.privacy_decide import Standing
from athenaeum.privacy_rules import own_rules
from athenaeum.queue_privacy import (
    NO_PAGE,
    QueuePrivacy,
    Spans,
    flagged,
    fold_proposal,
    mapped_text,
    masked,
)
from athenaeum.sidecar_blocks import GENERIC_FENCE_OPEN_RE, scan_fence_state

__all__ = ["QUESTION_FILES", "QueueScrub", "queue_path", "scrub_queue", "withhold_in_lists"]

QUESTION_FILES = ("_pending_questions.md", "_pending_questions_archive.md")
#: Files with a JSON object on each line.
ROW_FILES = (
    "_drops.jsonl",
    "_field_constraint_violations.jsonl",
    "_type_rejected.jsonl",
    "_store_link_rejected.jsonl",
    "_answers_closed.jsonl",
)
#: Fields of a row that name the file it is about.
_ROW_NAMES = ("raw_ref", "filename")
PAIRS_FILE = "/".join(RESOLVED_CONTRADICTIONS_RELPATH)
PAIR_FIELDS = ("pair_text", "side_a_norm", "side_b_norm")
PARKED_FOLDERS = ("_type_rejected", "_field_constraint_rejected", "_store_link_rejected")
#: Copies the engine makes of the questions; made again after the questions are changed.
DERIVED_FILES = ("_decisions_queue.jsonl", "_decision_presentations.jsonl")

_TRIES = 5
#: How many questions or rows are done between two reports of progress.
_REPORT_EVERY = 200
_HEADER_RE = re.compile(r'(## \[[^\]]*\] Entity: ")(.*)(" \(from .*\)\s*)')
_FIELD_RE = re.compile(r"(\s*\*\*([^*]+)\*\*:)(.*)")
#: Fields that hold a hash, which can be all digits.
_HASH_FIELDS = re.compile(
    r"^\*\*(?:Id|Id salt|Fingerprint)\*\*: [0-9a-f]{12,40}(?:#\d+)?$", re.MULTILINE
)
_FENCE_LINE_RE = re.compile(r"\s*`{3,}\w*\s*")
#: Fields of a question that hold text. Every other one is read by the engine.
_TEXT_FIELDS = frozenset(
    {
        "Description",
        "Observation",
        "Conflicting claims",
        "Rationale",
        "Proposed resolution",
        "Raiser",
        "Narrowed scope",
        "Implemented behaviour",
        "Alternative",
        "Also affects",
    }
)


@dataclass
class QueueScrub:
    """What was found: values by file, and what is left. Counts only, never a value."""

    applied: bool = False
    values: dict[str, int] = field(default_factory=dict)
    #: Values in answers a person typed.
    in_answers: int = 0
    #: Values in questions whose answer waits to be applied.
    waiting: int = 0
    #: Values where the engine reads the text back, or in a question that cannot be rewritten.
    left: int = 0
    unreadable: list[str] = field(default_factory=list)
    #: Of these, the files of which nothing could be read.
    skipped: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.values.values())

    def add(self, name: str, count: int) -> None:
        if count:
            self.values[name] = self.values.get(name, 0) + count

    def take(self, other: QueueScrub) -> None:
        for name, count in other.values.items():
            self.add(name, count)
        self.in_answers += other.in_answers
        self.waiting += other.waiting
        self.left += other.left
        self.unreadable += other.unreadable
        self.skipped += other.skipped


def _parts(block: str, pq: PendingQuestion) -> Iterator[tuple[str, str]]:
    """*block* in pieces ``(kind, text)``; joined they are the block.

    ``text`` may be changed, ``answer`` is what somebody typed, ``kept`` is the engine's.
    """
    answers = iter(pq.answer_lines)
    awaited = next(answers, None)
    fence = 0
    for index, line in enumerate(block.splitlines(keepends=True)):
        after = scan_fence_state(line, fence, fence_open_re=GENERIC_FENCE_OPEN_RE)
        if index == 0 and (header := _HEADER_RE.fullmatch(line)):
            yield "kept", header[1]
            yield "text", header[2]
            yield "kept", header[3]
        elif awaited is not None and line.rstrip("\r\n") == awaited:
            awaited = next(answers, None)
            yield "answer", line
        elif (fence > 0) != (after > 0) and _FENCE_LINE_RE.fullmatch(line):
            yield "kept", line
        elif not fence and (named := _FIELD_RE.match(line)) and named[2] in _TEXT_FIELDS:
            yield "kept", named[1]
            yield "text", line[named.end(1) :]
        elif not fence and named:
            yield "kept", line
        else:
            yield "text", line
        fence = after


def _joined(parts: Iterator[tuple[str, str]]) -> list[tuple[str, str]]:
    """*parts* with neighbours of one kind made one, so a value over two lines is seen."""
    out: list[tuple[str, str]] = []
    for kind, text in parts:
        if out and out[-1][0] == kind:
            out[-1] = (kind, out[-1][1] + text)
        else:
            out.append((kind, text))
    return out


def queue_path(name: str) -> str:
    """The path in the knowledge folder of a file :class:`QueueScrub` names."""
    return name if name.startswith("raw/") else f"wiki/{name}"


Change = Callable[[str, QueueScrub], str]


class _Scrubber:
    def __init__(
        self,
        store: storage.StorageFacade,
        config: dict[str, Any] | None,
        location: str | None,
        *,
        apply: bool,
        progress: Callable[[str], None],
    ) -> None:
        self.store = store
        self.config = config if config is not None else storage.own_config(store)
        self.location = location
        self.wiki = storage.side_view(store, "wiki", location=location)
        self.step = QueuePrivacy(store, self.config, location=location, list_later=True)
        context = pii_attribution.value_context(
            store, self.config, location=location, make_key=False
        )
        self.standing = None if context is None else Standing(context)
        self.apply = apply
        self.progress = progress

    def count(
        self, text: str, page: str = "", parts: Callable[[str], Spans] | None = None
    ) -> int:
        """The values in *text* nobody cleared, without those in *parts*."""
        if not flagged(text, self.config):
            return 0
        found = at = 0
        for start, end in [*(parts or fold_proposal)(text), (len(text), len(text))]:
            found += masked(
                text[at:start], page=page or NO_PAGE, standing=self.standing, config=self.config
            )[1]
            at = end
        return found

    def settled(self, node: Any) -> tuple[Any, int]:
        """*node*, read from JSON, as it may be stored, and the values in it."""
        found = 0

        def change(text: str) -> str:
            nonlocal found
            values = self.count(text)
            found += values
            return self.step.text(text, parts=fold_proposal) if self.apply and values else text

        return mapped_text(node, change), found

    def rewrite(self, name: str, change: Change) -> QueueScrub:
        """Put ``change(text)`` in place of file *name*, only of the version it was made from.

        A name that starts with ``raw/`` is a file of ``raw/``, any other one of the wiki.
        No undo copy keeps the text from before (:func:`athenaeum.storage.redact_file`).
        """
        view, short = self.wiki, name
        if name.startswith("raw/"):
            view, short = storage.side_view(self.store, "raw"), name.removeprefix("raw/")
        for attempt in range(_TRIES):
            found = QueueScrub()
            try:
                with queue_file.reading(short):
                    meta = view.files.meta(short)
                    data = None if meta is None else view.files.read(short)
            except queue_file.QueueUnreadable:
                found.unreadable.append(name)
                found.skipped.append(name)
                return found
            if meta is None or data is None:
                return found
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                found.unreadable.append(name)
                found.skipped.append(name)
                return found
            new = change(text, found)
            if not self.apply or new == text:
                return found
            self.step.flush()
            try:
                storage.redact_file(view.root / short, new.encode("utf-8"), expect=meta.version)
            except storage.ConflictError:
                if attempt == _TRIES - 1:
                    raise
                continue
            return found
        raise AssertionError("unreachable")  # pragma: no cover

    def questions(self, name: str) -> Change:
        def change(text: str, found: QueueScrub) -> str:
            blocks = split_question_blocks(text)
            out: list[str] = []
            outside: list[str] = []
            at = 0
            for index, block in enumerate(blocks, start=1):
                if index % _REPORT_EVERY == 0:
                    self.progress(f"{queue_path(name)}: {index} of {len(blocks)} questions")
                start = text.find(block, at)
                if start < 0:  # not as it stands in the file: such as other line ends
                    if values := self.count(block):
                        found.left += values
                        found.unreadable.append(f"{name} (question {index})")
                    continue
                outside.append(text[at:start])
                out += [text[at:start], self._question(block, index, name, found)]
                at = start + len(block)
            outside.append(text[at:])
            found.left += self.count("".join(outside))
            return "".join([*out, text[at:]])

        return change

    def _question(self, block: str, index: int, name: str, found: QueueScrub) -> str:
        """*block* as it may stand in file *name*; what is in it is added to *found*."""
        if not flagged(block, self.config):
            return block
        pq = parse_block(block, block_index=index, quiet=True)
        if pq is None:
            found.left += self.count(block)
            found.unreadable.append(f"{name} (question {index})")
            return block
        page, page_type = self.step.page_of(pq.compiled_page)
        engine = self.step.engine_parts(pq.conflict_type, pq.decision_kind)
        parts = _joined(_parts(block, pq))
        values = 0
        for kind, text in parts:
            seen = self.count(_HASH_FIELDS.sub("", text) if kind == "kept" else text, page)
            if kind == "answer":
                found.in_answers += seen
            elif kind == "kept":
                found.left += seen
            elif seen:
                may_change = self.count(text, page, engine)
                values += may_change
                found.left += seen - may_change
        if pq.answered and name == QUESTION_FILES[0]:
            found.waiting += values
            return block
        if self.apply and values:
            new = self._same_id(
                "".join(
                    self._withheld(text, page, page_type, engine) if kind == "text" else text
                    for kind, text in parts
                ),
                pq,
                index,
            )
            if new is None:
                found.left += values
                found.unreadable.append(f"{name} (question {pq.id})")
                return block
            block = new
        found.add(name, values)
        return block

    def _withheld(
        self, text: str, page: str, page_type: str | None, parts: Callable[[str], Spans]
    ) -> str:
        new = self.step.text(text, page=page, page_type=page_type, parts=parts)
        if new == text or "\n" not in text:
            return new
        # A line with nothing left on it would end the field it is in.
        was_blank = any(not line.strip() for line in text.splitlines())
        lines = new.splitlines(keepends=True)
        return new if was_blank else "".join(line for line in lines if line.strip())

    @staticmethod
    def _same_id(new: str, pq: PendingQuestion, index: int) -> str | None:
        """*new* with the id of *pq* written down when it would have another; ``None`` when
        it no longer reads as the same question."""
        now = parse_block(new, block_index=index, quiet=True)
        if now is not None and now.id != pq.id:
            header, _, rest = new.partition("\n")
            new = f"{header}\n{KEPT_ID_PREFIX} {pq.id}\n{rest}"
            now = parse_block(new, block_index=index, quiet=True)
        if now is None or now.id != pq.id or now.answer_lines != pq.answer_lines:
            return None
        return new

    def rows(self, name: str) -> Change:
        def change(text: str, found: QueueScrub) -> str:
            out: list[str] = []
            for index, line in enumerate(text.splitlines(keepends=True), start=1):
                if index % (10 * _REPORT_EVERY) == 0:
                    self.progress(f"{queue_path(name)}: {index} rows")
                row, values = None, 0
                try:
                    row = json.loads(line) if line.strip() else None
                except ValueError:
                    found.left += self.count(line)  # a torn line
                names = {}
                if isinstance(row, dict):  # a row is found by these, and they name a file
                    names = {key: row.pop(key) for key in _ROW_NAMES if key in row}
                    found.left += sum(self.count(str(value)) for value in names.values())
                if row is not None:
                    row, values = self.settled(row)
                    row = {**row, **names} if isinstance(row, dict) else row
                found.add(name, values)
                out.append(json.dumps(row, sort_keys=True) + "\n" if values else line)
            return "".join(out)

        return change

    def settled_pairs(self, text: str, found: QueueScrub) -> str:
        """The settled pairs: a row loses its text when that holds a value.

        The text is in small letters, so an address is looked for as if it had capitals, and
        a pointer could not stand for it. The row still settles its pair by its fingerprint
        and members; only a reworded pair is no longer found by it.
        """
        out: list[str] = []
        for line in text.splitlines(keepends=True):
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            if isinstance(row, dict):
                held = "\n".join(str(row[key]) for key in PAIR_FIELDS if row.get(key))
                if values := max(self.count(held), self.count(held.title())):
                    found.add(PAIRS_FILE, values)
                    row.update(dict.fromkeys(PAIR_FIELDS))
                    line = json.dumps(row, ensure_ascii=False) + "\n"
            out.append(line)
        return "".join(out)

    def page(self, folder: str) -> Change:
        def change(text: str, found: QueueScrub) -> str:
            meta, body = parse_frontmatter(text)
            page = str(meta.get("uid") or "")
            values = self.count(body, page)

            def seen(part: str) -> str:
                nonlocal values
                values += self.count(part, page)
                return part

            mapped_text(meta, seen, in_page=True)
            found.add(f"{folder}/", values)
            return self.step.note(text) if self.apply and values else text

        return change

    def derived(self) -> QueueScrub:
        """What is in the copies of the questions. They are made from the files above, so
        nothing is withheld in them here."""
        found = QueueScrub()
        apply, self.apply = self.apply, False
        for name in DERIVED_FILES:
            found.take(self.rewrite(name, self.rows(name)))
        self.apply = apply
        return found


def scrub_queue(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    location: str | None = None,
    apply: bool = False,
    progress: Callable[[str], None] = lambda _line: None,
) -> QueueScrub:
    """Count the values in the queue files of *store*, and with *apply* withhold them."""
    scrubber = _Scrubber(store, config, location, apply=apply, progress=progress)
    result = QueueScrub(applied=apply)
    for name in QUESTION_FILES:
        result.take(scrubber.rewrite(name, scrubber.questions(name)))
    for name in ROW_FILES:
        result.take(scrubber.rewrite(name, scrubber.rows(name)))
    result.take(scrubber.rewrite(PAIRS_FILE, scrubber.settled_pairs))
    for folder in PARKED_FOLDERS:
        for listed in scrubber.wiki.files.list(f"{folder}/"):
            result.take(scrubber.rewrite(listed.key.name, scrubber.page(folder)))
    if apply and result.total:
        from athenaeum.decisions import list_pending_decisions

        list_pending_decisions(store, location=location, include_held=True)
    result.take(scrubber.derived())
    return result


def withhold_in_lists(
    store: storage.StorageFacade, config: dict[str, Any] | None, *, location: str | None = None
) -> dict[str, int]:
    """Withhold the values nobody cleared in the lists of questions and merges; how many, by
    file (athenaeum#4561). A run does it before its first commit.

    Only for a store with privacy rules of its own. What :func:`scrub_queue` leaves in a
    question is left here too, such as an answer a person typed.
    """
    if not own_rules(config):
        return {}
    scrubber = _Scrubber(store, config, location, apply=True, progress=lambda _line: None)
    result = QueueScrub(applied=True)
    for name in QUESTION_FILES:
        result.take(scrubber.rewrite(name, scrubber.questions(name)))
    changed = {**result.values, **withhold_in_merges(store, config, location=location)}
    if changed:
        from athenaeum.decisions import list_pending_decisions

        list_pending_decisions(store, location=location, include_held=True)
    return changed
