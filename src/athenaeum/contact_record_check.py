# SPDX-License-Identifier: Apache-2.0
"""Contact records that carry another person's ``uid`` (athenaeum#4545). Reads only.

Versions 0.22.43 to 0.39.1 wrote a new contact record over one of the same file name and gave
it the new person's ``uid``. The first person's name stayed in it, and so did the pointers of
their page, so both tell. Names of pages are reported, never an address.

Layering: routines tier.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from athenaeum import pii
from athenaeum.models import EntityIndex, parse_frontmatter, slugify
from athenaeum.storage import StorageFacade, load_entity_index, read_file, record_destination

__all__ = ["ContactRecordReport", "check_contact_record_owners"]

_LABEL_END = " — contact record"
#: A page title that may be an address or a number is not shown.
_NOT_SHOWN = re.compile(r"@|\d[\d ().-]{5,}\d")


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
    pointed: list[tuple[str, str]] = []  # the uid a pointer was made for, and the file name
    unread = 0
    for path in pii.iter_contact_records(root):
        try:
            meta = pii.read_bounce_record(path)
        except (OSError, ValueError):
            unread += 1
            continue
        held = meta.get("held_in")
        if isinstance(held, Mapping):
            pointed.append((str(held.get("uid") or ""), str(held.get("record") or "")))
        elif meta.get(pii.PII_FLAG) is True and meta.get("uid"):
            label = str(meta.get("contact_of") or meta.get("name") or "").strip()
            name = path.relative_to(root).as_posix()
            records[name] = (str(meta["uid"]).strip(), label.removesuffix(_LABEL_END))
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
    for first, name in pointed:
        uid = records.get(name, ("", ""))[0]
        if first and uid and first != uid and index.get_by_uid(first) is not None:
            found[first, uid] = None
    shown = {uid: _shown(index, uid) for pair in found for uid in pair}
    pairs = tuple(sorted((shown[first], shown[now]) for first, now in found))
    return ContactRecordReport(len(records), pairs, other_name, unread)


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
    title = str(_meta(index, uid).get("name") or "").strip()
    return uid if not title or _NOT_SHOWN.search(title) else f"{title} ({uid})"
