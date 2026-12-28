# SPDX-License-Identifier: Apache-2.0
"""PII off-corpus — contacts surface, entity-page lint, observation log (athenaeum#427).

**Contract:** keep PII OUT of the recall-visible corpus (or, if it must live
inline, keep it flagged so every corpus consumer excludes it) — this module
never encrypts or redacts content in place. Corpus hygiene + ambient-egress
reduction, NOT encryption (see the issue's threat model: recall injects pages
into arbitrary agent prompts, so the retrieval-layer exclusion is the
cheapest egress reduction — at-rest encryption is ~pointless when the
librarian itself needs the keys). This module is the **code-only slice**:
migrating live entity pages to durable-IDs-only is operator task athenaeum#437 (out of
scope); wiring "retracting an observation flags a dependent merge" is the
retraction cascade, athenaeum#435 (out of scope, blocked on athenaeum#425's merge-provenance
model).

**Relationship to :mod:`athenaeum.outbound_pii`** (read that module's
docstring for its half): this module screens content that STAYS in the
corpus (entity pages, the observation ledger); ``outbound_pii`` screens text
about to LEAVE the system (an email draft, a Buffer post). Different
surfaces, different lifecycles — kept as separate modules on purpose, though
``outbound_pii`` imports this module's compiled detection regexes so there is
one definition of "what an email/phone looks like" shared by both.

**Layering:** L3 service. Imports :mod:`athenaeum.storage` (L2),
:mod:`athenaeum.models` (L1), and :mod:`athenaeum.storage.filestore` (L0) at module
scope — all strictly lower layers, so this remains a one-way edge. Consumed
by :mod:`athenaeum.search` (the ``is_pii_flagged`` corpus-exclusion
predicate), by the merge-candidate discovery in :mod:`athenaeum.wiki_dedupe`,
and by :mod:`athenaeum.librarian`'s ``tier0_bounce_mark`` (issue athenaeum#765) —
never the reverse.

Five pieces, in the order the issue settles them:

1. **Contacts surface** (:func:`contacts_surface_root` / :func:`is_pii_class`)
   — a thin convenience wrapper over :mod:`athenaeum.storage`'s athenaeum#429 adapter
   layer. This module does NOT hardcode ``~/knowledge/contacts/`` in any
   corpus consumer: the path is an adapter-config choice (see
   ``athenaeum.yaml``'s ``storage.mapping: {pii: excluded}`` example), and
   every embed/recall/merge consumer excludes the resolved surface root **by
   construction** because it lives outside ``wiki/`` + the configured
   ``recall.extra_intake_roots`` (the same by-construction property
   :mod:`tests.test_storage`'s ``TestByConstructionExclusion`` already proves
   for athenaeum#429's adapter layer in general). This module's ``contacts_surface_root``
   is just the writer-facing convenience that resolves to that same excluded
   root under the conventional ``pii`` entity class.

2. **Entity-page lint** (:data:`PII_FLAG`) — flags durable/archival-contact
   confusion on a page that stays IN the corpus: an entity page should carry
   only durable identifiers (name, LinkedIn, record id, Google-Contact id);
   inline ``emails:`` / ``phones:`` frontmatter is flagged as a validation
   warning by :class:`athenaeum.schemas.WikiBase`'s ``_warn_inline_contact_fields``
   validator, mirroring the athenaeum#424 ``memory_class`` precedent — recoverable,
   not a hard failure, because migrating existing pages is athenaeum#437. The
   body-text half of the same check (an email/phone-shaped string in the
   page body) is the corpus-wide sweep below (point 2b, :func:`scan_corpus_pii`
   / ``athenaeum storage lint-pii``), which has access to the body a
   frontmatter-only pydantic validator does not. ``pii: true`` is the
   belt-and-suspenders flag an operator can set on a page that legitimately
   carries PII inline in narrative; every corpus consumer additionally
   excludes a ``pii: true`` page even when it is NOT on the excluded surface
   (see point 3).

3. **Corpus-consumer wiring for ``pii: true``** — :func:`is_pii_flagged`
   is the single predicate (mirrors :func:`athenaeum.authority.is_pointer_stub`)
   consulted by :mod:`athenaeum.search` (embed index build + keyword
   scan-on-query) and :mod:`athenaeum.wiki_dedupe` (merge-candidate
   discovery) so a flagged page is excluded from ALL THREE corpus
   capabilities without needing to move it off the default wiki surface.

4. **Observation log + supersession fold** — an append-only JSONL ledger
   recording ``(identifier, person_id, observed_at, source_msg_id)``
   mirroring :mod:`athenaeum.provenance`'s merge-provenance ledger (JSONL,
   ``O_APPEND`` + fsync, tolerant reader that skips a torn trailing line).
   ``identifier -> person`` is ~1:1 (a taken-over inbox still identifies the
   ORIGINAL person — routing is not identity) but several persons are
   allowed for a genuinely shared address, so a read returns ALL live
   attributions. Corrections are supersession records
   ``(retracts: obs_id, reason, at)`` — never edits/tombstones of the
   original observation. :func:`fold_observations` resolves "latest
   uncontradicted" per identifier via a DETERMINISTIC FOLD (sort by
   ``observed_at`` then ``obs_id`` for a stable tie-break; drop any
   observation a supersession record retracts) — deliberately NO
   clustering/similarity step, so this does not recreate the wiki-dedup
   merge problem the rest of the codebase works hard to keep separate.

5. **Hard-bounce recognition + mark** (:func:`detect_hard_bounce_fact` /
   :func:`mark_bounced`, issue athenaeum#765). A hard-bounce fact (identifier +
   diagnostic + observed date + source) arrives as an ORDINARY free-text
   raw-intake note — no new intake schema, no ``type:`` field, no dedicated
   code path (see :func:`athenaeum.tier0_marks.tier0_bounce_mark`, which is
   just one more deterministic decline-or-apply branch in the SAME tier
   dispatch every raw file already goes through). Recognition keys on a
   RFC 3463 enhanced-status-code of class ``5.x.x`` — the hard-bounce class
   — so a ``4.x`` transient diagnostic (a "potentially stale"
   case) never matches and is left untouched; this issue is scoped to hard
   bounces only. The mark itself is a VALID-TIME close
   (``valid_until``, reusing athenaeum#308's existing claim-validity mechanism —
   see :func:`athenaeum.models.valid_until_expired`) rather than a new status
   enum: "deliverable until the observed date" is exactly what that
   mechanism already expresses. The mark lives on the identifier's own
   contact-record frontmatter (upserted in place — idempotent, never
   deleted, no new ledger file); :func:`is_bounced` is the single read-side
   predicate a consumer (recall, lint) calls to tell present-but-
   non-deliverable apart from absent.

6. **One-call entity read** (:func:`read_entity`, issue athenaeum#883/#886) — the
   single sanctioned entry point for reading any entity's wiki page together
   with its excluded/contact data by uid. It is the concrete realization of
   the egress half of the two-path invariant
   (``docs/design/one-way-in-one-way-out.md`` §3) for the excluded-data surface: it
   resolves the surface root itself, so a caller supplies only a ``uid`` and a
   boolean, never a path. With inclusion off (the default), each withheld
   field is reported as a :class:`RedactionMarker` naming the field and that a
   value exists — never the value — so a caller can tell "redacted" from
   "absent" instead of both collapsing to the same missing key. Reachable
   from the MCP server (``read_entity`` tool) and ``athenaeum entity``.

   :func:`read_entities` is the BATCH form of the same read (issue
   athenaeum#877), and the one to reach for whenever more than one uid is
   resolved in a single process. ``read_entity`` rebuilds two O(corpus)
   indexes per call — the wiki :class:`~athenaeum.models.EntityIndex` and a
   full :func:`iter_contact_records` scan — which is fine for the occasional
   single lookup and quadratic-in-practice for a loop: ~28s per uid against
   the live 16,928-page store, or ~37 hours for the 4,696-person population
   ``apollo-enrich``'s weekly job resolves. ``read_entities`` builds each
   index exactly once per batch (:func:`build_contact_record_uid_index` is
   the contacts half) and returns identical values, so the fix is a cost
   change and not a semantic one. Both entry points share one assembly body
   (``_person_read_from_indexes``) so they cannot drift.

   The original person-shaped entry points (``read_person``/``read_people``,
   issue athenaeum#864/#877) were deprecated in athenaeum#887 and removed in
   athenaeum#888 once every known consumer had migrated to the generic form
   above; ``PersonRead`` (a back-compat alias of :class:`EntityRead`) was
   removed in the same change, having no remaining referrers.

7. **Facts, not verdicts** (issue athenaeum#851) — athenaeum returns what it
   knows and how it knows it; the consumer decides what to do about it.
   Concretely, an authorized reader gets, for every contact value: the value,
   its usage/provenance classification (:class:`ContactClassification`), and
   its validity state including any valid-time close
   (:class:`IdentifierValidity`) — plus, per record, the do-not-email mark
   with provenance (:class:`DoNotEmailState`). Those ride the EXISTING read
   path: ``recall(include_sensitive=True)`` and :func:`read_entity`, plus
   :func:`read_identifier_facts` for the bulk by-address case.

   **Explicit non-goal: no suppression/eligibility predicate ships here, and
   the next lane should not re-derive one.** "May I email this person" folds
   deliverability, an operator's do-not-email mark, provenance and campaign
   policy into one boolean, and that boolean is an ACTION decision belonging
   to the caller — putting it in the memory layer both moves policy into
   storage and forks the read seam athenaeum#888 is consolidating. The
   originally-filed ``suppression_state()`` was cancelled for exactly this
   reason; see athenaeum#851's decision comment and
   ``docs/extending/authorized-reader-contract.md``. (:func:`is_outreach_eligible` is
   NOT that predicate and is not a precedent for one: it reports a single
   value's usage class and deliberately does not consult bounce state — its
   own docstring says so.)

   Two properties of these facts are load-bearing and easy to lose. **Unknown
   is stated, never inferred**: :attr:`IdentifierFacts.known` positively
   distinguishes "we have never heard of this address" from "we know it and
   hold nothing against it", so a consumer cannot silently treat strangers as
   safe. And the read is **fail-closed**: an unreachable surface raises
   :class:`ExcludedSurfaceUnavailable` rather than reporting an empty result
   a caller would read as "nothing suppressed" — a false skip is recoverable
   by a human, a false send is not.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.footnote_markers import parse_footnote_definitions
from athenaeum.models import (
    FOLDED_INTO_FIELD,
    ContentReader,
    EntityIndex,
    parse_frontmatter,
    render_frontmatter,
    slugify,
    valid_until_expired,
)
from athenaeum.request_context import internal_listing
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    StorageTargetError,
    append_file,
    configured_routes,
    dir_view,
    inside_git_repository,
    load_entity_index,
    route_for,
    scan_checks,
    surface_read_permitted,
    target_root,
    vault_for_path,
    vault_page_roots,
    vault_route_for_page_type,
)
from athenaeum.storage import local as _local

log = logging.getLogger(__name__)

#: What a storage read or write can refuse with besides ``OSError``.
_STORAGE_ERRORS = (OSError, _local.LocalRefusal, BackendKeyError, ConflictError)


def _present(path: Path) -> bool:
    """True when *path* exists (a symlink is followed)."""
    return _local.probe(path).exists


def _is_directory(path: Path) -> bool:
    return _local.probe(path).is_dir


def _is_regular_file(path: Path) -> bool:
    return _local.probe(path).is_file


def _as_text(data: bytes) -> str:
    """Decode as ``Path.read_text`` does: UTF-8 with universal newlines."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _read_page_text(path: Path) -> str:
    """A page's text (a contact record or an entity page); ``FileNotFoundError`` when absent."""
    path = Path(path)
    data = dir_view(path.parent).pages.read(path.name)
    if data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return _as_text(data)


def _write_page_text(path: Path, text: str) -> None:
    """Replace a page atomically; the parent directory is created."""
    path = Path(path)
    dir_view(path.parent).pages.put(path.name, text.encode("utf-8"))


def _read_file_text(path: Path) -> str:
    """A non-page file's text; ``FileNotFoundError`` when absent."""
    path = Path(path)
    data = dir_view(path.parent).files.read(path.name)
    if data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return _as_text(data)

# ---------------------------------------------------------------------------
# 1. Contacts surface (thin convenience over the athenaeum#429 adapter layer)
# ---------------------------------------------------------------------------

#: Conventional entity-class name this module's callers route through the
#: storage-adapter layer. NOT special-cased in :mod:`athenaeum.storage` —
#: it is just a class name like any other; an operator maps it to the
#: built-in ``excluded`` adapter (or a custom one) via ``storage.mapping``
#: in ``athenaeum.yaml``. See the module docstring's point 1.
PII_ENTITY_CLASS = "pii"


def excluded_surface_root(
    entity_class: str,
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
) -> Path:
    """Resolve the on-disk root for ANY surface class (issue athenaeum#883).

    The class-parameterized generalization of :func:`contacts_surface_root`,
    which hardcoded :data:`PII_ENTITY_CLASS`. It delegates to
    :func:`athenaeum.storage.surface_root_for_class` exactly as that function
    always has — the adapter layer was already fully class-parameterized
    (athenaeum#427/#429); the caller simply never got to say which class.

    *entity_class* is the **surface class** — the ``storage.mapping`` key,
    e.g. ``"pii"`` — and NOT the wiki page's ``type:``. The distinction is
    load-bearing: a person page is ``type: person`` while its excluded record
    lives on the ``pii`` surface. This function is TOLD the surface class and
    never guesses; mapping a page class onto a surface class is a separate
    concern (:func:`surface_class_for_page_class`).

    Absent any ``storage.mapping`` entry for *entity_class*, this resolves to
    the default wiki surface — a no-op convenience, not a silent leak. The
    operator must explicitly map a class to the ``excluded`` adapter for this
    root to land outside the corpus.
    """
    return storage.record_destination(store, config, page_type=entity_class).root


def surface_class_for_page_class(
    page_class: str | None,
    config: dict[str, Any] | None,
) -> str:
    """The surface class whose excluded record holds *page_class*'s excluded fields.

    Resolution: a page type with ``storage.routes`` field rules answers the
    derived surface class its rules are held under; any other page class is
    IDENTITY (it joins a same-named surface). There is no built-in table: a
    ``person`` page's record is read through a ``storage.routes`` rule that
    names ``person``.

    Answering this question is NOT the same as deciding a join should happen.
    A page class whose mapped surface class is not actually excluded (every
    class on a base that maps only ``pii: excluded``) resolves fine here and
    must then be refused by :func:`athenaeum.storage.is_excluded` at the call
    site — otherwise a read would scan the WIKI ROOT as if it were an excluded
    surface. This function maps; the gate decides.
    """
    cls = (page_class or "").strip()
    if not cls:
        return ""
    from athenaeum.storage import configured_excluded_read_mapping

    configured = configured_excluded_read_mapping(config)
    if cls in configured:
        return configured[cls]
    return cls


def contacts_surface_root(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
) -> Path:
    """Resolve the on-disk root for the ``pii`` entity class.

    A one-line wrapper over :func:`excluded_surface_root` passing
    :data:`PII_ENTITY_CLASS`. Kept (not deleted) because it is the shape every
    existing caller in this repo and in ``apollo-enrich`` already calls; the
    generalization added a parameter, it did not move the entry point.
    """
    return excluded_surface_root(PII_ENTITY_CLASS, store, config)


def is_pii_class_excluded(config: dict[str, Any] | None) -> bool:
    """True when the ``pii`` entity class currently resolves out of the corpus.

    Convenience predicate for callers (e.g. a writer deciding where to place
    a new contact record) that want to confirm the operator has actually
    wired ``pii`` to an excluded-policy adapter before writing there.
    """
    from athenaeum.storage import is_excluded

    return is_excluded(PII_ENTITY_CLASS, config)


# ---------------------------------------------------------------------------
# 2. Entity-page lint — inline email/phone flag
# ---------------------------------------------------------------------------

#: Frontmatter flag mirroring :data:`athenaeum.authority.POINTER_STUB_FLAG`'s
#: pattern: a real bool or truthy string variant marks a page as carrying
#: PII inline in its narrative on purpose (belt-and-suspenders — the page
#: still stays in the corpus unless ALSO routed to an excluded surface).
PII_FLAG = "pii"

#: The contact field names the contact writers know how to handle, in read
#: order. This lists field names the writers understand; it is NOT a statement
#: of what is private or excluded. :data:`CONTACT_FRONTMATTER_FIELDS` (first two),
#: :data:`CONTACT_DATA_FIELDS` (all) and :data:`RECORDABLE_CONTACT_FIELDS` are
#: computed from it; :data:`CONTACT_IDENTIFIER_FIELDS` stays a separate definition.
BUILTIN_CONTACT_FIELDS: tuple[str, ...] = ("emails", "phones", "former_emails", "alt_emails")

#: Frontmatter (list-valued) fields that hold archival contact data directly,
#: per the issue's entity-page rule: entity pages carry durable identifiers
#: only (name, LinkedIn, record id, Google-Contact id); ``emails``/``phones``
#: are the two contact-data fields that must not live inline going forward.
#: Migrating pre-existing pages that already carry these is athenaeum#437 (out of
#: scope) — this module only flags, never rewrites, a page.
CONTACT_FRONTMATTER_FIELDS: tuple[str, ...] = BUILTIN_CONTACT_FIELDS[:2]

#: Frontmatter fields whose values are DURABLE IDENTIFIERS (athenaeum#427) and are
#: PRESERVED VERBATIM on an entity page even when a value is email/phone-shaped
#: — they are identity, not archival contact data. The athenaeum#479 migrator originally
#: read only ``emails:`` / ``phones:``; athenaeum#502 found the live residual lives
#: mostly in *other* keys (``aliases:``, ``former_emails:``, ``source:``, …),
#: so the migrator now detector-scans EVERY frontmatter value — but must NOT
#: rewrite these identity fields. Two distinct reasons:
#:
#: * ``uid`` / ``type`` / ``linkedin_url`` / ``google_contact*`` /
#:   ``handles_verified`` are durable identifiers (athenaeum#427). An email that has
#:   landed in one of these (a data-quality anomaly — athenaeum#502 saw one page each in
#:   ``google_contact_kromatic`` / ``linkedin_connected_on``) is NOT auto-
#:   migrated: rewriting an identity field is not mechanically safe, so it is
#:   left for the corpus-wide lint to surface and an operator to hand-fix.
#: * ``name`` / ``preferred_name`` are the ~80 pages NAMED after an email
#:   address (athenaeum#502, from the Streak email-only import). Renaming an entity page
#:   changes its slug and breaks inbound ``related:`` edges + alias resolution,
#:   so the name-is-an-email population is EXCLUDED from this automatic path and
#:   handled in its own slice. Preserving these here is exactly what keeps the
#:   migrator from silently renaming those live pages.
DURABLE_IDENTIFIER_FIELDS: frozenset[str] = frozenset(
    {
        "uid",
        "type",
        "name",
        "preferred_name",
        "linkedin_url",
        "linkedin",
        "handles_verified",
        "google_contact",
        "google_contact_kromatic",
    }
)

#: The two frontmatter fields that hold an entity page's NAME. When one of
#: these IS an email address the page is excluded from the athenaeum#502 automatic
#: migration path (renaming is unsafe — see :data:`DURABLE_IDENTIFIER_FIELDS`);
#: :func:`name_field_pii_values` reports the population (a non-empty list) so
#: the separate slice can pick it up.
NAME_FIELDS: tuple[str, ...] = ("name", "preferred_name")

#: The email-shaped pattern string behind :data:`_EMAIL_RE` below, exposed
#: PUBLICLY so a sibling module that needs "does this token look like an
#: email" can share this module's definition without importing its private
#: compiled pattern by name (issue athenaeum#2444: :mod:`athenaeum.pii_restore`
#: used to carry its own byte-identical duplicate of this regex). Good
#: enough to flag a body/narrative line as "looks like inline contact data"
#: without trying to be a fully RFC 5322-correct validator (a lint, not a
#: hard gate).
EMAIL_PATTERN: str = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"

_EMAIL_RE = re.compile(EMAIL_PATTERN)

# A conservative phone-shaped token: 7+ digits allowing common separators
# (spaces, dashes, dots, parens) and an optional leading '+' or '('.
# Deliberately permissive about separators (so "+1-555-0100" and
# "(555) 010-0100" both match) but requires enough digits that ordinary
# numbers (years, page counts, issue numbers) don't false-positive.
_PHONE_RE = re.compile(r"(?<!\w)([+(]?\d[\d\-.\s()]{6,}\d)(?!\w)")

# The phone regex above is intentionally permissive, which means digit runs
# that are NOT phone numbers slip through: dates (in any ordering), year
# ranges, bare analytics/uid id fragments, and — because the character class
# admits spaces, parens and (via `\s`) newlines — a match that RUNS PAST its
# number into an adjacent one across a separator (issue athenaeum#720: `256-257-280`
# issue-number lists, `02-08-2018` non-ISO dates, `2026-04-27)\n\n1` dates
# bleeding into the next line, `1778 (2026-08-01` version-and-date pairs). The
# classifier below narrows the match by NORMALIZATION + STRUCTURAL
# CLASSIFICATION rather than a growing literal blocklist: it segments the
# capture into digit groups and the separator runs between them and asks
# whether that structure can be a phone at all. A new separator style needs no
# new rule — it is just another separator run. Every genuine fixture phone
# carries a '+', a balanced `(area)`, or a >=10-digit national run, so none is
# mistaken for a list, a date, or a bled capture.

# One date component (1–4 digits) separated by a single `-`, `.` or `/`. Used
# order-agnostically by :func:`_looks_like_date` — which of the three numbers
# is the year is decided by value, not position, so `2015-12-03` (ISO),
# `02-08-2018` (D-M-Y / M-D-Y) and `2018.08.02` (dotted) all classify as dates.
_DATE_RE = re.compile(r"^(\d{1,4})[-./](\d{1,4})[-./](\d{1,4})$")

# A plausible 4-digit calendar year (19xx / 20xx). Single source of truth for
# "is this component a year" shared by the date and year-range classifiers.
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

# Year range: two plausible calendar years joined by ANY run of `-`/`.`/space
# separators — `2019-2020`, `2020--2021` (en-dash-style double hyphen), or
# `2019.2020`. Restricting both halves to real-year prefixes keeps a local
# number like `2015-9988` (2nd half not a year) matchable.
_YEAR_RANGE_RE = re.compile(r"^(?:19|20)\d{2}[-.\s]+(?:19|20)\d{2}$")

# A bare digit run (no '+', no separators) is only phone-shaped when its digit
# count falls in the E.164-plausible band: a national number is >= 10 digits
# (NANP) and the international maximum is 15. The corpus's bare-run false
# positives (`00075741` = 8 digits, GA4 property id `387473359` = 9 digits)
# fall below that band, while a genuine bare-typed phone number (>= 10 digits)
# still matches. Runs with a '+' or separators bypass this entirely.
_BARE_PHONE_MIN_DIGITS = 10
_BARE_PHONE_MAX_DIGITS = 15


def _has_enough_digits(candidate: str, *, minimum: int = 7) -> bool:
    return sum(ch.isdigit() for ch in candidate) >= minimum


def _looks_like_date(candidate: str) -> bool:
    """True when *candidate* is a calendar date (any ordering) or a year range.

    Excludes the date shapes the phone regex matches in the live corpus —
    ISO dates (`2015-12-03`, athenaeum#500), non-ISO orderings (`02-08-2018`, athenaeum#720),
    dotted dates (`2018.08.02`, athenaeum#720) and year ranges (`2019-2020` /
    `2020--2021`) — without excluding phone-shaped tokens that merely resemble
    them. Ordering-agnostic: of the three numeric components exactly one must
    be a 4-digit calendar year (at either end), and the other two a plausible
    month/day pair (each 1–31, at least one 1–12, in either order). A phone
    like `917-231-6130` has no year component; `5551-23-4567` has a would-be
    year (`5551`) outside 19xx/20xx — neither is dropped.
    """
    m = _DATE_RE.match(candidate)
    if m:
        a, b, c = m.groups()
        if _YEAR_RE.match(a) and not _YEAR_RE.match(c):
            d1, d2 = int(b), int(c)
        elif _YEAR_RE.match(c) and not _YEAR_RE.match(a):
            d1, d2 = int(a), int(b)
        else:
            return False  # no single unambiguous year component — not a date
        return 1 <= d1 <= 31 and 1 <= d2 <= 31 and (d1 <= 12 or d2 <= 12)
    return bool(_YEAR_RANGE_RE.match(candidate))


def _is_bare_id_fragment(candidate: str) -> bool:
    """True when *candidate* is a separator-free digit run too short to be a phone.

    Page uid prefixes and analytics/property ids (issue athenaeum#500's `00075741`,
    `387473359`) are bare digit runs below the E.164-plausible length band; a
    genuine bare-typed phone number (>= 10 digits) is kept. Any '+' or
    separator character means it is not a bare run, so real fixtures like
    `+1-555-0100` and `(555) 010-0100` are never treated as id fragments.
    """
    if not candidate.isdigit():
        return False
    return not (_BARE_PHONE_MIN_DIGITS <= len(candidate) <= _BARE_PHONE_MAX_DIGITS)


#: Preceding-token labels that TYPE the digit run that follows as a labeled
#: identifier, not a phone (issue athenaeum#732). A value the surrounding prose
#: already names — ``QBO realm 1008563730``, GA4 ``stream 5139685489``,
#: ``ISBN 978…`` — is a self-identifying record id; a preceding-token match
#: retires it with no model call. This is a DATA list: adding a new label is an
#: entry here, never a new code path. Matched case-insensitively against the
#: word immediately before the run, tolerating the quote / backtick / paren /
#: colon punctuation that commonly sits between a label and its value
#: (``stream `5139685489```, ``realm: 1008563730``).
LABELED_IDENTIFIER_PREFIXES: tuple[str, ...] = (
    "qbo realm",
    "realm",
    "stream",
    "isbn",
)

#: Anchored at the END of the text preceding a candidate: an optional run of
#: separator punctuation, then one of the labels above, bounded on its left by a
#: non-alphanumeric (so ``realm`` matches but ``overwhelm`` does not). The gap
#: class includes ``-`` so ``ISBN-13 9798…`` matches (the ``13 `` the phone
#: regex bleeds off ``ISBN-13`` sits between the label and the value).
_LABELED_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in LABELED_IDENTIFIER_PREFIXES)
    + r")[\s`'\"(:=\-]*$",
    re.IGNORECASE,
)


def _has_labeled_identifier_prefix(preceding_text: str) -> bool:
    """True when *preceding_text* ends with a labeled-identifier prefix.

    *preceding_text* is the corpus text immediately before a phone-shaped run.
    Only the tail is relevant, so this bounds the scan to the last 64 chars —
    long enough to hold ``QBO realm `` and its punctuation, short enough to stay
    cheap on a large page (issue athenaeum#732).
    """
    return bool(_LABELED_PREFIX_RE.search(preceding_text[-64:]))


#: Preceding-token labels that type an UNFORMATTED digit-group run — one
#: with no ``+``, parens, or whitespace, so a bare run or a hyphen-grouped
#: run like the North American ``NNN-NNN-NNNN`` shape, but never a
#: plus-prefixed, parenthesized, or space-grouped phone — as a record id
#: (issue athenaeum#2031): a receipt, invoice, approval, or merge-``decision``
#: id, or an ``account`` id (the Google Ads `NNN-NNN-NNNN` shape is
#: identical to a North American phone number, AC(b) — it is excluded only
#: when it follows one of these labels; the SAME unlabeled shape, and the
#: same digits with a ``+``/parens/spaces, still matches as a phone). This
#: is a SEPARATE tuple/regex from :data:`LABELED_IDENTIFIER_PREFIXES` for
#: exactly the reason :data:`BARE_RUN_ID_LABEL_PREFIXES` already is one:
#: folding these words into the general, shape-unaware label list would also
#: suppress ``account +1-555-0100`` or ``invoice (555) 010-0100``, which
#: AC(b) requires to still match.
ACCOUNT_RECORD_ID_LABEL_PREFIXES: tuple[str, ...] = (
    "receipt",
    "invoice",
    "approval",
    "decision",
    "account",
)

#: Same anchor shape as :data:`_LABELED_PREFIX_RE` but for
#: :data:`ACCOUNT_RECORD_ID_LABEL_PREFIXES`.
_ACCOUNT_RECORD_ID_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in ACCOUNT_RECORD_ID_LABEL_PREFIXES)
    + r")[\s`'\"(:=\-]*$",
    re.IGNORECASE,
)


def _has_account_record_id_label_prefix(preceding_text: str) -> bool:
    """True when *preceding_text* ends with an account/record-id label.

    Mirrors :func:`_has_labeled_identifier_prefix`'s shape but over
    :data:`ACCOUNT_RECORD_ID_LABEL_PREFIXES`. Callers apply this only to an
    UNFORMATTED token (no ``+``, parens, or whitespace — see that data's
    docstring) so a labeled, formatted phone number is never affected.
    """
    return bool(_ACCOUNT_RECORD_ID_PREFIX_RE.search(preceding_text[-64:]))


#: Preceding-token labels that type a BARE (unformatted) 10-15 digit run as
#: a non-phone record id — a CI run id, a PR/issue comment id, a job id, or a
#: generic ``id`` field (issue athenaeum#2027) — when the label sits directly
#: before the run with NO joiner between them (``run 12345678901``, ``comment
#: id: 1234567890``). This is a SEPARATE tuple/regex from
#: :data:`LABELED_IDENTIFIER_PREFIXES`, restricted to bare runs only
#: (:func:`_has_bare_run_id_label_prefix` is only called when the token is a
#: pure digit run) — folding these words into the general label list would
#: also suppress a genuinely labeled, FORMATTED phone number such as
#: ``mobile 917-231-6130`` or ``job +1-555-0100``, which must still match.
#: Extended by issue athenaeum#2031 with ``workflow`` — a GitHub Actions
#: workflow id/run is labeled by either word interchangeably in the wild.
#: This is the ADJACENT-label set (no token gap, only punctuation between
#: the label and the run — unchanged athenaeum#2027 shape); the narrower
#: :data:`_RUN_ID_GAP_LABEL_PREFIXES` below is the subset AC(a) names for
#: the separated-by-other-tokens case, so ``comment``/``id`` (generic
#: enough that a gapped match would eat an unrelated nearby phone, e.g.
#: ``caller id showed 5551234567``) stay adjacent-only.
BARE_RUN_ID_LABEL_PREFIXES: tuple[str, ...] = (
    "run",
    "runs",
    "comment",
    "job",
    "id",
    "workflow",
)

#: The issue athenaeum#2031 AC(a) subset of :data:`BARE_RUN_ID_LABEL_PREFIXES`
#: that also retires a run a FEW TOKENS away, not just directly adjacent:
#: "GitHub Actions run ids written after the word 'run' or 'runs' but
#: separated by other tokens" names only run/runs/job/workflow — deliberately
#: excludes the more generic ``comment``/``id``, which stay adjacent-only
#: (see :data:`BARE_RUN_ID_LABEL_PREFIXES`'s docstring) so a gapped scan
#: cannot eat an unrelated nearby genuine phone.
_RUN_ID_GAP_LABEL_PREFIXES: frozenset[str] = frozenset({"run", "runs", "job", "workflow"})

#: A nearer, more specific phone label that must win over a farther
#: run-id-shaped label in the same gapped window (issue athenaeum#2031):
#: ``mobile for the job: 5551234567`` is still excluded by ``job``'s
#: adjacency match above, but ``tel``/``phone``/``mobile``/``cell`` appearing
#: ANYWHERE in the gap window means the window is already describing a
#: phone, not a run id, so the gapped match must not fire (AC(b): a
#: ``tel``/``phone``/``mobile``-labeled number must still match).
_RUN_ID_GAP_STOP_LABELS: frozenset[str] = frozenset({"tel", "phone", "mobile", "cell"})

#: How many tokens back from the digit run, ON THE SAME LINE, the gapped
#: check will look for a :data:`_RUN_ID_GAP_LABEL_PREFIXES` label (issue
#: athenaeum#2031) — "a few tokens". Bounded to the current line (a
#: paragraph break resets context — a label before a blank line must not
#: reach across it to retire an unrelated number after it).
_BARE_RUN_ID_LABEL_GAP_TOKENS = 6

#: Unchanged athenaeum#2027 anchor shape for the ADJACENT case: an optional
#: run of separator punctuation (with ``#`` added so ``run #12345678901``
#: matches a GitHub Actions run referenced by its ``#`` shorthand), then one
#: of :data:`BARE_RUN_ID_LABEL_PREFIXES`, bounded on its left by a
#: non-alphanumeric.
_BARE_RUN_ID_PREFIX_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:"
    + "|".join(re.escape(label) for label in BARE_RUN_ID_LABEL_PREFIXES)
    + r")[\s`'\"(:=\-#]*$",
    re.IGNORECASE,
)


def _has_bare_run_id_label_prefix(preceding_text: str) -> bool:
    """True when a bare-run-id label types the run that follows
    *preceding_text* (issues athenaeum#2027, athenaeum#2031).

    Two independent checks, either sufficient:

    * **Adjacent** (unchanged athenaeum#2027 shape) — one of
      :data:`BARE_RUN_ID_LABEL_PREFIXES` directly against the run, tolerating
      only punctuation between them (``run 12345678901``, ``run
      #12345678901``).
    * **Gapped** (issue athenaeum#2031) — one of the narrower
      :data:`_RUN_ID_GAP_LABEL_PREFIXES` within the last
      :data:`_BARE_RUN_ID_LABEL_GAP_TOKENS` tokens of the SAME LINE, provided
      no :data:`_RUN_ID_GAP_STOP_LABELS` phone label also appears in that
      window (a closer, more specific phone label always wins — AC(b)).

    Callers apply this only to a token that is a pure digit run (no ``+``,
    parens, or internal separators) so a labeled, formatted phone number is
    never affected.
    """
    if _BARE_RUN_ID_PREFIX_RE.search(preceding_text[-64:]):
        return True

    line = preceding_text.rsplit("\n", 1)[-1][-160:]
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9]+", line)]
    if not tokens:
        return False
    recent = tokens[-_BARE_RUN_ID_LABEL_GAP_TOKENS:]
    if any(tok in _RUN_ID_GAP_STOP_LABELS for tok in recent):
        return False
    return any(tok in _RUN_ID_GAP_LABEL_PREFIXES for tok in recent)


#: Joiner characters that can glue a bare digit run directly onto an
#: adjacent identifier token with no intervening whitespace — URL path
#: separators, filename/slug joiners, and query-string joiners. Deliberately
#: excludes ``:`` (a labeled number like ``tel:5551234567``/``phone:`` must
#: still match — that path is handled by :func:`_has_labeled_identifier_prefix`,
#: not this exclusion) and ``,`` (list separators are already handled by the
#: sibling exclusions in :func:`_is_excluded_phone_shape`).
_EMBEDDED_IDENTIFIER_JOINERS = "-_./=#?&"


def _is_embedded_bare_digit_run(source: str, start: int, end: int) -> bool:
    """True when the bare digit run ``source[start:end]`` is embedded in a
    larger identifier token rather than standing alone as a phone (issue athenaeum#2006).

    Catches the false-positive class outside the reach of
    :func:`_is_excluded_phone_shape`'s length band: GitHub issue/PR comment
    ids and Actions run ids inside URLs, filenames, or backtick code spans,
    and third-party record ids with a dotted alphanumeric prefix —
    ``issuecomment-1234567890``, ``notes-comment-5550001111.md``,
    `` `run 10000000001` ``, ``board1234.1600000000000`` (examples
    synthetic). Only applies to a BARE (separator-free) digit run — a
    formatted number (with ``+``, parens, spaces, or internal dashes) is
    never a bare run in the first place, so a URL-embedded formatted phone
    and a labeled ``tel:``/``phone:`` number are unaffected.

    Two independent structural signals, either sufficient on its own:

    * **Attached via a joiner with a letter on the other side.** The run
      sits directly against one of :data:`_EMBEDDED_IDENTIFIER_JOINERS` (no
      intervening whitespace), and the token on the other side of that
      joiner contains at least one letter. A genuine standalone phone is
      bounded by whitespace or text edges, never glued straight onto an
      identifier word. Requiring a LETTER — not just an alphanumeric
      neighbor — on the other side keeps a joiner-delimited phone list
      (``5551234567/5559876543``) intact: both sides are bare digit runs
      with no letter, so neither trips this.
    * **Inside an inline code span.** An odd number of backtick characters
      precede ``start`` on the same line (a span opened and not yet
      closed) — a bare run inside backticks is call-out/example formatting
      (an id, a command argument), not prose carrying a phone number.
    """
    if not source[start:end].isdigit():
        return False

    def _is_joiner_or_alnum(ch: str) -> bool:
        return ch.isalnum() or ch in _EMBEDDED_IDENTIFIER_JOINERS

    # Preceding side: digit run sits directly against a joiner at
    # `start - 1`. Walk left from just before that joiner, through any run
    # of alphanumerics/joiners, to find the far edge of the adjacent token.
    if start > 0 and source[start - 1] in _EMBEDDED_IDENTIFIER_JOINERS:
        pos = start - 1
        while pos > 0 and _is_joiner_or_alnum(source[pos - 1]):
            pos -= 1
        if any(ch.isalpha() for ch in source[pos : start - 1]):
            return True

    # Trailing side: digit run sits directly against a joiner at `end`.
    # Walk right from just after that joiner to find the far edge.
    if end < len(source) and source[end] in _EMBEDDED_IDENTIFIER_JOINERS:
        n = len(source)
        pos = end + 1
        while pos < n and _is_joiner_or_alnum(source[pos]):
            pos += 1
        if any(ch.isalpha() for ch in source[end + 1 : pos]):
            return True

    # Inline code span: an odd number of backticks precede `start` on the
    # same line means a span opened earlier on the line and has not closed.
    line_start = source.rfind("\n", 0, start) + 1
    if source[line_start:start].count("`") % 2 == 1:
        return True

    return False


def _is_isbn13(candidate: str) -> bool:
    """True when *candidate* is a bare ISBN-13 — 13 digits with a 978/979 prefix.

    An ISBN-13's Bookland prefix (``978``/``979``) at exactly 13 digits is a
    structural tell independent of any adjacent ``ISBN`` label (issue
    athenaeum#732), so an unlabeled ISBN is retired without relying on
    surrounding prose. A 13-digit run sits INSIDE the E.164-plausible band, so
    :func:`_is_bare_id_fragment` does not catch it — this rule does. No genuine
    phone is a bare 13-digit run beginning 978/979 (there is no such country
    code), so nothing real is dropped.
    """
    return (
        len(candidate) == 13 and candidate.isdigit() and candidate[:3] in ("978", "979")
    )


#: Epoch-millisecond timestamps in current use fall in this range — roughly
#: 2011-01-01 (1.3e12) through 2033-05-18 (2.0e12). A bare 13-digit run in this
#: band (`1600000000000`, issue athenaeum#2027) sits INSIDE the E.164-plausible
#: band `_is_bare_id_fragment` checks, so that rule does not catch it; this one
#: does, the same way :func:`_is_isbn13` catches a 13-digit Bookland prefix the
#: length band alone misses.
_EPOCH_MILLIS_MIN = 1_300_000_000_000
_EPOCH_MILLIS_MAX = 2_000_000_000_000


def _is_epoch_millis(candidate: str) -> bool:
    """True when *candidate* is a bare 13-digit epoch-millisecond timestamp.

    A dotted alphanumeric prefix (``deploy5164.1600000000000``) never reaches
    this check in the first place: ``_PHONE_RE``'s lookbehind requires a
    non-word character immediately before the match, and the letters in
    ``deploy5164`` are themselves word characters with no separator before the
    digits, so the regex can only start matching at the digit run after the
    ``.`` — the captured token is already the bare 13 digits by the time it
    gets here (issue athenaeum#2027).
    """
    return (
        len(candidate) == 13
        and candidate.isdigit()
        and _EPOCH_MILLIS_MIN <= int(candidate) <= _EPOCH_MILLIS_MAX
    )


#: One digit GROUP (not the whole token) that parses as a plausible calendar
#: date in ``YYYYMMDD`` form — an 8-digit run whose first 4 digits are a
#: 19xx/20xx year and whose next 2+2 digits are a valid month/day. Shared by
#: :func:`_has_date_group` to retire a hyphen-joined slug/id token
#: (``deploy-alpha-back-709-20250101``, ``20250101-42-ab12cd34``, issue
#: athenaeum#2027) where the DATE sits in one group of a multi-group token
#: rather than spanning the whole token the way :func:`_looks_like_date`
#: checks for.
_YYYYMMDD_RE = re.compile(r"^(19|20)\d{2}(\d{2})(\d{2})$")


def _is_yyyymmdd(group: str) -> bool:
    m = _YYYYMMDD_RE.match(group)
    if not m:
        return False
    month, day = int(m.group(2)), int(m.group(3))
    return 1 <= month <= 12 and 1 <= day <= 31


def _has_epoch_millis_group(candidate: str) -> bool:
    """True when any ``-``/``.``-separated digit group of *candidate* is a
    bare 13-digit epoch-millisecond timestamp (issue athenaeum#2027).

    :func:`_is_epoch_millis` alone only catches a candidate that IS a bare
    13-digit run end to end; a digits-only dotted prefix (``5164.1600000000000``)
    is captured as ONE multi-group token (the ``.`` is a digit-adjacent
    character the phone regex's class allows, and nothing blocks the match
    from starting at the prefix digits when they are themselves preceded by
    whitespace rather than a letter) — same false-positive this issue closes,
    just without the letter that routes ``kromatic5164.1600000000000`` through
    :func:`_has_date_group`'s sibling slug-embedding check instead. Shares
    :func:`_has_date_group`'s gate (no ``+``/parens/whitespace) at the call
    site, so a formatted phone is never affected.
    """
    groups = re.split(r"[-.]", candidate)
    return any(_is_epoch_millis(g) for g in groups)


def _has_date_group(candidate: str) -> bool:
    """True when any ``-``/``.``-separated digit group of *candidate* is a
    plausible ``YYYYMMDD`` date (issue athenaeum#2027).

    Catches a slug/id token where the phone regex's permissive character
    class has captured a date GROUP alongside other digit groups —
    ``709-20250101`` (a lane-slug suffix) or ``20250101-42`` (a
    date-issue-hash id, captured up to but not including the hex hash a
    letter breaks the match on) — neither of which is excluded by
    :func:`_looks_like_date`, which only recognizes a date spanning the
    ENTIRE candidate. Only applies to a candidate with no ``+``/parens/
    whitespace (callers gate on that), so a genuine formatted phone
    (``+1-555-0100``) is never affected even if one of its groups happens to
    look like a year.
    """
    groups = re.split(r"[-.]", candidate)
    return any(_is_yyyymmdd(g) for g in groups)


def _is_embedded_slug_digit_run(source: str, start: int, end: int) -> bool:
    """True when the digit-group token ``source[start:end]`` is glued via a
    ``-`` onto a letter-containing slug segment (issue athenaeum#2027).

    Narrower than :func:`_is_embedded_bare_digit_run` in two ways, so it adds
    a new false-positive class without touching that function's existing
    contract (its docstring promises a URL-embedded *formatted* phone is
    unaffected, and a test asserts that):

    * Only the ``-`` joiner counts here, not the full
      :data:`_EMBEDDED_IDENTIFIER_JOINERS` set — so ``example.com/555-123-4567``
      (joined via ``/``) is untouched.
    * Only applies when the token itself contains no ``+``, parens, or
      whitespace — i.e. it is a bare or hyphen/dot-grouped digit run, never a
      formatted phone (``+1-555-0100``, ``(555) 010-0100``) — so AC(d)'s
      labeled/parenthesized/plus-prefixed phones can never trip it.
    * Only applies when the token ITSELF also looks like a slug/id shape —
      carries a ``YYYYMMDD`` date group (:func:`_has_date_group`) or an
      epoch-millis group (:func:`_has_epoch_millis_group`) — never merely
      because it sits next to a lettered segment. Without this gate a
      genuine hyphen-formatted phone (``555-123-4567``) glued onto an
      ordinary label (``sales-555-123-4567``) would be suppressed outright,
      a false-NEGATIVE on real PII — the opposite failure from the one
      athenaeum#2027 closes (caught by Seer finding 17625842 on this PR).

    Catches a lane/job slug (``deploy-alpha-back-709-20250101``): the
    captured token ``709-20250101`` sits directly against a ``-`` whose other
    side (``...-back-``) contains letters, AND ``20250101`` is itself a
    ``YYYYMMDD`` group.
    """
    token = source[start:end]
    if any(ch in token for ch in "+() \t\n\r"):
        return False
    if not (_has_date_group(token) or _has_epoch_millis_group(token)):
        return False

    def _segment_has_letter(seg_start: int, seg_end: int) -> bool:
        return any(ch.isalpha() for ch in source[seg_start:seg_end])

    def _is_slug_char(ch: str) -> bool:
        return ch.isalnum() or ch in "-_"

    if start > 0 and source[start - 1] == "-":
        pos = start - 1
        while pos > 0 and _is_slug_char(source[pos - 1]):
            pos -= 1
        if _segment_has_letter(pos, start - 1):
            return True

    if end < len(source) and source[end] == "-":
        n = len(source)
        pos = end + 1
        while pos < n and _is_slug_char(source[pos]):
            pos += 1
        if _segment_has_letter(end + 1, pos):
            return True

    return False


def _normalize_phone_token(token: str) -> str:
    """Strip a single leading ``+``/``(`` and a single trailing ``)`` from *token*.

    ``_PHONE_RE`` captures its optional leading ``[+(]`` delimiter **inside** the
    capture group, so a parenthesized run like ``(2026-07-29)`` is captured as
    ``(2026-07-29`` (issue athenaeum#683). The date/id-fragment exclusion helpers below
    test the raw token and are defeated by that leading punctuation —
    ``_DATE_RE`` is anchored on ``^\\d`` so the ``(`` never matches, and
    ``_is_bare_id_fragment`` short-circuits because ``'(2026-07-29'.isdigit()``
    is ``False``. Stripping the surrounding
    delimiter for the exclusion *check only* (never the returned value) restores
    the intended date/id-fragment exclusions while leaving genuine phone tokens
    like ``(555) 010-0100`` — whose interior separators mean they are never a bare
    run or a date — matched and returned verbatim.
    """
    normalized = token
    if normalized[:1] in "+(":
        normalized = normalized[1:]
    if normalized[-1:] == ")":
        normalized = normalized[:-1]
    return normalized


def _is_decimal_number(candidate: str) -> bool:
    """True when *candidate* is a bare decimal number (issue athenaeum#2031).

    Exactly one ``.`` with an all-digit group on each side and nothing
    else — a floating-point value (``3.14159265358979``), not a phone. The
    existing short-run exclusion (``len(groups) >= 2 and total_digits < 10``
    in :func:`_is_excluded_phone_shape`) already catches a SHORT decimal
    (``3.14``); it does not catch a many-decimal-place threshold whose total
    digit count reaches double digits, which is exactly the shape this issue's
    measurement found. No genuine phone fixture uses a bare ``.`` as its only
    grouping separator (real ones use ``+``, parens, spaces, or ``-``), so
    this is unconditional on digit count.
    """
    parts = candidate.split(".")
    return len(parts) == 2 and all(p.isdigit() and p for p in parts)


def _is_port_range(candidate: str) -> bool:
    """True when *candidate* is an ``NNNN-NNNN`` port range (issue athenaeum#2031).

    Exactly two hyphen-separated all-digit groups, each parsing as a port
    number below 65536 — the issue's literal shape. A SHORT port range
    (``8000-8010``, 8 total digits) is already caught by the existing
    ``total_digits < 10`` short-run rule; this exists for the pair of 5-digit
    ports near the top of the range (``60000-65000``, 10 total digits) that
    rule does not reach. Gated at the call site alongside the date/epoch
    group checks (no ``+``/parens/whitespace) so a formatted phone is never
    affected.
    """
    parts = candidate.split("-")
    if len(parts) != 2 or not all(p.isdigit() and p for p in parts):
        return False
    return int(parts[0]) < 65536 and int(parts[1]) < 65536


def _is_excluded_phone_shape(token: str) -> bool:
    """True when *token* is a provably-non-phone shape.

    Shared by :func:`find_inline_phones` (corpus-page lint) and
    :func:`athenaeum.outbound_pii.scan_outbound_text` (egress lint) so the
    "what is provably not a phone" rule has exactly one definition. The
    classification is structural — it segments the capture into digit groups
    and the separator runs between them and asks whether that structure can be
    a phone at all — so a new separator style needs no new rule (issue athenaeum#720):

    * **Line-spanning** (``\\n``/``\\r``/``\\t``) — the permissive character
      class lets a match run across whitespace into the next line's number
      (``2026-04-27)\\n\\n1``). A phone never wraps a line.
    * **Unbalanced parentheses** — ``(555) 010-0100`` is a balanced area code;
      an unmatched ``(`` or ``)`` means the match bled across a paren boundary
      into adjacent text (``1778 (2026-08-01``, ``2026-04-27)``).
    * **Date / year range** in any ordering or separator style
      (:func:`_looks_like_date`) — ``02-08-2018``, ``2020--2021``.
    * **Bare id/analytics fragment** — a separator-free run outside the
      E.164-plausible length band (:func:`_is_bare_id_fragment`, athenaeum#500).
    * **Bare ISBN-13** — 13 digits with a ``978``/``979`` Bookland prefix
      (:func:`_is_isbn13`, athenaeum#732), caught structurally so an unlabeled
      ISBN needs no adjacent ``ISBN`` prose.
    * **Bare epoch-millisecond timestamp** — 13 digits in the current
      epoch-ms range (:func:`_is_epoch_millis`, athenaeum#2027), caught the same
      way as the ISBN-13 case: inside the E.164-plausible band, but a value no
      genuine phone number would be. Gated on no ``+`` so a 13-digit
      international number is never affected.
    * **Hyphen/dot-joined digit group that is itself a calendar date** — a
      slug/id token with a ``YYYYMMDD`` group (:func:`_has_date_group`,
      athenaeum#2027) such as ``709-20250101`` or ``20250101-42``. Gated on no
      ``+``/parens/whitespace so a formatted phone is never affected.
    * **Dot-joined digit group that is itself an epoch-millisecond
      timestamp** — a digits-only dotted prefix (``5164.1600000000000``,
      :func:`_has_epoch_millis_group`, athenaeum#2027) captured as one
      multi-group token because nothing blocks the match starting at the
      prefix digits when they sit after whitespace rather than a letter.
      Same gate as the date-group check.
    * **Multi-character separator run** between digit groups (``--``, ``..``) —
      list or range punctuation, never phone grouping (``445--436--435--374``).
    * **Four or more groups without a ``+``** — a phone has at most four digit
      groups (country/area/prefix/line) and a real four-group run carries the
      ``+`` a country code implies; a bare four-group run is an issue list, a
      four-part date, or a datetime that bled past its date across a space
      (athenaeum#732: ``410-414-416-412``, ``2018-05-06-07``, ``2026-04-23 05``).
      A lower bound with no upper limit, so a 5-/6-group list stays closed.
    * **More than four groups** — a list even with a ``+`` (athenaeum#720).
    * **Short unprefixed grouped run** — a 2-3 group separator-joined sequence
      with no ``+`` and fewer than a full national number's digits (10) is an
      issue-number / reference list, not a phone (``256-257-280`` = 9 digits).
      ``+1-555-0100`` (``+`` prefix) and ``917-231-6130`` (10 digits) are kept.
    * **Bare decimal number** — a single ``.`` with an all-digit group on
      each side (:func:`_is_decimal_number`, athenaeum#2031) — a
      floating-point threshold, never a phone.
    * **Port range** — two hyphen-separated digit groups that both parse as
      a port number below 65536 (:func:`_is_port_range`, athenaeum#2031).
      Same gate as the date/epoch-group checks.

    None of these can be a genuine phone, so applying the rule on the egress
    path removes false positives without dropping any real number.
    """
    if any(ch in token for ch in "\r\n\t"):
        return True
    if token.count("(") != token.count(")"):
        return True

    candidate = _normalize_phone_token(token)
    has_plus = token.startswith("+")
    if (
        _looks_like_date(candidate)
        or _is_bare_id_fragment(candidate)
        or _is_isbn13(candidate)
        or (not has_plus and _is_epoch_millis(candidate))
        or (not has_plus and _is_decimal_number(candidate))
        or (
            not has_plus
            and "(" not in candidate
            and ")" not in candidate
            and " " not in candidate
            and (
                _has_date_group(candidate)
                or _has_epoch_millis_group(candidate)
                or _is_port_range(candidate)
            )
        )
    ):
        return True

    # Structural segmentation on the paren-free candidate: balanced parens wrap
    # an area code, they are not grouping separators.
    stripped = candidate.replace("(", "").replace(")", "")
    pieces = re.findall(r"\d+|\D+", stripped)
    groups = [p for p in pieces if p.isdigit()]
    internal_seps = [
        p
        for i, p in enumerate(pieces)
        if not p.isdigit()
        and 0 < i < len(pieces) - 1
        and pieces[i - 1].isdigit()
        and pieces[i + 1].isdigit()
    ]

    if any(len(sep) > 1 for sep in internal_seps):
        return True
    total_digits = sum(len(g) for g in groups)
    # A phone has at most four digit groups (country/area/prefix/line), and a
    # genuine four-group run carries the international '+' a country code
    # implies. So a run of four OR MORE groups without a '+' is a list, a
    # four-part date, or a datetime that bled past its date across a space —
    # never a phone (issue athenaeum#732: `410-414-416-412`, `2018-05-06-07`,
    # `2026-04-23 05`). Expressed as a lower bound with NO upper limit, so a 5-
    # or 6-group list cannot reopen the class (athenaeum#732 AC3). `917-231-6130`
    # (3 groups) and `+1-555-234-5678` (has '+') are kept.
    if len(groups) >= 4 and not has_plus:
        return True
    # More than four groups is a list even WITH a '+' — a phone never exceeds
    # four groups (retains athenaeum#720's upper-count guard for the +-prefixed case).
    if len(groups) > 4:
        return True
    # A short separator-joined run with no '+' and fewer than a national
    # number's digits is a 2-3 group issue/reference list (athenaeum#720:
    # `256-257-280` = 9 digits). `917-231-6130` (10 digits) is kept.
    if len(groups) >= 2 and not has_plus and total_digits < 10:
        return True
    return False


def is_pii_flagged(meta: dict[str, Any] | None) -> bool:
    """True when frontmatter carries a truthy ``pii`` flag (belt-and-suspenders).

    Same coercion contract as :func:`athenaeum.authority.is_pointer_stub` /
    :func:`athenaeum.models.parse_deprecated`: a real bool or a truthy string
    variant; missing/falsey => False. Single source of truth consulted by
    every corpus consumer (:mod:`athenaeum.search`, :mod:`athenaeum.wiki_dedupe`)
    so a page an operator has hand-flagged is excluded from embed/recall/merge
    even when it has not been moved to the excluded surface.
    """
    if not meta:
        return False
    value = meta.get(PII_FLAG)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def find_inline_emails(text: str) -> list[str]:
    """Return every email-shaped token found in *text*, in order, deduped."""
    seen: list[str] = []
    for m in _EMAIL_RE.finditer(text or ""):
        token = m.group(0)
        if token not in seen:
            seen.append(token)
    return seen


def find_inline_phones(text: str) -> list[str]:
    """Return every phone-shaped token found in *text*, in order, deduped.

    Excludes the corpus false positives issue athenaeum#500 documented — ISO dates,
    year ranges, and bare id/analytics fragments — via
    :func:`_is_excluded_phone_shape`, which normalizes a leading ``+``/``(`` or
    trailing ``)`` the regex folds into its group (issue athenaeum#683) before applying
    the checks; every genuine phone fixture (carrying a '+', parens, or
    separators) still matches and is returned verbatim.

    Additionally excludes a run the surrounding prose already TYPES as a record
    id via a preceding-token label (:func:`_has_labeled_identifier_prefix`,
    issue athenaeum#732) — ``QBO realm 1008563730``, GA4 ``stream 5139685489``,
    ``ISBN 978…`` — which needs the match position and so is applied here rather
    than in the token-only :func:`_is_excluded_phone_shape`.

    Also excludes a BARE digit run embedded in a larger identifier token —
    a GitHub comment/run id inside a URL or filename, or a digit run inside
    backticks (:func:`_is_embedded_bare_digit_run`, issue athenaeum#2006) — which
    likewise needs the match position.

    Also excludes a hyphen-joined digit-group token glued onto a
    letter-containing slug segment (:func:`_is_embedded_slug_digit_run`,
    issue athenaeum#2027), an UNFORMATTED run (no ``+``/parens/whitespace)
    preceded by a receipt/invoice/approval/decision/account label
    (:func:`_has_account_record_id_label_prefix`, issue athenaeum#2031), and
    a BARE 10-11 digit run preceded — within a few tokens for
    run/runs/job/workflow, directly adjacent only for comment/id — by one of
    those labels (:func:`_has_bare_run_id_label_prefix`, issues athenaeum#2027 /
    athenaeum#2031). All three are position-dependent. The token-only
    :func:`_is_excluded_phone_shape` additionally excludes a bare decimal
    number and an ``NNNN-NNNN`` port range (issue athenaeum#2031).
    """
    source = text or ""
    seen: list[str] = []
    for m in _PHONE_RE.finditer(source):
        token = m.group(1)
        if not _has_enough_digits(token):
            continue
        if _is_excluded_phone_shape(token):
            continue
        # A run the surrounding prose already labels as a record id — `QBO realm
        # 1008563730`, GA4 `stream 5139685489`, `ISBN 978…` — is a self-
        # identifying identifier, not a phone (issue athenaeum#732).
        if _has_labeled_identifier_prefix(source[: m.start(1)]):
            continue
        # A bare digit run glued onto a URL/path/filename identifier, or
        # sitting inside backticks, is an embedded id, not a phone
        # (issue athenaeum#2006).
        if _is_embedded_bare_digit_run(source, m.start(1), m.end(1)):
            continue
        # A hyphen-joined digit-group token glued onto a letter-containing
        # slug segment — a lane/job slug id, not a phone (issue athenaeum#2027).
        if _is_embedded_slug_digit_run(source, m.start(1), m.end(1)):
            continue
        # An UNFORMATTED run (no '+', parens, or whitespace — so a bare run
        # or a hyphen-grouped NNN-NNN-NNNN run, but never a plus-prefixed,
        # parenthesized, or space-grouped phone) labeled as a receipt,
        # invoice, approval, decision, or account id (issue athenaeum#2031).
        if (
            not token.startswith("+")
            and "(" not in token
            and ")" not in token
            and " " not in token
            and _has_account_record_id_label_prefix(source[: m.start(1)])
        ):
            continue
        # A bare 10-11 digit run labeled as a run/comment/job/id with no
        # joiner between the label and the run (issue athenaeum#2027).
        candidate = _normalize_phone_token(token)
        if (
            candidate.isdigit()
            and _BARE_PHONE_MIN_DIGITS <= len(candidate) <= 11
            and _has_bare_run_id_label_prefix(source[: m.start(1)])
        ):
            continue
        if token not in seen:
            seen.append(token)
    return seen


def mask_contact_address(value: str) -> str:
    """Mask a contact address for any context outside the excluded surface.

    Renders ``<first char of local part>***@<domain>`` — ``alex@example.org``
    -> ``a***@example.org`` — never more than the local part's first
    character. Used by escalations that must name an address a human can
    recognize without the full value ever landing in ``_pending_questions.md``
    (issue athenaeum#2209), which lives in the wiki (design
    ``docs/design/attribution-verification.md`` §8.1).

    **Why ``***`` and not the bare ``<first char>@<domain>`` form §8.1's
    wording ("local part reduced to its first character plus the domain")
    could also be read as:** that bare form is ITSELF a syntactically valid
    email address. Verified in this repo: ``find_inline_emails("a@example.org")``
    returns ``["a@example.org"]`` while ``find_inline_emails("a***@example.org")``
    returns ``[]`` — the ``*`` is outside :data:`_EMAIL_RE`'s local-part
    character class, so it breaks the match. Writing the bare form into the
    wiki would make the "masked" value re-detectable as a fresh inline
    contact token by the very PII scanner this issue protects the wiki from.
    The ``***`` form closes that hole while still satisfying the design's
    intent (enough of the value for a human to recognize it, never the whole
    thing).

    Edge cases:

    - no ``@`` at all: masks to ``<first char>***`` (there is no domain to
      keep);
    - empty or whitespace-only *value*: returns ``""`` (nothing to mask);
    - more than one ``@``: splits on the LAST one, so everything before it
      (including any earlier ``@``) is treated as the local part;
    - a single-character local part: still ``<char>***@<domain>`` — the
      mask never reveals more than that first character regardless of how
      short the local part already is.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return ""
    if "@" not in cleaned:
        return f"{cleaned[0]}***"
    local, _, domain = cleaned.rpartition("@")
    first = local[0] if local else ""
    return f"{first}***@{domain}"


#: Domains whose addresses are ALWAYS service identifiers, regardless of
#: localpart (issue athenaeum#507). A ``…@group.calendar.google.com`` address is a Google
#: Calendar group id, not a person's contact address — migrating it off the page
#: (redacting the leaf, archiving it as "contact data") would corrupt a calendar
#: reference and lose no real PII. Matched by domain because the localpart is an
#: opaque calendar id.
SERVICE_ADDRESS_DOMAINS: frozenset[str] = frozenset(
    {
        "group.calendar.google.com",
    }
)

#: Exact ``localpart@domain`` pseudo-addresses that are service identifiers, not
#: contact data (issue athenaeum#507). ``git@github.com`` (and its GitLab/Bitbucket
#: siblings) is the SSH pseudo-user in a clone URL — email-*shaped* but a
#: transport identifier. Redacting it out of an entity page would damage a repo
#: reference; it is not a person's address, so nothing archival is lost by
#: leaving it in place.
SERVICE_ADDRESSES: frozenset[str] = frozenset(
    {
        "git@github.com",
        "git@gitlab.com",
        "git@bitbucket.org",
    }
)


def is_service_address(token: str) -> bool:
    """True when an email-shaped *token* is a SERVICE identifier, not contact data.

    The email/phone detectors (:func:`find_inline_emails`) are deliberately
    permissive — they match anything email-*shaped*. Some matches are transport
    or service identifiers rather than a person's address: an SSH clone-URL
    pseudo-user (``git@github.com``) or a Google Calendar group id
    (``…@group.calendar.google.com``). Migrating one would damage the page (a
    broken clone URL / calendar ref) while archiving no real PII. This is the
    EXPLICIT, auditable predicate the athenaeum#507 recursive frontmatter sweep consults
    before treating a detected address as migratable — the excluded set is the
    two named sources above, not a silent heuristic. Matching is
    case-insensitive on the whole address and on the domain.
    """
    normalized = token.strip().lower()
    if normalized in SERVICE_ADDRESSES:
        return True
    domain = normalized.rsplit("@", 1)[-1] if "@" in normalized else ""
    return domain in SERVICE_ADDRESS_DOMAINS


def name_field_pii_values(meta: dict[str, Any]) -> list[str]:
    """Email/phone-shaped tokens found in a ``name:`` / ``preferred_name:`` value.

    The athenaeum#502 name-is-an-email population: ~80 live pages whose NAME is a raw
    contact address (Streak email-only import). This returns the actual
    contact datum(s) so a caller can distinguish "this specific token is the
    preserved name-field identifier" from any other inline token on the page
    (issue athenaeum#1461) — a bare boolean would be enough to COUNT the
    population but not enough to exclude just that value from an unrelated
    rewrite. Order-preserving,
    deduped, mirroring :func:`find_inline_emails`/:func:`find_inline_phones`.
    """
    if not meta:
        return []
    seen: list[str] = []
    for field in NAME_FIELDS:
        raw = meta.get(field)
        if raw is None:
            continue
        for value in raw if isinstance(raw, list) else [raw]:
            s = str(value)
            for token in find_inline_emails(s) + find_inline_phones(s):
                if token not in seen:
                    seen.append(token)
    return seen


# ---------------------------------------------------------------------------
# 2c. Name-is-an-email local-part -> display-name derivation (issue athenaeum#505)
# ---------------------------------------------------------------------------
#
# athenaeum#502 found ~80 live pages whose ``name:`` / ``preferred_name:`` IS an email
# address (Streak email-only import) and deliberately left them unmigrated —
# renaming a page changes its slug and breaks inbound ``related:``/alias
# edges, so it needed its own slice (this one). The operator's decision
# (athenaeum#505, APPROACH 1): derive a human-readable display name from the
# local-part when possible (e.g. ``jane.doe@example.com`` -> ``Jane Doe``), move
# the address to the excluded contact record, and rewrite inbound edges — the
# page stays in the corpus under a human-readable name. When a confident name
# cannot be derived, LEAVE the page for manual naming (never guess).

#: Local-parts that are ALWAYS role/service addresses, never a person's name —
#: matched case-insensitively against the WHOLE local-part (not a substring
#: check, so ``information@`` is not mistaken for ``info@``). Deliberately a
#: closed, auditable list rather than a heuristic: renaming ``sales@example.com``
#: to "Sales" would invent a fictitious person.
ROLE_LOCALPARTS: frozenset[str] = frozenset(
    {
        "info",
        "information",
        "sales",
        "support",
        "admin",
        "administrator",
        "noreply",
        "no-reply",
        "donotreply",
        "contact",
        "hello",
        "help",
        "office",
        "team",
        "billing",
        "accounts",
        "hr",
        "jobs",
        "careers",
        "press",
        "media",
        "marketing",
        "webmaster",
        "postmaster",
        "abuse",
        "security",
        "privacy",
        "legal",
        "enquiries",
        "inquiries",
        "general",
        "mail",
        "email",
        "newsletter",
        "subscribe",
        "unsubscribe",
        "notifications",
        "alerts",
        "feedback",
        "service",
        "services",
        "orders",
        "shop",
        "store",
    }
)

#: Separators that plausibly join name PARTS in a human local-part
#: (``jane.doe``, ``jane_doe``, ``jane-doe``). A local-part with none of
#: these (a single unbroken token) is only confident when it independently
#: looks like a whole first name — see :func:`derive_display_name_from_email`.
_NAME_PART_SEPARATORS = re.compile(r"[._-]")

#: A local-part containing a digit is treated as opaque/system-generated
#: (``jdoe123``, ``a12345``, ``2026report``) rather than a human name — a
#: conservative exclusion, since a real name-part essentially never carries a
#: digit in this corpus's data (the Streak import's numeric/opaque local-parts
#: are exactly the shape the issue calls out to defer).
_HAS_DIGIT_RE = re.compile(r"\d")

#: A ``+tag`` suffix (``jane.doe+work@...``) is a routing tag, not part of the
#: name — but its PRESENCE at all marks the address as one a human deliberately
#: annotated for filtering, which the issue calls out as ambiguous; deferred
#: rather than derived-from-the-part-before-the-plus, so an operator confirms.
_PLUS_TAG_RE = re.compile(r"\+")

#: Minimum length for each name-part segment once split on separators. A
#: 1-2 character segment (``j.doe``, initials) is exactly the "initial-blob"
#: shape the issue says to defer, not guess at.
_MIN_NAME_PART_LEN = 3


def derive_display_name_from_email(email: str) -> str | None:
    """Derive a human-readable display name from an email local-part, or ``None``.

    Implements the athenaeum#505 CONFIDENCE GATE for approach 1. Returns a title-cased
    display name (separators -> spaces) when the local-part looks like a
    dotted/underscored/hyphenated human name (``jane.doe`` -> ``"Jane Doe"``,
    ``jane_doe`` -> ``"Jane Doe"``). Returns ``None`` (DEFER — do not guess)
    for:

    - a role/service local-part (:data:`ROLE_LOCALPARTS`, e.g. ``info@``,
      ``sales@``, ``noreply@``) — reused via whole-local-part membership;
    - a ``+tag`` address (``first.last+tag@``) — the tag itself is a
      routing/filter annotation a human added, which the issue treats as
      ambiguous rather than something to strip-and-guess through;
    - a local-part containing any digit (opaque or numeric local-parts,
      e.g. ``jdoe123``, ``2016import``);
    - a BARE (no ``.``/``_``/``-`` separator) local-part, e.g. ``jdoe``,
      ``mjs``, or even ``jane`` — with no separator there is no reliable,
      dictionary-free way to tell a genuine first name from an initials
      blob (issue athenaeum#505 names ``jdoe``/``mjs`` explicitly; a bare token is
      conservatively deferred across the board rather than guessing which
      unseparated tokens happen to be real first names);
    - an initial-blob EVEN WITH separators (``j.doe``) — any part shorter
      than :data:`_MIN_NAME_PART_LEN` defers the whole address;
    - a malformed/empty local-part (no ``@``, or nothing before it).

    A service address (``git@github.com``) is not specially handled here —
    it is filtered upstream by :func:`is_service_address` before this is ever
    called on a genuine contact address, but calling this directly on one
    would still defer (a bare token, no separator) rather than mis-derive a
    name.
    """
    if "@" not in email:
        return None
    local = email.split("@", 1)[0].strip()
    if not local:
        return None

    if _PLUS_TAG_RE.search(local):
        return None  # `first.last+tag@...` — ambiguous, defer.

    if local.lower() in ROLE_LOCALPARTS:
        return None  # role/service address — never invent a person.

    if _HAS_DIGIT_RE.search(local):
        return None  # opaque or numeric local-part — defer.

    parts = [p for p in _NAME_PART_SEPARATORS.split(local) if p]
    if len(parts) < 2:
        # No separator (or nothing but separators): conservatively defer —
        # a bare token is exactly the initials-blob shape (`jdoe`, `mjs`)
        # the issue calls out, and there is no reliable way to distinguish
        # it from a genuine short first name without a dictionary.
        return None

    # Separator-joined: every part must be alphabetic and long enough — a
    # part like `j` or `mc` (initials) defers the whole address rather than
    # guessing a partial name.
    for part in parts:
        if not part.isalpha() or len(part) < _MIN_NAME_PART_LEN:
            return None

    return " ".join(p.capitalize() for p in parts)


# ---------------------------------------------------------------------------
# 2b. Corpus-wide PII lint — any file under wiki/, not only entity pages (athenaeum#495)
# ---------------------------------------------------------------------------
#
# The entity-page lint (:class:`athenaeum.schemas.WikiBase`'s
# ``_warn_inline_contact_fields`` validator) only ever looks at entity pages'
# frontmatter — the pydantic boundary runs it per-page, and athenaeum#479's
# migration walks the same ``wiki/*.md`` entity set. athenaeum#495 measured the
# gap that leaves: 790 pages carry an email in *body text with no
# ``emails:`` frontmatter*, and the sample is dominated by the corpus's own
# ``_``-prefixed queue/index/archive files and a stale ``.bak`` — none of
# which the entity-page lint or the entity-page migration ever open.
# ``_pending_merges_archive.md`` in particular embeds full draft bodies (every
# contact datum copied verbatim) inside ``wiki/``, so it is in the corpus and
# recallable while sitting in the *least* obvious place anyone would look.
#
# This lint closes that by scanning the WHOLE text of EVERY file under
# ``wiki/`` (recursively — ``_``-prefixed files, ``.bak`` files, nested dirs),
# reusing the same :func:`find_inline_emails` / :func:`find_inline_phones`
# detectors so there is one definition of "looks like contact data". It is a
# hard gate (the CLI exits non-zero on any finding — see
# :mod:`athenaeum._cmd_storage`'s ``storage lint-pii``) so a body-text email
# cannot silently regrow after the sweep. The excluded surface lives OUTSIDE
# ``wiki/`` by construction (athenaeum#427/#429), so migrated contact records are never
# scanned here — exactly the property that makes the exclusion worth its cost.


@dataclass(frozen=True)
class CorpusPiiFinding:
    """Inline contact data found in one corpus file (issue athenaeum#495).

    ``emails``/``phones`` are the deduped, order-preserving tokens
    :func:`find_inline_emails` / :func:`find_inline_phones` matched anywhere in
    the file's text (frontmatter or body — the corpus-wide sweep does not
    distinguish, since AC is "zero files under ``wiki/`` contain an inline
    email or phone").
    """

    path: Path
    emails: list[str]
    phones: list[str]


#: Filenames of machine-generated audit logs excluded from the PII scan by
#: default (issue athenaeum#1273). ``_shape_rule_dispositions.jsonl`` is the
#: confirmed offender: a 341+ MB, ~1.49M-record log the shape-rule engine
#: regenerates every nightly run (:mod:`athenaeum.config`'s
#: ``resolve_rule_proposals_threshold`` docstring already names it as this
#: engine's own bookkeeping). Measured live: 0 email-axis matches, 100,533
#: phone-axis matches / 2,583 distinct values, every one an epoch-millisecond
#: timestamp or a lane/date-concatenated id — never a phone number. An
#: allowlist entry (athenaeum#936) cannot absorb these: the file regenerates
#: nightly with fresh timestamps, so the distinct-value set never stabilises
#: and today's allowlist is stale tomorrow by construction — the right fix is
#: to not scan a machine audit log for PII at all, not to adjudicate its
#: output one timestamp at a time. Also makes the CLI itself unusable: two
#: full runs were killed at 68 and 106 minutes against this one file; scanning
#: with only it excluded completes in 7.6s. ``_corrections_applied.jsonl`` and
#: ``_shape_rules_applied.jsonl`` were checked and are NOT included here —
#: both are small run-summary logs (~104KB/23 lines and ~16KB/89 lines on the
#: live corpus, not per-record like the file above) with no observed email
#: matches; an operator who later finds them noisy can add them via
#: ``storage.pii_scan_exclude`` (:func:`athenaeum.config.resolve_pii_scan_exclude`)
#: without a code change.
DEFAULT_PII_SCAN_EXCLUDE_FILENAMES: frozenset[str] = frozenset(
    {"_shape_rule_dispositions.jsonl"}
)


def resolve_pii_scan_exclude_filenames(config: dict[str, Any] | None) -> frozenset[str]:
    """Resolve the full active PII-scan filename exclusion set (issue athenaeum#1273).

    Union of :data:`DEFAULT_PII_SCAN_EXCLUDE_FILENAMES` (the known
    machine-generated audit logs, shipped so every install is protected with
    no config) and the operator's ``storage.pii_scan_exclude`` additions
    (:func:`athenaeum.config.resolve_pii_scan_exclude`) — additive, mirroring
    :func:`athenaeum.config.resolve_google_contact_keys`'s shape: the code
    default is never something an operator config can silently drop, only add
    to. Matched by filename only (:func:`iter_corpus_files`'s ``exclude_names``),
    not full path, so the same exclusion applies wherever a file by that name
    turns up under the scanned root.
    """
    from athenaeum.config import resolve_pii_scan_exclude

    extra = resolve_pii_scan_exclude(config)
    return DEFAULT_PII_SCAN_EXCLUDE_FILENAMES | {
        n.strip() for n in extra if n and n.strip()
    }


def scan_excluded_by_name(
    store: storage.StorageFacade,
    exclude_names: Collection[str],
    *,
    location: str | None = None,
    namespace: Literal["wiki", "raw"] = "wiki",
) -> list[Path]:
    """Return files under *root* skipped from the PII scan by filename exclusion.

    Reporting-only companion to :func:`iter_corpus_files`'s ``exclude_names``
    (issue athenaeum#1273): a silent skip inside a PII scanner is its own
    hazard, so ``lint-pii`` calls this to print exactly what it left out and
    why rather than the exclusion happening invisibly. Missing root or an
    empty *exclude_names* yields ``[]``.
    """
    wiki_path = store.directory(namespace, location=location)
    if not _is_directory(wiki_path) or not exclude_names:
        return []
    return sorted(
        wiki_path / meta.key.name
        for meta in dir_view(wiki_path).files.list()
        if Path(meta.key.name).name in exclude_names
    )


def iter_corpus_files(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    namespace: Literal["wiki", "raw"] = "wiki",
    exclude: Iterable[Path] = (),
    exclude_names: Collection[str] = (),
) -> list[Path]:
    """Return every regular file under the wiki, recursively, sorted.

    Unlike the entity-page scans (:func:`athenaeum.storage_migrate.iter_entity_pages`,
    :func:`athenaeum.search._iter_wiki_entries`) this deliberately does NOT skip
    ``_``-prefixed files, does NOT restrict to ``*.md``, and DOES descend into
    subdirectories — the whole point of athenaeum#495 is that the excluded surface is
    only worth as much as the completeness of the sweep, so ``_``-prefixed queue
    files, ``.bak`` backups and anything else living in the corpus are all in
    scope. Missing root yields ``[]`` (never raises).

    *exclude* is the ONE narrow escape hatch athenaeum#936 originally added: the
    adjudicated allowlist (:func:`load_pii_allowlist`) is by construction a
    file containing one verbatim contact value per entry, so scanning it would
    make every adjudicated value a fresh finding and put exit 0 permanently out
    of reach. Paths are compared after ``resolve()`` so a relative/symlinked
    spelling of the same file still matches.

    *exclude_names* is the SECOND escape hatch (issue athenaeum#1273): a
    filename-only exclusion (matched against ``p.name``, not the full
    resolved path) for machine-generated audit logs that regenerate under a
    stable name but unstable content — see
    :func:`resolve_pii_scan_exclude_filenames`. Nothing else is ever
    excluded — completeness over everything not named here is still the whole
    point of athenaeum#495.
    """
    wiki_path = store.directory(namespace, location=location)
    if not _is_directory(wiki_path):
        return []
    skip = set()
    for p in exclude:
        try:
            skip.add(_local.probe(p).resolved)
        except OSError:  # pragma: no cover - defensive (unresolvable path)
            continue
    names_skip = set(exclude_names)
    out: list[Path] = []
    for p in sorted(wiki_path / meta.key.name for meta in dir_view(wiki_path).files.list()):
        if p.name in names_skip:
            continue
        try:
            resolved = _local.probe(p).resolved
        except OSError:  # pragma: no cover - defensive
            resolved = p
        if resolved in skip:
            continue
        out.append(p)
    return out


def scan_corpus_pii(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    namespace: Literal["wiki", "raw"] = "wiki",
    exclude: Iterable[Path] = (),
    exclude_names: Collection[str] = (),
) -> list[CorpusPiiFinding]:
    """Scan every file under the wiki for inline email/phone tokens.

    Returns one :class:`CorpusPiiFinding` per file that carries any
    email/phone-shaped token in its text, in sorted path order. Files that
    cannot be read as UTF-8 text (binary assets) are skipped rather than
    treated as findings — the lint is about text-visible contact data, not
    byte-level scanning. A clean corpus returns ``[]``.

    *exclude* and *exclude_names* are forwarded to :func:`iter_corpus_files` —
    see its docstring for why the adjudicated allowlist must not scan itself
    (athenaeum#936) and why a machine-generated audit log is excluded by name
    (athenaeum#1273).
    """
    findings: list[CorpusPiiFinding] = []
    for path in iter_corpus_files(
        store,
        location=location,
        namespace=namespace,
        exclude=exclude,
        exclude_names=exclude_names,
    ):
        try:
            text = _read_file_text(path)
        except AccessDenied:
            raise  # a refused read is not a clean file: the gate must not pass over it
        except (*_STORAGE_ERRORS, UnicodeDecodeError):
            continue  # unreadable / binary asset — not a text PII finding
        emails = find_inline_emails(text)
        phones = find_inline_phones(text)
        if emails or phones:
            findings.append(CorpusPiiFinding(path=path, emails=emails, phones=phones))
    return findings


# ---------------------------------------------------------------------------
# 2c. Adjudicated allowlist for the corpus lint (athenaeum#936)
# ---------------------------------------------------------------------------
#
# athenaeum#437's acceptance criterion is "lint-pii exits 0, OR every remaining
# finding appears in a committed allowlist, one entry per distinct value, each
# carrying a one-line reason". Both branches were unreachable before this:
# nothing read an allowlist, and — because :func:`iter_corpus_files` scans
# every file under ``wiki/`` — authoring one would have RAISED the finding
# count, since the artifact is by construction a list of verbatim contact
# values. The self-exclusion in :func:`iter_corpus_files` is what makes exit 0
# reachable at all; without it this feature cannot do its job.
#
# Why adjudication rather than deletion: athenaeum#437's residue splits into data that
# is genuinely a person's (operator migration work) and data that is not a
# person at all — service accounts, tagged test addresses, example-domain
# placeholders, digit runs that are identifiers or timestamps misread by the
# phone axis. Deleting the second class destroys true, non-personal facts;
# that is the action that cost athenaeum#691 two restore passes. Adjudication
# records a human's "this is not PII, and here is why" instead.
#
# The gate stays honest in both directions: an unexplained finding still fails
# (a value is never tolerated by OMISSION — silence is not adjudication), and
# an entry matching nothing is surfaced as STALE so the artifact cannot rot
# into a permanent blanket over values that have since left the corpus.

#: Conventional filename of the adjudicated allowlist, resolved under the wiki
#: root. `_`-prefixed so it sorts with the corpus's other bookkeeping files;
#: overridable via ``lint-pii --allowlist`` (athenaeum#936 / athenaeum#437).
PII_ALLOWLIST_FILENAME = "_pii-allowlist.yml"


@dataclass(frozen=True)
class PiiAllowlistEntry:
    """One adjudicated entry: "this token (or shape of token) is not PII".

    Exactly one of ``value``/``pattern`` is set (issue athenaeum#2007) — never
    both, never neither; :func:`load_pii_allowlist` enforces this at parse
    time and :func:`allowlist_matches` is the single place that interprets
    either form. ``value`` is the original exact-match form (equality only,
    no case-folding, no substring match). ``pattern`` is a regex matched via
    ``re.fullmatch`` against a whole candidate token — e.g. a domain-level
    entry like ``[^@]+@example\\.invalid`` adjudicates every localpart at
    that domain with one entry instead of one per address.
    """

    reason: str
    value: str | None = None
    pattern: str | None = None


@dataclass(frozen=True)
class PiiAdjudicatedFinding:
    """A corpus finding split into its adjudicated and unexplained halves.

    ``allowlisted`` are tokens covered by an allowlist entry; the two
    ``unexplained_*`` lists are what still fails the gate. A finding is fully
    adjudicated when both unexplained lists are empty.
    """

    path: Path
    allowlisted: list[str]
    unexplained_emails: list[str]
    unexplained_phones: list[str]

    @property
    def is_adjudicated(self) -> bool:
        """True when nothing on this file remains unexplained."""
        return not self.unexplained_emails and not self.unexplained_phones


@dataclass(frozen=True)
class PiiAdjudication:
    """The whole corpus scan, adjudicated against the allowlist."""

    findings: list[PiiAdjudicatedFinding]
    stale: list[PiiAllowlistEntry]
    errors: list[str]

    @property
    def unexplained_count(self) -> int:
        """Number of tokens no allowlist entry explains — the gate's subject."""
        return sum(
            len(f.unexplained_emails) + len(f.unexplained_phones) for f in self.findings
        )

    @property
    def adjudicated_count(self) -> int:
        """Number of tokens an allowlist entry explains (reported, not failed)."""
        return sum(len(f.allowlisted) for f in self.findings)

    @property
    def is_clean(self) -> bool:
        """True when the gate should exit 0: nothing unexplained anywhere."""
        return self.unexplained_count == 0


def load_pii_allowlist(path: Path) -> tuple[list[PiiAllowlistEntry], list[str]]:
    """Load the adjudicated allowlist at *path*.

    Returns ``(entries, errors)``. A MISSING FILE IS NOT AN ERROR — it means
    "nothing adjudicated", so behaviour is exactly as it was before athenaeum#936
    (``([], [])``).

    Schema — one entry per distinct value, OR one entry per anchored regex
    pattern (issue athenaeum#2007, e.g. a domain-level allowlisting), each
    carrying a required non-empty ``reason``::

        - value: "noreply@example.com"
          reason: "service account, not a person"
        - pattern: "[^@]+@example\\.invalid"
          reason: "example-domain placeholder, not a person"

    An entry must name exactly one of ``value``/``pattern`` — both or
    neither is malformed. A ``pattern`` is matched via ``re.fullmatch``
    against a whole candidate token (:func:`allowlist_matches`), never a
    partial/substring match — the same "no near-miss" contract the existing
    exact-``value`` form already has. An invalid regex is reported and
    skipped, same as any other malformed entry.

    Malformed input is REPORTED AND SKIPPED, never raised and never partially
    trusted (mirroring :func:`athenaeum.rules.load_shape_rules`). This fails
    CLOSED by construction: a skipped entry adjudicates nothing, so whatever it
    would have covered stays unexplained and the gate still fails. `yaml.safe_load`
    only — an allowlist is DATA, never executed.
    """
    import yaml

    errors: list[str] = []
    if not _is_regular_file(path):
        return [], errors
    try:
        raw = yaml.safe_load(_read_file_text(path))
    except (yaml.YAMLError, *_STORAGE_ERRORS, UnicodeDecodeError) as exc:
        return [], [f"{path}: unreadable or malformed YAML -- {exc}"]
    if raw is None:
        return [], errors
    if not isinstance(raw, list):
        return [], [
            f"{path}: top-level YAML must be a list of entries, got {type(raw).__name__}"
        ]

    entries: list[PiiAllowlistEntry] = []
    seen_values: set[str] = set()
    seen_patterns: set[str] = set()
    for i, item in enumerate(raw):
        where = f"{path}: entry {i}"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be a mapping, got {type(item).__name__}")
            continue
        value = item.get("value")
        pattern = item.get("pattern")
        reason = item.get("reason")
        has_value = isinstance(value, str) and bool(value.strip())
        has_pattern = isinstance(pattern, str) and bool(pattern.strip())
        if has_value and has_pattern:
            errors.append(
                f"{where}: entry must have exactly one of 'value'/'pattern', got both"
            )
            continue
        if not has_value and not has_pattern:
            errors.append(f"{where}: missing a non-empty 'value' or 'pattern'")
            continue
        if not isinstance(reason, str) or not reason.strip():
            # A value cannot be tolerated by omission: an entry with no stated
            # reason adjudicates nothing, so its value stays unexplained.
            label = value if has_value else pattern
            errors.append(f"{where} ({label!r}): missing a non-empty 'reason'")
            continue
        if has_value:
            assert isinstance(value, str)  # narrowed by has_value, for mypy
            if value in seen_values:
                errors.append(f"{where} ({value!r}): duplicate value")
                continue
            seen_values.add(value)
            entries.append(PiiAllowlistEntry(value=value, reason=reason.strip()))
        else:
            assert isinstance(pattern, str)  # narrowed by has_pattern, for mypy
            if pattern in seen_patterns:
                errors.append(f"{where} ({pattern!r}): duplicate pattern")
                continue
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"{where} ({pattern!r}): invalid regex -- {exc}")
                continue
            seen_patterns.add(pattern)
            entries.append(PiiAllowlistEntry(pattern=pattern, reason=reason.strip()))
    return entries, errors


def allowlist_reason(value: str, allowlist: Iterable[PiiAllowlistEntry]) -> str | None:
    """The adjudicating entry's reason for *value*, or ``None`` if unadjudicated.

    Shared lookup behind :func:`allowlist_matches`: an exact-``value`` entry
    matches by equality only — no case-folding, no substring match — and a
    ``pattern`` entry matches via ``re.fullmatch`` against the WHOLE value
    (issue athenaeum#2007). Exposed separately (not just the boolean) because a
    caller that reports *why* a value was skipped — ``migrate-pii``'s
    per-page allowlist-skip report, :func:`recompare.identify_pii_hazards`'s
    hazard exclusion — needs the matched reason, not only whether a match
    occurred.
    """
    for entry in allowlist:
        if entry.value is not None:
            if entry.value == value:
                return entry.reason
        elif entry.pattern is not None and re.fullmatch(entry.pattern, value):
            return entry.reason
    return None


def allowlist_matches(value: str, allowlist: Iterable[PiiAllowlistEntry]) -> bool:
    """True when *value* is adjudicated by any entry in *allowlist* (issue athenaeum#2007).

    An exact-``value`` entry matches by equality only — no case-folding, no
    substring match, mirroring :func:`adjudicate_corpus_pii`'s pre-existing
    contract. A ``pattern`` entry matches via ``re.fullmatch`` against the
    WHOLE value — a pattern that only matches a prefix or suffix of *value*
    is not a match. Single source of truth for "is this token adjudicated"
    so every caller that consults the allowlist — :func:`lint-pii`'s
    :func:`adjudicate_corpus_pii`, ``migrate-pii``'s
    :func:`athenaeum.storage_migrate.plan_pii_migration`, and
    :func:`athenaeum.recompare.identify_pii_hazards` (issue athenaeum#2042) —
    can never disagree about what counts.
    """
    return allowlist_reason(value, allowlist) is not None


def coerce_pii_allowlist(
    allowlist: "Mapping[str, str] | Iterable[PiiAllowlistEntry] | None",
) -> list[PiiAllowlistEntry]:
    """Normalize either calling convention into a list of entries (issue athenaeum#2042).

    Two shapes exist in the wild: the original pre-athenaeum#2007 ``{value:
    reason}`` mapping a caller builds by hand (and the ~15 existing tests
    that still construct one literally), and the full entry list
    :func:`load_pii_allowlist` returns, which also carries ``pattern``
    entries. A caller that wants pattern adjudication honoured end to end —
    ``migrate-pii`` and :func:`athenaeum.recompare.identify_pii_hazards` —
    accepts either shape and normalizes through this function once, rather
    than forking its matching logic by input type.

    A :class:`~collections.abc.Mapping` is wrapped one exact-``value`` entry
    per item; anything else iterable is assumed to already be
    :class:`PiiAllowlistEntry` instances and is read through unchanged (not
    re-validated — that is :func:`load_pii_allowlist`'s job). ``None``
    becomes ``[]``.
    """
    if allowlist is None:
        return []
    if isinstance(allowlist, Mapping):
        return [PiiAllowlistEntry(value=k, reason=v) for k, v in allowlist.items()]
    return list(allowlist)


def adjudicate_corpus_pii(
    findings: Iterable[CorpusPiiFinding],
    entries: Iterable[PiiAllowlistEntry],
    *,
    errors: Iterable[str] = (),
) -> PiiAdjudication:
    """Split *findings* into adjudicated vs unexplained against *entries*.

    A token is adjudicated when an entry's ``value`` matches it exactly, or
    (issue athenaeum#2007) an entry's ``pattern`` matches it via
    ``re.fullmatch`` — see :func:`allowlist_matches`, the single definition
    both this function and any other caller use. Every file keeps an entry
    in the result (so the two populations stay countable per file) — read
    :attr:`PiiAdjudicatedFinding.is_adjudicated` rather than the presence of
    the record.

    Any entry that matched nothing anywhere in the corpus is returned in
    ``stale``, so the artifact is kept honest as the corpus changes instead of
    quietly becoming a blanket over values that are no longer there. Tracked
    per ENTRY (not per matched value) so a ``pattern`` entry that matches
    nothing is reported stale exactly like an unmatched ``value`` entry.
    """
    entries = list(entries)
    matched_idx: set[int] = set()

    def _find_all(token: str) -> list[int]:
        # Every entry that matches *token* must be recorded as used, not
        # just the first one found -- when a broad pattern and a more
        # specific value both match the same token, stopping at the first
        # match left every later-listed matching entry permanently
        # "unused" and wrongly reported `stale` regardless of the fact that
        # it does match something in the corpus.
        return [
            idx
            for idx, entry in enumerate(entries)
            if (entry.value is not None and entry.value == token)
            or (entry.pattern is not None and re.fullmatch(entry.pattern, token))
        ]

    out: list[PiiAdjudicatedFinding] = []
    for f in findings:
        allowlisted: list[str] = []
        unexplained_emails: list[str] = []
        unexplained_phones: list[str] = []
        for token in f.emails:
            idxs = _find_all(token)
            if idxs:
                allowlisted.append(token)
                matched_idx.update(idxs)
            else:
                unexplained_emails.append(token)
        for token in f.phones:
            idxs = _find_all(token)
            if idxs:
                allowlisted.append(token)
                matched_idx.update(idxs)
            else:
                unexplained_phones.append(token)
        out.append(
            PiiAdjudicatedFinding(
                path=f.path,
                allowlisted=allowlisted,
                unexplained_emails=unexplained_emails,
                unexplained_phones=unexplained_phones,
            )
        )

    stale = [e for idx, e in enumerate(entries) if idx not in matched_idx]
    return PiiAdjudication(findings=out, stale=stale, errors=list(errors))


# ---------------------------------------------------------------------------
# 4. Observation log (append-only JSONL) + supersession + deterministic fold
# ---------------------------------------------------------------------------
#
# Schema (per the issue, settled — not re-litigated here):
#   observation: (identifier, person_id, observed_at, source_msg_id)
#   supersession: (retracts: obs_id, reason, at)
#
# ``identifier -> person`` is ~1:1 in the common case (a taken-over inbox
# still identifies the ORIGINAL person — routing is not identity) but SEVERAL
# persons are allowed for a genuinely shared address (a read returns ALL live
# attributions for that identifier, not just the newest). Temporality
# reconstructs from ``observed_at`` — there is deliberately no pre-modeled
# validity window (``valid_from``/``valid_until``) on an observation; that
# would require deciding IN ADVANCE how long an attribution holds, which is
# exactly the kind of clustering-shaped machinery the deterministic fold
# below is designed to avoid.

#: Schema version stamped on every record (mirrors
#: :data:`athenaeum.provenance.MERGE_PROVENANCE_VERSION`) so a future reader
#: can migrate.
OBSERVATION_LOG_VERSION = 1

#: Ledger filename, written under the contacts (excluded) surface root.
OBSERVATION_LOG_FILENAME = "_observations.jsonl"

#: Sidecar filename for supersession (correction) records — kept separate
#: from the observation ledger itself so an observation file is pure
#: "what was asserted, when" and never needs an in-place rewrite; a
#: correction is always a NEW record in its own append-only file.
SUPERSESSION_LOG_FILENAME = "_observation_supersessions.jsonl"


@dataclass(frozen=True)
class Observation:
    """One append-only observation record.

    ``obs_id`` is caller-supplied (the writer mints it, e.g. a ULID or a
    content hash) — this module does not invent an ID scheme, matching
    :mod:`athenaeum.provenance`'s merge-provenance ledger (which likewise
    takes ``merge_id`` from the caller rather than generating one).
    """

    obs_id: str
    identifier: str
    person_id: str
    observed_at: str
    source_msg_id: str


@dataclass(frozen=True)
class Supersession:
    """One append-only supersession (correction) record.

    Retracts a prior :class:`Observation` by ``obs_id`` — never edits or
    deletes it. ``reason`` is free text (e.g. "inbox reassigned to Janice
    2026-06-01"); ``at`` is the ISO-8601 timestamp the correction itself was
    recorded (distinct from ``observed_at`` on the observation it retracts).
    """

    retracts: str
    reason: str
    at: str


def default_observation_log_path(contacts_root: Path) -> Path:
    """Default observation ledger path: ``<contacts_root>/_observations.jsonl``."""
    return Path(contacts_root) / OBSERVATION_LOG_FILENAME


def default_supersession_log_path(contacts_root: Path) -> Path:
    """Default supersession ledger path: ``<contacts_root>/_observation_supersessions.jsonl``."""
    return Path(contacts_root) / SUPERSESSION_LOG_FILENAME


def _append_jsonl_line(
    path: Path, line: str, *, view: "storage.DirView | None" = None
) -> None:
    """Append one line to *path* durably (``O_APPEND`` + fsync).

    A ledger inside *view* (the contacts surface's directory) goes through that view, so
    the folders between the surface and the ledger are not followed through a symlink
    (only a view's own root is); an arbitrary ``log_path`` outside it goes through
    :func:`athenaeum.storage.append_file`.
    """
    data = line.encode("utf-8")
    if view is not None:
        try:
            relative = Path(path).relative_to(view.root)
        except ValueError:
            pass
        else:
            view.files.append(relative.as_posix(), data, whole_lines=True)
            return
    append_file(path, data, whole_lines=True)


def _placement_root(where: "storage.Destination | Path") -> Path:
    """The directory a writer writes under: a store-issued destination's root, or the path given.

    Writers take the place a store issued (:func:`athenaeum.storage.field_destination`,
    :func:`athenaeum.storage.record_destination`); the path form stays for callers that
    still hold one.
    """
    if isinstance(where, storage.Destination):
        if not storage.is_issued(where):
            raise TypeError("a Destination must be issued by the store (athenaeum.storage.place)")
        return where.root
    return cast(Path, where)


def entity_page_type(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
) -> str | None:
    """The ``type:`` of *uid*'s page, ``None`` when no page of that uid exists.

    The question :func:`athenaeum.storage.field_destination` asks to pick the rules that
    apply to a uid. Reads through the store's own content reader.
    """
    return _entity_page_type(store, config, uid, reader=store.content_reader())


def build_observation_record(
    *,
    obs_id: str,
    identifier: str,
    person_id: str,
    observed_at: str,
    source_msg_id: str,
) -> dict[str, Any]:
    """Build one observation record dict (the on-disk JSONL shape)."""
    return {
        "v": OBSERVATION_LOG_VERSION,
        "obs_id": obs_id,
        "identifier": identifier,
        "person_id": person_id,
        "observed_at": observed_at,
        "source_msg_id": source_msg_id,
    }


def append_observation(
    contacts_root: "storage.Destination | Path",
    *,
    obs_id: str,
    identifier: str,
    person_id: str,
    observed_at: str,
    source_msg_id: str,
    log_path: Path | None = None,
) -> Observation:
    """Append one observation record. Raises on a write failure (not best-effort).

    Unlike :func:`athenaeum.provenance.record_merge_provenance` (which
    swallows write failures because the merge's file-level side effects have
    already happened by the time it runs), an observation append IS the
    entire side effect here — there is nothing else to protect, so a failure
    must surface to the caller rather than be silently dropped.
    """
    contacts_root = _placement_root(contacts_root)
    surface = Path(contacts_root)
    record = build_observation_record(
        obs_id=obs_id,
        identifier=identifier,
        person_id=person_id,
        observed_at=observed_at,
        source_msg_id=source_msg_id,
    )
    target = (
        log_path
        if log_path is not None
        else default_observation_log_path(contacts_root)
    )
    _append_jsonl_line(
        target,
        json.dumps(record, separators=(",", ":")) + "\n",
        view=dir_view(surface),
    )
    return Observation(
        obs_id=obs_id,
        identifier=identifier,
        person_id=person_id,
        observed_at=observed_at,
        source_msg_id=source_msg_id,
    )


def build_supersession_record(
    *, retracts: str, reason: str, at: str | None = None
) -> dict[str, Any]:
    """Build one supersession record dict (the on-disk JSONL shape)."""
    return {
        "v": OBSERVATION_LOG_VERSION,
        "retracts": retracts,
        "reason": reason,
        "at": at if at is not None else now_iso(),
    }


def append_supersession(
    contacts_root: "storage.Destination | Path",
    *,
    retracts: str,
    reason: str,
    at: str | None = None,
    log_path: Path | None = None,
) -> Supersession:
    """Append one supersession (correction) record. Raises on write failure.

    ``retracts`` is the ``obs_id`` of the observation being corrected.
    Correction-of-a-correction is expressible (a later supersession can
    retract an earlier one's ``obs_id`` too, since supersessions are not
    addressable independently here — see :func:`fold_observations` for how
    the fold resolves the resulting chain) but the common case is retracting
    an :class:`Observation`.
    """
    contacts_root = _placement_root(contacts_root)
    surface = Path(contacts_root)
    record = build_supersession_record(retracts=retracts, reason=reason, at=at)
    target = (
        log_path
        if log_path is not None
        else default_supersession_log_path(contacts_root)
    )
    _append_jsonl_line(
        target,
        json.dumps(record, separators=(",", ":")) + "\n",
        view=dir_view(surface),
    )
    return Supersession(
        retracts=record["retracts"], reason=record["reason"], at=record["at"]
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read every well-formed JSON object line from *path*.

    Tolerates a torn/partial trailing line (a crash mid-write) or a hand-edit
    — such lines are skipped, not fatal, mirroring
    :func:`athenaeum.provenance.read_merge_provenance`. Returns ``[]`` when
    the file does not exist.
    """
    if not _present(path):
        return []
    try:
        raw_text = _read_file_text(path)
    except _STORAGE_ERRORS:
        return []
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if isinstance(record, dict):
            records.append(record)
    return records


def read_observations(
    contacts_root: Path, *, log_path: Path | None = None
) -> list[Observation]:
    """Read every well-formed observation record, in file order."""
    target = (
        log_path
        if log_path is not None
        else default_observation_log_path(contacts_root)
    )
    out: list[Observation] = []
    for rec in _read_jsonl(target):
        try:
            out.append(
                Observation(
                    obs_id=str(rec["obs_id"]),
                    identifier=str(rec["identifier"]),
                    person_id=str(rec["person_id"]),
                    observed_at=str(rec["observed_at"]),
                    source_msg_id=str(rec["source_msg_id"]),
                )
            )
        except KeyError:
            continue  # malformed record (missing a required key); skip
    return out


def read_supersessions(
    contacts_root: Path, *, log_path: Path | None = None
) -> list[Supersession]:
    """Read every well-formed supersession record, in file order."""
    target = (
        log_path
        if log_path is not None
        else default_supersession_log_path(contacts_root)
    )
    out: list[Supersession] = []
    for rec in _read_jsonl(target):
        try:
            out.append(
                Supersession(
                    retracts=str(rec["retracts"]),
                    reason=str(rec["reason"]),
                    at=str(rec["at"]),
                )
            )
        except KeyError:
            continue
    return out


def fold_observations(
    observations: list[Observation],
    supersessions: list[Supersession] | None = None,
) -> dict[str, list[Observation]]:
    """Deterministically fold observations into ``{identifier: [live obs]}``.

    The read-side "latest uncontradicted" resolution the issue specifies:

    1. Drop every observation whose ``obs_id`` is named by ANY supersession's
       ``retracts`` — a corrected observation is gone, permanently (the
       supersession record itself is never deleted; it just removes its
       target from every future fold).
    2. Group the SURVIVING observations by ``identifier``.
    3. Within each identifier's group, keep one entry per DISTINCT
       ``person_id`` — the most recent survives (by ``observed_at``, then
       ``obs_id`` as a stable tie-break when two observations share a
       timestamp) — but a genuinely different ``person_id`` is NEVER
       collapsed into the same slot. This is what makes a shared-address
       read return ALL currently-attributed persons rather than only the
       newest write for that identifier.

    Deliberately no similarity/clustering step: two observations are "the
    same claim" if and only if they share both ``identifier`` AND
    ``person_id`` — string equality, nothing fuzzier. Two different people
    sharing one address is not a conflict to resolve; it is exactly the
    shared-address case the issue calls out, so both survive. A correction
    (Jason -> Janice) works by RETRACTING the Jason observation via a
    supersession, not by the fold guessing which of two same-identifier
    writes is more authoritative.

    Returns ``{identifier: [Observation, ...]}`` — each identifier's list is
    sorted by ``observed_at`` (then ``obs_id``) for deterministic output;
    an identifier with no surviving observations is simply absent (never an
    empty list).
    """
    retracted = {s.retracts for s in (supersessions or [])}
    live = [o for o in observations if o.obs_id not in retracted]

    by_identifier: dict[str, list[Observation]] = {}
    for obs in live:
        by_identifier.setdefault(obs.identifier, []).append(obs)

    folded: dict[str, list[Observation]] = {}
    for identifier, obs_list in by_identifier.items():
        # Keep the latest observation per distinct person_id (deterministic
        # tie-break on obs_id so two same-timestamp writes fold predictably
        # regardless of input order).
        latest_by_person: dict[str, Observation] = {}
        for obs in obs_list:
            current = latest_by_person.get(obs.person_id)
            if current is None or (obs.observed_at, obs.obs_id) > (
                current.observed_at,
                current.obs_id,
            ):
                latest_by_person[obs.person_id] = obs
        folded[identifier] = sorted(
            latest_by_person.values(), key=lambda o: (o.observed_at, o.obs_id)
        )
    return folded


def resolve_identifier(
    identifier: str,
    observations: list[Observation],
    supersessions: list[Supersession] | None = None,
) -> list[Observation]:
    """Convenience: fold, then return the live observations for one identifier.

    Returns ``[]`` when the identifier has no surviving observations (never
    seen, or every observation for it was retracted).
    """
    return fold_observations(observations, supersessions).get(identifier, [])


# ---------------------------------------------------------------------------
# 5. Hard-bounce recognition + mark (issue athenaeum#765)
# ---------------------------------------------------------------------------
#
# Voltaire's ``bounce.ts`` (see ``docs/design/deprecated-email-tracking.md``,
# superseded by this issue) gates a HARD bounce on an RFC 3463 enhanced
# delivery-status code of the PERMANENT-FAILURE class, ``5.x.x``; a ``4.x``
# code is a transient give-up (a "potentially stale" case, e.g. a
# live address behind a temporary Office 365 routing misconfiguration) and is
# deliberately OUT OF SCOPE — marking a ``4.x``-diagnosed address bounced
# would be wrong. :func:`detect_hard_bounce_fact` keys on that same ``5.x.x``
# signal, so a ``4.x`` report (or an ambiguous one naming more than one
# address) simply never matches and falls through to the ordinary
# prose-classification tiers untouched — "nothing is rejected, a
# non-conformant note just climbs a tier," the same posture every other
# raw-intake shape in this pipeline already has.
#
# The mark is a VALID-TIME close (``valid_until``), reusing the EXISTING
# claim-validity mechanism (issue athenaeum#308, :func:`athenaeum.models.valid_until_expired`)
# rather than inventing a ``bounced``/``deprecated`` status enum — "deliverable
# until the observed date" is exactly what that mechanism already expresses.
# No new ledger file: the mark is upserted onto the identifier's own
# contact-record frontmatter on the excluded contacts surface, in place —
# idempotent (re-reporting the identical fact is a no-op), and the identifier
# is never deleted, only ever gains fields.

#: An RFC 3463 enhanced delivery-status code restricted to the ``5.x.x``
#: permanent-failure class. Matches ``550 5.1.1 user unknown`` and bare
#: ``5.1.1`` alike; never matches a ``4.x.x`` transient code.
_HARD_BOUNCE_CODE_RE = re.compile(r"\b5\.\d{1,3}\.\d{1,3}\b")


@dataclass(frozen=True)
class HardBounceFact:
    """A hard-bounce fact recognized in ordinary free-text raw intake.

    ``identifier`` is the single email-shaped token the note names;
    ``diagnostic`` is the verbatim line the ``5.x.x`` status code was found
    on (falling back to the bare matched code if line-splitting somehow
    yields nothing, which cannot happen for the input :func:`detect_hard_bounce_fact`
    itself already required to match).
    """

    identifier: str
    diagnostic: str


def find_hard_bounce_code(text: str) -> str | None:
    """Return the first ``5.x.x`` hard-failure code in *text*, or ``None``.

    The public half of :data:`_HARD_BOUNCE_CODE_RE`, split out (issue athenaeum#854)
    so a caller that needs to report *which* Tier-0 condition a candidate note
    failed — :mod:`athenaeum.bounce_contract` — can ask this question with the
    SAME predicate :func:`detect_hard_bounce_fact` gates on, rather than
    re-deriving the code shape and drifting from it.
    """
    match = _HARD_BOUNCE_CODE_RE.search(text or "")
    return match.group(0) if match is not None else None


def detect_hard_bounce_fact(text: str) -> HardBounceFact | None:
    """Recognize a hard-bounce fact in free text, or ``None`` — never guesses.

    Deliberately conservative: BOTH of these must hold, or this declines so
    the note falls through to ordinary prose classification exactly like any
    other raw intake file (issue athenaeum#765 — "nothing is rejected"):

    - exactly ONE email-shaped token (:func:`find_inline_emails`) — a note
      naming zero or several addresses is ambiguous and left to reasoning,
      not guessed at;
    - a ``5.x.x`` enhanced-status-code diagnostic
      (:data:`_HARD_BOUNCE_CODE_RE`) somewhere in the text — a ``4.x`` (or
      no) diagnostic never matches, which is what keeps the
      transient case out of scope by construction rather than by a separate
      status check.
    """
    emails = find_inline_emails(text or "")
    if len(emails) != 1:
        return None
    code = find_hard_bounce_code(text or "")
    if code is None:
        return None
    diagnostic = next(
        (line.strip() for line in (text or "").splitlines() if code in line),
        code,
    )
    return HardBounceFact(identifier=emails[0], diagnostic=diagnostic)


#: A bare base-class SMTP permanent-failure reply code (RFC 5321 §4.2.3),
#: restricted to the 550-559 range — the shape a non-DSN-compliant MTA's
#: reply takes when it carries no RFC 3463 enhanced ``5.x.x`` subcode at all
#: (``550 user unknown``, ``552 mailbox full``). Deliberately narrower than
#: "any 5xx": 550-559 is the documented permanent-failure band this contract
#: recognizes; a code outside it is left to reasoning rather than guessed at.
#:
#: A BARE word-boundary match on 550-559 is not enough on its own — QA review
#: (issue athenaeum#1341) empirically confirmed it false-positives on ordinary
#: prose with zero SMTP/diagnostic context ("closed a $550 round", "ticket
#: number 552", "booth 550", "invoice number 559"), which — combined with a lone nearby
#: email address — would silently write a bogus ``bounced:`` value onto a
#: real person's wiki page. Unlike the RFC ``5.x.x`` sibling
#: (:data:`_HARD_BOUNCE_CODE_RE`), whose dotted-triple shape essentially never
#: appears by coincidence in prose, a bare 3-digit number needs an explicit
#: diagnostic-context requirement to be safe. voltaire's
#: ``buildBounceIntakeBody`` (`src/tiers/bounce-intake.ts`) always frames the
#: verbatim diagnostic behind a recognizable intro phrase containing the word
#: "diagnostic" — "Delivery diagnostic, verbatim: <code> ..." — or, for a raw
#: RFC 3464 DSN ``Diagnostic-Code`` field copied verbatim, an ``smtp;``
#: prefix. This pattern requires one of those context markers (or "DSN
#: status"/"SMTP reply"/"SMTP response") to appear on the same line, shortly
#: before the code, rather than matching the bare code anywhere in the body.
_BARE_SMTP_5XX_CODE_RE = re.compile(
    r"""
    (?:
        \bsmtp;\s*
        |
        \b(?:diagnostic|dsn\ status|smtp\ reply|smtp\ response)\b[^\n]{0,40}?
    )
    \b(55[0-9])\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

#: Verified-permanent, non-RFC-3463 list-verification verdict tokens this
#: module additionally recognizes as a hard-undeliverable signal with no
#: enhanced status code to carry. Sourced from voltaire's own
#: ``VERIFALIA_VERDICT_TO_RFC3463`` map
#: (``src/tiers/bounce-bio-backfill.ts``) — the verdicts voltaire itself
#: treats as verified, permanent, non-guessed failures and normally maps to a
#: conforming ``5.x.x`` code before submission (which lands on
#: :func:`detect_hard_bounce_fact`'s path instead). This tuple is a backstop
#: for the same verdict reaching raw intake UNnormalized — a different
#: producer, or a note predating that normalization — so it is not left with
#: no structured home at all. Deliberately excludes ``SmtpConnectionTimeout``:
#: voltaire's own comment marks it transient/connectivity, not a verified
#: permanent failure, and it must keep falling through to ordinary reasoning
#: with no bounce mark of any kind.
VERIFIED_NON_RFC_BOUNCE_VERDICTS: tuple[str, ...] = (
    "MailboxDoesNotExist",
    "DomainDoesNotExist",
    "DomainHasNullMx",
)


@dataclass(frozen=True)
class BounceVerdictFact:
    """A verified-undeliverable, non-RFC-3463 bounce verdict recognized in
    ordinary free-text raw intake (reversal of athenaeum#852's read-only
    stance for this narrow class — see ``tier0_marks.tier0_bounce_verdict_mark``).

    ``identifier`` is the single email-shaped token the note names;
    ``verdict`` is the bare SMTP code or verdict token that matched;
    ``diagnostic`` is the verbatim line it was found on (falling back to the
    bare matched verdict if line-splitting yields nothing).
    """

    identifier: str
    verdict: str
    diagnostic: str


def find_bare_smtp_5xx_code(text: str) -> str | None:
    """Return the first bare 550-559 SMTP reply code in *text*, or ``None``.

    Requires actual SMTP-diagnostic context around the code — same line as,
    and shortly after, a recognized diagnostic-intro phrase containing
    "diagnostic", "DSN status", "SMTP reply", or "SMTP response" — or an
    ``smtp;`` prefix (RFC 3464 ``Diagnostic-Code`` shape) — not just a
    word-boundary match anywhere in *text*. See :data:`_BARE_SMTP_5XX_CODE_RE`
    for why: a bare 3-digit number in the 550-559 range appears in ordinary
    prose ("closed a $550 round", "ticket number 552") far too often to trust
    without it.

    Matches independently of whether an RFC 3463 enhanced code is ALSO
    present elsewhere in *text* — callers that need "non-RFC only" combine
    this with a :func:`find_hard_bounce_code` check of their own, exactly as
    :func:`detect_bounce_verdict_fact` does below.
    """
    match = _BARE_SMTP_5XX_CODE_RE.search(text or "")
    return match.group(1) if match is not None else None


def find_verified_bounce_verdict_token(text: str) -> str | None:
    """Return the first :data:`VERIFIED_NON_RFC_BOUNCE_VERDICTS` token found
    in *text* as a whole word, or ``None``.
    """
    body = text or ""
    for token in VERIFIED_NON_RFC_BOUNCE_VERDICTS:
        if re.search(rf"\b{re.escape(token)}\b", body):
            return token
    return None


def detect_bounce_verdict_fact(text: str) -> BounceVerdictFact | None:
    """Recognize a verified-undeliverable, non-RFC bounce verdict in free
    text, or ``None`` — never guesses.

    Deliberately conservative, mirroring :func:`detect_hard_bounce_fact`'s
    shape exactly:

    - exactly ONE email-shaped token — ambiguous otherwise, left to
      reasoning;
    - text carries NO RFC 3463 ``5.x.x`` enhanced code — that shape is
      :func:`detect_hard_bounce_fact`'s territory exclusively (it is checked
      here for standalone correctness, not merely relied on via dispatch
      order — see ``tier0_marks.tier0_bounce_verdict_mark``'s docstring); and
    - a bare 550-559 SMTP reply code (:func:`find_bare_smtp_5xx_code`) OR a
      :data:`VERIFIED_NON_RFC_BOUNCE_VERDICTS` token
      (:func:`find_verified_bounce_verdict_token`) appears somewhere in the
      text.

    A ``4.x`` transient diagnostic, ``SmtpConnectionTimeout``, or any other
    unrecognized diagnostic never matches — it is left for the reasoning
    tiers, exactly like today.
    """
    emails = find_inline_emails(text or "")
    if len(emails) != 1:
        return None
    if find_hard_bounce_code(text or "") is not None:
        # Already RFC 3463-conforming — detect_hard_bounce_fact's territory.
        return None
    verdict = find_bare_smtp_5xx_code(text or "") or find_verified_bounce_verdict_token(
        text or ""
    )
    if verdict is None:
        return None
    diagnostic = next(
        (line.strip() for line in (text or "").splitlines() if verdict in line),
        verdict,
    )
    return BounceVerdictFact(
        identifier=emails[0], verdict=verdict, diagnostic=diagnostic
    )


#: Direct-instruction shape: "do not email <address>", "don't email X",
#: "must not be emailed", "should not be contacted by email". Matches the
#: maecenas opt-out migration's exact wording (issue athenaeum#1121).
_DO_NOT_EMAIL_INSTRUCTION_RE = re.compile(
    r"\b(?:do not|don'?t|must not|should not) (?:e-?mail\b|contact\b.{0,40}\bemail)",
    re.I,
)

#: Reported-opt-out shape: the statement attributes the "stop emailing me"
#: request to the person themselves, rather than issuing it as an
#: instruction. Issue athenaeum#1121 treats the two as equivalent — the
#: difference is provenance (who said it), not whether the person opted out.
_DO_NOT_EMAIL_OPTOUT_RE = re.compile(
    r"\basked (?:not to be (?:emailed|contacted)|to (?:stop receiving email|opt out|unsubscribe))\b"
    r"|\bopted out\b",
    re.I,
)


@dataclass(frozen=True)
class DoNotEmailFact:
    """A do-not-email fact recognized in ordinary free-text raw intake.

    ``identifier`` is the single email-shaped token the note names;
    ``reason`` is the verbatim sentence the instruction/opt-out phrase was
    found in (falling back to the first line of the note), used to populate
    ``do_not_email_reason`` on the target wiki page (issue athenaeum#1121).
    """

    identifier: str
    reason: str


def detect_do_not_email_fact(text: str) -> DoNotEmailFact | None:
    """Recognize a do-not-email fact in free text, or ``None`` — never guesses.

    Issue athenaeum#1121: an intake statement sets ``do_not_email: true`` when
    its subject is an address or a person and its predicate is that they must
    not be emailed — covering both the direct instruction ("Do not email
    ``<address>``") and the reported opt-out ("X asked to stop receiving
    email"). Deliberately conservative, mirroring :func:`detect_hard_bounce_fact`'s
    shape:

    - exactly ONE email-shaped token (:func:`find_inline_emails`) — a note
      naming zero or several addresses is ambiguous and left to reasoning,
      not guessed at;
    - a recognized instruction or reported-opt-out phrase
      (:data:`_DO_NOT_EMAIL_INSTRUCTION_RE` / :data:`_DO_NOT_EMAIL_OPTOUT_RE`)
      somewhere in the text;
    - NOT a hard-bounce report (:func:`find_hard_bounce_code`) — a ``5.x.x``
      diagnostic is a deliverability fact, never consent (an
      operator ruling), and :func:`tier0_bounce_mark` owns that shape
      exclusively.

    Asymmetry governs the two thresholds above: a false positive here costs
    one un-emailed contact; a false negative emails someone who asked not to
    be. The single-address and bounce-exclusion gates keep false positives
    rare without giving up on recall for the shapes this issue names.
    """
    emails = find_inline_emails(text or "")
    if len(emails) != 1:
        return None
    if find_hard_bounce_code(text or "") is not None:
        # Deliverability, not consent — leave it to tier0_bounce_mark.
        return None
    instruction_match = _DO_NOT_EMAIL_INSTRUCTION_RE.search(text or "")
    optout_match = _DO_NOT_EMAIL_OPTOUT_RE.search(text or "")
    if instruction_match is None and optout_match is None:
        return None

    # Reason = the sentence the matched phrase appears in, trimmed. Sentence
    # boundaries require a following whitespace/end-of-string (not just any
    # ``.``) so a domain period inside the matched email address itself
    # (e.g. "namwil.com") is never mistaken for a sentence break. Falls back
    # to the first non-empty line if sentence-splitting finds nothing (cannot
    # happen for input that already matched above, but mirrors
    # detect_hard_bounce_fact's defensive fallback shape).
    match = instruction_match or optout_match
    assert match is not None
    body = text or ""
    _sentence_break_re = re.compile(r"[.!?](?=\s|$)")
    sentence_start = 0
    for boundary in _sentence_break_re.finditer(body, 0, match.start()):
        sentence_start = boundary.end()
    end_boundary = _sentence_break_re.search(body, match.end())
    sentence_end = end_boundary.end() if end_boundary is not None else len(body)
    reason = body[sentence_start:sentence_end].strip()
    if not reason:
        reason = next((line.strip() for line in body.splitlines() if line.strip()), "")
    return DoNotEmailFact(identifier=emails[0], reason=reason)


def default_bounce_record_path(contacts_root: Path, identifier: str) -> Path:
    """Per-identifier contact-record path under the (excluded) contacts surface.

    The FALLBACK placement, used only when no existing record already lists
    the address (issue athenaeum#850 — :func:`resolve_contact_record` is asked first).
    One record per IDENTIFIER, so the bounce is recorded even when nothing on
    the surface knows whose address it is.
    """
    return Path(contacts_root) / f"contact-{slugify(identifier)}.md"


#: List-valued frontmatter fields on a contacts-surface record that hold the
#: ADDRESSES a person is known by. :func:`resolve_contact_record` scans these
#: to answer "does a record for this address already exist?" before
#: :func:`mark_bounced` falls back to minting a slug-keyed record (issue athenaeum#850).
#: ``emails`` is what the athenaeum#479/#502 migrator writes onto every record it
#: creates (see :func:`athenaeum.storage_migrate._render_excluded_record`);
#: ``former_emails`` / ``alt_emails`` are folded INTO ``emails`` by that
#: migrator but a hand-authored or earlier-migrated record can still carry
#: them, and they hold the same kind of value — an address this person is
#: known by — so resolution reads all three.
CONTACT_IDENTIFIER_FIELDS: tuple[str, ...] = ("emails", "former_emails", "alt_emails")

#: Frontmatter key holding PER-IDENTIFIER valid-time closes on a record that
#: lists several addresses (issue athenaeum#850). See :func:`mark_bounced` for why a
#: person record cannot carry the mark as a bare top-level ``valid_until``.
IDENTIFIER_VALIDITY_FIELD = "identifier_validity"

#: Frontmatter key holding PER-VALUE provenance + usage classification on a
#: contact record (issue athenaeum#866). Deliberately the same shape as
#: :data:`IDENTIFIER_VALIDITY_FIELD` — a list of dicts keyed by
#: ``identifier`` — because it answers the same *kind* of question ("what do
#: we know about THIS address, not this record") and a record listing several
#: addresses cannot carry either mark as a bare top-level field without
#: asserting it of the person.
CONTACT_CLASSIFICATION_FIELD = "contact_classification"

#: Frontmatter key holding the per-identifier ALIAS RELATION a value carries
#: on a contact record (issue athenaeum#2212, design §7.1): why this address
#: is on this person's record when it is not simply theirs — a role inbox they
#: own, an address shared with someone else, a former-name address, or a
#: personal alias. Deliberately the same per-identifier list-of-dicts shape as
#: :data:`IDENTIFIER_VALIDITY_FIELD` and :data:`CONTACT_CLASSIFICATION_FIELD`,
#: because it answers the same kind of question about one VALUE rather than
#: about the person — and it joins them in
#: ``contact_record_fold._PER_IDENTIFIER_FACT_FIELDS`` so a fold carries the
#: entry with the address it describes.
IDENTIFIER_RELATION_FIELD = "identifier_relation"

#: The relation vocabulary an :data:`IDENTIFIER_RELATION_FIELD` entry may
#: carry (design §6.3). The SAME four strings as
#: ``pii_attribution.ALIAS_RELATIONS``, restated here rather than imported:
#: ``pii_attribution`` is an L3 sibling that imports THIS module at module
#: scope, so any edge back — module-scope, function-local, or deferred —
#: would close a two-node import cycle, and
#: ``tests/test_import_graph_acyclic.py`` counts function-local imports as
#: graph edges too. The duplication IS the layering, not an oversight; a test
#: pins the two tuples equal so they cannot drift.
IDENTIFIER_RELATIONS: tuple[str, ...] = (
    "role-inbox",
    "shared",
    "former-name",
    "personal-alias",
)

#: Usage class: the address was seen in real communication with this person —
#: they wrote to us from it, or we have corresponded with it before. Evidence
#: of use, which is what makes outreach to it a continuation rather than an
#: initiation.
USAGE_CLASS_OBSERVED = "observed"

#: Usage class: the address was supplied by a data provider / vendor. Storable
#: and syncable to an address book, NOT eligible for outreach absent prior
#: communication — the distinction issue athenaeum#866 exists to make
#: representable.
USAGE_CLASS_PROVIDER = "provider"

#: Usage class for a value carrying no classification entry at all — every
#: contact value written before issue athenaeum#866. NOT a synonym for
#: "usable": an unclassified value is one whose provenance was never recorded,
#: so nothing is known about how it was obtained. It is reported as
#: ``unclassified`` and is NOT outreach-eligible (AC: "never silently
#: defaulted to usable").
USAGE_CLASS_UNCLASSIFIED = "unclassified"

#: Every usage class, most-authoritative first. Order is load-bearing: it IS
#: the no-downgrade ladder :func:`_classification_outranks` reads.
USAGE_CLASSES: tuple[str, ...] = (
    USAGE_CLASS_OBSERVED,
    USAGE_CLASS_PROVIDER,
    USAGE_CLASS_UNCLASSIFIED,
)

#: The usage classes a value may be used to INITIATE contact from. Only
#: :data:`USAGE_CLASS_OBSERVED` qualifies — address-book population and
#: outreach eligibility are different permissions (issue athenaeum#866), and
#: this tuple is the machine-readable statement of the narrower one. Storage
#: and address-book sync are gated by neither: every class may be stored.
OUTREACH_ELIGIBLE_CLASSES: tuple[str, ...] = (USAGE_CLASS_OBSERVED,)


def _classification_rank(usage_class: str) -> int:
    """Position of *usage_class* in :data:`USAGE_CLASSES`; unknown ranks last.

    An unrecognized class read off a hand-edited record must never outrank a
    known one — it sorts with ``unclassified``, the weakest position, so a
    typo can neither win a no-downgrade comparison nor confer eligibility.
    """
    try:
        return USAGE_CLASSES.index(usage_class)
    except ValueError:
        return len(USAGE_CLASSES)


def _classification_outranks(incoming: str, existing: str) -> bool:
    """True when *incoming* is a strictly stronger claim than *existing*.

    "Evidence of use outranks purchase" (issue athenaeum#866): ``observed``
    beats ``provider`` beats ``unclassified``. Equal classes do NOT outrank —
    a re-assertion of the same class refreshes provenance in place rather than
    counting as a change, which is what keeps a repeated write idempotent.
    """
    return _classification_rank(incoming) < _classification_rank(existing)


def normalize_identifier(identifier: str) -> str:
    """Casefold + strip an email identifier for COMPARISON only.

    Never used to rewrite a stored value: an address is recorded exactly as
    it was observed, and matched case-insensitively (the domain half is
    case-insensitive per RFC 5321, and no real-world mail store this module
    talks to treats the local part as case-sensitive either — matching
    case-sensitively would silently mint a duplicate record for
    ``Alex@example.org``, which is the very failure athenaeum#850 is about).
    """
    return (identifier or "").strip().lower()


def identifiers_on_record(meta: dict[str, Any] | None) -> list[str]:
    """Every address *meta* lists across :data:`CONTACT_IDENTIFIER_FIELDS`.

    Returns the values verbatim (not normalized), in field then list order,
    skipping non-string and blank entries. A record that lists no address at
    all — including a slug-keyed bounce record, whose address lives in
    ``identifier:`` rather than in a list — returns ``[]``.
    """
    if not isinstance(meta, dict):
        return []
    found: list[str] = []
    for field_name in CONTACT_IDENTIFIER_FIELDS:
        value = meta.get(field_name)
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list):
            continue
        found += [
            item.strip() for item in value if isinstance(item, str) and item.strip()
        ]
    return found


def record_lists_identifier(meta: dict[str, Any] | None, identifier: str) -> bool:
    """True when *meta* already lists *identifier* among its addresses."""
    wanted = normalize_identifier(identifier)
    if not wanted:
        return False
    return any(
        normalize_identifier(item) == wanted for item in identifiers_on_record(meta)
    )


def iter_contact_records(contacts_root: Path) -> list[Path]:
    """Every ``*.md`` record under the contacts surface, recursively, sorted.

    Sorted so resolution is DETERMINISTIC — the same store always resolves an
    address to the same record, which is what makes a re-reported bounce a
    true no-op rather than a coin flip between two records. Missing root
    yields ``[]`` (never raises), mirroring :func:`iter_corpus_files`. The
    ``_``-prefixed JSONL ledgers are excluded by the ``*.md`` glob itself.
    """
    root = Path(contacts_root)
    if not _is_directory(root):
        return []
    return sorted(root / meta.key.name for meta in dir_view(root).pages.list(hidden=True))


def contact_record_stamps(
    contacts_root: Path, unreadable: Callable[[str, OSError], None] | None = None
) -> dict[str, tuple[int, int, int, int]] | None:
    """The file stamps of :func:`iter_contact_records`'s files, by relative name, or ``None``."""
    root = Path(contacts_root)
    if not _is_directory(root):
        return None
    return dir_view(root).pages.stamps(unreadable)


def _log_collision_summary(
    uid_collisions: int, address_collisions: int | None
) -> None:
    """Log one line summarising collided keys on a contacts surface (athenaeum#2188).

    The level follows what the counts mean. A uid claimed by more than one
    record is a store defect (resolution silently picks the first), so any
    uid collision makes the line a WARNING. A shared address is legitimate —
    one household or role address can belong to several people, and the
    observation log models that — so address-only collisions are INFO. A
    clean surface logs nothing.

    *address_collisions* is ``None`` for a scan that never indexed addresses
    (:func:`build_contact_record_uid_index`); the address clause is then left
    out rather than reported as a false zero.
    """
    if uid_collisions + (address_collisions or 0) <= 0:
        return
    level = logging.WARNING if uid_collisions > 0 else logging.INFO
    hint = (
        "run `athenaeum repair --contact-records` (dry-run) / "
        "`athenaeum contact-surface-lint` (per-key detail at DEBUG)"
    )
    if address_collisions is None:
        log.log(
            level,
            "contact surface: %d uid(s) claimed by >1 record — %s",
            uid_collisions,
            hint,
        )
        return
    log.log(
        level,
        "contact surface: %d uid(s) claimed by >1 record, %d address(es) on >1 "
        "record — %s",
        uid_collisions,
        address_collisions,
        hint,
    )


class ExcludedRecordIndex:
    """Every record on one excluded surface, indexed by ``uid`` AND by address.

    Built by a SINGLE :func:`iter_contact_records` pass (issue athenaeum#883), so a
    caller resolving N records pays the O(corpus) scan once rather than N
    times. It is the by-ADDRESS sibling of the by-uid fix athenaeum#877/#879 already
    landed: :func:`resolve_contact_record` still paid a full scan **per call**,
    and it has three callers — :func:`athenaeum.bounce_join.join_identifier`,
    :func:`classify_contact_value`, and :func:`mark_bounced` (reached from
    ``librarian``'s compile loop via ``tier0_bounce_mark``) — each paying it
    independently.

    **Resolution discipline is IDENTICAL to the unindexed functions**, so
    moving a caller onto the index never changes WHICH record it resolves:

    - the FIRST match in :func:`iter_contact_records` order wins (that
      function sorts, so the same store always yields the same mapping);
    - log (never raise) when a key resolves to several records — one summary
      line per load, per-key detail at DEBUG (athenaeum#2188);
    - keys are ``str(...).strip()``-coerced exactly as
      :func:`resolve_contact_record_for_uid` compares them, and addresses are
      :func:`normalize_identifier`-keyed exactly as
      :func:`record_lists_identifier` compares them;
    - a missing root yields an EMPTY index, never a raise.

    **Staleness (issue athenaeum#850).** :func:`mark_bounced` MINTS a record when
    resolution returns ``None``, and merges new identifiers onto existing
    records. A long-lived index that is never invalidated would answer a
    stale ``None`` for the second lookup of one address in a batch and mint a
    DUPLICATE record — athenaeum#850's exact failure, reintroduced. So this index
    takes :class:`~athenaeum.models.EntityIndex`'s architectural answer: a
    ONE-SHOT load, plus an explicit :meth:`register` that the WRITER calls
    after every write. (The analogy is architectural, not a signature match —
    ``EntityIndex.register`` takes a page object; this takes a path.) Nothing
    else invalidates it: after the load, only ``register`` mutates it, which
    is what makes resolution stable across a batch of interleaved writes.

    **The load is LAZY** — deferred to the first lookup rather than done in
    ``__init__``, the same shape :func:`read_entities` uses for its indexes and
    for the same reason. The compile loop constructs one of these per run
    ABOVE ``process_one``, but only a conforming hard-bounce note ever
    resolves through it — "a handful per compile run, not the full candidate
    population". An eager load would charge every run an O(corpus) scan to
    answer zero lookups, turning a cost fix into a cost regression for the
    common case. One-shot and lazy are not in tension: the scan still happens
    at most once per index.

    ``by_identifier`` retains ALL matches for a key internally and exposes
    first-match-wins as the default read, so an all-matches accessor is a
    different read of the same index rather than a second scan (issue
    athenaeum#884 adds exactly that).
    """

    def __init__(self, contacts_root: Path) -> None:
        self.contacts_root = Path(contacts_root)
        self._by_uid: dict[str, list[Path]] = {}
        self._by_identifier: dict[str, list[Path]] = {}
        # athenaeum#3995: which keys each path is listed under, so a rewrite can
        # drop the keys it removed without walking every key.
        self._keys_of: dict[Path, set[tuple[bool, str]]] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        """Scan the surface once, on first use. Idempotent."""
        if self._loaded:
            return
        # Set BEFORE indexing so a re-entrant call (a log handler that reads
        # the index, say) cannot trigger a second scan mid-load.
        self._loaded = True
        began = time.monotonic(), time.process_time()
        once: dict[Any, Any] = {}
        for path in iter_contact_records(self.contacts_root):
            with scan_checks(once):
                self._index_record(path)
        self._warn_collisions()
        wall = time.monotonic() - began[0]
        if wall >= 1.0:
            log.info(
                "step contact-index done: wall=%.1fs cpu=%.1fs",
                wall,
                time.process_time() - began[1],
            )

    def _index_record(self, path: Path) -> None:
        """Add one record's uid and every address it lists to both maps.

        Append-only per key: the first path seen for a key stays first, which
        is what makes first-match-wins survive a mid-batch :meth:`register`.
        """
        for by_uid, key in self._record_keys(read_bounce_record(path)):
            self._append(self._by_uid if by_uid else self._by_identifier, key, path)
            self._keys_of.setdefault(path, set()).add((by_uid, key))
        # A slug-keyed bounce record carries its address in `identifier:`
        # rather than in a list, so `identifiers_on_record` returns [] for it
        # (documented there). `record_lists_identifier` agrees — it reads the
        # same helper — so indexing it here would resolve an address the
        # unindexed function does not, which is the one divergence this class
        # must never have.

    @staticmethod
    def _record_keys(meta: dict[str, Any]) -> list[tuple[bool, str]]:
        """``(is_uid_key, key)`` for every key a record with *meta* is indexed under."""
        keys: list[tuple[bool, str]] = []
        uid = _normalize_frontmatter_uid(meta.get("uid"))
        if uid:
            keys.append((True, uid))
        for identifier in identifiers_on_record(meta):
            key = normalize_identifier(identifier)
            if key:
                keys.append((False, key))
        return keys

    @staticmethod
    def _append(target: dict[str, list[Path]], key: str, path: Path) -> None:
        paths = target.setdefault(key, [])
        if path not in paths:
            paths.append(path)

    def _warn_collisions(self) -> None:
        """ONE summary line per load; the per-key detail goes to DEBUG (athenaeum#2188).

        Every CLI ``recall`` loads this index, so a per-key WARNING turned
        each lookup into hundreds of lines of preamble on a store with a few
        hundred collided keys. The per-key lines keep their content (key,
        count, first-path name) for whoever turns DEBUG on to investigate.
        """
        uid_collisions = 0
        for uid, paths in self._by_uid.items():
            if len(paths) > 1:
                uid_collisions += 1
                log.debug(
                    "uid %r resolves to %d contact records; indexing the first "
                    "(%s). See resolve_contact_record's docstring for the same "
                    "shared-value posture.",
                    uid,
                    len(paths),
                    paths[0].name,
                )
        address_collisions = 0
        for paths in self._by_identifier.values():
            if len(paths) > 1:
                address_collisions += 1
                log.debug(
                    "identifier resolves to %d contact records; annotating the "
                    "first (%s). A shared address is legitimate — see the "
                    "observation log.",
                    len(paths),
                    paths[0].name,
                )
        _log_collision_summary(uid_collisions, address_collisions)

    def by_uid(self, uid: str) -> Path | None:
        """The record whose frontmatter ``uid`` equals *uid*, or ``None``.

        An empty/blank *uid* never matches — otherwise it would match every
        record carrying no ``uid:`` at all, which is never a lookup's intent.
        """
        wanted = str(uid).strip()
        if not wanted:
            return None
        self._ensure_loaded()
        paths = self._by_uid.get(wanted)
        return paths[0] if paths else None

    def by_identifier(self, identifier: str) -> Path | None:
        """The first record listing *identifier*, or ``None`` — first-wins."""
        paths = self.all_by_identifier(identifier)
        return paths[0] if paths else None

    def all_by_identifier(self, identifier: str) -> list[Path]:
        """EVERY record listing *identifier*, in scan order (may be empty).

        The all-matches read athenaeum#884 needs, and the reason this index was
        committed to retaining every match for a key internally rather than
        only the first: an all-matches lookup is a different ACCESSOR on the
        same index, not a second scan.

        Why both exist rather than one: first-match-wins is the right posture
        for :func:`mark_bounced` (a deliverability fact has to land SOMEWHERE,
        deterministically, and a shared address is legitimate) and the WRONG
        posture for identity resolution (silently picking one of several
        people an address might belong to is exactly the guess the correction
        applier must refuse). Same data, two questions.
        """
        key = normalize_identifier(identifier)
        if not key:
            return []
        self._ensure_loaded()
        return list(self._by_identifier.get(key, ()))

    def all_by_uid(self, uid: str) -> list[Path]:
        """EVERY record carrying *uid*, in scan order (may be empty).

        The all-matches sibling of :meth:`by_uid`, for the contact-record fold
        (issue athenaeum#2184), which must reach every record an absorbed uid
        left behind — not only the first. A path registered earlier and since
        retired (renamed off the surface) is filtered out.
        """
        wanted = str(uid).strip()
        if not wanted:
            return []
        self._ensure_loaded()
        return [p for p in self._by_uid.get(wanted, ()) if _present(p)]

    def uids(self) -> list[str]:
        """Every uid on the surface, in first-seen scan order."""
        self._ensure_loaded()
        return list(self._by_uid)

    def uid_map(self) -> dict[str, Path]:
        """``uid -> first record`` — the shape :func:`build_contact_record_uid_index` returns."""
        self._ensure_loaded()
        return {uid: paths[0] for uid, paths in self._by_uid.items() if paths}

    def register(self, path: Path) -> None:
        """Re-index *path* WHOLESALE after a write — uid and its full address list.

        Wholesale, not a single-key insert, because :func:`mark_bounced` both
        mints new records and MERGES new identifiers onto existing ones: an
        insert keyed only on the address just written would miss the merge
        case and leave the index disagreeing with disk.

        Registering never changes which record an already-indexed key resolves
        to — :meth:`_index_record` appends — so batch resolution stays stable
        no matter how writes interleave with reads. Re-registering the same
        path is idempotent.

        Loads first, deliberately: registering into a not-yet-loaded index
        would place the just-written record FIRST for its keys, ahead of
        records already on disk, and first-wins would then resolve differently
        depending on whether a write happened before the first read.
        """
        self._ensure_loaded()
        self._index_record(Path(path))

    def unregister(self, path: Path) -> None:
        """Remove *path* from both maps — the erasure-cascade counterpart to :meth:`register`.

        Added for issue athenaeum#2182: a caller that deletes a contact
        record (an erasure) must also drop it from any already-loaded index
        so a lookup made immediately afterward, in the SAME process, does
        not resolve through a now-stale in-memory entry — "no later load
        needed to heal it". Idempotent: removing a path that was never
        indexed, or removing it twice, is a no-op. Purely in-memory, exactly
        like :meth:`register` — this never touches disk.
        """
        self._ensure_loaded()
        target = Path(path)
        self._keys_of.pop(target, None)
        for mapping in (self._by_uid, self._by_identifier):
            for key in list(mapping):
                if target in mapping[key]:
                    kept = [p for p in mapping[key] if p != target]
                    if kept:
                        mapping[key] = kept
                    else:
                        del mapping[key]

    def reindex(self, path: Path) -> None:
        """Re-index *path* after a write that may also have REMOVED keys (athenaeum#3995).

        :meth:`register` only adds, so a record that stopped listing an address
        would still resolve by it. This drops *path* from every key the record no
        longer carries, then registers it. A key the record still carries keeps its
        position, so first-match-wins is unchanged for it. Costs the record's own
        keys, not a walk of the index.
        """
        self._ensure_loaded()
        target = Path(path)
        current = set(self._record_keys(read_bounce_record(target)))
        for by_uid, key in self._keys_of.get(target, set()) - current:
            mapping = self._by_uid if by_uid else self._by_identifier
            kept = [p for p in mapping.get(key, ()) if p != target]
            if kept:
                mapping[key] = kept
            else:
                mapping.pop(key, None)
            self._keys_of[target].discard((by_uid, key))
        self._index_record(target)


def resolve_contact_record(
    contacts_root: Path,
    identifier: str,
    *,
    index: "ExcludedRecordIndex | None" = None,
) -> Path | None:
    """Find the existing record that already lists *identifier*, or ``None``.

    The join athenaeum#850 exists to create: an incoming address is resolved against
    what the surface ALREADY knows before a new record is minted, so the
    deliverability fact lands on the record other consumers read rather than
    on a slug-keyed sibling nothing points at.

    Returns the FIRST match in :func:`iter_contact_records` order when more
    than one record lists the address. A shared address legitimately maps to
    several persons (see the observation log's ``identifier -> person`` note
    in point 4 of the module docstring), so several matches is not an error —
    but this function deliberately does not guess which is "the" person: it
    takes the deterministic first and logs the ambiguity, leaving a real
    resolution to the observation ledger, which models it properly.

    Args:
        index: An already-built :class:`ExcludedRecordIndex` over
            *contacts_root* to answer from, instead of paying a fresh
            :func:`iter_contact_records` scan (issue athenaeum#883). Optional and
            defaulting to ``None`` so every existing caller keeps today's
            behaviour AND today's cost exactly — a caller with no natural
            batch scope has nothing to amortize an index against, and
            supplying one it built itself for a single lookup would be
            strictly slower. Resolution is identical either way.
    """
    if index is not None:
        return index.by_identifier(identifier)
    matches = [
        path
        for path in iter_contact_records(contacts_root)
        if record_lists_identifier(read_bounce_record(path), identifier)
    ]
    if not matches:
        return None
    if len(matches) > 1:
        log.warning(
            "identifier resolves to %d contact records; annotating the first "
            "(%s). A shared address is legitimate — see the observation log.",
            len(matches),
            matches[0].name,
        )
    return matches[0]


def resolve_contact_records(
    contacts_root: Path,
    identifier: str,
    *,
    index: "ExcludedRecordIndex | None" = None,
) -> list[Path]:
    """EVERY record listing *identifier*, in :func:`iter_contact_records` order.

    The all-matches sibling of :func:`resolve_contact_record` (issue
    athenaeum#884). That function returns the deterministic FIRST match and logs
    the ambiguity — the right posture for :func:`mark_bounced`, where a
    deliverability fact must land somewhere and a shared address is
    legitimate, and the wrong posture for IDENTITY resolution, where quietly
    picking one of several people an address might belong to is precisely the
    guess a caller must refuse to make. This function hands the ambiguity back
    to the caller instead of resolving it.

    An empty/blank identifier, or a missing root, yields ``[]`` — never a
    raise, mirroring its sibling.

    Args:
        index: An already-built :class:`ExcludedRecordIndex` to answer from,
            instead of a fresh scan. When supplied this is
            :meth:`ExcludedRecordIndex.all_by_identifier` — a different read of
            an index the caller already has, not a second scan of the surface.
    """
    if index is not None:
        return index.all_by_identifier(identifier)
    if not normalize_identifier(identifier):
        return []
    return [
        path
        for path in iter_contact_records(contacts_root)
        if record_lists_identifier(read_bounce_record(path), identifier)
    ]


def uid_on_record(record_path: Path) -> str | None:
    """The ``uid`` an excluded record carries, or ``None`` (issue athenaeum#884).

    The `record -> uid` half of the ``identifier -> record -> uid -> wiki
    page`` chain, kept in this module because this module is the only one that
    knows the surface layout (``docs/design/one-way-in-one-way-out.md`` §3) — a
    caller doing its own ``read_bounce_record(...).get("uid")`` would be
    reaching past that seam for one field.

    Coerces with ``str(...).strip()`` exactly as
    :func:`resolve_contact_record_for_uid` compares, so a uid resolved here
    and a uid looked up there always mean the same string. A record with no
    ``uid``, or a blank one, yields ``None``.
    """
    uid = str(read_bounce_record(record_path).get("uid", "")).strip()
    return uid or None


def read_bounce_record(record_path: Path) -> dict[str, Any]:
    """Read an existing contact record's frontmatter, or ``{}`` if absent."""
    if not _present(record_path):
        return {}
    meta, _ = parse_frontmatter(_read_page_text(record_path))
    return meta if isinstance(meta, dict) else {}


def is_bounced(meta: dict[str, Any] | None, as_of: date | None = None) -> bool:
    """True when a contact record's ``valid_until`` has passed — present, non-deliverable.

    The single read-side predicate a consumer (recall, lint) calls to tell a
    bounced-but-still-present identifier apart from one that was never seen
    at all (an absent/missing record, or a record with no ``valid_until`` —
    both read as ``False`` here, mirroring :func:`is_pii_flagged`'s
    "single predicate every consumer calls" shape). Delegates entirely to
    :func:`athenaeum.models.valid_until_expired` — the SAME upper-bound
    predicate already wired into recall/compile for every other claim's
    ``valid_until`` — rather than a second, drifting implementation.
    """
    return valid_until_expired(meta, as_of)


def identifier_validity_entries(meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The per-identifier valid-time closes on *meta*, or ``[]``.

    Tolerant reader: a missing, non-list or malformed
    :data:`IDENTIFIER_VALIDITY_FIELD` yields ``[]`` rather than raising, and
    non-dict list entries are skipped — a hand-edited record must degrade to
    "no mark recorded", never to a crash in a consumer.
    """
    if not isinstance(meta, dict):
        return []
    entries = meta.get(IDENTIFIER_VALIDITY_FIELD)
    if not isinstance(entries, list):
        return []
    return [entry for entry in entries if isinstance(entry, dict)]


def is_bounced_identifier(
    meta: dict[str, Any] | None, identifier: str, as_of: date | None = None
) -> bool:
    """True when *identifier* is closed on *meta* — the ADDRESS-level predicate.

    :func:`is_bounced` asks "is this RECORD closed", which is the right
    question for a slug-keyed record (one record, one address) and the wrong
    one for a person record listing several addresses — there, a bare
    top-level ``valid_until`` would say the PERSON expired. This is the
    predicate a consumer calls when it holds an address (issue athenaeum#850), and it
    reads both shapes:

    - a per-identifier entry in :data:`IDENTIFIER_VALIDITY_FIELD`, matched
      case-insensitively; else
    - the record's own top-level close, but ONLY when the record's
      ``identifier:`` IS the address asked about — so a slug-keyed record can
      never answer for a neighbouring address.

    Absent either, ``False`` (never seen ~ not bounced), mirroring
    :func:`is_bounced`'s open-upper-bound posture.
    """
    wanted = normalize_identifier(identifier)
    if not wanted:
        return False
    for entry in identifier_validity_entries(meta):
        if normalize_identifier(str(entry.get("identifier", ""))) == wanted:
            return valid_until_expired(entry, as_of)
    if (
        isinstance(meta, dict)
        and normalize_identifier(str(meta.get("identifier", ""))) == wanted
    ):
        return is_bounced(meta, as_of)
    return False


@dataclass(frozen=True)
class ContactClassification:
    """How one contact value was obtained, and what it may be used for.

    The per-VALUE unit issue athenaeum#866 introduces: an address obtained
    from a data vendor and an address someone used to write to you are
    different facts with different permissions, and before this they were
    stored identically. ``usage_class`` is the permission-bearing half;
    ``source``/``observed_at`` are the provenance that justifies it (which
    system asserted this, and when).

    A value with no stored entry is reported as
    :data:`USAGE_CLASS_UNCLASSIFIED` with ``source``/``observed_at`` of
    ``None`` — the "we never recorded how this was obtained" case, which is
    distinct from (and never silently promoted to) either real class.
    """

    identifier: str
    usage_class: str
    source: str | dict[str, Any] | None = None
    observed_at: str | None = None

    @property
    def outreach_eligible(self) -> bool:
        """True when this value may be used to INITIATE contact.

        Only :data:`OUTREACH_ELIGIBLE_CLASSES` qualifies. Storage and
        address-book population are NOT gated by this — they are a different,
        broader permission (issue athenaeum#866).
        """
        return self.usage_class in OUTREACH_ELIGIBLE_CLASSES

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape, mirroring :meth:`RedactionMarker.to_dict`."""
        return {
            "identifier": self.identifier,
            "usage_class": self.usage_class,
            "source": self.source,
            "observed_at": self.observed_at,
            "outreach_eligible": self.outreach_eligible,
        }


def _contact_fact_identifier_keys(meta: dict[str, Any] | None) -> frozenset[str]:
    """Normalized identifiers *meta* lists — the set a fact entry may describe.

    Union of every value across :data:`CONTACT_DATA_FIELDS` plus the record's
    own top-level ``identifier:`` when non-empty (issue athenaeum#2196). The
    ``identifier:`` key is included here, on the READ side only, because a
    slug-keyed bounce record carries its address there rather than in a list
    (see :func:`identifiers_on_record`'s docstring) — without it, a bare
    read of such a record would treat its own classification entry as
    describing an address the record "doesn't list" and drop it.

    Deliberately NOT exported, and deliberately not reused by
    :mod:`athenaeum.contact_record_fold`, which computes its own
    merged-record identifier set over :data:`CONTACT_DATA_FIELDS` alone (no
    ``identifier:`` read there — the fold's own module documents why). This
    is the defence-in-depth filter the per-value readers apply
    (:func:`contact_classification_entries`, :func:`classification_for_value`,
    and transitively :func:`read_entity`) — NOT the orphan definition the
    fold and the corrections applier use to decide what to drop or carry.

    Bounce-state readers (:func:`identifier_validity_entries`,
    :func:`is_bounced_identifier`) deliberately do NOT call this: suppressing
    a bounce mark errs toward a false SEND to a dead address, while
    suppressing a classification errs toward ``unclassified`` (not
    outreach-eligible) — the recoverable direction. Only the classification
    readers filter.
    """
    if not isinstance(meta, dict):
        return frozenset()
    keys: set[str] = set()
    for field_name in CONTACT_DATA_FIELDS:
        raw = meta.get(field_name)
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str | int) and str(item).strip():
                key = normalize_identifier(str(item))
                if key:
                    keys.add(key)
    own = normalize_identifier(str(meta.get("identifier", "") or ""))
    if own:
        keys.add(own)
    return frozenset(keys)


def contact_classification_entries(meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The per-value classification entries on *meta*, or ``[]``.

    Tolerant reader, exactly mirroring :func:`identifier_validity_entries`: a
    missing, non-list or malformed :data:`CONTACT_CLASSIFICATION_FIELD` yields
    ``[]`` rather than raising, and non-dict entries are skipped. A
    hand-edited record must degrade to "no classification recorded" — which
    reads as ``unclassified``, and therefore NOT outreach-eligible — never to
    a crash in a consumer.

    **Orphan filter (issue athenaeum#2196, defence in depth).** An entry whose
    ``identifier`` is not among :func:`_contact_fact_identifier_keys` of
    *meta* — i.e. an address *meta* does not itself list, across
    :data:`CONTACT_DATA_FIELDS` or its own ``identifier:`` — is dropped. The
    fold and the corrections applier are the places that actually stop such
    an entry from existing; this is the backstop for one that exists anyway
    (a hand edit, a pre-fix write, an unrelated bug): a record must never
    read back a usage claim for an address it does not list.
    """
    if not isinstance(meta, dict):
        return []
    entries = meta.get(CONTACT_CLASSIFICATION_FIELD)
    if not isinstance(entries, list):
        return []
    listed = _contact_fact_identifier_keys(meta)
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and normalize_identifier(str(entry.get("identifier", "") or "")) in listed
    ]


def classification_for_value(
    meta: dict[str, Any] | None, identifier: str
) -> ContactClassification:
    """The classification recorded for *identifier* on *meta*.

    Always returns a :class:`ContactClassification` — never ``None``. A value
    with no stored entry comes back as :data:`USAGE_CLASS_UNCLASSIFIED` with
    no provenance, which is the AC's "existing contact records without the
    marker are treated as unclassified and reported as such, never silently
    defaulted to usable": the caller receives a positive statement that the
    provenance is unknown, and :attr:`~ContactClassification.outreach_eligible`
    is ``False`` for it.

    Matches case-insensitively via :func:`normalize_identifier`, the same
    comparison :func:`is_bounced_identifier` uses — a classification that
    missed ``Alex@example.org`` because it was stored as ``alex@example.org``
    would silently read as unclassified, losing a permission that was in fact
    recorded.

    Inherits :func:`contact_classification_entries`'s orphan filter (issue
    athenaeum#2196): an entry for an identifier *meta* does not itself list is
    invisible here too, so asking this function for THAT identifier reads
    back ``unclassified`` rather than a stale classification with no address
    to attach to.
    """
    wanted = normalize_identifier(identifier)
    if wanted:
        for entry in contact_classification_entries(meta):
            if normalize_identifier(str(entry.get("identifier", ""))) == wanted:
                usage_class = str(entry.get("usage_class", "") or "").strip()
                return ContactClassification(
                    identifier=identifier,
                    usage_class=usage_class or USAGE_CLASS_UNCLASSIFIED,
                    source=entry.get("source"),
                    observed_at=(
                        str(entry["observed_at"])
                        if entry.get("observed_at") is not None
                        else None
                    ),
                )
    return ContactClassification(
        identifier=identifier, usage_class=USAGE_CLASS_UNCLASSIFIED
    )


def is_outreach_eligible(meta: dict[str, Any] | None, identifier: str) -> bool:
    """True when *identifier* may be used to INITIATE contact (issue athenaeum#866).

    The single predicate a consumer calls, in the shape of
    :func:`is_pii_flagged` / :func:`is_bounced_identifier` — so the outreach
    rule lives in the store and is not reimplemented (and eventually not
    implemented) per consumer. False for a provider-supplied value, false for
    an unclassified one, false for an address the record has never heard of.

    Deliberately does NOT consult bounce state: "may we initiate contact with
    this address" and "is this address still deliverable" are separate
    questions with separate predicates (:func:`is_bounced_identifier`). A
    caller about to send needs BOTH — this one does not silently answer the
    other, which would make a bounced-but-observed address read as sendable.
    """
    return classification_for_value(meta, identifier).outreach_eligible


#: Frontmatter key carrying a do-not-email mark on a contact record (issue
#: athenaeum#851). It exists on live records today and was, until this issue,
#: absent from the API surface **entirely** — so a consumer could only reach it
#: by reading the store's files, which is the pattern the excluded surface
#: exists to remove.
#:
#: Deliberately NOT added to :data:`EXCLUDED_RECORD_BOOKKEEPING_FIELDS`: it is
#: a FACT about the person, not bookkeeping about the record, and a
#: bookkeeping key is invisible to :func:`resolve_excluded_fields`'s rule-3
#: denylist-complement. It is surfaced through :func:`do_not_email_state`
#: rather than as a contact *value* because it has no value to redact — it is
#: a mark, not an address.
DO_NOT_EMAIL_FIELD = "do_not_email"

#: Strings a ``do_not_email:`` value may carry that mean "no mark". Anything
#: else non-empty means the mark IS set: the failure direction of a typo must
#: be a false SKIP (recoverable by a human), never a false SEND (not).
_DO_NOT_EMAIL_FALSEY: frozenset[str] = frozenset(
    {"", "false", "no", "none", "null", "0", "off"}
)


@dataclass(frozen=True)
class DoNotEmailState:
    """Whether a contact record carries a do-not-email mark, and on whose word.

    The first-class exposure of :data:`DO_NOT_EMAIL_FIELD` (issue
    athenaeum#851). Provenance is carried alongside the mark rather than
    reduced out of it because issue athenaeum#77 requires an OPERATOR mark and a
    PLATFORM unsubscribe to stay distinguishable — a bare boolean cannot say
    which of the two it is, and a consumer that must honour one differently
    from the other would have to go back to the files to find out.

    ``marked`` is the fact; ``source`` / ``observed_at`` / ``reason`` are how
    the store knows it. A record with no mark at all returns ``marked=False``
    with no provenance — which is a positive statement ("nothing recorded"),
    NOT an assertion that the person may be emailed. Athenaeum does not answer
    that question; see this module's note on eligibility being the consumer's
    policy.

    ``surface`` (issue athenaeum#960) names WHICH of the two surfaces
    :func:`do_not_email_state` read the mark from — ``"wiki"`` or
    ``"excluded"`` — and is ``None`` exactly when ``marked`` is ``False``. It
    exists because the wiki page frontmatter and the excluded-record meta are
    two independently-authored surfaces (issue athenaeum#851 shipped reading
    only the latter, which is inert on live data — every hand-authored mark
    lives on the former); a caller auditing where a mark came from should not
    have to re-derive it from which argument was non-``None``.
    """

    marked: bool
    source: str | dict[str, Any] | None = None
    observed_at: str | None = None
    reason: str | None = None
    surface: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape, mirroring :meth:`ContactClassification.to_dict`."""
        return {
            "marked": self.marked,
            "source": self.source,
            "observed_at": self.observed_at,
            "reason": self.reason,
            "surface": self.surface,
        }


def _coerce_do_not_email_flag(raw: Any) -> bool:
    """Read the truthiness of a raw ``do_not_email:`` scalar, fail-closed.

    ``True``/``False`` answer for themselves. A string is compared against
    :data:`_DO_NOT_EMAIL_FALSEY` case-insensitively, so a hand-written
    ``do_not_email: "unsubscribed 2026-02-01"`` reads as MARKED (and carries
    its text as the reason) rather than being silently discarded as
    unparseable. ``None`` — which is what a bare ``do_not_email:`` with no
    value parses to — reads as NOT marked: the key was written with nothing
    after it, which asserts nothing.
    """
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw).strip().lower() not in _DO_NOT_EMAIL_FALSEY


def _do_not_email_from_record_meta(meta: dict[str, Any] | None) -> DoNotEmailState:
    """The do-not-email mark recorded on ONE excluded-record *meta*, with provenance.

    ``surface`` is left ``None`` here — it is the caller's job
    (:func:`do_not_email_state`) to stamp it, since this helper does not know
    which of the two surfaces it was asked to parse.

    **Tolerant reader**, mirroring :func:`identifier_validity_entries` and
    :func:`contact_classification_entries`, because live records were written
    by hand and by three different code paths. Four shapes are accepted:

    - absent → ``marked=False``, no provenance;
    - a scalar (``true`` / ``"unsubscribed"`` / …) → :func:`_coerce_do_not_email_flag`
      decides, and a non-boolean scalar is kept as ``reason`` so the operator's
      words are not thrown away;
    - a mapping → ``marked`` comes from whichever of ``value`` / ``marked`` /
      ``set`` / ``do_not_email`` is present (defaulting to ``True``: a mapping
      was written AT ALL, which is an assertion), with ``source`` /
      ``observed_at`` / ``reason`` read alongside;
    - a list → the LAST entry wins, read by the rules above, matching the
      last-writer-wins posture :func:`mark_bounced` already has. An empty list
      is "no mark".

    Nothing here raises. A record whose ``do_not_email:`` is malformed degrades
    to a readable answer, never to a crash inside a consumer's send loop.
    """
    if not isinstance(meta, dict) or DO_NOT_EMAIL_FIELD not in meta:
        return DoNotEmailState(marked=False)
    raw = meta[DO_NOT_EMAIL_FIELD]
    if isinstance(raw, list):
        entries = [item for item in raw if item is not None]
        if not entries:
            return DoNotEmailState(marked=False)
        raw = entries[-1]
    if isinstance(raw, Mapping):
        marked = True
        for key in ("value", "marked", "set", DO_NOT_EMAIL_FIELD):
            if key in raw:
                marked = _coerce_do_not_email_flag(raw[key])
                break
        reason = raw.get("reason")
        observed_at = raw.get("observed_at") or raw.get("date")
        return DoNotEmailState(
            marked=marked,
            source=raw.get("source"),
            observed_at=str(observed_at) if observed_at is not None else None,
            reason=str(reason) if reason is not None else None,
        )
    marked = _coerce_do_not_email_flag(raw)
    # A non-boolean scalar carries the operator's own words; keep them as the
    # reason rather than reducing the mark to a bare bit.
    reason = str(raw).strip() if marked and not isinstance(raw, bool) else None
    return DoNotEmailState(marked=marked, reason=reason or None)


def _do_not_email_from_page(page_frontmatter: dict[str, Any] | None) -> DoNotEmailState:
    """The do-not-email mark recorded on ONE wiki page's frontmatter, with provenance.

    The page's shape is FLAT, not the excluded-record surface's nested
    mapping: a bare ``do_not_email:`` scalar, with provenance (if any) on the
    sibling keys ``do_not_email_reason`` and ``do_not_email_date`` (issue
    athenaeum#960's plan). ``source`` is always reported as ``"operator"`` for
    a page-originated mark — this repo's own live-store evidence is that
    every ``do_not_email:`` mark on this surface is hand-authored by the
    operator (there is no automated writer of this field anywhere in
    ``src/``, on either surface) — which keeps the operator-vs-platform
    distinction issue athenaeum#77 requires true by construction for this
    surface, without inventing an unrequested ``do_not_email_source:`` key.

    Coercion is the SAME fail-closed rule :func:`_coerce_do_not_email_flag`
    applies to the excluded-record surface: a malformed or unparseable scalar
    reads as MARKED, never silently as "no mark".
    """
    if (
        not isinstance(page_frontmatter, dict)
        or DO_NOT_EMAIL_FIELD not in page_frontmatter
    ):
        return DoNotEmailState(marked=False)
    raw = page_frontmatter[DO_NOT_EMAIL_FIELD]
    marked = _coerce_do_not_email_flag(raw)
    if not marked:
        return DoNotEmailState(marked=False)
    reason = page_frontmatter.get("do_not_email_reason")
    if reason is None and not isinstance(raw, bool):
        # A hand-written scalar like `do_not_email: "family request"` carries
        # the operator's own words even with no separate reason key —
        # mirroring the excluded-record scalar shape's behaviour.
        reason = raw
    observed_at = page_frontmatter.get("do_not_email_date")
    return DoNotEmailState(
        marked=True,
        source="operator",
        observed_at=str(observed_at) if observed_at is not None else None,
        reason=str(reason).strip() if reason is not None else None,
    )


def do_not_email_state(
    record_meta: dict[str, Any] | None,
    page_frontmatter: dict[str, Any] | None = None,
) -> DoNotEmailState:
    """The do-not-email mark for one contact, read across BOTH surfaces.

    Always returns a :class:`DoNotEmailState` — never ``None`` — in the shape
    of :func:`classification_for_value`, so a consumer never distinguishes
    "no mark" from "no answer" by testing for ``None``.

    **Converges the two surfaces (issue athenaeum#960).** Issue athenaeum#851
    shipped this reading ONLY *record_meta* — the excluded-record surface —
    which holds zero live ``do_not_email`` marks; every hand-authored mark
    lives on the wiki page's frontmatter instead, so the field was inert on
    live data. *page_frontmatter* is the new, optional second surface.

    **Precedence, not merge** (2026-08-20 AC amendment, operator-ratified):
    the wiki page is checked FIRST. If it carries the mark, its own
    ``source`` / ``observed_at`` / ``reason`` are returned exactly as read
    from the page (``surface="wiki"``). A page holding only the bare mark,
    with none of those, gives way to a *record_meta* that is marked too
    (``surface="excluded"``): the librarian copies a record's mark to the page
    without its details (athenaeum#4229), and a caller who passes the record may
    read them. When the page carries no mark, *record_meta*'s own answers. The
    two are never blended: a caller reading ``.source``/``.reason`` never
    receives a value assembled from both surfaces.

    A contact with no mark on EITHER surface returns ``marked=False`` with
    every provenance field (including ``surface``) ``None`` — "nothing
    recorded" stays a distinguishable, positive answer, not an assertion that
    the person may be emailed. Athenaeum does not answer that question; see
    this module's note on eligibility being the consumer's policy.

    Nothing here raises. A record whose ``do_not_email:`` is malformed on
    either surface degrades to a readable answer, never to a crash inside a
    consumer's send loop.
    """
    page_state = _do_not_email_from_page(page_frontmatter)
    record_state = _do_not_email_from_record_meta(record_meta)
    # athenaeum#4229: the page's bare mark is a copy of the record's, without its details.
    bare = page_state.reason is None and page_state.observed_at is None
    if page_state.marked and not (bare and record_state.marked):
        return replace(page_state, surface="wiki")
    if record_state.marked:
        return replace(record_state, surface="excluded")
    return DoNotEmailState(marked=False)


@dataclass(frozen=True)
class IdentifierValidity:
    """The validity state of ONE contact value, with its valid-time close.

    **This type is the answer to the representation trap** (issue
    athenaeum#851). A hard bounce is recorded as a valid-time CLOSE — a
    ``valid_until`` on the identifier, per :func:`mark_bounced` — and *not* as a
    ``bounced:`` enum field. So ``grep '^bounced:'`` over the excluded contacts
    surface returns 0 even after a fully successful mark, which has already
    misled one verification lane (observed during a verification run).

    Before verifying a mark by hand, read ``docs/design/deprecated-email-tracking.md``
    § "How to verify a mark — and the two greps that lie" — the canonical
    account, covering BOTH failing greps. The one above is only the first; the
    mirror-image error is grepping the WIKI surface for ``bounced:``, where the
    field genuinely exists (a different surface, written outside athenaeum —
    ``docs/design/bounce-surface-convergence.md``) and a ``0`` means the glob missed.
    ``docs/extending/authorized-reader-contract.md`` covers the caller-facing contract.

    A consumer holding one of these never has to know that. It reads
    ``closed`` (is this value closed as of the date I asked about), ``valid_until``
    (when), ``reason`` (why — the SMTP diagnostic for a bounce), and ``source``
    (who says so). Which frontmatter key encodes that is athenaeum's problem,
    and changing it later is a non-event for callers. Making the representation
    irrelevant to callers is most of what this type is for.

    ``recorded`` distinguishes "the store holds a validity entry for this value
    and it is still open" from "the store holds NO entry at all". Both have
    ``closed=False``, and collapsing them would hide the difference between a
    value someone has vouched for and one nobody has ever looked at.

    Athenaeum states none of this as a verdict on whether the value may be
    USED. ``closed`` is a fact about deliverability; eligibility is the
    consumer's policy over these fields.
    """

    identifier: str
    closed: bool
    valid_until: str | None = None
    reason: str | None = None
    source: str | dict[str, Any] | None = None
    observed_at: str | None = None
    recorded: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape, mirroring :meth:`ContactClassification.to_dict`."""
        return {
            "identifier": self.identifier,
            "closed": self.closed,
            "valid_until": self.valid_until,
            "reason": self.reason,
            "source": self.source,
            "observed_at": self.observed_at,
            "recorded": self.recorded,
        }


def _validity_from_entry(
    identifier: str, entry: dict[str, Any], as_of: date | None
) -> IdentifierValidity:
    """Build an :class:`IdentifierValidity` from one stored validity mapping.

    Reads the keys :func:`_merge_identifier_validity` writes — ``valid_until``,
    ``bounce_diagnostic``, ``source``, ``observed_at`` — and falls back to a
    generic ``reason`` key so a hand-written close (an operator closing an
    address for a reason that is not a bounce) is readable too.
    """
    valid_until = entry.get("valid_until")
    reason = entry.get("bounce_diagnostic")
    if reason is None:
        reason = entry.get("reason")
    observed_at = entry.get("observed_at")
    return IdentifierValidity(
        identifier=identifier,
        closed=valid_until_expired(entry, as_of),
        valid_until=str(valid_until) if valid_until is not None else None,
        reason=str(reason) if reason is not None else None,
        source=entry.get("source"),
        observed_at=str(observed_at) if observed_at is not None else None,
        recorded=True,
    )


def validity_for_value(
    meta: dict[str, Any] | None, identifier: str, as_of: date | None = None
) -> IdentifierValidity:
    """The validity state recorded for *identifier* on *meta*, with provenance.

    The structured counterpart to :func:`is_bounced_identifier` — the same two
    shapes, the same case-insensitive matching, the same "absent means no mark
    recorded" posture — returning the *facts* (when, why, on whose word) rather
    than reducing them to a bare boolean:

    - a per-identifier entry in :data:`IDENTIFIER_VALIDITY_FIELD` (a person
      record listing several addresses); else
    - the record's own top-level close, but ONLY when the record's
      ``identifier:`` IS the address asked about — so a slug-keyed record can
      never answer for a neighbouring address.

    Always returns an :class:`IdentifierValidity`, never ``None``. A value with
    no stored entry comes back ``closed=False, recorded=False`` — "nothing
    recorded", which is not the same claim as "verified deliverable" and must
    not be read as one.

    ``closed`` is evaluated through :func:`athenaeum.models.valid_until_expired`
    — the SAME upper-bound predicate :func:`is_bounced` and
    :func:`is_bounced_identifier` use — rather than a second comparison that
    could drift from them.
    """
    wanted = normalize_identifier(identifier)
    if not wanted:
        return IdentifierValidity(identifier=identifier, closed=False)
    for entry in identifier_validity_entries(meta):
        if normalize_identifier(str(entry.get("identifier", ""))) == wanted:
            return _validity_from_entry(identifier, entry, as_of)
    if (
        isinstance(meta, dict)
        and normalize_identifier(str(meta.get("identifier", ""))) == wanted
    ):
        return _validity_from_entry(identifier, meta, as_of)
    return IdentifierValidity(identifier=identifier, closed=False)


def assemble_excluded_validity(
    record_meta: dict[str, Any] | None,
    fields: Mapping[str, list[str]],
    *,
    as_of: date | None = None,
) -> dict[str, list[IdentifierValidity]]:
    """Validity state for every value in *fields*, co-indexed with it.

    The validity sibling of the ``classifications`` map
    :func:`assemble_excluded_read` returns: ``validity[field][i]`` describes
    ``fields[field][i]``, so a caller holding a value always holds its validity
    without a second lookup — the same co-indexing contract, for the same
    reason.

    Kept as a SEPARATE function rather than a fourth element of
    :func:`assemble_excluded_read`'s tuple so that seam's arity — public, and
    already consumed by ``recall``'s render join and by
    :func:`_entity_read_from_indexes` — does not change. Additive here, and
    breaking there.

    Empty in exactly the case ``fields`` is empty: a redacted read exposes no
    values, so it describes none. That is deliberate — a redaction marker
    reports that values EXIST and how many, and attaching validity to values
    the caller was not given would leak the shape of what was withheld.
    """
    if not fields:
        return {}
    return {
        field_name: [validity_for_value(record_meta, value, as_of) for value in values]
        for field_name, values in fields.items()
    }


def _merge_contact_classification(
    existing_meta: dict[str, Any],
    identifier: str,
    *,
    usage_class: str,
    source: str | dict[str, Any],
    observed_at: str,
) -> dict[str, Any]:
    """Upsert one per-value classification into a copy of *existing_meta*.

    Mirrors :func:`_merge_identifier_validity`'s discipline — in-place update
    preserving list position (so a re-assertion compares byte-identical and a
    record's history stays readable in file order), append otherwise.

    **Enforces the no-downgrade rule (issue athenaeum#866).** A ``provider``
    assertion of an address already recorded ``observed`` leaves the entry
    untouched, provenance included: evidence of use outranks purchase, and the
    observed provenance is precisely what justifies the surviving permission,
    so overwriting it with the vendor's would keep the class while destroying
    its basis. An UPGRADE (``provider`` -> ``observed``, or either over
    ``unclassified``) applies and takes the new provenance with it. A
    re-assertion of the SAME class refreshes provenance in place — that is a
    fresher statement of the same fact, not a downgrade.

    This is the store enforcing the rule for every writer, rather than each
    writer enforcing it for itself: the marker is the authority (issue
    athenaeum#866's motivation), so a consumer-side check is defense in depth,
    never the mechanism.
    """
    merged = dict(existing_meta)
    wanted = normalize_identifier(identifier)
    entries = [dict(item) for item in contact_classification_entries(existing_meta)]
    entry = {
        "identifier": identifier,
        "usage_class": usage_class,
        "source": source,
        "observed_at": observed_at,
    }
    for position, item in enumerate(entries):
        if normalize_identifier(str(item.get("identifier", ""))) != wanted:
            continue
        current = str(item.get("usage_class", "") or USAGE_CLASS_UNCLASSIFIED)
        if _classification_outranks(current, usage_class):
            return merged  # no-downgrade: the stronger existing claim stands
        entries[position] = entry
        break
    else:
        entries.append(entry)
    merged[CONTACT_CLASSIFICATION_FIELD] = entries
    merged[PII_FLAG] = True
    return merged


def classify_contact_value(
    contacts_root: Path,
    identifier: str,
    *,
    usage_class: str,
    source: str | dict[str, Any],
    observed_at: str,
    index: "ExcludedRecordIndex | None" = None,
) -> Path | None:
    """Record how *identifier* was obtained, on the record that already lists it.

    The writer half of issue athenaeum#866, shaped like :func:`mark_bounced`:
    resolves the existing record via :func:`resolve_contact_record`, merges the
    classification onto its frontmatter under
    :data:`CONTACT_CLASSIFICATION_FIELD`, and writes atomically. Returns the
    record path, or ``None`` when no record lists the address.

    Unlike :func:`mark_bounced` this never MINTS a record: a classification is
    a statement about a value the store already holds, and minting one here
    would let a provider assertion conjure a contact record for an address the
    store had deliberately never been given. Re-asserting an identical
    classification rewrites identical bytes (idempotent), and a downgrade is
    refused in :func:`_merge_contact_classification` — in both cases the file
    is left byte-identical.

    Args:
        index: An already-built :class:`ExcludedRecordIndex` to resolve
            through instead of a fresh scan (issue athenaeum#883). Optional, and
            unindexed by default: this function has no in-tree caller with a
            natural batch scope to amortize an index against, so it gains the
            parameter for symmetry with :func:`mark_bounced` rather than a new
            default. Unlike ``mark_bounced`` it never MINTS, so it never has
            to :meth:`~ExcludedRecordIndex.register` anything back — a
            classification only ever rewrites a record the index already holds,
            and rewriting cannot change which addresses that record lists.

    Raises:
        ValueError: if *usage_class* is not one of :data:`USAGE_CLASSES`.
            A misspelled class must fail loudly at the WRITE, where the caller
            can see it — silently storing an unrecognized class would read
            back as ``unclassified`` and quietly strip a permission.
    """
    if usage_class not in USAGE_CLASSES:
        raise ValueError(
            f"unknown usage_class {usage_class!r}; expected one of {list(USAGE_CLASSES)}"
        )
    record_path = resolve_contact_record(contacts_root, identifier, index=index)
    if record_path is None:
        return None
    existing_text = _read_page_text(record_path)
    existing_meta, existing_body = parse_frontmatter(existing_text)
    merged = _merge_contact_classification(
        existing_meta if isinstance(existing_meta, dict) else {},
        identifier,
        usage_class=usage_class,
        source=source,
        observed_at=observed_at,
    )
    new_text = render_frontmatter(merged) + "\n" + existing_body
    if new_text != existing_text:
        _write_page_text(record_path, new_text)
    return record_path


#: An address this writer may claim for *uid*: either no record lists it yet
#: (mint), or the only record listing it already carries *uid* (classify).
OBSERVED_CONTACT_MINTED = "minted"
OBSERVED_CONTACT_CLASSIFIED = "classified"

#: The address is already on the surface and is NOT this uid's to claim.
#: ``other-entity`` — some record listing it carries a DIFFERENT ``uid``.
#: ``record-without-uid`` — a record lists it but names no entity at all, so
#: nothing on the surface says whose it is. Both decline the write; see
#: :func:`record_observed_contact_value` for why the second declines too.
OBSERVED_CONTACT_OTHER_ENTITY = "other-entity"
OBSERVED_CONTACT_RECORD_WITHOUT_UID = "record-without-uid"

#: Nothing to do: a blank address or a blank uid. Never an error — the
#: caller is a compile-time observer, and an absent field is the common case.
OBSERVED_CONTACT_SKIPPED = "skipped"


@dataclass(frozen=True)
class ObservedContactWrite:
    """Outcome of :func:`record_observed_contact_value`.

    ``outcome`` is one of the ``OBSERVED_CONTACT_*`` tokens above. ``path`` is
    the record written, set only for ``minted``/``classified``. ``uids`` carries
    the DISTINCT uids already found on the surface for the address, and is
    populated only for ``other-entity`` — it is what lets the caller name the
    competing entity in an escalation instead of reporting a bare conflict.
    """

    outcome: str
    path: Path | None = None
    uids: tuple[str, ...] = ()


def record_observed_contact_value(
    contacts_root: "storage.Destination | Path",
    identifier: str,
    *,
    uid: str,
    name: str | None = None,
    source: str | dict[str, Any],
    observed_at: str,
    index: "ExcludedRecordIndex | None" = None,
) -> ObservedContactWrite:
    """Record *identifier* as ``observed`` for *uid*, minting if needed (athenaeum#1948).

    The write primitive the prose-compile create path needs, and the gap
    between the two writers that already exist:
    :func:`classify_contact_value` classifies an address the surface ALREADY
    holds and deliberately never mints, while :func:`mark_bounced` mints but
    writes a deliverability close rather than a usage classification. A person
    page created from a raw file naming its correspondent's address needs both
    halves at once — a record carrying the address and the ``uid`` linkage, so
    the ``address -> record -> uid -> page`` chain
    (:func:`resolve_contact_records` / :func:`uid_on_record`) resolves on the
    NEXT submission, plus the :data:`USAGE_CLASS_OBSERVED` classification that
    records how the address was obtained.

    **Ownership is checked before anything is written, and a contested
    address is never claimed.** The uid-dedupe walk below is the same one
    ``corrections._resolve_email_handle`` and
    ``identity_resolution._walk_email_handle`` perform — deduped by UID, not
    by record, because several records carrying the SAME uid are one person
    described twice rather than an ambiguous address. Two cases decline:

    - some record carries a DIFFERENT uid
      (:data:`OBSERVED_CONTACT_OTHER_ENTITY`) — the address demonstrably
      belongs to another entity;
    - a record lists the address but carries no uid at all
      (:data:`OBSERVED_CONTACT_RECORD_WITHOUT_UID`). This declines too, and
      the reason is worth stating: the address IS on the surface, so minting a
      second record for it would duplicate the listing, while stamping this
      uid onto the existing record would ADOPT an address no record says is
      this person's. Declining leaves that case resolving exactly as it does
      today (``email-handle-record-without-uid`` raises a tier) rather than
      guessing an owner at compile time.

    Never writes to a wiki page, a page body, or any frontmatter outside the
    excluded surface — the address only ever lands on the contact record, via
    this module, per ``docs/design/one-way-in-one-way-out.md`` §3.

    Idempotent. A re-observation of an address already recorded ``observed``
    for the same uid merges to byte-identical frontmatter through
    :func:`_merge_contact_classification` and rewrites nothing.

    Args:
        uid: The entity the address is being recorded FOR — the created page's
            own uid. Blank yields :data:`OBSERVED_CONTACT_SKIPPED`: with no uid
            there is no linkage to write, which is the whole point of the write.
        name: The entity's display name, when known, for the minted record's
            ``name``/``contact_of`` fields, mirroring the athenaeum#427/#437
            migrator's own record shape. Optional — a
            minted record without it still carries the load-bearing
            ``uid``/``emails`` linkage.
        source: Per-claim provenance for the classification, pointing at the
            raw file the address was observed in.
        observed_at: When the address was observed.
        index: An already-built :class:`ExcludedRecordIndex` to resolve
            through, and to KEEP CURRENT — same contract as
            :func:`mark_bounced`'s: a minted record is
            :meth:`~ExcludedRecordIndex.register`-ed back before returning, so
            a second create in the same run resolves to the record the first
            one just minted instead of minting a duplicate.

    Issue athenaeum#2210: the attribution seam runs in the CALLER, before this
    function is invoked at all — see
    :func:`athenaeum.tier0_marks.record_correspondent_contact`. A D1-narrow
    verdict there skips calling this function entirely (so "no mint, no
    classify" holds trivially), which keeps this module's own import graph
    unchanged: ``pii`` must not import the L3 sibling ``pii_attribution`` in
    any form, not even function-local, because ``pii_attribution`` already
    imports ``pii`` at module scope and a reverse edge — even deferred —
    would close a 2-node import cycle (``tests/test_import_graph_acyclic.py``
    counts function-local imports as graph edges too).
    """
    contacts_root = _placement_root(contacts_root)
    return record_contact_value(
        contacts_root,
        identifier,
        uid=uid,
        name=name,
        usage_class=USAGE_CLASS_OBSERVED,
        field="emails",
        source=source,
        observed_at=observed_at,
        index=index,
    )


#: The frontmatter fields :func:`record_contact_value` may file a value into:
#: the three fields an address a person is KNOWN BY can live in
#: (:data:`CONTACT_IDENTIFIER_FIELDS`) plus ``phones``. Deliberately NOT
#: :data:`CONTACT_DATA_FIELDS` — that is the READ-side union, ordered for
#: :func:`read_entity`; this is the write-side allowlist. A field outside it
#: raises at the write, the same posture :func:`classify_contact_value` takes
#: for an unknown ``usage_class``: a misspelled field would otherwise park the
#: value in frontmatter no resolver on this surface ever looks at, which reads
#: back as "the store never got it".
RECORDABLE_CONTACT_FIELDS: tuple[str, ...] = tuple(
    dict.fromkeys((*CONTACT_IDENTIFIER_FIELDS, *BUILTIN_CONTACT_FIELDS))
)


def _minted_contact_record_body(identifier: str, *, usage_class: str, field: str) -> str:
    """Default body for a contact record :func:`record_contact_value` mints.

    The ``observed``/``emails`` wording is the issue athenaeum#1948 text
    :func:`record_observed_contact_value` has always written, kept VERBATIM so
    that function's delegation to the generalised primitive is byte-identical
    on a fresh mint. Any other (usage class, field) pair is a newer writer and
    says so, rather than claiming a provenance it does not have.
    """
    if usage_class == USAGE_CLASS_OBSERVED and field == "emails":
        return (
            f"Contact record for {identifier!r}, recorded when the entity page was "
            "created from raw intake naming it (issue athenaeum#1948). This record "
            "is outside the corpus: not embedded, recalled, or merge-eligible.\n"
        )
    return (
        f"Contact record for {identifier!r}, minted by a {usage_class} write to "
        f"{field!r} (issue athenaeum#2212). This record is outside the corpus: "
        "not embedded, recalled, or merge-eligible.\n"
    )


def _ensure_field_lists_identifier(
    record_path: Path, identifier: str, *, field: str
) -> None:
    """Append *identifier* to *field* on *record_path* if it is not listed there.

    The second half of :func:`record_contact_value`'s classify branch. That
    branch short-circuits because the value is already listed for this uid
    SOMEWHERE — which settles "do not mint a second record", but not "the
    requested field holds the value". Without this step a placement into
    ``alt_emails`` of a value ``emails`` already lists reports
    ``field=alt_emails`` and a ``filed`` outcome while nothing lands in
    ``alt_emails``, and :func:`_stamp_placement_provenance` then writes a
    ``field_sources["alt_emails"]`` entry for a field the record does not
    carry. Design §7.1's ``alias`` row says the value is "filed on the target
    in ``alt_emails``", and the ``identifier_relation`` fact plus that listing
    are the whole content of an alias verdict, so a success that writes
    neither is a false success with dangling provenance.

    Pure addition: nothing is ever removed from another field.
    :data:`CONTACT_IDENTIFIER_FIELDS`' own docstring holds that ``emails`` /
    ``former_emails`` / ``alt_emails`` "hold the same kind of value — an
    address this person is known by", and the athenaeum#479/#502 migrator
    folds the latter two INTO ``emails``, so a value listed under two of them
    is a union this surface already produces, not a contradiction.

    Writes only when the rendered bytes change, so a repeat call is a no-op
    (and leaves ``st_mtime_ns`` alone).
    """
    text = _read_page_text(record_path)
    meta, body = parse_frontmatter(text)
    merged: dict[str, Any] = dict(meta) if isinstance(meta, dict) else {}
    raw = merged.get(field)
    values = [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []
    wanted = normalize_identifier(identifier)
    if any(normalize_identifier(item) == wanted for item in values):
        return
    merged[field] = [*values, identifier]
    new_text = render_frontmatter(merged) + "\n" + body
    if new_text != text:
        _write_page_text(record_path, new_text)


def record_contact_value(
    contacts_root: "storage.Destination | Path",
    identifier: str,
    *,
    uid: str,
    name: str | None = None,
    usage_class: str,
    field: str = "emails",
    source: str | dict[str, Any],
    observed_at: str,
    index: "ExcludedRecordIndex | None" = None,
) -> ObservedContactWrite:
    """Record *identifier* for *uid* under *usage_class* in *field*, minting if needed.

    :func:`record_observed_contact_value`'s mint-and-classify logic generalised
    to take a usage class and a target field (design §7.2: "the mint and
    classify logic of ``record_observed_contact_value``, generalised to take a
    usage class and a target field"). It is the write primitive
    :func:`place_contact_value` files an attribution verdict through, and
    ``record_observed_contact_value`` is now a thin delegation to it with
    ``usage_class=USAGE_CLASS_OBSERVED, field="emails"``.

    **Every ownership guard is unchanged, and a contested value is still never
    claimed.** The uid-dedupe walk below is the same one
    ``corrections._resolve_email_handle`` and
    ``identity_resolution._walk_email_handle`` perform — deduped by UID, not
    by record, because several records carrying the SAME uid are one person
    described twice rather than an ambiguous value. Two cases decline:
    :data:`OBSERVED_CONTACT_OTHER_ENTITY` (some record listing the value
    carries a DIFFERENT uid) and
    :data:`OBSERVED_CONTACT_RECORD_WITHOUT_UID` (a record lists it but names
    no entity at all). See :func:`record_observed_contact_value` for why the
    second declines too. This holds for every *field*: an ``alt_emails``
    placement of a value another uid already holds returns
    ``other-entity`` without writing, exactly as an ``emails`` one does.

    Idempotent for every *field*: a repeat call merges to byte-identical
    frontmatter through :func:`_merge_contact_classification` (or compares
    equal before the mint write) and rewrites nothing.

    Args:
        usage_class: One of :data:`USAGE_CLASSES`. Enforced by the store, not
            by the caller — and the no-downgrade ladder in
            :func:`_merge_contact_classification` still applies, so an
            ``unclassified`` placement of a value already recorded
            ``observed`` leaves the stronger entry (and its provenance)
            standing.
        field: One of :data:`RECORDABLE_CONTACT_FIELDS`. ``emails`` (the
            default) keeps :func:`record_observed_contact_value`'s placement
            convention exactly: a value no record lists is minted at
            :func:`default_bounce_record_path`, the surface's per-IDENTIFIER
            path, which is where :func:`resolve_contact_record` will look for
            it later. For any other field the mint target is instead **the
            uid's OWN record** (:func:`resolve_contact_record_for_uid`,
            falling back to :func:`default_uid_record_path`), because an
            ``alt_emails``/``phones`` value is an alias of a person the store
            already knows — filing it at a fresh per-identifier path would
            scatter one person's aliases across records rather than listing
            them beside the address they are aliases of. Whichever branch
            runs, **the returned record lists the value in *field*** when the
            outcome is ``minted`` or ``classified``: the classify branch adds
            the listing if only another identifier field carried it (see
            :func:`_ensure_field_lists_identifier`), so a caller can trust the
            field it asked for.
        source: Per-claim provenance for the classification entry.
        observed_at: When the value was observed.
        index: An already-built :class:`ExcludedRecordIndex` to resolve
            through, and to KEEP CURRENT — same contract as
            :func:`mark_bounced`'s: a minted record is
            :meth:`~ExcludedRecordIndex.register`-ed back before returning.

    Raises:
        ValueError: if *usage_class* is not in :data:`USAGE_CLASSES`, or
            *field* is not in :data:`RECORDABLE_CONTACT_FIELDS`. Both fail
            loudly AT THE WRITE for the reason
            :func:`classify_contact_value` gives: a misspelled class reads
            back as ``unclassified`` and quietly strips a permission, and a
            misspelled field reads back as nothing at all.

    Issue athenaeum#2212: like :func:`record_observed_contact_value`, this
    function runs the attribution seam in its CALLER, never itself — ``pii``
    must not import the L3 sibling ``pii_attribution`` in any form. See
    :func:`place_contact_value`, which takes the re-check as an injected
    callable for exactly that reason.
    """
    contacts_root = _placement_root(contacts_root)
    if usage_class not in USAGE_CLASSES:
        raise ValueError(
            f"unknown usage_class {usage_class!r}; expected one of {list(USAGE_CLASSES)}"
        )
    if field not in RECORDABLE_CONTACT_FIELDS:
        raise ValueError(
            f"unknown contact field {field!r}; "
            f"expected one of {list(RECORDABLE_CONTACT_FIELDS)}"
        )
    if not normalize_identifier(identifier) or not str(uid).strip():
        return ObservedContactWrite(outcome=OBSERVED_CONTACT_SKIPPED)

    wanted_uid = str(uid).strip()
    records = resolve_contact_records(contacts_root, identifier, index=index)

    if records:
        found_uids: list[str] = []
        for record in records:
            found = uid_on_record(record)
            if found is not None and found not in found_uids:
                found_uids.append(found)
        if not found_uids:
            return ObservedContactWrite(
                outcome=OBSERVED_CONTACT_RECORD_WITHOUT_UID,
                uids=(),
            )
        if any(found != wanted_uid for found in found_uids):
            return ObservedContactWrite(
                outcome=OBSERVED_CONTACT_OTHER_ENTITY,
                uids=tuple(found_uids),
            )
        # Every matching record is already this uid's. Classify onto the
        # existing record rather than minting a second one — the value IS
        # already listed for this person, so there is no second record to
        # make. That settles the RECORD, not the FIELD: if *field* does not
        # list the value yet, add the listing there too, or this write would
        # report a field it did not touch (see
        # :func:`_ensure_field_lists_identifier`).
        classified = classify_contact_value(
            contacts_root,
            identifier,
            usage_class=usage_class,
            source=source,
            observed_at=observed_at,
            index=index,
        )
        if classified is not None:
            _ensure_field_lists_identifier(classified, identifier, field=field)
        return ObservedContactWrite(
            outcome=OBSERVED_CONTACT_CLASSIFIED, path=classified
        )

    # No record lists the value: mint one, or append to the uid's own record.
    # `default_bounce_record_path` is the surface's per-identifier placement
    # convention (its docstring is scoped to the surface, not to bounces) and
    # is exactly where `resolve_contact_record` will look for it later, so
    # reusing it is what keeps the mint and the subsequent resolution
    # agreeing. See the `field` arg above for why a non-`emails` field targets
    # the uid's own record instead.
    if field == "emails":
        target = default_bounce_record_path(contacts_root, identifier)
    else:
        target = resolve_contact_record_for_uid(
            contacts_root, wanted_uid
        ) or default_uid_record_path(contacts_root, wanted_uid)
    existing_meta = read_bounce_record(target)
    existing_body = ""
    if _present(target):
        _, existing_body = parse_frontmatter(_read_page_text(target))

    minted = dict(existing_meta)
    minted["uid"] = wanted_uid
    display = str(name).strip() if name is not None else ""
    if display:
        minted.setdefault("name", f"{display} — contact record")
        minted.setdefault("contact_of", display)
    minted[PII_FLAG] = True
    values = [item for item in (minted.get(field) or []) if isinstance(item, str)]
    if not any(normalize_identifier(item) == normalize_identifier(identifier) for item in values):
        values = [*values, identifier]
    minted[field] = values
    merged = _merge_contact_classification(
        minted,
        identifier,
        usage_class=usage_class,
        source=source,
        observed_at=observed_at,
    )

    body = existing_body or _minted_contact_record_body(
        identifier, usage_class=usage_class, field=field
    )
    new_text = render_frontmatter(merged) + "\n" + body
    if _present(target) and _read_page_text(target) == new_text:
        return ObservedContactWrite(outcome=OBSERVED_CONTACT_MINTED, path=target)
    _write_page_text(target, new_text)
    if index is not None:
        # Register AFTER the write so the re-read sees the minted
        # frontmatter — mirrors `mark_bounced`'s own ordering and reason.
        index.register(target)
    return ObservedContactWrite(outcome=OBSERVED_CONTACT_MINTED, path=target)


# ---------------------------------------------------------------------------
# Attribution placement (issue athenaeum#2212, design §7)
# ---------------------------------------------------------------------------

#: Outcome tokens for :func:`place_contact_value`, one per row of design
#: §7.1's table plus the four control outcomes the table implies.
#:
#: ``filed`` — an ``own`` / ``other-known`` / ``alias`` verdict wrote a record.
PLACEMENT_FILED = "filed"
#: ``parked`` — ``other-unknown``: nothing filed, the verdict is recorded
#: instead. Design §7.1 calls this "the only outcome that leaves a value
#: parked after a confident answer, because there is nowhere correct to put it
#: yet".
PLACEMENT_PARKED = "parked"
#: ``merge-proposed`` — ``same-entity``: no contact write at all; a merge
#: proposal went to the injected proposer.
PLACEMENT_MERGE_PROPOSED = "merge-proposed"
#: ``logged`` — ``non-personal``: recorded in the attribution log, not filed.
PLACEMENT_LOGGED = "logged"
#: ``queued`` — the design §7.2 re-check did not say ``pass``: either it
#: returned ``suspect``, or it returned a disposition outside the vocabulary
#: (:data:`_DISPOSITION_PASS`), which fails CLOSED the same way. Nothing is
#: written and the CALLER raises the human-queue item (design §8.1); this
#: function never loops back to a model, and has no model access to loop with.
PLACEMENT_QUEUED = "queued"
#: ``proposed`` — observe mode (``apply=False``): nothing written, nothing
#: called, and the placement the apply path WOULD have made is reported so the
#: caller can log it. This is what makes issue athenaeum#2212 the shadow-mode
#: issue and athenaeum#2220 the enforcement one.
PLACEMENT_PROPOSED = "proposed"
#: ``declined`` — a write primitive declined (``other-entity`` /
#: ``record-without-uid`` / ``skipped``). Never a silent success: the
#: :class:`ObservedContactWrite` token is carried on ``write_outcome``.
PLACEMENT_DECLINED = "declined"
#: ``skipped`` — nothing to do: a blank value, a verdict whose required uid
#: was not supplied, a ``same-entity`` verdict with no proposer injected, or
#: an unrecognised verdict.
PLACEMENT_SKIPPED = "skipped"

#: The verdict vocabulary :func:`place_contact_value` dispatches on — the
#: ``pii_attribution.JUDGEMENT_*`` tokens as plain strings. Restated rather
#: than imported, for the same layering reason as
#: :data:`IDENTIFIER_RELATIONS`; a test pins the two tuples equal.
_VERDICT_OWN = "own"
_VERDICT_OTHER_KNOWN = "other-known"
_VERDICT_OTHER_UNKNOWN = "other-unknown"
_VERDICT_ALIAS = "alias"
_VERDICT_SAME_ENTITY = "same-entity"
_VERDICT_NON_PERSONAL = "non-personal"
_VERDICT_UNCLEAR = "unclear"

PLACEMENT_VERDICTS: tuple[str, ...] = (
    _VERDICT_OWN,
    _VERDICT_OTHER_KNOWN,
    _VERDICT_OTHER_UNKNOWN,
    _VERDICT_ALIAS,
    _VERDICT_SAME_ENTITY,
    _VERDICT_NON_PERSONAL,
    _VERDICT_UNCLEAR,
)

#: The ``pii_attribution.DISPOSITION_*`` tokens the re-check result is tested
#: against, as plain strings — read off the injected callable's result
#: STRUCTURALLY (``getattr``), so this module needs no import of the verdict
#: type. Same layering reason as :data:`IDENTIFIER_RELATIONS`; a test pins
#: all three equal to their ``pii_attribution`` originals.
#:
#: :data:`_DISPOSITION_PASS` is the ONLY value that lets a write proceed.
#: Design §6.3 makes the attribution seam fail CLOSED, so an absent token or
#: one outside this vocabulary refuses the write and goes to the human queue
#: rather than falling through to it: a re-check whose answer cannot be read
#: has not said the placement is safe.
_DISPOSITION_PASS = "pass"
_DISPOSITION_SUSPECT = "suspect"
_DISPOSITION_NON_PERSONAL = "non-personal"

#: **Every** placement files :data:`USAGE_CLASS_UNCLASSIFIED`, and there is no
#: parameter to override it. Design §3: "A model never grants outreach
#: eligibility. A value placed by reasoning is filed ``unclassified``. Only
#: header-verified correspondence earns ``observed``, and that happens in the
#: existing correspondent path, not here." Every branch of
#: :func:`place_contact_value` reads THIS constant rather than naming a class
#: of its own, which makes the invariant structural: the identifier
#: ``USAGE_CLASS_OBSERVED`` appears nowhere in that function's source, and a
#: test asserts exactly that by inspection so a future edit reintroducing it
#: fails loudly instead of quietly granting outreach eligibility.
_PLACEMENT_USAGE_CLASS = USAGE_CLASS_UNCLASSIFIED


@dataclass(frozen=True)
class ContactPlacement:
    """What :func:`place_contact_value` did (or would have done) for one value.

    ``outcome`` is one of the ``PLACEMENT_*`` tokens. ``verdict`` echoes the
    judgement acted on. ``path`` / ``placed_uid`` / ``field`` / ``usage_class``
    describe the placement — populated on ``filed``, and on ``proposed`` /
    ``queued`` they describe the placement the apply path WOULD have made.
    ``write_outcome`` carries the :class:`ObservedContactWrite` token whenever
    a write primitive ran, so ``declined`` always names its reason.
    ``recheck_disposition`` / ``recheck_checks`` carry the design §7.2
    re-check's answer and the ids of the checks it fired.
    """

    outcome: str
    verdict: str
    path: Path | None = None
    placed_uid: str | None = None
    field: str | None = None
    usage_class: str | None = None
    write_outcome: str | None = None
    recheck_disposition: str | None = None
    recheck_checks: tuple[str, ...] = ()
    detail: str = ""


def _merge_field_source_entry(
    meta: dict[str, Any],
    field: str,
    value: str,
    source: dict[str, Any],
) -> dict[str, Any]:
    """Upsert one ``field_sources[field]`` entry for *value* into a copy of *meta*.

    The corrections applier's per-value provenance shape,
    ``{"value": ..., "source": ...}`` — design §7.2: "The provenance shape is
    still the corrections applier's list shape, so readers see one format."
    That is the shape ``corrections._list_field_sources`` reads and
    ``contact_record_fold._merge_meta`` writes, so a placed value's provenance
    is indistinguishable in shape from a corrected or folded one.

    In-place update preserving list position, mirroring
    :func:`_merge_contact_classification`'s discipline: a re-placement of the
    same value with the same provenance compares byte-identical, and a CHANGED
    provenance replaces that value's entry rather than appending a second
    entry for the same address.
    """
    merged = dict(meta)
    raw = merged.get("field_sources")
    field_sources = dict(raw) if isinstance(raw, dict) else {}
    entries = [dict(item) for item in (field_sources.get(field) or []) if isinstance(item, dict)]
    wanted = normalize_identifier(value)
    entry: dict[str, Any] = {"value": value, "source": source}
    for position, item in enumerate(entries):
        if normalize_identifier(str(item.get("value", ""))) == wanted:
            entries[position] = entry
            break
    else:
        entries.append(entry)
    field_sources[field] = entries
    merged["field_sources"] = field_sources
    return merged


def _merge_identifier_relation(
    meta: dict[str, Any],
    identifier: str,
    *,
    relation: str,
    source: str | dict[str, Any] | None,
    decided_by: str,
) -> dict[str, Any]:
    """Upsert one :data:`IDENTIFIER_RELATION_FIELD` entry into a copy of *meta*.

    Shaped exactly like :func:`_merge_contact_classification` and
    :func:`_merge_identifier_validity`: one entry per identifier, updated in
    place so a re-assertion of the same relation rewrites identical bytes, and
    a CHANGED relation replaces that identifier's entry rather than appending
    a second one for the same address.

    Raises:
        ValueError: if *relation* is not one of :data:`IDENTIFIER_RELATIONS`.
            Loud at the write, for the reason :func:`classify_contact_value`
            is loud about an unknown usage class: an out-of-vocabulary
            relation reads back as no relation at all, silently losing the
            only stored record of WHY this address is on this person.
    """
    if relation not in IDENTIFIER_RELATIONS:
        raise ValueError(
            f"unknown identifier relation {relation!r}; "
            f"expected one of {list(IDENTIFIER_RELATIONS)}"
        )
    merged = dict(meta)
    raw = merged.get(IDENTIFIER_RELATION_FIELD)
    entries = (
        [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    )
    wanted = normalize_identifier(identifier)
    entry: dict[str, Any] = {
        "identifier": wanted,
        "relation": relation,
        "source": source,
        "decided_by": decided_by,
    }
    for position, item in enumerate(entries):
        if normalize_identifier(str(item.get("identifier", ""))) == wanted:
            entries[position] = entry
            break
    else:
        entries.append(entry)
    merged[IDENTIFIER_RELATION_FIELD] = entries
    merged[PII_FLAG] = True
    return merged


def _attribution_provenance(
    *,
    verdict: str,
    original_source: str | dict[str, Any] | None,
    original_target: str,
    writer: str,
    model: str | None,
    prompt_sha256: str | None,
    calibrated_p: float | None,
    decided_by: str,
) -> dict[str, Any]:
    """The design §7.2 provenance mapping stamped on a placed value.

    ``model`` / ``prompt_sha256`` / ``calibrated_p`` are OMITTED when ``None``
    rather than written as nulls, because design §8.1 requires a human answer
    to be filed "with ``decided_by: human`` in the provenance and no
    calibrated probability" — a ``calibrated_p: null`` would read as a
    measured-and-zero confidence rather than as an unmeasured one.
    ``original_source`` is likewise omitted when the caller has none.
    ``type`` / ``original_target`` / ``writer`` / ``verdict`` / ``decided_by``
    are always present: they are what makes the entry attributable at all.
    """
    source: dict[str, Any] = {"type": "attribution"}
    if original_source is not None:
        source["original_source"] = original_source
    source["original_target"] = original_target
    source["writer"] = writer
    source["verdict"] = verdict
    if model is not None:
        source["model"] = model
    if prompt_sha256 is not None:
        source["prompt_sha256"] = prompt_sha256
    if calibrated_p is not None:
        source["calibrated_p"] = calibrated_p
    source["decided_by"] = decided_by
    return source


def _stamp_placement_provenance(
    record_path: Path,
    value: str,
    *,
    field: str,
    source: dict[str, Any],
    relation: str | None,
    original_source: str | dict[str, Any] | None,
    decided_by: str,
) -> None:
    """Merge a placed value's ``field_sources`` (and alias relation) onto its record.

    Runs after the record primitive has placed the value, as a second
    read-modify-write on the same file, so the two merges share
    :func:`_merge_field_source_entry` across the email and alias paths. Writes
    only when the rendered bytes change, which is what keeps a repeat
    placement byte-identical.
    """
    text = _read_page_text(record_path)
    meta, body = parse_frontmatter(text)
    merged = _merge_field_source_entry(
        meta if isinstance(meta, dict) else {}, field, value, source
    )
    if relation is not None:
        merged = _merge_identifier_relation(
            merged,
            value,
            relation=relation,
            source=original_source,
            decided_by=decided_by,
        )
    new_text = render_frontmatter(merged) + "\n" + body
    if new_text != text:
        _write_page_text(record_path, new_text)


def _is_phone_value(value: str) -> bool:
    """True when *value* is a phone number rather than an email address.

    This module's standing convention, not a new predicate: an identifier with
    no ``@`` is a phone number. :func:`mask_contact_address`,
    :func:`is_service_address` and ``pii_attribution._local_and_domain`` ("a
    value with no ``@`` (e.g. a phone number)") all discriminate exactly this
    way, and :func:`find_inline_phones` is a text SCANNER for a corpus body —
    the wrong tool for typing one already-extracted frontmatter value, since
    it would reject legitimately stored numbers it treats as corpus false
    positives (bare digit runs, ISO-date-shaped numbers).
    """
    return "@" not in normalize_identifier(value)


def place_contact_value(
    contacts_root: "storage.Destination | Path",
    value: str,
    *,
    verdict: str,
    target_uid: str,
    target_name: str | None = None,
    owner_uid: str | None = None,
    owner_name: str | None = None,
    alias_relation: str | None = None,
    original_source: str | dict[str, Any] | None = None,
    writer: str = "re-attribution",
    model: str | None = None,
    prompt_sha256: str | None = None,
    calibrated_p: float | None = None,
    decided_by: str = "model",
    observed_at: str,
    apply: bool = False,
    recheck: "Callable[..., Any] | None" = None,
    propose_merge: "Callable[..., Any] | None" = None,
    index: "ExcludedRecordIndex | None" = None,
) -> ContactPlacement:
    """The placement executor design §7.1's outcome table calls for.

    Acts on one attribution *verdict* for one *value*. Filed values are ALWAYS
    :data:`USAGE_CLASS_UNCLASSIFIED` — see :data:`_PLACEMENT_USAGE_CLASS` for
    why that is structural rather than a default.

    Per verdict (design §7.1):

    - ``own`` — filed on *target_uid*, in ``emails`` (``phones`` for a phone
      number), with design §7.2 ``field_sources`` provenance.
    - ``other-known`` — re-attributed: filed on *owner_uid*'s record, with the
      provenance naming the original source and target. **Nothing is filed on
      the original target.**
    - ``other-unknown`` — nothing filed; :data:`PLACEMENT_PARKED`. Recording
      the verdict on the suspect file is the caller's job
      (``pii_attribution.park_suspect``); this returns the outcome so it can.
    - ``alias`` — filed on *target_uid* in ``alt_emails`` (``phones`` for a
      phone), plus a per-identifier :data:`IDENTIFIER_RELATION_FIELD` entry
      carrying *alias_relation*.
    - ``same-entity`` — **no contact write at all.** One person under two
      names is a dedupe question, so a merge proposal goes to the injected
      *propose_merge*.
    - ``non-personal`` — nothing filed; :data:`PLACEMENT_LOGGED`.
    - ``unclear``, or any unrecognised verdict — nothing filed;
      :data:`PLACEMENT_SKIPPED`.

    **Why the re-check and the merge proposal are injected callables, and why
    the human-queue raise is RETURNED rather than performed.** ``pii`` is L3;
    ``pii_attribution`` is an L3 sibling that imports it at module scope, and
    ``pending_merges`` / ``tiers`` are L4. An import of any of the three — at
    module scope, function-local, or deferred — would close an import cycle or
    invert the layer direction (``tests/test_import_graph_acyclic.py`` counts
    function-local imports as graph edges; ``tests/test_layer_boundary.py``
    enforces the direction). So the caller injects the seam, and this function
    never raises a tier. The same constraint is what gives the design §7.2
    no-loop guarantee its teeth: a function with no model access **cannot**
    loop back to a model, whatever the re-check says.

    Args:
        verdict: A ``pii_attribution.JUDGEMENT_*`` token as a plain string
            (:data:`PLACEMENT_VERDICTS`).
        apply: ``False`` (the default) is OBSERVE mode: no re-check, no write,
            no injected call, and a :data:`PLACEMENT_PROPOSED` result carrying
            the ``placed_uid``/``field``/``usage_class`` the apply path would
            have used, so a caller can log the proposed placement.
        recheck: The design §7.2 re-check, called BEFORE any write on a
            verdict that writes. The caller injects a partial of
            ``pii_attribution.check_contact_attribution`` already bound to its
            ``context``; it is called as ``recheck(value,
            target_uid=<the uid about to be written to>, target_name=...,
            target_type=..., source_ref=original_source, writer=writer)`` and
            its ``.disposition`` / ``.checks`` are read structurally.
            **Only ``pass`` writes.** A ``suspect`` disposition writes nothing
            and returns :data:`PLACEMENT_QUEUED`; a ``non-personal`` one
            writes nothing and returns :data:`PLACEMENT_LOGGED`, because
            design §9.1 holds that a D1-narrow value "is never filed on its
            target, in every mode"; and ANY other value — a token outside
            :data:`_DISPOSITION_PASS`'s vocabulary, or no readable
            disposition at all — also writes nothing and returns
            :data:`PLACEMENT_QUEUED`, because design §6.3 makes this seam fail
            closed. ``target_type`` is passed as ``None``: a placement has no
            page metadata to type the target from, and ``None`` makes the
            seam's D3 check inert rather than asserting a type this function
            cannot know — D2/D4, the checks that answer "would this placement
            create a FRESH conflict", need no type. ``recheck=None`` skips the
            re-check entirely, and only two callers should pass it: one that
            has already re-checked this exact (value, uid) pair itself, and a
            test.
        propose_merge: Called for a ``same-entity`` verdict in apply mode, as
            ``propose_merge(target_uid=..., owner_uid=..., value=...,
            rationale=...)``. Deliberately minimal — Lane B adapts it onto
            ``pending_merges.write_pending_merge``, which is L4. The
            ``rationale`` is built with a MASKED value
            (:func:`mask_contact_address`) because ``_pending_merges.md``
            lives in the wiki and design §3 holds that no contact value enters
            it; ``value`` is passed unmasked only so the adapter can key or
            log it on the excluded surface. With ``propose_merge=None`` this
            returns :data:`PLACEMENT_SKIPPED` and writes nothing — it never
            falls back to writing the contact value instead.

    Raises:
        ValueError: on an ``alias`` verdict whose *alias_relation* is not one
            of :data:`IDENTIFIER_RELATIONS` (including ``None``). The
            judgement vocabulary guarantees an ``alias`` verdict carries one
            (design §6.3), so its absence is a caller bug, and filing an
            alias with no stored relation would lose the only record of why
            the address is there. Same loud-at-the-write posture as
            :func:`classify_contact_value`'s unknown ``usage_class``.
    """
    contacts_root = _placement_root(contacts_root)
    normalized = normalize_identifier(value)
    if not normalized:
        return ContactPlacement(
            outcome=PLACEMENT_SKIPPED, verdict=verdict, detail="blank value"
        )
    if verdict not in PLACEMENT_VERDICTS:
        return ContactPlacement(
            outcome=PLACEMENT_SKIPPED,
            verdict=verdict,
            detail=f"unrecognised verdict {verdict!r}",
        )

    is_phone = _is_phone_value(value)
    target = str(target_uid or "").strip()
    owner = str(owner_uid or "").strip()

    # The placement this verdict calls for, and the apply-mode outcome it
    # leads to. Resolved BEFORE the `apply` branch so observe mode reports
    # exactly what the apply path would do, and so a missing required uid is
    # reported identically in both modes.
    placed_uid: str | None = None
    placed_name: str | None = None
    field: str | None = None
    if verdict == _VERDICT_OWN:
        placed_uid, placed_name = target, target_name
        field = "phones" if is_phone else "emails"
        would = PLACEMENT_FILED
    elif verdict == _VERDICT_OTHER_KNOWN:
        placed_uid, placed_name = owner, owner_name
        field = "phones" if is_phone else "emails"
        would = PLACEMENT_FILED
    elif verdict == _VERDICT_ALIAS:
        if alias_relation not in IDENTIFIER_RELATIONS:
            raise ValueError(
                f"alias verdict needs an alias_relation in "
                f"{list(IDENTIFIER_RELATIONS)}; got {alias_relation!r}"
            )
        placed_uid, placed_name = target, target_name
        field = "phones" if is_phone else "alt_emails"
        would = PLACEMENT_FILED
    elif verdict == _VERDICT_SAME_ENTITY:
        placed_uid = owner
        would = PLACEMENT_MERGE_PROPOSED
    elif verdict == _VERDICT_OTHER_UNKNOWN:
        would = PLACEMENT_PARKED
    elif verdict == _VERDICT_NON_PERSONAL:
        would = PLACEMENT_LOGGED
    else:  # _VERDICT_UNCLEAR
        would = PLACEMENT_SKIPPED

    if would in (PLACEMENT_FILED, PLACEMENT_MERGE_PROPOSED) and not placed_uid:
        missing = "target_uid" if verdict in (_VERDICT_OWN, _VERDICT_ALIAS) else "owner_uid"
        return ContactPlacement(
            outcome=PLACEMENT_SKIPPED,
            verdict=verdict,
            field=field,
            detail=f"{verdict} verdict with no {missing}",
        )

    usage_class = _PLACEMENT_USAGE_CLASS if field else None

    if not apply:
        return ContactPlacement(
            outcome=PLACEMENT_PROPOSED,
            verdict=verdict,
            placed_uid=placed_uid or None,
            field=field,
            usage_class=usage_class,
            detail=f"observe mode: apply would have returned {would!r}",
        )

    if would == PLACEMENT_SKIPPED:
        return ContactPlacement(
            outcome=PLACEMENT_SKIPPED,
            verdict=verdict,
            detail="unclear verdict; nothing filed (escalation fails closed, design §6.3)",
        )
    if would == PLACEMENT_PARKED:
        return ContactPlacement(
            outcome=PLACEMENT_PARKED,
            verdict=verdict,
            detail=(
                "other-unknown: the verdict is recorded and nothing is filed, "
                "because there is nowhere correct to put the value yet (design §7.1)"
            ),
        )
    if would == PLACEMENT_LOGGED:
        return ContactPlacement(
            outcome=PLACEMENT_LOGGED,
            verdict=verdict,
            detail="non-personal: recorded in the attribution log, not filed",
        )
    if would == PLACEMENT_MERGE_PROPOSED:
        if propose_merge is None:
            return ContactPlacement(
                outcome=PLACEMENT_SKIPPED,
                verdict=verdict,
                placed_uid=placed_uid,
                detail=(
                    "same-entity verdict with no propose_merge injected; "
                    "no contact value written"
                ),
            )
        propose_merge(
            target_uid=target,
            owner_uid=placed_uid,
            value=value,
            rationale=(
                f"Attribution verdict 'same-entity' for {mask_contact_address(value)}: "
                f"{target} and {placed_uid} appear to be one person under two names. "
                "The value follows the merge through the existing fold."
            ),
        )
        return ContactPlacement(
            outcome=PLACEMENT_MERGE_PROPOSED,
            verdict=verdict,
            placed_uid=placed_uid,
            detail="merge proposed; no contact value written (design §7.1)",
        )

    # A verdict that WRITES. Re-check first (design §7.2).
    assert field is not None and placed_uid is not None  # narrowed by `would`
    disposition: str | None = None
    checks: tuple[str, ...] = ()
    if recheck is not None:
        result = recheck(
            value,
            target_uid=placed_uid,
            target_name=placed_name,
            target_type=None,
            source_ref=original_source,
            writer=writer,
        )
        disposition = str(getattr(result, "disposition", "") or "") or None
        checks = tuple(
            str(getattr(item, "check_id", item)) for item in (getattr(result, "checks", ()) or ())
        )
        if disposition == _DISPOSITION_SUSPECT:
            return ContactPlacement(
                outcome=PLACEMENT_QUEUED,
                verdict=verdict,
                placed_uid=placed_uid,
                field=field,
                usage_class=usage_class,
                recheck_disposition=disposition,
                recheck_checks=checks,
                detail=(
                    "re-check returned suspect; nothing written. The CALLER raises the "
                    "human-queue item (design §7.2, §8.1) — this never goes back to a model"
                ),
            )
        if disposition == _DISPOSITION_NON_PERSONAL:
            return ContactPlacement(
                outcome=PLACEMENT_LOGGED,
                verdict=verdict,
                placed_uid=placed_uid,
                field=field,
                usage_class=usage_class,
                recheck_disposition=disposition,
                recheck_checks=checks,
                detail=(
                    "re-check returned non-personal; not filed on any record "
                    "(design §9.1: a D1-narrow value is never filed on its target, "
                    "in every mode)"
                ),
            )
        if disposition != _DISPOSITION_PASS:
            # Fail CLOSED on a token outside the vocabulary, or on no token at
            # all (design §6.3). The alternative — falling through to the
            # write — is fail-OPEN: a re-check that returns a typo, a renamed
            # disposition, or a result this function cannot read structurally
            # would silently authorise exactly the write it exists to gate.
            return ContactPlacement(
                outcome=PLACEMENT_QUEUED,
                verdict=verdict,
                placed_uid=placed_uid,
                field=field,
                usage_class=usage_class,
                recheck_disposition=disposition,
                recheck_checks=checks,
                detail=(
                    f"re-check returned an unrecognised disposition "
                    f"{disposition!r} (expected one of "
                    f"{[_DISPOSITION_PASS, _DISPOSITION_NON_PERSONAL, _DISPOSITION_SUSPECT]}); "
                    "nothing written and the item goes to the human queue "
                    "(design §6.3: the seam fails closed)"
                ),
            )

    provenance = _attribution_provenance(
        verdict=verdict,
        original_source=original_source,
        original_target=target,
        writer=writer,
        model=model,
        prompt_sha256=prompt_sha256,
        calibrated_p=calibrated_p,
        decided_by=decided_by,
    )
    write = record_contact_value(
        contacts_root,
        value,
        uid=placed_uid,
        name=placed_name,
        usage_class=_PLACEMENT_USAGE_CLASS,
        field=field,
        source=provenance,
        observed_at=observed_at,
        index=index,
    )
    if write.path is None or write.outcome not in (
        OBSERVED_CONTACT_MINTED,
        OBSERVED_CONTACT_CLASSIFIED,
    ):
        return ContactPlacement(
            outcome=PLACEMENT_DECLINED,
            verdict=verdict,
            placed_uid=placed_uid,
            field=field,
            usage_class=usage_class,
            write_outcome=write.outcome,
            recheck_disposition=disposition,
            recheck_checks=checks,
            detail=f"the record write primitive declined ({write.outcome}); nothing filed",
        )
    _stamp_placement_provenance(
        write.path,
        value,
        field=field,
        source=provenance,
        relation=alias_relation if verdict == _VERDICT_ALIAS else None,
        original_source=original_source,
        decided_by=decided_by,
    )
    return ContactPlacement(
        outcome=PLACEMENT_FILED,
        verdict=verdict,
        path=write.path,
        placed_uid=placed_uid,
        field=field,
        usage_class=usage_class,
        write_outcome=write.outcome,
        recheck_disposition=disposition,
        recheck_checks=checks,
    )


def _merge_identifier_validity(
    existing_meta: dict[str, Any],
    identifier: str,
    *,
    diagnostic: str,
    observed_at: str,
    source: str | dict[str, Any],
) -> dict[str, Any]:
    """Upsert one per-identifier close into a copy of *existing_meta*.

    Updates the entry for *identifier* IN PLACE (preserving its position in
    the list) when one is already there, else appends. Position stability is
    what makes a re-report of the identical fact compare byte-identical, and
    keeps a record's history readable in file order.
    """
    entry = {
        "identifier": identifier,
        "bounce_diagnostic": diagnostic,
        "observed_at": observed_at,
        "valid_until": observed_at,
        "source": source,
    }
    merged = dict(existing_meta)
    wanted = normalize_identifier(identifier)
    entries = [dict(item) for item in identifier_validity_entries(existing_meta)]
    for position, item in enumerate(entries):
        if normalize_identifier(str(item.get("identifier", ""))) == wanted:
            entries[position] = entry
            break
    else:
        entries.append(entry)
    merged[IDENTIFIER_VALIDITY_FIELD] = entries
    merged[PII_FLAG] = True
    return merged


def mark_bounced(
    contacts_root: "storage.Destination | Path",
    identifier: str,
    *,
    diagnostic: str,
    observed_at: str,
    source: str | dict[str, Any],
    record_path: Path | None = None,
    index: "ExcludedRecordIndex | None" = None,
) -> tuple[Path, bool]:
    """Upsert the hard-bounce mark onto *identifier*'s contact record. Idempotent.

    **Resolution (issue athenaeum#850).** The record is found by asking
    :func:`resolve_contact_record` which EXISTING record already lists this
    address, and only minting :func:`default_bounce_record_path`'s slug-keyed
    record when none does. Resolving by slug alone (the original athenaeum#765
    behaviour) put the mark on a sibling of the person record that already
    listed the address — so a consumer reading deliverability off the person
    record got a confident "not bounced" for an address that demonstrably
    bounced. An explicit *record_path* still overrides both.

    **Shape.** Decided by what the target record IS, not by how it was found:

    - a record that LISTS addresses (:func:`identifiers_on_record` — a person
      record migrated by athenaeum#479/#502) gets a PER-IDENTIFIER close appended to
      :data:`IDENTIFIER_VALIDITY_FIELD`. A bare top-level ``valid_until``
      cannot be used there: the record holds several addresses, so closing
      the record would assert the whole PERSON expired — a second
      silent-wrong-answer in place of the one being fixed.
    - any other record (the slug-keyed fallback, one record = one address)
      keeps athenaeum#765's top-level fields verbatim, which is what
      :func:`is_bounced` reads.

    Both shapes are the SAME representation — a valid-time close, athenaeum#308's
    existing mechanism, per the module docstring's point 5 — differing only in
    what they are scoped to. Neither introduces a ``bounced``/``deprecated``
    status enum. :func:`is_bounced_identifier` reads both.

    Creates the record if absent; otherwise merges onto the EXISTING
    frontmatter (any other field already on the record survives byte-for-byte
    — this never overwrites the whole file, only sets its own keys) and
    rewrites atomically. Never deletes the record or the identifier.

    Returns ``(record_path, changed)``. ``changed`` is ``False`` — no write —
    when the merged frontmatter is byte-for-byte identical to what is
    already on disk (the delta gate :func:`athenaeum.tier0_marks.tier0_handle_upsert`
    already uses for the same reason: re-reporting the identical fact must be
    a true no-op, never a duplicate mark). Re-reporting a LATER bounce (a
    different *observed_at* / *diagnostic*) updates the same record — and,
    on a person record, the same list entry — in place rather than
    duplicating it: last-writer-wins.

    Args:
        index: An already-built :class:`ExcludedRecordIndex` to resolve
            through, and to KEEP CURRENT (issue athenaeum#883). When supplied,
            resolution is answered from the index and the written record is
            :meth:`~ExcludedRecordIndex.register`-ed back onto it before
            returning — so a second call for the same address in one batch
            resolves to the record the first call just minted, instead of
            answering a stale ``None`` and minting a duplicate (athenaeum#850's
            exact failure). When omitted, behaviour and cost are exactly as
            before: a fresh scan per call, and no staleness surface at all.
    """
    contacts_root = _placement_root(contacts_root)
    target = record_path
    if target is None:
        target = resolve_contact_record(contacts_root, identifier, index=index) or (
            default_bounce_record_path(contacts_root, identifier)
        )
    existing_meta = read_bounce_record(target)
    existing_body = ""
    if _present(target):
        _, existing_body = parse_frontmatter(_read_page_text(target))

    if identifiers_on_record(existing_meta):
        merged_meta = _merge_identifier_validity(
            existing_meta,
            identifier,
            diagnostic=diagnostic,
            observed_at=observed_at,
            source=source,
        )
    else:
        merged_meta = dict(existing_meta)
        merged_meta["identifier"] = identifier
        merged_meta[PII_FLAG] = True
        merged_meta["bounce_diagnostic"] = diagnostic
        merged_meta["observed_at"] = observed_at
        merged_meta["valid_until"] = observed_at
        merged_meta["source"] = source

    if merged_meta == existing_meta:
        return target, False

    body = existing_body or (
        f"Contact record for {identifier!r} — marked non-deliverable (hard "
        "bounce, issue athenaeum#765). A historical identifier: present, not "
        "deleted.\n"
    )
    _write_page_text(target, render_frontmatter(merged_meta) + "\n" + body)
    if index is not None:
        # Register AFTER the write, so the re-read sees the merged frontmatter
        # — this is both the mint case (a record the index had never seen) and
        # the merge case (an existing record that just gained an identifier).
        index.register(target)
    return target, True


# NOTE: ``FOLDED_INTO_FIELD`` (used below by :func:`find_orphaned_bounce_marks`
# and :func:`fold_orphaned_bounce_marks` for this exact "folded onto another
# record, never deleted" purpose) is imported from :mod:`athenaeum.models`
# above — issue athenaeum#716 hoisted it there as the one canonical definition
# so the wiki-page tombstone fold (:func:`athenaeum.models.stamp_tombstone`)
# reuses the same key/spelling instead of a second one living here.


@dataclass(frozen=True)
class OrphanedBounceMark:
    """A bounce mark stranded on a slug-keyed record (issue athenaeum#850).

    ``bounce_record`` carries the deliverability fact; ``person_record`` is
    the record that lists the same ``identifier`` among its addresses and is
    therefore the one consumers actually read.
    """

    identifier: str
    bounce_record: Path
    person_record: Path


@dataclass(frozen=True)
class BounceFoldReport:
    """Outcome of :func:`fold_orphaned_bounce_marks` — what was folded, and how many."""

    folded: list[OrphanedBounceMark]
    dry_run: bool

    @property
    def count(self) -> int:
        """How many stranded marks were folded (or would be, under *dry_run*)."""
        return len(self.folded)


def find_orphaned_bounce_marks(contacts_root: Path) -> list[OrphanedBounceMark]:
    """Find slug-keyed bounce records whose address a person record already lists.

    The repairable population athenaeum#850's resolve-then-annotate fix stops
    CREATING, reported here so the pairs the previous behaviour already left
    behind can be folded too. A record qualifies when all of:

    - it carries a top-level ``identifier:`` (the slug-keyed bounce shape —
      a person record's addresses live in a list, so it never matches);
    - it carries a bounce mark (a top-level ``valid_until``);
    - it has not already been folded (:data:`FOLDED_INTO_FIELD` absent); and
    - some OTHER record lists that identifier among its addresses.

    Pure — reads only. Returns pairs in :func:`iter_contact_records` order.
    """
    records = [
        (path, read_bounce_record(path)) for path in iter_contact_records(contacts_root)
    ]
    orphaned: list[OrphanedBounceMark] = []
    for path, meta in records:
        identifier = str(meta.get("identifier", "") or "").strip()
        if not identifier or FOLDED_INTO_FIELD in meta or "valid_until" not in meta:
            continue
        person = next(
            (
                other_path
                for other_path, other_meta in records
                if other_path != path
                and record_lists_identifier(other_meta, identifier)
            ),
            None,
        )
        if person is not None:
            orphaned.append(
                OrphanedBounceMark(
                    identifier=identifier, bounce_record=path, person_record=person
                )
            )
    return orphaned


def fold_orphaned_bounce_marks(
    contacts_root: "storage.Destination | Path", *, dry_run: bool = False
) -> BounceFoldReport:
    """Fold every stranded mark onto the person record, reporting the count.

    For each pair :func:`find_orphaned_bounce_marks` reports, replays the mark
    onto the person record through the SAME :func:`mark_bounced` path a live
    bounce takes (so a folded mark and a freshly-resolved one are byte-identical,
    rather than two writers drifting apart), then stamps
    :data:`FOLDED_INTO_FIELD` on the slug-keyed record so a re-run is a no-op.

    Non-destructive by construction: nothing is deleted, and the slug-keyed
    record keeps its own mark — folding ADDS the fact to the record consumers
    read, it does not move it. Idempotent: running twice folds nothing the
    second time. Under *dry_run* nothing is written and the report describes
    what would have been.
    """
    contacts_root = _placement_root(contacts_root)
    orphaned = find_orphaned_bounce_marks(contacts_root)
    if dry_run:
        return BounceFoldReport(folded=orphaned, dry_run=True)

    for pair in orphaned:
        meta = read_bounce_record(pair.bounce_record)
        mark_bounced(
            contacts_root,
            pair.identifier,
            diagnostic=str(meta.get("bounce_diagnostic", "") or ""),
            observed_at=str(meta.get("valid_until", "") or ""),
            source=meta.get("source", ""),
            record_path=pair.person_record,
        )
        person_meta = read_bounce_record(pair.person_record)
        stamped = dict(meta)
        stamped[FOLDED_INTO_FIELD] = str(
            person_meta.get("uid")
            or pair.person_record.relative_to(Path(contacts_root))
        )
        _, body = parse_frontmatter(_read_page_text(pair.bounce_record))
        _write_page_text(pair.bounce_record, render_frontmatter(stamped) + "\n" + body)

    return BounceFoldReport(folded=orphaned, dry_run=False)


# ---------------------------------------------------------------------------
# 5b. Contact-record retirement (issue athenaeum#2184)
# ---------------------------------------------------------------------------
#
# A record retired by a merge fold or a duplicate repair is RENAMED out of the
# ``*.md`` glob :func:`iter_contact_records` reads, never deleted. Stamping it
# in place would not be enough: every resolver here (indexed and unindexed)
# reads every ``*.md`` under the surface, so a stamped record would keep
# claiming its uid and its addresses. Renaming takes it out of every read at
# once, with no resolver change, and keeps the bytes on disk for a reversal.

#: Appended to a retired record's filename. ``alex.md`` -> ``alex.md.retired``.
RETIRED_RECORD_SUFFIX = ".retired"

#: Frontmatter stamped on a retired record, next to :data:`FOLDED_INTO_FIELD`.
RETIRED_AT_FIELD = "retired_at"
RETIRED_REASON_FIELD = "retired_reason"

#: Append-only ledger of retirements, under the contacts surface root.
RECORD_RETIREMENT_LOG_FILENAME = "_contact_record_retirements.jsonl"
RECORD_RETIREMENT_LOG_VERSION = 1


def default_uid_record_path(contacts_root: Path, uid: str) -> Path:
    """Where a uid-keyed record is minted when the uid has none: ``<root>/<uid>.md``.

    The same placement ``corrections._read_surface_record`` mints at, named
    here so a caller outside this module never builds the path itself.
    """
    return Path(contacts_root) / f"{str(uid).strip()}.md"


def default_record_retirement_log_path(contacts_root: Path) -> Path:
    """``<contacts_root>/_contact_record_retirements.jsonl``."""
    return Path(contacts_root) / RECORD_RETIREMENT_LOG_FILENAME


def _retired_path_for(record_path: Path) -> Path:
    candidate = record_path.with_name(record_path.name + RETIRED_RECORD_SUFFIX)
    n = 1
    while _present(candidate):
        candidate = record_path.with_name(f"{record_path.name}.{n}{RETIRED_RECORD_SUFFIX}")
        n += 1
    return candidate


@dataclass(frozen=True)
class RecordRetirement:
    """One retired record: where it was, where it now is, and whose record
    absorbed it — ``None`` when it was not folded into anything."""

    record: Path
    retired_as: Path
    folded_into: str | None


def retire_contact_record(
    contacts_root: "storage.Destination | Path",
    record_path: Path,
    *,
    folded_into: str | None,
    reason: str,
    canonical_record: Path | None = None,
    at: str | None = None,
) -> RecordRetirement:
    """Retire one contact record: rename it out of every read, stamp it, log it.

    The record is renamed to ``<name>.md`` + :data:`RETIRED_RECORD_SUFFIX` in
    the same directory (a move, so its mode and bytes carry over), then
    stamped with :data:`RETIRED_AT_FIELD` and :data:`RETIRED_REASON_FIELD`
    (plus :data:`FOLDED_INTO_FIELD` — see below), then logged to
    :data:`RECORD_RETIREMENT_LOG_FILENAME` with both paths, the uid, the
    canonical uid and a content hash. Nothing is deleted. Reversing it is a
    rename back plus removing the stamped keys; the ledger row says which
    file to rename.

    *folded_into* accepts ``None``: that means this record was retired on its
    own, not folded into a successor's (issue athenaeum#2217 — a page-removal
    with no merge target). It stays a REQUIRED keyword with no default even
    so — every caller must state which of the two it means, because silently
    defaulting to ``None`` would let a future fold caller that forgot the
    argument retire a record as unabsorbed and lose the successor link.
    In the ``None`` case :data:`FOLDED_INTO_FIELD` is NOT
    stamped on the record at all, and the ledger row's ``"folded_into"`` is
    JSON ``null`` — never a sentinel string, which would read back as a real
    uid. Reversing a ``None``-folded retirement is the same rename-back; there
    is simply no ``folded_into`` key to remove.

    The ledger row carries paths relative to *contacts_root* and no value.
    Raises on a failure — the caller decides whether that fails its operation.
    """
    contacts_root = _placement_root(contacts_root)
    root = Path(contacts_root)
    src = Path(record_path)
    meta, body = parse_frontmatter(_read_page_text(src))
    meta = meta if isinstance(meta, dict) else {}
    when = at if at is not None else now_iso()
    target = _retired_path_for(src)
    dir_view(src.parent).files.move(src.name, target.name)
    stamped = dict(meta)
    if folded_into is not None:
        stamped[FOLDED_INTO_FIELD] = str(folded_into)
    stamped[RETIRED_AT_FIELD] = when
    stamped[RETIRED_REASON_FIELD] = reason
    new_text = render_frontmatter(stamped) + "\n" + body
    dir_view(target.parent).files.put(target.name, new_text.encode("utf-8"))

    def _rel(path: Path | None) -> str | None:
        if path is None:
            return None
        try:
            return str(Path(path).relative_to(root))
        except ValueError:
            return Path(path).name

    row = {
        "v": RECORD_RETIREMENT_LOG_VERSION,
        "at": when,
        "op": "retire",
        "reason": reason,
        "record": _rel(src),
        "retired_as": _rel(target),
        "uid": str(meta.get("uid", "") or "").strip(),
        "folded_into": str(folded_into) if folded_into is not None else None,
        "canonical_record": _rel(canonical_record),
        "sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
    }
    _append_jsonl_line(
        default_record_retirement_log_path(root),
        json.dumps(row, separators=(",", ":")) + "\n",
        view=dir_view(root),
    )
    return RecordRetirement(
        record=src,
        retired_as=target,
        folded_into=str(folded_into) if folded_into is not None else None,
    )


# ---------------------------------------------------------------------------
# 6. One-call entity read (issue athenaeum#883/#886)
# ---------------------------------------------------------------------------
#
# The egress-half realization of the two-path invariant
# (``docs/design/one-way-in-one-way-out.md`` §3) for the excluded-data surface:
# :func:`read_entity` is the ONE sanctioned way to read an entity's page
# together with its excluded data. It resolves the surface root itself — a
# caller supplies a ``uid`` and a boolean, never a path — and, with inclusion
# off, reports each withheld field as a :class:`RedactionMarker` rather than
# silently omitting it, so "redacted" and "absent" never collapse to the same
# shape. (The person-shaped ``read_person`` predecessor was removed in
# athenaeum#888.)

#: The union of :data:`CONTACT_FRONTMATTER_FIELDS` and
#: :data:`CONTACT_IDENTIFIER_FIELDS`, in that stable order — every frontmatter
#: field on a contacts-surface record that can hold an address or number a
#: person is reachable by (issue athenaeum#864). A record migrated by an earlier
#: pass of the athenaeum#479/#502 tooling can still carry ``former_emails`` /
#: ``alt_emails`` alongside (or instead of) the ``emails`` the current migrator
#: writes (see :data:`CONTACT_IDENTIFIER_FIELDS`'s docstring) — a person read
#: that only withheld/returned ``emails``/``phones`` would silently hand a
#: caller an address through whichever side field it forgot to check, which is
#: exactly the leak the redaction marker exists to prevent. The two source
#: tuples share ``"emails"``, so a plain concatenation would iterate it twice
#: (double-reporting one field's redaction marker, or overwriting-but-not-quite
#: a caller's ``contact["emails"]`` with an equal value) — ``dict.fromkeys``
#: dedupes while preserving first-seen order, which is what keeps this the
#: single ``("emails", "phones", "former_emails", "alt_emails")`` iteration
#: order :func:`read_entity` relies on.
CONTACT_DATA_FIELDS: tuple[str, ...] = BUILTIN_CONTACT_FIELDS


#: Frontmatter keys on an excluded record that are BOOKKEEPING — the record's
#: own machinery — and are therefore never reported as data fields (issue
#: athenaeum#883; since athenaeum#3170 by the undeclared-field scan in
#: :mod:`athenaeum.vault_declaration`, and when the previous release's
#: every-field default is reconstructed for a suggested rule). Every one of
#: these is written by this module about a record or about one of its values,
#: not by an observer about the entity:
#: ``uid``/``type`` are the join and the class; ``pii`` is the flag; the rest
#: are :func:`mark_bounced`'s and :func:`classify_contact_value`'s own marks.
#:
#: ``contact_classification`` sits here deliberately: it is metadata ABOUT a
#: field (which usage class each value carries), not a contact field itself.
#: It is CONSULTED to classify returned values and never returned as one.
EXCLUDED_RECORD_BOOKKEEPING_FIELDS: frozenset[str] = frozenset(
    {
        "uid",
        "type",
        PII_FLAG,
        "identifier",
        IDENTIFIER_VALIDITY_FIELD,
        CONTACT_CLASSIFICATION_FIELD,
        IDENTIFIER_RELATION_FIELD,
        FOLDED_INTO_FIELD,
        RETIRED_AT_FIELD,
        RETIRED_REASON_FIELD,
        "source",
        "observed_at",
        "valid_until",
        "bounce_diagnostic",
        # Engine-written named sections (athenaeum#3179): never a data field.
        "sections",
    }
)


def resolve_excluded_fields(
    surface_class: str,
    config: dict[str, Any] | None,
    record_meta: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Which frontmatter fields on an excluded record are DATA, for *surface_class*.

    Only declared fields (athenaeum#3170): the fields a ``storage.routes``
    rule names for the page type (folded into a per-class table, read through
    :func:`athenaeum.storage.configured_excluded_fields`), or, for a class named
    in ``storage.mapping``, the fields routed to the location it maps to
    (athenaeum#3224). A class with no declaration has no data fields and yields
    ``()``.

    There is no built-in list any more. Before athenaeum#3170 the ``pii`` class
    fell back to :data:`BUILTIN_CONTACT_FIELDS` and any other class to every
    field on the record minus :data:`EXCLUDED_RECORD_BOOKKEEPING_FIELDS`. An
    installation that relied on either is now refused before it writes and on
    a sensitive read (:func:`athenaeum.storage.undeclared_vault_mappings`), and
    :mod:`athenaeum.vault_declaration` prints the rules that reproduce it.

    *record_meta* is accepted for the call shape and no longer consulted.
    """
    del record_meta
    from athenaeum.storage import configured_excluded_fields, routed_fields_for_mapped_class

    configured = configured_excluded_fields(config).get(surface_class)
    if configured is not None:
        return tuple(configured)
    # A class named in ``storage.mapping`` (``pii: excluded``) holds the fields
    # the routes send to its location, though they are filed under a derived
    # class (athenaeum#3224).
    return routed_fields_for_mapped_class(surface_class, config)


def _normalize_frontmatter_uid(raw: Any) -> str:
    """Coerce a raw frontmatter ``uid`` value to the string both uid-keyed
    paths compare against — ``""`` means "absent" for both.

    Shared by :func:`resolve_contact_record_for_uid` and
    :func:`build_contact_record_uid_index` so a single definition governs
    both (issue athenaeum#878). ``uid:`` with no value parses to YAML
    ``None``, and ``str(None)`` is the literal string ``"None"`` — before
    this helper existed, each function independently did ``str(...).strip()``
    on the raw value, so a valueless ``uid:`` indexed/matched under the
    literal ``"None"`` and a lookup for the string ``"None"`` would find it.
    That was reproduced deliberately in athenaeum#877 to keep the two paths
    from diverging, but it was never correct: a valueless uid is absent, not
    a uid whose value happens to be the four characters ``N``, ``o``, ``n``,
    ``e``. Mapping ``None`` to ``""`` here — the same sentinel an explicit
    ``uid: ""`` already normalizes to — makes both paths skip it the same
    way they already skip an explicit empty string.
    """
    if raw is None:
        return ""
    return str(raw).strip()


def resolve_contact_record_for_uid(contacts_root: Path, uid: str) -> Path | None:
    """Find the existing contact record whose frontmatter ``uid`` equals *uid*.

    The ``uid``-keyed sibling of :func:`resolve_contact_record` (which
    resolves by ADDRESS instead) — this is how :func:`read_entity` finds an
    entity's contact record without the caller ever constructing the surface
    path itself (issue athenaeum#864). Mirrors :func:`resolve_contact_record`'s
    discipline exactly:

    - the FIRST match in :func:`iter_contact_records` order when more than one
      record carries the same ``uid`` — deterministic, so the same store
      always resolves a person to the same record;
    - ``log.warning`` (never raise) when more than one record matches;
    - a missing *contacts_root* yields ``None``, same as
      :func:`resolve_contact_record`.

    Compares :func:`_normalize_frontmatter_uid` on both sides. An
    empty/blank *uid* never matches anything — otherwise it would match
    every record with no ``uid:`` field at all, which is never the intent
    of a uid lookup. That includes a record whose ``uid:`` key is present
    but VALUELESS (YAML ``None``): normalized to ``""``, same as an
    explicit ``uid: ""``, so it is treated as absent rather than matching a
    lookup for the literal string ``"None"`` (issue athenaeum#878).
    """
    wanted = _normalize_frontmatter_uid(uid)
    if not wanted:
        return None
    # athenaeum#3486 disposition: an existence listing, run as the owner; the tool's
    # per-vault gate decides which values a request principal receives.
    with internal_listing():
        records = iter_contact_records(contacts_root)
    once: dict[Any, Any] = {}
    matches = []
    with internal_listing():
        for path in records:
            with scan_checks(once):
                meta = read_bounce_record(path)
            if _normalize_frontmatter_uid(meta.get("uid")) == wanted:
                matches.append(path)
    if not matches:
        return None
    if len(matches) > 1:
        log.warning(
            "uid %r resolves to %d contact records; annotating the first "
            "(%s). See resolve_contact_record's docstring for the same "
            "shared-value posture.",
            wanted,
            len(matches),
            matches[0].name,
        )
    return matches[0]


def _indexed_record_for_uid(index: ExcludedRecordIndex, uid: str) -> Path | None:
    """:func:`resolve_contact_record_for_uid` answered from *index* (athenaeum#3995).

    Each candidate the index lists is read again and compared with
    :func:`_normalize_frontmatter_uid`, so a key the index holds under its own
    ``str(...).strip()`` coercion, or a uid a later write changed, never matches
    where the scan would not. First match in scan order, with the same warning
    for several matches.
    """
    wanted = _normalize_frontmatter_uid(uid)
    if not wanted:
        return None
    with internal_listing():
        matches = [
            path
            for path in index.all_by_uid(wanted)
            if _normalize_frontmatter_uid(read_bounce_record(path).get("uid")) == wanted
        ]
    if not matches:
        return None
    if len(matches) > 1:
        log.warning(
            "uid %r resolves to %d contact records; annotating the first "
            "(%s). See resolve_contact_record's docstring for the same "
            "shared-value posture.",
            wanted,
            len(matches),
            matches[0].name,
        )
    return matches[0]


def build_contact_record_uid_index(contacts_root: Path) -> dict[str, Path]:
    """Map every ``uid`` on the contacts surface to its record, in ONE scan.

    The batch-shaped counterpart to :func:`resolve_contact_record_for_uid`
    (issue athenaeum#877). That function answers one uid and costs a full
    :func:`iter_contact_records` scan to do it; a caller resolving N uids
    therefore paid that scan N times — 4,696 uids against the live corpus
    projected to ~37 hours. This builds the whole ``uid -> record`` mapping
    in a single pass, so the scan is paid O(1) times for any number of
    lookups. :func:`read_entities` is the caller that exists to use it.

    Resolution discipline is IDENTICAL to
    :func:`resolve_contact_record_for_uid`, so a batch read never resolves a
    uid to a different record than a single read would:

    - the FIRST match in :func:`iter_contact_records` order wins (that
      function sorts, so the same store always yields the same mapping);
    - log (never raise) when more than one record carries a uid — one
      WARNING summary per scan, per-uid detail at DEBUG (athenaeum#2188);
    - the key is :func:`_normalize_frontmatter_uid` of the record's ``uid``
      frontmatter, the SAME normalizer the single-lookup function compares
      with. A record with no ``uid`` key, ``uid: ""``, or a VALUELESS
      ``uid:`` (YAML ``None``) is skipped — an empty/absent uid must never
      match anything, mirroring that function's empty-uid guard. Before
      issue athenaeum#878, a valueless ``uid:`` indexed under the literal
      string ``"None"`` (from ``str(None)``) and so matched a lookup for
      that string; both paths now treat it as absent instead, via the
      shared normalizer.

    A missing *contacts_root* yields ``{}`` (:func:`iter_contact_records`
    returns ``[]`` for one), never a raise.
    """
    index: dict[str, Path] = {}
    duplicates: dict[str, int] = {}
    once: dict[Any, Any] = {}
    for path in iter_contact_records(contacts_root):
        with scan_checks(once):
            meta = read_bounce_record(path)
        uid = _normalize_frontmatter_uid(meta.get("uid"))
        if not uid:
            continue
        if uid in index:
            # Count rather than warn per occurrence: one line per duplicated
            # uid, not one per extra record, keeps a corpus-wide scan's log
            # proportional to the problem instead of to the corpus.
            duplicates[uid] = duplicates.get(uid, 1) + 1
            continue
        index[uid] = path
    # Per-uid detail at DEBUG, one summary line at WARNING (athenaeum#2188):
    # a corpus-wide scan must not print a line per collided key on every read.
    for uid, count in duplicates.items():
        log.debug(
            "uid %r resolves to %d contact records; indexing the first "
            "(%s). See resolve_contact_record's docstring for the same "
            "shared-value posture.",
            uid,
            count,
            index[uid].name,
        )
    _log_collision_summary(len(duplicates), None)
    return index


@dataclass(frozen=True)
class RedactionMarker:
    """One withheld contact field on an :class:`EntityRead` (issue athenaeum#864).

    Names the field and that a value EXISTS, without the value itself — the
    property that lets a caller distinguish "this person has an email on
    file, withheld" from "this person has no email at all". Without this
    marker both cases present identically (no ``contact[field]`` key), and a
    caller reading "no email" cannot tell whether to route around the person
    or whether they simply were not given the address they need.
    """

    field: str
    value_count: int
    redacted: bool = True

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape (``dict``, all scalar values)."""
        return {
            "field": self.field,
            "value_count": self.value_count,
            "redacted": self.redacted,
        }


def json_date_default(obj: object) -> str:
    """``default=`` callback for ``json.dumps``: coerce dates to ISO-8601 (issue athenaeum#1002).

    The ONE coercion point for every JSON-emitting read surface built over the
    sanctioned excluded-field read path — ``read_entity``
    (:meth:`EntityRead.to_dict` carries ``frontmatter`` unconverted) and
    ``recall(include_sensitive=True)`` (:mod:`athenaeum.mcp_server`'s excluded-facts
    render and handle-resolution join, both of which can carry a
    :class:`ContactClassification`'s ``source`` straight from record
    frontmatter). Passed as ``default=`` at each call site rather than
    reimplemented per site, so the three surfaces cannot drift in HOW they
    coerce a date and a caller never has to walk its own payload first —
    ``json.dumps`` already recurses into nested dicts/lists on its own and
    calls this function for exactly the values it cannot otherwise encode.

    :mod:`yaml`'s safe loader (:func:`athenaeum.models.parse_frontmatter`)
    parses a bare frontmatter date (``dob: 1990-01-01``) into
    ``datetime.date`` and a timestamp into ``datetime.datetime`` — neither of
    which the stdlib ``json`` module can serialize on its own, so an affected
    page previously crashed every read tool with ``Object of type date is not
    JSON serializable`` before this existed.
    """
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


@dataclass(frozen=True)
class EntityRead:
    """Result of :func:`read_entity` — an entity's page plus excluded-data view.

    Renamed field-for-field from ``PersonRead`` (issue athenaeum#883). A
    ``PersonRead = EntityRead`` back-compat alias existed from athenaeum#883
    through athenaeum#887's deprecation window; it was removed in athenaeum#888
    alongside ``read_person``/``read_people``, its only remaining referrers.

    The ``contact`` / ``contact_included`` / ``contact_record_path`` field
    names stay as-is on the generic type. Renaming them would change the JSON
    keys live consumers already read (``to_dict`` is the MCP and CLI payload),
    which is a breaking change this generalization has no reason to make. An
    accepted naming wart; renaming the payload keys is a separate decision.

    ``contact`` holds real values only when the read was made with
    ``include_contact=True``; ``redactions`` is non-empty only when contact
    data was withheld (``include_contact=False``) AND the person's contact
    record actually carries a non-empty value for at least one field. The
    four cells (issue athenaeum#864 AC):

    - include off, record present with values: ``contact == {}``,
      ``redactions`` non-empty.
    - include off, no record / no values: ``contact == {}``,
      ``redactions == ()``.
    - include on, record present with values: ``contact`` holds the values,
      ``redactions == ()``.
    - include on, no record / no values: ``contact == {}``,
      ``redactions == ()``.

    ``contact_record_path`` is ``None`` exactly when no contact record was
    found — never an error, per the issue's "person whose contact record does
    not exist returns the page with no redaction markers" criterion.

    ``classifications`` (issue athenaeum#866) carries the usage classification
    of every value present in ``contact``, keyed by field and co-indexed with
    it — ``classifications[field][i]`` classifies ``contact[field][i]``, so a
    caller receiving an address always knows which kind it is and never has to
    make a second call to find out. It is empty exactly when ``contact`` is: a
    redacted read exposes no values, so it classifies none.

    ``validity`` (issue athenaeum#851) is the third co-indexed map, on the same
    contract: ``validity[field][i]`` is the :class:`IdentifierValidity` of
    ``contact[field][i]``. With it, a caller holding a value holds all three
    things the store knows about that value — what it is, how it was obtained,
    and whether it is still open — in ONE read. It is likewise empty exactly
    when ``contact`` is.

    ``do_not_email`` (issue athenaeum#851) is a per-RECORD fact rather than a
    per-value one, so it is a single :class:`DoNotEmailState` rather than a
    co-indexed map. Unlike the two maps above it is populated even on a
    REDACTED read: it carries no contact value to withhold — it is a mark, not
    an address — and withholding the mark while returning the page would leave
    a consumer unable to learn the one thing that most constrains what it may
    do. An entity with no excluded record gets ``marked=False`` with no
    provenance, the same "nothing recorded" answer :func:`do_not_email_state`
    gives for a record without the key.

    None of these three fields states whether the entity may be contacted.
    They are facts; eligibility is the consumer's policy over them.
    """

    uid: str
    page_path: Path
    frontmatter: dict[str, Any]
    body: str
    contact: dict[str, list[str]]
    redactions: tuple[RedactionMarker, ...]
    contact_included: bool
    contact_record_path: Path | None
    # `dataclass_field`, not `field` — two long-standing functions in this
    # module use `field` as a loop variable, and importing the bare name would
    # shadow them (ruff F402).
    classifications: dict[str, list[ContactClassification]] = dataclass_field(
        default_factory=dict
    )
    validity: dict[str, list[IdentifierValidity]] = dataclass_field(
        default_factory=dict
    )
    do_not_email: DoNotEmailState = dataclass_field(
        default_factory=lambda: DoNotEmailState(marked=False)
    )
    #: True for a whole page held in a vault that this read did not unlock
    #: (athenaeum#3174): the page exists, nothing of it is returned. ``page_path``
    #: is then the vault's directory, never the page's own file name.
    withheld: bool = False
    #: Engine-written entries kept on the record, ``{section: {key: payload}}``
    #: (athenaeum#3179). Filled only when the read carried the inclusion flag.
    sections: dict[str, dict[str, Any]] = dataclass_field(default_factory=dict)
    #: One marker per section when the flag was off: ``field`` is
    #: ``sections.<name>`` and ``value_count`` how many entries it holds. No key
    #: and no payload.
    section_redactions: tuple[RedactionMarker, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable dict: paths as ``str``, redactions as a list of dicts.

        ``footnotes`` (issue athenaeum#1730) maps every footnote label defined on
        the page to the source string its definition renders — ``{"src-1":
        "**Source:** user-stated — `abc123#turn4`"}``. It is DERIVED from
        ``body``, not stored: the page markdown remains the single source of
        truth, and the map is the resolution step a caller would otherwise
        have to do by parsing markdown itself. With inline ``[^src-N]``
        markers now written onto the sentences they support, a caller can go
        from the sentence it is reading to that sentence's own source in one
        hop, instead of to the page-level bibliography.
        """
        return {
            "uid": self.uid,
            "page_path": str(self.page_path),
            "frontmatter": self.frontmatter,
            "body": self.body,
            "footnotes": parse_footnote_definitions(self.body),
            "contact": self.contact,
            "redactions": [marker.to_dict() for marker in self.redactions],
            "contact_included": self.contact_included,
            "contact_record_path": (
                str(self.contact_record_path)
                if self.contact_record_path is not None
                else None
            ),
            "classifications": {
                name: [item.to_dict() for item in values]
                for name, values in self.classifications.items()
            },
            "validity": {
                name: [item.to_dict() for item in values]
                for name, values in self.validity.items()
            },
            "do_not_email": self.do_not_email.to_dict(),
            **({"withheld": True} if self.withheld else {}),
            **({"sections": self.sections} if self.sections else {}),
            **(
                {"section_redactions": [m.to_dict() for m in self.section_redactions]}
                if self.section_redactions
                else {}
            ),
        }


def assemble_excluded_read(
    page_path: Path,
    page_frontmatter: Mapping[str, Any],
    record_meta: dict[str, Any] | None,
    *,
    surface_class: str,
    config: dict[str, Any] | None = None,
    include_excluded: bool = False,
    usage_classes: Collection[str] | None = None,
) -> tuple[
    dict[str, list[str]],
    tuple[RedactionMarker, ...],
    dict[str, list[ContactClassification]],
]:
    """Assemble ``(fields, redactions, classifications)`` from RESOLVED inputs.

    The marker/field logic that used to be private inside
    ``_person_read_from_indexes``, made public and — critically —
    :class:`~athenaeum.models.EntityIndex`-FREE (issue athenaeum#883). That function
    required an ``EntityIndex`` it needed only to find the page; this half of
    the work needs no index at all, just the already-resolved page and the
    matched excluded record's frontmatter.

    That is the seam ``recall`` needs (issue athenaeum#885): recall already holds the
    hit's fresh frontmatter from its own Layer-C re-read, and must not pay to
    rebuild an ``EntityIndex`` to reach this logic — 25.2s of the measured
    28.1s single-call cost is ``EntityIndex`` construction, not the contacts
    scan. :func:`read_entity` and :func:`read_entities` are callers of this
    function, not the only way to reach it.

    Args:
        page_path: The entity's already-resolved wiki page. Not read here —
            the caller has already parsed it — but part of the call contract
            so the assembly seam takes a COMPLETE resolved read, and so a
            uid disagreement between the page and the record it was joined to
            can be reported against a concrete file.
        page_frontmatter: That page's parsed frontmatter, likewise already in
            the caller's hand. Consulted only for the uid cross-check.
        record_meta: The matched excluded record's frontmatter, or ``None``
            when no record matched — which is not an error: the entity simply
            has no excluded data, and the read returns three empty containers.
        surface_class: The **surface class** (``storage.mapping`` key, e.g.
            ``"pii"``) whose field policy applies — never a page ``type:``.
        config: Resolved ``athenaeum.yaml``, for the
            ``storage.routes`` field rule.
        include_excluded: When ``False``, every non-empty field yields a
            :class:`RedactionMarker` instead of its values.
        usage_classes: Restrict returned values to these usage classes (issue
            athenaeum#866). ``None`` returns every value. Only meaningful with
            *include_excluded* — a redacted read exposes no values to filter.

    Returns:
        ``(fields, redactions, classifications)`` — the three payload pieces
        of an :class:`EntityRead`, with the same four-cell semantics that type
        documents.

    Raises:
        athenaeum.storage.UndeclaredVaultDataError: *include_excluded* is set
            and the installation has undeclared vault data (athenaeum#3170).
    """
    if include_excluded:
        # athenaeum#3170: with undeclared vault data a field the read was never
        # told about cannot be told apart from an absent one, so refuse.
        from athenaeum.storage import require_declared_for_sensitive_read

        require_declared_for_sensitive_read(config)
    if not record_meta:
        return {}, (), {}

    record_uid = str(record_meta.get("uid", "")).strip()
    page_uid = str(page_frontmatter.get("uid", "")).strip() if page_frontmatter else ""
    if record_uid and page_uid and record_uid != page_uid:
        # Never raises: the join is the caller's, and a mismatch is a
        # store-consistency signal, not a reason to deny a read. Loud because
        # returning one entity's excluded values on another's page is the
        # worst failure this module has.
        log.warning(
            "excluded record uid %r does not match page uid %r (%s); "
            "assembling the read as joined by the caller.",
            record_uid,
            page_uid,
            page_path.name,
        )

    wanted_classes = frozenset(usage_classes) if usage_classes is not None else None
    fields: dict[str, list[str]] = {}
    classifications: dict[str, list[ContactClassification]] = {}
    redactions: list[RedactionMarker] = []
    # athenaeum#3158: ``resolve_excluded_fields`` fixes the ORDER candidates are
    # visited in (configured order, or the record's own for an unconfigured
    # class); whether a field is stored on the excluded surface is
    # ``route_for``'s decision. The surface class is already resolved here and
    # every ungated caller (read_entity) joins regardless of ``is_excluded``, so
    # the ``surface_class=`` form -- which applies no gate -- is used.
    from athenaeum.storage import route_for

    for field_name in resolve_excluded_fields(surface_class, config, record_meta):
        if not route_for(
            None, field_name, config=config, record_meta=record_meta, surface_class=surface_class
        ).targets:
            continue
        raw = record_meta.get(field_name)
        if raw is None:
            continue
        values = raw if isinstance(raw, list) else [raw]
        values = [str(v).strip() for v in values if str(v).strip()]
        if not values:
            continue
        if not include_excluded:
            # Count BEFORE class filtering: the marker reports what the record
            # holds for this field, and a caller who asked for no excluded data
            # never named a class to filter by (issue athenaeum#866).
            redactions.append(
                RedactionMarker(field=field_name, value_count=len(values))
            )
            continue
        classified = [classification_for_value(record_meta, value) for value in values]
        if wanted_classes is not None:
            kept = [
                (value, item)
                for value, item in zip(values, classified, strict=True)
                if item.usage_class in wanted_classes
            ]
            if not kept:
                # Every value of this field was filtered out. Drop the field
                # entirely rather than emitting an empty list, so "this field
                # has no value of the class you asked for" and "this field has
                # no value at all" present identically to a caller that must
                # not see the other class — the whole point of the filter.
                continue
            values = [value for value, _ in kept]
            classified = [item for _, item in kept]
        fields[field_name] = values
        classifications[field_name] = classified

    return fields, tuple(redactions), classifications


def _entity_read_from_indexes(
    uid: str,
    *,
    entity_index: EntityIndex,
    contact_records: Mapping[str, Path],
    include_excluded: bool,
    wanted_classes: frozenset[str] | None,
    surface_class: str,
    config: dict[str, Any] | None,
) -> EntityRead | None:
    """Assemble one :class:`EntityRead` from ALREADY-BUILT indexes.

    The shared body of :func:`read_entity` (one uid, indexes built for the
    call) and :func:`read_entities` (N uids, indexes built once) — extracted so
    the two entry points cannot drift in what they return (issue athenaeum#877).
    Both index arguments are read-only here; this function builds neither, and
    so is the only part of the read that is genuinely O(1) per uid.

    *wanted_classes* is the pre-``frozenset``-ed form of ``usage_classes`` —
    normalized once by the caller rather than per uid, which is the same "pay
    it once for the batch" property the indexes have.

    The field/marker work itself is :func:`assemble_excluded_read`'s; this
    function is only the index-shaped half (page lookup, record lookup) that
    a caller holding a resolved page — ``recall`` — must be able to skip.
    """
    page_path = entity_index.get_by_uid(uid)
    if page_path is None:
        return None

    frontmatter, body = parse_frontmatter(_read_page_text(page_path))

    record_path = contact_records.get(str(uid).strip()) if str(uid).strip() else None
    if record_path is None:
        record_meta: dict[str, Any] = {}
    elif include_excluded:
        record_meta = read_bounce_record(record_path)
    else:
        # athenaeum#3486 disposition: a withheld read still needs the record's field
        # names for its redaction markers and its do-not-email state, and no value
        # leaves (``include_excluded`` is False here); read it as the owner.
        with internal_listing():
            record_meta = read_bounce_record(record_path)

    fields, redactions, classifications = assemble_excluded_read(
        page_path,
        frontmatter,
        record_meta,
        surface_class=surface_class,
        config=config,
        include_excluded=include_excluded,
        usage_classes=wanted_classes,
    )
    sections, section_redactions = assemble_record_sections(
        record_meta, include_excluded=include_excluded
    )

    return EntityRead(
        uid=uid,
        page_path=page_path,
        frontmatter=frontmatter,
        body=body,
        contact=fields,
        redactions=redactions,
        contact_included=include_excluded,
        contact_record_path=record_path,
        classifications=classifications,
        validity=assemble_excluded_validity(record_meta, fields),
        sections=sections,
        section_redactions=section_redactions,
        # Populated even when the read is redacted — see `EntityRead`: the mark
        # carries no contact value to withhold. Reads BOTH surfaces (issue
        # athenaeum#960): the page's own frontmatter is already in hand as
        # `frontmatter`, no extra read needed.
        do_not_email=do_not_email_state(record_meta, frontmatter),
    )


@dataclass(frozen=True)
class RecordPlacement:
    """Where :func:`record_placement` says a record is kept.

    Attributes:
        kind: ``ordinary`` (the main store, where the record would go anyway),
            ``vault`` (only the locations in *targets*), ``nowhere`` (the
            record is not written at all) or ``unplaceable`` (the subject could
            not be resolved, so no answer is safe).
        targets: Location names, in order, for ``vault``; empty otherwise.
        reason: Which rule decided, as a short label. Never a value.
    """

    kind: str
    targets: tuple[str, ...] = ()
    reason: str = ""


#: Retention actions that narrow a placement (the full vocabulary is
#: ``erasure.RETENTION_ACTIONS``; the others do not change where a record goes).
_PLACEMENT_REFUSE = "refuse-write"
_PLACEMENT_OFF_CORPUS = "store-off-corpus"


def _placement_for_decision(decision: Any, label: str) -> RecordPlacement | None:
    """A routed decision as a placement, or ``None`` when no rule decided."""
    if decision.targets and decision.sensitive:
        return RecordPlacement("vault", tuple(decision.targets), label)
    if not decision.targets and decision.rule is not None:
        return RecordPlacement("nowhere", (), label)
    return None


def _combine_placements(found: list[RecordPlacement]) -> RecordPlacement | None:
    """The strictest of several placements: any ``nowhere`` wins, else the union."""
    if not found:
        return None
    for item in found:
        if item.kind == "nowhere":
            return item
    targets: list[str] = []
    for item in found:
        for name in item.targets:
            if name not in targets:
                targets.append(name)
    return RecordPlacement("vault", tuple(targets), found[0].reason)


def _apply_retention_action(
    placement: RecordPlacement,
    retention_action: str | None,
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> RecordPlacement:
    """Make *placement* stricter for a retention action; never looser."""
    knowledge_path = store.directory()
    if retention_action is None or placement.kind in ("nowhere", "unplaceable"):
        return placement
    if retention_action == _PLACEMENT_REFUSE:
        return RecordPlacement("nowhere", (), f"retention:{_PLACEMENT_REFUSE}")
    if retention_action == _PLACEMENT_OFF_CORPUS:
        # An ordinary record is in the main store, which is inside the corpus.
        kept = tuple(
            name
            for name in placement.targets
            if not inside_git_repository(target_root(name, config, knowledge_path))
        )
        if not kept:
            return RecordPlacement("nowhere", (), f"retention:{_PLACEMENT_OFF_CORPUS}")
        return RecordPlacement("vault", kept, placement.reason)
    return placement


def record_placement(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    subject_uid: str | None,
    *,
    reader: ContentReader,
    field: str | None = None,
    texts: Iterable[str] = (),
    sensitive: bool = False,
    retention_action: str | None = None,
) -> RecordPlacement:
    """Where an engine-written record about one entity is kept.

    A ledger line, a queue entry or a log about an entity's routed value must
    not end up somewhere the value itself may not be. This applies the entity's
    own field routes to such a record. Steps, first match wins:

    1. No subject, no *field*, no *texts* and not *sensitive*: ``ordinary``.
    2. A subject that does not resolve to exactly one entity: ``unplaceable``.
    3. *field* given: that field's route from :func:`athenaeum.storage.route_for`
       (targets give ``vault``; a rule with no target gives ``nowhere``; no
       rule falls through).
    4. The entity's whole page type, when routed: ``vault`` or ``nowhere``.
    5. Any of *texts* containing a value currently held in a routed field of
       the subject: that field's route. Values are read through
       :func:`read_entity`; no vault is opened directly.
    6. *sensitive*: the page type's primary vault (the first target of the
       first rule for the page type that names one; rules are tried in field
       name order), else ``nowhere``.
    7. Otherwise ``ordinary``.

    *retention_action* only makes the answer stricter: ``refuse-write`` gives
    ``nowhere``; ``store-off-corpus`` keeps only targets outside every git
    working tree, and gives ``nowhere`` when none is left (an ``ordinary``
    record is in the main store, so it gives ``nowhere``). Other actions do not
    change placement.

    Limits:

    * Text quoting a routed value that belongs to a DIFFERENT entity is not
      detected; only the subject's own values are compared.
    * A value that was discarded is not on file, so text containing it is not
      detected.
    * Matching is a case-insensitive substring test on whole values; a value
      that is only partly quoted is not detected.

    **A caller given ``nowhere`` or ``unplaceable`` writes nothing.** This
    helper offers no fallback home, and a caller must not substitute one (the
    main store, a different vault, a log): that is the leak it exists to stop.

    Pure decision apart from the one read of the subject's routed values.
    Configuration is read only through :func:`athenaeum.storage.route_for`.
    """
    text_list = [t for t in texts if isinstance(t, str) and t]
    subject = (subject_uid or "").strip()
    if not subject and field is None and not text_list and not sensitive:
        return RecordPlacement("ordinary", (), "no-subject")
    unplaceable = RecordPlacement("unplaceable", (), "subject-not-one-entity")
    if not subject:
        return unplaceable

    from athenaeum.entity_index_cache import entity_index_for_uid

    try:
        index = entity_index_for_uid(store, subject, reader=reader)
        page_path = index.get_by_uid(subject)
        if page_path is None:
            # A page of a type routed whole to a vault is in no index
            # (athenaeum#3174); it is still exactly one entity.
            page_path = vault_page_path(store, config, subject)
        if page_path is None:
            return unplaceable
        frontmatter, _ = parse_frontmatter(_read_page_text(page_path))
        page_type = str(frontmatter.get("type") or "").strip()
        if not page_type:
            return unplaceable
        surface = surface_class_for_page_class(page_type, config)
        read = read_entity(
            store,
            config,
            subject,
            surface_class=surface,
            include_excluded=True,
            entity_index=index,
            reader=reader,
        )
    except (ValueError, OSError):
        return unplaceable
    if read is None:
        return unplaceable

    def finish(placement: RecordPlacement) -> RecordPlacement:
        return _apply_retention_action(placement, retention_action, config, store)

    if field is not None:
        hit = _placement_for_decision(route_for(page_type, field, config=config), "field-route")
        if hit is not None:
            return finish(hit)

    whole = _placement_for_decision(route_for(page_type, config=config), "page-type-route")
    if whole is not None:
        return finish(whole)

    if text_list:
        lowered = [t.casefold() for t in text_list]
        found: list[RecordPlacement] = []
        for name, values in read.contact.items():
            quoted = any(
                isinstance(v, str) and v.strip() and v.strip().casefold() in t
                for v in values
                for t in lowered
            )
            if not quoted:
                continue
            hit = _placement_for_decision(route_for(page_type, name, config=config), "text-route")
            if hit is not None:
                found.append(hit)
        combined = _combine_placements(found)
        if combined is not None:
            return finish(combined)

    if sensitive:
        names = {*read.contact, *frontmatter, *resolve_excluded_fields(surface, config, None)}
        # A YAML key need not be a string (``1:``, a date); only a string names a field.
        for name in sorted(n for n in names if isinstance(n, str)):
            primary = _placement_for_decision(
                route_for(page_type, name, config=config), "sensitive-primary"
            )
            if primary is not None and primary.kind == "vault":
                return finish(RecordPlacement("vault", primary.targets[:1], "sensitive-primary"))
        return RecordPlacement("nowhere", (), "sensitive-no-vault")

    return finish(RecordPlacement("ordinary", (), "no-rule"))


# ---------------------------------------------------------------------------
# Named sections on an entity's vault record (athenaeum#3179)
# ---------------------------------------------------------------------------

#: The record key holding engine-written entries: ``sections.<section>.<key>``.
RECORD_SECTIONS_FIELD = "sections"

#: Section names the engine may write, declared here and nowhere else, so an
#: unknown name is an error and the status command can list what exists. Each
#: value says what the section is for.
RECORD_SECTIONS: dict[str, str] = {
    "test_section": "Entries used by the tests of the section writer.",
    "withheld_corrections": (
        "A correction value withheld from the ledger and the handoff note, "
        "keyed by correction id."
    ),
    "pending_corrections": (
        "A proposed value of a vault field, held while its correction question "
        "is open (athenaeum#3180)."
    ),
}


class RecordSectionError(ValueError):
    """A section write or delete refused; the message never carries a payload."""


def record_section_names() -> tuple[str, ...]:
    """The registered section names, sorted."""
    return tuple(sorted(RECORD_SECTIONS))


def read_surface_record(
    surface_root: Path, uid: str, *, index: "ExcludedRecordIndex | None" = None
) -> tuple[Path, dict[str, Any], str]:
    """Resolve *uid*'s record under *surface_root* (athenaeum#872, moved from corrections).

    Reached through :func:`resolve_contact_record_for_uid` -- the SAME uid-keyed
    resolution :func:`read_entity` uses -- so a value a writer puts on the
    record is visible to every reader of it.

    Returns ``(path, meta, body)``:

    - an EXISTING record already carrying *uid*, parsed; or
    - a read-through of a legacy ``{uid}.json`` record when no ``.md`` record
      carries the uid but that file exists. *path* is still the canonical
      ``{uid}.md``, so the next write upgrades it; the legacy file is left
      untouched; or
    - the deterministic ``{uid}.md`` path with empty ``meta``/``body`` when
      neither exists (the mint case).

    *index* (athenaeum#3995) is an already-built :class:`ExcludedRecordIndex` over
    *surface_root*, so a caller reading many records pays the surface scan once
    rather than once per call. It resolves the same record the unindexed scan
    does (:func:`_indexed_record_for_uid`); the caller must register every record
    it writes back onto it.
    """
    if index is not None:
        existing_path = _indexed_record_for_uid(index, uid)
    else:
        existing_path = resolve_contact_record_for_uid(surface_root, uid)
    if existing_path is not None:
        meta, body = parse_frontmatter(_read_page_text(existing_path))
        return existing_path, (meta if isinstance(meta, dict) else {}), body

    canonical_path = surface_root / f"{uid}.md"
    legacy_path = surface_root / f"{uid}.json"
    if _present(legacy_path):
        try:
            legacy_raw = json.loads(_read_file_text(legacy_path))
        except (*_STORAGE_ERRORS, ValueError):
            legacy_raw = None
        if isinstance(legacy_raw, dict):
            return canonical_path, legacy_raw, ""

    return canonical_path, {}, ""


def write_surface_record(path: Path, record: dict[str, Any], *, body: str = "") -> None:
    """Write *record* to *path* in the markdown-frontmatter shape every writer on
    the excluded surface uses (athenaeum#872, moved from corrections)."""
    _write_page_text(path, render_frontmatter(record) + "\n" + body)


def _section_checked(section: str) -> str:
    name = str(section or "").strip()
    if name not in RECORD_SECTIONS:
        raise RecordSectionError(
            f"unknown record section {name!r}; registered sections: {list(record_section_names())}"
        )
    return name


def _section_key_checked(key: str) -> str:
    text = str(key or "").strip()
    if not text:
        raise RecordSectionError("a record section key must be a non-empty string")
    return text


def _rule_target_names(
    config: dict[str, Any] | None, page_type: str | None = None
) -> frozenset[str]:
    """Locations a ``storage.routes`` rule names; with *page_type*, only rules that
    apply to that page type (a rule for a sensitivity class applies to any)."""
    return frozenset(
        name
        for rule in configured_routes(config)
        if page_type is None or rule.page_type in (None, page_type)
        for name in rule.to
    )


def _entity_page_type(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    reader: ContentReader,
) -> str | None:
    """The ``type:`` of *uid*'s page, or ``None`` when no page of that uid exists."""
    from athenaeum.entity_index_cache import entity_index_for_uid

    page = entity_index_for_uid(store, uid, reader=reader).get_by_uid(uid)
    if page is None:
        page = vault_page_path(store, config, uid)
    if page is None:
        return None
    try:
        meta, _ = parse_frontmatter(_read_page_text(page))
    except (*_STORAGE_ERRORS, UnicodeDecodeError):
        return ""
    return str(meta.get("type") or "").strip()


def _the_one_target(targets: Iterable[str], action: str) -> str:
    """The single location a record section is kept in; more than one is refused.

    A section lives in one place (athenaeum#3526), so a list naming several is a caller
    still holding the old copy-to-every-location shape: it fails, it never writes the first.
    """
    target_list = list(dict.fromkeys(str(t) for t in targets))
    if not target_list:
        raise RecordSectionError(f"no target given for a record section {action}")
    if len(target_list) > 1:
        raise RecordSectionError(
            f"a record section {action} names one location, got {len(target_list)}: "
            f"{target_list}; a section is kept in one place"
        )
    return target_list[0]


def _in_target(target: str, apply_one: Callable[[str], None], *, action: str = "write") -> None:
    """Run *apply_one* on *target*; any failure raises :class:`StorageTargetError` naming it."""
    try:
        apply_one(target)
    except StorageTargetError:
        raise
    except Exception as exc:
        raise StorageTargetError(target, exc, action=action) from exc


def write_record_section(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    section: str,
    key: str,
    payload: Any,
    *,
    reader: ContentReader,
    targets: Iterable[str],
) -> bool:
    """Store *payload* on *uid*'s record in *targets*, at ``sections.<section>.<key>``.

    *targets* is the one location name, typically from :func:`record_placement`'s
    ``vault`` answer; a list naming several is refused. Rules:

    - *section* must be registered in :data:`RECORD_SECTIONS`.
    - The entity must already exist; this never creates an entity and never
      changes a page.
    - A record is created for an entity that has none only in a location a
      ``storage.routes`` rule names; otherwise the write is refused.
    - The same section, key and payload written twice changes nothing. A failure
      raises :class:`athenaeum.storage.StorageTargetError` naming the location.

    Returns ``True`` when any target changed. Section and key are logged; the
    payload never is, and no error message carries it.
    """
    name = _section_checked(section)
    entry = _section_key_checked(key)
    only = _the_one_target(targets, "write")
    subject = str(uid or "").strip()
    if not subject:
        raise RecordSectionError("a record section write needs the entity uid")
    page_type = _entity_page_type(store, config, subject, reader=reader)
    if page_type is None:
        raise RecordSectionError(f"no entity {subject!r}; a section never creates one")
    named = _rule_target_names(config, page_type)
    changed: list[bool] = []

    def _write_one(target: str) -> None:
        root = storage.location_destination(store, config, location=target).root
        path, meta, body = read_surface_record(root, subject)
        if not _present(path) and target not in named:
            raise RecordSectionError(
                f"no storage rule names target {target!r}; a record is not created there"
            )
        sections = meta.get(RECORD_SECTIONS_FIELD)
        sections = dict(sections) if isinstance(sections, dict) else {}
        held = sections.get(name)
        held = dict(held) if isinstance(held, dict) else {}
        if entry in held and held[entry] == payload and _present(path):
            return
        held[entry] = payload
        sections[name] = held
        merged = dict(meta)
        merged.setdefault("uid", subject)
        merged[RECORD_SECTIONS_FIELD] = sections
        # A payload the record cannot hold and read back as it was is refused
        # before anything is written (and without echoing it).
        try:
            stored: Any = parse_frontmatter(render_frontmatter(merged))[0]
            readable = stored[RECORD_SECTIONS_FIELD][name][entry] == payload
        except Exception:  # noqa: BLE001 — any failure means it cannot be held
            readable = False
        if not readable:
            raise RecordSectionError(
                f"the payload for section {name!r} key {entry!r} cannot be stored on a "
                "record and read back unchanged (use plain strings, numbers, lists and mappings)"
            )
        write_surface_record(path, merged, body=body)
        changed.append(True)
        log.info("record section written: section=%s key=%s target=%s", name, entry, target)

    _in_target(only, _write_one)
    return bool(changed)


def delete_record_section(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    section: str,
    key: str | None = None,
    *,
    targets: Iterable[str],
) -> bool:
    """Remove one entry (*key*) or the whole *section* from *uid*'s record in the one target.

    Idempotent: a target with no such record or entry is left as it is. A
    target whose root is not reachable raises
    :class:`athenaeum.storage.StorageTargetError` naming it. Returns ``True``
    when any target changed.
    """
    name = _section_checked(section)
    entry = _section_key_checked(key) if key is not None else None
    only = _the_one_target(targets, "delete")
    subject = str(uid or "").strip()
    changed: list[bool] = []

    def _delete_one(target: str) -> None:
        root = storage.location_destination(store, config, location=target).root
        if not _is_directory(root):
            raise FileNotFoundError(f"target root of {target!r} is not reachable")
        path, meta, body = read_surface_record(root, subject)
        sections = meta.get(RECORD_SECTIONS_FIELD)
        if not _present(path) or not isinstance(sections, dict) or name not in sections:
            return
        sections = dict(sections)
        held = sections[name]
        if entry is None:
            del sections[name]
        else:
            if not isinstance(held, dict) or entry not in held:
                return
            held = {k: v for k, v in held.items() if k != entry}
            if held:
                sections[name] = held
            else:
                del sections[name]
        merged = dict(meta)
        if sections:
            merged[RECORD_SECTIONS_FIELD] = sections
        else:
            merged.pop(RECORD_SECTIONS_FIELD, None)
        write_surface_record(path, merged, body=body)
        changed.append(True)
        log.info(
            "record section removed: section=%s key=%s target=%s",
            name,
            entry if entry is not None else "*",
            target,
        )

    _in_target(only, _delete_one, action="delete")
    return bool(changed)


def assemble_record_sections(
    record_meta: Mapping[str, Any] | None, *, include_excluded: bool
) -> tuple[dict[str, dict[str, Any]], tuple[RedactionMarker, ...]]:
    """``(sections, redactions)`` from a record's frontmatter, gated by the read flag.

    With the flag: the entries, ``{section: {key: payload}}``. Without it: one
    marker per non-empty section (``field`` is ``sections.<name>``,
    ``value_count`` the number of entries), never a key or a payload.
    """
    raw = record_meta.get(RECORD_SECTIONS_FIELD) if record_meta else None
    if not isinstance(raw, dict):
        return {}, ()
    sections: dict[str, dict[str, Any]] = {}
    markers: list[RedactionMarker] = []
    for name, entries in raw.items():
        if not isinstance(entries, dict) or not entries:
            continue
        if include_excluded:
            sections[str(name)] = {str(k): v for k, v in entries.items()}
        else:
            markers.append(RedactionMarker(field=f"sections.{name}", value_count=len(entries)))
    return sections, tuple(markers)


def entity_read_by_uid(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    reader: ContentReader,
    include_excluded: bool,
    vault_read_allowed: Callable[[str], bool] | None = None,
) -> EntityRead | None:
    """:func:`read_entity` for *uid* without the caller naming the surface class.

    Finds the page (wiki index, else a vault page), takes its ``type:``, maps it
    to its surface class and reads with *include_excluded*. ``None`` when the uid
    resolves to no page or the read fails.

    *vault_read_allowed* is the per-vault read check of a served request
    (athenaeum#3220, the same check ``read_entity`` applies): with
    *include_excluded*, the vault the read would open is asked first -- the
    page's own vault for a whole vault page, else the surface class's location
    -- and a refusal returns ``None`` before anything is read from it.
    ``None`` (a stdio server, the command line) leaves the flag alone to decide.
    """
    knowledge_path = store.directory()
    from athenaeum.entity_index_cache import entity_index_for_uid

    subject = str(uid or "").strip()
    if not subject:
        return None
    try:
        index = entity_index_for_uid(store, subject, reader=reader)
        page_path = index.get_by_uid(subject) or vault_page_path(store, config, subject)
        if page_path is None:
            return None
        frontmatter, _ = parse_frontmatter(_read_page_text(page_path))
        surface = surface_class_for_page_class(str(frontmatter.get("type") or "").strip(), config)
        if include_excluded and vault_read_allowed is not None:
            vault = vault_for_path(page_path, config, knowledge_path)
            if vault is not None:
                permitted = vault_read_allowed(vault)
            else:
                permitted = surface_read_permitted(vault_read_allowed, surface, config)
            if not permitted:
                return None
        return read_entity(
            store,
            config,
            subject,
            surface_class=surface,
            include_excluded=include_excluded,
            entity_index=index,
            reader=reader,
        )
    except (ValueError, OSError):
        return None


def read_entity(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    reader: ContentReader,
    surface_class: str,
    include_excluded: bool = False,
    usage_classes: Collection[str] | None = None,
    excluded_index: "ExcludedRecordIndex | None" = None,
    entity_index: EntityIndex | None = None,
    cache_dir: Path | None = None,
    contacts_withheld: bool = False,
    find_vault_record: "RecordFinder | None" = None,
) -> EntityRead | None:
    """Read one entity's wiki page, with excluded data gated by *include_excluded*.

    With *contacts_withheld* the caller has no right to the records behind the entity
    (athenaeum#4229): no record is looked up or opened, so the result, the work done
    and the rows written are the same whether or not there is one. A do-not-email mark
    is then the page's own (the librarian copies a record's mark onto its page).

    The entity-class-generic form of the person-shaped read that preceded it
    (issue athenaeum#883; the ``read_person`` wrapper itself was removed in
    athenaeum#888 once every known consumer had migrated). It resolves an
    entity of ANY wiki ``type:`` through :class:`~athenaeum.models.EntityIndex`
    (which has always indexed every type by uid, not just persons) and joins
    it to the excluded record for *surface_class* — so the read that was
    person-shaped by accident of how it was built now works for any class the
    operator has routed to an excluded surface.

    Semantics are the former person-shaped read's, unchanged, with two
    generalizations: the surface is *surface_class*'s rather than always
    ``pii``'s, and which frontmatter fields count as data comes from
    :func:`resolve_excluded_fields`'s per-class policy rather than the fixed
    :data:`CONTACT_DATA_FIELDS` allowlist. The four inclusion/record cells, the
    :class:`RedactionMarker` per withheld non-empty field, and the co-indexed
    ``classifications`` map are all identical — see :class:`EntityRead`.

    The co-indexed ``classifications`` map inherits
    :func:`classification_for_value`'s orphan filter (issue athenaeum#2196):
    a stale ``contact_classification`` entry for an identifier this entity's
    record does not itself list never surfaces here, even if a later write
    adds a DIFFERENT value this entity does list.

    Args:
        store: The store of the knowledge base.
        config: Resolved ``athenaeum.yaml``.
        uid: The entity's durable identifier.
        surface_class: The **surface class** (``storage.mapping`` key) whose
            excluded surface this entity's record lives on — NOT the page's
            ``type:``. A ``type: person`` page's record lives on the ``pii``
            surface, which is why the two names cannot be collapsed. This
            function is told the surface class and never guesses; mapping a
            page class onto one is issue athenaeum#885's job. Required, with no
            default: a generic read that quietly fell back to ``pii`` would
            join an entity of any class to the person surface and report the
            result as authoritative.
        include_excluded: Inclusion flag, default ``False``. Who may set it
            remains the deferred athenaeum#864 question — this function neither
            widens nor narrows it.
        usage_classes: Restrict returned values to these usage classes
            (issue athenaeum#866), exactly as the former person-shaped read.
        excluded_index: An already-built :class:`ExcludedRecordIndex` over
            *surface_class*'s surface (issue athenaeum#1124), for a caller
            resolving several uids on the ambiguous-handle branch — each
            call otherwise pays :func:`resolve_contact_record_for_uid`'s full
            :func:`iter_contact_records` scan on its own (97.8% of one
            profiled call; see the issue). When supplied, its
            :meth:`~ExcludedRecordIndex.by_uid` replaces that scan; the
            caller is responsible for building it over the SAME
            *surface_class* root (:func:`excluded_surface_root`) this call
            would otherwise resolve — a mismatched surface is not detected
            here (unlike :func:`athenaeum.identity_resolution._assemble_contact_values`,
            which can compare roots because it also computes them; this
            function is simply told the index to use). ``None`` (the
            default, and every pre-athenaeum#1124 caller) resolves the
            single uid itself, exactly as before. **Staleness
            (athenaeum#850):** valid only for a read-only window —
            :func:`mark_bounced` mints records and merges identifiers onto
            existing ones, so a caller interleaving bounce writes with reads
            in the same process must rebuild or invalidate this index at
            that boundary.
        entity_index: An already-built
            :class:`~athenaeum.models.EntityIndex` over the compiled wiki,
            for the same batch-of-uids reason. ``None`` (the default) builds
            one per call. Prefer :func:`read_entities` when resolving many
            uids at once — it builds both indexes for the whole batch
            without the caller assembling them by hand; these parameters
            exist for a caller (like the ambiguous-handle branch, which
            calls this once per candidate uid rather than once for all of
            them) that cannot restructure itself into a single
            :func:`read_entities` call but can still hold one pair of
            indexes across those calls.
        cache_dir: The athenaeum cache dir (issue athenaeum#2181). Used ONLY
            when *entity_index* is not supplied: *uid* is then located via
            :func:`athenaeum.entity_index_cache.entity_index_for_uid` — the
            filename fast path, then the persisted cache — instead of a full
            :class:`~athenaeum.models.EntityIndex` scan. ``None`` (the
            default, and every pre-athenaeum#2181 caller) keeps the full scan.
        find_vault_record: How a whole page held in a vault is found; see
            :func:`vault_page_path`.

    Returns:
        An :class:`EntityRead`, or ``None`` when *uid* resolves to no wiki
        page — the only ``None`` case. An entity with no excluded record is
        NOT one: the page is returned with empty data and no markers.

    Cost:
        With neither *excluded_index* nor *entity_index* supplied, builds
        both O(corpus) indexes per call, as the former person-shaped read
        always has (~28s against the live 16,928-page store, of which 25.2s
        is ``EntityIndex``). **Resolving more than one uid: use
        :func:`read_entities`, or hold prepared indexes across repeated
        calls via the parameters above.** A caller that already HAS the page
        and its frontmatter — ``recall`` — should call
        :func:`assemble_excluded_read` directly and build no index at all.

    Raises:
        athenaeum.storage.UndeclaredVaultDataError: *include_excluded* is set
            and the installation has undeclared vault data (athenaeum#3170).
    """
    if contacts_withheld:
        include_excluded = False
        excluded_index = None
    if include_excluded:
        # athenaeum#3170: with undeclared vault data a field the read was never
        # told about cannot be told apart from an absent one, so refuse.
        from athenaeum.storage import require_declared_for_sensitive_read

        require_declared_for_sensitive_read(config)
    if entity_index is None:
        from athenaeum.entity_index_cache import entity_index_for_uid
        from athenaeum.storage import is_excluded

        entity_index = entity_index_for_uid(
            store,
            uid,
            cache_dir=cache_dir,
            reader=reader,
            every_page=not is_excluded(surface_class, config),
        )
    record_path = None
    stale = False
    others: list[Path] = []
    if excluded_index is not None:
        # athenaeum#4229: the index is a cache; the record it names is read again and
        # its uid compared, and a candidate that carries another uid sends the read
        # to the records themselves.
        record_path = _indexed_record_for_uid(excluded_index, uid)
        if record_path is None and _normalize_frontmatter_uid(uid):
            with internal_listing():  # whether the index named any record at all
                stale = bool(excluded_index.all_by_uid(_normalize_frontmatter_uid(uid)))
    if (excluded_index is None or stale) and not contacts_withheld:
        contacts_root = storage.records_root_for_read(
            store, config, surface_class=surface_class
        )
        # Single lookup: resolve just this uid rather than indexing the whole
        # surface. Same one-scan cost, but it warns only about a collision on
        # the uid actually asked for — the batch builder's corpus-wide
        # warning would be noise in a one-uid read.
        from athenaeum.storage import is_excluded

        if is_excluded(surface_class, config):
            record_path = resolve_contact_record_for_uid(contacts_root, uid)
        else:
            # The records are the pages themselves, so the one that could be this
            # uid's is the page already found: reading the rest of the wiki to
            # find it again costs a parse of every page.
            pages = [
                p for p in entity_index.pages_by_uid(uid) if contacts_root in p.parents
            ]
            if pages:
                record_path, others = pages[0], pages[1:]
            if others:
                log.warning(
                    "uid %r resolves to %d contact records; annotating the first "
                    "(%s). See resolve_contact_record's docstring for the same "
                    "shared-value posture.",
                    _normalize_frontmatter_uid(uid),
                    len(pages),
                    pages[0].name,
                )
    contact_records = {} if record_path is None else {str(uid).strip(): record_path}
    read = _entity_read_from_indexes(
        uid,
        entity_index=entity_index,
        contact_records=contact_records,
        include_excluded=include_excluded,
        wanted_classes=frozenset(usage_classes) if usage_classes is not None else None,
        surface_class=surface_class,
        config=config,
    )
    if read is None:
        return _vault_page_read(uid, store, include_excluded, config, find_vault_record)
    if contacts_withheld:
        return replace(
            read,
            redactions=(),
            contact_record_path=None,
            classifications={},
            validity={},
            sections={},
            section_redactions=(),
            do_not_email=do_not_email_state(None, read.frontmatter),
        )
    # A second page under the same uid may carry the do-not-email mark.
    for other in others:
        if read.do_not_email.marked:
            break
        with internal_listing():
            mark = do_not_email_state(read_bounce_record(other))
        if mark.marked:
            read = replace(read, do_not_email=mark)
    return read


#: ``(location, uid) -> the first record with that uid``: how a whole vault page is found.
RecordFinder = Callable[[Path, str], "Path | None"]


def vault_page_path(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    find_record: RecordFinder | None = None,
) -> Path | None:
    """The file of the whole vault page with *uid*, else ``None`` (athenaeum#3174).

    Looks in every vault a ``storage.routes`` rule sends whole pages to, and
    accepts a file only when its own ``type:`` is routed to THAT vault. Keyed
    on the page's type, never on a surface class: a type's surface class can
    differ from the type itself (``person`` is on ``pii``), and the rule names
    the type. With no such rule nothing is scanned. *find_record* finds
    the file in one vault; by default every file there is parsed. A caller with a cache
    dir passes :func:`athenaeum.contact_index_cache.record_for_uid` (athenaeum#4295).
    """
    knowledge_path = store.directory()
    for vault, root in vault_page_roots(config, knowledge_path).items():
        with internal_listing():  # whether a file there carries the uid, not a value
            path = (find_record or resolve_contact_record_for_uid)(root, uid)
        if path is None:
            continue
        try:
            meta, _ = parse_frontmatter(_read_page_text(path))
        except (*_STORAGE_ERRORS, UnicodeDecodeError):
            continue
        if vault_route_for_page_type(str(meta.get("type") or ""), config) == vault:
            return path
    return None


class VaultPageHolder(NamedTuple):
    """The vault holding a whole page: its name, ``None`` when no vault route names it."""

    vault: str | None


def vault_page_holder(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uid: str,
    *,
    find_record: RecordFinder | None = None,
) -> VaultPageHolder | None:
    """Whether a whole vault page with *uid* exists, and which vault holds it (athenaeum#3664).

    The answer a served read needs to ask the vault's grant before it opens the page,
    without the caller naming the page's file. ``None`` when no vault holds the uid.
    """
    page = vault_page_path(store, config, uid, find_record=find_record)
    if page is None:
        return None
    return VaultPageHolder(storage.vault_of_page(store, config, page))


def _vault_page_read(
    uid: str,
    store: storage.StorageFacade,
    include_excluded: bool,
    config: dict[str, Any] | None,
    find_record: RecordFinder | None = None,
) -> EntityRead | None:
    """The read of a whole page held in a vault (athenaeum#3174).

    Only for a page type a ``storage.routes`` rule sends whole to a vault
    (:func:`vault_page_path`); any other uid with no wiki page stays "not
    found". With *include_excluded* the page's frontmatter and body are
    returned; without it the result says the page exists and is withheld, and
    carries no field value, no body and not the page's file name.
    """
    page_path = vault_page_path(store, config, uid, find_record=find_record)
    if page_path is None:
        return None
    if not include_excluded:
        return EntityRead(
            uid=uid,
            page_path=page_path.parent,
            frontmatter={},
            body="",
            contact={},
            redactions=(),
            contact_included=False,
            contact_record_path=None,
            withheld=True,
        )
    frontmatter, body = parse_frontmatter(_read_page_text(page_path))
    return EntityRead(
        uid=uid,
        page_path=page_path,
        frontmatter=frontmatter,
        body=body,
        contact={},
        redactions=(),
        contact_included=True,
        contact_record_path=page_path,
    )


class ExcludedSurfaceUnavailable(RuntimeError):
    """The excluded surface could not be read — raised by the FAIL-CLOSED read path.

    The failure mode this exists to prevent (issue athenaeum#851): a store that
    cannot be reached returning an empty result, which a consumer reasonably
    reads as "nothing suppressed" and acts on by sending. **A false skip is
    recoverable by a human; a false send is not.** So the read path for
    suppression facts raises rather than answering emptily.

    Note the asymmetry with :func:`iter_contact_records`, which returns ``[]``
    for a missing root and does NOT raise. That is correct for its callers —
    :func:`mark_bounced` MINTS the first record on a surface that does not
    exist yet, and a write path that refused to start on an empty store could
    never bootstrap one. Reading and writing genuinely want opposite defaults
    here, which is why this contract lives on the read entry point rather than
    being pushed down into the shared scan.
    """


@dataclass(frozen=True)
class IdentifierFacts:
    """Everything the excluded surface knows about ONE contact value.

    The per-identifier result of :func:`read_identifier_facts` (issue
    athenaeum#851). It is a FACTS record, not a verdict: there is deliberately
    no ``suppressed`` / ``may_email`` / ``eligible`` field on it, because
    whether a value may be used for outreach is the consumer's policy, not
    athenaeum's. See the module note on eligibility.

    ``known`` is the load-bearing field, and it is stated POSITIVELY rather
    than left to be inferred from empty containers. "We have never heard of
    this address" and "we know this address and hold no mark against it" are
    different answers with different consequences, and a consumer that infers
    a stranger from an absence silently treats strangers as safe — the exact
    conflation athenaeum#851 (and any consumer that joins on it) exists to
    make impossible. When ``known`` is ``False`` every other fact field is
    ``None``/unset, and that is not an answer of "nothing against them".

    ``ambiguous`` marks an address listed by MORE THAN ONE record — legitimate
    (a shared family or role address) but not resolvable to a single person.
    The facts returned are the FIRST matching record's, matching
    :meth:`ExcludedRecordIndex.by_identifier`'s first-wins posture; the flag is
    what lets a caller that must not guess (identity resolution) refuse, while
    a caller that only needs deliverability proceeds.
    """

    identifier: str
    known: bool
    uid: str | None = None
    record_path: Path | None = None
    classification: ContactClassification | None = None
    validity: IdentifierValidity | None = None
    do_not_email: DoNotEmailState = dataclass_field(
        default_factory=lambda: DoNotEmailState(marked=False)
    )
    ambiguous: bool = False

    def to_dict(self) -> dict[str, Any]:
        """JSON-serializable shape; ``None`` facts stay ``None`` (see ``known``)."""
        return {
            "identifier": self.identifier,
            "known": self.known,
            "uid": self.uid,
            "record_path": (
                str(self.record_path) if self.record_path is not None else None
            ),
            "classification": (
                self.classification.to_dict()
                if self.classification is not None
                else None
            ),
            "validity": self.validity.to_dict() if self.validity is not None else None,
            "do_not_email": self.do_not_email.to_dict(),
            "ambiguous": self.ambiguous,
        }


class _UidPageLocator:
    """Per-uid page lookup for a batch read (:func:`read_identifier_facts`, issue athenaeum#2181).

    Different identifiers in the same batch can resolve to different uids, so
    (unlike the single-uid readers) this cannot hand back one fixed index —
    it tries the filename fast path on every uid, and builds at most ONE
    fallback :class:`~athenaeum.models.EntityIndex` for the whole batch, the
    first time a uid's fast path is not conclusive, reused for every later
    uid exactly as the pre-athenaeum#2181 per-batch index was. With
    *cache_dir* ``None`` this never calls the fast path at all and behaves
    exactly like holding a single eagerly-built :class:`EntityIndex`.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        cache_dir: Path | None,
        reader: ContentReader,
        *,
        location: str | None = None,
    ) -> None:
        self._store = store
        self._location = location
        self._cache_dir = cache_dir
        self._reader = reader
        self._entity_index: EntityIndex | None = None

    def locate(self, uid: str) -> Path | None:
        if self._entity_index is not None:
            return self._entity_index.get_by_uid(uid)
        from athenaeum.entity_index_cache import load_entity_index as load_cached_entity_index
        from athenaeum.entity_index_cache import page_by_uid_filename

        if self._cache_dir is not None:
            fast = page_by_uid_filename(
                self._store, uid, reader=self._reader, location=self._location
            )
            if fast is not None:
                return fast
            self._entity_index = load_cached_entity_index(
                self._store, self._cache_dir, reader=self._reader, location=self._location
            )
        else:
            self._entity_index = load_entity_index(
                self._store,
                reader=self._reader,
                location=self._location,
            )
        return self._entity_index.get_by_uid(uid)


def read_identifier_facts(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    identifiers: Iterable[str],
    *,
    reader: ContentReader,
    surface_class: str = PII_ENTITY_CLASS,
    as_of: date | None = None,
    index: "ExcludedRecordIndex | None" = None,
    cache_dir: Path | None = None,
) -> Iterator[tuple[str, IdentifierFacts]]:
    """Read the excluded surface's facts for MANY addresses, on ONE corpus scan.

    The bulk read issue athenaeum#851 needs, in the shape of
    :func:`read_entities` — the by-ADDRESS sibling of that by-uid batch. A
    campaign evaluating ~16.9k contacts calls this once and pays the O(corpus)
    scan once; the per-identifier work is a dict lookup plus reading that
    record's own file.

    It is built on :class:`ExcludedRecordIndex` (athenaeum#883), which already
    indexes a surface by uid AND by address in a single
    :func:`iter_contact_records` pass — deliberately NOT a second index, so
    there is one definition of how an address resolves to a record and the two
    cannot drift.

    **This returns facts and no verdict.** There is no eligibility predicate
    here and none is coming: athenaeum states what it knows and how it knows
    it; the consumer decides what to do about it. See the module note.

    **Fail-closed** (the athenaeum#851 AC): a surface root that does not exist,
    is not a directory, or cannot be listed raises
    :class:`ExcludedSurfaceUnavailable` rather than yielding
    ``known=False`` for every identifier — which is indistinguishable from a
    clean store in which nobody is suppressed, and would be acted on by
    sending. The check runs ONCE, on the first identifier pulled, alongside the
    index build.

    Args:
        store: The store of the knowledge base. The
            caller supplies this and never constructs a surface path — the
            two-path invariant (``docs/design/one-way-in-one-way-out.md`` §3), which
            is why this is an entry point rather than an exported index.
        config: Resolved ``athenaeum.yaml``.
        identifiers: The addresses to look up. Consumed lazily.
        surface_class: The **surface class** whose excluded surface holds these
            records; defaults to :data:`PII_ENTITY_CLASS`, the only surface
            that carries contact values today.
        as_of: Evaluate every valid-time close as of this date (default:
            today), so a campaign can ask "was this closed when the segment was
            cut" rather than only "is it closed now".
        index: An already-built :class:`ExcludedRecordIndex` to resolve
            through — for a caller interleaving reads with
            :func:`mark_bounced` writes on the same batch, so both see one
            index and one scan.
        cache_dir: The athenaeum cache dir (issue athenaeum#2181). Given, each
            resolved uid's wiki page is located via the filename fast path
            first, falling back to at most one persisted-cache
            :class:`~athenaeum.models.EntityIndex` for the whole batch
            (:class:`_UidPageLocator`) instead of one eagerly-built full
            scan. ``None`` (the default, and every pre-athenaeum#2181 caller)
            keeps the eager full scan, byte-identical to before.

    Each yielded fact's ``do_not_email`` reads BOTH surfaces (issue
    athenaeum#960): the excluded record AND, when the record carries a
    ``uid``, that uid's wiki page — the surface every live mark actually
    lives on. Resolving uid to page needs
    :class:`~athenaeum.models.EntityIndex`, built lazily on the first
    identifier that resolves to a record (same "pay once for the batch, pay
    nothing for an empty one" posture as the excluded-surface index above,
    and the same index :func:`read_entities` already builds once per batch).

    Yields:
        ``(identifier, IdentifierFacts)`` pairs in the order *identifiers*
        supplies them. Pairs (not a bare sequence) so a caller always knows
        which address a result belongs to; input order (not a dict) so
        duplicates are neither collapsed nor reordered. EVERY identifier
        yields a pair — an unknown address yields ``known=False``, never a
        skipped entry, because a silently missing row is exactly the absence a
        consumer would misread.

    Raises:
        ExcludedSurfaceUnavailable: The surface could not be read. Never
            swallowed, never downgraded to an empty answer.
    """
    resolved_index = index
    entity_index: EntityIndex | None = None
    locator: _UidPageLocator | None = None
    for identifier in identifiers:
        if resolved_index is None:
            # Built on the FIRST identifier, not at call time, exactly as
            # `read_entities` builds its indexes: a caller whose candidate list
            # came back empty pays nothing rather than a full O(corpus) pass to
            # read zero facts. The fail-closed check rides along for the same
            # reason — an empty batch asks the store nothing, so it has nothing
            # to be wrong about.
            contacts_root = storage.records_root_for_read(
                store, config, surface_class=surface_class
            )
            _require_readable_surface(contacts_root, surface_class)
            resolved_index = ExcludedRecordIndex(contacts_root)
        if cache_dir is None:
            # Unchanged from before athenaeum#2181: eagerly built on the first
            # iteration (same lazy-on-first-use posture as `resolved_index`
            # above, and the same index `read_entities` builds once per
            # batch — never rebuilt per identifier).
            if entity_index is None:
                entity_index = load_entity_index(store, reader=reader)
            locate = entity_index.get_by_uid
        else:
            # Opted in: per-uid filename fast path first, falling back to at
            # most one shared cache-backed index for the rest of the batch.
            if locator is None:
                locator = _UidPageLocator(store, cache_dir, reader)
            locate = locator.locate
        yield (
            identifier,
            _facts_for_identifier(identifier, resolved_index, as_of, locate=locate),
        )


def _require_readable_surface(contacts_root: Path, surface_class: str) -> None:
    """Raise :class:`ExcludedSurfaceUnavailable` unless *contacts_root* is listable.

    Deliberately probes with an actual directory listing rather than only
    :meth:`~pathlib.Path.is_dir`: a surface that exists but cannot be read
    (permissions, an unmounted volume that still has a mount point, a
    decryption layer that is not up) is precisely the "unreachable store" the
    fail-closed contract is about, and ``is_dir()`` returns ``True`` for it.
    """
    try:
        probed = _local.probe(contacts_root, listable=True)
    except OSError as exc:
        raise ExcludedSurfaceUnavailable(
            f"excluded surface for {surface_class!r} at {contacts_root} could "
            f"not be listed: {exc}. Refusing to report 'nothing recorded' for "
            "a store that was never read."
        ) from exc
    if not probed.is_dir:
        raise ExcludedSurfaceUnavailable(
            f"excluded surface for {surface_class!r} is not readable at "
            f"{contacts_root} (no such directory). Refusing to report "
            "'nothing recorded' for a store that was never read — a false "
            "skip is recoverable, a false send is not."
        )
    if not probed.listable:
        raise ExcludedSurfaceUnavailable(
            f"excluded surface for {surface_class!r} at {contacts_root} could "
            "not be listed (permission denied or unreadable). Refusing to report "
            "'nothing recorded' for a store that was never read."
        )


def _facts_for_identifier(
    identifier: str,
    index: "ExcludedRecordIndex",
    as_of: date | None,
    *,
    locate: "Callable[[str], Path | None] | None" = None,
) -> IdentifierFacts:
    """Assemble one :class:`IdentifierFacts` from an ALREADY-BUILT index.

    The per-identifier half of :func:`read_identifier_facts`, extracted for the
    same reason :func:`_entity_read_from_indexes` was: it is the only genuinely
    O(1)-per-key part of the read, and keeping it separate makes the one-scan
    property visible rather than buried in a loop.

    *locate*, when supplied, resolves the matched record's ``uid`` back to its
    wiki page (issue athenaeum#960) so ``do_not_email`` can read that surface
    too — ``None`` (the default, and every pre-existing caller) skips the
    resolution and reads only the excluded-record surface, exactly as issue
    athenaeum#851 shipped. A plain callable (:meth:`EntityIndex.get_by_uid` or
    :meth:`_UidPageLocator.locate`, issue athenaeum#2181) rather than an index
    object, since the caller may be resolving each uid through either one.
    """
    matches = index.all_by_identifier(identifier)
    if not matches:
        # Stated, not inferred: `known=False` with every fact field unset. This
        # is NOT "no marks against them".
        return IdentifierFacts(identifier=identifier, known=False)
    record_path = matches[0]
    meta = read_bounce_record(record_path)
    uid = str(meta.get("uid", "")).strip() or None
    page_frontmatter: dict[str, Any] | None = None
    if uid is not None and locate is not None:
        page_path = locate(uid)
        if page_path is not None:
            page_frontmatter = read_bounce_record(page_path)
    return IdentifierFacts(
        identifier=identifier,
        known=True,
        uid=uid,
        record_path=record_path,
        classification=classification_for_value(meta, identifier),
        validity=validity_for_value(meta, identifier, as_of),
        do_not_email=do_not_email_state(meta, page_frontmatter),
        ambiguous=len(matches) > 1,
    )


def read_entities(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    uids: Iterable[str],
    *,
    reader: ContentReader,
    surface_class: str,
    include_excluded: bool = False,
    usage_classes: Collection[str] | None = None,
) -> Iterator[tuple[str, EntityRead | None]]:
    """Read MANY entities, paying each O(corpus) scan once (issues athenaeum#877/#883).

    The batch counterpart to :func:`read_entity` (the primitive the removed
    ``read_people`` wrapper was built over — see athenaeum#888). Every yielded
    :class:`EntityRead` is exactly what :func:`read_entity` would have returned
    for that uid — the batch differs ONLY in what it costs.

    Both O(corpus) indexes (the wiki :class:`~athenaeum.models.EntityIndex` and
    the surface's ``uid -> record`` mapping) are built exactly ONCE for the
    whole batch, lazily on the FIRST uid rather than at call time — so an empty
    batch costs nothing rather than one full pass to read zero entities. The
    stream is lazy for the same reason it always was: an
    :class:`EntityRead` carries the entity's full page body, so materializing
    thousands at once would hold much of the corpus in memory at peak.

    Yields:
        ``(uid, EntityRead | None)`` pairs in the order *uids* supplies them —
        ``None`` for a uid resolving to no wiki page. Pairs (not a bare
        sequence) so a caller always knows WHICH uid a result belongs to;
        input order (not a dict) so duplicate uids are neither collapsed nor
        reordered.

    The two-path invariant is preserved (``docs/design/one-way-in-one-way-out.md``
    §3): the caller supplies uids and flags, and THIS function resolves the
    surface root and the records within it. A caller still never constructs a
    surface path — which is what made a batch entry point the right fix rather
    than exporting the index for callers to scan themselves.

    Raises:
        athenaeum.storage.UndeclaredVaultDataError: *include_excluded* is set
            and the installation has undeclared vault data (athenaeum#3170),
            on the first item.
    """
    if include_excluded:
        from athenaeum.storage import require_declared_for_sensitive_read

        require_declared_for_sensitive_read(config)
    wanted_classes = frozenset(usage_classes) if usage_classes is not None else None
    entity_index: EntityIndex | None = None
    contact_records: Mapping[str, Path] = {}
    for uid in uids:
        if entity_index is None:
            # Built on the FIRST uid, not at call time: a caller whose
            # candidate list came back empty (a quiet week for the weekly
            # enrichment job) then pays nothing at all rather than a full
            # O(corpus) pass to read zero entities.
            entity_index = load_entity_index(
                store, reader=reader
            )
            contact_records = build_contact_record_uid_index(
                storage.records_root_for_read(store, config, surface_class=surface_class)
            )
        yield (
            uid,
            _entity_read_from_indexes(
                uid,
                entity_index=entity_index,
                contact_records=contact_records,
                include_excluded=include_excluded,
                wanted_classes=wanted_classes,
                surface_class=surface_class,
                config=config,
            ),
        )


__all__ = [
    "PII_ENTITY_CLASS",
    "PII_FLAG",
    "BUILTIN_CONTACT_FIELDS",
    "CONTACT_FRONTMATTER_FIELDS",
    "DURABLE_IDENTIFIER_FIELDS",
    "NAME_FIELDS",
    "name_field_pii_values",
    "ROLE_LOCALPARTS",
    "derive_display_name_from_email",
    "OBSERVATION_LOG_VERSION",
    "OBSERVATION_LOG_FILENAME",
    "SUPERSESSION_LOG_FILENAME",
    "Observation",
    "Supersession",
    "contacts_surface_root",
    "is_pii_class_excluded",
    "is_pii_flagged",
    "find_inline_emails",
    "find_inline_phones",
    "mask_contact_address",
    "SERVICE_ADDRESS_DOMAINS",
    "SERVICE_ADDRESSES",
    "is_service_address",
    "CorpusPiiFinding",
    "DEFAULT_PII_SCAN_EXCLUDE_FILENAMES",
    "resolve_pii_scan_exclude_filenames",
    "scan_excluded_by_name",
    "iter_corpus_files",
    "scan_corpus_pii",
    "default_observation_log_path",
    "default_supersession_log_path",
    "build_observation_record",
    "build_supersession_record",
    "append_observation",
    "append_supersession",
    "read_observations",
    "read_supersessions",
    "fold_observations",
    "resolve_identifier",
    "HardBounceFact",
    "find_hard_bounce_code",
    "detect_hard_bounce_fact",
    "BounceVerdictFact",
    "VERIFIED_NON_RFC_BOUNCE_VERDICTS",
    "find_bare_smtp_5xx_code",
    "find_verified_bounce_verdict_token",
    "detect_bounce_verdict_fact",
    "default_bounce_record_path",
    "read_bounce_record",
    "is_bounced",
    "mark_bounced",
    "CONTACT_IDENTIFIER_FIELDS",
    "IDENTIFIER_VALIDITY_FIELD",
    "FOLDED_INTO_FIELD",
    "normalize_identifier",
    "identifiers_on_record",
    "record_lists_identifier",
    "iter_contact_records",
    "resolve_contact_record",
    "resolve_contact_records",
    "uid_on_record",
    "identifier_validity_entries",
    "is_bounced_identifier",
    "OrphanedBounceMark",
    "BounceFoldReport",
    "find_orphaned_bounce_marks",
    "fold_orphaned_bounce_marks",
    "CONTACT_DATA_FIELDS",
    "EXCLUDED_RECORD_BOOKKEEPING_FIELDS",
    "ExcludedRecordIndex",
    "excluded_surface_root",
    "resolve_excluded_fields",
    "assemble_excluded_read",
    "resolve_contact_record_for_uid",
    "build_contact_record_uid_index",
    "RedactionMarker",
    "EntityRead",
    "read_entity",
    "VaultPageHolder",
    "vault_page_holder",
    "vault_page_path",
    "RecordPlacement",
    "record_placement",
    "RECORD_SECTIONS",
    "RECORD_SECTIONS_FIELD",
    "RecordSectionError",
    "record_section_names",
    "read_surface_record",
    "write_surface_record",
    "write_record_section",
    "delete_record_section",
    "assemble_record_sections",
    "entity_read_by_uid",
    "read_entities",
    "CONTACT_CLASSIFICATION_FIELD",
    "USAGE_CLASS_OBSERVED",
    "USAGE_CLASS_PROVIDER",
    "USAGE_CLASS_UNCLASSIFIED",
    "USAGE_CLASSES",
    "OUTREACH_ELIGIBLE_CLASSES",
    "ContactClassification",
    "contact_classification_entries",
    "classification_for_value",
    "is_outreach_eligible",
    "classify_contact_value",
    "IDENTIFIER_RELATION_FIELD",
    "IDENTIFIER_RELATIONS",
    "RECORDABLE_CONTACT_FIELDS",
    "record_contact_value",
    "PLACEMENT_FILED",
    "PLACEMENT_PARKED",
    "PLACEMENT_MERGE_PROPOSED",
    "PLACEMENT_LOGGED",
    "PLACEMENT_QUEUED",
    "PLACEMENT_PROPOSED",
    "PLACEMENT_DECLINED",
    "PLACEMENT_SKIPPED",
    "PLACEMENT_VERDICTS",
    "ContactPlacement",
    "place_contact_value",
    "DO_NOT_EMAIL_FIELD",
    "DoNotEmailState",
    "do_not_email_state",
    "IdentifierValidity",
    "validity_for_value",
    "assemble_excluded_validity",
    "ExcludedSurfaceUnavailable",
    "IdentifierFacts",
    "read_identifier_facts",
]
