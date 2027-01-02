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
the compiled detection regexes live in
:mod:`athenaeum.contact_patterns` so there is one definition of "what an
email/phone looks like" shared by both.

**Layering:** L3 service. Imports :mod:`athenaeum.storage` (L2),
:mod:`athenaeum.contact_patterns` (L2), :mod:`athenaeum.models` (L1), and
:mod:`athenaeum.storage.filestore` (L0) at module scope — all strictly lower
layers, so this remains a one-way edge. Consumed by :mod:`athenaeum.search`, by
the merge-candidate discovery in :mod:`athenaeum.wiki_dedupe`, and by
:mod:`athenaeum.librarian`'s ``tier0_bounce_mark`` (issue athenaeum#765) —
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

3. **Corpus-consumer wiring for ``pii: true``** — :func:`~athenaeum.contact_patterns.is_pii_flagged`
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

5. **Hard-bounce recognition + mark** (:func:`~athenaeum.contact_patterns.detect_hard_bounce_fact` /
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

import copy
import functools
import hashlib
import itertools
import json
import logging
import random
import re
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple, ParamSpec, TypeVar, cast

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.contact_patterns import (
    PII_FLAG,
    find_hard_bounce_code,
    find_inline_emails,
    is_joined_address,
    iter_phone_spans,
    normalize_identifier,
)
from athenaeum.contact_patterns import (
    SERVICE_ADDRESS_DOMAINS as SERVICE_ADDRESS_DOMAINS,
)
from athenaeum.contact_patterns import (
    SERVICE_ADDRESSES as SERVICE_ADDRESSES,
)
from athenaeum.contact_patterns import (
    is_service_address as is_service_address,
)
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
from athenaeum.pass_memo import looked
from athenaeum.request_context import internal_listing
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    StorageTargetError,
    append_file,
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
from athenaeum.storage import AllowlistEntry as PiiAllowlistEntry
from athenaeum.storage import local as _local

# The allowlist is read by the storage seam too (athenaeum#4002); its names stay here.
PII_ALLOWLIST_FILENAME = storage.ALLOWLIST_FILENAME
allowlist_matches = storage.allowlist_matches
allowlist_reason = storage.allowlist_reason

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


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _write_page_text(
    path: Path, text: str, *, expect: str | None | object = storage.ANY
) -> None:
    """Replace a page atomically; the parent directory is created. *expect* is the version
    it has to have still, ``None`` when there may be none (:class:`~.storage.ConflictError`)."""
    path = Path(path)
    dir_view(path.parent).pages.put(path.name, text.encode("utf-8"), expect=expect)


def _version_of(path: Path) -> str | None:
    """The version of the page at *path*; ``None`` when there is none. Read it before the text,
    so that a write that expects it never replaces something newer."""
    found = dir_view(Path(path).parent).pages.meta(Path(path).name)
    return None if found is None else found.version


#: How often a contact record is read again because another process wrote it meanwhile.
_RECORD_TRIES = 20


def _again_when_changed(write: Callable[_P, _R]) -> Callable[_P, _R]:
    """Do *write*, which reads a contact record and writes it, again from what is there now
    when another process was faster (athenaeum#4545)."""

    @functools.wraps(write)
    def again(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        for n in range(_RECORD_TRIES):
            try:
                return write(*args, **kwargs)
            except storage.ConflictError:
                if n == _RECORD_TRIES - 1:
                    raise
                time.sleep(random.uniform(0, 0.005 * (n + 1)))
        raise AssertionError("unreachable")

    return again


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
    concern (:func:`athenaeum.storage.surface_class_for_page_class`).

    Absent any ``storage.mapping`` entry for *entity_class*, this resolves to
    the default wiki surface — a no-op convenience, not a silent leak. The
    operator must explicitly map a class to the ``excluded`` adapter for this
    root to land outside the corpus.
    """
    return storage.record_destination(store, config, page_type=entity_class).root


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


def find_inline_phones(text: str) -> list[str]:
    """Return every phone-shaped token found in *text*, in order, deduped.

    What counts as a phone number, and every exclusion (dates, issue lists,
    record ids, ISBNs), is :func:`athenaeum.contact_patterns.iter_phone_spans`,
    which the ``phone`` recogniser of :mod:`athenaeum.sensitivity` shares. Each
    token is returned verbatim, without the digits beside it in the text
    (athenaeum#4498).
    """
    source = text or ""
    return list(dict.fromkeys(source[start:end] for start, end in iter_phone_spans(source)))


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
    returns ``[]`` — the ``*`` is outside :data:`~athenaeum.contact_patterns.EMAIL_RE`'s local-part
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


#: Every ``***@``, whatever stands beside it. A number has nothing but its first character,
#: so bold text that ends in a digit (``***Room 4***``) counts as one too.
_MASKED_ADDRESS = re.compile(r"\*\*\*@|(?<![\w*])[+(\d]\*\*\*(?![\w*])")


def has_masked_address(text: str) -> bool:
    """Whether *text* has what :func:`mask_contact_address` makes of an address or a number.

    It says something about the value, and which value it stands for can be guessed, so it is
    for those who may read contact details."""
    return "***" in text and _MASKED_ADDRESS.search(text) is not None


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
#: regenerates every nightly run (:mod:`athenaeum.storage_settings`'s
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
#: ``storage.pii_scan_exclude`` (:func:`athenaeum.storage_settings.resolve_pii_scan_exclude`)
#: without a code change.
DEFAULT_PII_SCAN_EXCLUDE_FILENAMES: frozenset[str] = frozenset(
    {"_shape_rule_dispositions.jsonl"}
)


def resolve_pii_scan_exclude_filenames(config: dict[str, Any] | None) -> frozenset[str]:
    """Resolve the full active PII-scan filename exclusion set (issue athenaeum#1273).

    Union of :data:`DEFAULT_PII_SCAN_EXCLUDE_FILENAMES` (the known
    machine-generated audit logs, shipped so every install is protected with
    no config) and the operator's ``storage.pii_scan_exclude`` additions
    (:func:`athenaeum.storage_settings.resolve_pii_scan_exclude`) — additive, mirroring
    :func:`athenaeum.merge_settings.resolve_google_contact_keys`'s shape: the code
    default is never something an operator config can silently drop, only add
    to. Matched by filename only (:func:`iter_corpus_files`'s ``exclude_names``),
    not full path, so the same exclusion applies wherever a file by that name
    turns up under the scanned root.
    """
    from athenaeum.storage_settings import resolve_pii_scan_exclude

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
    if not _is_regular_file(path):
        return [], []
    return storage.parse_allowlist(lambda: _read_file_text(path), str(path))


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
            or (
                entry.pattern is not None
                and not is_joined_address(token)
                and re.fullmatch(entry.pattern, token)
            )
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
#: :data:`athenaeum.merge_provenance.MERGE_PROVENANCE_VERSION`) so a future reader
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

    Unlike :func:`athenaeum.merge_provenance.record_merge_provenance` (which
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
    :func:`athenaeum.merge_provenance.read_merge_provenance`. Returns ``[]`` when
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
# 5. Hard-bounce mark (issue athenaeum#765); the recognisers live in
# :mod:`athenaeum.contact_patterns`
# ---------------------------------------------------------------------------


#: Direct-instruction shape: "do not email <address>", "don't email X",
#: "must not be emailed", "should not be contacted by email". Matches the
#: maecenas opt-out migration's exact wording (issue athenaeum#1121).
#: "Never email X" and "stop emailing X" too, but not "don't stop emailing X", and not what
#: somebody says of himself ("we never email passwords"), unless an address follows
#: (athenaeum#4589).
_EMAIL_OR_CONTACT = (
    r"(?:e-?mail\b|contact\b.{0,80}\bemail"
    r"|be (?:e-?mailed\b|contacted (?:by|via|through) e-?mail\b))"
)
_NOT_REVERSED = r"(?<!not )(?<!n't )(?<!n\u2019t )(?<!dont )(?<!never )(?<!without )"
_NOT_OF_ONESELF = (
    r"(?<!\bI )(?<!\bwe )(?<!\byou )(?<!\bthey )(?<!\bI'll )(?<!\bwe'll )"
    r"(?<!\bwill )(?<!\bwould )(?<!\bcan )(?<!\bhave )(?<!\bhas )(?<!\bwho )"
)
#: The next word has an ``@`` in it. Whether it is an address is for the detector to say: a
#: request in a text without one is none (:func:`find_do_not_email_request`).
_ADDRESS_FOLLOWS = r"(?=\s+\S+@)"
_DO_NOT_EMAIL_INSTRUCTION_RE = re.compile(
    rf"\b(?:do not|don['\u2019]?t|must not|should not) {_EMAIL_OR_CONTACT}"
    rf"|{_NOT_REVERSED}(?:{_NOT_OF_ONESELF}\b(?:never {_EMAIL_OR_CONTACT}|stop e-?mailing\b)"
    rf"|\b(?:never e-?mail|stop e-?mailing)\b{_ADDRESS_FOLLOWS})",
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


#: Phrases :data:`_DO_NOT_EMAIL_INSTRUCTION_RE` and :data:`_DO_NOT_EMAIL_OPTOUT_RE` find that
#: ask nobody to leave a person alone: to pass something on, or to have left something else.
_THING = r"(?:this|that|it|these|those)"
_NOT_A_REQUEST_RE = re.compile(
    rf"\be-?mail(?:ing)? {_THING}(?:\s+(?:on|out|to|around|file|document|message|note|report"
    r"|e-?mail(?! address))\b|\s*[.,;!?](?:\s|$)|\s*$)"
    r"|\b(?:you|anyone who|everyone who)(?:['\u2019]ve| have| has| had)?"
    r"(?: (?:previously|already|recently|once|not|never))* (?:opted out|asked)\b"
    r"|\b(?:opted|asked to opt) out of (?!.{0,40}\b(?:e-?mail|mail|newsletter|messages?|marketing"
    r"|contact|outreach|campaign|communications?|updates|hearing|sequence"
    r"|subscription|list|everything|all)\w*\b)",
    re.I,
)
#: A request of whoever wrote the text, or one about "this address": the address can be
#: anywhere in the text. Not "do not email me the file".
_OF_THE_WRITER_RE = re.compile(
    r"\be-?mail(?:ing)? me\b(?!\s+(?:an?|the|your|my|his|her|their|this|that|it|these|those"
    r"|any(?! ?more)|passwords?|files?|attachments?|documents?|copies|invoices?)\b)"
    r"|\be-?mail(?:ing)? (?:(?:this|that|these|those|the above|the following|the listed) )"
    r"(?:e-?mail )?(?:address(?:es)?|persons?|people|contacts?)\b"
    r"|\bI(?:['\u2019]ve| have| had)?(?: (?:already|previously|also|just))* (?:opted out|asked)\b",
    re.I,
)
#: "Us", such as the sender of a newsletter, whose own addresses come after the request.
_US_RE = re.compile(r"\be-?mail(?:ing)? us\b", re.I)
#: People in general: "we removed customers who opted out".
_WHOEVER_RE = re.compile(r"\bwho(?: have| has| had)?(?: \w+)? opted out\b", re.I)
#: The address right before "opted out": whatever was left, it is that person who left it.
_ADDRESS_BEFORE_RE = re.compile(r"@[^\s@]+\W*(?:\s+(?:has|have|had|already|also|just))*\s*$", re.I)
#: Words that go on after "do not email", or after whom not to email.
_GOES_ON = (
    r"(?:about|after|and|any ?more|as|at|because|before|by|directly|during|ever|for|from|if|in"
    r"|instead|on|or|please|re|regarding|since|to|unless|until|when|while|with|without|again)\b"
)
_THINGS = (
    r"(?i:passwords?|passcodes?|credentials?|secrets?|tokens?|files?|attachments?|documents?"
    r"|docs?|cop(?:y|ies)|invoices?|receipts?|contracts?|reports?|photos?|pictures?|images?"
    r"|links?|spreadsheets?|data|information|details|records?|drafts?|statements?)\b"
)
#: What is emailed, not who: "do not email signed contracts", "do not email notes to ann@...".
_A_THING_RE = re.compile(
    rf"(?:(?!{_GOES_ON})[a-z][\w'\u2019-]*\s+){{0,3}}?{_THINGS}"
    rf"|(?!(?:me|him|her|them|us)\b)(?:(?!{_GOES_ON})[a-z][\w'\u2019-]*\s+){{1,4}}?to\s+"
    r"(?:(?:any|some|every)(?:body|one)|others|people|me|him|her|them|us|\S+@\S+)"
)
#: A person, by a pronoun or as "this address"; or nobody, where the request ends there.
_A_PERSON_RE = re.compile(
    r"(?:(?:me|him|her|them|us)\b)?\s*"
    r"(?:$|[^\w\s'\u2019-]|(?:again|any ?more|ever|at all|please)\b)"
    rf"|(?:me|him|her|them)\s+{_GOES_ON}"
    r"|(?:this|that|these|those|the above|the following)\s+(?:e-?mail )?"
    r"(?:address(?:es)?|persons?|people|contacts?)\b",
    re.I,
)
#: The same, in front of "must not be emailed".
_A_PERSON_BEFORE_RE = re.compile(r"(?:\b(?:I|he|she|they)|@\S+)\s*$", re.I)
_A_THING_BEFORE_RE = re.compile(rf"\b{_THINGS}\s*$")
_LIST_RE = re.compile(r"\s*(?:[-*+\u2022]|\d+[.)])\s")
_SENTENCE_BREAK_RE = re.compile(  # not after "Dr.", "Ph.D." or the number of a list
    r"(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bProf)(?<!\.[A-Z])"
    r"(?<!\n\d)(?<!\n\d\d)[.!?](?=\s|$)"
)
_BLANK_LINE_RE = re.compile(r"\n[ \t]*\n")


@dataclass(frozen=True)
class DoNotEmailRequest:
    """A request not to be emailed, with every address the text names, each once.

    Which of several the request is about is not decided ("Do not email Ann, write to Bob
    instead"). ``reason`` is the sentence with the request, as in :class:`DoNotEmailFact`.
    """

    addresses: tuple[str, ...]
    reason: str
    #: Whether an address stands in that sentence or in the one before or after it, in the
    #: same paragraph; or the writer of the text speaks of himself.
    near: bool = False
    #: That sentence with its neighbours, as they stand in the text.
    passage: str = ""
    #: The people and organisations the request names as not to be emailed, as written. Empty
    #: when it is about an address alone.
    names: tuple[str, ...] = ()
    #: Those of ``addresses`` the text only says to write to instead.
    instead: tuple[str, ...] = ()
    #: Whether it is a person who is not to be emailed: ``False`` for "do not email passwords to
    #: anybody" and for what is no request, ``None`` when the words do not tell.
    of_person: bool | None = None

    @property
    def about(self) -> tuple[str, ...]:
        """The addresses the request can be about."""
        return tuple(a for a in self.addresses if a not in self.instead)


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


def find_do_not_email_request(text: str) -> DoNotEmailRequest | None:
    """The request not to be emailed in *text*, when it names an address; else ``None``.

    An address written twice, also in another case, is one. Of several requests it is the first
    that stands near an address and is not about a thing, else the first about a person.
    """
    addresses: dict[str, str] = {}
    for address in find_inline_emails(text or ""):
        addresses.setdefault(address.lower(), address)
    if not addresses:
        return None
    reason = _do_not_email_sentence(text)
    if reason is None:
        return None
    found = tuple(addresses.values())
    instead = _to_write_to(text, found)
    near = False
    best: tuple[int, DoNotEmailRequest] | None = None
    for phrase in (_DO_NOT_EMAIL_INSTRUCTION_RE, _DO_NOT_EMAIL_OPTOUT_RE):
        for match in phrase.finditer(text):
            start, end, passage = _around(text, match.start(), match.end())
            other = _NOT_A_REQUEST_RE.search(text, start, end)
            if (
                other is not None
                and other.start() < match.end()
                and match.start() < other.end()
                and _ADDRESS_BEFORE_RE.search(text[start : match.start()]) is None
            ):
                continue
            of_person = _of_person(text, start, match, end)
            # Of these only an address in the sentence counts, or for "us" also one before it.
            whoever = _WHOEVER_RE.search(text, start, match.end())
            if whoever is not None and whoever.end() > match.start():
                passage, of_person = text[start:end], None
            elif (us := _US_RE.search(text, match.start(), end)) and us.start() < match.end():
                passage = passage[: passage.index(text[start:end]) + end - start]
            speaks = _OF_THE_WRITER_RE.search(text, start, end)
            about_all = speaks and speaks.start() < match.end() and match.start() < speaks.end()
            by = bool(about_all or find_inline_emails(passage))
            near = near or by
            if by and of_person is not False:
                rank = 0
            elif of_person:
                rank = 1
            else:
                rank = 2 if by else 3 if of_person is None else 4
            if best is None or rank < best[0]:
                sentence = text[start:end].strip()
                named = _named_in(passage, passage.index(sentence), sentence)
                best = rank, DoNotEmailRequest(
                    found, sentence, by, passage.strip(), named, instead, of_person
                )
    if best is None:  # each of them is no request
        named = _named_in(reason, 0, reason)
        return DoNotEmailRequest(found, reason, False, reason, named, instead, False)
    return replace(best[1], near=near)


def _of_person(text: str, start: int, match: re.Match[str], end: int) -> bool | None:
    """Whether the request *match*, in the sentence from *start* to *end* of *text*, is not to
    email a person (:attr:`DoNotEmailRequest.of_person`)."""
    said = match[0].lower()
    if said.startswith(("asked", "opted")):
        return True
    if re.search(r"\bbe (?:e-?mailed|contacted)", said):
        before = text[start : match.start()]
        if _A_PERSON_BEFORE_RE.search(before):
            return True
        return False if _A_THING_BEFORE_RE.search(before) else None
    after = text[match.end() : end]
    if inside := re.search(r"\bcontact\b(.*)\b(?:by|via|through)\b", match[0], re.I):
        after = inside[1]
    after = after.strip(" \t\n:*_<([\"\u201c")
    if find_inline_emails(after.split(None, 1)[0] if after else ""):
        return True
    if _A_THING_RE.match(after):
        return False
    return True if _A_PERSON_RE.match(after) else None


#: "Write to", "use", "contact": what sends the reader to the address that follows. Not "do
#: not email or write to".
_WRITE_TO_RE = re.compile(
    r"(?<!\bor )(?<!\bnor )(?<!\bnot )(?<!\bnever )(?<!n't )(?<!n\u2019t )(?<!\bnot to )"
    r"\b(?:(?:write|reply|respond|talk|speak|turn|go|(?:send|forward|direct|address)\b.{0,60}?)"
    r"\s+to|use|try|ask|contact|reach(?:\s+out\s+to)?)\b",
    re.I | re.S,
)
#: "Email bo@example.com instead": the verb before the address, and the word after it.
_EMAIL_INSTEAD_RE = re.compile(r"\b(?:e-?mail|mail|message|cc)\b", re.I)
_INSTEAD_RE = re.compile(r"[\s>)\]]*\binstead\b(?!\s+of\b)", re.I)


def _to_write_to(text: str, addresses: Iterable[str]) -> tuple[str, ...]:
    """Those of *addresses* that *text* gives only as the one to write to instead."""
    requests = [
        match.end()
        for phrase in (_DO_NOT_EMAIL_INSTRUCTION_RE, _DO_NOT_EMAIL_OPTOUT_RE)
        for match in phrase.finditer(text)
    ]
    breaks = [
        m.end() for p in (_SENTENCE_BREAK_RE, _BLANK_LINE_RE) for m in p.finditer(text)
    ]

    def sent_to(start: int, end: int) -> bool:
        clause = text[max((at for at in (*requests, *breaks) if at <= start), default=0) : start]
        # Another address in between has the verb: "write to Cal at cal@..., not bo@...".
        clause = clause.rpartition("@")[2]
        if _WRITE_TO_RE.search(clause):
            return True
        return bool(_EMAIL_INSTEAD_RE.search(clause) and _INSTEAD_RE.match(text, end))

    return tuple(
        address
        for address in addresses
        if all(
            sent_to(*m.span())
            for m in re.finditer(rf"(?<![\w.+-]){re.escape(address)}", text, re.I)
        )
    )


#: Words with a capital that are no name: the first of a sentence, a title, a day, a month.
_NO_NAME = frozenset(
    """a about address after again all also an and any anybody anyone as at because before but by
    call cc client contact customer do dont don't dr email e-mail everybody everyone for from fyi
    he her him his i if in it its just mail madam member miss mr mrs ms my never no nobody not note
    of on or our owner people per person please prof professor re reader recipient reminder request
    she sir since so somebody someone stop subject subscriber thank thanks that the their them they
    these this those to today unsubscribe update us user we when who yesterday you your
    monday tuesday wednesday thursday friday saturday sunday january february march april may june
    july august september october november december ph.d phd""".split()
)
_WORD_RE = re.compile(r"[^\W\d_](?:[\w'\u2019-]|\.(?=\w))*\.?")


def _names_in(text: str) -> tuple[str, ...]:
    """What reads as a name in *text*: words with a capital that stand together."""
    for address in find_inline_emails(text):
        text = text.replace(address, " , ")
    names: list[list[str]] = []
    last = -1
    for match in _WORD_RE.finditer(text):
        word = re.sub(r"['\u2019]s$", "", match[0]).rstrip("'\u2019")
        if len(word.rstrip(".")) > 1:
            word = word.rstrip(".")
        if not word[0].isupper() or word.casefold().rstrip(".") in _NO_NAME:
            continue
        if names and last >= 0 and not text[last : match.start()].strip(" \t\n"):
            names[-1].append(word)
        else:
            names.append([word])
        last = match.end() if match[0].rstrip(".") == word.rstrip(".") else -1
    # "GDPR" on its own is no person.
    return tuple(
        dict.fromkeys(
            " ".join(words) for words in names if len(words) > 1 or not words[0][1:].isupper()
        )
    )


def _named_in(passage: str, at: int, sentence: str) -> tuple[str, ...]:
    """Whom the request in *sentence*, which begins at *at* of *passage*, is about by name.

    That is what stands behind "do not email"; or before it, when the address does not follow
    at once: "Ada Quill asked not to be emailed", "Ada Quill called, do not email her".
    """
    match = _DO_NOT_EMAIL_INSTRUCTION_RE.search(sentence) or _DO_NOT_EMAIL_OPTOUT_RE.search(
        sentence
    )
    if match is None:
        return ()
    inside = _names_in(match[0])
    behind = sentence[match.end() :].lstrip(" \t\n:*_<([-")
    first = behind.split(None, 1)[:1]
    # Whoever "asked" or "opted out" stands before it, and so does who "should not be emailed".
    of_the_one_before = re.search(r"^asked|^opted|\bbe (?:e-?mailed|contacted)", match[0], re.I)
    if inside or (not of_the_one_before and any(map(find_inline_emails, first))):
        return inside
    if not of_the_one_before:
        inside = _names_in(re.split(r"[,;:\u2014]", behind, maxsplit=1)[0])
    return inside or _names_in(sentence[: match.start()]) or _names_in(passage[:at])


def _starts_list(text: str, at: int) -> bool:
    """Whether a list, or a line that begins with an address, starts at *at*."""
    first = text[at : at + 400].split(None, 1)[:1]
    return _LIST_RE.match(text, at) is not None or any(map(find_inline_emails, first))


def _around(text: str, start: int, end: int) -> tuple[int, int, str]:
    """Where the sentence of ``text[start:end]`` begins and ends, and that sentence with the one
    before and after it. A blank line ends a paragraph, but not after a colon, nor between the
    request and a list, or as a heading and what is under it."""
    gaps = [m for m in _BLANK_LINE_RE.finditer(text) if text[: m.start()].rstrip()[-1:] != ":"]
    first = max((m.end() for m in gaps if m.end() <= start), default=0)
    after = [m for m in gaps if m.start() >= end]
    line = text[text.rfind("\n", 0, start) + 1 : end]
    if after and (line.lstrip().startswith("#") or _starts_list(text, after[0].end())):
        # Nothing but the rest of its line may stand between the request and the blank line.
        if "\n" not in text[end : after[0].start()].strip():
            del after[0]
    last = after[0].start() if after else len(text)
    cuts = [first, *(m.end() for m in _SENTENCE_BREAK_RE.finditer(text, first, last)), last]
    at = max(n for n, cut in enumerate(cuts) if cut <= start)
    to = next(n for n, cut in enumerate(cuts) if cut >= end)
    return cuts[at], cuts[to], text[cuts[max(at - 1, 0)] : cuts[min(to + 1, len(cuts) - 1)]]


def detect_do_not_email_fact(text: str) -> DoNotEmailFact | None:
    """Recognize a do-not-email fact in free text, or ``None`` — never guesses.

    Issue athenaeum#1121: an intake statement sets ``do_not_email: true`` when
    its subject is an address or a person and its predicate is that they must
    not be emailed — covering both the direct instruction ("Do not email
    ``<address>``") and the reported opt-out ("X asked to stop receiving
    email"). Deliberately conservative, mirroring
    :func:`~athenaeum.contact_patterns.detect_hard_bounce_fact`'s shape:

    - exactly ONE email-shaped token (:func:`find_inline_emails`) — a note
      naming zero or several addresses is ambiguous and left to reasoning,
      not guessed at;
    - which the text does not only say to write to instead ("Do not email Ada, write
      to bo@example.com", athenaeum#4589);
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
    request = find_do_not_email_request(text)
    if request is None or len(request.addresses) != 1 or request.instead:
        return None
    if find_hard_bounce_code(text or "") is not None:
        # Deliverability, not consent — leave it to tier0_bounce_mark.
        return None
    return DoNotEmailFact(identifier=request.addresses[0], reason=request.reason)


def _do_not_email_sentence(text: str) -> str | None:
    """The sentence of *text* that asks not to email somebody, or ``None``."""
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
    return reason


def default_bounce_record_path(contacts_root: Path, identifier: str) -> Path:
    """Per-identifier contact-record path under the (excluded) contacts surface.

    The FALLBACK placement, used only when no existing record already lists
    the address (issue athenaeum#850 — :func:`resolve_contact_record` is asked first).
    One record per IDENTIFIER, so the bounce is recorded even when nothing on
    the surface knows whose address it is.
    """
    return Path(contacts_root) / f"contact-{slugify(identifier)}.md"


def free_record_path(
    preferred: Path, uid: str | None, identifier: str | None = None, *, damaged: bool = False
) -> Path:
    """*preferred*, or the first name after it (``<name>-2.md``) that is not somebody else's.

    A file name says nothing about whose record it is (athenaeum#4545): two addresses can give
    one name, and a record keeps its name when its address is replaced. Only the ``uid`` in it
    counts. A record that names nobody is *uid*'s when its file is called that, and can be used
    when *identifier* is an address it is about. One whose fields cannot be read is taken.

    One that is not text at all is answered as it is, for a caller that looks for that before
    it writes; with *damaged* it is taken too.
    """
    for path in _names_from(preferred):
        if not _present(path) or _is_record_for(path, uid, identifier, damaged=damaged):
            return path
    raise AssertionError("unreachable")


def _names_from(preferred: Path) -> Iterator[Path]:
    yield preferred
    for n in itertools.count(2):
        yield preferred.with_name(f"{preferred.stem}-{n}{preferred.suffix}")


def first_free_name(preferred: Path) -> Path:
    """*preferred*, or the same name with the first number that is not taken."""
    return next(path for path in _names_from(preferred) if not _present(path))


def _is_record_for(
    path: Path, uid: str | None, identifier: str | None, *, damaged: bool = False
) -> bool:
    wanted = _normalize_frontmatter_uid(uid)
    try:
        meta, _ = parse_frontmatter(_read_page_text(path))
    except UnicodeDecodeError:
        return not damaged
    if not isinstance(meta, dict) or not meta:
        return False  # its fields cannot be read, so nobody knows whose it is
    if there := _normalize_frontmatter_uid(meta.get("uid")):
        return there == wanted
    about = [*identifiers_on_record(meta), str(meta.get("identifier") or "")]
    named = {normalize_identifier(value) for value in about}
    return (wanted != "" and path.stem == wanted) or (
        identifier is not None and normalize_identifier(identifier) in named - {""}
    )


def _look_again_if_listed(preferred: Path, target: Path, identifier: str) -> None:
    """Raise when a record whose name was passed over on the way to *target* has *identifier*:
    another process filed it since the lookup, so there must be no second one."""
    for path in itertools.takewhile(lambda name: name != target, _names_from(preferred)):
        if record_lists_identifier(read_bounce_record(path), identifier):
            raise storage.ConflictError(f"{path.name} was made by another process")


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
    return sorted(
        root / meta.key.name
        for meta in dir_view(root).pages.list(hidden=True)
        if not in_whole_pages(meta.key.name)
    )


def retired_contact_records(contacts_root: Path) -> Iterator[dict[str, Any]]:
    """The fields of each record :func:`retire_contact_record` has put away, ``{}`` for one that
    cannot be read. Read-only."""
    files = dir_view(Path(contacts_root)).files
    for listed in files.list():
        name = listed.key.name
        if not name.endswith(RETIRED_RECORD_SUFFIX) or in_whole_pages(name):
            continue
        try:
            meta, _ = parse_frontmatter((files.read(name) or b"").decode("utf-8"))
        except AccessDenied:
            raise
        except (OSError, ValueError):
            meta = {}
        yield meta if isinstance(meta, dict) else {}


def in_whole_pages(name: str) -> bool:
    """Whether *name*, below a private location, is a page a privacy rule sent there whole
    (athenaeum#4486). It has the uid of its person and is no contact record. Nor is, in the
    folder of those pages itself, the text that a folded one had before."""
    first = name.split("/", 1)[0]
    return first == storage.WHOLE_PAGES_DIR or first.startswith(storage.FOLDED_TEXT_PREFIX)


def contact_record_stamps(
    contacts_root: Path, unreadable: Callable[[str, OSError], None] | None = None
) -> dict[str, tuple[int, int, int, int]] | None:
    """The file stamps of :func:`iter_contact_records`'s files, by relative name, or ``None``."""
    root = Path(contacts_root)
    if not _is_directory(root):
        return None
    stamps = dir_view(root).pages.stamps(unreadable)
    if stamps is None:
        return None
    return {name: stamp for name, stamp in stamps.items() if not in_whole_pages(name)}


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

    def __init__(self, contacts_root: Path, *, filing: bool = False) -> None:
        self.contacts_root = Path(contacts_root)
        self._filing = filing
        self._by_uid: dict[str, list[Path]] = {}
        self._by_identifier: dict[str, list[Path]] = {}
        # athenaeum#3995: which keys each path is listed under, so a rewrite can
        # drop the keys it removed without walking every key.
        self._keys_of: dict[Path, set[tuple[bool, str]]] = {}
        # athenaeum#4550: :func:`named_for` of each record without a uid it can answer with.
        self._named: dict[Path, str] = {}
        self._by_name: dict[str, list[Path]] = {}
        #: The text of each broken record, and the addresses and numbers in it.
        self._broken_text: dict[Path, tuple[str, set[str]]] = {}
        self._unreadable: list[Path] = []
        self._loaded = False

    def unreadable(self) -> list[Path]:
        """The records the scan passed over because they are not text (athenaeum#3999)."""
        self._ensure_loaded()
        return list(self._unreadable)

    def _ensure_loaded(self) -> None:
        """Scan the surface once, on first use. Idempotent."""
        if self._loaded:
            return
        # Set BEFORE indexing so a re-entrant call (a log handler that reads
        # the index, say) cannot trigger a second scan mid-load.
        self._loaded = True
        try:
            self._scan()
        except BaseException:
            # A part of a surface is no answer: the next lookup scans, and fails, again.
            self._loaded = False
            for found in (
                self._by_uid, self._by_identifier, self._keys_of, self._unreadable, self._named,
                self._by_name,
            ):  # fmt: skip
                found.clear()
            raise

    def _scan(self) -> None:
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
        meta = _scanned_record(path, filing=self._filing)
        if meta is None:
            self._unreadable.append(path)
            return
        self._name(path, named_for(path, meta))
        for by_uid, key in self._record_keys(meta):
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

    def named_after(self, uid: str) -> list[Path]:
        """The records whose :func:`named_for` is *uid*; with ``""`` those that are broken."""
        self._ensure_loaded()
        return [path for path in self._by_name.get(uid, ()) if _present(path)]

    def records_of(self, uid: str) -> list[Path]:
        """EVERY record of the person *uid*, in scan order, and those that cannot be read and may
        be theirs (athenaeum#4550). Not read again: see :func:`read_person_records`."""
        wanted = _normalize_frontmatter_uid(uid)
        if not wanted:
            return []
        found = self.all_by_uid(wanted)
        found += [path for path in self.named_after(wanted) if path not in found]
        if not self._by_name.get("") and not self._unreadable:
            return found
        listed: list[str] = []
        for path in found:
            if path in self._keys_of:  # read by this index
                listed += [key for by_uid, key in self._keys_of[path] if not by_uid]
            else:
                listed += identifiers_on_record(read_bounce_record(path))
        return found + [path for path in self.broken_about(wanted, listed) if path not in found]

    def broken_about(self, uid: str, identifiers: Iterable[str] = ()) -> list[Path]:
        """The records whose fields cannot be read and that have *uid*, as a word, or one of
        *identifiers* anywhere in them, or are called after *uid*. Also those that are not text,
        when the index passes over them: to read one raises, as nobody knows its marks."""
        wanted = {normalize_identifier(value) for value in identifiers} - {""}
        word = re.compile(rf"(?<![\w-]){re.escape(uid)}(?![\w-])") if uid else None
        found = []
        for path in [*self._by_name.get("", ()), *self._unreadable]:
            if path not in self._broken_text:
                # Away for a moment, as in a sync: it is looked for again the next time.
                data = dir_view(path.parent).pages.read(path.name) if _present(path) else None
                if data is None:
                    continue
                text = data.decode("utf-8", "replace").replace("\0", "")
                self._broken_text[path] = text, _values_in(text)
            text, values = self._broken_text[path]
            named = word is not None and (word.search(text) or path.stem == uid)
            if (named or wanted & values) and _present(path):
                found.append(path)
        return found

    def _name(self, path: Path, named: str | None) -> None:
        self._broken_text.pop(path, None)
        before = self._named.pop(path, None)
        if before is not None:
            self._by_name[before].remove(path)
        if named is not None:
            self._named[path] = named
            self._by_name.setdefault(named, []).append(path)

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
        self._name(target, None)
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
    filing: bool = False,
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
        filing: Pass over a record that is not text (see :func:`_scanned_record`).
    """
    if index is not None:
        return index.all_by_identifier(identifier)
    if not normalize_identifier(identifier):
        return []
    return [
        path
        for path in iter_contact_records(contacts_root)
        if record_lists_identifier(_scanned_record(path, filing=filing) or {}, identifier)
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


@functools.lru_cache(maxsize=None)
def _warn_unreadable(record_path: Path) -> None:
    log.warning(
        "contact record %s cannot be read as text and is passed over when values are "
        "filed; do-not-email and bounce marks in it are not applied. Repair it",
        record_path.name,
    )


def _scanned_record(record_path: Path, *, filing: bool) -> dict[str, Any] | None:
    """:func:`read_bounce_record` for a scan of a whole surface.

    With *filing*, ``None`` when the file is not text, and one warning that names it: one
    damaged file must not stop every page a run writes. For filing a value only. A read
    that may answer whether somebody can be contacted must not take the marks in such a
    file for absent, so without *filing* it raises.
    """
    try:
        return read_bounce_record(record_path)
    except UnicodeDecodeError:
        if not filing:
            raise
        _warn_unreadable(record_path)
        return None


def _unreadable_records(
    contacts_root: Path, index: "ExcludedRecordIndex | None"
) -> list[Path]:
    """The records of a surface a scan for filing passes over."""
    if index is not None:
        return index.unreadable()
    records = iter_contact_records(contacts_root)
    return [path for path in records if _scanned_record(path, filing=True) is None]


def read_record(record_path: Path) -> tuple[dict[str, Any], str]:
    """``(fields, text below them)`` of an existing contact record."""
    meta, body = parse_frontmatter(_read_page_text(record_path))
    return (meta if isinstance(meta, dict) else {}), body


def read_bounce_record(record_path: Path) -> dict[str, Any]:
    """Read an existing contact record's frontmatter, or ``{}`` if absent. A command that
    only looks reads it once (:func:`athenaeum.pass_memo.only_looking`); each caller gets
    a copy."""
    key = ("contact-record", str(record_path))
    return copy.deepcopy(looked(key, lambda: _read_bounce_record(record_path)))


def _read_bounce_record(record_path: Path) -> dict[str, Any]:
    if not _present(record_path):
        return {}
    try:
        text = _read_page_text(record_path)
    except OSError as exc:
        if exc.filename is None or isinstance(exc, AccessDenied):
            raise
        # The error can reach a caller who may not see an address, and the file is named
        # after one: only the log names it.
        log.warning("%s cannot be opened (%s)", record_path.name, exc.strerror)
        why = f"{exc.strerror}: a contact record or page; the log names it"
        raise type(exc)(exc.errno, why) from None
    meta, _ = parse_frontmatter(text)
    return meta if isinstance(meta, dict) else {}


def is_bounced(meta: dict[str, Any] | None, as_of: date | None = None) -> bool:
    """True when a contact record's ``valid_until`` has passed — present, non-deliverable.

    The single read-side predicate a consumer (recall, lint) calls to tell a
    bounced-but-still-present identifier apart from one that was never seen
    at all (an absent/missing record, or a record with no ``valid_until`` —
    both read as ``False`` here, mirroring :func:`~athenaeum.contact_patterns.is_pii_flagged`'s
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
    :func:`~athenaeum.contact_patterns.is_pii_flagged` /
    :func:`is_bounced_identifier` — so the outreach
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
#: bookkeeping key is invisible to :func:`athenaeum.storage.resolve_excluded_fields`'s rule-3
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


@_again_when_changed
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
    version = _version_of(record_path)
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
        _write_page_text(record_path, new_text, expect=version)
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
#: The record the value belongs in is there and is not text (athenaeum#3999). Writing it
#: would destroy what is in it, so nothing is written.
OBSERVED_CONTACT_UNREADABLE = "unreadable-record"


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


def _minted_contact_record_body(*, usage_class: str, field: str) -> str:
    """Default body for a contact record :func:`record_contact_value` mints.

    The value is in the frontmatter only: where no private location is set, the record
    is a page, whose text may not have one nobody cleared (athenaeum#4002).
    The ``observed``/``emails`` pair has its own wording (issue athenaeum#1948). Any other
    (usage class, field) pair is a newer writer and says so, rather than claiming a
    provenance it does not have.
    """
    if usage_class == USAGE_CLASS_OBSERVED and field == "emails":
        return (
            f"Contact record for a value in {field!r}, recorded when the entity page was "
            "created from raw intake naming it (issue athenaeum#1948). This record "
            "is outside the corpus: not embedded, recalled, or merge-eligible.\n"
        )
    return (
        f"Contact record for a value in {field!r}, minted by a {usage_class} write "
        "(issue athenaeum#2212). This record is outside the corpus: "
        "not embedded, recalled, or merge-eligible.\n"
    )


@_again_when_changed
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
    version = _version_of(record_path)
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
        _write_page_text(record_path, new_text, expect=version)


@_again_when_changed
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
    no entity at all). A record whose file only has the name a new one would get
    is left alone too, and the new one gets another name
    (:func:`free_record_path`). See :func:`record_observed_contact_value` for why the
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
    records = resolve_contact_records(contacts_root, identifier, index=index, filing=True)
    preferred = default_bounce_record_path(contacts_root, identifier)
    if not records and index is not None and _present(preferred):
        # Another process may have made it since the index was built.
        records = resolve_contact_records(contacts_root, identifier, filing=True)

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
        target = free_record_path(preferred, wanted_uid, identifier)
        _look_again_if_listed(preferred, target, identifier)
    else:
        target = resolve_contact_record_for_uid(
            contacts_root, wanted_uid, filing=True
        ) or free_record_path(default_uid_record_path(contacts_root, wanted_uid), wanted_uid)
    if unreadable := _unreadable_records(contacts_root, index):
        if target in unreadable:
            log.warning(
                "contact record %s cannot be read, so nothing is written to it", target.name
            )
            return ObservedContactWrite(outcome=OBSERVED_CONTACT_UNREADABLE)
        if not _present(target):
            log.warning(
                "a new contact record is made, but %d record(s) cannot be read and one of "
                "them may be for the same person or value: %s",
                len(unreadable),
                ", ".join(path.name for path in unreadable),
            )
    version = _version_of(target)
    about = identifier if field == "emails" else None  # as the name was chosen
    if version is not None and not _is_record_for(target, wanted_uid, about):
        raise storage.ConflictError(f"{target.name} is another person's by now")
    existing_meta = read_bounce_record(target)
    existing_body = ""
    if version is not None:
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

    body = existing_body or _minted_contact_record_body(usage_class=usage_class, field=field)
    new_text = render_frontmatter(merged) + "\n" + body
    if _present(target) and _read_page_text(target) == new_text:
        return ObservedContactWrite(outcome=OBSERVED_CONTACT_MINTED, path=target)
    _write_page_text(target, new_text, expect=version)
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


@_again_when_changed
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
    version = _version_of(record_path)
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
        _write_page_text(record_path, new_text, expect=version)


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


def _declined(write: ObservedContactWrite, placed_uid: str) -> str:
    """Why nothing was filed, without the value."""
    said = f"the record write primitive declined ({write.outcome}); nothing filed"
    others = ", ".join(uid for uid in write.uids if uid != placed_uid)
    if write.outcome != OBSERVED_CONTACT_OTHER_ENTITY or not others:
        return said
    return f"{said}. The contact record of {others} has this value"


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
            detail=_declined(write, placed_uid),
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


@_again_when_changed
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
    target = record_path or resolve_contact_record(contacts_root, identifier, index=index)
    preferred = default_bounce_record_path(contacts_root, identifier)
    if target is None and index is not None and _present(preferred):
        # Another process may have made it since the index was built.
        target = resolve_contact_record(contacts_root, identifier)
    listed = target is not None  # else the file name is all that leads to it
    if target is None:
        target = free_record_path(preferred, None, identifier)
        _look_again_if_listed(preferred, target, identifier)
    version = _version_of(target)
    if version is not None and not listed and not _is_record_for(target, None, identifier):
        raise storage.ConflictError(f"{target.name} is another person's by now")
    existing_meta = read_bounce_record(target)
    existing_body = ""
    if version is not None:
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
        # The address is in the frontmatter only: where no private location is set, this
        # record is a page, whose text may not have one nobody cleared (athenaeum#4002).
        "Contact record for the address in `identifier` — marked non-deliverable (hard "
        "bounce, issue athenaeum#765). A historical identifier: present, not "
        "deleted.\n"
    )
    _write_page_text(target, render_frontmatter(merged_meta) + "\n" + body, expect=version)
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

#: What a fold changed on the record it folded this one into, so that the undo takes back
#: exactly that (athenaeum#4558). Written by :mod:`athenaeum.contact_record_fold`.
FOLD_UNDO_FIELD = "fold_undo"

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


def read_record_retirements(contacts_root: Path) -> list[dict[str, Any]]:
    """The rows of the ledger of retired contact records, oldest first; none when it is not
    there."""
    return _read_jsonl(default_record_retirement_log_path(contacts_root))


def append_record_retirement(
    contacts_root: Path, row: Mapping[str, Any], *, view: "storage.DirView"
) -> None:
    """Add *row* to the ledger of retired contact records. *view* is of *contacts_root*."""
    line = json.dumps(row, separators=(",", ":")) + "\n"
    _append_jsonl_line(default_record_retirement_log_path(contacts_root), line, view=view)


def retired_path_for(record_path: Path) -> Path:
    """The name *record_path* gets when it is retired: the first one that is not taken."""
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
    target = retired_path_for(src)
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
        FOLD_UNDO_FIELD,
        "source",
        "observed_at",
        "valid_until",
        "bounce_diagnostic",
        # Engine-written named sections (athenaeum#3179): never a data field.
        "sections",
    }
)

#: The frontmatter athenaeum itself writes on a record outside the corpus, by kind
#: of record (athenaeum#4481). THE one definition: ``athenaeum doctor`` and
#: ``athenaeum storage status`` never ask for a rule for one of these, because no
#: rule places them. Each entry is ``(marker keys, fields)``: a record that carries
#: every marker key is of that kind, and the empty tuple matches every record. A
#: field counts only on its own kind of record, so an operator's ``value`` or
#: ``created`` on another record is still reported.
#:
#: A writer that adds a field adds it here;
#: ``tests/test_own_record_fields.py`` runs every writer and fails otherwise. The
#: contact fields a writer stores (:data:`CONTACT_DATA_FIELDS`) are not listed:
#: they are data, and a rule declares them.
OWN_RECORD_FIELDS: tuple[tuple[tuple[str, ...], frozenset[str]], ...] = (
    # Any record: the bookkeeping keys, and where each stored value came from.
    ((), EXCLUDED_RECORD_BOOKKEEPING_FIELDS | {"field_sources"}),
    # A contact record minted or migrated for a named entity. ``name`` is the
    # record's own title there ("<entity> \u2014 contact record").
    (("contact_of",), frozenset({"contact_of", "name"})),
    # A parked attribution suspect (:func:`athenaeum.pii_attribution.park_suspect`
    # and :func:`athenaeum.pii_attribution.record_suspect_judgement`).
    (
        ("value_key", "target_uid"),
        frozenset(
            {
                "record",
                "value",
                "value_key",
                "target_uid",
                "target_name",
                "writer",
                "disposition",
                "checks",
                "candidates",
                "shadow",
                "updated_at",
                "judgement",
                "placed_on",
                "merged_into",
            }
        ),
    ),
    # One routed value (:func:`athenaeum.storage.markers.render_vault_record`).
    (
        ("record_id", storage.SENSITIVITY_ROUTED_FLAG),
        frozenset(
            {
                "record_id",
                "sensitivity_class",
                storage.SENSITIVITY_ROUTED_FLAG,
                "source_ref",
                "created",
            }
        ),
    ),
    # One value a privacy rule took off a page (:class:`athenaeum.storage.withheld.Card`).
    (
        ("record_id", "rule_field"),
        frozenset({"rule_field", "pages", "state", "on", "seems", "held_in"}),
    ),
)


def own_record_fields(meta: Mapping[str, Any]) -> frozenset[str]:
    """The fields of the record *meta* that athenaeum's own writers put there.

    Read from :data:`OWN_RECORD_FIELDS`, by the kinds of record *meta* is.
    """
    own: frozenset[str] = frozenset()
    for markers, fields in OWN_RECORD_FIELDS:
        if all(key in meta for key in markers):
            own |= fields
    return own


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


def resolve_contact_record_for_uid(
    contacts_root: Path, uid: str, *, filing: bool = False
) -> Path | None:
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

    With *filing*, a record that is not text is passed over (:func:`_scanned_record`).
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
                meta = _scanned_record(path, filing=filing) or {}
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


def named_for(path: Path, meta: Mapping[str, Any]) -> str | None:
    """The person a record without a uid is about when its file is called ``<uid>.md``: the name
    of the file at *path*. ``None`` when *meta*, its fields, has a uid, and ``""`` when the
    fields cannot be read, so that nobody knows (:meth:`ExcludedRecordIndex.broken_about`)."""
    if _normalize_frontmatter_uid(meta.get("uid")):
        return None
    return "" if is_broken_record(path, meta) else path.stem


def is_broken_record(path: Path, meta: Mapping[str, Any]) -> bool:
    """Whether there is text at *path* and no field could be read from it."""
    return not meta and _present(path) and bool(_read_page_text(path).strip())


def _values_in(text: str) -> set[str]:
    """The addresses and numbers in *text*, as identifiers are compared."""
    from athenaeum.sensitivity import email_matches, phone_matches

    return {normalize_identifier(hit.value) for hit in (*email_matches(text), *phone_matches(text))}


def person_records(
    contacts_root: Path, uid: str, *, index: "ExcludedRecordIndex | None" = None
) -> list[Path]:
    """EVERY contact record of the person *uid*, in scan order (athenaeum#4550).

    One person can have several, and any of them can say that they are not to be mailed. A
    record that cannot be read and may be theirs is among them. *index*:
    one already built over *contacts_root*; else the surface is scanned once.

    Looked up as the owner, and each record *index* names is read to compare its uid. A
    reader that reads under its own right takes :meth:`ExcludedRecordIndex.records_of`.
    """
    with internal_listing():
        if index is None:
            return ExcludedRecordIndex(contacts_root).records_of(uid)  # read just now
        return [
            path
            for path in index.records_of(uid)
            if _is_about(path, read_bounce_record(path), uid)
        ]


def _is_about(path: Path, meta: Mapping[str, Any], uid: str) -> bool:
    """Whether the record at *path*, with the fields *meta*, is (still) *uid*'s."""
    said = _normalize_frontmatter_uid(meta.get("uid")) or named_for(path, meta)
    return said in ("", _normalize_frontmatter_uid(uid))  # one that is broken may be theirs


def read_person_records(
    paths: Iterable[Path],
    *,
    uid: str | None = None,
    known: Mapping[Path, dict[str, Any]] | None = None,
    name_files: bool = False,
) -> dict[str, Any]:
    """What the contact records *paths* of one person say, as one record. For reading only.

    The first one that says something counts, except that a do-not-email mark on any of them
    counts, a closed address is closed, and lists are joined. When one cannot be read, nobody
    knows what it says about mail, so the person is not to be mailed. The reason says which
    file it is only with *name_files*, for a caller who is given the contact details: the name
    of such a file is made from an address. The log names it always, once.

    With *uid*, a record that is not that person's any more is left out. *known*: records the
    caller has read already. Each other one is read once, under the caller's right.
    """
    joined: dict[str, Any] = {}
    for path in paths:
        meta = known[path] if known and path in known else read_bounce_record(path)
        if uid is not None and not _is_about(path, meta, uid):
            continue
        if is_broken_record(path, meta):
            if path not in _BROKEN_TOLD:
                _BROKEN_TOLD.add(path)
                log.warning("contact record %s cannot be read; repair it", path.name)
            which = f" ({path.name})" if name_files else ""
            why = f"a contact record of this person cannot be read{which}; repair it"
            meta = {DO_NOT_EMAIL_FIELD: {"value": True, "source": "athenaeum", "reason": why}}
        joined = _with_record(joined, meta) if joined else dict(meta)
    return joined


#: The broken records the log has named, in this process.
_BROKEN_TOLD: set[Path] = set()

#: The end of a record's own ``identifier``, at the top of it.
_OWN_CLOSE = ("valid_until", "bounce_diagnostic", "reason")

#: What a record says of each of its addresses, as a list of entries with an ``identifier``.
_ENTRIES_PER_ADDRESS = (
    IDENTIFIER_VALIDITY_FIELD,
    CONTACT_CLASSIFICATION_FIELD,
    IDENTIFIER_RELATION_FIELD,
)


def _with_record(joined: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """*joined* with what *meta*, another record of the same person, says."""
    joined, meta = close_as_entry(joined), close_as_entry(meta)
    out = dict(joined)
    for name, value in meta.items():
        there = out.get(name)
        if name == DO_NOT_EMAIL_FIELD:
            if not _do_not_email_from_record_meta(out).marked:
                out[name] = value
        elif there is None:
            out[name] = value
        elif value is None or value == there:
            continue
        elif name in _ENTRIES_PER_ADDRESS:
            entries = [*(there if isinstance(there, list) else [there]), *_listed(value)]
            out[name] = sorted(entries, key=lambda entry: _reads_first(name, entry))
        elif isinstance(there, Mapping) and isinstance(value, Mapping):
            out[name] = _with_keys(there, value)
        elif isinstance(there, list) or isinstance(value, list) or name in CONTACT_DATA_FIELDS:
            known = {normalize_identifier(str(item)) for item in _listed(there)}
            out[name] = _listed(there) + [
                item for item in _listed(value) if normalize_identifier(str(item)) not in known
            ]
    return out


def close_as_entry(meta: dict[str, Any]) -> dict[str, Any]:
    """*meta* with the end at its top, which is about its own ``identifier`` only, as an entry
    for that address: beside another record it would be about the wrong one."""
    identifier = str(meta.get("identifier") or "").strip()
    if not identifier or meta.get("valid_until") is None:
        return meta
    out = {name: value for name, value in meta.items() if name not in _OWN_CLOSE}
    entry = {name: meta[name] for name in (*_OWN_CLOSE, "source", "observed_at") if name in meta}
    entries = [e for e in _listed(meta.get(IDENTIFIER_VALIDITY_FIELD) or []) if e]
    out[IDENTIFIER_VALIDITY_FIELD] = [*entries, {"identifier": identifier, **entry}]
    return out


def _listed(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else [value]


def _with_keys(there: Mapping[Any, Any], more: Mapping[Any, Any]) -> dict[Any, Any]:
    """*there* and the keys only *more* has, also one level down, as in the sections."""
    out = {**more, **there}
    for key in there.keys() & more.keys():
        if isinstance(there[key], Mapping) and isinstance(more[key], Mapping):
            out[key] = {**more[key], **there[key]}
    return out


def _reads_first(name: str, entry: Any) -> int:
    """A reader takes the first entry about an address: a closed one, or the class that counts
    for more, has to come first."""
    if not isinstance(entry, dict):
        return 0
    if name == IDENTIFIER_VALIDITY_FIELD:
        return 0 if valid_until_expired(entry, None) else 1
    if name == CONTACT_CLASSIFICATION_FIELD:
        return _classification_rank(str(entry.get("usage_class", "") or ""))
    return 0


class TolerantRecordIndex(ExcludedRecordIndex):
    """An index that lists the records it cannot read and goes on, so that one hides no other
    (athenaeum#4556). For a caller that says so, or refuses, when there is one."""

    def __init__(self, contacts_root: Path) -> None:
        super().__init__(contacts_root, filing=True)
        self._unopened: dict[Path, str] = {}

    def unopened(self) -> dict[Path, str]:
        """Those that cannot be opened, and why: nobody knows whose they are."""
        self._ensure_loaded()
        return dict(self._unopened)

    def _index_record(self, path: Path) -> None:
        try:
            super()._index_record(path)
        except AccessDenied:
            raise
        except OSError as exc:
            self._unreadable.append(path)
            # The reader's own text says more than a list of reasons needs.
            self._unopened[path] = (exc.strerror or type(exc).__name__).partition(":")[0]
            self._broken_text[path] = "", set()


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
    ``recall(include_sensitive=True)`` (:mod:`athenaeum.recall_service`'s excluded-facts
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

    ``contact_record`` says whether there is a contact record, and ``None`` when none was
    looked up. ``contact_record_path`` names its file, and only together with the contact
    details: such a file is named after an address, so without them it is ``None``. No record is
    never an error, per the issue's "person whose contact record does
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
    #: Whether there is a contact record; ``None`` when none was looked up.
    contact_record: bool | None = None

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
            "contact_record": self.contact_record,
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

    for field_name in storage.resolve_excluded_fields(surface_class, config, record_meta):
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
    contact_records: Sequence[Path],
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
    return _joined_read(
        uid,
        page_path,
        contact_records,
        include_excluded=include_excluded,
        wanted_classes=wanted_classes,
        surface_class=surface_class,
        config=config,
    )


def _joined_read(
    uid: str,
    page_path: Path,
    records: Sequence[Path],
    *,
    include_excluded: bool,
    wanted_classes: frozenset[str] | None,
    surface_class: str,
    config: dict[str, Any] | None,
) -> EntityRead:
    """The read of the page at *page_path* joined to all contact *records* of its person."""
    frontmatter, body = parse_frontmatter(_read_page_text(page_path))
    if not records:
        record_meta: dict[str, Any] = {}
    elif include_excluded:
        record_meta = read_person_records(records, name_files=True)
    else:
        # athenaeum#3486 disposition: a withheld read still needs the record's field
        # names for its redaction markers and its do-not-email state, and no value
        # leaves (``include_excluded`` is False here); read it as the owner.
        with internal_listing():
            record_meta = read_person_records(records)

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
        # A page that is its own record is named by ``page_path`` already.
        contact_record_path=(
            records[0] if records and (include_excluded or records[0] == page_path) else None
        ),
        contact_record=bool(records),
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
    except (ValueError, OSError):
        return unplaceable
    try:
        # A mapping over *config* alone: it reads no file.
        surface = storage.surface_class_for_page_class(page_type, config)
    except ValueError:
        return unplaceable
    try:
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
        declared = storage.resolve_excluded_fields(surface, config, None)
        names = {*read.contact, *frontmatter, *declared}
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
      neither exists (the mint case); another name when a record of somebody
      else has that one (:func:`free_record_path`). A ``{uid}.md`` that names
      nobody is read as it is, so that a writer keeps what is in it.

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

    canonical_path = free_record_path(surface_root / f"{uid}.md", uid, damaged=True)
    if _present(canonical_path):  # named after *uid*, and names nobody else
        meta, body = parse_frontmatter(_read_page_text(canonical_path))
        return canonical_path, (meta if isinstance(meta, dict) else {}), body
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
    named = storage.rule_target_names(config, page_type)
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
        page_type = str(frontmatter.get("type") or "").strip()
        surface = storage.surface_class_for_page_class(page_type, config)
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
    :func:`athenaeum.storage.resolve_excluded_fields`'s per-class policy rather than the fixed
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
    #: A page in a private store is asked for with the caller's right to that store, which
    #: is not the right to the contact record (athenaeum#4486).
    page_included = include_excluded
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
    records: list[Path] = []
    stale = False
    others: list[Path] = []
    if excluded_index is not None:
        # athenaeum#4229: the index is a cache; the record it names is read again and
        # its uid compared, and a candidate that carries another uid sends the read
        # to the records themselves.
        records = person_records(excluded_index.contacts_root, uid, index=excluded_index)
        if not records and _normalize_frontmatter_uid(uid):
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
            records = person_records(contacts_root, uid)
        else:
            # The records are the pages themselves, so the one that could be this
            # uid's is the page already found: reading the rest of the wiki to
            # find it again costs a parse of every page.
            pages = [
                p for p in entity_index.pages_by_uid(uid) if contacts_root in p.parents
            ]
            if pages:
                records, others = pages[:1], pages[1:]
            if others:
                log.warning(
                    "uid %r resolves to %d contact records; annotating the first "
                    "(%s). See resolve_contact_record's docstring for the same "
                    "shared-value posture.",
                    _normalize_frontmatter_uid(uid),
                    len(pages),
                    pages[0].name,
                )
    read = _entity_read_from_indexes(
        uid,
        entity_index=entity_index,
        contact_records=records,
        include_excluded=include_excluded,
        wanted_classes=frozenset(usage_classes) if usage_classes is not None else None,
        surface_class=surface_class,
        config=config,
    )
    if read is None:
        return _vault_page_read(
            uid,
            store,
            page_included,
            config,
            find_vault_record,
            records=records,
            surface_class=surface_class,
            wanted_classes=frozenset(usage_classes) if usage_classes is not None else None,
        )
    if contacts_withheld:
        return replace(
            read,
            redactions=(),
            contact_record_path=None,
            contact_record=None,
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

    A page a privacy rule sent whole to a vault is looked for first, in the folder that
    holds only such pages (athenaeum#4486): there it is a page whatever its type is. A
    caller who may not read the vault finds none there, as for a uid that no page has.
    """
    knowledge_path = store.directory()
    for vault, folder in storage.whole_page_folders(config, knowledge_path):
        # Asked before the uid is looked at: the answer is the same for any uid.
        if store.read_refusal(vault) is not None:
            continue
        with internal_listing():
            path = (find_record or resolve_contact_record_for_uid)(folder, uid)
        if path is not None:
            return path
    for vault, root in vault_page_roots(config, knowledge_path).items():
        if storage.is_refused_location(store, vault):  # asked first, as above
            continue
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
    #: A privacy rule sent the page there (athenaeum#4486). Its contact record is still the
    #: record of a page, with its own right to read.
    by_rule: bool = False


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
    return VaultPageHolder(
        storage.vault_of_page(store, config, page), page.parent.name == storage.WHOLE_PAGES_DIR
    )


def _vault_page_read(
    uid: str,
    store: storage.StorageFacade,
    include_excluded: bool,
    config: dict[str, Any] | None,
    find_record: RecordFinder | None = None,
    *,
    records: Sequence[Path] = (),
    surface_class: str = "",
    wanted_classes: frozenset[str] | None = None,
) -> EntityRead | None:
    """The read of a whole page held in a vault (athenaeum#3174).

    Only for a page type a ``storage.routes`` rule sends whole to a vault
    (:func:`vault_page_path`); any other uid with no wiki page stays "not
    found". With *include_excluded* the page's frontmatter and body are
    returned; without it the result says the page exists and is withheld, and
    carries no field value, no body and not the page's file name.

    A page a privacy rule sent there (athenaeum#4486) was public before, joined to the
    entity's contact record. *record_path* is that record, ``None`` when the caller may not
    read it: then nothing it holds is reported, no mark and no count, as for a public page.
    Its values are returned only when it is in the page's own vault, the one the caller was
    checked for; elsewhere the read says that they exist. A do-not-email mark on the page
    itself is reported also when the page is withheld.
    """
    page_path = vault_page_path(store, config, uid, find_record=find_record)
    if page_path is None:
        return None
    by_rule = page_path.parent.name == storage.WHOLE_PAGES_DIR
    if not by_rule:
        records = ()
    if include_excluded:
        storage.require_declared_for_sensitive_read(config)
    if records and include_excluded:
        vault = storage.vault_of_page(store, config, page_path)
        return _joined_read(
            uid,
            page_path,
            records,
            include_excluded=vault == storage.vault_of_page(store, config, records[0]),
            wanted_classes=wanted_classes,
            surface_class=surface_class,
            config=config,
        )
    if not include_excluded:
        marked = False
        if by_rule:
            with internal_listing():  # only whether a mark is there leaves
                marked = do_not_email_state(
                    read_person_records(records),
                    parse_frontmatter(_read_page_text(page_path))[0],
                ).marked
        return EntityRead(
            uid=uid,
            page_path=page_path.parent,
            frontmatter={},
            body="",
            contact={},
            redactions=(),
            contact_included=False,
            contact_record_path=None,
            do_not_email=DoNotEmailState(marked=marked),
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
        contact_record=True,
        do_not_email=do_not_email_state(None, frontmatter) if by_rule
        else DoNotEmailState(marked=False),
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
    ``uid`` is the FIRST matching record's, matching
    :meth:`ExcludedRecordIndex.by_identifier`'s first-wins posture; the marks are
    those of every person who has the address (athenaeum#4550); the flag is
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
    broken = index.broken_about("", [identifier])
    if not matches and not broken:
        # Stated, not inferred: `known=False` with every fact field unset. This
        # is NOT "no marks against them".
        return IdentifierFacts(identifier=identifier, known=False)
    # athenaeum#4550: the address can be on the records of several people, and each of them
    # can have others without it. A mark on any of those, or on their pages, counts.
    known = {path: read_bounce_record(path) for path in matches}
    uids = dict.fromkeys(
        _normalize_frontmatter_uid(meta.get("uid")) or named_for(path, meta) or ""
        for path, meta in known.items()
    )
    own = [path for uid in uids for path in index.records_of(uid)]
    meta = read_person_records(dict.fromkeys([*matches, *own, *broken]), known=known)
    page_frontmatter: dict[str, Any] | None = None
    for page_path in [locate(uid) for uid in uids if uid] if locate is not None else []:
        if page_path is None or _do_not_email_from_page(page_frontmatter).marked:
            continue
        found = read_bounce_record(page_path)
        if page_frontmatter is None or _do_not_email_from_page(found).marked:
            page_frontmatter = found
    record_path = matches[0] if matches else None
    first = known[matches[0]] if matches else {}
    uid = str(first.get("uid", "")).strip() or None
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
    index: ExcludedRecordIndex | None = None
    for uid in uids:
        if entity_index is None or index is None:
            # Built on the FIRST uid, not at call time: a caller whose
            # candidate list came back empty (a quiet week for the weekly
            # enrichment job) then pays nothing at all rather than a full
            # O(corpus) pass to read zero entities.
            entity_index = load_entity_index(
                store, reader=reader
            )
            index = ExcludedRecordIndex(
                storage.records_root_for_read(store, config, surface_class=surface_class)
            )
        yield (
            uid,
            _entity_read_from_indexes(
                uid,
                entity_index=entity_index,
                contact_records=index.records_of(uid),
                include_excluded=include_excluded,
                wanted_classes=wanted_classes,
                surface_class=surface_class,
                config=config,
            ),
        )


__all__ = [
    "PII_ENTITY_CLASS",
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
    "find_inline_phones",
    "has_masked_address",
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
    "default_bounce_record_path",
    "free_record_path",
    "read_bounce_record",
    "is_bounced",
    "mark_bounced",
    "CONTACT_IDENTIFIER_FIELDS",
    "IDENTIFIER_VALIDITY_FIELD",
    "FOLDED_INTO_FIELD",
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
    "OWN_RECORD_FIELDS",
    "own_record_fields",
    "ExcludedRecordIndex",
    "excluded_surface_root",
    "assemble_excluded_read",
    "resolve_contact_record_for_uid",
    "person_records",
    "read_person_records",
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
