# SPDX-License-Identifier: Apache-2.0
"""Contact records that carry another person's ``uid`` (athenaeum#4545). Reads only.

Versions 0.22.43 to 0.39.1 wrote a new contact record over one of the same file name and gave
it the new person's ``uid``. The first person's name stayed in it, and so did the pointers of
their page, so both tell. Names of pages are reported, never an address.

Layering: routines tier.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from athenaeum import pii
from athenaeum.models import EntityIndex, parse_frontmatter, slugify
from athenaeum.sensitivity import email_matches, phone_matches
from athenaeum.storage import (
    AccessDenied,
    AttributionKeyError,
    StorageFacade,
    ValueKey,
    attribution_roots_for_read,
    load_entity_index,
    read_attribution_key,
    read_file,
    record_destination,
)

__all__ = [
    "ContactRecordReport",
    "MarksReport",
    "check_contact_record_owners",
    "check_marks",
]

_LABEL_END = " — contact record"


@dataclass(frozen=True)
class ContactRecordReport:
    """What :func:`check_contact_record_owners` found."""

    #: Contact records with a person's uid.
    records: int
    #: ``(first person, whose uid it has now)``, by the titles or uids of their pages.
    taken_over: tuple[tuple[str, str], ...]
    #: How many have a name that is not on the page of their uid, nor on another page.
    other_name: int
    unread: int


def check_contact_record_owners(
    store: StorageFacade, config: dict[str, Any] | None
) -> ContactRecordReport:
    """Compare each contact record's name, and each pointer to one, with its ``uid``."""
    root = record_destination(store, config, page_type=pii.PII_ENTITY_CLASS).root
    index = load_entity_index(store, reader=store.content_reader())
    records: dict[str, tuple[str, str]] = {}  # by file name: the uid and the person's name
    pointed: list[tuple[str, str, str]] = []  # whose value, in which file, and its hash
    listed: dict[str, set[str]] = {}  # by uid: the hashes of the values on their records
    key = _stored_key(store, config)
    unread = 0
    for path in pii.iter_contact_records(root):
        try:
            meta = pii.read_bounce_record(path)
        except Exception:  # noqa: BLE001 - one bad file must not end the report
            unread += 1
            continue
        if not meta:
            unread += 1  # its fields do not parse, or it has none
            continue
        held = meta.get("held_in")
        if isinstance(held, Mapping):
            named = (str(held.get(part) or "") for part in ("uid", "record", "key"))
            pointed.append((next(named), next(named), next(named)))
        elif meta.get(pii.PII_FLAG) is True and meta.get("uid"):
            label = str(meta.get("contact_of") or meta.get("name") or "").strip()
            name = path.relative_to(root).as_posix()
            uid = str(meta["uid"]).strip()
            records[name] = (uid, label.removesuffix(_LABEL_END))
            listed.setdefault(uid, set()).update(_hashes(meta, key))
    found: dict[tuple[str, str], None] = {}
    other_name = 0
    for uid, label in records.values():
        names = _names(index, uid)
        if not names or not label or slugify(label) in names:
            continue
        entry = index.lookup(label)
        first = str(entry.uid) if entry is not None else ""
        if first and first != uid:
            found[first, uid] = None
        else:
            other_name += 1
    for first, name, hashed in pointed:
        if hashed in listed.get(first, ()):
            continue  # it is on another record of the same person now, as after a repair
        uid = records.get(name, ("", ""))[0]
        if first and uid and first != uid and index.get_by_uid(first) is not None:
            found[first, uid] = None
    shown = {uid: _shown(index, uid) for pair in found for uid in pair}
    pairs = tuple(sorted((shown[first], shown[now]) for first, now in found))
    return ContactRecordReport(len(records), pairs, other_name, unread)


@dataclass(frozen=True)
class MarksReport:
    """What :func:`check_marks` found. People are named by their pages."""

    #: Their mark is on another contact record than the first, and not on the page: versions up
    #: to 0.39.1 did not see it (athenaeum#4550).
    not_seen: list[str]
    #: Not marked, and a record that was marked was folded into theirs: versions up to 0.39.1
    #: carried its addresses and not its mark (athenaeum#4556).
    lost: list[str]
    #: How many retired records do not say whether they were marked, or into whose they went.
    unjudged: int
    #: How many contact records cannot be opened or are not text.
    unread: int


def check_marks(store: StorageFacade, config: dict[str, Any] | None) -> MarksReport:
    """The do-not-email marks versions up to 0.39.1 did not see, or lost. Read-only."""
    root = record_destination(store, config, page_type=pii.PII_ENTITY_CLASS).root
    pages = load_entity_index(store, reader=store.content_reader())
    index = pii.TolerantRecordIndex(root)

    def state(uid: str) -> bool | None:
        """Whether *uid* is marked; ``None`` when a record or the page says that they are not,
        in so many words, or when one that may be theirs cannot be read."""
        page = _meta(pages, uid)
        try:
            records = [pii.read_bounce_record(path) for path in index.records_of(uid)]
            joined = pii.read_person_records(index.records_of(uid))
        except (OSError, ValueError):
            return None
        if pii.do_not_email_state(joined, page).marked:
            return True
        said = any(meta.get(pii.DO_NOT_EMAIL_FIELD) is not None for meta in [page, *records])
        return None if said else False

    not_seen = set()
    for uid in [*index.uids(), *(uid for uid, _, _ in pages.uid_pages())]:
        if pages.get_by_uid(uid) is None or not state(uid):
            continue
        first = pii.read_bounce_record(index.records_of(uid)[0]) if index.records_of(uid) else {}
        before = first if first.get("uid") else None
        if not pii.do_not_email_state(before, _meta(pages, uid)).marked:
            not_seen.add(uid)

    went: dict[str, set[str]] = {}
    marked, unjudged = [], 0
    for meta in pii.retired_contact_records(root):
        uid, into = (str(meta.get(k) or "").strip() for k in ("uid", "folded_into"))
        mark = pii.do_not_email_state(meta).marked
        if not meta or (mark and not into and not meta.get(pii.RETIRED_AT_FIELD)):
            unjudged += 1  # broken, or the fold was stopped before it wrote where it went
        elif into:
            went.setdefault(uid, set()).add(into)
            marked += [into] if mark else []
    lost, seen = set(), set()
    while marked:
        uid = marked.pop()
        if uid in seen:
            continue
        seen.add(uid)
        # Who stayed can have been merged into another one since. A copy of their own record
        # that was put away names themselves.
        later = went.get(uid, set()) - {uid}
        if later and not index.records_of(uid):
            marked += later
        elif state(uid) is False and (index.records_of(uid) or pages.get_by_uid(uid) is not None):
            lost.add(uid)
    return MarksReport(
        not_seen=sorted(_shown(pages, uid) for uid in not_seen),
        lost=sorted(_shown(pages, uid) for uid in lost),
        unjudged=unjudged,
        unread=len(index.unreadable()),
    )


def _stored_key(store: StorageFacade, config: dict[str, Any] | None) -> ValueKey | None:
    """The store's key, if this caller can use it. Nothing is made or moved."""
    roots = attribution_roots_for_read(store, config, surface_class=pii.PII_ENTITY_CLASS)
    try:
        secret = read_attribution_key(roots[0])
    except (AttributionKeyError, AccessDenied):
        return None
    return None if secret is None else ValueKey(secret)


def _hashes(meta: Mapping[str, Any], key: ValueKey | None) -> set[str]:
    """The hashes of the contact values *meta* lists; none without the store's key."""
    if key is None:
        return set()
    lists = [meta.get(name) for name in pii.RECORDABLE_CONTACT_FIELDS]
    return {key.of(str(value)) for values in lists if isinstance(values, list) for value in values}


def _meta(index: EntityIndex, uid: str) -> dict[str, Any]:
    page = index.get_by_uid(uid)
    if page is None:
        return {}
    meta, _ = parse_frontmatter((read_file(page) or b"").decode("utf-8", "replace"))
    return meta if isinstance(meta, dict) else {}


def _names(index: EntityIndex, uid: str) -> set[str]:
    """The names of the page *uid*, as they are compared; empty when there is no page."""
    meta = _meta(index, uid)
    aliases = meta.get("aliases")
    names = [meta.get("name"), meta.get("preferred_name")]
    names += aliases if isinstance(aliases, list) else []
    return {slugify(str(name)) for name in names if name}


def _shown(index: EntityIndex, uid: str) -> str:
    """The page *uid* by its title. A page without a uid is known by its name, so both are
    checked: neither is shown when it may be an address or a number."""
    title = str(_meta(index, uid).get("name") or "").strip()
    if _may_be_contact_data(uid):
        return "a page whose name looks like an address or a number"
    return uid if not title or _may_be_contact_data(title) else f"{title} ({uid})"


def _may_be_contact_data(text: str) -> bool:
    return "@" in text or bool(email_matches(text) or phone_matches(text))
