# SPDX-License-Identifier: Apache-2.0
"""Decide about the flagged values pages already have, and report held writes (athenaeum#4002).

:func:`scrub_page` is the backfill of the compile scrubber (athenaeum#4003): it takes email
addresses and phone numbers off pages compiled before the check before a write, asks no
model, and leaves what a person said is not private.

``athenaeum privacy settle`` and ``athenaeum privacy holds`` are built on this module. A
page written before the privacy rules keeps its values, and the check before a write lets
them stay there; but the page cannot be renamed, split or merged into another until
somebody decided about them. :func:`undecided` counts them without writing anything or
asking a model, and :func:`settle_page` has the librarian decide, as a compile does.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from athenaeum import contact_patterns, pii
from athenaeum.config_core import ConfigFileError
from athenaeum.models import parse_frontmatter, render_frontmatter, resolve_page_type
from athenaeum.pii_attribution import (
    AttributionContext,
    build_attribution_context,
    recorded_value_key,
    scrub_compiled_contact_tokens,
)
from athenaeum.privacy_decide import UndecidedText, flagged_fields, settle_note, settle_text
from athenaeum.privacy_rules import active_rules, default_rule, own_rules
from athenaeum.storage import (
    ANY_PAGE,
    BY_ALLOWLIST,
    BY_OPERATOR,
    DEFAULT_ADAPTER_NAME,
    OUTCOME_CLEAR,
    READ_ERRORS,
    ClearsUnreadable,
    ConflictError,
    Held,
    HeldPublicWrite,
    NotFoundError,
    StorageFacade,
    allowed_values,
    clear_page_ref,
    flagged_spans,
    read_clears,
    rule_revision,
)

__all__ = [
    "ADDRESSES",
    "PageValues",
    "SETTLED",
    "Scrub",
    "UNDECIDED",
    "grouped_holds",
    "pages_named",
    "pages_to_settle",
    "plan_scrub",
    "said_not_private",
    "scrub_page",
    "settle_fields",
    "settle_page",
    "undecided",
]

log = logging.getLogger(__name__)

SETTLED = "settled"
UNDECIDED = "undecided"
#: What leaves a page as it is until the next run.
_NOT_NOW = (*READ_ERRORS, UndecidedText, HeldPublicWrite, NotFoundError)


@dataclass(frozen=True)
class PageValues:
    """A page with values nobody has decided about. ``shown`` is its name in a report."""

    name: str
    ref: str
    shown: str
    held: tuple[Held, ...]

    @property
    def count(self) -> int:
        return sum(h.count for h in self.held)


def _read(store: StorageFacade, name: str) -> bytes | None:
    try:
        return store.pages.read(name, location=DEFAULT_ADAPTER_NAME)
    except NotFoundError:
        return None


def _page_ref(name: str, data: bytes) -> str:
    meta, _ = parse_frontmatter(data.decode("utf-8", "replace"))
    uid = meta.get("uid") if isinstance(meta, dict) else None
    return clear_page_ref(uid, name.rpartition("/")[2].removesuffix(".md"))


def undecided(store: StorageFacade, name: str) -> PageValues | None:
    """What on the page *name* of the wiki nobody has decided about; ``None`` for nothing.

    The answer of the check before a write, for a page of that text under a new name.
    """
    data = _read(store, name)
    if data is None:
        return None
    shown, held = store.undecided_values(name, data)
    return PageValues(name, _page_ref(name, data), shown, held) if held else None


def pages_named(store: StorageFacade, ref: str | None) -> Iterator[str]:
    """The file names of the wiki's pages: all, or those whose uid or file name is *ref*."""
    for listed in store.pages.list(location=DEFAULT_ADAPTER_NAME):
        name = listed.meta.key.name
        if ref is not None:
            data = _read(store, name)
            stem = name.rpartition("/")[2].removesuffix(".md")
            if data is None or ref.removesuffix(".md") not in (_page_ref(name, data), stem):
                continue
        yield name


def pages_to_settle(store: StorageFacade, names: Iterable[str]) -> Iterator[PageValues]:
    """Those of the pages *names* that have undecided values."""
    labels: dict[str, str] | None = None
    for name in names:
        found = undecided(store, name)
        if found is None:
            continue
        if found.ref.startswith("name:"):
            labels = nameless_pages(store) if labels is None else labels
            found = replace(found, shown=labels.get(name, NAMELESS_GONE))
        yield found


# -- a page without a uid, in what a command prints --------------------------------------

#: A page without a uid that is not among the wiki's pages now.
NAMELESS_GONE = "a page without a uid (no longer in the wiki)"


def nameless_label(place: int) -> str:
    """What a command calls the page without a uid that is number *place* by file name."""
    return f"a page without a uid (number {place} of the wiki's pages by file name)"


def listed_pages(store: StorageFacade) -> list[str]:
    """The wiki's pages by file name, without the lists and logs kept beside them."""
    return sorted(
        name
        for name in pages_named(store, None)
        if not any(part.startswith("_") for part in name.split("/"))
    )


def nameless_pages(store: StorageFacade) -> dict[str, str]:
    """``{file name: what it is called}`` for every page without a uid. Its file name may be
    a value, so no command prints it."""
    found: dict[str, str] = {}
    for place, name in enumerate(listed_pages(store), start=1):
        data = _read(store, name)
        if data is not None and _page_ref(name, data).startswith("name:"):
            found[name] = nameless_label(place)
    return found


def called(ref: str, labels: Mapping[str, str], otherwise: str = "") -> str:
    """What a command prints for the page a row names *ref*: *otherwise* (or *ref*) for a
    page with a uid, never the file name of one without. *labels*: :func:`nameless_pages`."""
    if not ref.startswith("name:"):
        return otherwise or ref
    stem = ref.removeprefix("name:")
    for name, label in labels.items():
        if name.rpartition("/")[2].removesuffix(".md") == stem:
            return label
    return NAMELESS_GONE


def without_names(text: str, labels: Mapping[str, str]) -> str:
    """*text* with every page of *labels* (:func:`nameless_pages`) called by its label."""
    spellings: dict[str, str] = {}
    for name, label in labels.items():
        stem = name.rpartition("/")[2].removesuffix(".md")
        for spelled in (f"wiki/{name}", name, f"name:{stem}"):
            spellings.setdefault(spelled, label)
    for spelled in sorted(spellings, key=len, reverse=True):
        text = text.replace(spelled, spellings[spelled])
    return text


def settle_page(store: StorageFacade, page: PageValues, context: AttributionContext) -> str:
    """Have the librarian decide about *page*'s values; :data:`SETTLED` or :data:`UNDECIDED`.

    Call it inside :func:`~athenaeum.privacy_decide.deciding`. A pointer replaces a value
    that is matched, and one the model is not sure about. When it does not answer, the page
    is left as it is.
    """
    found = store.pages.meta(page.name, location=DEFAULT_ADAPTER_NAME)
    data = _read(store, page.name)
    if found is None or data is None:
        return SETTLED
    try:
        text = data.decode("utf-8")
        meta, body = parse_frontmatter(text)
        settled = settle_text(
            body,
            page=page.ref,
            page_type=resolve_page_type(meta) or None,
            page_name=str(meta.get("name") or "") or None,
            source_ref=f"wiki/{page.name}",
            context=context,
            need_answer=True,
        )
        if settled.text != body:
            new = text[: len(text) - len(body)] + settled.text
            store.pages.put(
                page.name,
                new.encode("utf-8"),
                expect=found.version,
                location=DEFAULT_ADAPTER_NAME,
            )
    except (UndecidedText, HeldPublicWrite, ConflictError, UnicodeDecodeError) as exc:
        log.warning("privacy: page %s is left as it is (%s)", page.shown, type(exc).__name__)
        return UNDECIDED
    return UNDECIDED if undecided(store, page.name) else SETTLED


# ---------------------------------------------------------------------------
# The fields of pages that are there (athenaeum#4561)
# ---------------------------------------------------------------------------


def settle_fields(store: StorageFacade, config: dict[str, Any] | None) -> int:
    """Settle the flagged values in the frontmatter fields of every page of the wiki, as those
    a new note brings; how many pages were written.

    Call it inside :func:`~athenaeum.privacy_decide.deciding`. A value on record as public
    stays. Nothing for a store without privacy rules of its own. A page that cannot be read or
    written now is left for the next run.
    """
    if not own_rules(config):
        return 0
    context = functools.cache(lambda: build_attribution_context(store, config))
    written = left = 0
    for name in listed_pages(store):
        try:
            written += _settle_fields_of(store, name, config, context)
        except ConfigFileError:
            raise
        except _NOT_NOW as exc:
            left += 1
            log.debug("privacy: fields of a page are left (%s)", type(exc).__name__)
    if left:
        log.warning("privacy: the fields of %d page(s) could not be settled this time", left)
    return written


def _settle_fields_of(
    store: StorageFacade,
    name: str,
    config: dict[str, Any] | None,
    context: Callable[[], AttributionContext],
) -> bool:
    found = store.pages.meta(name, location=DEFAULT_ADAPTER_NAME)
    data = _read(store, name)
    if found is None or data is None:
        return False
    text = data.decode("utf-8")
    meta, body = parse_frontmatter(text)
    page_type = resolve_page_type(meta) or None
    if not flagged_fields(meta, page_type, config):
        return False
    changed, _ = settle_note(
        meta,
        "",
        store=store,
        page=_page_ref(name, data),
        page_type=page_type,
        page_name=str(meta.get("name") or "") or None,
        source_ref=f"wiki/{name}",
        context=context,
    )
    if changed == meta:
        return False
    head = text[: len(text) - len(body)]
    gap = head[len(head.rstrip("\n")) + 1 :]
    store.pages.put(
        name,
        (render_frontmatter(changed) + gap + body).encode("utf-8"),
        expect=found.version,
        location=DEFAULT_ADAPTER_NAME,
    )
    return True


# ---------------------------------------------------------------------------
# The scrubber as a backfill (athenaeum#4003)
# ---------------------------------------------------------------------------

#: The fields of the values the scrubber takes out.
ADDRESSES = ("emails", "phones")


@dataclass(frozen=True)
class Scrub:
    """What the scrubber would take off one page. It holds places, not values."""

    name: str
    ref: str
    shown: str
    #: ``(start, end, field)`` in the body.
    spans: tuple[tuple[int, int, str], ...] = ()
    #: Values a setting stores nowhere: they are left, so that nothing is lost.
    nowhere: int = 0
    #: Why the page is left as it is, in place of anything above.
    left: str = ""
    #: The version of the page the places were found in.
    version: str = ""
    #: The page has no uid, so nothing can be recorded for it: left alone, not failed.
    no_uid: bool = False


def refused_to_caller(store: StorageFacade) -> str:
    """What this caller is refused when it asks for the recorded decisions; ``""`` when it
    is not refused. A damaged record is not a refusal."""
    try:
        read_clears(store)
    except ClearsUnreadable as exc:
        return str(exc) if "AccessDenied" in str(exc) else ""
    return ""


def said_not_private(store: StorageFacade, config: dict[str, Any]) -> Callable[[str, str], bool]:
    """Whether a value may stay on a page: ``(page ref, value) -> bool``.

    What a person said: an answer, the allowlist, a "not PII" verdict. Reads only.

    Raises:
        ClearsUnreadable: the recorded decisions, the key they are recorded under, or an
            entry of the allowlist cannot be read. Nothing may be taken off a page then.
    """
    clears = read_clears(store)
    allowed = allowed_values(store)
    if allowed.unusable:
        raise ClearsUnreadable(f"{allowed.unusable} entry(ies) of the allowlist cannot be used")
    rows = list(clears)
    recorded = bool(rows) or clears.unsealed > 0
    key = recorded_value_key(store, config) if recorded else None
    if recorded and key is None:
        raise ClearsUnreadable("the key of the recorded decisions cannot be read")
    norm = contact_patterns.normalize_identifier
    pairs = {(page, norm(value)) for page, value in allowed.pairs}
    revs = {rule.name: rule_revision(rule) for rule in active_rules(config)}

    names = set(revs) | {row.rule for row in rows}

    def kept(page: str, value: str) -> bool:
        hashed = key.of(value) if key is not None else None
        # A person who took a clear back for this page outranks the allowlist.
        if hashed is not None and any(clears.kept_private(page, n, hashed) for n in names):
            return False
        if pii.allowlist_matches(value, list(allowed.patterns)):
            return True
        if (ANY_PAGE, norm(value)) in pairs or (page, norm(value)) in pairs:
            return True
        for row in rows:
            # A row of the allowlist counts only while its entry does, which is seen above.
            if row.key != hashed or row.page not in (page, ANY_PAGE) or row.by == BY_ALLOWLIST:
                continue
            # A person's clear holds whatever became of the rule it was given under.
            if row.by == BY_OPERATOR and row.outcome == OUTCOME_CLEAR:
                return True
            if clears.standing(page, row.rule, hashed, revs.get(row.rule, "")) is not None:
                return True
        return False

    return kept


def plan_scrub(
    store: StorageFacade,
    name: str,
    config: dict[str, Any],
    kept: Callable[[str, str], bool],
    place: int,
) -> Scrub | None:
    """What the scrubber would take off the page *name*; ``None`` for nothing.

    Pointers, the page's own name, and what may stay (*kept*) are not touched. Writes
    nothing. A page without a uid goes by *place*, its number in the sorted list of pages:
    its file name may be a value.
    """
    # The version first: a change in between then makes the write stop.
    at = store.pages.meta(name, location=DEFAULT_ADAPTER_NAME)
    data = _read(store, name)
    if at is None or data is None:
        return None
    ref = _page_ref(name, data)
    if ref.startswith("name:"):
        shown = nameless_label(place)
    else:
        shown = store.undecided_values(name, data)[0]
    try:
        meta, body = parse_frontmatter(data.decode("utf-8"))
    except UnicodeDecodeError:
        return Scrub(name, ref, shown, left="it is not UTF-8 text")
    found = flagged_spans((), body, resolve_page_type(meta) or None, config)
    if found.failed:
        return Scrub(name, ref, shown, left="a detector failed")
    own = set(pii.name_field_pii_values({"name": str(meta.get("name") or "")}))
    spans: list[tuple[int, int, str]] = []
    nowhere = 0
    for span in found.spans:
        value = body[span.start : span.end]
        where = default_rule().field_of(span.detector)
        if where not in ADDRESSES or value in own or kept(ref, value):
            continue
        if span.dropped is not None:
            nowhere += 1
            continue
        spans.append((span.start, span.end, where))
    if not spans and not nowhere:
        return None
    found_in = Scrub(name, ref, shown, tuple(sorted(spans)), nowhere, version=str(at.version))
    if not ref.startswith("name:"):
        return found_in
    why = (
        "it has no uid, so no record can be its own; add a uid to its front matter and run "
        "this again, or use `athenaeum privacy settle`"
    )
    return replace(found_in, left=why, no_uid=True)


def scrub_page(store: StorageFacade, plan: Scrub, context: AttributionContext) -> bool:
    """Take the values of *plan* off its page, filing or parking each; whether it was written.

    :func:`~athenaeum.pii_attribution.scrub_compiled_contact_tokens` does it, as the compile
    used to: every value is recorded off the wiki before the page is written.
    """
    found = store.pages.meta(plan.name, location=DEFAULT_ADAPTER_NAME)
    data = _read(store, plan.name)
    if found is None or data is None or not plan.spans or plan.left:
        return False
    if str(found.version) != plan.version:
        log.warning("privacy: page %s changed and is left as it is", plan.shown)
        return False
    try:
        text = data.decode("utf-8")
        meta, body = parse_frontmatter(text)
        scrubbed, _removed = scrub_compiled_contact_tokens(
            body,
            subject_uid=plan.ref,
            source_ref=f"wiki/{plan.name}",
            context=context,
            target_name=str(meta.get("name") or "") or None,
            target_type=resolve_page_type(meta) or None,
            spans=plan.spans,
        )
        if scrubbed == body:
            return False
        new = text[: len(text) - len(body)] + scrubbed
        store.pages.put(
            plan.name,
            new.encode("utf-8"),
            expect=found.version,
            location=DEFAULT_ADAPTER_NAME,
        )
    except (HeldPublicWrite, ConflictError, UnicodeDecodeError) as exc:
        log.warning("privacy: page %s is left as it is (%s)", plan.shown, type(exc).__name__)
        return False
    return True


def grouped_holds(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The rows of the hold ledger by page, rule and detector: how often, and when last."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        page, rule, detector = (str(row.get(k) or "") for k in ("page", "rule", "detector"))
        group = groups.setdefault(
            (page, rule, detector),
            {"page": page, "rule": rule, "detector": detector, "times": 0},
        )
        group["times"] += 1
        group["count"] = row.get("count")
        group["last"] = str(row.get("at") or "")
        group["writer"] = str(row.get("writer") or "")
    return sorted(groups.values(), key=lambda g: g["last"], reverse=True)
