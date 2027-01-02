# SPDX-License-Identifier: Apache-2.0
"""Private values in the list of merges, ``wiki/_pending_merges.md`` (athenaeum#4561).

A merge proposal holds a copy of pages: the draft of the merged page, and a reason. The
list is committed and is shown to whoever may read the wiki. :func:`merge_texts` puts the
text of a new proposal through the step the other queue files go through
(:mod:`athenaeum.queue_privacy`), and :func:`withhold_in_merges` does it for the proposals
that are there. No model is asked: a value cleared for one of the pages of the merge stays,
any other flagged value goes to its rule's private place and a pointer stands in for it.

Only for a store with privacy rules of its own; in any other the list stays as it was.

In a draft's frontmatter the fields a page keeps whatever a rule says are kept too: the
draft is the page that is written when the merge is approved. The header of a proposal and
its source paths are page names, which the proposal's id is made from, so they are never
changed; a new page gets no flagged value in its name.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from athenaeum import pii_attribution, storage
from athenaeum.merge_drop_guard import digest_places, draft_digest
from athenaeum.models import parse_frontmatter, render_frontmatter, resolve_page_type
from athenaeum.pending_merges import (
    MergeTexts,
    cas_rewrite,
    file_present,
    parse_merge_block,
    read_file_text,
    split_merge_blocks,
)
from athenaeum.privacy_decide import Standing, UndecidedText, flagged_fields, with_field
from athenaeum.privacy_rules import own_rules
from athenaeum.queue_privacy import NO_PAGE, QueuePrivacy, flagged

__all__ = ["MERGE_FILES", "merge_texts", "withhold_in_merges"]

log = logging.getLogger(__name__)

#: The list of merges and its archive.
MERGE_FILES = ("_pending_merges.md", "_pending_merges_archive.md")

#: What keeps a value from being put away now. The value is then written nowhere.
_NOT_NOW = (*storage.READ_ERRORS, storage.ConflictError, UndecidedText)


#: The engine's own lines of a proposal: fixed words, times, digests and numbers. Every other
#: one is text, but for the draft.
_OWN_LINE = re.compile(
    r"\*\*(?:Write kind|Embedder|Undone before|Sources|Confidence|Draft|Auto-applied"
    r"|Answered at|Source digest)\*\*:"
)
_FENCE = re.compile(r"(`{3,})\w*$")


def _parts(block: str) -> Iterator[tuple[str, str]]:
    """The lines of *block* in pieces ``(kind, text)``, in order: ``draft``, ``text``, or
    ``kept`` for what the engine wrote, such as the header and the source paths."""
    lines = block.split("\n")
    out: list[tuple[str, list[str]]] = []

    def add(kind: str, line: str) -> None:
        if not out or out[-1][0] != kind:
            out.append((kind, []))
        out[-1][1].append(line)

    in_sources = False
    at = 0
    while at < len(lines):
        line, stripped = lines[at], lines[at].strip()
        at += 1
        if stripped.startswith("**Draft**:") and at < len(lines):
            opened = _FENCE.match(lines[at].strip())
            add("kept", line)
            if opened is None:
                continue
            add("kept", lines[at])
            at += 1
            while at < len(lines) and lines[at].strip() != opened[1]:
                add("draft", lines[at])
                at += 1
            continue
        in_sources = stripped.startswith("**Sources**:") or (
            in_sources and (not stripped or stripped.startswith("- "))
        )
        fence = _FENCE.fullmatch(stripped) is not None
        own = at <= 2 or in_sources or fence or _OWN_LINE.match(stripped) is not None
        add("kept" if own else "text", line)
    yield from ((kind, "\n".join(part)) for kind, part in out)


class _MergeStep:
    """The step over the proposals of one store's list."""

    def __init__(
        self, store: storage.StorageFacade, config: dict[str, Any] | None, location: str | None
    ) -> None:
        self.config = config
        self.step = QueuePrivacy(store, config, location=location, list_later=True)
        context = pii_attribution.value_context(store, config, location=location, make_key=False)
        self.standing = None if context is None else Standing(context)

    def of_pages(self, draft: str, sources: Iterable[str]) -> tuple[str, str | None]:
        """The uid a draft's values are decided under, and the type of its page."""
        meta = parse_frontmatter(draft.strip() + "\n")[0]
        uid = str(meta.get("uid") or "") or next(iter(_uids(sources)), "")
        return uid, resolve_page_type(meta) or None

    def draft(self, draft: str, sources: Iterable[str]) -> str:
        """The text of a *draft* page as the list may hold it."""
        if not flagged(draft, self.config):
            return draft
        sources = list(sources)
        page, page_type = self.of_pages(draft, sources)
        pages = [page, *_uids(sources)]
        ended = draft if draft.endswith("\n") else draft + "\n"
        meta, body = parse_frontmatter(ended)
        changed: dict[str, Any] = dict(meta)
        for path, written, named in flagged_fields(meta, page_type, self.config):
            if not self.step.all_cleared(written, pages, self.standing):
                new = self.step.field(written, named, page=page, page_type=page_type)
                changed = with_field(changed, path, new)
        head = ended[: len(ended) - len(body)]
        if changed != meta:
            gap = head[len(head.rstrip("\n")) + 1 :]
            head = render_frontmatter(changed) + gap
        out = head + self.text(body, page, page_type, pages)
        return out if draft.endswith("\n") else out.removesuffix("\n")

    def text(
        self, text: str, page: str, page_type: str | None, pages: Iterable[str]
    ) -> str:
        """Text beside or in a draft, with a pointer for each value cleared for none of *pages*."""
        if not flagged(text, self.config):
            return text
        stays = self.step.cleared_places(text, pages, self.standing)
        return self.step.text(
            text,
            page=page,
            page_type=page_type,
            parts=lambda whole: _apart([*stays, *digest_places(whole)]),
        )

    def block(self, block: str) -> str:
        """A proposal of the list with its values withheld. Its id stays.

        One that cannot be read as a proposal is text as a whole."""
        if not flagged(block, self.config):
            return block
        before = parse_merge_block(block)
        if before is None:
            return self.text(block, NO_PAGE, None, [])
        page, page_type = self.of_pages(before.draft_merged_body, before.sources)
        pages = [page, *_uids(before.sources)]
        draft_now = self.draft(before.draft_merged_body, before.sources)
        out: list[str] = []
        for kind, text in _parts(block):
            if kind == "draft":
                text = self.draft(text, before.sources)
            elif kind == "text":
                text = self.text(text, page, page_type, pages)
                text = _with_digest(text, before.draft_merged_body, draft_now)
            out.append(text)
        new = "\n".join(out)
        after = parse_merge_block(new)
        if after is None or after.id != before.id or after.resolved != before.resolved:
            raise UndecidedText("a merge proposal would no longer read as the same one")
        return new


def _apart(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """*spans* in order, without those that start inside an earlier one."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if not out or start >= out[-1][1]:
            out.append((start, end))
    return out


def _with_digest(text: str, before: str, after: str) -> str:
    """*text* with the digest of the draft it has now, so that the scan still knows nobody
    edited the draft (:func:`athenaeum.merge_drop_guard.draft_was_edited`)."""
    return text if before == after else text.replace(draft_digest(before), draft_digest(after))


def _uids(sources: Iterable[str]) -> list[str]:
    """What decisions about the pages *sources* are recorded under."""
    found = []
    for source in sources:
        try:
            meta = parse_frontmatter(read_file_text(Path(source)))[0]
        except storage.READ_ERRORS:
            continue
        found.append(storage.clear_page_ref(meta.get("uid"), Path(source).stem))
    return found


def merge_texts(
    texts: MergeTexts, sources: list[str], store: storage.StorageFacade, location: str | None
) -> MergeTexts | None:
    """*texts* of a new proposal as the list may hold them; ``None`` when a value in them
    cannot be put away now, and then nothing may be queued.

    What every caller of :func:`~athenaeum.pending_merges.write_pending_merge` passes as
    ``withhold``.
    """
    config = storage.store_config(store)
    if config is None:
        config = storage.root_config(store)
    if not own_rules(config):
        return texts
    try:
        step = _MergeStep(store, config, location)
        page, page_type = step.of_pages(texts.draft, sources)
        pages = [page, *_uids(sources)]
        draft = step.draft(texts.draft, sources)
        rationale = _with_digest(
            step.text(texts.rationale, page, page_type, pages), texts.draft, draft
        )
        shown = texts.display_name
        if shown is not None:
            shown = step.text(shown, page, page_type, pages)
        step.step.flush()
        return replace(texts, draft=draft, rationale=rationale, display_name=shown)
    except _NOT_NOW as exc:
        log.warning(
            "privacy: a merge proposal is not queued: a value in it could not be put in its "
            "private place (%s)",
            type(exc).__name__,
        )
        return None


def withhold_in_merges(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    location: str | None = None,
) -> Mapping[str, int]:
    """Withhold the values in the proposals that are in the list and its archive; how many
    proposals changed, by file. No undo copy keeps the text from before."""
    if not own_rules(config):
        return {}
    changed: dict[str, int] = {}
    wiki = storage.side_view(store, "wiki", location=location).root
    step = None
    for name in MERGE_FILES:
        path = wiki / name
        if not file_present(path):
            continue
        step = step or _MergeStep(store, config, location)
        count = 0

        def rewrite(text: str | None, step: _MergeStep = step) -> str | None:
            nonlocal count
            count = 0
            if text is None or not flagged(text, config):
                return None
            out = text
            for block in split_merge_blocks(text):
                new = step.block(block)
                if new != block:
                    count += 1
                    out = out.replace(block, new, 1)
            if not count:
                return None
            step.step.flush()
            return out

        cas_rewrite(path, rewrite, redact=True)
        if count:
            changed[name] = count
    return changed
