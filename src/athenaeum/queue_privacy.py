# SPDX-License-Identifier: Apache-2.0
"""Private values in text that goes into a file of the review queue.

A question, its archive, the drop log and a refused page hold text of notes and pages, are
committed and are shown to whoever may read the wiki. :class:`QueuePrivacy` puts such text
through the step compiled pages go through (:func:`athenaeum.privacy_decide.settle_text`),
without asking a model: a value that was cleared stays, any other flagged value goes to its
rule's private place and a pointer stands in for it. Text with nothing flagged is returned
as it is, and then no key is made and nothing is read.

A private place that cannot be written stops the write of the queue text
(the note is kept and tried again); the value is never written instead.

Rows written before this step are not changed by it. :func:`athenaeum.queue_scrub.scrub_queue`
does that when the owner asks, and :func:`remote_view` hides their values from a remote
caller until then.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import yaml

from athenaeum import contact_patterns, pii_attribution, queue_ids, storage
from athenaeum.models import EscalationItem, parse_frontmatter
from athenaeum.note_rights import NOT_LOOKED_UP, OPT_OUT, answered_by_name, question_answered_by
from athenaeum.pii import PII_ENTITY_CLASS
from athenaeum.privacy_decide import (
    Flagged,
    Opened,
    Standing,
    deciding,
    masked_text,
    settle_text,
)
from athenaeum.privacy_rules import active_rules, awake_rules, default_rule, detect
from athenaeum.shown_text import text_view

if TYPE_CHECKING:
    from pathlib import Path

    from athenaeum.answers import PendingQuestion
    from athenaeum.models import RawFile

__all__ = [
    "NO_PAGE",
    "QueuePrivacy",
    "Spans",
    "cut_text",
    "flagged",
    "fold_proposal",
    "mapped_text",
    "masked",
    "raise_question",
    "remote_view",
    "resolve_pointers",
    "revealed",
]

#: Stands for "no page": only a value in the allowlist, which holds for every page, stays.
NO_PAGE = "_queue"

_CORRECTION_TYPES = frozenset({"field-correction", "schema-amendment"})
_CORRECTION_ID = re.compile(
    r"^[ \t]*Correction ID: (?:[0-9a-f]{16}|[0-9a-f]{32})[ \t]*$", re.MULTILINE
)
_MEMBERS_LINE = re.compile(r"^[ \t]*Members involved:[ \t]*(.+)$", re.MULTILINE)
_COORDINATE_MEMBERS = re.compile(
    r"^<!-- athenaeum:coordinate-batch-members (\[.*\]) -->\s*\Z", re.MULTILINE
)
_FOLD_PROPOSAL = re.compile(r"\s*Human-approved fold \(proposal [0-9a-f]{12}\) into ")
_NAME = re.compile(r"[\w-]+")

Spans = list[tuple[int, int]]


def _no_parts(text: str) -> Spans:
    return []


def fold_proposal(text: str) -> Spans:
    """Where the question of a fold names its proposal. The id may be all digits."""
    found = _FOLD_PROPOSAL.match(text)
    return [found.span()] if found else []


#: How far past a cut a value is looked for.
_CUT_LOOKS_AHEAD = 400


#: A character as ``repr`` or JSON writes it, or an escaped backslash.
_ESCAPE = re.compile(r"\\(?:\\|[nrt]|x([0-9a-f]{2})|u([0-9a-f]{4}))")


def _pieces(text: str) -> list[str]:
    """*text* cut at each escaped line break or other escaped character that is no letter or
    digit; joined they are the text. The value of a field correction, or a line of JSON,
    holds ``\\n`` for a new line, and a detector would read its ``n`` as part of the number
    that follows."""
    out: list[str] = []
    at = 0
    for found in _ESCAPE.finditer(text):
        code = found[1] or found[2]
        if found[0] == "\\\\" or (code and chr(int(code, 16)).isalnum()):
            continue
        out += [text[at : found.start()], found[0]]
        at = found.end()
    return [*out, text[at:]]


def _detected(text: str, config: dict[str, Any] | None) -> bool:
    return bool(text.strip()) and bool(detect(awake_rules(config), text))


def flagged(text: str, config: dict[str, Any] | None) -> bool:
    """Whether a detector flags anything in *text*, or fails on it."""
    return _detected(text, config) or any(_detected(part, config) for part in _pieces(text)[::2])


def masked(
    text: str, *, page: str, standing: Standing | None, config: dict[str, Any] | None
) -> tuple[str, int]:
    """:func:`~athenaeum.privacy_decide.masked_text` for queue text, which can hold escaped
    characters: first piece by piece, then for what goes over an escape."""
    found = 0
    for whole in (False, True):
        parts = [text] if whole else _pieces(text)
        for at, part in enumerate(parts):
            if _detected(part, config):
                parts[at], values = masked_text(part, page=page, standing=standing, config=config)
                found += values
        text = "".join(parts)
    return text, found


def cut_text(text: str, limit: int, config: dict[str, Any] | None = None) -> str:
    """The first *limit* characters of *text*, fewer when a value or pointer stands there.

    A part of an address would not be recognised as one any more.
    """
    if len(text) <= limit:
        return text
    window = text[: limit + _CUT_LOOKS_AHEAD]
    hits = [hit.span for hit in detect([*active_rules(config), default_rule()], window)]
    hits += [(start, end) for start, end, _ in storage.placeholder_spans(window)]
    for start, end in sorted((h for h in hits if h is not None), reverse=True):
        if start < limit < end:
            limit = start
    return text[:limit]


class QueuePrivacy:
    """The step for text of one store's queue; *location* is the wiki the queue is in."""

    def __init__(
        self,
        store: storage.StorageFacade,
        config: dict[str, Any] | None,
        *,
        location: str | None = None,
        list_later: bool = False,
    ) -> None:
        #: Whether the caller ends the pass with :meth:`flush`.
        self.list_later = list_later
        self._store = store
        self._config = config if config is not None else storage.own_config(store)
        self._location = location
        self._context: pii_attribution.AttributionContext | None = None
        #: Whether a value a setting stores nowhere was cut out of a text since it was reset.
        self.discarded = False
        self._opened = Opened()
        self._pages: dict[str, tuple[str, str | None]] = {}

    def flush(self) -> None:
        """End a pass over many texts: list the cards it made."""
        self._opened.flush()

    def engine_parts(self, conflict_type: str, decision_kind: str) -> Callable[[str], Spans]:
        """What the engine wrote into the description of such a question and reads back.

        Only the exact form counts, holding what the engine puts there: a hash, page ids or
        the path of a file that is there. A note can hold a line that looks alike. The value
        of a field correction is withheld like any other; ratifying it looks it up.
        """

        def parts(text: str) -> Spans:
            if conflict_type in _CORRECTION_TYPES:
                return [m.span() for m in _CORRECTION_ID.finditer(text)]
            if decision_kind == "coordinate":
                last = _COORDINATE_MEMBERS.search(text)
                return [last.span()] if last and _is_members(last[1]) else []
            return fold_proposal(text) or [
                (line.start(1) + name.start(), line.start(1) + name.end())
                for line in _MEMBERS_LINE.finditer(text)
                for name in re.finditer(r"[^\s,]+", line[1])
                if self._is_note(name.group())
            ]

        return parts

    def _is_note(self, name: str) -> bool:
        if not name.endswith(".md") or ".." in name or name.startswith("/"):
            return False
        raw = storage.side_view(self._store, "raw").root
        wiki = storage.side_view(self._store, "wiki", location=self._location).root
        places = (raw / "auto-memory", raw, wiki, raw.parent)
        return any(storage.local.probe(place / name).is_file for place in places)

    def text(
        self,
        text: str,
        *,
        page: str = "",
        page_type: str | None = None,
        keep_cleared: bool = True,
        parts: Callable[[str], Spans] = _no_parts,
    ) -> str:
        """*text* with a pointer for each flagged value that was not cleared on *page*.

        *parts* gives the places in it to leave as they are (:meth:`engine_parts`).

        Raises what the write to the private place raises, and
        :class:`~athenaeum.privacy_decide.UndecidedText` for a detector that failed.
        """
        if not flagged(text, self._config):
            return text
        context = self._ready()

        def settled(part: str) -> str:
            return settled_piece("".join(settled_piece(piece) for piece in _pieces(part)))

        def settled_piece(part: str) -> str:
            if not _detected(part, self._config):
                return part
            done = settle_text(
                part,
                page=page or NO_PAGE,
                page_type=page_type,
                page_name=None,
                source_ref="",
                context=context,
                on_page=False,
                keep_cleared=keep_cleared,
                opened=self._opened,
            )
            self.discarded |= done.discarded
            return done.text

        out: list[str] = []
        at = 0
        with deciding(None, self._config, None):
            for start, end in parts(text):
                out += [settled(text[at:start]), text[start:end]]
                at = end
            out.append(settled(text[at:]))
        if not self.list_later:
            self.flush()
        return "".join(out)

    def _ready(self) -> pii_attribution.AttributionContext:
        if self._context is None:
            self._context = pii_attribution.value_context(
                self._store, self._config, location=self._location
            )
        assert self._context is not None
        return self._context

    def field(self, text: str, named: str, *, page: str, page_type: str | None) -> str:
        """The value *text* of a frontmatter field as a page has it: a pointer stands for the
        whole of it (:func:`~athenaeum.privacy_decide.flagged_fields` gives *named*)."""
        with deciding(None, self._config, None):
            done = settle_text(
                text,
                page=page or NO_PAGE,
                page_type=page_type,
                page_name=None,
                source_ref="",
                context=self._ready(),
                fields={(0, len(text)): named},
                on_page=False,
                opened=self._opened,
            )
        self.discarded |= done.discarded
        return done.text

    def cleared_places(
        self, text: str, pages: Iterable[str], standing: Standing | None
    ) -> Spans:
        """Where *text* has a value that was cleared for one of *pages*."""
        items = self._items(text)
        cleared = self._cleared(items, pages, standing)
        left = [item.spans[0] for item in items if item.id not in cleared]
        return [
            (start, end)
            for start, end in {item.spans[0] for item in items if item.id in cleared}
            if not any(a < end and start < b for a, b in left)
        ]

    def all_cleared(self, text: str, pages: Iterable[str], standing: Standing | None) -> bool:
        """Whether *text*, the value of a field, may stay on one of *pages*."""
        items, pages = self._items(text), list(pages)
        whole = [replace(item, value=text, spans=((0, len(text)),)) for item in items]
        return bool(items) and any(
            len(self._cleared(given, pages, standing)) == len(items) for given in (items, whole)
        )

    def _items(self, text: str) -> list[Flagged]:
        hits = [hit for hit in detect(awake_rules(self._config), text) if hit.span is not None]
        return [
            Flagged(str(n), text[slice(*hit.span)], hit.rule, hit.detector, (hit.span,))
            for n, hit in enumerate(hits)
            if hit.span is not None
        ]

    @staticmethod
    def _cleared(
        items: list[Flagged], pages: Iterable[str], standing: Standing | None
    ) -> set[str]:
        if standing is None or not items:
            return set()
        return {found for page in pages if page for found in standing.of(page, items)}

    def note(self, text: str) -> str:
        """A refused page, with the text of its frontmatter fields and its body settled."""
        meta, body = parse_frontmatter(text)
        page, page_type = str(meta.get("uid") or ""), str(meta.get("type") or "") or None

        def settled(part: str) -> str:
            return self.text(part, page=page, page_type=page_type)

        head = text[: len(text) - len(body)]
        fields = mapped_text(meta, settled, in_page=True)
        if fields != meta:
            # One line for each pointer: one broken over two is no longer found in the text.
            dumped = yaml.dump(
                fields, default_flow_style=False, sort_keys=False, allow_unicode=True, width=10**6
            )
            head = f"---\n{dumped}---\n" + head[head.rindex("---") + 3 :].removeprefix("\n")
        return head + settled(body)

    def page_of(self, compiled_page: str) -> tuple[str, str | None]:
        """The uid and type of the page a question names; empty when it cannot be read."""
        if compiled_page not in self._pages:
            self._pages[compiled_page] = self._read_page_of(compiled_page)
        return self._pages[compiled_page]

    def _read_page_of(self, compiled_page: str) -> tuple[str, str | None]:
        if not compiled_page:
            return "", None
        wiki = storage.side_view(self._store, "wiki", location=self._location)
        try:
            data = wiki.pages.read(compiled_page)
            meta, _ = parse_frontmatter((data or b"").decode("utf-8"))
        except (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal):
            return "", None
        return str(meta.get("uid") or ""), str(meta.get("type") or "") or None

    def item(self, item: EscalationItem, *, keep_cleared: bool = True) -> EscalationItem:
        """A copy of *item* as its question may hold it. Refs, paths and members are kept."""
        page, page_type = self.page_of(item.compiled_page)

        def settled(text: str, parts: Callable[[str], Spans] = _no_parts) -> str:
            return self.text(
                text,
                page=page,
                page_type=page_type or item.page_type or None,
                keep_cleared=keep_cleared,
                parts=parts,
            )

        proposal = item.proposal
        if proposal is not None:
            changes: dict[str, Any] = {}
            rationale = getattr(proposal, "rationale", None)
            if isinstance(rationale, str):
                changes["rationale"] = settled(rationale)
            options = getattr(proposal, "disambiguation_options", None)
            if isinstance(options, list):
                changes["disambiguation_options"] = mapped_text(options, settled)
            if any(getattr(proposal, k) != v for k, v in changes.items()):
                proposal = replace(proposal, **changes)
        return replace(
            item,
            entity_name=settled(item.entity_name),
            description=settled(
                item.description, self.engine_parts(item.conflict_type, item.decision_kind)
            ),
            conflicting_claims=settled(item.conflicting_claims),
            proposal=proposal,
        )

    def question(self, pq: PendingQuestion) -> PendingQuestion:
        """*pq* as an answer to it may use its text: a question from before this step can
        still hold the text of the note."""
        page, page_type = self.page_of(pq.compiled_page)

        def settled(text: str, parts: Callable[[str], Spans] = _no_parts) -> str:
            return self.text(text, page=page, page_type=page_type, parts=parts)

        return replace(
            pq,
            entity=settled(pq.entity),
            question=settled(pq.question),
            description=settled(
                pq.description, self.engine_parts(pq.conflict_type, pq.decision_kind)
            ),
            observation=settled(pq.observation),
            conflicting_claims=settled(pq.conflicting_claims),
        )


def raise_question(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    pending_path: Path,
    question: str,
    context: str,
    *,
    location: str | None = None,
    may_see: bool = True,
    as_engine: Callable[[], AbstractContextManager[Any]] = nullcontext,
    proposal: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """:func:`athenaeum.answers.raise_pending_question` for text somebody else wrote.

    Values are withheld from the question, its context and each text of *fields*;
    ``source``, ``kind`` and ``fingerprint`` are the engine's and are kept.

    A caller who *may_see* no private value gets one fixed marker for all of them: nothing
    is looked up or put away. For anybody else the values are
    put away inside *as_engine*, because a server runs as nobody by itself. *proposal* is the
    id of the merge proposal *context* names, which an answer is matched by.
    """
    from athenaeum.answers import raise_pending_question

    config = config if config is not None else storage.own_config(store)
    step = QueuePrivacy(store, config, location=location)

    def withheld(text: str, parts: Callable[[str], Spans] = _no_parts) -> str:
        if may_see:
            with as_engine():
                return step.text(text, parts=parts)
        return masked(text, page=NO_PAGE, standing=None, config=config)[0]

    kept = {"source", "kind", "fingerprint"}
    texts: dict[str, Any] = {
        name: withheld(value) if isinstance(value, str) and name not in kept else value
        for name, value in fields.items()
    }
    context = withheld(context, fold_proposal if proposal else _no_parts)
    return raise_pending_question(pending_path, withheld(question), context, **texts)


#: Whole values that are an id, a hash or a time, wherever they stand.
_ID_OR_TIME = re.compile(
    contact_patterns.UUID_PATTERN
    + r"|(?=[0-9]*[a-f])"
    r"(?:[0-9a-f]{8}|[0-9a-f]{12}|[0-9a-f]{16}|[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})"
    r"|\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,9})?)?(?:Z|[+-]\d\d:?\d\d)?)?"
)
#: The id of a question may be all digits. Only the engine writes one, so not in a page.
_QUESTION_ID = re.compile(r"[0-9a-f]{12}")
_ID_KEYS = frozenset({"id", "decision_id", "source_verdict_id"})
#: Fields that name a file, and the form of such a name.
_FILE_KEYS = re.compile(r"path|refs?|sources?|filename|.*_(?:path|ref)")
_FILE = re.compile(r"[\w.+-]+(?:/[\w.+-]+)*\.(?:md|jsonl?|ya?ml|txt)")
_UUID = re.compile(f"({contact_patterns.UUID_PATTERN})")
#: A number this long can be a phone number.
_LONG_NUMBER = 10**9


def _number(node: Any, change: Callable[[str], str]) -> Any:
    """*node*, or its marker when it is a number that *change* does not leave alone."""
    if isinstance(node, bool) or not isinstance(node, (int, float)):
        return node
    if not _LONG_NUMBER <= abs(node) < float("inf"):
        return node
    text = str(int(node) if node == int(node) else node)
    changed = change(text)
    return node if changed == text else changed


def _names_something(key: str, value: str, in_page: bool) -> bool:
    """Whether the whole *value* of field *key* is an id, a time or a file name."""
    if _ID_OR_TIME.fullmatch(value):
        return True
    if key in _ID_KEYS and not in_page:
        return bool(_QUESTION_ID.fullmatch(value))
    return bool(_FILE_KEYS.fullmatch(key) and _FILE.fullmatch(value))


def mapped_text(
    node: Any, change: Callable[[str], str], key: str = "", *, in_page: bool = False
) -> Any:
    """*node* with *change* applied to every string in it, mapping keys included.

    Only a value that is as a whole an id, a time or a file name is left out: the name of
    its field alone says nothing, because a note can use any name. *in_page*: *node* is the
    frontmatter of a refused page, where a file name is looked at too.
    """
    if isinstance(node, str):
        if not _names_something(key, node, in_page):
            return change(node)
        if in_page and _FILE.fullmatch(node):  # nothing is found by a name in a refused page
            return "".join(p if _UUID.fullmatch(p) else change(p) for p in _UUID.split(node))
        return node
    if isinstance(node, list):
        return [mapped_text(x, change, key, in_page=in_page) for x in node]
    if isinstance(node, dict):
        out: dict[Any, Any] = {}
        for name, value in node.items():
            shown = first = change(name) if isinstance(name, str) else _number(name, change)
            count = 1
            while shown in out:  # two names can get one marker
                count += 1
                shown = f"{first} ({count})"
            out[shown] = mapped_text(value, change, str(name), in_page=in_page)
        return out
    return _number(node, change)


def _is_members(text: str) -> bool:
    """Whether *text* is the list of page pairs of a coordinate question."""
    try:
        rows = json.loads(text)
    except ValueError:
        return False
    return isinstance(rows, list) and all(
        isinstance(row, dict)
        and set(row) == {"pair", "dimensions"}
        and all(_NAME.fullmatch(name) for name in str(row["pair"]).split("+"))
        and isinstance(row["dimensions"], list)
        and all(_NAME.fullmatch(str(name)) for name in row["dimensions"])
        for row in rows
    )


def revealed(
    text: str,
    store: storage.StorageFacade,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> str:
    """*text* with the values its pointers lead to, where the caller of *store* may read
    them. Each value has the mark that keeps it from being written (``REVEALED_MARK``).
    *vault_read_allowed* is a server's own answer for each location a value can be in."""
    pointer = storage.pointer_pattern()
    if pointer.search(text) is None:
        return text
    if vault_read_allowed is None:
        return store.vault.resolve(text)
    config = storage.root_config(store)

    @functools.cache
    def allowed(name: str) -> bool:
        return all(map(vault_read_allowed, storage.read_locations(name, config)))

    return pointer.sub(lambda m: store.vault.resolve(m[0]) if allowed(m[1]) else m[0], text)


def resolve_pointers(
    item: dict[str, Any],
    store: storage.StorageFacade,
    *,
    include_sensitive: bool,
    not_shown: str = "",
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """*item* of a listing with the values its pointers lead to, for a caller who may read them.

    *store* asks for each private location whether its caller may read it, and a server its
    own *vault_read_allowed*.
    ``values_withheld`` counts the pointers that stay, whatever the reason: not asked for,
    not allowed, or nothing there. Absent when none does. *not_shown* is text of the item
    the listing leaves out, whose pointers count too.
    """
    out = (
        mapped_text(item, lambda t: revealed(t, store, vault_read_allowed))
        if include_sensitive
        else dict(item)
    )
    pointer = storage.pointer_pattern()
    left = {m.groups() for text in [*_strings(out), not_shown] for m in pointer.finditer(text)}
    if left:
        out["values_withheld"] = len(left)
    assert isinstance(out, dict)
    return out


def address_owner(
    question: str, store: storage.StorageFacade, *, location: str | None = None, note: str = ""
) -> str:
    """Whose the address is that *question* was asked about without looking it up
    (:mod:`athenaeum.note_rights`), or that is not to be emailed: the page's name and uid,
    ``"nobody"``, or ``""`` for any other question, and for a caller of *store* who may not
    read the address.

    For a request not to be emailed that is answered with names, of each address in *note*, the
    text the question keeps.
    """
    if question.startswith(OPT_OUT) and answered_by_name(question):
        body = revealed(parse_frontmatter(note)[1], store)
        addresses = dict.fromkeys(a.lower() for a in contact_patterns.find_inline_emails(body))
        whose = [_whose(address, store, location) for address in addresses]
        if len(whose) < 2:
            return "".join(whose)
        return f"in the order of the note: {'; '.join(whose)}"
    if NOT_LOOKED_UP not in question and not question.startswith(OPT_OUT):
        return ""
    return _whose(question.partition(NOT_LOOKED_UP)[0], store, location)


def _whose(text: str, store: storage.StorageFacade, location: str | None) -> str:
    """The name and uid of the page of the one address in *text*, ``"nobody"``, or ``""``."""
    found = _owner_of(text, store, location)
    if found is None:
        return ""
    if not found.resolved or not found.uid:
        return "nobody"
    return f"{found.display_name} ({found.uid})" if found.display_name else found.uid


def page_of_address(
    question: str, store: storage.StorageFacade, location: str | None = None
) -> str:
    """The uid of the page of the person who has the address of *question*, or ``""``."""
    found = _owner_of(question.partition(NOT_LOOKED_UP)[0], store, location)
    return found.uid or "" if found is not None and found.resolved else ""


#: Which page an answered question files its statement on, one row an answer. Beside the
#: attribution files, so it stays out of commits as they do.
_ANSWERED_PAGES = "_attribution/answered-pages.jsonl"


def note_answered_page(
    store: storage.StorageFacade, config: dict[str, Any] | None, question_id: str, uid: str
) -> None:
    """Keep that a person's answer to *question_id* files its statement on the page *uid*."""
    place = _private_place(store, config)
    row = json.dumps({"question": question_id, "uid": uid}, sort_keys=True)
    storage.append_ledger(place, _ANSWERED_PAGES, row + "\n")


def answered_page(
    raw: RawFile, store: storage.StorageFacade, config: dict[str, Any] | None
) -> str:
    """The uid of the page a person's answer files the statement of *raw* on, or ``""``."""
    question_id = question_answered_by(raw)
    if not question_id:
        return ""
    data = storage.dir_view(_private_place(store, config).root).files.read(_ANSWERED_PAGES)
    uid = ""
    for line in (data or b"").decode("utf-8", errors="replace").splitlines():
        with suppress(ValueError):
            row = json.loads(line)
            if isinstance(row, dict) and row.get("question") == question_id:
                uid = str(row.get("uid") or "")
    return uid


def _private_place(
    store: storage.StorageFacade, config: dict[str, Any] | None
) -> storage.Destination:
    settings = config if config is not None else storage.own_config(store)
    place = storage.attribution_place(store, settings, surface_class=PII_ENTITY_CLASS)
    assert isinstance(place, storage.Destination)  # no folder was given
    return place


def _owner_of(text: str, store: storage.StorageFacade, location: str | None) -> Any:
    from athenaeum.identity_resolution import resolve_handle_query, sole_email_token

    address = sole_email_token(revealed(text, store))
    if address is None:
        return None
    return resolve_handle_query(
        store, store, address, location=location, config=storage.own_config(store)
    )


_CUT = re.compile(r"…|\.\.\.")
#: No address or number is longer. It bounds the work for a long text without a space.
_LONGEST_VALUE = 320


def without_cut_values(text: str) -> str:
    """*text* with a fixed marker for what is left of a value in front of each cut."""
    out, done = [], 0
    for cut in _CUT.finditer(text):
        start = max(done, cut.start() - _LONGEST_VALUE)
        left = contact_patterns.find_cut_value(text, start, cut.start())
        if left is not None:
            out += [text[done:left], storage.withheld_marker("contact-details")]
            done = cut.start()
        out.append(text[done : cut.end()])
        done = cut.end()
    return "".join([*out, text[done:]])


def remote_view(
    store: storage.StorageFacade, config: dict[str, Any] | None, *, location: str | None = None
) -> Callable[[Any], Any]:
    """What a queue item, a list of them, or a text of one is for a remote caller: a fixed
    marker stands for each value nobody cleared on the page the item is about.

    A row from before :class:`QueuePrivacy` can hold a value. Such a caller gets no pointer
    either, and every hash, count and cut is made from this view. The ids in it are the
    ones of :mod:`athenaeum.queue_ids`. Reads only.
    """
    pointer = storage.pointer_pattern()
    pages = QueuePrivacy(store, config, location=location)

    @functools.cache
    def standing() -> Standing | None:
        context = pii_attribution.value_context(store, config, location=location, make_key=False)
        return None if context is None else Standing(context)

    @functools.cache
    def ids() -> queue_ids.RemoteIds:
        return queue_ids.open_remote_ids(store, config)

    @functools.cache
    def asked_about() -> dict[str, str]:
        from athenaeum.answers import parse_pending_questions

        wiki = storage.side_view(store, "wiki", location=location).root
        questions = parse_pending_questions(wiki / "_pending_questions.md")
        pages = {pq.id: pq.compiled_page for pq in questions}
        # A view of a view: the id is the shown one by then.
        return {**pages, **{ids().of(stored) or "": page for stored, page in pages.items()}}

    root = storage.side_view(store, "raw").root.parent
    folder = str(root).rstrip("/") + "/"
    folders = dict.fromkeys((folder, str(storage.local.probe(root).resolved) + "/"))
    # Only a folder whose own name would be changed.
    named = [f for f in folders if text_view(f) != f]

    def kept_folders(node: Any, view: Callable[[Any], Any]) -> Any:
        """*view* of *node*, with the folder in front of its paths as it is: it is cut off
        after this, when the paths are shortened."""
        paths = _paths(node, tuple(named)) if named else []
        if not paths:
            return view(node)

        def away(text: str) -> str:
            for path in sorted(paths, key=len, reverse=True):
                for at, front in enumerate(named):
                    if path.startswith(front):
                        text = text.replace(path, f"\0{at}\0{path[len(front):]}")
            return text

        def back(text: str) -> str:
            for at, front in enumerate(named):
                text = text.replace(f"\0{at}\0", front)
            return text

        return mapped_text(view(mapped_text(node, away)), back)

    def shown(node: Any) -> Any:
        if isinstance(node, list):
            return [shown(item) for item in node]

        def text_shown(text: str) -> str:
            text = pointer.sub(lambda found: storage.withheld_marker(found[1]), text)
            if flagged(text, config):
                about = asked_about().get(str(node.get("id"))) if isinstance(node, dict) else ""
                page = pages.page_of(about or "")[0] or NO_PAGE
                text = masked(text, page=page, standing=standing(), config=config)[0]
            return without_cut_values(text)

        return kept_folders(node, lambda item: ids().shown(mapped_text(item, text_shown)))

    return shown


def _paths(node: Any, folders: tuple[str, ...], key: str = "") -> list[str]:
    """The values of the path fields of *node* that are in one of *folders*."""
    if isinstance(node, dict):
        return [x for name, value in node.items() for x in _paths(value, folders, str(name))]
    if isinstance(node, list):
        return [x for value in node for x in _paths(value, folders, key)]
    is_path = key in ("path", "source", "sources", "ref") or key.endswith("_path")
    return [node] if is_path and isinstance(node, str) and node.startswith(folders) else []


def _strings(node: Any) -> list[str]:
    found: list[str] = []

    def add(text: str) -> str:
        found.append(text)
        return text

    mapped_text(node, add)
    return found
