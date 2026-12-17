# SPDX-License-Identifier: Apache-2.0
"""Person-wiki dedupe — find HIGH-confidence duplicate pairs and merge them.

Ported from the cwc-side scripts ``find_duplicate_persons.py`` and
``merge_duplicate_persons.py``. Behavior preserved for the HIGH-confidence
tier (apollo_id / linkedin_url / exact normalized name); MEDIUM-tier
fuzzy-name matching is intentionally dropped from the public API surface
because it requires human triage and the CSV worksheet round-trip — that
workflow stays in the cwc scripts.

Per-claim provenance preservation (issue athenaeum#90):

- Scalar fields: canonical wins; canonical's ``field_sources.<field>``
  is preserved verbatim.
- List fields (emails, tags, aliases, …): the union of values is taken
  with canonical-first ordering. When the absorbed wiki carried a
  ``field_sources.<list_field>`` for a list whose values came from it,
  that attribution survives in the merged ``field_sources`` map: the
  canonical's entry wins on the key (matches the canonical-first list
  ordering) but if canonical had no entry, the absorbed entry is kept.
- Wiki-level ``source``: canonical wins. The absorbed wiki's
  ``source`` is recorded in a merge audit trail under
  ``merged_from_sources: {<absorbed_uid>: <absorbed_source>}`` so
  attribution is recoverable without resurrecting the absorbed file.

Idempotence: ``merge_duplicate_persons(..., apply=True)`` is a no-op on
already-merged pairs (absorbed file missing → ``already_merged`` count).

Layering: L4 domain/pipeline module. May import L3 services (``storage``,
``models``) freely. Factoring rule: only the HIGH-confidence
apollo_id/linkedin_url/exact-name person-dedupe path lives here; MEDIUM-tier
fuzzy matching (human-triage CSV workflow) is deliberately NOT ported —
that stays a cwc-side script, per the module's own note above.
"""

from __future__ import annotations

import contextlib
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable

import yaml

from athenaeum import storage
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    dir_view,
    local,
    refuse_read_only_write,
)
from athenaeum.store_boundary import assert_same_surface, locator_for, same_surface
from athenaeum.store_links import admit_page_write

#: How many times a read-modify-write re-plans against a fresh read when a concurrent
#: writer changes the page between the read and the write.
_REWRITE_ATTEMPTS = 5


def _decode(raw: bytes) -> str:
    """*raw* as ``Path.read_text(encoding="utf-8")`` returned it: universal newlines."""
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _read_page_raw(path: Path) -> tuple[str, bytes]:
    """``(version, bytes)`` of the page at *path*; the version is taken before the bytes.

    A write that names the version refuses when the page changed after this read.
    :class:`FileNotFoundError` when there is no such page, as ``read_text`` raised.
    """
    pages = dir_view(path.parent).pages
    found = pages.meta(path.name)
    raw = pages.read(path.name)
    if found is None or raw is None:
        raise FileNotFoundError(f"[Errno 2] No such file or directory: {str(path)!r}")
    return found.version, raw


def _read_page(path: Path) -> tuple[str, str]:
    """``(version, text)`` of the page at *path* (see :func:`_read_page_raw`)."""
    version, raw = _read_page_raw(path)
    return version, _decode(raw)


# Honorifics + suffixes to drop before name matching.
_HONORIFICS = {
    "dr",
    "dr.",
    "mr",
    "mr.",
    "mrs",
    "mrs.",
    "ms",
    "ms.",
    "prof",
    "prof.",
    "professor",
    "sir",
    "hon",
    "hon.",
}
_SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "phd", "md", "esq"}

# Frontmatter keys merged with MAX semantics.
_MAX_KEYS_NUMERIC = {"warm_score", "meeting_count_24mo", "sent_count_24mo"}
_MAX_KEYS_DATE = {"last_touch", "updated", "apollo_enriched_on"}

# Person-dedupe strong-identifier + coalesced-namespace fields (issue
# athenaeum#2472). Which enrichment vendor a deployment uses is deployment
# policy, not engine behaviour -- these are supplied via config
# (``dedupe.strong_identifier_keys``, see
# :func:`athenaeum.config.resolve_strong_identifier_keys`), with the current
# Apollo fields shipped as the DEFAULT so an unconfigured install reproduces
# today's behaviour exactly. This tuple is the ONLY place a vendor-specific
# frontmatter field name may appear in this module.
#
# The FIRST entry is the strong-IDENTIFIER field: two person pages sharing a
# non-empty value there are a HIGH-confidence duplicate pair (mirrors the old
# hardcoded ``apollo_id`` lookup in :func:`find_duplicate_persons`). EVERY
# entry (including the first) is coalesced onto the canonical page on merge
# (mirrors the old ``_APOLLO_KEYS`` namespace-coalesce set). An explicit
# empty list (``dedupe.strong_identifier_keys: []``) disables both roles --
# no identifier match, nothing coalesced -- with no error.
_DEFAULT_STRONG_IDENTIFIER_KEYS: tuple[str, ...] = (
    "apollo_id",
    "apollo_headline",
    "apollo_location",
    "apollo_employment_history",
    "current_title",
    "current_company",
)
_LINKEDIN_KEYS = {
    "linkedin_url",
    "linkedin_position_at_connect",
    "linkedin_company_at_connect",
    "linkedin_connected_on",
}
# Base Google-contact dedup join/merge key. Always active and generic.
# Operator-specific namespace VARIANTS (extra field names that also carry a
# Google contact id) are NOT hardcoded here -- they are supplied via config
# (``dedupe.google_contact_keys``, see
# :func:`athenaeum.config.resolve_google_contact_keys`) and threaded into the
# merge, so no personal contact-namespace literal ships in the wheel
# (issue athenaeum#269). Default (no config) = base key only.
_GOOGLE_CONTACT_KEY = "google_contact"
_SOCIAL_KEYS = {
    "twitter_url",
    "github_url",
}

# Fields where "list union with canonical-first order" is the merge rule.
_LIST_UNION_KEYS = {"emails", "tags", "aliases"}

# Frontmatter fields that carry an owner's *process-context* authorship
# (issue athenaeum#263): a person fragment minted from a commit author or a
# ruling/confirmation footnote. When one of these resolves to a configured
# owner alias, the fragment auto-binds to the canonical owner instead of
# persisting standalone. A fragment whose author is NOT an owner alias is
# left untouched (false-positive guard).
_OWNER_PROCESS_FIELDS = (
    "git_author",
    "git_author_email",
    "commit_author",
    "authored_by",
    "confirmed_by",
    "ruling_by",
)


# --- Public types ---


@dataclass
class DuplicatePair:
    """A HIGH-confidence duplicate-person pair.

    Attributes:
        canonical_uid: uid of the wiki that wins the merge.
        absorbed_uid: uid of the wiki to be absorbed (deleted on apply).
        match_signal: the configured strong-identifier field name
            (``"apollo_id"`` by default; issue athenaeum#2472), or one of
            ``"linkedin_url"``, ``"google_contact"``, ``"name_exact"``, or
            an owner auto-bind signal (``"owner_uid"`` /
            ``"owner_google_contact"`` / ``"owner_name"`` /
            ``"owner_alias"`` / ``"owner_process"``).
        confidence: always ``"HIGH"`` for pairs returned by
            :func:`find_duplicate_persons` — kept on the dataclass for
            JSONL/YAML round-trip compatibility with the cwc worksheet.
        canonical_path: absolute path to the canonical wiki file.
        absorbed_path: absolute path to the absorbed wiki file.
    """

    canonical_uid: str
    absorbed_uid: str
    match_signal: str
    confidence: str = "HIGH"
    canonical_path: str = ""
    absorbed_path: str = ""


@dataclass
class MergeReport:
    """Outcome of a merge run."""

    merged: int = 0
    already_merged: int = 0
    missing_canonical: int = 0
    missing_absorbed: int = 0
    skipped_parse: int = 0
    references_rewritten: int = 0
    #: Owner addresses the merge refused to write onto a non-owner page,
    #: counted per frontmatter key (issue athenaeum#1739). Reports the KEY and
    #: the COUNT only — never the address value, which is the operator's own
    #: mailbox and has no business in a log line or a CLI summary.
    owner_addresses_dropped: dict[str, int] = field(default_factory=dict)
    #: Absorbed uids' contact records folded onto the canonical record, and
    #: the values that added (issue athenaeum#2184). Zero unless the caller
    #: passed ``contacts_root``.
    contact_records_folded: int = 0
    contact_values_added: int = 0
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False


# --- Name / URL normalization ---


def _normalize_name(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\b(dr|mr|mrs|ms|prof|hon|sir)\.(\S)", r"\1. \2", s)
    s = re.sub(r"[^\w\s.\-']", " ", s, flags=re.UNICODE)
    tokens = [
        t.strip(".")
        for t in s.split()
        if t.strip(".")
        and t not in _HONORIFICS
        and t.strip(".") not in _HONORIFICS
        and t not in _SUFFIXES
        and t.strip(".") not in _SUFFIXES
    ]
    return " ".join(tokens)


def _canonical_linkedin(url: str) -> str:
    if not url:
        return ""
    u = url.strip().lower()
    u = re.sub(r"^https?://(www\.)?", "", u)
    u = u.rstrip("/")
    u = u.split("?")[0]
    return u


# --- Owner identity (issue athenaeum#263) ---


def _owner_alias_sets(owner: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Project owner aliases into (normalized-name set, raw-handle set).

    Aliases are matched two ways because they mix display names ("Ada
    Lovelace") with handles/emails ("ada@example.com", "user_ada"): the
    normalized-name set catches name matches, the raw lowercase set catches
    handle/email matches.

    The normalized-name set holds only FULL names (>=2 tokens). A
    single-token alias (e.g. ``"Ada"``) is deliberately excluded from
    name matching so it cannot auto-bind every stranger who happens to share
    that one name to the owner (misconfiguration hardening, athenaeum#263). Such an
    alias still lives in the raw-handle set, where it only matches an
    explicit handle/process-author field — never a person's display name.
    """
    aliases = owner.get("aliases") or []
    norm: set[str] = set()
    raw: set[str] = set()
    for alias in aliases:
        s = str(alias).strip()
        if not s:
            continue
        raw.add(s.lower())
        n = _normalize_name(s)
        if n and len(n.split()) >= 2:
            norm.add(n)
    return norm, raw


# The owner-mailbox-address helper used to live here, re-scanning
# ``owner["emails"]`` plus any ``@``-bearing alias. Issue athenaeum#2210 lifted
# it to :func:`athenaeum.config.owner_addresses` so the L3 attribution seam
# (:mod:`athenaeum.pii_attribution`) can share the SAME definition without
# this L4 module's merge-guard caller importing anything new — ``config`` is
# L2, strictly below this module already. Behavior is unchanged; only the
# address lives one layer down now.


def owner_signal(meta: dict[str, Any], owner: dict[str, Any] | None) -> str | None:
    """Return the confident owner-identity signal for *meta*, else ``None``.

    Conservative by design (issue athenaeum#263): a fragment binds to the owner only on
    a CONFIDENT signal — a configured uid / google_contact match, a name or
    handle that matches a configured alias (the ``user_*`` namespace always
    counts as an owner alias), or an owner-authored process-context field
    (commit authorship / ruling-confirmation footnote) whose author resolves
    to an owner alias. A random new person matches none of these and returns
    ``None``, so it is never absorbed into the owner. Inert (``None``) when no
    owner is configured.

    Signals (most-specific first): ``owner_uid``, ``owner_google_contact``,
    ``owner_name``, ``owner_alias``, ``owner_process``.
    """
    if not owner:
        return None

    uid = str(meta.get("uid") or "").strip()
    if owner.get("uid") and uid == owner["uid"]:
        return "owner_uid"

    google_contact = str(meta.get("google_contact") or "").strip()
    if owner.get("google_contact") and google_contact == owner["google_contact"]:
        return "owner_google_contact"

    alias_norm, alias_raw = _owner_alias_sets(owner)

    def _is_owner_handle(candidate: str) -> bool:
        c = candidate.strip().lower()
        return bool(c) and (c in alias_raw or c.startswith("user_"))

    name_norm = _normalize_name(str(meta.get("name") or ""))
    if name_norm and name_norm in alias_norm:
        return "owner_name"

    # A person's display name is matched ONLY via the full-name path above —
    # never against the raw-handle set — so a single-token alias cannot
    # absorb a same-named stranger. The one exception is the ``user_*``
    # namespace, which is always an owner handle by design (single-owner KB).
    if str(meta.get("name") or "").strip().lower().startswith("user_"):
        return "owner_alias"
    page_aliases = meta.get("aliases")
    if isinstance(page_aliases, list):
        for a in page_aliases:
            if _is_owner_handle(str(a)):
                return "owner_alias"

    for fld in _OWNER_PROCESS_FIELDS:
        val = meta.get(fld)
        if val is None:
            continue
        sval = str(val)
        sval_norm = _normalize_name(sval)
        if _is_owner_handle(sval) or (sval_norm and sval_norm in alias_norm):
            return "owner_process"

    return None


# --- Wiki loading ---


def _wiki_arg(res: storage.Resolved, wiki_dir: Path) -> Any:
    """What a caller that resolved its wiki to *res* hands a store-taking reader
    (athenaeum#3919).

    The store, when *res* names its default wiki: the reader finds the same directory
    through it and the call crosses no path seam. A surface's root is not the store's
    wiki directory, and the store alone would drop that location, so the directory
    stays what is passed.
    """
    if res.location in (None, storage.DEFAULT_ADAPTER_NAME):
        return res.store
    return wiki_dir


def _load_persons(store: storage.StoreArg, identifier_key: str | None) -> list[dict[str, Any]]:
    """Load person pages under *wiki_root*.

    ``identifier_key`` is the configured strong-identifier frontmatter field
    (the first entry of ``dedupe.strong_identifier_keys``, or ``None`` when
    the configured list is empty -- see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`). Its value lands on
    ``"strong_id"`` for :func:`find_duplicate_persons` to group on.
    """
    res = storage.merge_legacy(store, kind="wiki_root")
    wiki_root = storage.legacy_path(res, "wiki_root")
    persons: list[dict[str, Any]] = []
    view = dir_view(wiki_root)
    names = sorted(
        found.key.name for found in view.files.list(recursive=False, pattern="*.md")
    )
    for name in names:
        path = wiki_root / name
        if name.startswith("_"):
            continue
        try:
            raw = view.pages.read(name)
            if raw is None:
                continue
            text = _decode(raw)
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            # The persons found decide a merge: a refusal is not "skip this page".
            raise
        except (OSError, UnicodeDecodeError):
            continue
        meta, _body = parse_frontmatter(text)
        if not meta or meta.get("type") != "person":
            continue
        name = str(meta.get("name") or "")
        uid = str(meta.get("uid") or "")
        if not name or not uid:
            continue
        emails = meta.get("emails") or []
        if not isinstance(emails, list):
            emails = []
        persons.append(
            {
                "path": path,
                "uid": uid,
                "name": name,
                "normalized": _normalize_name(name),
                "emails": [str(e).lower() for e in emails],
                "linkedin": _canonical_linkedin(str(meta.get("linkedin_url") or "")),
                "strong_id": str(meta.get(identifier_key) or "") if identifier_key else "",
                "google_contact": str(meta.get("google_contact") or "").strip(),
                "warm_score": meta.get("warm_score"),
                "updated": str(meta.get("updated") or ""),
                "meta": meta,
            }
        )
    return persons


# --- Discovery ---


def _pair_key(uid_a: str, uid_b: str) -> tuple[str, str]:
    return (uid_a, uid_b) if uid_a < uid_b else (uid_b, uid_a)


def _pick_canonical(
    a: dict[str, Any], b: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Carries the configured strong identifier > warm_score > emails > updated."""

    def score(p: dict[str, Any]) -> tuple[int, float, int, str]:
        try:
            ws = float(p["warm_score"] or 0)
        except (ValueError, TypeError):
            ws = 0.0
        return (1 if p["strong_id"] else 0, ws, len(p["emails"]), p["updated"])

    return (a, b) if score(a) >= score(b) else (b, a)


def find_duplicate_persons(
    store: storage.StoreArg | None = None,
    owner: dict[str, Any] | None = None,
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[DuplicatePair]:
    """Surface HIGH-confidence duplicate-person pairs.

    HIGH-confidence signals (preserved from the cwc-side script):

    - shared configured strong identifier (the FIRST entry of
      *strong_identifier_keys* -- ``apollo_id`` by default; issue
      athenaeum#2472)
    - shared canonicalized ``linkedin_url``
    - shared ``google_contact`` (issue athenaeum#263)
    - exact-match normalized ``name`` (group size 2 or 3 — name buckets
      with 4+ wikis are dropped here as common-name false-positives,
      matching the script's MEDIUM downgrade)

    ``strong_identifier_keys`` (resolve it via
    :func:`athenaeum.config.resolve_strong_identifier_keys`) lists the
    frontmatter fields treated as strong identifiers for person dedupe; the
    default reproduces today's shipped behaviour exactly via the current
    Apollo fields (see :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`). Only the
    FIRST entry drives matching here -- the full list additionally drives
    merge-time coalescing in :func:`merge_duplicate_persons`. An empty list
    disables the strong-identifier signal entirely (no error): pairs still
    surface via ``linkedin_url`` / ``google_contact`` / name.

    When *owner* is supplied (see :func:`athenaeum.config.resolve_owner`)
    and the canonical owner page (``uid == owner["uid"]``) is present, any
    page that yields an :func:`owner_signal` auto-binds to that canonical
    owner — the owner stays a singleton instead of fragmenting across
    process-context fragments and ``user_*`` aliases (issue athenaeum#263). The owner
    pass runs first and forces the configured owner as canonical, so a
    coincidental strong-identifier/name signal cannot make a fragment win
    the merge. When *owner* is ``None`` this is fully inert.

    The MEDIUM tier (fuzzy-name token Jaccard ≥ 0.8) is intentionally
    not surfaced through this API — that path requires human triage via
    the CSV worksheet workflow which lives in the cwc scripts.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki_path = storage.legacy_path(res, "wiki_root")
    keys = tuple(strong_identifier_keys)
    identifier_key = keys[0] if keys else None
    wiki_arg = _wiki_arg(res, wiki_path)
    persons = _load_persons(wiki_arg, identifier_key)
    locator = locator_for(wiki_arg)
    seen: dict[tuple[str, str], DuplicatePair] = {}

    def record(
        a: dict[str, Any],
        b: dict[str, Any],
        signal: str,
        forced_canonical: dict[str, Any] | None = None,
    ) -> None:
        if a["uid"] == b["uid"]:
            return
        # athenaeum#2619: a merge never crosses a surface.
        if locator.surfaces and not same_surface(locator, a["path"], b["path"]):
            return
        key = _pair_key(a["uid"], b["uid"])
        if key in seen:
            return  # first signal wins (owner > strong-id > linkedin > gc > name)
        if forced_canonical is not None:
            canonical = forced_canonical
            absorbed = b if a["uid"] == forced_canonical["uid"] else a
        else:
            canonical, absorbed = _pick_canonical(a, b)
        seen[key] = DuplicatePair(
            canonical_uid=canonical["uid"],
            absorbed_uid=absorbed["uid"],
            match_signal=signal,
            confidence="HIGH",
            canonical_path=str(canonical["path"]),
            absorbed_path=str(absorbed["path"]),
        )

    # Owner auto-bind (issue athenaeum#263) — runs FIRST so the configured owner is
    # forced as canonical before any apollo/name signal can claim the pair.
    if owner and owner.get("uid"):
        canonical_owner = next((p for p in persons if p["uid"] == owner["uid"]), None)
        if canonical_owner is not None:
            for p in persons:
                if p["uid"] == canonical_owner["uid"]:
                    continue
                signal = owner_signal(p["meta"], owner)
                if signal:
                    record(canonical_owner, p, signal, forced_canonical=canonical_owner)

    by_strong_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["strong_id"]:
            by_strong_id[p["strong_id"]].append(p)
    for group in by_strong_id.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], identifier_key or "")

    by_linkedin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["linkedin"]:
            by_linkedin[p["linkedin"]].append(p)
    for group in by_linkedin.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], "linkedin_url")

    by_google: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["google_contact"]:
            by_google[p["google_contact"]].append(p)
    for group in by_google.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], "google_contact")

    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in persons:
        if p["normalized"]:
            by_name[p["normalized"]].append(p)
    for group in by_name.values():
        # 2-3 wikis with the same normalized name = HIGH; 4+ = ambiguous
        # common name (the cwc script flags those MEDIUM and routes to
        # the CSV; here we drop them since this API is HIGH-only).
        if len(group) < 2 or len(group) > 3:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                record(group[i], group[j], "name_exact")

    return list(seen.values())


# --- Merge primitives (provenance-aware) ---


def _union_list(a: list | None, b: list | None) -> list:
    out: list = []
    seen_keys: set = set()
    for item in (a or []) + (b or []):
        key = repr(item) if isinstance(item, (dict, list)) else item
        if key not in seen_keys:
            seen_keys.add(key)
            out.append(item)
    return out


def _coalesce(a: Any, b: Any) -> Any:
    return a if a else b


def _max_numeric(a: Any, b: Any) -> Any:
    def f(x: Any) -> float:
        try:
            return float(x)
        except (TypeError, ValueError):
            return float("-inf")

    if a is None:
        return b
    if b is None:
        return a
    return a if f(a) >= f(b) else b


def _max_date(a: Any, b: Any) -> Any:
    if not a:
        return b
    if not b:
        return a
    return a if str(a) >= str(b) else b


def _value_to_source_map(
    side_fs_entry: Any,
    side_field_value: Any,
) -> dict[str, Any]:
    """Project one side's ``field_sources.<k>`` entry to ``{repr(value): source}``.

    - Per-value list shape → walk records, key by ``repr(record["value"])``.
    - Legacy str/dict shape → applies to every value in that side's
      underlying field list (``side_field_value`` if list, else single
      value); each gets the same source.
    - Anything else → empty map.
    """
    out: dict[str, Any] = {}
    if isinstance(side_fs_entry, list):
        for entry in side_fs_entry:
            if isinstance(entry, dict) and "value" in entry and "source" in entry:
                out[repr(entry["value"])] = entry["source"]
        return out
    if side_fs_entry is None:
        return out
    # Legacy: one source for the whole field. Broadcast across the side's
    # actual list values (if any) so per-value union can absorb them.
    if isinstance(side_field_value, list):
        for v in side_field_value:
            out[repr(v)] = side_fs_entry
    elif side_field_value is not None:
        out[repr(side_field_value)] = side_fs_entry
    return out


def _build_per_value_field_sources(
    merged_list: list,
    canonical_fs_entry: Any,
    canonical_field_value: Any,
    absorbed_fs_entry: Any,
    absorbed_field_value: Any,
) -> list[dict[str, Any]]:
    """Build the per-value list shape for one list-typed field.

    Canonical-wins-per-value: for each value in the merged list (post-
    union), use canonical's source if known, else absorbed's. Values
    with no attribution on either side are omitted (no dangling stale
    entries — the field's value is still present, just unattributed).
    """
    canon_map = _value_to_source_map(canonical_fs_entry, canonical_field_value)
    absorb_map = _value_to_source_map(absorbed_fs_entry, absorbed_field_value)
    out: list[dict[str, Any]] = []
    for v in merged_list:
        key = repr(v)
        if key in canon_map:
            out.append({"value": v, "source": canon_map[key]})
        elif key in absorb_map:
            out.append({"value": v, "source": absorb_map[key]})
    return out


def _merge_field_sources(
    canonical_meta: dict[str, Any],
    absorbed_meta: dict[str, Any],
    merged_meta: dict[str, Any],
) -> dict[str, Any] | None:
    """Build the merged ``field_sources`` map.

    Rules (per athenaeum#90 + athenaeum#102):

    - For SCALAR fields: canonical's ``field_sources.<key>`` wins;
      absorbed-only entries carry forward.
    - For LIST fields: emit the per-value list-of-records shape (issue
      athenaeum#102 design lock §2). Canonical wins per value; absorbed-only
      values bring their own attribution. Legacy single-source entries
      on either side broadcast across that side's underlying values
      before merging.
    - Keys whose merged value is absent from the merged frontmatter are
      pruned (don't keep dangling attributions).
    """
    cfs = canonical_meta.get("field_sources") or {}
    afs = absorbed_meta.get("field_sources") or {}
    if not isinstance(cfs, dict):
        cfs = {}
    if not isinstance(afs, dict):
        afs = {}
    if not cfs and not afs:
        return None
    merged: dict[str, Any] = {}
    all_keys: set[str] = set(cfs) | set(afs)
    for k in all_keys:
        if k not in merged_meta:
            continue  # prune dangling
        merged_val = merged_meta[k]
        if isinstance(merged_val, list):
            # Per-value shape for list fields (athenaeum#102).
            per_value = _build_per_value_field_sources(
                merged_val,
                cfs.get(k),
                canonical_meta.get(k),
                afs.get(k),
                absorbed_meta.get(k),
            )
            if per_value:
                merged[k] = per_value
        else:
            # Scalar field: canonical wins; absorbed-only carries forward.
            if k in cfs:
                merged[k] = cfs[k]
            elif k in afs:
                merged[k] = afs[k]
    return merged or None


def _merge_meta(
    canonical: dict[str, Any],
    absorbed: dict[str, Any],
    absorbed_uid: str,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    dropped: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Merge *absorbed*'s frontmatter into *canonical*'s.

    ``strong_identifier_keys`` (resolve it via
    :func:`athenaeum.config.resolve_strong_identifier_keys`; issue
    athenaeum#2472) lists the frontmatter fields coalesced as the configured
    vendor-enrichment namespace (canonical wins, absorbed-only carries
    forward) -- the current Apollo fields by default (see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`), reproducing today's shipped
    behaviour exactly. An empty list coalesces none of them.

    ``owner`` (see :func:`athenaeum.config.resolve_owner`) arms the
    owner-address guard (issue athenaeum#1739): when an owner is configured and
    the canonical page is NOT the owner's, no ``emails`` entry matching an
    owner address is written. Import fragments carrying the operator's own
    mailbox otherwise propagate it onto whichever unrelated contact they
    merge with — a contamination that passes every downstream check because
    the record also carries a correct address.

    The guard filters the VALUE WRITTEN, not just absorbed's contribution, so
    a canonical page that was already contaminated does not keep the address
    merely by having held it first. Merging into the owner's own page is
    untouched: the owner keeps the owner's addresses.

    ``dropped`` is an optional accumulator; when supplied, dropped entries are
    counted into it per key (never the address value itself).
    """
    out = dict(canonical)

    # Owner-address guard (issue athenaeum#1739). Inert when no owner is
    # configured, and inert when the canonical page IS the owner — the
    # owner-signal test is the same one the athenaeum#263 auto-bind path uses, so
    # "is this the owner" has exactly one definition in this module.
    owner_addresses: set[str] = set()
    if owner and owner_signal(canonical, owner) is None:
        from athenaeum.config import owner_addresses as _resolve_owner_addresses

        owner_addresses = _resolve_owner_addresses(owner)

    # List unions
    for k in _LIST_UNION_KEYS:
        merged = _union_list(canonical.get(k), absorbed.get(k))
        if k == "emails" and owner_addresses:
            kept = [
                e for e in merged if str(e).strip().lower() not in owner_addresses
            ]
            n_dropped = len(merged) - len(kept)
            if n_dropped:
                if dropped is not None:
                    dropped[k] = dropped.get(k, 0) + n_dropped
                merged = kept
                # An all-owner-address list collapses to empty; write the
                # empty list rather than leaving canonical's stale value in
                # ``out``, which would resurrect what we just refused.
                out[k] = merged
        if merged:
            out[k] = merged
    if absorbed.get("name") and absorbed["name"] != canonical.get("name"):
        out["aliases"] = _union_list(out.get("aliases"), [absorbed["name"]])

    # Google fields -- the generic ``google_contact`` join key plus any
    # operator-configured namespace variants (issue athenaeum#269). Variant field
    # names come from config, never hardcoded, so no personal contact
    # namespace literal ships in source. Default (empty extras) coalesces
    # only the base key.
    extra_google_keys = tuple(google_contact_keys)
    for k in (_GOOGLE_CONTACT_KEY, *extra_google_keys):
        merged_v = _coalesce(canonical.get(k), absorbed.get(k))
        if merged_v:
            out[k] = merged_v
    if (
        canonical.get(_GOOGLE_CONTACT_KEY)
        and absorbed.get(_GOOGLE_CONTACT_KEY)
        and canonical[_GOOGLE_CONTACT_KEY] != absorbed[_GOOGLE_CONTACT_KEY]
    ):
        for kspec in extra_google_keys:
            if absorbed.get(kspec) and not canonical.get(kspec):
                out[kspec] = absorbed[kspec]

    # Configured strong-identifier namespace (Apollo fields by default;
    # issue athenaeum#2472) + LinkedIn + social URL coalesce
    for k in set(strong_identifier_keys) | _LINKEDIN_KEYS | _SOCIAL_KEYS:
        merged_v = _coalesce(canonical.get(k), absorbed.get(k))
        if merged_v is not None:
            out[k] = merged_v

    # MAX-merge numeric/date fields
    for k in _MAX_KEYS_NUMERIC:
        merged_v = _max_numeric(canonical.get(k), absorbed.get(k))
        if merged_v is not None and merged_v != float("-inf"):
            out[k] = merged_v
    for k in _MAX_KEYS_DATE:
        merged_v = _max_date(canonical.get(k), absorbed.get(k))
        if merged_v:
            out[k] = merged_v

    # Stamp updated + audit trail
    out["updated"] = date.today().isoformat()
    merged_from = list(out.get("merged_from") or [])
    if absorbed_uid not in merged_from:
        merged_from.append(absorbed_uid)
    out["merged_from"] = merged_from

    # Wiki-level source: canonical wins; absorbed source archived.
    absorbed_source = absorbed.get("source")
    if absorbed_source is not None:
        mfs = dict(out.get("merged_from_sources") or {})
        mfs[absorbed_uid] = absorbed_source
        out["merged_from_sources"] = mfs

    # Per-claim field_sources merge
    new_fs = _merge_field_sources(canonical, absorbed, out)
    if new_fs is not None:
        out["field_sources"] = new_fs
    elif "field_sources" in out:
        del out["field_sources"]

    return out


def _merge_body(canonical_body: str, absorbed_body: str, absorbed_uid: str) -> str:
    absorbed_stripped = (absorbed_body or "").strip()
    if not absorbed_stripped:
        return canonical_body
    canonical_stripped = (canonical_body or "").strip()
    if not canonical_stripped:
        return absorbed_body
    if absorbed_stripped in canonical_stripped:
        return canonical_body
    return (
        canonical_body.rstrip()
        + "\n\n"
        + f"## Merged from {absorbed_uid}\n\n"
        + absorbed_stripped
        + "\n"
    )


def _add_counts(into: dict[str, int] | None, counts: dict[str, int]) -> None:
    if into is not None:
        for key, count in counts.items():
            into[key] = into.get(key, 0) + count


def _perform_merge(
    canonical_path: Path,
    absorbed_path: Path,
    dry_run: bool,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    dropped: dict[str, int] | None = None,
    store: storage.StoreArg | None = None,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> str:
    res = (
        None
        if store is None and wiki_root is None
        else storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    )
    wiki_path = None if res is None else storage.legacy_path(res, "wiki_root")
    canonical_pages = dir_view(canonical_path.parent).pages
    absorbed_pages = dir_view(absorbed_path.parent).pages
    # The canonical as it stood before this call wrote anything, and the version of what
    # this call last wrote to it (``None`` until a write landed).
    canonical_version, canonical_raw = _read_page_raw(canonical_path)
    written: str | None = None
    merged_outcome = ""
    for _attempt in range(_REWRITE_ATTEMPTS):
        try:
            absorbed_version, absorbed_text = _read_page(absorbed_path)
        except FileNotFoundError:
            if written is not None:
                return merged_outcome  # another writer removed it: the merge is complete
            raise
        canonical_text = _decode(canonical_raw)
        cmeta, cbody = parse_frontmatter(canonical_text)
        ameta, abody = parse_frontmatter(absorbed_text)
        if not cmeta or not ameta:
            return f"SKIP_PARSE:{canonical_path.name}|{absorbed_path.name}"
        canonical_uid = str(cmeta.get("uid") or "")
        absorbed_uid = str(ameta.get("uid") or "")
        if not canonical_uid or not absorbed_uid:
            return f"SKIP_NO_UID:{absorbed_path.name}"

        # Counts of this plan only: a plan that is re-made after a conflict adds none.
        plan_dropped: dict[str, int] = {}
        new_meta = _merge_meta(
            cmeta,
            ameta,
            absorbed_uid,
            google_contact_keys=google_contact_keys,
            strong_identifier_keys=strong_identifier_keys,
            owner=owner,
            dropped=plan_dropped,
        )
        new_body = _merge_body(cbody, abody, absorbed_uid)
        new_text = render_frontmatter(new_meta) + "\n" + new_body

        if dry_run:
            _add_counts(dropped, plan_dropped)
            return f"WOULD_MERGE:{absorbed_uid}->{canonical_uid}"

        if (
            res is not None
            and wiki_path is not None
            and not admit_page_write(
                _wiki_arg(res, wiki_path), canonical_path, new_text, source="dedupe-merge"
            )
        ):
            _add_counts(dropped, plan_dropped)
            return f"REFUSED_STORE_LINK:{absorbed_uid}->{canonical_uid}"
        merged_outcome = f"MERGED:{absorbed_uid}->{canonical_uid}"
        try:
            written = canonical_pages.put(
                canonical_path.name,
                new_text.encode("utf-8"),
                expect=canonical_version if written is None else written,
            )
        except ConflictError:
            # The canonical changed under the merge: plan again from what is there now.
            canonical_version, canonical_raw = _read_page_raw(canonical_path)
            written = None
            continue
        try:
            absorbed_pages.delete(absorbed_path.name, expect=absorbed_version)
        except ConflictError:
            # The absorbed page changed after it was read: plan again from the canonical
            # as it stood BEFORE this call wrote (never from the merged text, which would
            # carry the old absorbed body a second time) and the absorbed page as it is.
            continue
        _add_counts(dropped, plan_dropped)
        return merged_outcome
    if written is not None:
        # Nothing of this merge may stay behind when the absorbed page is not removed.
        with contextlib.suppress(ConflictError):
            canonical_pages.put(canonical_path.name, canonical_raw, expect=written)
    raise ConflictError(
        f"{canonical_path.name} or {absorbed_path.name} kept changing under the merge"
    )


def rewrite_references(
    absorbed_uid: str,
    canonical_uid: str,
    canonical_path: Path,
    wiki_dir: Path,
    *,
    dry_run: bool = False,
) -> int:
    """Repoint cross-references to ``absorbed_uid`` at ``canonical_uid``.

    Walks every ``*.md`` in ``wiki_dir`` and substitutes any occurrence of
    ``absorbed_uid`` with ``canonical_uid`` (flat string replace — catches
    ``[[uid]]`` body links, frontmatter list entries, and prose mentions
    alike). Idempotent: when no sibling still mentions ``absorbed_uid``,
    returns 0.

    Skips:

    - The canonical wiki itself (preserves the ``merged_from`` audit
      trail and any ``## Merged from <absorbed_uid>`` body header).
    - Files whose name starts with ``_`` (archives, indexes).

    Ports the cwc-side ``merge_duplicate_persons.py::rewrite_references``
    behavior (issue athenaeum#103). Returns the count of files rewritten; with
    ``dry_run=True``, returns the count that *would* be rewritten.

    Each rewrite is conditional on the version read; a file another writer changes is
    read again and the substitution re-applied, up to five times, then
    :class:`~athenaeum.storage.ConflictError` (the caller reports it and carries on).
    """
    n = 0
    canonical_resolved = local.probe(canonical_path).resolved
    view = dir_view(wiki_dir)
    for found in view.files.list(recursive=False, pattern="*.md"):
        name = found.key.name
        if name.startswith("_"):
            continue
        path = wiki_dir / name
        if local.probe(path).resolved == canonical_resolved:
            continue
        try:
            version, text = _read_page(path)
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            # The sweep rewrites what it reads: a refusal is not "skip this page".
            raise
        except (OSError, UnicodeDecodeError):
            continue
        for _attempt in range(_REWRITE_ATTEMPTS):
            if absorbed_uid not in text:
                break
            new_text = text.replace(absorbed_uid, canonical_uid)
            if new_text == text:
                break
            if dry_run:
                n += 1
                break
            try:
                view.pages.put(name, new_text.encode("utf-8"), expect=version)
            except ConflictError:
                # Changed under the sweep: re-apply the substitution to what is there now.
                try:
                    version, text = _read_page(path)
                except FileNotFoundError:
                    break
                continue
            n += 1
            break
        else:
            raise ConflictError(f"{path.name} kept changing under the reference rewrite")
    return n


def merge_duplicate_persons(
    pairs: Iterable[DuplicatePair],
    apply: bool = False,
    store: storage.StoreArg | None = None,
    google_contact_keys: Iterable[str] = (),
    strong_identifier_keys: Iterable[str] = _DEFAULT_STRONG_IDENTIFIER_KEYS,
    owner: dict[str, Any] | None = None,
    contacts_root: Path | None = None,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> MergeReport:
    """Merge a list of duplicate pairs.

    Idempotent: pairs whose absorbed file is already gone are counted
    under ``already_merged`` and skipped. Defaults to dry-run; pass
    ``apply=True`` to write changes. A pair whose pages keep changing under the merge
    (``ConflictError`` after five re-plans) lands in ``report.errors`` and the run goes on;
    a storage refusal propagates.

    ``wiki_root`` is used only to resolve relative paths recorded on
    :class:`DuplicatePair` — absolute paths bypass it.

    ``google_contact_keys`` lists extra operator-configured Google-contact
    namespace field-names to coalesce alongside the generic ``google_contact``
    key (issue athenaeum#269); resolve it via
    :func:`athenaeum.config.resolve_google_contact_keys`. Empty (the default)
    merges on the generic key only.

    ``strong_identifier_keys`` (issue athenaeum#2472; resolve it via
    :func:`athenaeum.config.resolve_strong_identifier_keys`) lists the
    person-dedupe vendor-enrichment namespace fields coalesced on merge --
    the current Apollo fields by default (see
    :data:`_DEFAULT_STRONG_IDENTIFIER_KEYS`), reproducing today's shipped
    behaviour exactly. An empty list coalesces none of them, with no error.

    ``owner`` (resolve it via :func:`athenaeum.config.resolve_owner`) arms the
    owner-address guard (issue athenaeum#1739): an ``emails`` entry matching one of
    the owner's own addresses is never written onto a page that is not the
    owner's. Counts land on ``MergeReport.owner_addresses_dropped``, keyed by
    frontmatter key. ``None`` (the default) leaves merge behaviour exactly as
    it was.

    ``contacts_root`` (issue athenaeum#2184; resolve it via
    :func:`athenaeum.pii.contacts_surface_root`) folds each absorbed uid's
    excluded contact record onto the canonical uid's record and retires it,
    in the same run — see :mod:`athenaeum.contact_record_fold`. ``None`` (the
    default) leaves the contacts surface untouched.
    """
    res = (
        None
        if store is None and wiki_root is None
        else storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    )
    wiki_path = None if res is None else storage.legacy_path(res, "wiki_root")
    wiki_arg = None if res is None or wiki_path is None else _wiki_arg(res, wiki_path)
    gc_keys = tuple(google_contact_keys)
    si_keys = tuple(strong_identifier_keys)
    report = MergeReport(dry_run=not apply)
    contact_index = None
    if contacts_root is not None and local.probe(Path(contacts_root)).is_dir:
        from athenaeum.pii import ExcludedRecordIndex

        contact_index = ExcludedRecordIndex(Path(contacts_root))

    # Issue athenaeum#2210 (Seer PR review): this is the real entry point
    # `dedupe persons --apply` uses to fold contact records, and it was
    # calling `fold_absorbed_contact_records` directly rather than through
    # `contact_record_fold.fold_contact_records_after_merge`, so the
    # attribution seam never ran here at all. Built once, reusing the
    # `contact_index` already constructed above and this function's own
    # pre-resolved `owner` — neither of which `build_attribution_context`'s
    # usual `config`-driven path would know to reuse (this function carries
    # no `config` dict to re-derive them from). Never built when NOT
    # applying: calling the seam at all appends a log row as its own side
    # effect, and a dry run must write nothing.
    attribution_context = None
    if apply and contact_index is not None and contacts_root is not None:
        from athenaeum import pii_attribution
        from athenaeum.storage import content_reader_for, load_entity_index

        entity_index = (
            load_entity_index(wiki_path, reader=content_reader_for(wiki_path.parent))
            if wiki_path is not None
            else None
        )
        attribution_context = pii_attribution.build_attribution_context(
            wiki_path.parent if wiki_path is not None else Path(contacts_root).parent,
            None,
            excluded_index=contact_index,
            entity_index=entity_index,
            contacts_root=Path(contacts_root),
            owner=owner,
        )

    pair_list = list(pairs)
    if wiki_path is not None:
        # athenaeum#2619: refuse BEFORE any write if any pair spans two surfaces.
        guard_locator = locator_for(wiki_arg)
        if guard_locator.surfaces:
            for pair in pair_list:
                assert_same_surface(
                    guard_locator,
                    [
                        p if p.is_absolute() else wiki_path / p
                        for p in (Path(pair.canonical_path), Path(pair.absorbed_path))
                    ],
                )

    for pair in pair_list:
        cpath = Path(pair.canonical_path)
        apath = Path(pair.absorbed_path)
        if not cpath.is_absolute() and wiki_path is not None:
            cpath = wiki_path / cpath
        if not apath.is_absolute() and wiki_path is not None:
            apath = wiki_path / apath
        if not local.probe(cpath).exists:
            report.missing_canonical += 1
            continue
        if not local.probe(apath).exists:
            report.already_merged += 1
            continue
        pair_dropped: dict[str, int] = {}
        # Issue athenaeum#2621: never merge into or out of a page on a read-only mount.
        _ro_root = wiki_path.parent if wiki_path is not None else cpath.parent.parent
        _ro_refusal = refuse_read_only_write(
            cpath, _ro_root, op="person merge"
        ) or refuse_read_only_write(apath, _ro_root, op="person merge")
        if _ro_refusal is not None:
            report.errors.append(f"{pair.absorbed_uid}: {_ro_refusal}")
            continue
        try:
            outcome = _perform_merge(
                cpath,
                apath,
                dry_run=not apply,
                google_contact_keys=gc_keys,
                strong_identifier_keys=si_keys,
                owner=owner,
                dropped=pair_dropped,
                store=wiki_arg,
            )
        except (local.LocalRefusal, AccessDenied, BackendKeyError):
            raise
        except (OSError, UnicodeDecodeError, ConflictError) as exc:
            # A pair whose pages keep changing is reported and left for the next run.
            report.errors.append(f"{pair.absorbed_uid}: {exc}")
            continue
        if outcome.startswith("REFUSED_STORE_LINK"):
            report.errors.append(
                f"{pair.absorbed_uid}: refused, the merge would link to a more private store"
            )
        elif outcome.startswith("SKIP_PARSE"):
            report.skipped_parse += 1
        elif outcome.startswith("MERGED") or outcome.startswith("WOULD_MERGE"):
            report.merged += 1
            if contact_index is not None and contacts_root is not None:
                from athenaeum.contact_record_fold import fold_absorbed_contact_records

                fold = fold_absorbed_contact_records(
                    Path(contacts_root),
                    [(pair.absorbed_uid, pair.canonical_uid)],
                    index=contact_index,
                    dry_run=not apply,
                    attribution_context=attribution_context,
                )
                report.contact_records_folded += fold.records_folded
                report.contact_values_added += fold.values_added_total
                report.errors.extend(f"{pair.absorbed_uid}: {e}" for e in fold.errors)
            for key, count in pair_dropped.items():
                report.owner_addresses_dropped[key] = (
                    report.owner_addresses_dropped.get(key, 0) + count
                )
            # Sweep cross-uid references so siblings repoint at canonical.
            # Use the directory the canonical lives in as the wiki dir
            # (matches the existing absolute-path-first contract on
            # DuplicatePair).
            sweep_dir = cpath.parent if local.probe(cpath.parent).exists else wiki_path
            if sweep_dir is not None:
                try:
                    report.references_rewritten += rewrite_references(
                        absorbed_uid=pair.absorbed_uid,
                        canonical_uid=pair.canonical_uid,
                        canonical_path=cpath,
                        wiki_dir=sweep_dir,
                        dry_run=not apply,
                    )
                except (local.LocalRefusal, AccessDenied, BackendKeyError):
                    raise
                except (OSError, ConflictError) as exc:
                    report.errors.append(
                        f"rewrite_references {pair.absorbed_uid}: {exc}"
                    )
    return report


# --- Report I/O for CLI plumbing ---


def pairs_to_yaml(pairs: list[DuplicatePair]) -> str:
    """Serialize pairs as a YAML document (list of dicts)."""
    return yaml.safe_dump(
        [asdict(p) for p in pairs],
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )


def pairs_from_yaml(text: str) -> list[DuplicatePair]:
    """Parse pairs back from YAML produced by :func:`pairs_to_yaml`."""
    raw = yaml.safe_load(text) or []
    if not isinstance(raw, list):
        raise ValueError("dedupe report must be a YAML list")
    out: list[DuplicatePair] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"dedupe entry must be a dict, got {type(item).__name__}")
        out.append(
            DuplicatePair(
                canonical_uid=str(item["canonical_uid"]),
                absorbed_uid=str(item["absorbed_uid"]),
                match_signal=str(item["match_signal"]),
                confidence=str(item.get("confidence", "HIGH")),
                canonical_path=str(item.get("canonical_path", "")),
                absorbed_path=str(item.get("absorbed_path", "")),
            )
        )
    return out


__all__ = [
    "DuplicatePair",
    "MergeReport",
    "find_duplicate_persons",
    "owner_signal",
    "merge_duplicate_persons",
    "pairs_to_yaml",
    "pairs_from_yaml",
    "rewrite_references",
]
