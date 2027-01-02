# SPDX-License-Identifier: Apache-2.0
"""Names of pages without a flagged value (athenaeum#4000).

A name is the file name too, and stands in the index and in links, where no pointer can. So a
value a privacy rule flags is cut out of the name before a page is made, unless
``wiki/_pii-allowlist.yml`` lists it. The shortened name gets a mark in parentheses, made from
the page's own id: "Ann Reed (3f9ac41d)". It tells nothing of the value, and no other page has
it, so two things never become one page because of the cut. A duplicate can be merged later.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from athenaeum import contact_patterns, pii
from athenaeum.models import RawFile, parse_frontmatter, slugify
from athenaeum.note_rights import ALL_RIGHTS, rights_of
from athenaeum.pii_attribution import AttributionContext, value_key_secret_of
from athenaeum.privacy_decide import awake_rules, flagged_spans, undecided
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    AccessDenied,
    AttributionKeyError,
    ClearsUnreadable,
    ConflictError,
    PrivateStoreAway,
    StorageFacade,
    ValueKey,
    key_is_away,
    key_store_is_away,
    open_value_key,
    private_page_with,
    root_config,
    stored_allowlist,
    stored_key_of,
    whole_page_stores,
)

log = logging.getLogger(__name__)

__all__ = [
    "page_uid",
    "PublicName",
    "may_be_shortened",
    "name_mark",
    "public_line",
    "public_links",
    "public_name",
    "uid_is_not_looked_up",
    "repeatable_id",
    "reset_shortened_names",
    "shortened_names",
    "was_shortened",
    "with_cut_values",
    "without_slugs",
]

_SMALL = r"(?:a|an|and|at|by|for|from|in|is|of|on|or|the|to|via|with)"
#: What is left around a value that was cut: brackets, and small words that led to it.
_AROUND = re.compile(rf"(?:\b{_SMALL}\s+)*[(\[<\"']?\0+[)\]>\"']?", re.IGNORECASE)
_EDGES = r"[\s\-\u2013\u2014:;,.|/&@#()\[\]<>\"'_]"
_START = re.compile(rf"^(?:{_EDGES}|{_SMALL}\b)+", re.IGNORECASE)
_END = re.compile(rf"(?:{_EDGES}|\b{_SMALL})+$", re.IGNORECASE)
_LINK = re.compile(r"\[\[([^\[\]|#]+)")

#: How long a mark is; every name with one ends in it, as does the file name.
_MARK_WIDTH = 8
_MARKED_FILE = re.compile(rf"(?:^|-)[0-9a-f]{{{_MARK_WIDTH}}}\.md$")


_LOCK = threading.Lock()
_COUNT = [0]


@dataclass(frozen=True)
class PublicName:
    """A name a page may have. ``cut`` are the values that were in it and have to be kept,
    ``count`` is how many were left out in all, those a rule discards too, and ``left`` the
    name without its mark."""

    name: str
    cut: tuple[str, ...] = ()
    count: int = 0
    left: str = ""


def name_mark(page_id: str) -> str:
    """The mark a shortened name of the page *page_id* has."""
    for n in range(1000):
        mark = hashlib.sha256(f"shortened\0{page_id}\0{n}".encode()).hexdigest()[:_MARK_WIDTH]
        if not re.search(r"\d{4}", mark) and re.search("[a-f]", mark):  # not like a number
            break
    return mark


def may_be_shortened(file: str) -> bool:
    """Whether the name of a page's *file* ends as one with a mark does."""
    return _MARKED_FILE.search(file) is not None


def was_shortened(name: str, page_id: str) -> bool:
    """Whether *name* is one that lost a value when the page *page_id* was made."""
    words = re.split(r"[^0-9a-z]+", name.casefold())
    return bool(page_id) and name_mark(page_id) in words


def shortened_names() -> int:
    """How many names were shortened since the start of the run."""
    with _LOCK:
        return _COUNT[0]


def reset_shortened_names() -> None:
    with _LOCK:
        _COUNT[0] = 0


def public_name(
    name: str,
    *,
    page_id: str,
    store: StorageFacade,
    config: dict[str, Any] | None,
    page_type: str | None,
    location: str | None = None,
) -> PublicName:
    """*name* without the flagged values in it, for the page *page_id* that is made or renamed.

    Raises:
        UndecidedText: a detector failed.
    """
    left, cut, discarded = _without_values(
        name, store=store, config=config, page_type=page_type, location=location
    )
    if not cut and not discarded:
        return PublicName(name, left=name)
    kind = "page" if page_type in (None, "", "auto-memory") else str(page_type)
    left = _END.sub("", _START.sub("", left)) or f"Unnamed {kind}"
    with _LOCK:
        _COUNT[0] += 1
    count = len(cut) + len(discarded)
    log.info("privacy: %d value(s) left out of the name of a page", count)
    return PublicName(f"{left} ({name_mark(page_id)})", cut, count, left)


def repeatable_id(
    store: StorageFacade, config: dict[str, Any] | None, *about: object
) -> str:
    """An id of 16 characters that is the same each time for what *about* says, such as a note
    and the place of a subject in it. Made with the key of the store, so nobody can check a
    guess of what it was made from.

    Raises:
        UndecidedText: the key cannot be used.
    """
    key = open_value_key(lambda: value_key_secret_of(store, config))
    if key is None:
        raise undecided("the key for the name of a page cannot be used")
    return key.page_id(*about)


def uid_is_not_looked_up(raw: RawFile, config: dict[str, Any] | None) -> bool:
    """Whether the ``uid`` of the note *raw* holds a value its writer may not read.

    No page is looked for then, and none is made: which page a note went to, or that it went to
    none, would tell the writer whether some page has that value. The note stays in ``raw/``,
    whatever pages there are.
    """
    rights = rights_of(raw)
    if rights == ALL_RIGHTS:
        return False
    meta, _body = parse_frontmatter(raw.content)
    uid = str(meta.get("uid") or "").strip() if isinstance(meta, dict) else ""
    if not uid:
        return False
    found = flagged_spans(awake_rules(config), uid, None, config)
    return found.failed or any(not rights.may_read(s.rule) for s in found.spans if s.rule)


def page_uid(
    uid: str,
    has_page: Callable[[str], bool],
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
    location: str | None = None,
    private_too: bool = False,
) -> str:
    """The uid of the page a note that says *uid* means (athenaeum#4490).

    A note taken in as a page with a flagged ``uid`` got a made one (:func:`repeatable_id`),
    which a later note does not say. The made one is looked for whether or not the value is
    flagged today: it may have been listed, or its rule changed. It follows from *uid* and the
    store's key alone, and nothing is made by looking. Every lookup of a page by a note's uid
    goes through here.

    *has_page* asks the public index. With *private_too* the pages a rule sent to a private
    store are asked too, those of the made uid before any other.

    Raises:
        PrivateStoreAway: with *private_too*, whether a private store has the page cannot be
            told: the key cannot be read where there is a place for private pages, or is not
            the key is in a private store that is away.
        UndecidedText: the key cannot be read and *uid* is flagged today.
    """
    # Digits alone are another system's identifier and are never replaced (tier0_passthrough).
    if not uid or re.fullmatch(r"[0-9]+", uid):
        return uid
    if not private_too and has_page(uid):
        return uid
    config = config if config is not None else root_config(store)
    private_too = private_too and location in (None, DEFAULT_ADAPTER_NAME)

    def kept(wanted: str) -> bool:
        if not private_too:
            return False
        try:
            return private_page_with(store, config, wanted) is not None
        except AccessDenied:
            return False  # such a caller starts no page at all (:func:`place_of_new_page`)

    if private_too and key_store_is_away(store, config):
        raise PrivateStoreAway(
            "the private store that holds the store's key is away, so whether the note's "
            "page is in it is not known"
        )
    try:
        secret = stored_key_of(store, config)
    except (AttributionKeyError, AccessDenied):
        if private_too and whole_page_stores(store, config):
            raise PrivateStoreAway(
                "the store's key cannot be read, so whether the note's page is in a private "
                "store is not known"
            ) from None
        found = flagged_spans(awake_rules(config), uid, None, config)
        if found.failed or found.spans:
            raise undecided("the key cannot be read, so the note's page was not looked for")
        return uid
    if secret is None:  # no key was ever made, so no uid was
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", uid) is None and key_is_away(store, config):
            raise PrivateStoreAway(
                "the store's key is in a private location that is not there, so whether the "
                "note's page has another uid is not known"
            )
        return uid
    made = ValueKey(secret).page_id("uid", uid)
    if kept(made):
        return made
    if has_page(uid) or kept(uid):
        return uid
    return made if has_page(made) else uid


def _norm(value: str) -> str:
    return contact_patterns.normalize_identifier(value)


def _without_values(
    text: str,
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
    page_type: str | None,
    location: str | None,
    keep: frozenset[tuple[str | None, str]] = frozenset(),
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """*text*, one line, without its flagged values; those values; and those a rule discards.
    One on the allowlist stays, and so does one in *keep* (see :func:`_flagged_in`)."""
    found = flagged_spans(awake_rules(config), text, page_type, config)
    if found.failed:
        raise undecided("a privacy detector failed, so the page got no name")
    if not found.spans:
        return text, (), ()
    try:
        patterns = stored_allowlist(store, location=location)[0]
    except AccessDenied:
        raise
    except (ClearsUnreadable, OSError, ConflictError) as exc:
        log.warning("privacy: the allowlist cannot be used: %s", type(exc).__name__)
        patterns = []
    gone = [False] * len(text)
    cut: list[str] = []
    discarded: list[str] = []
    for span in sorted(found.spans, key=lambda s: (s.start, -s.end)):
        value = text[span.start : span.end]
        if span.dropped is None and (
            pii.allowlist_matches(value, patterns) or (span.rule, _norm(value)) in keep
        ):
            continue
        if not all(gone[span.start : span.end]):
            (cut if span.dropped is None else discarded).append(value)
        gone[span.start : span.end] = [True] * (span.end - span.start)
    if not any(gone):
        return text, (), ()
    left = "".join("\0" if out else c for c, out in zip(text, gone, strict=True))
    left = " ".join(_AROUND.sub(" ", left).split())
    left = re.sub(r"\s+([,.;:!?])", r"\1", left)
    left = re.sub(r"([,;:|/])(?:\s*[,;:|/])+", r"\1", left)
    return left, tuple(dict.fromkeys(cut)), tuple(dict.fromkeys(discarded))


def _flagged_in(
    text: str, *, config: dict[str, Any] | None, page_type: str | None
) -> frozenset[tuple[str | None, str]]:
    """The rule and the value of all that is flagged in *text*. A value that is only a part of
    a longer one is not in it."""
    found = flagged_spans(awake_rules(config), text, page_type, config)
    return frozenset((s.rule, _norm(text[s.start : s.end])) for s in found.spans)


def with_cut_values(
    body: str, cut: Iterable[str], *, config: dict[str, Any] | None, page_type: str | None
) -> str:
    """*body* with the values *cut* from the page's name or links that are not in it: they are
    decided about with the text, and their pointers have a place."""
    if not (cut := tuple(dict.fromkeys(cut))):
        return body
    there = {value for _rule, value in _flagged_in(body, config=config, page_type=page_type)}
    lost = [value for value in cut if _norm(value) not in there]
    if not lost:
        return body
    return f"{body.rstrip()}\n\nTaken out of its name or a link: {'; '.join(lost)}\n"


def public_line(
    line: str, settled: str, *, context: AttributionContext, page_type: str | None
) -> str:
    """*line*, a summary of a page, without the flagged values that are not in its *settled*
    text either."""
    assert context.store is not None
    left, _cut, _discarded = _without_values(
        line,
        store=context.store,
        config=context.config,
        page_type=page_type,
        location=context.location,
        keep=_flagged_in(settled, config=context.config, page_type=page_type),
    )
    return left


def public_links(
    value: Any,
    cut: Iterable[str],
    *,
    store: StorageFacade,
    config: dict[str, Any] | None,
    is_page: Callable[[str], bool],
    location: str | None = None,
) -> tuple[Any, list[str]]:
    """*value*, a field of a new page, where no ``[[link]]`` has a flagged value in it, and the
    values that were in one.

    A file name writes a value with dashes ("home-of-ann-1-415-555-0134"), so a link is read
    with spaces and capitals too, and the values *cut* from the page's own name are looked for
    as they are in a file name. A link to a page that is there stays: its name is public already.
    """
    cut = tuple(cut)
    found: list[str] = []

    def one(match: re.Match[str]) -> str:
        target = match.group(1)
        if is_page(target.strip()):
            return match.group(0)
        left = without_slugs(target, cut)
        # A detector knows a number with dashes, and a street in words with capitals.
        words = re.sub(r"[-_]+", " ", left).title()
        for text in [left] if " " in left else [left, words]:
            clean, gone, dropped = _without_values(
                text, store=store, config=config, page_type=None, location=location
            )
            if gone or dropped:
                clean = _END.sub("", _START.sub("", clean))
                left = clean if " " in left else slugify(clean)
                found.extend(gone)
                break
        return f"[[{left.strip() or 'withheld'}"

    def every(each: Any) -> Any:
        if isinstance(each, str):
            return _LINK.sub(one, each)
        if isinstance(each, list):
            return [every(e) for e in each]
        if isinstance(each, dict):
            return {k: every(e) for k, e in each.items()}
        return each

    return every(value), found


def without_slugs(text: str, cut: Iterable[str]) -> str:
    """*text* without the values *cut* as a file name writes them."""
    for slug in filter(None, map(slugify, cut)):
        text = re.sub(rf"-?(?<![0-9a-z]){re.escape(slug)}(?![0-9a-z])", "", text, flags=re.I)
    return text
