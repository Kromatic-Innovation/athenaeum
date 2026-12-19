# SPDX-License-Identifier: Apache-2.0
"""Content hash of a page's claim content (issue athenaeum#712) — tier 0 foundation.

:func:`content_hash` hashes a page's frontmatter and body, leaving out the
system-authored keys in :data:`SYSTEM_METADATA_KEYS`. The verdict ledger
(:mod:`athenaeum.verdicts`), the comparator, the pending-merges queue and the
raise projection all key on it, so it lives here, below all of them, and
depends only on :func:`athenaeum.models.parse_frontmatter`.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date

from athenaeum.models import parse_frontmatter

#: Frontmatter keys treated as SYSTEM-AUTHORED METADATA (issue athenaeum#712 AC):
#: coordinates, breadcrumbs, predicate annotations, and tier flags. These are
#: written BY the verdict/comparator system's own downstream consumers, never
#: by the human/source author, so they are excluded from :func:`content_hash`
#: — otherwise the verdict system would trigger its own re-comparison waves
#: by writing its own outputs onto a page (the exact loop AC this guards).
#: No dimension/coordinate registry exists yet (that is a separate, future
#: child of athenaeum#709; this issue only records ``registry_epoch``/``tree_epoch``
#: as opaque basis fields) — this is therefore a deliberately small, explicit,
#: reversible set of key names rather than a lookup into a registry that does
#: not exist. Recorded as a reversible default per the dispatch's ambiguity
#: policy; extend this set (never silently repurpose it) when the dimension
#: registry lands and defines the real key vocabulary.
#: ``raised_from`` is here because the raise protocol updates its ``seq`` and
#: ``watch`` on a copy whose content has not changed (athenaeum#2799).
SYSTEM_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "coords",
        "coordinates",
        "coord_origins",
        "breadcrumb",
        "breadcrumbs",
        "predicate",
        "predicates",
        "predicate_instrument",
        "tier",
        "tier_flags",
        "raised_from",
    }
)


def _json_default(value: object) -> str:
    """Fallback encoder for frontmatter scalars ``json.dumps`` can't serialize.

    PyYAML's implicit resolver loads UNQUOTED ISO-date/datetime frontmatter
    (``created: 2026-08-25``) as :class:`datetime.date`/:class:`datetime.datetime`
    objects, not ``str`` — ``json.dumps`` has no native encoding for those and
    raises ``TypeError`` (issue athenaeum#1281; ~40% of the live wiki corpus
    carries a bare date somewhere in frontmatter and failed to hash at all).

    ``isoformat()`` keeps the encoding STABLE — same string every run, same
    across Python versions, no locale/timezone-formatting variance — and, as
    a bonus, makes a bare date and an explicitly-quoted date STRING of the
    same value hash identically: ``json.dumps`` re-encodes whatever this
    returns through its normal string path, so ``date(2026, 8, 25)`` and the
    string ``"2026-08-25"`` land in the canonical payload the same way. Both
    are the same logical claim content; only YAML's implicit tag differed.

    ``datetime.datetime`` is a subclass of ``datetime.date``, so the single
    ``isinstance`` check below covers both. Anything else PyYAML can hand
    back for an unencodable *value* — ``yaml.safe_load`` does construct
    non-date exotics, e.g. ``set`` from ``!!set`` and ``bytes`` from
    ``!!binary`` — falls back to ``str()`` instead of raising. That fallback
    is NOT guaranteed stable across processes for unordered collection
    types (a ``set``'s iteration order depends on ``PYTHONHASHSEED``), so it
    keeps ``content_hash`` from raising but does not make it a total
    *deterministic* function on every input; see athenaeum#1281 review F3
    for a demonstrated cross-seed digest divergence on an unreachable-today
    ``!!set`` value.

    This ``default=`` hook only ever runs for dict *values* ``json.dumps``
    rejects — ``sort_keys=True`` raises on a non-``str`` dict *key* before
    the encoder ever calls ``default=``, so a frontmatter page with a date,
    bool, or int key (including the YAML 1.1 Norway-case keys ``no:`` /
    ``on:`` / ``yes:``) still raises ``TypeError`` exactly as it did before
    this fix. ``content_hash`` is a total function over unencodable
    *values*, not over arbitrary frontmatter.
    """
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def content_hash(page_text: str) -> str:
    """SHA-256 hash over a page's CLAIM CONTENT only.

    Excludes :data:`SYSTEM_METADATA_KEYS` from the frontmatter before
    hashing (coordinates, breadcrumbs, predicate annotations, tier flags —
    system-authored metadata that lives in the basis separately, never in
    the hash). The body text is always included verbatim.

    This is the exact guard the issue's AC names: "writing system metadata
    to a page leaves its content hash unchanged" — see
    ``tests/test_verdicts.py::test_content_hash_excludes_system_metadata``.

    Frontmatter scalars that ``json.dumps`` cannot natively encode (notably
    unquoted ISO dates, which PyYAML loads as :class:`datetime.date` — issue
    athenaeum#1281) are rendered via :func:`_json_default` instead of raising.
    This ``default=`` hook is only ever CALLED for values the encoder would
    otherwise reject, so pages whose frontmatter is already all
    str/int/float/bool/None/list/dict (i.e. every page that hashed
    successfully before this fix) take the exact same code path and produce
    the exact same hash as before — see
    ``tests/test_verdicts.py::test_content_hash_unchanged_for_existing_all_string_page``.
    """
    meta, body = parse_frontmatter(page_text)
    if not isinstance(meta, dict):
        meta = {}
    claim_meta = {k: v for k, v in meta.items() if k not in SYSTEM_METADATA_KEYS}
    canonical = (
        json.dumps(claim_meta, sort_keys=True, ensure_ascii=False, default=_json_default)
        + "\n"
        + body
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = ["SYSTEM_METADATA_KEYS", "content_hash"]
