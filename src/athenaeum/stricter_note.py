# SPDX-License-Identifier: Apache-2.0
"""Keep a note with a stricter label off a looser page (athenaeum#4490).

Both compile transports ask a :class:`NoteGuard`, built once for each note, before a
note's text goes to the merge model or onto a page. When the page may not take the note,
the whole note goes to a card in the location ``privacy.labels.private_part`` names, and
one line with the pointer to the card is added to the page. Nothing else on the page
changes. A card has one note, whatever the number of pages that point to it, and its id
comes from the name of the note's file, so that a second run, or a changed note, writes
the same card and adds no second line.

Without ``privacy.labels`` there is no guard and nothing here runs.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.models import (
    EntityAction,
    EscalationItem,
    RawFile,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.page_labels import (
    STRICTER_NOTE,
    LabelRead,
    Labels,
    labels_of,
    may_join,
)
from athenaeum.pii_attribution import store_value_key
from athenaeum.privacy_rules import active_rules, default_rule, detect
from athenaeum.relevance_policy import gate_raw_content
from athenaeum.storage import (
    ConflictError,
    StorageFacade,
    available_adapters,
    clear_page_ref,
    dir_view,
    discarded_page_types,
    keep_note_card,
    load_config,
    note_pointer,
    placeholder_spans,
    read_file,
    refuse_read_only_write,
)
from athenaeum.store_links import admit_page_write

__all__ = [
    "WITHHELD",
    "NoteGuard",
    "LabelRefusedError",
    "NotPlacedError",
    "label_as",
    "ledger_text",
    "guard_for",
    "keep_off_pages",
    "keep_pointers",
    "label_rule",
    "labels_differ",
    "note_fits_unlabelled",
    "refuses_rewrite",
    "takes_unlabelled",
]

log = logging.getLogger(__name__)

_ID_TRIES = 64
#: What a log line says in place of a name that only a stricter note gave.
WITHHELD = "(withheld)"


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
    text = None if labels is None else _page(page)[1]
    if labels is None or text is None:
        return new
    old, _body = parse_frontmatter(text)
    if labels.key in old:
        meta, body = parse_frontmatter(new)
        new = render_frontmatter({**meta, labels.key: old[labels.key]}) + "\n" + body
    return keep_pointers(text, new)


class NoteGuard:
    """What one note may join, and where the rest of it goes."""

    def __init__(
        self,
        labels: Labels,
        *,
        ref: str,
        text: str,
        found: LabelRead,
        store: StorageFacade,
        config: dict[str, Any],
        root: Path,
        location: str | None = None,
        path: Path | None = None,
    ) -> None:
        self.labels = labels
        self._path = path
        #: The label each page had when this note was found to be allowed on it.
        self._seen: dict[Path, LabelRead] = {}
        self.ref = ref
        self._text = text
        #: What was read on the note; a label that cannot be told is the strictest.
        self.found = found
        self._store = store
        self._config = config
        self._location = location
        self._root = root
        #: Whether the note is stricter than text with no label, such as a question's.
        self.restricted = labels.restricts(found)
        self._questions: dict[str, None] = {}
        self._said: set[str] = set()
        self._id: str | None = None
        #: Set when the card could not be written, so that the run backs off the note.
        self.unplaced = False

    def accepts(self, page_text: str) -> bool:
        return may_join(self.found.label, self.labels.of(page_text), self.labels.order)

    def saw(self, page: Path, text: str) -> None:
        """The label of *page* as it was when the merge model was asked about it."""
        self._seen[page] = self.labels.read(text)

    def note_changed(self) -> bool:
        """Whether the note now has another label than the one it was read with, or is gone."""
        if self._path is None:
            return False
        data = read_file(self._path)
        if data is None:
            return True
        return self.labels.read(data.decode("utf-8", "replace")) != self.found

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
        before = self._seen.get(page) or self.labels.read(new)
        return self.accepts(current) and self.labels.read(current) == before

    def _card_id(self) -> str:
        """The id of this note's card: a keyed hash of the raw file's name, so that it
        says nothing about the text and a changed note keeps its card."""
        if self._id is None:
            key = store_value_key(self._store, self._config)
            if key is None:
                raise NotPlacedError(f"{self.ref}: the store's key cannot be used")
            rules = [default_rule(), *active_rules(self._config)]
            for attempt in range(_ID_TRIES):
                record_id = key.exact(f"{STRICTER_NOTE}\0{self.ref}\0{attempt}")[:32]
                text = note_pointer(record_id)
                start = text.index(record_id)
                end = start + len(record_id)
                spans = (hit.span for hit in detect(rules, text))
                if not any(s and s[0] < end and start < s[1] for s in spans):
                    break
            self._id = record_id
        return self._id

    def _card_text(self) -> str:
        if not self._questions:
            return self._text
        listed = "\n".join(self._questions)
        return f"{self._text.rstrip()}\n\n## Questions about this note\n\n{listed}\n"

    def move_to(self, location: str) -> None:
        """Keep the card through the surface *location* of the store."""
        self._location = location

    def place(self, page: str = "") -> str:
        """Put the note on its card; the pointer to it. *page* is the ref of a page.

        Raises:
            NotPlacedError: the private location cannot take the card.
        """
        try:
            adapter = available_adapters(self._config).get(self.labels.store)
            if adapter is None or not adapter.sensitive or adapter.corpus_policy.in_corpus:
                raise NotPlacedError(
                    f"{self.ref}: privacy.labels.private_part names {self.labels.store!r}, "
                    "which is not a private location"
                )
            return keep_note_card(
                self._store,
                self._config,
                location=self.labels.store,
                record_id=self._card_id(),
                text=self._card_text(),
                page=page,
            )
        except (OSError, ValueError, RuntimeError, ConflictError, StorageConfigError) as exc:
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
                path, self._root, self._config, op="stricter note"
            )
            if (
                refused is not None
                or self._store.would_hold(path, new.encode("utf-8"))
                or not admit_page_write(
                    self._store,
                    path,
                    new,
                    index=index,
                    config=self._config,
                    source="stricter-note",
                    location=self._location,
                )
            ):
                raise NotPlacedError(f"{self.ref}: the page {path.name} refused the pointer")
            view.pages.put(path.name, new.encode("utf-8"), expect=found.version)
        except (OSError, ValueError, ConflictError, StorageConfigError) as exc:
            raise NotPlacedError(
                f"{self.ref}: the pointer could not be written ({type(exc).__name__})"
            ) from None
        log.info(
            "  Kept off %s: the note's label is stricter than the page's (%s)",
            path.name,
            self.ref,
        )

    def redact(self, escalations: Sequence[EscalationItem]) -> list[EscalationItem]:
        """The questions that may be raised for this note: none of them with its text.

        A question is kept where text with no label is. For a note stricter than that, the
        card gets each question's page, kind and claims, and one question that points to
        the card is raised instead. Called before any page is written, so that a note
        whose card cannot be written has changed nothing.

        Raises:
            NotPlacedError: the card could not be written.
        """
        items = list(escalations)
        fresh = [e for e in items if e.description not in self._said]
        if not self.restricted or not fresh:
            return items
        for item in fresh:
            said = " ".join([item.description, *(item.conflicting_claims or [])]).split()
            self._questions[
                f"- page: {item.entity_name}; kind: {item.conflict_type}; {' '.join(said)}"
            ] = None
        pointer = self.place()
        description = (
            f"A note with a stricter label raised {len(self._questions)} question(s). "
            "The page, kind and claims of each are on its card. List the decisions with "
            f"include_sensitive to read them. {pointer}"
        )
        self._said.add(description)
        return [
            EscalationItem(
                raw_ref=self.ref,
                entity_name=self.ref,
                # Not the first question's kind: an answer to some kinds puts the
                # question's own text back into intake.
                conflict_type="ambiguous",
                description=description,
            )
        ]

    def label_new_page(self, rendered: str) -> str:
        """*rendered*, a new page made from this note, no looser than the note."""
        return self.labels.no_looser(rendered, self.found)


def guard_for(
    raw: RawFile,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    root: Path,
    location: str | None = None,
) -> NoteGuard | None:
    """The guard of the note *raw*, or ``None`` when no label rule is configured.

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
    if labels is None:
        return None
    try:
        data = read_file(raw.path)
        text = None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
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
        found=LabelRead(None) if text is None else labels.read(text),
        store=store,
        config=cfg,
        root=root,
        location=location,
        path=raw.path,
    )
    return raw.note_guard


def keep_off_pages(
    guard: NoteGuard, actions: Sequence[EntityAction], index: Any
) -> tuple[list[EntityAction], list[str]]:
    """Split *actions* before any of them reaches the merge model.

    Returns the actions whose page may take the note, and the uids of the pages that got a
    pointer instead. A page that cannot be read stays with its action, which then writes
    nothing to it.

    Raises:
        NotPlacedError: the note could not be kept privately.
    """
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


def private_ref(guard: NoteGuard | None) -> str | None:
    """The ref that stands for the note of *guard* where names are kept or served; ``None``
    for a note no stricter than text with no label."""
    return guard.ref if guard is not None and guard.restricted else None


def log_failure(logger: logging.Logger, raw: RawFile) -> None:
    """Log that *raw* failed. For a stricter note only the type of the error is logged: a
    message, and so a traceback, can carry its text."""
    if raw.note_guard is None or not raw.note_guard.restricted:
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
    labels = labels_of(config)
    if labels is None or (vault_read_allowed and not vault_read_allowed(labels.store)):
        return {}
    shown = {p: store.vault.resolve(p) for p in _pointers(text)}
    return {pointer: value for pointer, value in shown.items() if value != pointer}


def label_as(rendered: str, source: Path, labels: Labels | None) -> str:
    """*rendered*, a new page made from the page at *source*, no looser than it."""
    text = None if labels is None else _page(source)[1]
    if labels is None or text is None:
        return rendered
    return labels.no_looser(rendered, labels.read(text))
