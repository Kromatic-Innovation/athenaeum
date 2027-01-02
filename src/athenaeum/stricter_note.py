# SPDX-License-Identifier: Apache-2.0
"""Keep a note with a stricter label off a looser page (athenaeum#4490).

Both compile transports ask a :class:`NoteGuard`, built once for each note, before a
note's text goes to the merge model or onto a page. When the page may not take the note,
the whole note goes to a card in the location ``privacy.labels.private_part`` names, and
one line with the pointer to the card is added to the page. Nothing else on the page
changes. A card has one note, whatever the number of pages that point to it. Its id is
random; while the note waits in ``raw/``, a record in the cache, found by the path of the
note's file, says which card it has, so that a second run, or a note that was added to,
writes the same card and adds no second line.

A note that says it is of a type whose whole pages a setting keeps in a private location
(athenaeum#3174) is stricter than every page of the wiki, whatever the labels say. Its card is
in that location. Only the page of its own type is made of it: what it says of other pages
stays on the card, each such page that exists gets the pointer, and for one that would have
been new the owner is asked.

Without ``privacy.labels`` and without such a type there is no guard and nothing here runs.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import secrets
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from athenaeum import queue_file
from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.models import (
    EntityAction,
    EscalationItem,
    RawFile,
    WikiEntity,
    match_frontmatter,
    opens_frontmatter,
    parse_frontmatter,
    render_frontmatter,
    text_start,
)
from athenaeum.note_names import new_id
from athenaeum.page_labels import (
    NOTE_FILE_HEADING,
    QUESTION_PREFIX,
    QUESTIONS_HEADING,
    STRICTER_NOTE,
    WITHHELD,
    LabelRead,
    Labels,
    labels_of,
    may_join,
    split_note_card,
)
from athenaeum.privacy_rules import active_rules, default_rule, detect
from athenaeum.relevance_policy import gate_raw_content
from athenaeum.storage import (
    ConflictError,
    PageChanged,
    StorageFacade,
    clear_page_ref,
    dir_view,
    discarded_page_types,
    keep_note_card,
    load_config,
    local,
    note_card_text,
    note_pointer,
    placeholder_spans,
    pointer_view,
    read_file,
    read_locations,
    refuse_read_only_write,
    types_off_the_index,
)
from athenaeum.store_links import admit_page_write
from athenaeum.strict_notes import declared_location, own_page
from athenaeum.stuck_ledger import is_machine_failure

__all__ = [
    "WITHHELD",
    "NoteGuard",
    "LabelRefusedError",
    "NotPlacedError",
    "asked_openly",
    "card_kept",
    "note_done",
    "large_note_label",
    "must_stay_in_raw",
    "label_as",
    "ledger_text",
    "guard_for",
    "keep_off_pages",
    "kept_apart",
    "keep_pointers",
    "label_rule",
    "labels_differ",
    "note_fits_unlabelled",
    "refuses_rewrite",
    "rests_on_a_guard",
    "takes_unlabelled",
    "QUESTION_PREFIX",
    "note_names",
    "ledger_ref",
    "question_card",
]

log = logging.getLogger(__name__)

_ID_TRIES = 64
#: A disk that is full or read-only says nothing about a page: the note waits it out.
_FULL_DISK = (errno.ENOSPC, errno.EDQUOT, errno.EROFS)


class LabelRefusedError(RuntimeError):
    """A write was refused by the labels; the question it came from stays open."""


class NotPlacedError(RuntimeError):
    """A note could not be kept privately. The note stays in ``raw/``. No text of it here."""


def _pointers(text: str) -> list[str]:
    return [text[a:b] for a, b, name in placeholder_spans(text) if name == STRICTER_NOTE]


def keep_pointers(current: str | None, new: str) -> str:
    """*new*, with every pointer to a kept-off note that *current* has and *new* lost.

    A merge rewrites a page, and the model may drop a line it has no use for.
    """
    lost = [p for p in dict.fromkeys(_pointers(current or "")) if p not in new]
    if not lost:
        return new
    return new.rstrip("\n") + "\n\n" + "\n\n".join(lost) + "\n"


def keep_label_and_pointers(page: Path, new: str, labels: Labels | None) -> str:
    """*new*, a page compiled afresh over *page*, with the label and the pointers *page*
    has."""
    text = _page(page)[1]
    if text is None:
        return new
    if labels is None:
        return keep_pointers(text, new)
    old, _body = parse_frontmatter(text)
    nested = old.get("metadata")
    inner = nested.get(labels.key) if isinstance(nested, dict) else None
    if labels.key in old or inner is not None:
        meta, body = parse_frontmatter(new)
        if labels.key in old:
            meta = {**meta, labels.key: old[labels.key]}
        if inner is not None:
            under = meta.get("metadata")
            under = under if isinstance(under, dict) else {}
            meta = {**meta, "metadata": {**under, labels.key: inner}}
        new = render_frontmatter(meta) + "\n" + body
    return keep_pointers(text, new)


class NoteGuard:
    """What one note may join, and where the rest of it goes."""

    def __init__(
        self,
        labels: Labels | None,
        *,
        ref: str,
        text: str,
        found: LabelRead,
        store: StorageFacade,
        config: dict[str, Any],
        root: Path,
        location: str | None = None,
        path: Path | None = None,
        kept_type_in: str | None = None,
    ) -> None:
        self.labels = labels
        #: The private location for whole pages of the type the note gives itself.
        self.kept_type_in = kept_type_in
        self._card_store = kept_type_in or ("" if labels is None else labels.store)
        self._path = path
        #: The label each page had when this note was found to be allowed on it.
        self._seen: dict[Path, LabelRead] = {}
        self.ref = ref
        self._text = text
        #: What was read on the note; a label that cannot be told is the strictest.
        self.found = found
        self._store = store
        self.config = config
        self._location = location
        self._root = root
        #: Whether the note is stricter than text with no label, such as a question's.
        self.restricted = kept_type_in is not None or (
            labels is not None and labels.restricts(found)
        )
        #: Whether something of the note was left on its card that nobody was told of yet.
        self._untold = False
        self._questions: dict[str, None] = {}
        self._said: set[str] = set()
        self._id: str | None = None
        #: What the card was last written with.
        self._written: str | None = None
        #: Set when the card could not be written, so that the run backs off the note.
        self.unplaced = False
        #: Why a page did not take the pointer, when the private location is not at
        #: fault: ``"refused"`` or ``"file"`` (tried a limited number of times), or
        #: ``"full"`` (a full or read-only disk, waited for). ``"queue"``: the queue
        #: cannot be read, so the question about the note has to wait.
        self.page_problem: str | None = None
        self._named = False

    def accepts(self, page_text: str) -> bool:
        """Whether the note may join the page of the wiki *page_text*."""
        if self.kept_type_in is not None:
            return False
        labels = self.labels
        return labels is None or may_join(self.found.label, labels.of(page_text), labels.order)

    def saw(self, page: Path, text: str) -> None:
        """The label of *page* as it was when the merge model was asked about it."""
        self._seen[page] = self._label(text)

    def _label(self, text: str) -> LabelRead:
        return LabelRead(None) if self.labels is None else self.labels.read(text)

    def note_changed(self) -> bool:
        """Whether the note now has another label than the one it was read with, or is gone."""
        if self._path is None:
            return False
        data = read_file(self._path)
        if data is None:
            return True
        text = data.decode("utf-8", "replace")
        kept_in = _type_kept_in(text, self.config, self.ref)
        return self._label(text) != self.found or kept_in != self.kept_type_in

    def may_write(self, page: Path, new: str) -> bool:
        """Whether *new*, made from this note, may still be written over the page at *page*.

        Asked right before the write. The page's label may have changed since the model
        was asked, or the note's: then nothing is written, so that no label is put back.
        """
        if self.note_changed():
            return False
        data = read_file(page)
        if data is None:
            return True
        current = data.decode("utf-8", "replace")
        before = self._seen.get(page) or self._label(new)
        return self.accepts(current) and self._label(current) == before

    def _note(self) -> str:
        return self._text.strip()

    def _record_name(self) -> str:
        full = self.ref if self._path is None else str(local.probe(self._path).resolved)
        return hashlib.sha256(full.encode("utf-8")).hexdigest()[:32] + ".json"

    def _records(self) -> local.Area:
        return local.area("note_cards", cache_dir=resolve_cache_dir(None))

    def _card_value(self, record_id: str) -> str | None:
        return note_card_text(
            self._store, self.config, location=self._card_store, record_id=record_id
        )

    def _recorded(self) -> dict[str, Any] | None:
        """The record of the card this waiting note has, when that card is its own: the
        note still begins with the text the card was made from, and the card holds it.
        Another note at the same path gets no record, and so another card."""
        try:
            record = json.loads(self._records().read(self._record_name()))
            length, digest = int(record["length"]), record["sha"]
            head = self._note()[:length]
            if len(head) != length or _digest(head) != digest:
                return None
            value = self._card_value(record["id"])
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError):
            return None
        return record if value is not None and value.strip().startswith(head) else None

    def _card_id(self) -> str:
        """The id of this note's card: a random one, so that it says nothing about the
        text. A note still waiting in ``raw/``, unchanged or added to, keeps its card."""
        if self._id is None:
            record = self._recorded()
            if record is not None:
                earlier = dict.fromkeys(record.get("questions", []))
                self._questions = {**earlier, **self._questions}
                self._id = str(record["id"])
                self._named = self._named or bool(record.get("named"))
                self._untold = self._untold or bool(record.get("untold"))
                return self._id
            rules = [default_rule(), *active_rules(self.config)]
            for _attempt in range(_ID_TRIES):
                record_id = secrets.token_hex(16)
                if self._card_value(record_id) is not None:
                    continue  # never the card of another note
                text = note_pointer(record_id)
                start = text.index(record_id)
                end = start + len(record_id)
                spans = (hit.span for hit in detect(rules, text))
                if not any(s and s[0] < end and start < s[1] for s in spans):
                    self._id = record_id
                    break
            if self._id is None:
                raise NotPlacedError(f"{self.ref}: no free card id")
        return self._id

    def _record(self, record_id: str) -> None:
        note = self._note()
        row = {
            "id": record_id,
            "sha": _digest(note),
            "length": len(note),
            "questions": list(self._questions),
            "named": self._named,
            "untold": self._untold,
        }
        self._records().put(self._record_name(), json.dumps(row).encode("utf-8"))

    def card_kept(self) -> bool:
        """Whether the card of this note, if it has one, reads back with the note's text.
        Asked before the raw file is removed; ``False`` keeps it."""
        try:
            record_id = self._id
            if record_id is None:
                record = self._recorded()
                if record is None:
                    return True  # no card was made of this note
                record_id = str(record["id"])
            value = self._card_value(record_id)
            expected = self._written
            if expected is None:
                return value is not None and value.strip().startswith(self._note())
            return value is not None and value.strip() == expected.strip()
        except (OSError, ValueError, RuntimeError, StorageConfigError, local.LocalRefusal):
            return False

    def done(self) -> None:
        """Forget which card the note has; called once its raw file is gone."""
        with contextlib.suppress(OSError, local.LocalRefusal):
            self._records().delete(self._record_name())

    def _card_text(self) -> str:
        text = self._text
        if self._questions:
            listed = "\n".join(self._questions)
            text = f"{text.rstrip()}\n\n## {QUESTIONS_HEADING}\n\n{listed}\n"
        if self._questions or self._named:
            text = f"{text.rstrip()}\n\n## {NOTE_FILE_HEADING}\n\n{self.ref}\n"
        return text

    def public_id(self) -> str:
        """The id of this note in the records of the wiki; it writes no card."""
        return new_id(self._store, self.ref)

    def public_name(self) -> str:
        """What a file that is kept or committed calls this note: its own ref, or, for a
        note with a stricter label, the name of its card, which holds the ref.

        Raises:
            NotPlacedError: the note could not be kept privately.
        """
        if not self.restricted:
            return self.ref
        self._named = True
        self.place()
        return f"{QUESTION_PREFIX}{self._card_id()}"

    def move_to(self, location: str) -> None:
        """Keep the card through the surface *location* of the store."""
        self._location = location

    def place(self, page: str = "") -> str:
        """Put the note on its card; the pointer to it. *page* is the ref of a page.

        Raises:
            NotPlacedError: the private location cannot take the card.
        """
        try:
            if self._card_store not in read_locations(STRICTER_NOTE, self.config):
                raise NotPlacedError(
                    f"{self.ref}: {self._card_store!r}, where the note is to be kept, is not a "
                    "private location"
                )
            record_id = self._card_id()
            written = self._card_text()
            pointer = keep_note_card(
                self._store,
                self.config,
                location=self._card_store,
                record_id=record_id,
                text=written,
                page=page,
            )
            self._written = written
            self._record(record_id)
            return pointer
        except (
            OSError,
            ValueError,
            RuntimeError,
            ConflictError,
            StorageConfigError,
            local.LocalRefusal,
        ) as exc:
            self.unplaced = True
            if isinstance(exc, NotPlacedError):
                raise
            # The type only: a message can have text of the note in it.
            raise NotPlacedError(
                f"{self.ref}: the note could not be kept privately ({type(exc).__name__})"
            ) from None

    def keep_off(self, path: Path, *, index: Any = None) -> None:
        """Keep the note off the page at *path*: card first, then the pointer on the page.

        Raises:
            NotPlacedError: the card or the pointer could not be written.
        """
        view = dir_view(path.parent)
        try:
            found = view.pages.meta(path.name)
            data = view.pages.read(path.name)
            if found is None or data is None:
                raise FileNotFoundError(path.name)
            text = data.decode("utf-8")
            meta, _ = parse_frontmatter(text)
            uid = meta.get("uid") if isinstance(meta, dict) else None
            pointer = self.place(clear_page_ref(uid, path.stem))
            if pointer in text:
                return
            new = text.rstrip("\n") + "\n\n" + pointer + "\n"
            refused = refuse_read_only_write(
                path, self._root, self.config, op="stricter note"
            )
            if (
                refused is not None
                or self._store.would_hold(path, new.encode("utf-8"))
                or not admit_page_write(
                    self._store,
                    path,
                    new,
                    index=index,
                    config=self.config,
                    source="stricter-note",
                    location=self._location,
                )
            ):
                self.unplaced, self.page_problem = True, "refused"
                raise NotPlacedError(f"{self.ref}: the page {path.name} refused the pointer")
            view.pages.put(path.name, new.encode("utf-8"), expect=found.version)
        except (OSError, ValueError, ConflictError, StorageConfigError) as exc:
            # ``place`` raises its own error, so what is caught here is about the page.
            # A page that is gone is decided again by the next run.
            if isinstance(exc, (OSError, UnicodeDecodeError)) and not isinstance(
                exc, FileNotFoundError
            ):
                full = isinstance(exc, OSError) and exc.errno in _FULL_DISK
                self.unplaced, self.page_problem = True, "full" if full else "file"
            raise NotPlacedError(
                f"{self.ref}: the pointer could not be written ({type(exc).__name__})"
            ) from None
        log.info(
            "  Kept off %s: the note is stricter than the page (%s)",
            path.name,
            self.ref,
        )

    def leave_out(self, actions: Sequence[EntityAction]) -> None:
        """Make no page of *actions*, the new pages of a note that is kept private for its
        type: the note is on its card, which says so, and the owner is asked.

        Raises:
            NotPlacedError: the card could not be written.
        """
        for action in actions:
            self._questions[
                f"- page: {action.name}; kind: not-made; no page was made of what the note says "
                "of this, because its type is kept in a private place. Write a note of its own "
                "about it if it may be public"
            ] = None
        self._untold = self._named = True
        self.place()

    def _owes_a_question(self) -> bool:
        """Whether the card has something the owner was not told, from this run or, for a
        note that waited in ``raw/``, from an earlier one."""
        if self._untold or self._id is not None:
            return self._untold
        return bool((self._recorded() or {}).get("untold"))

    def redact(self, escalations: Sequence[EscalationItem]) -> list[EscalationItem]:
        """The questions that may be raised for this note: none of them with its text.

        A question is kept where text with no label is. For a note stricter than that, the
        card gets each question's page, kind and claims, and one question that points to
        the card is raised instead. Called before any page is written, so that a note
        whose card cannot be written has changed nothing.

        Raises:
            NotPlacedError: the card could not be written, or the queue cannot take the
                question that points to it.
        """
        items = list(escalations)
        if self.restricted and (items or self._owes_a_question()):
            try:
                queue_file.require_to_ask()
            except queue_file.QueueUnreadable as exc:
                self.unplaced, self.page_problem = True, "queue"
                raise NotPlacedError(f"{self.ref}: {exc}") from None
        fresh = [e for e in items if e.description not in self._said]
        if self.kept_type_in is not None and self._id is None and self._recorded():
            self._card_id()  # what an earlier run left on the card of this note
        if not self.restricted or not (fresh or self._untold):
            return items
        for item in fresh:
            said = " ".join([item.description, *(item.conflicting_claims or [])]).split()
            self._questions[
                f"- page: {item.entity_name}; kind: {item.conflict_type}; {' '.join(said)}"
            ] = None
        self._named, self._untold = True, False
        pointer = self.place()
        # The queue is a file beside the wiki, so it gets no name of the note: only its card
        # says which note it is.
        name = f"{QUESTION_PREFIX}{self._card_id()}"
        why = "with a stricter label" if self.kept_type_in is None else "of a private type"
        description = (
            f"A note {why} raised {len(self._questions)} question(s). "
            "The page, kind and claims of each are on its card. List the decisions with "
            "include_sensitive to read them. An answer here writes nothing to a page; read the "
            f"card. {pointer}"
        )
        self._said.add(description)
        return [
            EscalationItem(
                raw_ref=name,
                entity_name=name,
                # Not the first question's kind: an answer to some kinds puts the
                # question's own text back into intake.
                conflict_type="ambiguous",
                description=description,
            )
        ]

    def label_new_entity(self, entity: WikiEntity) -> None:
        """Give *entity*, a new page made from this note, a label no looser than the note's
        before a privacy rule is asked where the page goes."""
        if self.labels is None:
            return
        before = entity.render()
        after = self.labels.no_looser(before, self.found)
        if after == before:
            return
        value = str(parse_frontmatter(after)[0][self.labels.key])
        if self.labels.key == "access":
            entity.access = value
        else:
            entity.page_label = (self.labels.key, value)

    def label_new_page(self, rendered: str) -> str:
        """*rendered*, a new page made from this note, no looser than the note."""
        return rendered if self.labels is None else self.labels.no_looser(rendered, self.found)


def _type_kept_in(text: str, config: dict[str, Any] | None, ref: str) -> str | None:
    """The private location for the type the note *text* gives itself, if it takes cards."""
    kept_in = declared_location(text, config, ref)
    return kept_in if kept_in in read_locations(STRICTER_NOTE, config) else None


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def card_kept(
    raw: RawFile,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    root: Path,
) -> bool:
    """Whether the raw file of *raw* may be removed: it has no card, or its card reads
    back with the note's text. Says so in the log when not."""
    guard = guard_for(raw, store, config, root=root)
    if guard is None or guard.card_kept():
        return True
    log.warning(
        "  %s: the card of this note does not read back with its text; it stays in raw/",
        raw.ref,
    )
    return False


def note_done(raw: RawFile) -> None:
    """Called once the raw file of *raw* is removed."""
    if raw.note_guard is not None:
        raw.note_guard.done()


#: What is read of a large note to find its frontmatter.
_HEAD_BYTES = 64 * 1024
#: The largest structured note whose records are all read for their labels.
_STRUCTURED_BYTES = 64 * 1024 * 1024


def large_note_label(rule: Labels, raw: RawFile) -> LabelRead:
    """The label of a note that may be too large to take in: from its frontmatter alone,
    or, for a structured note, from its records. One that cannot be told so is unknown.

    Raises:
        OSError: the file cannot be read.
    """
    head = raw.reader.read(raw.path, _HEAD_BYTES + 1)
    text = head.decode("utf-8", "replace")
    if len(head) <= _HEAD_BYTES:
        return rule.read(text)
    start = text[text_start(text) : _HEAD_BYTES]
    if raw.path.suffix.lower() == ".jsonl" or start.startswith(("{", "[", "#!", "//")):
        if raw.reader.size(raw.path) > _STRUCTURED_BYTES:
            return LabelRead(None)
        return rule.read(raw.reader.read(raw.path).decode("utf-8", "replace"))
    if not start:
        return LabelRead(None)
    if not opens_frontmatter(start):
        return rule.read(start)
    block = match_frontmatter(start)
    if block is None:
        return LabelRead(None)
    rest = start[block.end() :]
    if opens_frontmatter(rest) and match_frontmatter(rest) is None:
        return LabelRead(None)  # a second block that does not end here
    return rule.read(start)


def must_stay_in_raw(config: dict[str, Any] | None, raw: RawFile) -> bool:
    """Whether *raw*, which may be over a bound, must not be moved out of ``raw/``: it is
    stricter than text with no label, or that cannot be told."""
    try:
        rule = labels_of(config)
        return rule is not None and rule.restricts(large_note_label(rule, raw))
    except (OSError, StorageConfigError):
        return True


def guard_for(
    raw: RawFile,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    root: Path,
    location: str | None = None,
) -> NoteGuard | None:
    """The guard of the note *raw*, or ``None`` when no label rule is configured and the note
    gives no type that is kept in a private location.

    Built when the note is read, once, and kept on *raw*: a compile changes the text in
    memory and removes the file. The label is read from the file. The card keeps the note
    as the compile screened it, without the items of a page type that is stored nowhere.
    """
    if raw.note_guard is not None:
        if location is not None:
            raw.note_guard.move_to(location)
        return raw.note_guard
    cfg = load_config(root) if config is None else config
    labels = labels_of(cfg)
    if labels is None and not types_off_the_index(cfg):
        return None
    try:
        data = read_file(raw.path)
        text = None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    kept_type_in = _type_kept_in(raw.content if text is None else text, cfg, raw.ref)
    if labels is None and kept_type_in is None:
        return None
    content = raw.content
    discarded = discarded_page_types(cfg)
    if discarded:
        content = gate_raw_content(
            None, content, jsonl=raw.path.suffix.lower() == ".jsonl", discarded=discarded
        ).kept_content
    raw.note_guard = NoteGuard(
        labels,
        ref=raw.ref,
        text=content,
        found=LabelRead(None) if text is None or labels is None else labels.read(text),
        store=store,
        config=cfg,
        root=root,
        location=location,
        path=raw.path,
        kept_type_in=kept_type_in,
    )
    return raw.note_guard


def rests_on_a_guard(config: dict[str, Any] | None, root: Path) -> bool:
    """Whether a setting can keep a note off a page, so that its card must hold it."""
    cfg = load_config(root) if config is None else config
    return labels_of(cfg) is not None or bool(types_off_the_index(cfg))


def keep_off_pages(
    guard: NoteGuard, actions: Sequence[EntityAction], index: Any, raw: RawFile
) -> tuple[list[EntityAction], list[str]]:
    """Split *actions* before any of them reaches the merge model.

    Returns the actions whose page may take the note, and the uids of the pages that got a
    pointer instead. A page that cannot be read stays with its action, which then writes
    nothing to it. Of a note that is kept private for its type, no other new page is made.

    Raises:
        NotPlacedError: the note could not be kept privately.
    """
    if guard.kept_type_in is not None:
        settings = guard.config
        other = [a for a in actions if a.kind == "create" and not own_page(raw, a, settings)]
        if other:
            guard.leave_out(other)
            actions = [action for action in actions if action not in other]
    joined: list[EntityAction] = []
    kept: dict[str, None] = {}
    for action in actions:
        uid = action.existing_uid
        path = index.page_for_update(uid) if action.kind == "update" and uid else None
        data = None if path is None else dir_view(path.parent).pages.read(path.name)
        if path is None or data is None or guard.accepts(data.decode("utf-8", "replace")):
            if path is not None and data is not None:
                guard.saw(path, data.decode("utf-8", "replace"))
            joined.append(action)
        elif uid not in kept:
            guard.keep_off(path, index=index)
            kept[str(uid)] = None
    return joined, list(kept)


def label_rule(config: dict[str, Any] | None, root: Path | None = None) -> Labels | None:
    """The label rule of *config*, or of the knowledge root *root* when a caller has none."""
    if config is None and root is not None:
        config = load_config(root)
    return labels_of(config)


def _page(path: Path) -> tuple[bool, str | None]:
    """Whether there is a file at *path*, and its text; ``None`` when it cannot be read."""
    try:
        data = read_file(path)
        if data is None:
            return False, None
        return True, data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return True, None


def takes_unlabelled(path: Path, labels: Labels | None) -> bool:
    """Whether text with no label, such as an answer or a correction, may be added to the
    page at *path*. A page that cannot be read takes none."""
    if labels is None:
        return True
    text = _page(path)[1]
    return text is not None and labels.accepts_unlabelled(text)


def refuses_rewrite(path: Path, labels: Labels | None) -> bool:
    """Whether there is a page at *path* whose label a page with no label cannot replace."""
    return labels is not None and _page(path)[0] and not takes_unlabelled(path, labels)


def labels_differ(paths: Sequence[Path], labels: Labels | None) -> bool:
    """Whether the pages at *paths* may not be merged: their labels are not all one known
    label. A path with no file is left out."""
    if labels is None:
        return False
    texts = [text for found, text in map(_page, paths) if found]
    if len(texts) < 2:
        return False
    first = texts[0]
    return first is None or any(t is None or not labels.same(first, t) for t in texts[1:])


def note_fits_unlabelled(path: Path, labels: Labels | None) -> bool:
    """Whether the note or memory at *path* may join a page with no label, such as one
    compiled from a cluster. One that cannot be read may not."""
    if labels is None:
        return True
    text = _page(path)[1]
    return text is not None and not labels.restricts(labels.read(text))


def ledger_text(guard: NoteGuard | None, text: str) -> str:
    """What a ledger may keep of *text*, from the note of *guard*.

    For a note stricter than text with no label, the pointer to its card.

    Raises:
        NotPlacedError: the note could not be kept privately.
    """
    return text if guard is None or not guard.restricted else guard.place()


def ledger_ref(guard: NoteGuard | None, ref: str) -> str:
    """The name a ledger keeps for the note *ref* of *guard*.

    Raises:
        NotPlacedError: the note could not be kept privately.
    """
    return ref if guard is None else guard.public_name()


def question_card(
    source: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """``{what stands for the card: card text}`` for the question whose ``source`` is
    *source*, when it is from a stricter note and this caller may read its card. It is
    found by the source, so also in a listing that shows no pointer."""
    if not source.startswith(QUESTION_PREFIX):
        return {}
    pointer = note_pointer(source.removeprefix(QUESTION_PREFIX))
    shown = card_views(pointer, store, config, vault_read_allowed=vault_read_allowed)
    if pointer in shown:
        shown[pointer_view(lambda _name: False)(pointer)] = shown[pointer]
    return shown


def asked_openly(
    guard: NoteGuard | None, escalations: Sequence[EscalationItem]
) -> Sequence[EscalationItem]:
    """Those of *escalations* that can be a reason to keep the note: none for a note with a
    stricter label, whose questions go onto its card (:meth:`NoteGuard.redact`). A note of a
    private type waits when one is about its own page."""
    return () if guard is not None and guard.restricted and not kept_apart(guard) else escalations


def kept_apart(guard: NoteGuard | None) -> bool:
    """Whether what the note says beside the page of its own private type goes onto a card."""
    return guard is not None and guard.kept_type_in is not None


def private_ref(guard: NoteGuard | None) -> str | None:
    """What stands for the note of *guard* where names are kept or served: an id
    (:mod:`athenaeum.note_names`), never the name of its file. ``None`` for a note no stricter
    than text with no label."""
    return guard.public_id() if guard is not None and guard.restricted else None


def log_failure(logger: logging.Logger, raw: RawFile) -> None:
    """Log that *raw* failed. For a stricter note only the type of the error is logged: a
    message, and so a traceback, can carry its text. A queue that cannot be read is no
    failure of the note, and its message says all there is to know."""
    if isinstance(failure := sys.exc_info()[1], queue_file.QueueUnreadable):
        logger.error("%s waits in raw/: %s", raw.ref, failure)
        return
    if isinstance(failure, PageChanged):  # athenaeum#4593: no fault of anybody
        strict = raw.note_guard is not None and raw.note_guard.restricted
        # Which page a stricter note is about is not told either.
        what = "a page it is about changed since this run read it" if strict else failure
        logger.warning("%s waits in raw/: %s", raw.ref, what)
        return
    if raw.note_guard is None or not raw.note_guard.restricted:
        if failure is not None and is_machine_failure(failure):
            # athenaeum#4596: the machine refused; the message says where, a traceback no more.
            logger.error("Failed to process %s: %s", raw.ref, failure)
            logger.debug("Traceback of %s", raw.ref, exc_info=True)
        else:
            logger.exception("Failed to process %s", raw.ref)
        return
    error = sys.exc_info()[0]
    logger.error("Failed to process %s (%s)", raw.ref, getattr(error, "__name__", "error"))


def card_views(
    text: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> dict[str, str]:
    """``{pointer: card text}`` for each pointer to a kept-off note in *text* that this
    caller may read."""
    shown: dict[str, str] = {}
    if pointers := _pointers(text):
        for location in read_locations(STRICTER_NOTE, config):
            if vault_read_allowed is None or vault_read_allowed(location):
                shown |= store.vault.note_cards(pointers, location)
    return shown


def note_names(source: str, store: StorageFacade, config: dict[str, Any] | None) -> dict[str, str]:
    """``{queue name: note name}`` for the question whose ``source`` is *source*, when it is
    from a stricter note and this caller may read its card; else empty."""
    if not source.startswith(QUESTION_PREFIX):
        return {}
    pointer = note_pointer(source.removeprefix(QUESTION_PREFIX))
    value = card_views(pointer, store, config).get(pointer, "")
    name = split_note_card(value)[0]
    return {source: name} if name else {}


def label_as(rendered: str, source: Path, labels: Labels | None) -> str:
    """*rendered*, a new page made from the page at *source*, no looser than it."""
    text = None if labels is None else _page(source)[1]
    if labels is None or text is None:
        return rendered
    return labels.no_looser(rendered, labels.read(text))
