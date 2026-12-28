# SPDX-License-Identifier: Apache-2.0
"""Whether a merge is small and safe (athenaeum#4360).

:func:`merge_is_small_and_safe` is the one place that decides it. It judges the
pages of the store it is given, and joins the safe class of the reasoning tier,
the check for personal data that ``decisions recompare`` runs, and the drop
guard of the fold. Those checks pass over a page they cannot read, so here a page
that is missing, folded, unreadable or without frontmatter is not safe.

Layering: tier 7 (orchestration). Reads only; no model call.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.contact_patterns import find_inline_emails
from athenaeum.merge_drop_guard import PAGE_TIMESTAMP_KEYS, PROVENANCE_KEYS, fold_drops
from athenaeum.models import has_unreadable_frontmatter, is_tombstone, parse_frontmatter
from athenaeum.pending_merges import (
    PendingMerge,
    parse_pending_merges_text,
    resolve_source_path,
    resolve_target_page,
)
from athenaeum.pii import find_inline_phones
from athenaeum.reasoning_tiers import build_bounded_source_view, safe_class_violation
from athenaeum.recompare import identify_pii_hazards
from athenaeum.triage_recommendations import PageMap

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

_UNREADABLE = (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal)


def _proposal(store: StorageFacade, item: Mapping[str, Any]) -> PendingMerge | None:
    text = store.queue.read("_pending_merges.md").decode("utf-8")
    found = [p for p in parse_pending_merges_text(text) if p.id == item.get("id")]
    return found[0] if len(found) == 1 and not found[0].resolved else None


def _usable(store: StorageFacade, path: Path) -> bool:
    """Whether the page at *path* is live and can be judged at all."""
    try:
        text = store.pages.read(path.name).decode("utf-8")
    except _UNREADABLE:
        return False
    meta, body = parse_frontmatter(text)
    return (
        bool(meta)
        and bool(body.strip())
        and not has_unreadable_frontmatter(text)
        and not is_tombstone(meta)
    )


def _field_text(meta: Mapping[str, Any]) -> str:
    """The values of a page's own fields, one per line, without ids and dates."""
    skipped = PAGE_TIMESTAMP_KEYS | PROVENANCE_KEYS | {"uid"}
    return "\n".join(str(value) for key, value in meta.items() if key not in skipped)


def merge_is_small_and_safe(
    item: Mapping[str, Any], store: StorageFacade, *, pages: PageMap | None = None
) -> bool:
    """Whether the open merge *item* of *store* is small and holds nothing at risk.

    True only when every source of the proposal was offered and is a live wiki
    page of *store*, the sources and the page they fold into are in the safe
    class, neither they nor the draft show an email address or a phone number, in
    the text or in a field, and the draft loses no value. Anything not known is
    not safe.
    """
    proposal = _proposal(store, item)
    payload = item.get("payload")
    if proposal is None or not isinstance(payload, Mapping):
        return False
    if payload.get("sources_omitted") or len(payload.get("sources") or []) != len(proposal.sources):
        return False
    names = (pages or PageMap(store)).names()
    sources: list[Path] = []
    for source in proposal.sources:
        # A proposal may name another copy's files; only the name counts.
        name = Path(source).name
        path = resolve_source_path(name, store=store) if name in names else None
        if path is None:
            return False
        sources.append(path)
    if len(set(sources)) < 2:
        return False
    target = resolve_target_page(proposal.merge_target_name, store)
    if proposal.write_kind == "fold-into-existing":
        if target is None or target.name not in names:
            return False
    elif proposal.write_kind != "create-merged" or target is not None:
        return False  # another kind of write, or a new page where there is one already
    touched = list(dict.fromkeys([*([target] if target else []), *sources]))
    if not all(_usable(store, path) for path in touched):
        return False
    views = [build_bounded_source_view(str(path)) for path in touched]
    if not all(view.readable for view in views):
        return False
    if safe_class_violation(views) is not None or identify_pii_hazards(touched):
        return False
    draft_meta, draft_body = parse_frontmatter(proposal.draft_merged_body.strip() + "\n")
    fields = [_field_text(meta) for meta in (draft_meta, *(v.frontmatter for v in views))]
    if any(find_inline_emails(t) or find_inline_phones(t) for t in (draft_body, *fields)):
        return False
    # A merge that writes a new page leaves every source as it is.
    return target is None or not fold_drops(proposal, str(target), [str(s) for s in sources])


__all__ = ["merge_is_small_and_safe"]
