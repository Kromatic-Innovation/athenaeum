# SPDX-License-Identifier: Apache-2.0
"""What a triage researcher may read about an item, and may say of it (athenaeum#4354).

:func:`collect_evidence` turns a queue item into the question, the answers it
accepts and the text of every page it names, or into a
:class:`~athenaeum.triage_recommendations.TriageDecline`. An item is collected
whole or not at all: one page that is gone, folded, retired or unreadable
declines the item. :func:`render_evidence` writes that as prompt text with every
part fenced as data. :func:`check_reply` accepts a structured reply as a
recommendation, or declines with the reason. A reply is never repaired.

Pages are read only through the store passed in. A merge proposal records
absolute paths, which in a copied store still name the original's files, so a
source is first resolved to the page of that name in this store.

No function here calls a model, takes a client or writes anything.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file, storage
from athenaeum.answers import AGENT_RAISED
from athenaeum.comparator_answers import pair_ids
from athenaeum.contact_patterns import (
    is_pii_flagged,
)
from athenaeum.decision_framing import (
    ACCEPT_LOSS_VERDICT,
    DISMISS_VERDICT,
    ROUTING_COMPETENCE,
    response_schema_for_item,
    routing_for,
    validate_coordinate_payload,
)
from athenaeum.entity_index_cache import entity_index_for_uid
from athenaeum.entity_rename import resolve_rename_target
from athenaeum.merge_drop_guard import (
    AUDIT_BOOKKEEPING_KEYS,
    LIFECYCLE_KEYS,
    PAGE_TIMESTAMP_KEYS,
    PROVENANCE_KEYS,
    dropped_fields,
    fold_drops,
    is_empty,
    value_key,
)
from athenaeum.models import has_unreadable_frontmatter, parse_frontmatter
from athenaeum.pending_merges import (
    PendingMerge,
    find_identity_pages,
    parse_pending_merges_text,
    resolve_source_path,
    resolve_target_page,
)
from athenaeum.prompt_safety import data_only_clause, defang_tag, fence_untrusted
from athenaeum.triage_kinds import (
    KIND_COORDINATE,
    KIND_MERGE,
    KIND_QUESTION_CONTRADICTION,
    KIND_QUESTION_DIRECTION,
    KIND_QUESTION_FOLD,
    KIND_QUESTION_SHORT_NAME,
    KIND_QUESTION_WIDEN,
    answer_class,
    item_kind,
)
from athenaeum.triage_recommendations import (
    CONFIDENCE_BANDS,
    CONFIDENCE_LOW,
    CONFIDENCE_MEDIUM,
    MAX_VALUE_CHARS,
    PageMap,
    TriageDecline,
    TriageEvidence,
    TriageRecommendation,
    find_page,
    reason_code,
)
from athenaeum.verdict_effects import fold_canonical_id
from athenaeum.verdicts import page_id_for_path

if TYPE_CHECKING:
    from athenaeum.models import EntityIndex
    from athenaeum.storage import StorageFacade

#: The most of one page a model is shown. A page over either length is cut.
MAX_FRONTMATTER_CHARS = 4000
MAX_BODY_CHARS = 8000
#: The most of an item's own text a model is shown.
MAX_QUESTION_CHARS = 8000

# Why an item is declined before any model reads it.
DECLINE_NOT_ELIGIBLE = "not-eligible"
DECLINE_NO_PAGE = "no-live-page"
DECLINE_PAGE_MISSING = "page-missing"
DECLINE_PAGE_UNREADABLE = "page-unreadable"
DECLINE_PAGE_AMBIGUOUS = "page-ambiguous"
DECLINE_PAGE_NOT_IN_WIKI = "page-not-in-wiki"
DECLINE_PAGE_SENSITIVE = "page-sensitive"
DECLINE_SOURCES_CUT = "sources-cut"
DECLINE_PROPOSAL_GONE = "proposal-gone"
# Why a reply is declined.
DECLINE_REPLY_UNREADABLE = "reply-unreadable"
DECLINE_NOT_AN_ANSWER = "not-an-allowed-answer"
DECLINE_ACCEPT_LOSS = "accept-loss-not-recommended"
DECLINE_FOLD_DROPS_VALUES = "fold-drops-values"
DECLINE_FOLD_NO_FRONTMATTER = "fold-page-has-no-frontmatter"
DECLINE_FOLD_NO_BODY = "fold-page-has-no-body"
DECLINE_FOLD_NO_TARGET = "fold-target-missing"
#: The researcher itself declined, and gave no reason code.
DECLINE_BY_RESEARCHER = "not-enough-evidence"

#: What an answer to an item may be, when it is not only one of ``allowed``.
FORM_LISTED = "listed"
FORM_COORDINATE = "coordinate"
FORM_PAGE_UID = "page-uid"
FORM_FREE_TEXT = "free-text"

_FORM_TEXT = {
    FORM_LISTED: "Answer with exactly one of these.",
    FORM_COORDINATE: (
        "Answer with exactly one of these, or with a JSON object as text: "
        '{"answers": [{"pair": "<pair>", "dimensions": {"<dimension>": '
        '{"<page id>": <value>}}}]}, with one entry for every pair.'
    ),
    FORM_PAGE_UID: "Answer with exactly one of these, or with the uid of one of the pages.",
    FORM_FREE_TEXT: "The answer is free text.",
}

_QUESTION_TAG = "item_question"
_ANSWERS_TAG = "item_answers"
_ID_TAG = "page_id"
_FRONTMATTER_TAG = "page_frontmatter"
_BODY_TAG = "page_body"
_TAGS = (_QUESTION_TAG, _ANSWERS_TAG, _ID_TAG, _FRONTMATTER_TAG, _BODY_TAG)

_OFFERED_TYPES = frozenset({"merge", "question", "coordinate"})

#: Frontmatter that differs between any two pages, or was written by the engine
#: about the page itself, so a difference in it says nothing about the question.
_NOT_A_DIFFERENCE = (
    AUDIT_BOOKKEEPING_KEYS
    | LIFECYCLE_KEYS
    | PAGE_TIMESTAMP_KEYS
    | PROVENANCE_KEYS
    | {"uid", "name", "aliases", "description", "source", "field_sources"}
)

_UNREADABLE = (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal)


@dataclass(frozen=True)
class EvidencePage:
    """One live page an item names.

    ``frontmatter`` and ``body`` are what a model may be shown, and ``cut`` says
    either is not whole. ``text`` is the whole file, for checking a quote.
    """

    id: str
    uid: str
    name: str
    frontmatter: str
    body: str
    cut: bool
    text: str = field(repr=False)
    meta: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True)
class ItemEvidence:
    """One item, ready to be read: its question, its answers and its pages.

    ``allowed`` are the answers accepted as written; ``form`` says what else is.
    ``refused`` maps an allowed answer to why it is never recommended here.
    """

    item: Mapping[str, Any] = field(repr=False)
    kind: str
    question: str
    allowed: tuple[str, ...]
    form: str
    pages: tuple[EvidencePage, ...]
    question_cut: bool = False
    refused: Mapping[str, str] = field(default_factory=dict)

    @property
    def basis(self) -> tuple[str, ...]:
        """The id of every page, which any recommendation rests on."""
        return tuple(page.id for page in self.pages)

    @property
    def cut(self) -> bool:
        return self.question_cut or any(page.cut for page in self.pages)


class _Declined(Exception):
    """Ends a collection with a reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Pages:
    """The live pages of one item, each found as the code that applies an answer does."""

    def __init__(self, store: StorageFacade, pages: PageMap | None) -> None:
        self._store = store
        self._map = pages or PageMap(store)
        self.found: dict[str, EvidencePage] = {}

    def path_of(self, name: str) -> Path | None:
        """Where the wiki page named *name* is, or ``None`` when it is not there."""
        if name not in self._map.names():
            return None
        try:
            return resolve_source_path(name, store=self._store)
        except storage.AccessDenied:
            raise
        except _UNREADABLE:
            return None

    def _names_of(self, page_id: str) -> list[str]:
        """Every wiki file the appliers could take for *page_id*.

        Hidden files count, as they do for the coordinate applier: one that
        shares a page's id makes the id ambiguous.
        """
        live = [n for n in self._map.names() if page_id_for_path(Path(n)) == page_id]
        path = self.path_of(live[0]) if live else None
        if path is None:
            return []
        if not self._map.all_names:
            listed = storage.dir_view(path.parent).pages.list(hidden=True)
            self._map.all_names.extend(meta.key.name for meta in listed)
        return [
            name
            for name in self._map.all_names
            if not name.startswith("_") and page_id_for_path(Path(name)) == page_id
        ]

    def by_id(self, page_id: str) -> EvidencePage:
        """The page known as *page_id*; declines when it is not one live page."""
        if page_id in self.found:
            return self.found[page_id]
        names = self._names_of(page_id)
        # An id is a shortened slug. The appliers do not all take the same file
        # when two share one, so neither may be the page that is meant.
        if len(names) > 1:
            raise _Declined(DECLINE_PAGE_AMBIGUOUS)
        page = find_page(self._store, page_id, pages=self._map) if names else None
        if page is None:
            raise _Declined(DECLINE_PAGE_MISSING)
        if has_unreadable_frontmatter(page.text):
            raise _Declined(DECLINE_PAGE_UNREADABLE)
        meta, body = parse_frontmatter(page.text)
        # The comparator puts no such page before a model either.
        if is_pii_flagged(meta):
            raise _Declined(DECLINE_PAGE_SENSITIVE)
        frontmatter = page.text[: len(page.text) - len(body)]
        self.found[page_id] = EvidencePage(
            id=page_id,
            uid=page.uid,
            name=names[0],
            frontmatter=frontmatter[:MAX_FRONTMATTER_CHARS],
            body=body[:MAX_BODY_CHARS],
            cut=len(frontmatter) > MAX_FRONTMATTER_CHARS or len(body) > MAX_BODY_CHARS,
            text=page.text,
            meta=meta,
        )
        return self.found[page_id]

    def by_path(self, path: Path) -> EvidencePage:
        """The page at *path*, which must be a page of the wiki itself."""
        if self.path_of(path.name) != path:
            raise _Declined(DECLINE_PAGE_NOT_IN_WIKI)
        return self.by_id(page_id_for_path(Path(path.name)))

    def by_source(self, source: str) -> EvidencePage:
        """The page a recorded *source* names, looked for in this store only."""
        try:
            named = Path(source)
            if named.is_absolute() and not storage.owns_path(self._store, named):
                # Recorded in another copy of the store: only the name counts.
                named = Path(named.name)
            path = resolve_source_path(str(named), store=self._store)
        except storage.AccessDenied:
            raise
        except _UNREADABLE:
            raise _Declined(DECLINE_PAGE_UNREADABLE) from None
        if path is None:
            raise _Declined(DECLINE_PAGE_MISSING)
        return self.by_path(path)


def _proposals(store: StorageFacade) -> list[PendingMerge]:
    """The merge proposals in the queue of *store*."""
    try:
        text = queue_file.read_from(store.queue, "_pending_merges.md") or ""
    except storage.AccessDenied:
        raise
    except _UNREADABLE:
        return []
    return parse_pending_merges_text(text.replace("\r\n", "\n").replace("\r", "\n"))


def _fold_refusal(folded: Sequence[EvidencePage], dropped: bool) -> str:
    """Why approving a fold of these pages is never recommended, or ``""``."""
    for page in folded:
        if not page.meta:
            return DECLINE_FOLD_NO_FRONTMATTER
        if not parse_frontmatter(page.text)[1].strip():
            return DECLINE_FOLD_NO_BODY
    return DECLINE_FOLD_DROPS_VALUES if dropped else ""


def _collect_merge(
    item: Mapping[str, Any], payload: Mapping[str, Any], store: StorageFacade, pages: _Pages
) -> dict[str, str]:
    """Collect a merge proposal's pages; returns the answers refused for it."""
    if payload.get("sources_omitted"):
        raise _Declined(DECLINE_SOURCES_CUT)
    proposal = next((p for p in _proposals(store) if p.id == item.get("id")), None)
    if proposal is None or proposal.resolved:
        raise _Declined(DECLINE_PROPOSAL_GONE)
    if len(proposal.sources) != len(payload.get("sources") or []):
        raise _Declined(DECLINE_SOURCES_CUT)
    sources = [pages.by_source(source) for source in proposal.sources]
    if not sources:
        raise _Declined(DECLINE_NO_PAGE)
    if proposal.write_kind != "fold-into-existing":
        return {}  # it writes a new page and leaves every source
    target_path = resolve_target_page(proposal.merge_target_name, store)
    if target_path is None:
        return {"approve": DECLINE_FOLD_NO_TARGET}
    target = pages.by_path(target_path)
    # The guard reads the paths it is given, so it is given this store's.
    resolved = [str(pages.path_of(page.name)) for page in sources]
    dropped = fold_drops(proposal, str(target_path), resolved)
    refusal = _fold_refusal([target, *sources], bool(dropped))
    return {"approve": refusal} if refusal else {}


def _collect_fold(payload: Mapping[str, Any], pages: _Pages, ids: list[str]) -> dict[str, str]:
    """Collect a fold question's pair; the applier drafts the canonical page as it is."""
    pair = [pages.by_id(page_id) for page_id in ids]
    canonical_id = fold_canonical_id(str(payload.get("description") or "")) or ids[0]
    kept = pair[0] if canonical_id == ids[0] else pair[1]
    dropped = dropped_fields(kept.meta, [page.meta for page in pair if page is not kept])
    refusal = _fold_refusal(pair, bool(dropped))
    return {"approve": refusal} if refusal else {}


def _collect_widen(payload: Mapping[str, Any], store: StorageFacade, pages: _Pages) -> None:
    """The canonical page, and every page of the proposal the question came from."""
    raised = str(payload.get("source") or "") == AGENT_RAISED
    description = "" if raised else str(payload.get("description") or "")
    proposal = next(
        (p for p in _proposals(store) if f"(proposal {p.id})" in description), None
    )
    if proposal is None:
        raise _Declined(DECLINE_PROPOSAL_GONE)
    for source in (str(payload.get("source") or ""), *proposal.sources):
        pages.by_source(source)


def _collect_named(
    payload: Mapping[str, Any],
    store: StorageFacade,
    pages: _Pages,
    indexes: list[EntityIndex],
) -> None:
    """The pages that carry the name an item is about."""
    name = str(payload.get("entity") or "").strip()
    if not name:
        return
    paths = find_identity_pages(name, store)
    if not indexes:
        # The index the short-name applier finds an answered uid in.
        reader = store.content_reader()
        indexes.append(entity_index_for_uid(store, name, reader=reader))
    if entry := indexes[0].lookup(name):
        paths.append(entry.path)
    for path in paths:
        pages.by_path(path)


def _names_a_page(source: str) -> bool:
    """Whether a question's *source* is written as a wiki page, not a raw note."""
    named = Path(source)
    return named.suffix == ".md" and (len(named.parts) == 1 or named.parent.name == "wiki")


def _collect_pages(
    item: Mapping[str, Any],
    kind: str,
    store: StorageFacade,
    pages: _Pages,
    indexes: list[EntityIndex],
) -> dict[str, str]:
    payload = item.get("payload")
    if not isinstance(payload, Mapping):
        raise _Declined(DECLINE_NO_PAGE)
    if kind == KIND_MERGE:
        return _collect_merge(item, payload, store, pages)
    if kind == KIND_COORDINATE:
        for member in payload.get("members") or []:
            ids = str(member.get("pair") or "").split("+", 1)
            for page_id in ids if len(ids) == 2 and all(ids) else [""]:
                pages.by_id(page_id)
        return {}
    source = str(payload.get("source") or "")
    if source.startswith("comparator:"):
        ids = pair_ids(source, str(payload.get("description") or ""))
        if len(ids) != 2 or not all(ids):
            raise _Declined(DECLINE_PAGE_MISSING)
        if kind == KIND_QUESTION_FOLD:
            return _collect_fold(payload, pages, ids)
        for page_id in ids:
            pages.by_id(page_id)
        return {}
    if kind == KIND_QUESTION_WIDEN:
        _collect_widen(payload, store, pages)
        return {}
    if kind != KIND_QUESTION_SHORT_NAME and _names_a_page(source):
        pages.by_source(source)
    _collect_named(payload, store, pages, indexes)
    return {}


def _answers(item: Mapping[str, Any], kind: str) -> tuple[tuple[str, ...], str]:
    """``(allowed, form)``: the literal answers *item* accepts, and what else."""
    if kind == KIND_COORDINATE:
        return (DISMISS_VERDICT,), FORM_COORDINATE
    if kind == KIND_QUESTION_SHORT_NAME:
        return (DISMISS_VERDICT,), FORM_PAGE_UID
    schema = response_schema_for_item(dict(item))
    if offered := (schema["properties"].get("verdict") or {}).get("enum"):
        return tuple(v for v in offered if v != ACCEPT_LOSS_VERDICT), FORM_LISTED
    # These questions publish no list, though the applier reads a closed one.
    # Which of the wordings a question takes is asked of that same reading.
    wordings = {
        KIND_QUESTION_CONTRADICTION: ("no conflict", "A supersedes B", "B supersedes A"),
        KIND_QUESTION_DIRECTION: ("no conflict", "A", "B", "yes"),
        KIND_QUESTION_FOLD: ("approve", "reject"),
    }.get(kind, ())
    allowed = tuple(value for value in wordings if answer_class(item, value) is not None)
    return allowed, FORM_LISTED if allowed else FORM_FREE_TEXT


def _question_text(item: Mapping[str, Any]) -> str:
    payload = item.get("payload")
    given = payload if isinstance(payload, Mapping) else {}
    parts = [
        str(part or "").strip()
        for part in (
            item.get("summary"),
            given.get("question"),
            given.get("description"),
            given.get("rationale"),
        )
    ]
    # A summary usually repeats the question it was made from.
    kept = [p for n, p in enumerate(parts) if p and not any(p in seen for seen in parts[:n])]
    return "\n\n".join(kept)


def collect_evidence(
    item: Mapping[str, Any],
    store: StorageFacade,
    *,
    pages: PageMap | None = None,
    indexes: list[EntityIndex] | None = None,
) -> ItemEvidence | TriageDecline:
    """Everything a researcher may read about *item*, or why it may read nothing.

    *item* is one entry of :func:`athenaeum.decisions.list_pending_decisions`.
    Only a competence-routed merge, question or coordinate item is collected.
    *pages* is a page listing, and *indexes* a one-element cache of the entity
    index, that a caller shares between the items of a pass.

    A decline's basis names the pages that were read before it.
    """
    item_type = str(item.get("type") or "")
    kind = item_kind(item)
    routing = str(item.get("routing") or routing_for(item_type))
    if routing != ROUTING_COMPETENCE or item_type not in _OFFERED_TYPES or kind is None:
        return TriageDecline(DECLINE_NOT_ELIGIBLE)
    found = _Pages(store, pages)
    try:
        refused = _collect_pages(item, kind, store, found, [] if indexes is None else indexes)
        if not found.found:
            raise _Declined(DECLINE_NO_PAGE)
    except _Declined as declined:
        return TriageDecline(declined.reason, basis=tuple(found.found))
    question = _question_text(item)
    allowed, form = _answers(item, kind)
    return ItemEvidence(
        item=item,
        kind=kind,
        question=question[:MAX_QUESTION_CHARS],
        allowed=allowed,
        form=form,
        pages=tuple(found.found.values()),
        question_cut=len(question) > MAX_QUESTION_CHARS,
        refused=refused,
    )


def _fenced(text: str, tag: str) -> str:
    """*text* as data in a *tag* fence, unable to close or open any fence used here."""
    for other in _TAGS:
        text = defang_tag(text, other)
    return fence_untrusted(text, tag=tag, max_chars=len(text))


def render_evidence(evidence: ItemEvidence) -> str:
    """*evidence* as prompt text. Nothing the store holds stands outside a fence."""
    parts = [
        data_only_clause(*_TAGS),
        "The question:",
        _fenced(evidence.question, _QUESTION_TAG),
        _FORM_TEXT[evidence.form],
    ]
    if evidence.allowed:
        # A widen question's answers are values taken from its pages.
        parts.append(
            _fenced(json.dumps(evidence.allowed, ensure_ascii=False), _ANSWERS_TAG)
        )
    for number, page in enumerate(evidence.pages, start=1):
        cut = " (cut short)" if page.cut else ""
        parts += [
            f"Page {number} of {len(evidence.pages)}{cut}:",
            _fenced(page.id, _ID_TAG),
            _fenced(page.frontmatter, _FRONTMATTER_TAG),
            _fenced(page.body, _BODY_TAG),
        ]
    return "\n".join(parts)


def evidence_shape() -> dict[str, Any]:
    """What, beside the item itself, decides how an item is put to a model.

    Part of a researcher's version (athenaeum#4360).
    """
    return {
        "limits": [MAX_FRONTMATTER_CHARS, MAX_BODY_CHARS, MAX_QUESTION_CHARS],
        "forms": _FORM_TEXT,
        "tags": _TAGS,
    }


def _pages_differ(pages: Sequence[EvidencePage]) -> bool:
    """Whether two pages hold different values for one field of their content."""
    seen: dict[str, str] = {}
    for page in pages:
        for key, value in page.meta.items():
            if key in _NOT_A_DIFFERENCE or is_empty(value):
                continue
            if seen.setdefault(key, value_key(value)) != value_key(value):
                return True
    return False


def _answer_refusal(
    evidence: ItemEvidence,
    value: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    indexes: list[EntityIndex] | None,
) -> str:
    """Why *value* is not recommended as the answer, or ``""``."""
    if evidence.kind == KIND_MERGE and value.strip().lower() == ACCEPT_LOSS_VERDICT:
        return DECLINE_ACCEPT_LOSS
    if value in evidence.allowed:
        return evidence.refused.get(value, "")
    if evidence.form == FORM_FREE_TEXT:
        return ""
    if evidence.form == FORM_COORDINATE and _is_coordinate_answer(evidence, value, config):
        return ""
    if evidence.form == FORM_PAGE_UID:
        # Only a page that was read, and that the applier finds by this uid.
        page = next((p for p in evidence.pages if p.uid and p.uid == value), None)
        path = resolve_rename_target(store, value, indexes=indexes) if page else None
        if page is not None and path is not None and path.name == page.name:
            return ""
    return DECLINE_NOT_AN_ANSWER


def _is_coordinate_answer(
    evidence: ItemEvidence, value: str, config: dict[str, Any] | None
) -> bool:
    """Whether *value* supplies writable coordinates for every pair of the item."""
    try:
        payload = json.loads(value)
    except ValueError:
        return False
    if validate_coordinate_payload(payload) or answer_class(
        evidence.item, value, config=config
    ) is None:
        return False
    # An answer closes the whole item, so one that skips a pair loses it.
    asked = [str(m["pair"]) for m in evidence.item["payload"]["members"]]
    return sorted(entry["pair"] for entry in payload["answers"]) == sorted(set(asked))


def check_reply(
    evidence: ItemEvidence,
    reply: object,
    store: StorageFacade,
    *,
    ref: str = "",
    config: dict[str, Any] | None = None,
    indexes: list[EntityIndex] | None = None,
) -> TriageRecommendation | TriageDecline:
    """*reply* as a recommendation on the item of *evidence*, or a decline.

    *reply* is a mapping, or JSON text of one: either ``{"decline": <reason
    code>}``, or ``value``, ``confidence`` (a band), ``rationale`` and
    ``evidence``, a list of ``{"page": <page id>, "quote": <text>}``.

    The value is taken as written or not at all. A quote that is not exact text
    of the page it names is dropped. The confidence can only be lowered: to
    ``medium`` when the researcher was shown a cut text, and to ``low`` when no
    quote is left and the pages differ in no field.
    """
    if isinstance(reply, str):
        try:
            reply = json.loads(reply)
        except ValueError:
            reply = None

    def declined(reason: str) -> TriageDecline:
        return TriageDecline(reason, basis=evidence.basis)

    if not isinstance(reply, Mapping):
        return declined(DECLINE_REPLY_UNREADABLE)
    if "decline" in reply:
        given = reply["decline"]
        return declined(
            reason_code(given) if isinstance(given, str) and given else DECLINE_BY_RESEARCHER
        )
    value, confidence = reply.get("value"), reply.get("confidence")
    rationale, quoted = reply.get("rationale", ""), reply.get("evidence", [])
    if (
        not isinstance(value, str)
        or not isinstance(confidence, str)
        or confidence not in CONFIDENCE_BANDS
        or not isinstance(rationale, str)
        or not isinstance(quoted, list)
    ):
        return declined(DECLINE_REPLY_UNREADABLE)
    if not value.strip() or len(value) > MAX_VALUE_CHARS:
        return declined(DECLINE_NOT_AN_ANSWER)
    if refusal := _answer_refusal(evidence, value, store, config, indexes):
        return declined(refusal)

    text_of = {page.id: page.text for page in evidence.pages}
    quotes = tuple(
        TriageEvidence(page=entry["page"], quote=entry["quote"])
        for entry in quoted
        if isinstance(entry, Mapping)
        and isinstance(entry.get("page"), str)
        and isinstance(entry.get("quote"), str)
        and re.search(r"\w", entry["quote"])
        and entry["quote"] in text_of.get(entry["page"], "")
    )
    if evidence.cut and confidence != CONFIDENCE_LOW:
        confidence = CONFIDENCE_MEDIUM
    if not quotes and not _pages_differ(evidence.pages):
        confidence = CONFIDENCE_LOW
    return TriageRecommendation(
        value=value,
        confidence=confidence,
        rationale=rationale,
        evidence=quotes,
        basis=evidence.basis,
        ref=ref,
    )


__all__ = [
    "EvidencePage",
    "FORM_COORDINATE",
    "FORM_FREE_TEXT",
    "FORM_LISTED",
    "FORM_PAGE_UID",
    "ItemEvidence",
    "MAX_BODY_CHARS",
    "MAX_FRONTMATTER_CHARS",
    "MAX_QUESTION_CHARS",
    "check_reply",
    "collect_evidence",
    "evidence_shape",
    "render_evidence",
]
