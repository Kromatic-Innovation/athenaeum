# SPDX-License-Identifier: Apache-2.0
"""What a fold would leave out, and whether a queued draft may be replaced (athenaeum#4152).

A fold overwrites the canonical page with the proposal's draft and tombstones the
other sources, so a frontmatter value the draft does not carry leaves the live
wiki. Several writers queue proposals, and a stored draft can be stale by the time
it is applied. So the check is made where the fold is applied, from the pages as
they are then (:func:`drop_refusal`), and the same rule fills the draft the
name-collision scan writes (:func:`dropped_fields`).

``create-merged`` is not checked: it writes a new page and leaves every source.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from athenaeum import models
from athenaeum.models import is_tombstone, opens_frontmatter, parse_frontmatter, slugify
from athenaeum.storage import BackendKeyError, local, read_file


class PendingMerge(Protocol):
    """The fields of a queued proposal this module reads.

    A protocol, so this module never imports :mod:`athenaeum.pending_merges`.
    """

    id: str
    merge_target_name: str
    sources: list[str]
    rationale: str
    draft_merged_body: str
    write_kind: str
    resolved: bool

log = logging.getLogger(__name__)

#: The answer that approves a merge AND accepts losing the named values.
ACCEPT_LOSS_VERDICT = "approve-drop-values"
#: Every frontmatter key :func:`athenaeum.audit.apply_verdict_to_meta` writes for
#: the engine's own bookkeeping (coordinate fills are page content). Two copies of
#: a page that differ only here are still copies (athenaeum#4153).
AUDIT_BOOKKEEPING_KEYS: frozenset[str] = frozenset(
    {"last_audited", "audit_version", "schema_version", "audit_findings"}
)
#: Times the engine stamps on each page it writes. They say when THAT page was
#: written, so they differ between any two copies; a folded page's tombstone
#: keeps its own.
PAGE_TIMESTAMP_KEYS = frozenset({"created", "updated", "recorded_at", "observed_at"})
#: Keys the fold itself carries from a source page onto the surviving page
#: (athenaeum#4172 for a source's own ``aliases``), so no draft has to.
FOLD_CARRIED_KEYS = frozenset({"aliases"})
#: ``resolve_merge`` error code of a refused fold.
DROPS_VALUES_ERROR_CODE = "fold_drops_values"

#: Markers the engine writes about a page's own life: merged, superseded,
#: retired, folded. They describe THAT page, so they are never copied to another
#: page and are not lost by a fold (the source page keeps them).
LIFECYCLE_KEYS = frozenset(
    {
        "folded_into",
        "merged_from",
        "merged_from_sources",
        "merge_rejected_with",
        "superseded_by",
        "superseded_at",
        "superseded_claim",
        "supersedes",
        "deprecated",
        "retired",
        "retired_at",
        "retired_reason",
        "retraction_cascade",
        "needs_split",
        "contradictions_detected",
    }
)
#: Who asserted or wrote a page, and how. They speak for that page only.
PROVENANCE_KEYS = frozenset(
    {
        "asserter",
        "asserter_principal",
        "asserter_kind",
        "submitter",
        "on_behalf_of",
        "acted_by",
        "authorship",
        "origin_session_id",
        "originSessionId",
        "origin_scope",
        "source_type",
        "source_ref",
        "correction_id",
        "provenance_scope",
    }
)
#: Ordinary page content that is still never copied from another page: a state
#: value, or a relation that could point the merged page at itself. A differing
#: value IS reported as lost.
NEVER_ADOPTED_KEYS = frozenset({"status", "parent", "refines"})
#: What a compile records to date a page (athenaeum#4538). The fold sets these itself.
EXPIRY_RECORD_KEYS = frozenset({"valid_until_derived"})
#: Keys the merged page always takes from the canonical page, and that are never
#: reported as lost: identity, per-page provenance, bookkeeping and lifecycle.
CANONICAL_ONLY_KEYS = (
    AUDIT_BOOKKEEPING_KEYS
    | LIFECYCLE_KEYS
    | PROVENANCE_KEYS
    | PAGE_TIMESTAMP_KEYS
    | EXPIRY_RECORD_KEYS
    | {"uid", "name", "type", "source", "field_sources"}
)
#: Keys that decide who may see a page. Never merged; a page whose values here
#: differ from the canonical page's contributes nothing to a draft.
VISIBILITY_KEYS = ("access", "audience", "embedded")
#: Separator coordinates. The fold widens these itself and refuses a narrowing.
FOLD_WIDENED_KEYS = frozenset(
    {"valid_from", "valid_until", "claimed_scope", "subject", "memory_class"}
)
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError, UnicodeDecodeError)
_DIGEST_RE = re.compile(r" Scan draft digest: ([0-9a-f]{16})\.")


def is_empty(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def value_key(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def listed(value: object) -> list[object]:
    if is_empty(value):
        return []
    return value if isinstance(value, list) else [value]


def dropped_fields(
    draft_meta: Mapping[str, Any], page_metas: Iterable[Mapping[str, Any]]
) -> set[str]:
    """Fields holding a value on some page that *draft_meta* does not carry."""
    skipped = CANONICAL_ONLY_KEYS | FOLD_WIDENED_KEYS | FOLD_CARRIED_KEYS
    dropped: set[str] = set()
    for meta in page_metas:
        for key, value in meta.items():
            if key in skipped or is_empty(value):
                continue
            held = draft_meta.get(key)
            if value_key(held) == value_key(value):
                continue
            if isinstance(value, list) or isinstance(held, list):
                have = {value_key(item) for item in listed(held)}
                if all(value_key(item) in have for item in listed(value)):
                    continue
            dropped.add(key)
    return dropped


def _load(page: str) -> tuple[str | None, bool]:
    """``(text, unreadable)``: a missing file is ``(None, False)``."""
    try:
        raw = read_file(Path(page))
        return (None if raw is None else raw.decode("utf-8")), False
    except FileNotFoundError:
        return None, False
    except _READ_ERRORS:
        return None, True


def _read_text(page: str) -> str | None:
    return _load(page)[0]


def _draft_parts(draft: str) -> tuple[dict[str, Any], str]:
    # The queue stores a draft without its trailing line break.
    meta, body = parse_frontmatter(draft.strip() + "\n")
    return dict(meta), body


def fold_drops(pm: PendingMerge, target: str, sources: Iterable[str]) -> list[str]:
    """Fields that applying *pm* onto the page *target* would remove from the live wiki.

    *sources* are the proposal's source pages. A source already tombstoned or
    missing is skipped (the fold has its own refusals for those).
    """
    target_text = _read_text(target)
    if target_text is None:
        return []
    target_meta = dict(parse_frontmatter(target_text)[0])
    if is_tombstone(target_meta):
        return []  # the fold refuses a tombstoned target itself
    metas: list[Mapping[str, Any]] = [target_meta]
    unreadable = False
    for source in sources:
        if Path(source).name == Path(target).name:
            continue
        text, failed = _load(source)
        unreadable = unreadable or failed
        if text is None:
            continue
        meta = dict(parse_frontmatter(text)[0])
        if not meta:
            unreadable = unreadable or opens_frontmatter(text)
        elif not is_tombstone(meta):
            metas.append(meta)
    dropped = dropped_fields(_draft_parts(pm.draft_merged_body)[0], metas)
    if unreadable:
        dropped.add("(unreadable page)")
    return sorted(dropped)


def _fold_refuses_draft(draft: str) -> bool:
    """Whether the fold has its own refusal for this draft (athenaeum#4172).

    A draft that is not one readable frontmatter block is not a matter of dropped
    values; where the fold checks for that itself, its refusal is the answer.
    """
    text = draft.rstrip("\n") + "\n"
    names = ("has_unreadable_frontmatter", "has_stacked_frontmatter")
    checks = (getattr(models, name, None) for name in names)
    return any(check(text) for check in checks if check is not None)


def drop_refusal(
    pm: PendingMerge, target: str, sources: Iterable[str], *, accept_loss: bool
) -> dict[str, Any] | None:
    """The ``resolve_merge`` refusal for a fold that would drop values, or ``None``."""
    if accept_loss or _fold_refuses_draft(pm.draft_merged_body):
        return None
    dropped = fold_drops(pm, target, sources)
    if not dropped:
        return None
    message = (
        f"merge {pm.id} not applied: the draft leaves out values of "
        f"{', '.join(dropped)}. The proposal stays open. Answer "
        f"{ACCEPT_LOSS_VERDICT!r} to merge anyway and lose them, or correct the draft."
    )
    log.warning("merge-drop-guard: %s", message)
    return {
        "ok": False,
        "error_code": DROPS_VALUES_ERROR_CODE,
        "message": message,
        "dropped_fields": dropped,
        "resolved_block": None,
    }


def _item_target(pm: PendingMerge) -> str | None:
    """The source page a queued fold would write onto, for showing the item."""
    slug = slugify(pm.merge_target_name)
    for source in pm.sources:
        stem = Path(source).stem
        if stem == pm.merge_target_name or slugify(stem) == slug:
            return source
        # A proposal keyed on the page NAME, on a ``<uid>-<slug>.md`` page.
        text = _read_text(source)
        uid = str(parse_frontmatter(text)[0].get("uid") or "") if text else ""
        if uid and slugify(stem) == slugify(f"{uid}-{slug}"):
            return source
    return None


def item_drops(pm: PendingMerge) -> list[str]:
    """:func:`fold_drops` for showing a queued item, before any answer."""
    target = _item_target(pm) if pm.write_kind == "fold-into-existing" else None
    return [] if target is None else fold_drops(pm, target, pm.sources)


def bodies_only(pm: PendingMerge) -> list[str]:
    """Names of source pages with no frontmatter block, whose text a fold leaves out."""
    if pm.write_kind != "fold-into-existing":
        return []
    target = _item_target(pm)
    names = []
    for source in pm.sources:
        text = None if source == target else _read_text(source)
        if text is not None and text.strip() and not opens_frontmatter(text):
            names.append(Path(source).name)
    return names


# ---------------------------------------------------------------------------
# Replacing a queued draft
# ---------------------------------------------------------------------------


def draft_digest(draft: str) -> str:
    """Digest of a draft's content, ignoring engine bookkeeping."""
    meta, body = _draft_parts(draft)
    skipped = AUDIT_BOOKKEEPING_KEYS | {"recorded_at", "observed_at"}
    kept = {k: v for k, v in meta.items() if k not in skipped}
    return hashlib.sha256(value_key([kept, body.strip()]).encode()).hexdigest()[:16]


def digest_sentence(draft: str) -> str:
    """The rationale sentence recording what the scan generated."""
    return f" Scan draft digest: {draft_digest(draft)}."


def digest_places(text: str) -> list[tuple[int, int]]:
    """Where *text* has a :func:`digest_sentence`: the digest can be all digits."""
    return [found.span() for found in _DIGEST_RE.finditer(text)]


def draft_was_edited(pm: PendingMerge) -> bool:
    """Whether *pm*'s stored draft is no longer what the scan generated.

    A block with no recorded digest (queued before digests) is unedited only if
    its draft is still the canonical page's own content.
    """
    found = _DIGEST_RE.search(pm.rationale)
    if found:
        return draft_digest(pm.draft_merged_body) != found.group(1)
    for source in pm.sources:
        if Path(source).stem == pm.merge_target_name:
            text = _read_text(source)
            return text is None or draft_digest(pm.draft_merged_body) != draft_digest(text)
    return True


def may_replace(old: PendingMerge, new: PendingMerge) -> bool:
    """Whether the scan may rewrite the open block *old* as *new*."""
    if old.resolved or draft_was_edited(old):
        return False
    same = draft_digest(old.draft_merged_body) == draft_digest(new.draft_merged_body)
    return not (same and old.rationale.strip() == new.rationale.strip())
