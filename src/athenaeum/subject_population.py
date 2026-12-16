# SPDX-License-Identifier: Apache-2.0
"""Meaning-based ``subject`` population, dry-run by default (athenaeum#1714).

Step 1 of the operator-approved plan for athenaeum#1244: give Gate 1 a real
``subject`` to separate on. athenaeum#1656 deleted the old ``subject := uid``
derivation (``subject_backfill.py`` / ``_cmd_subject.py``) outright, leaving
NO ``subject``-population code path on ``develop`` — this module is that
build, not a replacement of live code (see ``tests/test_subject_backfill.py``,
which still pins the old CLI command gone; this module never resurrects it,
see "CLI surface" below).

**A page's ``subject`` is a MINTED id per real-world thing** (operator
decision 1, recorded 2026-09-16 on this issue) — never a page's own ``uid``,
never an exact-name string. :class:`SubjectRegistry` is the "small subject
registry" the issue asks for: a monotonic id counter plus, per minted id,
the member uids that currently carry it.

**Algorithm** (issue Plan steps 1-8), per entity type (matching
:func:`athenaeum.entity_resolution.resolve_same_subject`'s own type-scoping
convention, via :meth:`athenaeum.models.EntityIndex.pages_of_type`):

1. Seed a "resolved pool" from comparator-eligible pages of this type that
   ALREADY carry a real (non-``undeterminable``) ``subject:`` — an
   idempotent re-run compares new pages against these too, matching the
   issue's own "new/unresolved page against ... existing resolved pages"
   phrasing.
2. For every remaining (subject-less) eligible page of this type, in
   deterministic (filename-sorted) order, call
   :func:`~athenaeum.entity_resolution.resolve_same_subject` against the
   resolved pool so far.
3. ``Match`` -> write the SAME subject id the matched pool member carries.
   The matched page joins the pool under that id.
4. ``Ambiguous`` -> ``subject: undeterminable`` + (on ``--apply``) a pending
   question via :func:`athenaeum.answers.raise_pending_question`. Not added
   to the pool — there is no single confident id to compare future pages
   against.
5. Genuine ``NoMatch`` (a real "nothing plausible" decision, INCLUDING the
   legitimate first-page-of-its-kind case where the pool is empty) -> mint a
   new subject id. The page joins the pool under that new id.
6. A DEGRADED run (embedder unavailable, no confirmer wired, confirmer
   errored, or confirmer named a uid outside its own candidate set) also
   surfaces as ``NoMatch`` from ``resolve_same_subject`` — its return type
   alone cannot tell that apart from step 5's genuine no-match (see its own
   docstring on ``NoMatch``). :func:`_resolve_with_degradation_tracking`
   is the call-site fix: it wraps the *embedder*/*confirm* callables this
   module passes in so THIS caller observes which branch fired, without
   touching ``resolve_same_subject`` itself (out of scope here — this issue
   is a caller, not a resolver change). A degraded outcome always records
   ``subject: undeterminable``, never a mint, never a guess.
7. Ratification (operator decision 2): a subject counts as ratified the
   moment the tier-2 confirmer returns a Match/mint decision — no
   additional human-confirmation gate. :func:`build_tier2_confirm` wires
   :func:`athenaeum.tiers._tier2_confirm_same_subject` in exactly the way
   :func:`athenaeum.tiers.validate_create_name` already wires it into
   ``resolve_same_subject`` for the create path.
8. Scope (operator decision 3): only pages
   :func:`athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates` returns are
   processed — see "Comparator-eligible" below.

**Dry run by default.** :func:`run_subject_population` never writes to
*wiki_root* unless ``apply=True`` is passed explicitly — matching this
issue's own "Dry run by default" section (applying to the live corpus is
athenaeum#1244's own separately-gated step).

**Comparator-eligible, and which predicate this reuses.** ``cluster_comparator
.py``'s own module docstring says :func:`athenaeum.comparator.compare_pages`
(the PAIRWISE wiki-page comparator this issue's "comparator-eligible" refers
to) "is called only from ``wiki_dedupe.py``, ``comparator.py`` ... and
``recompare.py``". :func:`athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`
is that domain's own eligibility predicate (type in
:data:`athenaeum.wiki_dedupe.DEDUPE_CANDIDATE_TYPES`, storage-adapter
``merge_eligible``, not archived/superseded/pointer-stub/pii-flagged, and an
optional min-body-chars floor) — reused here verbatim via a direct call
rather than re-implemented, so this pass can never drift from the actual
wiki-page comparator's own candidate pool. ``cluster_comparator.py`` itself
has no eligibility predicate over wiki pages at all — its domain is
auto-memory clusters, a different input entirely.

**CLI surface: ``athenaeum subject-population``, added by athenaeum#1944.**
This module stayed library-only through athenaeum#1714/athenaeum#1944's
Specify pass — see each function's own docstring above for the algorithm —
and the operator-facing entry point athenaeum#1944 adds lives in a SEPARATE
module, :mod:`athenaeum._cmd_subject_population`, registered as
``add_subject_population_subparser`` in ``cli.py``. Its name is
``subject-population``, never ``subject``: ``tests/test_subject_backfill.py``
still forbids exactly two things — a top-level ``subject`` CLI subcommand,
and any ``--apply`` invocation through it succeeding (the athenaeum#1656
regression this module's own first docstring paragraph names) — and
``subject-population`` is a different literal string, so that test's
assertions are unaffected. The CLI module is dry-run by default (streams a
JSONL report via the ``on_decision`` hook below) and applies, when asked,
only by replaying a previously-collected report (``--from-report PATH
--apply``) at zero LLM spend — never inline with collection. See
:mod:`athenaeum._cmd_subject_population`'s own module docstring for the
full command contract (spend ceiling, provider fail-closed check,
resume/checkpoint, git-repo/RunLock/uncommitted-changes guards on apply).

Layering: L4 (domain/pipeline). Imports :mod:`athenaeum.answers`,
:mod:`athenaeum.entity_resolution`, :mod:`athenaeum.wiki_dedupe` (all L4),
:mod:`athenaeum.models` (L1), :mod:`athenaeum.storage.filestore` (L0),
:mod:`athenaeum.dimensions` (L2, for the shared ``UNDETERMINABLE`` sentinel
— issue athenaeum#1944), and :mod:`athenaeum.search` (L3, for the default
embedder) — all at or below this module's own layer.

**athenaeum#1944 additions (operator CLI precondition work):** an
``athenaeum subject-population`` command (``_cmd_subject_population.py``)
now wraps this module for the operator-facing dry-run/resume/apply pass the
"CLI surface" note above says a future issue should add — note that its
name is NOT ``subject`` (``tests/test_subject_backfill.py`` still pins that
literal token absent from the top-level subcommand choices; this is a
different string). This module itself gained three purely-additive hooks so
the CLI's streaming report, checkpoint/resume, and ratification-evidence
fields never require a second, re-implemented copy of the loop that
actually runs: :func:`build_subject_population_report` grew ``on_decision``
(fires once, synchronously, right after each NEW decision is appended),
``prior_decisions`` (resume: replays previously-decided uids verbatim
instead of re-resolving them, in the exact same page order the original
pass would have reached them, so a killed-and-resumed run's final
``report.decisions`` is byte-identical to an uninterrupted one — see
``tests/test_subject_population.py::TestResume``), ``types``/``limit``
(optional scope narrowing), and ``ceiling_check`` (an injected
"should I stop before the next confirmer attempt" probe; the CLI wires it to
:func:`athenaeum.spend.ceiling_tripped`). :class:`PageDecision` grew
``confirmer_ran``/``top_k_uids`` (what :func:`_resolve_with_degradation_tracking`
already observes per page, now carried through to the report so a later
ratification pass can tell a tier-2-confirmed subject from a below-threshold
mint without re-running the LLM). :class:`SubjectRegistry` grew a
``confirmer_ran`` map (subject id -> bool), additive on disk — a registry
file written before this change has no such key and :meth:`SubjectRegistry.
load` still reads it, defaulting every subject to ``False``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Sequence

import yaml

from athenaeum import storage
from athenaeum.answers import raise_pending_question
from athenaeum.cluster_comparator import auto_memory_root
from athenaeum.dimensions import UNDETERMINABLE_SUBJECT
from athenaeum.entity_resolution import (
    DEFAULT_TOP_K,
    Ambiguous,
    ConfirmFn,
    EmbedFn,
    Match,
    NoMatch,
    ResolutionResult,
    SubjectPage,
    resolve_same_subject,
)
from athenaeum.models import AutoMemoryFile, parse_frontmatter, render_frontmatter
from athenaeum.search import embed_texts
from athenaeum.storage import (
    AccessDenied,
    BackendKeyError,
    ConflictError,
    content_reader_for,
    dir_view,
    load_entity_index,
    local,
    read_file,
    write_file,
)
from athenaeum.verdicts import page_id_for_path
from athenaeum.wiki_dedupe import DEDUPE_CANDIDATE_TYPES, discover_wiki_dedupe_candidates

if TYPE_CHECKING:
    from athenaeum.tiers import LLMBackend, TokenUsage

log = logging.getLogger(__name__)

#: What a degrading read swallows: the old ``OSError`` and ``UnicodeDecodeError`` plus the
#: storage refusals for a name or location it will not read.
_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, BackendKeyError)

#: Attempts of a read-modify-write on a page that changed between the read and the write.
_REWRITE_ATTEMPTS = 3


def _wiki_arg(res: storage.Resolved, wiki: Path) -> Any:
    """What a caller that resolved its wiki to *res* hands a store-taking reader (athenaeum#3919).

    The store, when *res* names its default wiki; a surface's root stays a path, because the
    store alone would drop that location.
    """
    if res.location in (None, storage.DEFAULT_ADAPTER_NAME):
        return res.store
    return wiki


def _decoded(data: bytes) -> str:
    """Text as ``Path.read_text(encoding="utf-8")`` returned it (universal newlines)."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _read_text(path: Path) -> str:
    """The text of *path*; a missing file raises :class:`FileNotFoundError`."""
    data = read_file(path)
    if data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return _decoded(data)


def _rewrite_text(path: Path, plan: Callable[[str], str | None]) -> str | None:
    """Read-modify-write *path*: ``plan(text)`` is the new text, or ``None`` for no change.

    The version is read before the bytes and the write names it, so a page that changed in
    between is never overwritten: the plan is made again from a fresh read, up to
    :data:`_REWRITE_ATTEMPTS` times, and then :class:`ConflictError` is raised. Returns the
    text written, or ``None`` when the page is missing or unreadable (a read error
    degrades, as it always did here) or the plan asked for no change. A write error is
    raised.
    """
    files = dir_view(path.parent).files
    for _ in range(_REWRITE_ATTEMPTS):
        try:
            meta = files.meta(path.name)
            data = files.read(path.name)
            text = None if data is None else _decoded(data)
        except _READ_ERRORS:
            return None
        if meta is None or text is None:
            return None
        updated = plan(text)
        if updated is None:
            return None
        try:
            files.put(path.name, updated.encode("utf-8"), expect=meta.version)
        except ConflictError:
            continue
        return updated
    raise ConflictError(f"{path} kept changing; not rewritten after {_REWRITE_ATTEMPTS} attempts")


#: The literal recorded for an Ambiguous result or a degraded resolver run
#: (issue Plan steps 4/6). Never a guessed subject. Re-exported from
#: :mod:`athenaeum.dimensions` (issue athenaeum#1944) rather than redeclared —
#: that module's ``parsed_coordinate`` must read this exact sentinel to treat
#: it as absent, and it sits below this module in the layering, so the
#: single definition lives there. This name is kept so every existing
#: ``from athenaeum.subject_population import UNDETERMINABLE`` call site
#: (and ``subject_population.UNDETERMINABLE`` attribute access) is
#: unaffected.
UNDETERMINABLE = UNDETERMINABLE_SUBJECT

#: Registry sidecar filename, one per wiki root — "a small subject
#: registry" (operator decision 1). JSON, not YAML/frontmatter: it is not
#: itself a wiki page.
SUBJECT_REGISTRY_FILENAME = "_subject_registry.json"

#: Domain tag prefix for a raw auto-memory cluster member's :class:`SubjectPage.type
#: <athenaeum.entity_resolution.SubjectPage>` (issue athenaeum#1946). A raw
#: file's own ``type:`` frontmatter value (``feedback``/``project``/
#: ``reference``/``user``/``recall``/``unknown``) literally collides with a
#: wiki page's ``type:`` vocabulary (``concept``/``reference``/``principle``)
#: -- ``reference`` is a member of BOTH. Prefixing segregates the raw-member
#: candidate pool from the wiki-page pool by construction: ``resolve_same_
#: subject`` is only ever handed one pool or the other (never mixed), so this
#: tag need not be unique against anything except itself, but it is kept
#: distinct from every wiki type anyway so a mis-wired caller fails loudly
#: (an accidental cross-domain match) rather than silently.
RAW_MEMBER_DOMAIN_PREFIX = "raw:"

#: Known ``raw/auto-memory`` filename prefixes (:class:`athenaeum.models.
#: AutoMemoryFile`'s own docstring: "``feedback_*.md``, ``project_*.md``,
#: ``reference_*.md``, ``user_*.md``, ``Recall_*.md``"). Used only to label
#: the domain-tagged pool a raw member's candidate falls into; never fed back
#: into any wiki-type-shaped decision. A stem that matches none of these
#: falls back to ``"unknown"`` -- the same literal :func:`athenaeum.merge`'s
#: own path-only reconstruction shim uses for an unrecognized raw file.
_RAW_MEMORY_TYPE_PREFIXES: tuple[str, ...] = (
    "feedback",
    "project",
    "reference",
    "user",
    "recall",
)

#: Same shape as ``memory_class_backfill._FRONTMATTER_RE`` /
#: ``page_description._FRONTMATTER_RE`` — re-declared per that established
#: per-module convention (each ``insert_<field>`` sidecar owns its own
#: regex) rather than a new shared import.
_FRONTMATTER_RE = re.compile(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n", re.DOTALL)

#: Parses the numeric suffix back out of a minted id (``"subject-000007"``
#: -> ``7``) -- the inverse of :meth:`SubjectRegistry.mint`'s
#: ``f"subject-{self.next_id:06d}"`` format, used by
#: :meth:`SubjectRegistry.seed_minted` (issue athenaeum#1944, resume).
_SUBJECT_ID_RE = re.compile(r"^subject-(\d+)$")


@dataclass
class SubjectRegistry:
    """The small store mapping a minted ``subject`` id to its member uids.

    ``subjects`` maps a minted id (``"subject-000001"``, ...) to the list of
    uids currently carrying it. Deliberately tiny — no schema beyond the
    counter and that one mapping (issue: "keep it small and obvious").

    ``confirmer_ran`` (issue athenaeum#1944, "durable ratification evidence",
    additive): maps the same subject id to whether ANY decision that joined
    a member to it ran the tier-2 LLM confirmer (as opposed to a below-
    threshold mint/match with no confirmer call). A registry file written
    before this field existed has no ``confirmer_ran`` key at all —
    :meth:`load` treats that exactly like an empty mapping, so every
    pre-existing id defaults to ``False`` rather than erroring.
    """

    subjects: dict[str, list[str]] = field(default_factory=dict)
    next_id: int = 1
    confirmer_ran: dict[str, bool] = field(default_factory=dict)

    def mint(self, uid: str, *, confirmer_ran: bool = False) -> str:
        """Allocate a brand-new subject id and register *uid* as its first member."""
        subject_id = f"subject-{self.next_id:06d}"
        self.next_id += 1
        self.subjects[subject_id] = [uid]
        self.confirmer_ran[subject_id] = confirmer_ran
        return subject_id

    def record_match(self, subject_id: str, uid: str, *, confirmer_ran: bool = False) -> None:
        """Add *uid* as an additional member of an already-minted *subject_id*."""
        members = self.subjects.setdefault(subject_id, [])
        if uid not in members:
            members.append(uid)
        if confirmer_ran:
            self.confirmer_ran[subject_id] = True
        else:
            self.confirmer_ran.setdefault(subject_id, False)

    def seed_minted(self, subject_id: str, uid: str, *, confirmer_ran: bool = False) -> None:
        """Replay a PRIOR mint of a known *subject_id* (issue athenaeum#1944, resume).

        Unlike :meth:`mint`, this never allocates a new id — *subject_id* is
        whatever a prior (possibly interrupted) run already decided. Also
        advances ``next_id`` past *subject_id*'s own numeric suffix when
        needed, so a genuinely NEW mint later in this same run can never
        collide with — or reuse a smaller number than — an id a resumed run
        already knows about.
        """
        self.record_match(subject_id, uid, confirmer_ran=confirmer_ran)
        match = _SUBJECT_ID_RE.match(subject_id)
        if match:
            self.next_id = max(self.next_id, int(match.group(1)) + 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "next_id": self.next_id,
            "subjects": self.subjects,
            "confirmer_ran": self.confirmer_ran,
        }

    @classmethod
    def load(cls, path: Path) -> "SubjectRegistry":
        """Read an existing registry, or start fresh if absent/unreadable.

        Read-only — never writes. Safe to call from a dry run: it only
        changes what the IN-MEMORY report previews, never *path* itself.
        """
        try:
            data = read_file(path)
            if data is None:
                return cls()
            raw = json.loads(data.decode("utf-8"))
        except (OSError, ValueError, local.LocalRefusal, BackendKeyError):
            return cls()
        subjects_raw = raw.get("subjects") if isinstance(raw, dict) else None
        subjects = {
            str(k): [str(v) for v in vs]
            for k, vs in subjects_raw.items()
            if isinstance(vs, list)
        } if isinstance(subjects_raw, dict) else {}
        try:
            next_id = int(raw.get("next_id", 1)) if isinstance(raw, dict) else 1
        except (TypeError, ValueError):
            next_id = 1
        # Additive (issue athenaeum#1944): absent in every pre-existing
        # registry file -- defaults to {} so every subject id reads
        # confirmer_ran=False via .get() rather than this load erroring.
        confirmer_raw = raw.get("confirmer_ran") if isinstance(raw, dict) else None
        confirmer_ran = (
            {str(k): bool(v) for k, v in confirmer_raw.items()}
            if isinstance(confirmer_raw, dict)
            else {}
        )
        return cls(subjects=subjects, next_id=max(next_id, 1), confirmer_ran=confirmer_ran)

    def save(self, path: Path) -> None:
        data = json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"
        write_file(path, data.encode("utf-8"))


@dataclass(frozen=True)
class PageDecision:
    """What this pass decided for one comparator-eligible page, and why.

    ``subject`` is the value that WOULD be (or, on ``apply``, was) written —
    either a real minted/matched subject id, or the literal
    :data:`UNDETERMINABLE`. ``reason`` is a closed vocabulary: ``"matched"``,
    ``"minted"``, ``"undeterminable-ambiguous"``, ``"undeterminable-degraded"``.

    ``confirmer_ran``/``top_k_uids`` (issue athenaeum#1944, "durable
    ratification evidence"): whether the tier-2 LLM confirmer actually ran
    for this decision, and the (up to top-k) candidate uids it was shown —
    both ``False``/``()`` for a page minted or matched below the embedding
    threshold with no confirmer call at all. Populated by
    :func:`_resolve_with_degradation_tracking`; a later ratification pass
    can key off ``confirmer_ran`` without re-spending an LLM call.
    """

    uid: str
    name: str
    type: str
    path: Path
    subject: str
    reason: str
    matched_uid: str | None = None
    confirmer_ran: bool = False
    top_k_uids: tuple[str, ...] = ()
    #: Raw-member rows only (issue athenaeum#1946): the member's own
    #: ``subject:`` value immediately before this decision -- ``"absent"``
    #: (no key / empty) or ``"undeterminable"``. ``None`` for every
    #: wiki-page decision (this module never overwrites a resolved wiki
    #: subject either, but the wiki path has git/commit-based rollback
    #: already -- see ``retire.py``/``_cmd_subject_population.py``'s own
    #: rollback note -- so it never needed this field). This is the
    #: raw-member apply's documented rollback mechanism: a reverse-replay
    #: of the report can restore each stamped file to this exact prior
    #: state (issue athenaeum#1946's design decision, "Rollback").
    prior_subject_state: str | None = None


@dataclass
class SubjectPopulationReport:
    """Counts + per-page decisions for one dry-run or apply pass.

    ``stopped_reason``/``stopped_due_to_ceiling`` (issue athenaeum#1944):
    ``None`` for a run that reached the end of its (possibly ``--limit``- or
    ``--types``-narrowed) scope normally. A non-``None`` ``stopped_reason``
    means the run stopped EARLY, before every eligible page got a decision
    — ``stopped_due_to_ceiling=True`` when a spend ceiling tripped (the CLI
    exits non-zero for this case), ``False`` for a plain ``--limit`` stop
    (a deliberate, zero-error pause — the CLI exits 0). Either way the
    report up to that point is resumable: every decision already in
    ``decisions`` was written to the streaming report, so ``--resume``
    picks up exactly where this run left off.
    """

    scanned: int = 0
    decisions: list[PageDecision] = field(default_factory=list)
    stopped_reason: str | None = None
    stopped_due_to_ceiling: bool = False

    @property
    def matched(self) -> list[PageDecision]:
        return [d for d in self.decisions if d.reason == "matched"]

    @property
    def minted(self) -> list[PageDecision]:
        return [d for d in self.decisions if d.reason == "minted"]

    @property
    def undeterminable(self) -> list[PageDecision]:
        return [d for d in self.decisions if d.reason.startswith("undeterminable")]

    def counts(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "matched_existing_subject": len(self.matched),
            "minted_new_subject": len(self.minted),
            "undeterminable": len(self.undeterminable),
        }


def build_tier2_confirm(
    client: "LLMBackend",
    *,
    config: dict[str, Any] | None = None,
    usage: "TokenUsage | None" = None,
) -> ConfirmFn:
    """Wire :func:`athenaeum.tiers._tier2_confirm_same_subject` as a confirmer.

    Issue Plan step 7 / operator decision 2: ratification happens the moment
    this confirmer (not an extra human-confirmation step) returns a
    Match/mint decision. Wired the same way
    :func:`athenaeum.tiers.validate_create_name` already wires it into
    ``resolve_same_subject`` for the create path. Function-local import —
    matches this module's own L4-peer-import discipline and
    :mod:`athenaeum.tiers`'s own deferred-SDK-import convention.
    """
    from athenaeum.tiers import _tier2_confirm_same_subject

    def confirm(
        candidate: SubjectPage, top: Sequence[tuple[SubjectPage, float]]
    ) -> ResolutionResult:
        # _tier2_confirm_same_subject's own annotation is the looser
        # `Ambiguous | Match | object` (see its module); every actual
        # return statement in its body constructs Match/Ambiguous/NoMatch,
        # so this narrows back to this module's ResolutionResult contract.
        result = _tier2_confirm_same_subject(
            candidate, top, client=client, config=config, usage=usage
        )
        assert isinstance(result, (Match, Ambiguous, NoMatch))
        return result

    return confirm


@dataclass(frozen=True)
class _ResolutionOutcome:
    """Everything one page's resolution attempt observed (issue athenaeum#1944).

    Bundled into one return value (rather than a growing tuple) because
    :func:`build_subject_population_report` needs all four fields together
    to build one :class:`PageDecision`.
    """

    result: ResolutionResult
    degraded: bool
    confirmer_ran: bool
    top_k_uids: tuple[str, ...]


def _resolve_with_degradation_tracking(
    candidate: SubjectPage,
    existing_pages: Sequence[SubjectPage],
    *,
    embedder: EmbedFn | None,
    confirm: ConfirmFn | None,
    config: dict[str, Any] | None,
    top_k: int,
) -> _ResolutionOutcome:
    """Call :func:`resolve_same_subject`, additionally reporting degradation.

    ``resolve_same_subject``'s return type alone cannot distinguish a
    genuine ``NoMatch`` from a DEGRADED one (embedder unavailable, no
    confirmer, confirmer error, or confirmer naming a uid outside its own
    candidate set — see its docstring). This wraps *embedder*/*confirm* so
    THIS call site observes which branch actually fired, without changing
    ``resolve_same_subject`` itself. Issue athenaeum#1944 additionally
    reports, per call, whether the confirmer actually ran and the top-k
    candidate uids it was shown (or would have been shown, had one been
    wired) — durable ratification evidence for the report/registry.

    Returns degraded=``False``/confirmer_ran=``False``/top_k_uids=``()``
    untouched when *existing_pages* is empty: ``resolve_same_subject``'s own
    empty-pool short-circuit never calls either callable, so there is
    nothing to degrade — a genuinely first page of its kind, not a degraded
    run.
    """
    if not existing_pages:
        result = resolve_same_subject(
            candidate,
            existing_pages,
            embedder=embedder,
            confirm=confirm,
            config=config,
            top_k=top_k,
        )
        return _ResolutionOutcome(result, False, False, ())

    degraded = False
    confirmer_ran = False
    top_k_uids: tuple[str, ...] = ()
    real_embed = embedder if embedder is not None else embed_texts

    def tracking_embed(texts: list[str]) -> "list[list[float]] | None":
        nonlocal degraded
        vectors = real_embed(texts)
        if vectors is None:
            degraded = True
        return vectors

    real_confirm = confirm

    def tracking_confirm(
        cand: SubjectPage, top: Sequence[tuple[SubjectPage, float]]
    ) -> ResolutionResult:
        nonlocal degraded, confirmer_ran, top_k_uids
        # Reaching this call at all means embedding similarity already
        # surfaced at least one above-threshold candidate -- record what
        # the confirm step (real or absent) was shown, regardless of which
        # branch below fires.
        top_k_uids = tuple(p.uid for p, _ in top if p.uid is not None)
        if real_confirm is None:
            # No confirmer wired at all. resolve_same_subject only reaches
            # this call when embedding similarity already surfaced at
            # least one candidate above threshold -- a real signal, just
            # unconfirmed. Mirrors resolve_same_subject's own
            # `degraded=no-confirmer` branch, from a call site that can
            # act on it rather than only log it.
            degraded = True
            return NoMatch()
        confirmer_ran = True
        try:
            result = real_confirm(cand, top)
        except Exception:
            degraded = True
            raise
        if isinstance(result, Match):
            top_uids = {p.uid for p, _ in top if p.uid is not None}
            if result.uid not in top_uids:
                # Mirrors resolve_same_subject's own
                # `degraded=confirm-uid-outside-candidates` downgrade to
                # NoMatch -- computed independently here because that
                # downgrade happens AFTER confirm returns, inside
                # resolve_same_subject, where this caller cannot observe it.
                degraded = True
        return result

    result = resolve_same_subject(
        candidate,
        existing_pages,
        embedder=tracking_embed,
        confirm=tracking_confirm,
        config=config,
        top_k=top_k,
    )
    return _ResolutionOutcome(result, degraded, confirmer_ran, top_k_uids)


def _read_existing_subject(path: Path) -> str | None:
    try:
        text = _read_text(path)
    except _READ_ERRORS:
        return None
    meta, _body = parse_frontmatter(text)
    if not meta:
        return None
    value = meta.get("subject")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def build_subject_population_report(
    store: storage.StoreArg | None = None,
    *,
    embedder: EmbedFn | None = None,
    confirm: ConfirmFn | None = None,
    config: dict[str, Any] | None = None,
    top_k: int = DEFAULT_TOP_K,
    registry: SubjectRegistry | None = None,
    types: Sequence[str] | None = None,
    limit: int | None = None,
    on_decision: Callable[[PageDecision], None] | None = None,
    prior_decisions: Sequence[PageDecision] | None = None,
    ceiling_check: Callable[[], str | None] | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> SubjectPopulationReport:
    """Pure dry-run pass: decide every comparator-eligible page's subject.

    Reads the store's wiki and *registry* (if supplied) but writes nothing —
    this is the whole of the default (``apply=False``) behaviour. *registry*
    is mutated in memory (mint counters advance, matches are recorded) so a
    caller that goes on to apply the report can persist the same ids this
    report already decided; pass a fresh :class:`SubjectRegistry` (the
    default) for a pure preview that never needs to match a prior run.

    Five additive parameters (issue athenaeum#1944), all optional and each a
    no-op at its default so every pre-existing call keeps its exact
    behaviour:

    - *types*: restrict the pass to this subset of
      :data:`athenaeum.wiki_dedupe.DEDUPE_CANDIDATE_TYPES` (default: all
      three, in the same sorted order).
    - *limit*: stop after this many NEWLY-decided pages (never counts a
      replayed *prior_decisions* row — see below) — a deliberate,
      zero-error pause (``report.stopped_reason`` set,
      ``stopped_due_to_ceiling`` left ``False``).
    - *on_decision*: called once, synchronously, immediately after each NEW
      decision is appended to ``report.decisions`` — never for a replayed
      *prior_decisions* row (the CLI's streaming-JSONL writer; a replay's
      row already exists on disk).
    - *prior_decisions*: resume. Every uid in here is skipped by the
      resolver entirely and its decision is replayed verbatim into
      ``report.decisions`` at the exact point in iteration order the
      original pass would have reached it (type-sorted, then
      :meth:`~athenaeum.models.EntityIndex.pages_of_type` order) — a
      ``matched``/``minted`` replay also rejoins the pool exactly as it did
      originally, so every page decided AFTER the resume point sees the
      identical pool an uninterrupted run would have. This is what makes a
      killed-and-resumed run byte-identical to an uninterrupted one.
    - *ceiling_check*: called once before each NEW (non-replayed) page's
      resolution attempt; a non-``None`` return stops the run immediately
      (``report.stopped_reason`` = that value,
      ``stopped_due_to_ceiling=True``), before the resolver -- and so
      before any confirmer call -- runs for that page.
    """
    if registry is None:
        registry = SubjectRegistry()

    prior_by_uid: dict[str, PageDecision] = {d.uid: d for d in (prior_decisions or ())}

    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    reader = content_reader_for(wiki.parent, config)
    index = load_entity_index(wiki, reader=reader)
    eligible_paths = {
        c.path
        for c in discover_wiki_dedupe_candidates(
            _wiki_arg(res, wiki), config=config, reader=reader
        )
    }

    report = SubjectPopulationReport()
    entity_types = sorted(types) if types is not None else sorted(DEDUPE_CANDIDATE_TYPES)
    new_decisions = 0
    stopped = False

    for entity_type in entity_types:
        if stopped:
            break
        type_pages = [
            (uid, name, path)
            for uid, name, path in index.pages_of_type(entity_type)
            if path in eligible_paths
        ]

        resolved_pool: list[SubjectPage] = []
        pool_subjects: dict[str, str] = {}
        unresolved: list[tuple[str, str, Path]] = []

        for uid, name, path in type_pages:
            existing_subject = _read_existing_subject(path)
            if existing_subject and existing_subject != UNDETERMINABLE:
                resolved_pool.append(SubjectPage(uid=uid, name=name, type=entity_type, path=path))
                pool_subjects[uid] = existing_subject
                registry.record_match(existing_subject, uid)
            else:
                unresolved.append((uid, name, path))

        for uid, name, path in unresolved:
            prior = prior_by_uid.get(uid)
            if prior is not None:
                # Resume: replay a previously-made decision verbatim, in
                # the SAME iteration slot the original pass decided it in
                # -- never re-resolved, never re-reported (its row already
                # lives in the resumed report file), zero LLM spend.
                report.scanned += 1
                report.decisions.append(prior)
                if prior.reason in ("matched", "minted"):
                    resolved_pool.append(
                        SubjectPage(uid=uid, name=name, type=entity_type, path=path)
                    )
                    pool_subjects[uid] = prior.subject
                    registry.seed_minted(
                        prior.subject, uid, confirmer_ran=prior.confirmer_ran
                    )
                continue

            if ceiling_check is not None:
                trip_reason = ceiling_check()
                if trip_reason is not None:
                    report.stopped_reason = trip_reason
                    report.stopped_due_to_ceiling = True
                    stopped = True
                    break

            if limit is not None and new_decisions >= limit:
                report.stopped_reason = f"limit reached: {limit} new decision(s) this run"
                stopped = True
                break

            report.scanned += 1
            new_decisions += 1
            candidate = SubjectPage(uid=uid, name=name, type=entity_type, path=path)
            outcome = _resolve_with_degradation_tracking(
                candidate,
                resolved_pool,
                embedder=embedder,
                confirm=confirm,
                config=config,
                top_k=top_k,
            )
            result = outcome.result

            if outcome.degraded:
                decision = PageDecision(
                    uid,
                    name,
                    entity_type,
                    path,
                    UNDETERMINABLE,
                    "undeterminable-degraded",
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                )
                report.decisions.append(decision)
                if on_decision is not None:
                    on_decision(decision)
                continue

            if isinstance(result, Ambiguous):
                decision = PageDecision(
                    uid,
                    name,
                    entity_type,
                    path,
                    UNDETERMINABLE,
                    "undeterminable-ambiguous",
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                )
                report.decisions.append(decision)
                if on_decision is not None:
                    on_decision(decision)
                continue

            if isinstance(result, Match):
                subject_id = pool_subjects.get(result.uid)
                if subject_id is None:
                    # Defensive: resolve_same_subject only ever returns a
                    # Match whose uid is one of the pool it was given (see
                    # its own docstring); every pool member this loop adds
                    # is keyed in pool_subjects at the same time. Treat an
                    # inconsistency as undeterminable rather than guess.
                    decision = PageDecision(
                        uid,
                        name,
                        entity_type,
                        path,
                        UNDETERMINABLE,
                        "undeterminable-degraded",
                        confirmer_ran=outcome.confirmer_ran,
                        top_k_uids=outcome.top_k_uids,
                    )
                    report.decisions.append(decision)
                    if on_decision is not None:
                        on_decision(decision)
                    continue
                decision = PageDecision(
                    uid,
                    name,
                    entity_type,
                    path,
                    subject_id,
                    "matched",
                    matched_uid=result.uid,
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                )
                report.decisions.append(decision)
                resolved_pool.append(candidate)
                pool_subjects[uid] = subject_id
                registry.record_match(subject_id, uid, confirmer_ran=outcome.confirmer_ran)
                if on_decision is not None:
                    on_decision(decision)
                continue

            # Genuine NoMatch (not degraded, including the legitimate
            # empty-pool first-of-its-kind case): mint.
            subject_id = registry.mint(uid, confirmer_ran=outcome.confirmer_ran)
            decision = PageDecision(
                uid,
                name,
                entity_type,
                path,
                subject_id,
                "minted",
                confirmer_ran=outcome.confirmer_ran,
                top_k_uids=outcome.top_k_uids,
            )
            report.decisions.append(decision)
            resolved_pool.append(candidate)
            pool_subjects[uid] = subject_id
            if on_decision is not None:
                on_decision(decision)

    return report


def decision_to_row(decision: PageDecision) -> dict[str, Any]:
    """One JSONL report row's fields (issue athenaeum#1944's Plan: "uid,
    type, reason, subject id, matched_uid, confirmer_ran, top-k candidate
    uids"), plus ``name``/``path`` -- structurally required to replay
    (resume) or apply a decision, not merely to describe it.

    The single source of truth for the report's on-disk shape: both
    :mod:`athenaeum._cmd_subject_population` (the CLI that writes/reads it)
    and :mod:`athenaeum.coordinate_coverage` (the ``measure
    coordinate-coverage --pairs-from-report`` reader) import this and
    :func:`decision_from_row` rather than each parsing the format
    independently.
    """
    return {
        "uid": decision.uid,
        "name": decision.name,
        "type": decision.type,
        "path": str(decision.path),
        "subject": decision.subject,
        "reason": decision.reason,
        "matched_uid": decision.matched_uid,
        "confirmer_ran": decision.confirmer_ran,
        "top_k_uids": list(decision.top_k_uids),
        "prior_subject_state": decision.prior_subject_state,
    }


def decision_from_row(row: dict[str, Any]) -> PageDecision:
    """Inverse of :func:`decision_to_row`."""
    return PageDecision(
        uid=row["uid"],
        name=row["name"],
        type=row["type"],
        path=Path(row["path"]),
        subject=row["subject"],
        reason=row["reason"],
        matched_uid=row.get("matched_uid"),
        confirmer_ran=bool(row.get("confirmer_ran", False)),
        top_k_uids=tuple(row.get("top_k_uids") or ()),
        prior_subject_state=row.get("prior_subject_state"),
    )


def read_decision_report(path: Path) -> list[PageDecision]:
    """Read a JSONL decision report (one :func:`decision_to_row` row per
    line) back into :class:`PageDecision` objects, in file order. Returns
    ``[]`` when *path* does not exist -- a fresh ``--resume`` target, or a
    report that genuinely has no decisions, are not errors here."""
    if not local.probe(path).is_file:
        return []
    decisions: list[PageDecision] = []
    # The operator-named report (not store content).
    for line in _decoded(local.export(path).read()).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        decisions.append(decision_from_row(json.loads(stripped)))
    return decisions


def insert_subject(text: str, subject: str) -> str | None:
    """Return *text* with a ``subject:`` line appended to its frontmatter.

    Returns ``None`` when *text* has no frontmatter block. Textual
    insertion only — touches no other byte of the file, matching
    ``memory_class_backfill.insert_memory_class`` / ``page_description.
    insert_description``'s byte-level-idempotence convention. Rendered
    through ``yaml.dump`` (not an f-string) so a subject id that happens to
    look numeric is still quoted correctly.
    """
    match = _FRONTMATTER_RE.match(text)
    if match is None:
        return None
    end = match.end(1)
    newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
    line = yaml.dump(
        {"subject": subject}, default_flow_style=False, allow_unicode=True
    ).rstrip("\n")
    return f"{text[:end]}{newline}{line}{text[end:]}"


def apply_subject_population(
    report: SubjectPopulationReport,
    registry: SubjectRegistry,
    *,
    store: storage.StoreArg | None = None,
    pending_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> int:
    """Write every decision in *report*: page frontmatter + the registry.

    Re-checks each file's ``subject:`` at write time rather than trusting
    the report (never overwrites an already-set value — idempotent).
    ``undeterminable-ambiguous`` decisions additionally raise a pending
    question via :func:`athenaeum.answers.raise_pending_question` (issue
    Plan step 4) before the page write. Returns the number of page files
    changed. This is the ONLY function in this module that writes to
    the store's wiki — never called by :func:`run_subject_population` unless
    ``apply=True``.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    if pending_path is None:
        pending_path = wiki / "_pending_questions.md"

    changed = 0
    for decision in report.decisions:
        if decision.reason == "undeterminable-ambiguous":
            raise_pending_question(
                pending_path,
                question=(
                    f"Which existing subject, if any, is {decision.name!r} "
                    f"({decision.uid}) the same real-world thing as?"
                ),
                context=(
                    "athenaeum#1714 meaning-based subject population found "
                    f"{decision.name!r} ({decision.uid}, type={decision.type}) "
                    "plausibly matches more than one existing subject and "
                    "could not confirm a single one automatically."
                ),
                entity=decision.name,
                source=str(decision.path),
            )

        def plan(text: str, *, subject: str = decision.subject) -> str | None:
            meta, _body = parse_frontmatter(text)
            existing = meta.get("subject") if meta else None
            if isinstance(existing, str) and existing.strip():
                return None
            updated = insert_subject(text, subject)
            return None if updated is None or updated == text else updated

        if _rewrite_text(decision.path, plan) is not None:
            changed += 1

    registry.save(wiki / SUBJECT_REGISTRY_FILENAME)
    return changed


# ---------------------------------------------------------------------------
# Raw auto-memory cluster members (issue athenaeum#1946)
# ---------------------------------------------------------------------------


def _infer_raw_memory_type(path: Path) -> str:
    """Best-effort ``memory_type`` label for a raw filename, for the domain
    tag only -- never written anywhere, never fed into any decision logic
    beyond pool segregation (see :data:`RAW_MEMBER_DOMAIN_PREFIX`)."""
    stem = path.stem.lower()
    for prefix in _RAW_MEMORY_TYPE_PREFIXES:
        if stem.startswith(prefix + "_") or stem == prefix:
            return prefix
    return "unknown"


def _resolve_cluster_member_path(store: storage.StoreArg, member_path: str) -> Path:
    """Resolve one raw clusters-file ``member_paths`` entry to an absolute
    path. Mirrors :func:`athenaeum.coordinate_coverage._resolve_cluster_
    member_path` exactly (a raw member_path entry is either absolute, or
    POSIX-relative to ``raw/auto-memory/``) -- duplicated here rather than
    imported because that helper is private to its own module and this is
    the identical, independently-stable contract, not a drifted copy.
    """
    candidate = Path(member_path)
    if candidate.is_absolute():
        return candidate
    res = storage.merge_legacy(store, kind="knowledge_root")
    return storage.legacy_path(res, "knowledge_root") / "raw" / "auto-memory" / candidate


def _read_raw_name(path: Path) -> str:
    """The candidate ``name`` :func:`~athenaeum.entity_resolution.
    resolve_same_subject` compares on: the raw file's own ``name:``
    frontmatter value, or its filename stem when absent/empty."""
    try:
        text = _read_text(path)
    except _READ_ERRORS:
        return ""
    meta, _body = parse_frontmatter(text)
    name = meta.get("name") if meta else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    return path.stem


def discover_raw_member_candidates(
    clusters_path: Path,
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[tuple[str, str, str, Path]]:
    """Every raw cluster member named in *clusters_path*, as
    ``(uid, name, domain_tag, path)`` -- the raw-domain analogue of
    :func:`athenaeum.wiki_dedupe.discover_wiki_dedupe_candidates`'s role in
    :func:`build_subject_population_report`'s wiki-page loop.

    *uid* is :func:`athenaeum.verdicts.page_id_for_path` rooted at
    :func:`athenaeum.cluster_comparator.auto_memory_root` -- the SAME id the
    verdict ledger keys cluster pairs on (issue athenaeum#1946's design
    decision, "Registry"). *domain_tag* is :data:`RAW_MEMBER_DOMAIN_PREFIX`
    plus :func:`_infer_raw_memory_type`.

    A member path that cannot be read is silently skipped -- the same
    fail-open posture :mod:`athenaeum.coordinate_coverage`'s own clusters
    reader uses. Deduplicated by uid (a member can legitimately recur across
    cluster rows) and returned in uid-sorted order for determinism.
    """
    seen: dict[str, tuple[str, str, str, Path]] = {}
    if not local.probe(clusters_path).is_file:
        return []
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    root_path = storage.legacy_path(res, "knowledge_root")
    reader = content_reader_for(root_path)
    # The operator-named clusters file (not store content).
    for line in _decoded(local.export(clusters_path).read()).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        row = json.loads(stripped)
        member_paths = row.get("member_paths") if isinstance(row, dict) else None
        if not isinstance(member_paths, list):
            continue
        for member_path in member_paths:
            resolved = _resolve_cluster_member_path(res.store, str(member_path))
            if not local.probe(resolved).is_file:
                continue
            am = AutoMemoryFile(
                path=resolved,
                origin_scope=resolved.parent.name,
                memory_type=_infer_raw_memory_type(resolved),
                reader=reader,
            )
            root = auto_memory_root(am)
            uid = page_id_for_path(am.path, root=root)
            if uid in seen:
                continue
            name = _read_raw_name(resolved)
            domain_tag = RAW_MEMBER_DOMAIN_PREFIX + am.memory_type
            seen[uid] = (uid, name, domain_tag, resolved)
    return [seen[uid] for uid in sorted(seen)]


def build_raw_member_subject_report(
    clusters_path: Path,
    store: storage.StoreArg | None = None,
    *,
    embedder: EmbedFn | None = None,
    confirm: ConfirmFn | None = None,
    config: dict[str, Any] | None = None,
    top_k: int = DEFAULT_TOP_K,
    registry: SubjectRegistry | None = None,
    limit: int | None = None,
    on_decision: Callable[[PageDecision], None] | None = None,
    prior_decisions: Sequence[PageDecision] | None = None,
    ceiling_check: Callable[[], str | None] | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> SubjectPopulationReport:
    """Raw-member analogue of :func:`build_subject_population_report`
    (issue athenaeum#1946) -- same algorithm, same dry-run-by-default
    posture (this never writes anything; see :func:`apply_raw_member_
    subject_population`), applied over raw auto-memory cluster members
    named in *clusters_path* instead of comparator-eligible wiki pages.

    The candidate pool is segregated per :data:`RAW_MEMBER_DOMAIN_PREFIX`-
    tagged domain (never mixed with the wiki-page pool or across raw
    ``memory_type``\\ s) -- matching :func:`build_subject_population_report`'s
    own per-``entity_type`` pool segregation. Pass the SAME *registry*
    instance a wiki-page pass already populated (in one process) to avoid
    a fresh mint counter colliding with ids the wiki pass (or a prior run)
    already minted; this function never resets ``registry.next_id`` itself.

    A member whose candidate *name* is empty/whitespace-only is recorded
    ``undeterminable-degraded`` directly, with no resolver call at all --
    :func:`~athenaeum.entity_resolution.resolve_same_subject` would return
    ``NoMatch`` for an empty normalized name indistinguishably from a
    genuine first-of-its-kind page, which would mint a subject id for a
    page with no real name to have matched on; athenaeum#1714's own
    invariant ("every degraded or ambiguous outcome gives undeterminable,
    never a guessed id") requires treating this as degraded explicitly
    rather than letting it fall through to a mint.
    """
    if registry is None:
        registry = SubjectRegistry()

    prior_by_uid: dict[str, PageDecision] = {d.uid: d for d in (prior_decisions or ())}
    candidates = discover_raw_member_candidates(clusters_path, store, knowledge_root=knowledge_root)

    report = SubjectPopulationReport()
    new_decisions = 0
    stopped = False

    domain_tags = sorted({tag for _uid, _name, tag, _path in candidates})
    for domain_tag in domain_tags:
        if stopped:
            break
        type_members = [
            (uid, name, path)
            for uid, name, tag, path in candidates
            if tag == domain_tag
        ]

        resolved_pool: list[SubjectPage] = []
        pool_subjects: dict[str, str] = {}
        unresolved: list[tuple[str, str, Path]] = []

        for uid, name, path in type_members:
            existing_subject = _read_existing_subject(path)
            if existing_subject and existing_subject != UNDETERMINABLE:
                resolved_pool.append(
                    SubjectPage(uid=uid, name=name, type=domain_tag, path=path)
                )
                pool_subjects[uid] = existing_subject
                registry.record_match(existing_subject, uid)
            else:
                unresolved.append((uid, name, path))

        for uid, name, path in unresolved:
            prior = prior_by_uid.get(uid)
            if prior is not None:
                report.scanned += 1
                report.decisions.append(prior)
                if prior.reason in ("matched", "minted"):
                    resolved_pool.append(
                        SubjectPage(uid=uid, name=name, type=domain_tag, path=path)
                    )
                    pool_subjects[uid] = prior.subject
                    registry.seed_minted(
                        prior.subject, uid, confirmer_ran=prior.confirmer_ran
                    )
                continue

            if ceiling_check is not None:
                trip_reason = ceiling_check()
                if trip_reason is not None:
                    report.stopped_reason = trip_reason
                    report.stopped_due_to_ceiling = True
                    stopped = True
                    break

            if limit is not None and new_decisions >= limit:
                report.stopped_reason = f"limit reached: {limit} new decision(s) this run"
                stopped = True
                break

            prior_state = (
                "undeterminable"
                if _read_existing_subject(path) == UNDETERMINABLE
                else "absent"
            )
            report.scanned += 1
            new_decisions += 1

            if not name.strip():
                decision = PageDecision(
                    uid,
                    name,
                    domain_tag,
                    path,
                    UNDETERMINABLE,
                    "undeterminable-degraded",
                    prior_subject_state=prior_state,
                )
                report.decisions.append(decision)
                if on_decision is not None:
                    on_decision(decision)
                continue

            candidate = SubjectPage(uid=uid, name=name, type=domain_tag, path=path)
            outcome = _resolve_with_degradation_tracking(
                candidate,
                resolved_pool,
                embedder=embedder,
                confirm=confirm,
                config=config,
                top_k=top_k,
            )
            result = outcome.result

            if outcome.degraded:
                decision = PageDecision(
                    uid,
                    name,
                    domain_tag,
                    path,
                    UNDETERMINABLE,
                    "undeterminable-degraded",
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                    prior_subject_state=prior_state,
                )
                report.decisions.append(decision)
                if on_decision is not None:
                    on_decision(decision)
                continue

            if isinstance(result, Ambiguous):
                decision = PageDecision(
                    uid,
                    name,
                    domain_tag,
                    path,
                    UNDETERMINABLE,
                    "undeterminable-ambiguous",
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                    prior_subject_state=prior_state,
                )
                report.decisions.append(decision)
                if on_decision is not None:
                    on_decision(decision)
                continue

            if isinstance(result, Match):
                subject_id = pool_subjects.get(result.uid)
                if subject_id is None:
                    decision = PageDecision(
                        uid,
                        name,
                        domain_tag,
                        path,
                        UNDETERMINABLE,
                        "undeterminable-degraded",
                        confirmer_ran=outcome.confirmer_ran,
                        top_k_uids=outcome.top_k_uids,
                        prior_subject_state=prior_state,
                    )
                    report.decisions.append(decision)
                    if on_decision is not None:
                        on_decision(decision)
                    continue
                decision = PageDecision(
                    uid,
                    name,
                    domain_tag,
                    path,
                    subject_id,
                    "matched",
                    matched_uid=result.uid,
                    confirmer_ran=outcome.confirmer_ran,
                    top_k_uids=outcome.top_k_uids,
                    prior_subject_state=prior_state,
                )
                report.decisions.append(decision)
                resolved_pool.append(candidate)
                pool_subjects[uid] = subject_id
                registry.record_match(subject_id, uid, confirmer_ran=outcome.confirmer_ran)
                if on_decision is not None:
                    on_decision(decision)
                continue

            subject_id = registry.mint(uid, confirmer_ran=outcome.confirmer_ran)
            decision = PageDecision(
                uid,
                name,
                domain_tag,
                path,
                subject_id,
                "minted",
                confirmer_ran=outcome.confirmer_ran,
                top_k_uids=outcome.top_k_uids,
                prior_subject_state=prior_state,
            )
            report.decisions.append(decision)
            resolved_pool.append(candidate)
            pool_subjects[uid] = subject_id
            if on_decision is not None:
                on_decision(decision)

    return report


def _stamp_raw_subject(path: Path, subject: str) -> bool:
    """Write ``subject:`` into *path*'s own frontmatter, in place.

    Same pattern :func:`athenaeum.claim_kind.stamp_claim_kind` already uses
    for a different coordinate on these exact raw files (issue athenaeum#1946's
    design decision, "Why frontmatter, not a sidecar"): parse, assign the
    one key (overwriting a literal ``undeterminable`` the SAME way a fresh
    absence would be filled -- :func:`athenaeum.models.render_frontmatter`
    re-renders the whole block rather than textually inserting a second
    ``subject:`` line), re-render, write it back through
    :func:`_rewrite_text`. Idempotent: re-checks the file's CURRENT ``subject``
    at write time and no-ops if it is already a real (non-undeterminable)
    value -- never overwrites a resolved subject, matching :func:`apply_
    subject_population`'s wiki-page invariant. Fail-open: any read/parse/
    write error leaves the file untouched and returns ``False``, never
    raises (issue athenaeum#1946: "fail-open ... a read or write error
    leaves the file unstamped, never raises").
    """

    def plan(text: str) -> str | None:
        meta, body = parse_frontmatter(text)
        existing = meta.get("subject") if meta else None
        if (
            isinstance(existing, str)
            and existing.strip()
            and existing.strip() != UNDETERMINABLE
        ):
            return None
        meta = dict(meta) if meta else {}
        meta["subject"] = subject
        return render_frontmatter(meta) + body

    try:
        return _rewrite_text(path, plan) is not None
    except (AccessDenied, local.LocalRefusal):
        raise
    except (OSError, ConflictError) as exc:
        log.warning("subject stamp: %s left unstamped: %s", path, exc)
        return False


def apply_raw_member_subject_population(
    report: SubjectPopulationReport,
    registry: SubjectRegistry,
    *,
    registry_path: Path,
    pending_path: Path | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Write every raw-member decision in *report*: the registry FIRST,
    then each member's own frontmatter (issue athenaeum#1946's design
    decision, "Registry ... Write order").

    This ordering -- durable via :meth:`SubjectRegistry.save`, THEN the
    per-file stamp -- is the one this issue requires: a process crash
    between the two never produces a stamped file whose id the registry
    does not know about (the inverse -- registered, not yet stamped --
    self-heals: a retried apply reuses the SAME id via
    :meth:`SubjectRegistry.seed_minted`/:meth:`~SubjectRegistry.record_match`,
    never minting a second one, exactly as a retried wiki-page apply
    already does in :mod:`athenaeum._cmd_subject_population`). The caller
    is responsible for having already reseeded *registry* from *report*'s
    own decisions (``seed_minted``/``record_match`` per ``minted``/
    ``matched`` row) BEFORE calling this -- this function only persists and
    stamps, it never mints.

    Returns ``(files_changed, rollback_rows)``. Each rollback row -- the
    documented undo log for a raw-member stamp, since the git-based
    uncommitted-changes guard and ``git revert`` (the wiki-page rollback)
    do not reach a file living under ``~/.claude/projects/<scope>/memory/``,
    outside the ``~/knowledge`` git working tree -- carries ``uid``,
    ``path``, the member's ``prior_subject_state`` (``"absent"`` or
    ``"undeterminable"``), and the ``subject`` id written: enough for a
    documented reverse-replay (re-stamp ``prior_subject_state`` in place of
    ``subject``) to undo the stamp.
    """
    if pending_path is None:
        pending_path = registry_path.parent / "_pending_questions.md"

    registry.save(registry_path)

    changed = 0
    rollback_rows: list[dict[str, Any]] = []
    for decision in report.decisions:
        if decision.reason == "undeterminable-ambiguous":
            raise_pending_question(
                pending_path,
                question=(
                    f"Which existing subject, if any, is {decision.name!r} "
                    f"({decision.uid}) the same real-world thing as?"
                ),
                context=(
                    "athenaeum#1946 meaning-based subject population (raw "
                    f"auto-memory cluster member) found {decision.name!r} "
                    f"({decision.uid}, type={decision.type}) plausibly "
                    "matches more than one existing subject and could not "
                    "confirm a single one automatically."
                ),
                entity=decision.name,
                source=str(decision.path),
            )

        if _stamp_raw_subject(decision.path, decision.subject):
            changed += 1
            rollback_rows.append(
                {
                    "uid": decision.uid,
                    "path": str(decision.path),
                    "prior_subject_state": decision.prior_subject_state,
                    "subject": decision.subject,
                }
            )

    return changed, rollback_rows


def run_subject_population(
    store: storage.StoreArg | None = None,
    *,
    apply: bool = False,
    embedder: EmbedFn | None = None,
    confirm: ConfirmFn | None = None,
    config: dict[str, Any] | None = None,
    top_k: int = DEFAULT_TOP_K,
    pending_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> SubjectPopulationReport:
    """The one entry point: dry-run by default, writes only when ``apply=True``.

    Always builds the SubjectRegistry from any existing
    ``_subject_registry.json`` under the store's wiki first (a read — safe in a
    dry run) so a repeated dry-run preview and a real ``apply`` run agree
    on which ids already exist. Only :func:`apply_subject_population`
    (called here only when *apply* is ``True``) writes anything.
    """
    res = storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root)
    wiki = storage.legacy_path(res, "wiki_root")
    registry = SubjectRegistry.load(wiki / SUBJECT_REGISTRY_FILENAME)
    report = build_subject_population_report(
        _wiki_arg(res, wiki),
        embedder=embedder,
        confirm=confirm,
        config=config,
        top_k=top_k,
        registry=registry,
    )
    if apply:
        apply_subject_population(
            report, registry, store=_wiki_arg(res, wiki), pending_path=pending_path
        )
    return report


__all__ = [
    "PageDecision",
    "RAW_MEMBER_DOMAIN_PREFIX",
    "SubjectPopulationReport",
    "SubjectRegistry",
    "UNDETERMINABLE",
    "apply_raw_member_subject_population",
    "apply_subject_population",
    "build_raw_member_subject_report",
    "build_subject_population_report",
    "build_tier2_confirm",
    "decision_from_row",
    "decision_to_row",
    "discover_raw_member_candidates",
    "insert_subject",
    "read_decision_report",
    "run_subject_population",
]
