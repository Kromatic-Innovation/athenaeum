# SPDX-License-Identifier: Apache-2.0
"""Qualified-name entity-split detection over the compiled wiki (issue athenaeum#1577).

The shape this catches
----------------------

A bare entity name and the SAME name carrying a parenthetical qualifier —
``Keelbridge`` and ``Keelbridge (rollout)``, ``JTBD`` and
``JTBD (Jobs to Be Done)``, ``ORCA`` and
``ORCA (Online Resources & Coaching Awesomeness)`` — living as two pages of
the same ``type``. That is one entity written down twice, and the split
costs RETRIEVAL, not merely tidiness: issue athenaeum#1570's fixture measures
recall@5 = 0.5 over the consolidated entity, because the bare page ranks and
the qualified page holding the other half of the facts does not appear.

Why a NAME-structure signal, and not the existing paths
-------------------------------------------------------

* :mod:`athenaeum.name_collisions` (issue athenaeum#1170) matches ``name:``
  EXACTLY. ``Keelbridge`` != ``Keelbridge (rollout)``, so it never fires.
* :mod:`athenaeum.wiki_dedupe` proposes pairs from MiniLM embeddings. Two
  separate reasons it never fires on this shape, both measured rather than
  assumed:

  1. Its :data:`~athenaeum.wiki_dedupe.DEDUPE_CANDIDATE_TYPES` is
     ``{concept, reference, principle}``. On the live corpus ``project``
     (848 pages), ``company`` (1,887) and ``tool`` (716) are outside it
     entirely, and the observed instance (issue athenaeum#1568) was a
     ``project``.
  2. Issue athenaeum#1251 measured the merge-worthiness gate on 28,951 live
     candidate pairs and found 99.6% at ZERO containment — the corpus is
     prose-summarising, so verbatim-echo signals do not fire. A bare page
     and its qualified sibling describe DIFFERENT facts about one entity;
     there is no echo to contain.

So the signal has to be structural, and it is deliberately cheap: a glob and
a regex. No LLM, no vectors, no network — the same posture as
:mod:`athenaeum.name_collisions`, and for the same reason (a wiki-dedupe
failure must never suppress this detector, and vice versa).

This module PROPOSES; it never decides
---------------------------------------

athenaeum#715's doctrine — "similarity's only job is proposing pairs" —
applies with more force here, not less, because a parenthetical is a WEAKER
signal than an exact name match. Measured on the live corpus, the rule
produces two genuinely different populations that it cannot tell apart:

* **expansions / synonyms** — ``JTBD (Jobs to Be Done)``,
  ``Electronic Arts (EA)``, ``Center for Creative Leadership (CCL)``. One
  entity, twice. These want a merge.
* **scope or phase qualifiers** — ``Fujitsu (2nd Contract)``,
  ``Credit Sesame (Retainer)``. Arguably one company and several
  engagements; a human may well resolve these as ``specialization`` or
  reject them outright.

Distinguishing those two is a judgement about the WORLD, not about the
string, and this module does not pretend to make it. Every hit is therefore
written to ``wiki/_pending_merges.md`` and left there. Nothing in this
module calls :func:`athenaeum.merge_resolution.resolve_merge`, and it has no
auto-merge switch to turn on — contrast
:func:`athenaeum.name_collisions.resolve_name_collisions`, whose exact-name
collisions CAN be auto-folded under an operator flag. ``docs/north-star.md``
§2.8: humans adopt anything irreversible through the one queue.

Confidence is written as :data:`QUALIFIED_NAME_CONFIDENCE` (0.5) rather than
name-collision's 1.0, and that number is a claim about this signal's
measured precision, not a knob: roughly half the live hits are the
scope/phase population above.

The draft body is CONCATENATED, never synthesised
--------------------------------------------------

:func:`~athenaeum.pending_merges.write_pending_merge` requires a
``draft_merged_body``. Unlike :mod:`athenaeum.name_collisions` — where the
absorbed pages "add nothing" by construction, so the canonical page's own
text IS the merged text — the qualified page here carries facts the bare
page lacks. That is the entire point of the retrieval asymmetry.

:func:`build_draft_body` therefore appends the qualified page's body
VERBATIM under its own heading. No summarisation, no rewriting, no model
call: a reviewer sees both halves and writes the real fold. A merged body
that dropped the qualified page's facts would enact exactly the data loss
this issue exists to stop.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

from athenaeum import storage
from athenaeum.merge_settings import resolve_rejected_merge_cooldown_days
from athenaeum.models import parse_frontmatter, resolve_page_type
from athenaeum.page_relations import read_relations
from athenaeum.page_settings import (
    resolve_page_recompile_rejoin_fraction,
    resolve_page_size_threshold_chars,
)
from athenaeum.storage import BackendKeyError, dir_view, local, read_file
from athenaeum.t1_census import T1_UNSCREENED_NAME_STRUCTURE, get_t1_census

#: Storage failures that mean "this page could not be read" (the old ``OSError`` branches).
_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError)


def _read_page_text(path: Path) -> str:
    """The UTF-8 text of the page at *path*; raises like ``Path.read_text`` did on
    anything unreadable (``OSError`` family, ``UnicodeDecodeError``)."""
    raw = read_file(path)
    if raw is None:
        raise FileNotFoundError(str(path))
    return raw.decode("utf-8")

if TYPE_CHECKING:
    from athenaeum.prior_rulings import PriorRuling

log = logging.getLogger(__name__)

#: Page ``type`` values this scan considers.
#:
#: A POSITIVE set rather than an exclusion list, so a new entity type is
#: silently out of scope until someone opts it in deliberately. Derived from
#: the live-corpus type histogram (25,503 pages, 2026-09-10):
#:
#: * ``concept`` / ``reference`` / ``principle`` — the three
#:   :data:`athenaeum.wiki_dedupe.DEDUPE_CANDIDATE_TYPES` already treat as
#:   merge candidates on the embedding path.
#: * ``company`` / ``project`` / ``tool`` / ``incident`` / ``source`` /
#:   ``preference`` / ``team`` — entity classes where a parenthetical
#:   qualifier is the observed split shape. ``project`` is the class the
#:   originating report (issue athenaeum#1568) was in.
#:
#: ``person`` is EXCLUDED on two independent grounds, either of which would
#: be sufficient: it is 17,381 of the 25,503 pages, and person contact data
#: is routed to a separate excluded storage surface (issues athenaeum#864,
#: athenaeum#883). Its parenthetical hits are also the wrong shape —
#: ``Betsy Kochanski (Streeter)``, ``Patrick Cutliffe (帕特里克·卡特利夫)``
#: are née-names and transliterations, which are ALIAS material, not entity
#: splits. ``auto-memory`` is excluded because it is raw intake awaiting
#: compilation rather than a compiled entity page.
NAME_STRUCTURE_CANDIDATE_TYPES: frozenset[str] = frozenset(
    {
        "concept",
        "reference",
        "principle",
        "company",
        "project",
        "tool",
        "team",
        "incident",
        "source",
        "preference",
    }
)

#: Confidence stamped on every proposal this module writes. See the module
#: docstring: deliberately below :mod:`athenaeum.name_collisions`'s 1.0,
#: because an exact name match is certain and a parenthetical is not.
QUALIFIED_NAME_CONFIDENCE = 0.5

#: ``Base Name (qualifier)``.
#:
#: Non-greedy base plus ``[^()]+`` inside the parens means a name carrying
#: NESTED or multiple parenthetical groups matches only on its final,
#: innermost group — and a name that is nothing BUT a parenthetical
#: (``"(draft)"``) fails, since ``.+?`` needs at least one character before
#: the ``\s*\(``. Anchored at both ends: a parenthetical in the MIDDLE of a
#: name (``Marsa Maroc (500 Startups) notes``) is not a qualifier, it is
#: part of the name.
_QUALIFIER_RE = re.compile(r"^(?P<base>.+?)\s*\((?P<qualifier>[^()]+)\)$")

#: Qualifiers that name an ASSOCIATED GROUP OF PEOPLE, not a facet of the
#: entity. ``X (Team)`` is the people who work on X; it is not X.
#:
#: This is issue athenaeum#1570's negative control, generalised. The fixture
#: states the principle — ``Keelbridge Desk`` is "a standing staffing
#: arrangement, not a phase of any programme, and it continues after the last
#: office has moved", so "a consolidation pass that swallows it has
#: over-merged" — and guards it with a ``team`` ``type:``, which the same-type
#: requirement in :func:`scan_qualified_name_splits` catches for free.
#:
#: The LIVE corpus carries the harder variant the fixture does not: ``Heart``
#: / ``Heart (Team)`` and ``Bell`` / ``Bell (Team)``, both typed ``project``,
#: where the type check cannot help because the split is only in the name.
#: Those were the only two clear false positives in the 37-hit hand review
#: recorded on this issue's PR, and they are the fixture's own negative
#: control wearing a different ``type:``. Encoding the principle rather than
#: leaning on the fixture's incidental typing is what makes the control mean
#: something outside the fixture.
#:
#: Deliberately short, lower-cased, and matched WHOLE — not a substring, so
#: ``Keelbridge (rollout team briefing)`` is unaffected. A qualifier this set
#: does not name is not thereby endorsed; it is merely proposed, and a human
#: still decides.
_GROUP_QUALIFIERS: frozenset[str] = frozenset(
    {"team", "desk", "rota", "crew", "squad", "staff", "the team"}
)


def normalize_name(name: str) -> str:
    """Case- and whitespace-insensitive comparison key for a ``name:`` value.

    ``casefold`` rather than ``lower`` (Unicode-correct for the non-ASCII
    names the live corpus actually carries), and internal whitespace runs
    collapse to a single space so ``"Keelbridge  (rollout)"`` and
    ``"Keelbridge (rollout)"`` compare equal.
    """
    return " ".join(name.split()).casefold()


def split_qualifier(name: str) -> tuple[str, str] | None:
    """``"Keelbridge (rollout)"`` -> ``("Keelbridge", "rollout")``.

    Returns ``None`` when *name* carries no trailing parenthetical qualifier,
    when stripping it would leave an empty base, or when the qualifier names
    an associated GROUP rather than a facet of the entity
    (:data:`_GROUP_QUALIFIERS` — the negative control). See
    :data:`_QUALIFIER_RE` for the string shapes deliberately not matched.
    """
    match = _QUALIFIER_RE.match(name.strip())
    if match is None:
        return None
    base = match.group("base").strip()
    qualifier = match.group("qualifier").strip()
    if not base or not qualifier:
        return None
    if normalize_name(qualifier) in _GROUP_QUALIFIERS:
        return None
    return base, qualifier


def is_create_name_variant_of_matched_page(create_name: str, matched_name: str) -> bool:
    """Is *create_name* a NAME-STRUCTURE variant of an already-matched page?

    Issue athenaeum#1657: the create-name gate's deterministic pre-filter for
    whether a tier-2 CREATE is even a candidate for the fold/mint model
    decision (:func:`athenaeum.tiers.gate_create_name_classifications`).
    Two independent, name-string-only tests, either sufficient:

    1. *create_name* carries a trailing parenthetical qualifier
       (:func:`split_qualifier`) whose BASE equals *matched_name*, case-
       and-whitespace-folded (:func:`normalize_name`) — the live "``Name``
       / ``Name (qualifier)``" shape this module's docstring already
       documents for the compiled-wiki scan, applied here at INTAKE
       instead of after the fact.
    2. One of the two names is a WHOLE-TOKEN prefix of the other, compared
       case-folded — ``"Bracklemoor"`` is a token-prefix of ``"Bracklemoor
       Transit Study"``; ``"Bracklemoorish"`` is not (no token boundary).

    Deliberately splits only *create_name*'s own qualifier, not
    *matched_name*'s — this asks "is my new name a variant of an EXISTING
    page", not a general is-either-a-variant-of-the-other test. The
    token-prefix check already covers the symmetric shape a reversed split
    would add (a bare create against an already-qualified matched page).

    No LLM, no I/O, no config — same posture as :func:`split_qualifier`
    itself. This function only PROPOSES that a candidate is worth putting
    in front of the fold/mint model; it never decides fold or mint itself.
    """
    matched_norm = normalize_name(matched_name)
    split = split_qualifier(create_name)
    if split is not None:
        base, _qualifier = split
        if normalize_name(base) == matched_norm:
            return True
    create_tokens = normalize_name(create_name).split()
    matched_tokens = matched_norm.split()
    if not create_tokens or not matched_tokens:
        return False
    if len(create_tokens) <= len(matched_tokens):
        shorter, longer = create_tokens, matched_tokens
    else:
        shorter, longer = matched_tokens, create_tokens
    return longer[: len(shorter)] == shorter


@dataclass(frozen=True)
class QualifiedNameSplit:
    """One ``bare`` / ``bare (qualifier)`` pair of same-typed wiki pages.

    ``bare_path`` is the proposal's canonical side: the base name is the
    wider scope, so the qualified page folds INTO it rather than the other
    way round. That direction is structural, not a heuristic — it is read
    straight off which of the two names is a prefix of the other.
    """

    page_type: str
    bare_path: Path
    bare_name: str
    qualified_path: Path
    qualified_name: str
    qualifier: str

    @property
    def sources(self) -> list[str]:
        """Both member paths, canonical side first."""
        return [str(self.bare_path), str(self.qualified_path)]


@dataclass(frozen=True)
class _CandidatePage:
    path: Path
    name: str
    page_type: str
    text: str
    body: str


def _load_candidates(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> list[_CandidatePage]:
    """Every ``wiki/<slug>.md`` page eligible for this scan.

    Mirrors :meth:`athenaeum.models.EntityIndex._load`'s traversal — a flat
    (non-recursive) glob skipping ``_``-prefixed sidecars — plus the
    exclusions :func:`athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`
    applies, so a page an operator archived, superseded, hand-flagged
    ``pii``, or marked a ``pointer_stub`` is never proposed here either.

    :func:`~athenaeum.contact_patterns.is_pii_flagged` and
    :func:`~athenaeum.authority.is_pointer_stub` are IMPORTED from their
    existing homes rather than re-implemented, so a change there applies
    here. The ``archived`` tag and ``superseded_by`` tests have no shared
    home to import — they are inline predicates at both call sites.

    When *config* is supplied, the storage-adapter corpus policy
    (issue athenaeum#429) is also consulted: a page whose class routes to a
    surface with ``merge_eligible=False`` is dropped even though it sits in
    ``wiki/``. That is fail-closed defense-in-depth for the excluded
    surfaces (issues athenaeum#864, athenaeum#883, athenaeum#885,
    athenaeum#886) — a class an operator routed off-corpus must never reach
    ``_pending_merges.md``, and this scan is default-ON so it would
    otherwise get there on the next nightly run. ``config=None`` skips the
    consult entirely, exactly as ``discover_wiki_dedupe_candidates`` does,
    so a test calling this with no config is unaffected.

    The one exclusion deliberately NOT carried over is athenaeum#1252's
    body-length floor. That floor exists to keep near-empty pages out of an
    EMBEDDING comparison, where a short body produces a meaningless vector.
    A short qualified page is still a real entity split — a one-line
    ``X (rollout)`` stub is arguably the clearest case — and the signal here
    reads names, not bodies.
    """
    from athenaeum.authority import is_pointer_stub
    from athenaeum.contact_patterns import (
        is_pii_flagged,
    )
    from athenaeum.storage import is_merge_eligible

    wiki_root = store.directory("wiki", location=location)
    pages: list[_CandidatePage] = []
    names = sorted(
        m.key.name
        for m in dir_view(wiki_root).pages.list(hidden=True)
        if "/" not in m.key.name and not m.key.name.startswith(("_", "auto-"))
    )
    for page_name in names:
        path = wiki_root / page_name
        try:
            text = _read_page_text(path)
        except (*_READ_ERRORS, UnicodeDecodeError):
            continue
        meta, body = parse_frontmatter(text)
        if not isinstance(meta, dict) or not meta:
            continue
        page_type = str(meta.get("type") or "")
        if page_type not in NAME_STRUCTURE_CANDIDATE_TYPES:
            continue
        if config is not None and not is_merge_eligible(page_type, config):
            continue
        if is_pii_flagged(meta) or is_pointer_stub(meta):
            continue
        if meta.get("superseded_by"):
            continue
        tags_raw = meta.get("tags") or []
        tags = [str(t).lower() for t in tags_raw] if isinstance(tags_raw, list) else []
        if "archived" in tags:
            continue
        name = str(meta.get("name") or "").strip()
        if not name:
            continue
        pages.append(
            _CandidatePage(path=path, name=name, page_type=page_type, text=text, body=body)
        )
    return pages


def exceeds_split_rejoin_bound(
    *,
    bare_meta: Mapping[str, object],
    bare_body: str,
    qualified_meta: Mapping[str, object],
    qualified_body: str,
    config: dict[str, Any] | None = None,
) -> bool:
    """Would folding *qualified* back into *bare* rejoin a split-created
    sub-page the applier (issue athenaeum#2540) just made (AC12)?

    True only when BOTH hold: *qualified* names *bare*'s own uid as its
    parent VIA ``"split"`` (:func:`athenaeum.page_relations.read_relations`
    -- the exact relation :mod:`athenaeum.page_recompile_apply` writes, not
    every ``attach``/``fold``/``manual`` parent link), AND their combined
    size is above :func:`athenaeum.page_settings.resolve_page_recompile_rejoin_fraction`
    of :func:`athenaeum.page_settings.resolve_page_size_threshold_chars`. A
    ``False`` return means :func:`scan_qualified_name_splits` proposes the
    pair exactly as before this issue -- in particular, an ordinary
    "one entity written down twice" qualified-name pair with no recorded
    relation at all is untouched.

    This is deliberately narrower than
    :func:`merged_body_within_page_size_threshold` (which gates the WHOLE
    scan on the full threshold and is explicitly "deliberately not wired
    into" it): that predicate would also suppress a genuine duplicate pair
    that happens to be large, which athenaeum#1581 reserves for a separate
    decision. This one only ever fires for a page the SPLIT machinery
    itself created, at a smaller FRACTION of the threshold -- stopping the
    scan from immediately re-proposing the merge the oversize gate would
    just split back apart (the same oscillation that predicate's own
    docstring names), without changing behaviour for any other pair.
    """
    qualified_uid = str(qualified_meta.get("uid") or "")
    if not qualified_uid:
        return False
    # `via` is recorded on the PARENT's own `related` row, not on the
    # child's `parent:` key -- read_relations leaves a child-side via
    # unknown by design (see its own docstring), so this reads the BARE
    # page's children, not the qualified page's parent pointer.
    child_ref = next(
        (c for c in read_relations(bare_meta).children if c.uid == qualified_uid), None
    )
    if child_ref is None or child_ref.via != "split":
        return False
    threshold = resolve_page_size_threshold_chars(config)
    fraction = resolve_page_recompile_rejoin_fraction(config)
    combined = len(bare_body) + len(qualified_body)
    return combined > threshold * fraction


def scan_qualified_name_splits(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> list[QualifiedNameSplit]:
    """Every ``bare`` / ``bare (qualifier)`` same-type pair under the store's wiki.

    Both sides must share a ``type``. That requirement is what keeps the
    negative control in issue athenaeum#1570's Cluster B out: the
    ``Keelbridge Desk`` team page is a standing staffing arrangement that
    outlives the programme, and a consolidation pass that swallows it has
    over-merged. It is excluded here for the more basic reason that its name
    is not ``Keelbridge (...)`` at all — the type check is the second,
    independent guard, not the only one.

    A qualified page with SEVERAL same-type bare twins (the live corpus has
    seven ``ORCA`` pages) yields one pair per twin: each is an independent
    decision for a reviewer, and collapsing them would silently pick a
    canonical side on the reviewer's behalf.

    That has a consequence a reviewer of such a set must know. The proposals
    in a multi-twin set are ALTERNATIVES, not a batch: approving one folds
    the qualified page away, so the remaining blocks in the set name a source
    that no longer exists. Resolve one, then run ``athenaeum decisions
    revalidate`` (:func:`athenaeum.pending_merges.revalidate_pending_merges`)
    to retire the rest, rather than approving several in a row. The bare
    twins in such a set are themselves an EXACT name collision, which is
    :mod:`athenaeum.name_collisions`'s job and usually the thing to resolve
    first.

    Deterministic ordering (by qualified path, then bare path) so a re-run
    over an unchanged corpus proposes in the same order.
    """
    wiki_path = store.directory("wiki", location=location)
    if not local.probe(wiki_path).is_dir:
        return []

    pages = _load_candidates(store, config=config, location=location)
    by_key: dict[tuple[str, str], list[_CandidatePage]] = {}
    for page in pages:
        by_key.setdefault((normalize_name(page.name), page.page_type), []).append(page)

    splits: list[QualifiedNameSplit] = []
    for page in pages:
        parts = split_qualifier(page.name)
        if parts is None:
            continue
        base, qualifier = parts
        for twin in by_key.get((normalize_name(base), page.page_type), []):
            if twin.path == page.path:
                continue
            if exceeds_split_rejoin_bound(
                bare_meta=parse_frontmatter(twin.text)[0],
                bare_body=twin.body,
                qualified_meta=parse_frontmatter(page.text)[0],
                qualified_body=page.body,
                config=config,
            ):
                continue
            splits.append(
                QualifiedNameSplit(
                    page_type=page.page_type,
                    bare_path=twin.path,
                    bare_name=twin.name,
                    qualified_path=page.path,
                    qualified_name=page.name,
                    qualifier=qualifier,
                )
            )
    splits.sort(key=lambda s: (str(s.qualified_path), str(s.bare_path)))
    return splits


def build_draft_body(bare_text: str, qualified_name: str, qualified_body: str) -> str:
    """The bare page's full raw text with the qualified page's body appended.

    *bare_text* is the FULL raw markdown (frontmatter included), because
    :func:`athenaeum.merge_resolution._apply_fold_into_existing` overwrites the
    fold target verbatim with this string — passing a body alone would drop
    the canonical page's own ``uid``/``type``/``name``. Same reasoning, and
    the same trap, as :func:`athenaeum.name_collisions.resolve_name_collisions`
    documents at its ``draft_full_text`` read.

    The qualified body follows under an ``## From "<name>"`` heading, copied
    VERBATIM. See the module docstring: this is a concatenation a reviewer
    edits, not a synthesised merge. Nothing here drops a fact, and nothing
    here invents one.
    """
    return (
        bare_text.rstrip("\n")
        + f'\n\n## From "{qualified_name}"\n\n'
        + qualified_body.strip()
        + "\n"
    )


def fold_target_resolves(
    store: storage.StorageFacade,
    bare_path: Path,
    *,
    location: str | None = None,
) -> bool:
    """Would the derived fold target actually be *bare_path*'s own file?

    :func:`athenaeum.pending_merges.classify_write_kind` and
    :func:`~athenaeum.merge_resolution.resolve_merge` both derive the fold
    target via :func:`athenaeum.pending_merges.resolve_target_page`, whose
    first and — for a bare page like this one — only candidate is
    ``<wiki> / f"{slugify(merge_target_name)}.md"`` (issue athenaeum#1642
    added a ``<uid>-<slug>.md`` fallback that a bare page can never match),
    and :func:`athenaeum.models.slugify` **caps its output at 60 characters**.
    A bare page whose filename stem is longer than that — or whose stem is
    not already a valid slug (mixed case, spaces, punctuation) — therefore
    slugifies to something no file owns. ``write_kind`` is then derived as
    ``create-merged``, and the proposal can only fail ``target_exists`` at
    approve time: a queue entry that wastes a reviewer's decision and can
    never be enacted.

    This is the same trap :func:`athenaeum.name_collisions._fold_target_matches_canonical`
    was added for (issue athenaeum#1170 code review); it is re-checked here
    rather than assumed, because passing a filename stem makes the round trip
    *usually* idempotent, and "usually" is exactly the shape that survives
    review and fails in production. Measured on the live corpus at the time
    of writing: 0 of 35 hits trip this, but the longest participating stem is
    60 characters — precisely at the cap.

    Nothing is enacted either way. A page that fails here is logged and left
    unqueued, which is strictly better than queuing a decision that cannot be
    carried out.
    """
    from athenaeum.models import slugify

    wiki_path = store.directory("wiki", location=location)
    try:
        return (
            local.probe(wiki_path / f"{slugify(bare_path.stem)}.md").resolved
            == local.probe(bare_path).resolved
        )
    except OSError:  # pragma: no cover - defensive, mirrors name_collisions
        return False


def _prior_ruling_for_split(
    split: QualifiedNameSplit,
    rulings: "Sequence[PriorRuling]",
    *,
    cooldown_days: int,
) -> "tuple[PriorRuling | None, PriorRuling | None]":
    """``(in_force, expired)`` human rulings that cover *split* (issue athenaeum#2077).

    Covers the exact source set, and (AC2) a rejection of the SAME qualified
    page against another base page of the same base name and type. Those base
    pages are the ones :func:`scan_qualified_name_splits` groups by
    ``(normalize_name(name), type)`` -- duplicates of each other by
    construction -- so a human who rejected ``Q`` against one of them has
    already ruled on ``Q`` against all of them. The variant match is
    rejections only: an approval folds ``Q`` away, after which it is no longer
    a candidate.
    """
    from athenaeum.prior_rulings import match_rulings, ruling_in_force, source_key

    exact = match_rulings(rulings, split.sources, cooldown_days=cooldown_days)
    in_force, expired = exact.in_force, exact.expired
    if in_force is not None:
        return in_force, expired

    qualified_file = split.qualified_path.name
    bare_norm = normalize_name(split.bare_name)
    own_key = source_key(split.sources)
    for r in rulings:
        if (
            r.decision != "reject"
            or r.sources == own_key
            or len(r.sources) != 2
            or qualified_file not in r.sources
            or normalize_name(r.base_name) != bare_norm
        ):
            continue
        if ruling_in_force(r, cooldown_days=cooldown_days):
            return r, expired
        if expired is None:
            expired = r
    return None, expired


def propose_qualified_name_merges(
    store: storage.StorageFacade,
    *,
    config: dict[str, Any] | None = None,
    dry_run: bool = False,
    location: str | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, int]:
    """Scan for qualified-name splits and QUEUE each as a pending merge.

    *should_stop* is asked before each split is proposed. Once it returns true
    the loop ends; the splits not reached are counted as ``not_reached`` and
    found again by the next scan.

    Every hit is appended to ``<wiki>/_pending_merges.md`` via
    :func:`athenaeum.pending_merges.write_pending_merge` — which is already
    idempotent on the ``(sources, target-name)`` id, so re-running over an
    unchanged corpus never appends a duplicate block — and left UNRESOLVED.

    This function enacts nothing. It does not call ``resolve_merge``, it
    takes no ``auto_merge`` parameter, and it writes no page. The proposal
    surfaces through :func:`athenaeum.decisions.list_pending_decisions` /
    ``list_pending_merges`` and waits for a human, per ``docs/north-star.md``
    §2.8. Issue athenaeum#1577 AC2 pins that as an invariant rather than a
    default.

    ``merge_target_name`` is the bare page's own FILENAME STEM, never its
    ``name:`` frontmatter value — the trap
    :func:`athenaeum.name_collisions._fold_target_matches_canonical` exists
    to catch (issue athenaeum#1170 code review). ``display_name`` carries the
    human-readable name so a reviewer is not shown a slug as the question.

    *dry_run* short-circuits before any write, returning accurate counts.

    A split whose fold target would not resolve to the bare page's own file
    (:func:`fold_target_resolves`) is counted and logged but NOT queued —
    see that function for why such a proposal could only fail at approve.

    A split a human already ruled on is NOT queued (issue athenaeum#2077):
    the exact source set, or the same qualified page against another base
    page of the same base name, rejected within
    :func:`athenaeum.merge_settings.resolve_rejected_merge_cooldown_days` (default:
    forever), or approved at any time. Read from the pending-merges sidecar
    and its archive via :mod:`athenaeum.prior_rulings`. Once the cooldown
    lapses the pair is proposed again with the earlier rejection named in the
    rationale.

    Returns ``{"splits": n, "queued": n, "unfoldable": n, "ruled_out": n}`` —
    ``queued`` is 0 on a dry run, and
    ``splits == queued + unfoldable + ruled_out`` on a real one.
    """
    from athenaeum.audit_on_touch import audit_on_touch
    from athenaeum.merge_privacy import merge_texts
    from athenaeum.name_collisions import union_page_text
    from athenaeum.pending_merges import write_pending_merge

    wiki_path = store.directory("wiki", location=location)
    splits = scan_qualified_name_splits(store, config=config, location=location)
    if dry_run or not splits:
        return {"splits": len(splits), "queued": 0, "unfoldable": 0, "ruled_out": 0}

    merges_path = wiki_path / "_pending_merges.md"
    candidates = _load_candidates(store, config=config, location=location)
    by_path = {page.path: page for page in candidates}
    from athenaeum.prior_rulings import load_prior_rulings

    rulings = load_prior_rulings(store, location=location)
    cooldown_days = resolve_rejected_merge_cooldown_days(config)
    queued = 0
    unfoldable = 0
    ruled_out = 0
    not_reached = 0
    for position, split in enumerate(splits):
        if should_stop is not None and should_stop():
            not_reached = len(splits) - position
            break
        bare = by_path.get(split.bare_path)
        qualified = by_path.get(split.qualified_path)
        if bare is None or qualified is None:  # pragma: no cover - raced deletion
            continue
        if not fold_target_resolves(store, split.bare_path, location=location):
            unfoldable += 1
            log.warning(
                "qualified-name scan: %s / %s is a split, but the fold target "
                "derived from the bare page's stem %r does not resolve to that "
                "page (slugify caps at 60 chars) — not queued, since the "
                "proposal could only fail target_exists at approve",
                split.bare_path.name,
                split.qualified_path.name,
                split.bare_path.stem,
            )
            continue
        in_force, expired = _prior_ruling_for_split(
            split, rulings, cooldown_days=cooldown_days
        )
        if in_force is not None:
            # Issue athenaeum#2077 AC1/AC2: a human already ruled on this.
            ruled_out += 1
            log.info(
                "qualified-name scan: %s / %s not re-proposed -- %s",
                split.bare_path.name,
                split.qualified_path.name,
                in_force.describe(),
            )
            continue
        rationale = (
            f"athenaeum#1577 qualified-name scan: {split.qualified_name!r} is "
            f"{split.bare_name!r} plus the qualifier {split.qualifier!r}, and both "
            f"are type {split.page_type!r} — the entity-split signature. The "
            "qualifier may mark a synonym/expansion (one entity, twice) or a "
            "scope/phase (a genuinely narrower thing); this scan cannot tell "
            "those apart, so a human decides. The draft below concatenates both "
            "bodies verbatim — nothing was summarised. If the qualifier is a "
            "genuinely narrower thing rather than a synonym, 'attach-as-subpage' "
            "(athenaeum#2539) is also available: it attaches the qualified page "
            f"under {split.bare_name!r} as a sub-page instead of folding it away."
        )
        if expired is not None:
            # Issue athenaeum#2077: the cooldown lapsed, so this is a fresh
            # question -- but the reviewer should see the earlier answer.
            rationale += (
                f" Earlier ruling on this pair ({expired.merge_id}): "
                f"{expired.describe()}; the rejection cooldown has since lapsed."
            )
        # Issue athenaeum#1620: deliberately unscreened by T1. This module's own
        # rationale text two lines up says it plainly: the scan "cannot tell
        # those apart, so a human decides" — it exists precisely to route an
        # ambiguity TO a human. T1's only power is to DROP a proposal before
        # the human queue (see `reasoning_screens.t1_screen_rejects_merge_
        # proposal`'s docstring), so screening here could only ever destroy
        # the escalation this scan was built to make — the opposite of its
        # job, and the same "must reach a human" invariant issue athenaeum#1577 AC2
        # already pins (module docstring above: "Nothing in this module
        # calls resolve_merge, and it has no auto-merge switch"). This
        # module also has no LLM client anywhere in its call chain
        # (`propose_qualified_name_merges` takes none) — routing it through
        # T1 would be a new architecture, not a fix. Recorded here so the
        # gap is attributable rather than silent (AC3).
        get_t1_census().record_unscreened(T1_UNSCREENED_NAME_STRUCTURE)
        written = write_pending_merge(
            merges_path,
            audit=audit_on_touch,
            withhold=merge_texts,
            merge_target_name=split.bare_path.stem,
            display_name=split.bare_name,
            sources=split.sources,
            rationale=rationale,
            # The bare page's frontmatter takes the qualified page's fields
            # too (athenaeum#4152): the fold tombstones that page.
            draft_merged_body=build_draft_body(
                union_page_text(bare.text, [qualified.text], config=config),
                split.qualified_name,
                qualified.body,
            ),
            confidence=QUALIFIED_NAME_CONFIDENCE,
            write_kind=None,
            store=store,
            location=location,
        )
        if not written:
            continue  # athenaeum#4154: a tombstoned source queues nothing
        queued += 1

    log.info(
        "qualified-name scan: %d split(s) found, %d queued to %s, %d unfoldable, "
        "%d already ruled on by a human (never auto-applied)",
        len(splits),
        queued,
        merges_path,
        unfoldable,
        ruled_out,
    )
    return {
        "splits": len(splits),
        "queued": queued,
        "unfoldable": unfoldable,
        "ruled_out": ruled_out,
        **({"not_reached": not_reached} if not_reached else {}),
    }


def merged_body_within_page_size_threshold(
    bodies: list[str], *, config: dict[str, Any] | None = None
) -> bool:
    """Would folding *bodies* into one page leave it under the size threshold?

    **The consolidate / decompose boundary** (issue athenaeum#1581, from the
    operator design input recorded on that issue on 2026-09-10). A bare page
    and its ``name (qualifier)`` sibling are the SAME string shape whether
    they are one entity written down twice or a hub with a legitimate facet
    sub-page. No rule reading the name can separate them --
    :func:`split_qualifier` deliberately does not try, and this module's
    docstring records the two populations it cannot tell apart. What
    separates them is SIZE:

    * a short bare page plus a short qualified page is one entity split in
      two, and wants a merge;
    * a long bare page that has grown several phases or facets SHOULD have
      sub-pages, and the qualified page is the correct outcome rather than a
      duplicate.

    The threshold is not a new number. It is
    :func:`athenaeum.page_settings.resolve_page_size_threshold_chars` -- the same
    constant, in the same unit (CHARACTERS of the frontmatter-stripped body,
    ``DEFAULT_PAGE_SIZE_THRESHOLD_CHARS``), that the oversize disposition
    already gates on (issue athenaeum#1657 moved this resolver from
    :mod:`athenaeum.tiers` down to the settings modules to keep this
    module import-acyclic with ``tiers`` once ``tiers`` gained its own
    reason to import THIS module -- see :func:`athenaeum.config.
    resolve_page_size_threshold_chars`'s docstring; it is still reachable as
    ``athenaeum.tiers.resolve_page_size_threshold_chars`` too). Reusing it is
    what makes consolidation and decomposition exact inverses instead of two
    independently-tuned rules that can contradict each other on one page
    pair.

    The APPLICATION POINT differs, and the difference is the whole content of
    this function. :func:`athenaeum.tiers.check_page_size_gate` measures
    ``len(existing_body)`` -- ONE page, as it stands now. This measures the
    PROSPECTIVE SUM over every member of the fold. That is what makes the
    pair a fixed point: a merge this predicate rejects would immediately
    produce a page the oversize gate wants to split back apart, so the system
    would oscillate rather than settle.

    **Deliberately not wired into** :func:`scan_qualified_name_splits`.
    Issue athenaeum#1581 is an EVAL: it states and grades the boundary, it
    does not change what athenaeum#1577's default-ON scan proposes. Wiring it
    is a separate, behaviour-changing decision -- and the eval that would
    grade it (``tests/test_eval_decomposition.py``) is what should justify
    it. Until then the scan over-proposes on long families, which that eval
    records as an observed baseline rather than a passing assertion.
    """
    return sum(len(body) for body in bodies) <= resolve_page_size_threshold_chars(config)


@dataclass(frozen=True)
class CreateNameVariantCandidate:
    """One existing page offered as fold/mint evidence (issue athenaeum#1657).

    Built by :func:`collect_create_name_variant_candidates` from a
    tier-1-matched ``(name, uid_or_name, path)`` triple. ``entity_type`` is
    ``""`` when the candidate page carries no ``type:`` frontmatter at all
    (:func:`athenaeum.models.resolve_page_type`'s own sentinel).
    """

    uid: str
    name: str
    entity_type: str
    body_chars: int
    within_threshold: bool


def collect_create_name_variant_candidates(
    create_name: str,
    tier1_matched_entities: "Sequence[tuple[str, str, Path]]",
    observation: str,
    config: dict[str, Any] | None = None,
) -> list[CreateNameVariantCandidate]:
    """Candidate existing pages *create_name* might fold into (issue athenaeum#1657).

    Walks *tier1_matched_entities* — the SAME ``(name, uid_or_name, path)``
    triples :func:`athenaeum.tiers.tier1_programmatic_match` already
    produced for a raw file, so no second corpus scan is paid — keeping
    only the ones :func:`is_create_name_variant_of_matched_page` accepts as
    a name-structure variant of *create_name*. Deduplicates by uid (a page
    can be reached via more than one matched name/alias key).

    A candidate page that cannot be read (deleted, permissions, bad
    encoding) is silently dropped from the pool — fail-open, matching every
    other frontmatter reader in this module (e.g. ``_load_retired_names`` in
    :mod:`athenaeum.tiers`): an evidence-gathering step must never crash the
    compile over one unreadable file, it only loses that one candidate.

    *observation* is what would be attached to a fold target, so it is
    included (alongside the candidate's own current body) in the
    :func:`merged_body_within_page_size_threshold` call this function makes
    for every candidate — issue athenaeum#1657 AC5's production caller for
    that predicate.

    **Import-boundary note.** This is the canonical implementation, called
    directly from :func:`athenaeum.compile_file.process_one` (the ONLY module
    among this issue's call sites that can safely import
    :mod:`athenaeum.name_structure` — see :mod:`athenaeum.tiers`'s own
    ``gate_create_name_classifications`` docstring for why ``tiers`` and
    ``batch`` cannot: this module's own pre-existing, unrelated
    :func:`write_pending_merge <athenaeum.pending_merges.write_pending_merge>`
    edge (issue athenaeum#1577) makes it reachable FROM
    ``tiers``/``batch`` via ``pending_merges -> audit_on_touch -> audit ->
    batch -> tiers``, so either of those importing this module closes a
    cycle ``tests/test_import_graph_acyclic.py`` forbids). ``batch.py``
    instead injects its own small, behaviourally-equivalent duplicate as
    ``gate_create_name_classifications``'s ``variant_candidate_builder``
    callback — see that duplicate's own docstring in ``batch.py`` and
    ``tests/test_create_name_variant_gate_1657.py``'s parity test.
    """
    seen_uids: set[str] = set()
    candidates: list[CreateNameVariantCandidate] = []
    for name, uid_or_name, fpath in tier1_matched_entities:
        if uid_or_name in seen_uids:
            continue
        if not is_create_name_variant_of_matched_page(create_name, name):
            continue
        try:
            text = _read_page_text(fpath)
        except (*_READ_ERRORS, UnicodeDecodeError):
            continue
        meta, body = parse_frontmatter(text)
        display_name = meta.get("name")
        if not (isinstance(display_name, str) and display_name):
            display_name = name
        seen_uids.add(uid_or_name)
        candidates.append(
            CreateNameVariantCandidate(
                uid=uid_or_name,
                name=display_name,
                entity_type=resolve_page_type(meta),
                body_chars=len(body),
                within_threshold=merged_body_within_page_size_threshold(
                    [body, observation], config=config
                ),
            )
        )
    return candidates


def summarize(splits: list[QualifiedNameSplit]) -> dict[str, Any]:
    """Counts by page type, for the re-scoring script and the run profile."""
    by_type: dict[str, int] = {}
    for split in splits:
        by_type[split.page_type] = by_type.get(split.page_type, 0) + 1
    return {"total": len(splits), "by_type": dict(sorted(by_type.items()))}
