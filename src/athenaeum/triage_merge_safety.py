# SPDX-License-Identifier: Apache-2.0
"""Whether a merge is small and safe (athenaeum#4360).

:func:`merge_is_small_and_safe` is the one place that decides it. It judges the
pages of the store it is given, and joins the safe class of the reasoning tier,
the check for personal data that ``decisions recompare`` runs, and the drop
guard of the fold. Those checks pass over a page they cannot read, so here a page
that is missing, folded, unreadable or without frontmatter is not safe.

:func:`settle_refusal` adds what has to hold before triage approves such a merge without a
person (athenaeum#4362). It is asked before the answer is submitted, and again before the
answer is applied.

Layering: tier 7 (orchestration). Reads only; no model call.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file, storage
from athenaeum import triage_gate as gate
from athenaeum.contact_patterns import find_inline_emails
from athenaeum.contact_record_fold import contacts_directory, resolve_contacts_destination
from athenaeum.merge_drop_guard import PAGE_TIMESTAMP_KEYS, PROVENANCE_KEYS, fold_drops
from athenaeum.models import has_unreadable_frontmatter, is_tombstone, parse_frontmatter
from athenaeum.pending_merges import (
    PendingMerge,
    parse_pending_merges_text,
    resolve_source_path,
    resolve_target_page,
)
from athenaeum.pii import find_inline_phones, resolve_contact_record_for_uid
from athenaeum.reasoning_tiers import build_bounded_source_view, safe_class_violation
from athenaeum.recompare import identify_pii_hazards
from athenaeum.triage_kinds import KIND_MERGE
from athenaeum.triage_recommendations import PageMap, content_hash
from athenaeum.triage_settled import held_by, read_settled
from athenaeum.undone_folds import undone_between_pages

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: The one answer to a merge that triage may give: a value is never given up for it.
MERGE_APPROVAL = "approve"

_UNREADABLE = (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal)


def _proposal(store: StorageFacade, item: Mapping[str, Any]) -> PendingMerge | None:
    text = queue_file.read_from(store.queue, "_pending_merges.md") or ""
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


def _page(store: StorageFacade, name: str) -> tuple[Path, str, str] | None:
    """``(path, uid, hash)`` of the page *name*, or ``None``."""
    path = resolve_source_path(name, store=store)
    if path is None:
        return None
    raw = store.pages.read(path.name)
    meta, _body = parse_frontmatter(raw.decode("utf-8"))
    return path, str(meta.get("uid") or "").strip(), content_hash(raw)


def _taken_back_before(store: StorageFacade, uids: Collection[str]) -> bool:
    """Whether a merge that triage approved held two of *uids* and was taken back."""
    standing = read_settled(store)
    return any(
        answer.kind == KIND_MERGE
        and answer.id not in standing
        and len(answer.pages.keys() & uids) > 1
        for answer in read_settled(store, taken_back=True).values()
    )


def settle_refusal(
    item: Mapping[str, Any],
    store: StorageFacade,
    judged: Mapping[str, str],
    config: dict[str, Any] | None,
) -> str:
    """Why triage may not approve the merge *item* without a person, or ``""``.

    Judged on the live pages of *store*, listed afresh. *judged* maps the uid of each page
    the recommendation rests on to the hash it had. Every page the merge touches has to be
    one of them, as it was. Only a fold into an existing page can be unfolded, and only
    while no contact record outside the wiki is folded with it.
    """
    proposal = _proposal(store, item)
    if proposal is None or proposal.write_kind != "fold-into-existing":
        return gate.NOT_REVERSIBLE
    if not merge_is_small_and_safe(item, store):
        return gate.NOT_SMALL
    target = resolve_target_page(proposal.merge_target_name, store)
    names = dict.fromkeys(
        [*([target.name] if target else []), *(Path(s).name for s in proposal.sources)]
    )
    pages = [_page(store, name) for name in names]
    found = [page for page in pages if page is not None]
    if target is None or len(found) != len(pages):
        return gate.NOT_SMALL
    if not all(uid for _path, uid, _seen in found):
        return gate.NO_UID
    if any(judged.get(uid) != seen for _path, uid, seen in found):
        return gate.PAGE_CHANGED
    uids = {uid for _path, uid, _seen in found}
    if len(uids) != len(found):
        return gate.NO_UID  # two pages with one uid cannot be told apart
    if held_by([path for path, _uid, _seen in found], apart_from=proposal.id):
        return gate.HELD
    paths = [path for path, _uid, _seen in found]
    if _taken_back_before(store, uids) or undone_between_pages(target.parent, paths):
        return gate.UNFOLDED_BEFORE
    contacts = resolve_contacts_destination(store, config)
    if contacts is not None:
        folder = contacts_directory(contacts)
        if any(resolve_contact_record_for_uid(folder, uid) is not None for uid in uids):
            return gate.CONTACT_RECORD
    return ""


__all__ = ["MERGE_APPROVAL", "merge_is_small_and_safe", "settle_refusal"]
