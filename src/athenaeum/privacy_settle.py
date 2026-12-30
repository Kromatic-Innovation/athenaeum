# SPDX-License-Identifier: Apache-2.0
"""Decide about the flagged values pages already have, and report held writes (athenaeum#4002).

``athenaeum privacy settle`` and ``athenaeum privacy holds`` are built on this module. A
page written before the privacy rules keeps its values, and the check before a write lets
them stay there; but the page cannot be renamed, split or merged into another until
somebody decided about them. :func:`undecided` counts them without writing anything or
asking a model, and :func:`settle_page` has the librarian decide, as a compile does.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from athenaeum.models import parse_frontmatter, resolve_page_type
from athenaeum.pii_attribution import AttributionContext
from athenaeum.privacy_decide import UndecidedText, settle_text
from athenaeum.privacy_rules import UNSURE
from athenaeum.storage import (
    DEFAULT_ADAPTER_NAME,
    ConflictError,
    Held,
    HeldPublicWrite,
    NotFoundError,
    StorageFacade,
    clear_page_ref,
)

__all__ = [
    "PageValues",
    "SETTLED",
    "UNDECIDED",
    "grouped_holds",
    "pages_named",
    "pages_to_settle",
    "settle_page",
    "undecided",
]

log = logging.getLogger(__name__)

SETTLED = "settled"
UNDECIDED = "undecided"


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
    for name in names:
        found = undecided(store, name)
        if found is not None:
            yield found


def settle_page(store: StorageFacade, page: PageValues, context: AttributionContext) -> str:
    """Have the librarian decide about *page*'s values; :data:`SETTLED` or :data:`UNDECIDED`.

    Call it inside :func:`~athenaeum.privacy_decide.deciding`. A matched value is replaced
    by a pointer. When not one value could be decided, as when the model does not answer,
    the page is left as it is.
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
        )
        decided = not settled.outcomes or any(o.decision != UNSURE for o in settled.outcomes)
        if decided and settled.text != body:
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
