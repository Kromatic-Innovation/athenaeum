# SPDX-License-Identifier: Apache-2.0
"""Keep a note with a stricter label off a looser page (athenaeum#4490).

Both compile transports ask a :class:`NoteGuard`, built once for each note, before a
note's text goes to the merge model or onto a page. When the page may not take the note,
the whole note goes to a card in the location ``privacy.labels.private_part`` names, and
one line with the pointer to the card is added to the page. Nothing else on the page
changes. A card has one note, whatever the number of pages that point to it, and its id
comes from the note's file, so that a second run writes the same card and adds no second
line, whatever the compile has done to the text in memory.

Without ``privacy.labels`` there is no guard and nothing here runs.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.models import (
    EntityAction,
    EscalationItem,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.page_labels import (
    STRICTER_NOTE,
    Labels,
    labels_of,
    may_join,
    withhold,
)
from athenaeum.privacy_rules import active_rules, default_rule, detect
from athenaeum.storage import (
    StorageFacade,
    available_adapters,
    clear_page_ref,
    dir_view,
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


class NoteGuard:
    """What one note may join, and where the rest of it goes."""

    def __init__(
        self,
        labels: Labels,
        *,
        ref: str,
        text: str,
        seed: str,
        label: str | None,
        store: StorageFacade,
        config: dict[str, Any],
        root: Path,
        location: str | None = None,
    ) -> None:
        self.labels = labels
        self.ref = ref
        self._text = text
        self._seed = seed  # the file as it is on disk; *text* changes as a note compiles
        #: The note's label; a label that cannot be told is the strictest.
        self.label = label if label is not None else labels.order[-1]
        self._store = store
        self._config = config
        self._location = location
        self._root = root
        #: Whether the note is stricter than text with no label, such as a question's.
        self.restricted = not may_join(self.label, labels.unlabelled, labels.order)
        if self.restricted:
            withhold(ref)

    def accepts(self, page_text: str) -> bool:
        return may_join(self.label, self.labels.of(page_text), self.labels.order)

    def _record_id(self, attempt: int) -> str:
        seed = f"{self.ref}\0{attempt}\0{self._seed}".encode("utf-8", "surrogatepass")
        return hashlib.sha256(seed).hexdigest()[:32]

    def _new_id(self) -> str:
        """An id that no detector flags inside its own pointer."""
        rules = [default_rule(), *active_rules(self._config)]
        for attempt in range(_ID_TRIES):
            record_id = self._record_id(attempt)
            text = note_pointer(record_id)
            start = text.index(record_id)
            end = start + len(record_id)
            spans = (hit.span for hit in detect(rules, text))
            if not any(s and s[0] < end and start < s[1] for s in spans):
                return record_id
        return self._record_id(0)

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
                record_id=self._new_id(),
                text=self._text,
                page=page,
            )
        except (OSError, ValueError, StorageConfigError) as exc:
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
        except (OSError, ValueError, StorageConfigError) as exc:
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

        A question is kept where text with no label is. For a note stricter than that, all
        of them become one, which points to the note's card.
        """
        items = list(escalations)
        if not self.restricted or not items:
            return items
        return [
            EscalationItem(
                raw_ref=self.ref,
                entity_name=self.ref,
                conflict_type="classification_failed",
                description=(
                    f"A note with a stricter label raised {len(items)} question(s). Their "
                    "text is not repeated here; the note is kept in the private location. "
                    f"{self.place()}"
                ),
            )
        ]

    def label_new_page(self, rendered: str) -> str:
        """*rendered*, a new page made from this note, with a label no looser than the note's."""
        if self.accepts(rendered):
            return rendered
        meta, body = parse_frontmatter(rendered)
        meta = dict(meta)
        meta[self.labels.key] = self.label
        return render_frontmatter(meta) + "\n" + body


def guard_for(
    ref: str,
    path: Path,
    content: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    *,
    root: Path,
    location: str | None = None,
) -> NoteGuard | None:
    """The guard of the note at *path*, or ``None`` when no label rule is configured.

    The label is read from the file. The text kept is *content*, the note as the compile
    screened it, so that what a rule stores nowhere is not stored on a card either.
    """
    cfg = load_config(root) if config is None else config
    labels = labels_of(cfg)
    if labels is None:
        return None
    try:
        data = read_file(path)
        text = None if data is None else data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        text = None
    return NoteGuard(
        labels,
        ref=ref,
        text=content,
        seed=content if text is None else text,
        label=None if text is None else labels.of(text),
        store=store,
        config=cfg,
        root=root,
        location=location,
    )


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
    return text is not None and may_join(labels.of(text), labels.unlabelled, labels.order)


def ledger_text(guard: NoteGuard | None, text: str) -> str:
    """What a ledger may keep of *text*, from the note of *guard*.

    For a note stricter than text with no label, the pointer to its card.

    Raises:
        NotPlacedError: the note could not be kept privately.
    """
    return text if guard is None or not guard.restricted else guard.place()


def label_as(rendered: str, source: Path, labels: Labels | None) -> str:
    """*rendered*, a new page made from the page at *source*, with a label no looser."""
    text = None if labels is None else _page(source)[1]
    if labels is None or text is None or may_join(
        labels.of(text), labels.of(rendered), labels.order
    ):
        return rendered
    meta, body = parse_frontmatter(rendered)
    meta = dict(meta)
    meta[labels.key] = labels.of(text) or labels.order[-1]
    return render_frontmatter(meta) + "\n" + body
