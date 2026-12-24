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

from athenaeum.audit import AUDIT_BOOKKEEPING_KEYS
from athenaeum.decision_framing import ACCEPT_LOSS_VERDICT
from athenaeum.models import is_tombstone, parse_frontmatter, slugify
from athenaeum.owner_settings import owner_addresses, resolve_owner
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
#: value, a relation that could point the merged page at itself, or a record
#: time. A differing value IS reported as lost.
NEVER_ADOPTED_KEYS = frozenset({"status", "parent", "refines", "recorded_at", "observed_at"})
#: Keys the merged page always takes from the canonical page, and that are never
#: reported as lost: identity, per-page provenance, bookkeeping and lifecycle.
CANONICAL_ONLY_KEYS = (
    AUDIT_BOOKKEEPING_KEYS
    | LIFECYCLE_KEYS
    | PROVENANCE_KEYS
    | {"uid", "name", "type", "created", "updated", "source", "field_sources"}
)
#: Keys that decide who may see a page. Never merged; a page whose values here
#: differ from the canonical page's contributes nothing to a draft.
VISIBILITY_KEYS = ("access", "audience", "embedded")
#: Separator coordinates. The fold widens these itself and refuses a narrowing.
FOLD_WIDENED_KEYS = frozenset(
    {"valid_from", "valid_until", "claimed_scope", "subject", "memory_class"}
)
#: Keys the owner-address guard (athenaeum#1739) filters.
EMAIL_KEYS = ("emails", "alt_emails")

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


def withheld_addresses(
    canonical_meta: Mapping[str, Any], config: Mapping[str, Any] | None
) -> set[str]:
    """Owner addresses that must not be written onto *canonical_meta*'s page.

    The athenaeum#1739 guard, asked the way :func:`athenaeum.dedupe._merge_meta`
    asks it: empty when no owner is configured or the page is the owner's own.
    """
    from athenaeum.dedupe import owner_signal

    owner = resolve_owner(dict(config) if config else None)
    if not owner or owner_signal(dict(canonical_meta), owner) is not None:
        return set()
    return owner_addresses(owner)


def dropped_fields(
    draft_meta: Mapping[str, Any],
    page_metas: Iterable[Mapping[str, Any]],
    *,
    withheld: set[str] = frozenset(),  # type: ignore[assignment]
) -> set[str]:
    """Fields holding a value on some page that *draft_meta* does not carry."""
    dropped: set[str] = set()
    for meta in page_metas:
        for key, value in meta.items():
            if key in CANONICAL_ONLY_KEYS or key in FOLD_WIDENED_KEYS or is_empty(value):
                continue
            if key in EMAIL_KEYS and withheld:
                value = [v for v in listed(value) if str(v).strip().lower() not in withheld]
                if not value:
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


def _load(path: Path) -> tuple[str | None, bool]:
    """``(text, unreadable)``: a missing file is ``(None, False)``."""
    try:
        raw = read_file(path)
        return (None if raw is None else raw.decode("utf-8")), False
    except FileNotFoundError:
        return None, False
    except _READ_ERRORS:
        return None, True


def _read_text(path: Path) -> str | None:
    return _load(path)[0]


def _draft_parts(draft: str) -> tuple[dict[str, Any], str]:
    # The queue stores a draft without its trailing line break.
    meta, body = parse_frontmatter(draft.strip() + "\n")
    return dict(meta), body


def _config_for(page: Path) -> dict[str, Any] | None:
    from athenaeum.storage import load_config

    try:
        return load_config(page.parent.parent)
    except Exception:  # no usable config means no owner guard
        log.debug("merge-drop-guard: no config for %s", page, exc_info=True)
        return None


def fold_drops(pm: PendingMerge, target_path: Path, sources: Iterable[Path]) -> list[str]:
    """Fields that applying *pm* onto *target_path* would remove from the live wiki.

    *sources* are the proposal's source pages. A source already tombstoned or
    missing is skipped (the fold has its own refusals for those).
    """
    target_text = _read_text(target_path)
    if target_text is None:
        return []
    target_meta = dict(parse_frontmatter(target_text)[0])
    if is_tombstone(target_meta):
        return []  # the fold refuses a tombstoned target itself
    metas: list[Mapping[str, Any]] = []
    carried: list[object] = list(listed(target_meta.get("aliases")))
    carried.append(target_meta.get("name"))
    unreadable = False
    for source in sources:
        if source.name == target_path.name:
            continue
        text, failed = _load(source)
        unreadable = unreadable or failed
        if text is None:
            continue
        meta = dict(parse_frontmatter(text)[0])
        if not meta:
            unreadable = unreadable or text.startswith("---")
            continue
        if is_tombstone(meta):
            continue
        metas.append(meta)
        carried += [source.stem, slugify(source.stem)]
    draft_meta = _draft_parts(pm.draft_merged_body)[0]
    # The fold itself adds these aliases to whatever the draft says.
    draft_meta["aliases"] = listed(draft_meta.get("aliases")) + [c for c in carried if c]
    dropped = dropped_fields(
        draft_meta,
        [target_meta, *metas],
        withheld=withheld_addresses(target_meta, _config_for(target_path)),
    )
    if unreadable:
        dropped.add("(unreadable page)")
    return sorted(dropped)


def drop_refusal(
    pm: PendingMerge, target_path: Path, sources: Iterable[Path], *, accept_loss: bool
) -> dict[str, Any] | None:
    """The ``resolve_merge`` refusal for a fold that would drop values, or ``None``."""
    if accept_loss:
        return None
    dropped = fold_drops(pm, target_path, sources)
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


def item_drops(pm: PendingMerge) -> list[str]:
    """:func:`fold_drops` for showing a queued item, before any answer."""
    if pm.write_kind != "fold-into-existing":
        return []
    paths = [Path(s) for s in pm.sources]
    slug = slugify(pm.merge_target_name)
    for path in paths:
        if path.stem != pm.merge_target_name and slugify(path.stem) != slug:
            # A proposal keyed on the page NAME, on a ``<uid>-<slug>.md`` page.
            text = _read_text(path)
            uid = str(parse_frontmatter(text)[0].get("uid") or "") if text else ""
            if not uid or slugify(path.stem) != slugify(f"{uid}-{slug}"):
                continue
            return fold_drops(pm, path, paths)
        else:
            return fold_drops(pm, path, paths)
    return []


# ---------------------------------------------------------------------------
# Replacing a queued draft
# ---------------------------------------------------------------------------


def draft_digest(draft: str) -> str:
    """Digest of a draft's content, ignoring engine bookkeeping."""
    meta, body = _draft_parts(draft)
    kept = {k: v for k, v in meta.items() if k not in AUDIT_BOOKKEEPING_KEYS}
    return hashlib.sha256(value_key([kept, body.strip()]).encode()).hexdigest()[:16]


def digest_sentence(draft: str) -> str:
    """The rationale sentence recording what the scan generated."""
    return f" Scan draft digest: {draft_digest(draft)}."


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
            text = _read_text(Path(source))
            return text is None or draft_digest(pm.draft_merged_body) != draft_digest(text)
    return True


def may_replace(old: PendingMerge, new: PendingMerge) -> bool:
    """Whether the scan may rewrite the open block *old* as *new*."""
    if old.resolved or draft_was_edited(old):
        return False
    same = draft_digest(old.draft_merged_body) == draft_digest(new.draft_merged_body)
    return not (same and old.rationale.strip() == new.rationale.strip())
