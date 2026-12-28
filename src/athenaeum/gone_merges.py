# SPDX-License-Identifier: Apache-2.0
"""Open merge questions with fewer than two source pages left (athenaeum#4393).

One check serves the nightly run, which archives such a question, and the
decision listing, which stops offering it in the meantime. What "gone" means is
:mod:`athenaeum.answer_targets`: an unreadable page, a folder that is away or a
file that may only have moved is never gone, and the run archives only after the
same absence on two passes at least a day apart. A question with an answer that
is not applied yet is left alone.

Layering: L6; imports the records modules and storage.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.answer_targets import Places
from athenaeum.answers import held_reason, parse_pending_questions
from athenaeum.clock import now_iso
from athenaeum.config_core import StorageConfigError
from athenaeum.merge_drop_guard import DROPS_VALUES_ERROR_CODE
from athenaeum.pending_merges import PendingMerge, revalidate_pending_merges
from athenaeum.storage import local
from athenaeum.verdicts import page_id_for_path

log = logging.getLogger(__name__)

#: At least two pages exist, so the question stands.
STANDS = "stands"
#: Fewer than two exist, and nothing suggests the rest are only out of sight.
SHORT = "short"
#: Cannot tell, or an answer is waiting: leave the question as it is.
LEFT = "left"

_SIGHTING_LINE_RE = re.compile(
    r"\n\*\*Write-back\*\*: held \u2014 [^\n]*seen missing since [^\n]*"
)
_UNREADABLE = (storage.BackendKeyError, local.LocalRefusal, OSError)


class GoneMerges:
    """The check over one queue. Nothing is listed until a source is not on disk."""

    def __init__(
        self,
        store: storage.StorageFacade,
        config: dict[str, Any] | None = None,
        *,
        raw: Path,
        wiki: Path,
        location: str | None = None,
        cache_dir: Path | None = None,
    ) -> None:
        self._store, self._config = store, config
        self._location, self._cache_dir = location, cache_dir
        self._raw, self._wiki = raw, wiki
        self._places: Places | None = None
        self._answered: tuple[str, set[frozenset[str]]] | None = None

    def _places_now(self) -> Places:
        if self._places is None:
            config = self._config
            if config is None:
                config = storage.load_config(self._wiki.parent)
            self._places = Places(
                self._store,
                config,
                raw=self._raw,
                wiki=self._wiki,
                location=self._location,
                cache_dir=self._cache_dir,
            )
        return self._places

    def note_counts(self, now: str) -> None:
        """:meth:`Places.note_counts`; places that cannot be opened are not counted."""
        try:
            self._places_now().note_counts(now)
        except (*_UNREADABLE, storage.AccessDenied, StorageConfigError) as exc:
            log.warning("folder file counts not taken: %s", type(exc).__name__)

    def _answer_waits(self, merge_id: str, sources: Sequence[str]) -> bool:
        """Whether an answer to this question may still be on its way in."""
        if self._answered is None:
            folder = storage.dir_view(self._raw / "answers")
            texts: list[str] = []
            if folder.present():
                for found in folder.files.list(pattern="*.md", recursive=False):
                    data = folder.files.read(found.key.name)
                    texts.append((data or b"").decode("utf-8"))
            held: set[frozenset[str]] = set()
            for pq in parse_pending_questions(self._wiki / "_pending_questions.md"):
                if (held_reason(pq) or "").startswith(DROPS_VALUES_ERROR_CODE):
                    # A fold held on dropped values takes its answer on the proposal.
                    pair = pq.source.removeprefix("comparator:").split("+")
                    held.add(frozenset(pair))
            self._answered = "\n".join(texts), held
        answers, held = self._answered
        return merge_id in answers or (
            frozenset(page_id_for_path(Path(s)) for s in sources) in held
        )

    def look(self, merge_id: str, sources: Sequence[str]) -> tuple[str, bool]:
        """``(STANDS | SHORT | LEFT, every absent source was a page)``."""
        paths = [Path(s).expanduser() for s in sources]
        paths = [p if p.is_absolute() else self._wiki.parent / p for p in paths]
        absent = [p for p in paths if not local.probe(p).exists]
        present = [p for p in paths if p not in absent]
        if not absent or len(present) >= 2:
            return STANDS, True
        try:
            # Answers live under raw/: away, nobody can say none is waiting.
            if local.probe(self._raw, listable=True).listable is not True:
                return LEFT, True
            if self._answer_waits(merge_id, sources):
                return LEFT, True
            for page in present:
                storage.dir_view(page.parent).files.read(page.name)
            places = self._places_now()
            gone = [p for p in absent if not places.source_state(p, ignore=present)]
            pages = all(places.holds_pages_at(p) for p in gone)
        except (*_UNREADABLE, UnicodeDecodeError, storage.AccessDenied) as exc:
            log.warning("merge question %s left alone: %s", merge_id, type(exc).__name__)
            return LEFT, True
        short = bool(gone) and len(paths) - len(gone) < 2
        return (SHORT if short else LEFT), pages

    def nightly(self, pm: PendingMerge, block: str, now: str) -> tuple[str, bool]:
        """The ``select`` of :func:`revalidate_pending_merges` for the nightly run.

        The first sighting is written into the block; it is dropped again once
        the pages are back, so a later absence is counted from its own start.
        """
        if _SIGHTING_LINE_RE.search(block):
            self._places_now().learn_from(block)
        state, pages = self.look(pm.id, pm.sources)
        if state == LEFT:
            return block, False
        bare = _SIGHTING_LINE_RE.sub("", block)
        if state == STANDS:
            return bare, False
        what = f"a source page of merge question {pm.id}"
        gone, reason = self._places_now().judge(
            block, what, lambda: "", now, pages=pages
        )
        if gone:
            return bare, True
        return f"{bare.rstrip()}\n**Write-back**: held \u2014 {reason}", False


def archive_gone_merges(
    merges_path: Path,
    *,
    raw: Path,
    store: storage.StorageFacade,
    location: str | None = None,
    config: dict[str, Any] | None = None,
    cache_dir: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Archive the questions short of pages for a day or more; return how many."""
    check = GoneMerges(
        store,
        config,
        raw=raw,
        wiki=merges_path.parent,
        location=location,
        cache_dir=cache_dir,
    )
    stamp = now_iso(now)
    check.note_counts(stamp)
    result = revalidate_pending_merges(
        merges_path,
        store=store,
        location=location,
        config=config,
        apply=True,
        now=now,
        select=lambda pm, block: check.nightly(pm, block, stamp),
    )
    return len(result.retired)
