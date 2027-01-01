# SPDX-License-Identifier: Apache-2.0
"""Where a prose compile's writes went, and whether they went to the right page.

Issue athenaeum#1949. A scripted submitter writes short prose files: one
correspondent and a one-paragraph conversation summary, with the correspondent
identified in frontmatter. On a live store the compile handled these
inconsistently, and one of the two observed cases is a silent drop PLUS an
unrelated write:

    The compile run that processed the file reported one update, but it was
    applied to a DIFFERENT person page -- a body rewrite with no citation of
    the file and none of the summary's content. Afterwards, no page in the
    wiki cited the file. The run's log had since rotated, so the entity
    routing for that run could not be reconstructed.

Two separable problems, and this module is both halves:

1. **Nothing checked the routing.** The correspondent resolves uniquely
   through the same ``email -> uid`` lookup the corrections path uses
   (athenaeum#858/#884), so the compile already HAS a reliable answer for
   which page a one-correspondent summary belongs on -- it simply never
   consulted it. :func:`classify_route` consults it and reports divergence.
2. **Nothing recorded the routing.** Runs logged counts (``created=2
   updated=1``), so a misroute was only reconstructible from the python log,
   which rotates. This module used to also write a durable per-file
   ``raw ref -> written uid(s)`` ledger row for every compile; issue
   athenaeum#2468 removed that ledger (nothing outside this module's own
   tests ever read it) -- :func:`classify_route`'s routing GUARD from
   problem 1 above is the surviving, unaffected mechanism.

**Why a separate module rather than a helper inside the librarian.** The
synchronous transport (``compile_file._apply_tier3_results``) and the Batch API
transport (``batch.process_batch_run``) each have their own Tier-3 write
boundary, and ``batch.py``'s own comment states the standing contract
between them:

    The batch and synchronous transports must produce byte-identical wiki
    output -- ``TestBatchSyncEquivalence::test_wiki_output_identical`` is
    that contract -- so a write-boundary behaviour added to one belongs on
    both or on neither.

:func:`classify_route` can PREVENT a write, which is wiki-visible, so it has
to be callable from both. A guard living in either L4 module could not be.

**Why the resolution goes through :mod:`athenaeum.corrections`.** athenaeum#884
deliberately put the ``email -> contact record -> uid -> wiki page`` walk
inside the librarian rather than exposing a reverse-lookup read API, "so the
caller never needs the uid and no new caller gains contact-surface access".
This module honours that by calling the existing public
:func:`athenaeum.corrections.resolve_contact_page` with the same target shape the
correction batch uses, rather than reaching into :mod:`athenaeum.pii` itself
or re-implementing the walk. :mod:`athenaeum.identity_resolution` has a
parallel implementation of the same walk for ``recall``-style name mentions;
reusing THAT here would add a second contact-surface-reading path next to
corrections', which is precisely what athenaeum#884's design avoids.

Fail-open throughout, like every other observability write on the compile
path (mirrors :mod:`athenaeum.adapter_provenance`): a ledger write failure is
logged and swallowed, and an unresolvable correspondent simply disables the
guard rather than failing the compile. The guard never fires for a raw file
that names no correspondent -- which is the overwhelming majority of the
corpus -- so it cannot affect ordinary intake at all.

Layering: L3 service. Imports :mod:`athenaeum.corrections` (L2, target
resolution) and :mod:`athenaeum.models` (``parse_frontmatter``) -- both L2
or below. Must never import :mod:`athenaeum.librarian`, :mod:`athenaeum.batch`
or :mod:`athenaeum.tiers` (that would close a cycle back to this module's own
callers).
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import queue_file
from athenaeum.models import EscalationItem, parse_frontmatter
from athenaeum.note_rights import KEPT_WHERE, NOT_LOOKED_UP, SEEN_AFTERWARDS, rights_of
from athenaeum.storage import BackendKeyError, local, read_file

if TYPE_CHECKING:  # pragma: no cover - typing only
    from athenaeum.models import EntityIndex, RawFile
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Raw-intake frontmatter key naming the correspondent a conversation-summary
#: note is about. This is the PRODUCER's key, not one invented here:
#: voltaire's shipped conversation-intake writer (``src/conversation-intake.ts``,
#: athenaeum#859's agreed submission shape) emits ``correspondent_email`` --
#: already trimmed and lowercased -- on the prose half of every triaged
#: conversation, alongside the ``.jsonl`` correction batch that targets the
#: same address as ``{"type": "person", "handle": {"email": ...}}``.
#:
#: Deliberately NOT a :data:`~athenaeum.registry.SOURCE_HANDLE_KEYS` member
#: and never written to a wiki page: the address's only home is the excluded
#: contacts surface (athenaeum#427/#437). See
#: :data:`athenaeum.corrections_registry.EMAIL_HANDLE_KEY` for the same argument on the
#: correction-target side.
CORRESPONDENT_EMAIL_KEY = "correspondent_email"

#: Companion display-name key from the same producer, optional on its side.
#: Used ONLY to disambiguate which of several created person pages is the
#: correspondent (issue athenaeum#1948) -- never written anywhere.
CORRESPONDENT_NAME_KEY = "correspondent_name"

#: The entity type a correspondent's address may be recorded against, and the
#: only type a routing divergence is reported for. An email address identifies
#: a PERSON; an update to a company or project page from the same file is a
#: different kind of write and is not what athenaeum#1949 observed.
PERSON_ENTITY_TYPE = "person"

#: ``divergence`` values used in :func:`classify_route`'s escalation text.
#: ``prevented`` -- the write was refused and never reached disk; ``logged``
#: -- the write was applied and the divergence logged. Which one applies is
#: decided by :func:`classify_route`; see its docstring for why the
#: distinction is the correspondent's own page having been written or not.
DIVERGENCE_PREVENTED = "prevented"
DIVERGENCE_LOGGED = "logged"


@dataclass(frozen=True)
class CorrespondentRef:
    """What a raw note's own frontmatter says about its correspondent.

    All three fields empty for the overwhelming majority of raw files, which
    name no correspondent at all -- so this is never an error path, and
    :attr:`address` being empty is the signal to do nothing.
    """

    address: str = ""
    display_name: str = ""
    observed_at: str = ""


def correspondent_from_raw(raw: "RawFile | None") -> CorrespondentRef:
    """Read :data:`CORRESPONDENT_EMAIL_KEY` and friends off *raw*'s frontmatter.

    One parse for all three fields. Neither call can raise at a Tier-3 write
    boundary: ``RawFile.content`` is already cached by then (both transports
    parse it at the top of the file's own processing), and
    ``parse_frontmatter`` is itself fail-open on malformed YAML -- so a note
    whose frontmatter cannot be read yields blanks rather than an exception,
    same as every other frontmatter reader on this path.

    ``observed_at`` falls back to the raw file's own timestamp, then to today.
    The producer always writes ``observed_at`` (the RFC-3339 instant of the
    most recent contact in the cycle), so the first branch is the real one;
    the fallbacks exist so a hand-authored note still records a usable date
    rather than an empty string, which would read back as an unknown
    observation time.
    """
    if raw is None:
        return CorrespondentRef()
    meta, _ = parse_frontmatter(raw.content)
    if not isinstance(meta, dict):
        meta = {}

    def _scalar(key: str) -> str:
        value = meta.get(key)
        if isinstance(value, str):
            return value.strip()
        return str(value).strip() if value is not None else ""

    observed_at = _scalar("observed_at") or raw.timestamp or date.today().isoformat()
    return CorrespondentRef(
        address=_scalar(CORRESPONDENT_EMAIL_KEY),
        display_name=_scalar(CORRESPONDENT_NAME_KEY),
        observed_at=observed_at,
    )


def resolve_correspondent_page(
    ref: CorrespondentRef,
    *,
    index: "EntityIndex",
    store: StorageFacade,
    config: dict[str, Any] | None,
    excluded_index: Any | None = None,
) -> Path | None:
    """The person page *ref*'s address resolves to, or ``None``.

    Delegates to :func:`athenaeum.corrections.resolve_contact_page` with the SAME
    target shape the correction batch submits
    (``{"type": "person", "handle": {"email": ...}}``) — so the compile and the
    corrections path can never disagree about which page an address belongs to,
    which is the property athenaeum#1949's AC1 is actually asking for. Returns
    ``None`` for every non-unique outcome that function already distinguishes
    (zero match, several distinct uids, a record with no uid, an orphan uid,
    a cross-type target), and ``None`` disables the guard: the AC's premise is
    that the correspondent "resolves uniquely", so anything else is not a
    routing question this can answer.

    A folded page is followed to its survivor. A superseded or retired page is
    still returned (athenaeum#4196), so the guard is neither switched off nor
    turned onto someone else.

    No registry entities are consulted. The address is resolved
    through the contacts surface, never through ``registry.json`` — ``email``
    is not a ``SOURCE_HANDLE_KEYS`` member and cannot be one (see
    :data:`athenaeum.corrections_registry.EMAIL_HANDLE_KEY`), so a registry pass would
    only add a lookup that structurally cannot match.
    """
    if not ref.address:
        return None
    from athenaeum.corrections import resolve_contact_page
    from athenaeum.corrections_registry import EMAIL_HANDLE_KEY

    try:
        return resolve_contact_page(
            {"type": PERSON_ENTITY_TYPE, "handle": {EMAIL_HANDLE_KEY: ref.address}},
            index=index,
            store=store,
            config=config,
            excluded_index=excluded_index,
        )
    except Exception:
        log.warning(
            "compile-routing: could not resolve correspondent address "
            "(issue athenaeum#1949); routing guard disabled for this file",
            exc_info=True,
        )
        return None


def page_uid(page_path: Path) -> str:
    """The ``uid`` on *page_path*'s frontmatter, or ``""``.

    Used only to name the correspondent's page in the ledger when no write
    this file made landed on it -- the misroute case, where the uid is exactly
    what a reconstruction needs and no ``updated_uids`` entry carries it.
    """
    try:
        raw = read_file(page_path)
        if raw is None:
            return ""
        meta, _ = parse_frontmatter(raw.decode("utf-8"))
    except (OSError, local.LocalRefusal, BackendKeyError):
        return ""
    if not isinstance(meta, dict):
        return ""
    uid = meta.get("uid")
    return str(uid).strip() if uid is not None else ""


def resolved_correspondent_uid(
    raw: "RawFile | None",
    *,
    index: "EntityIndex",
    store: StorageFacade,
    config: dict[str, Any] | None,
    excluded_index: Any | None = None,
    location: str | None = None,
) -> str:
    """The uid *raw*'s named correspondent resolves to, or ``""``.

    The whole read half of the guard in one call, shared by BOTH Tier-3 write
    boundaries (``compile_file._apply_tier3_results`` and
    ``batch.process_batch_run``) so the two transports cannot drift — see this
    module's docstring for why that contract is load-bearing.

    ``""`` also for a note whose writer may not read contact details
    (:mod:`athenaeum.note_rights`): :func:`classify_route` asks the owner instead.

    ``""`` means the guard is inactive, and there are three ways to get it,
    all of them ordinary: the file names no correspondent at all (the
    overwhelming majority of the corpus), the address resolves to no page, or
    it does not resolve UNIQUELY. athenaeum#1949's AC1 premise is a
    correspondent that "resolves uniquely through the same email -> uid lookup
    the corrections path uses", so anything else is not a routing question
    this can answer -- and guessing would reintroduce the misroute from the
    other side.

    *store* is the knowledge root the contacts surface is read from, for its
    default wiki and for a surface's wiki alike (athenaeum#3919); *location* is
    accepted for the callers that name the wiki and is not read.
    """
    if raw is None or not rights_of(raw).may_read():
        return ""
    ref = correspondent_from_raw(raw)
    if not ref.address:
        return ""
    resolved = resolve_correspondent_page(
        ref, index=index, store=store, config=config, excluded_index=excluded_index
    )
    if resolved is None:
        return ""
    return page_uid(resolved)


@dataclass(frozen=True)
class RouteVerdict:
    """Which of a file's proposed updates diverge from its correspondent.

    ``correspondent_uid`` is empty when the guard is inactive -- the file named
    no correspondent, or the address did not resolve uniquely -- in which case
    every other field is empty too and the caller changes nothing.

    ``prevented`` and ``logged`` are disjoint sets of indices into the
    caller's ``pending_updates``; a caller must skip the writes in
    ``prevented`` and apply the rest unchanged.
    """

    correspondent_uid: str = ""
    prevented: tuple[int, ...] = ()
    logged: tuple[int, ...] = ()
    reasons: tuple[str, ...] = ()
    #: The names of the pages not written, when the owner is asked whose page it is.
    asks: tuple[str, ...] = ()

    @property
    def active(self) -> bool:
        return bool(self.correspondent_uid)

    @property
    def divergent(self) -> tuple[int, ...]:
        return tuple(sorted({*self.prevented, *self.logged}))


def _route_by_name(
    ref: CorrespondentRef, pending_updates: list[tuple[Path, str]], will_write: "Collection[int]"
) -> RouteVerdict:
    if not ref.address:
        return RouteVerdict()

    def plain(name: object) -> str:
        return " ".join(str(name or "").split()).casefold()

    people: dict[int, str] = {}
    for position in sorted(will_write):
        meta, _ = parse_frontmatter(pending_updates[position][1])
        if plain(meta.get("type")) != PERSON_ENTITY_TYPE:
            continue
        aliases = meta.get("aliases")
        names = [meta.get("name"), *(aliases if isinstance(aliases, list) else [])]
        if ref.display_name and plain(ref.display_name) in map(plain, names):
            return RouteVerdict()
        people[position] = str(meta.get("name") or "a person")
    if not people:
        return RouteVerdict()
    return RouteVerdict(
        prevented=tuple(people),
        reasons=("no updated page has the name of the note's correspondent; the owner is asked",),
        asks=tuple(dict.fromkeys(people.values())),
    )


def route_question(raw: "RawFile", route: RouteVerdict, statement: str) -> EscalationItem:
    """The question whose page a note belongs on, for :attr:`RouteVerdict.asks`.

    *statement* is the text of the note as a question keeps it.
    """
    ref = correspondent_from_raw(raw)
    who = f"{ref.display_name} ({ref.address})" if ref.display_name else ref.address
    return EscalationItem(
        raw_ref=raw.ref,
        entity_name=ref.display_name or ref.address,
        conflict_type="classification_failed",
        description=(
            f"The note is from a conversation with {who}, and its text was about to go to the "
            f"page of somebody else: {', '.join(route.asks)}. The writer of the note "
            f"{NOT_LOOKED_UP} and nothing was written there. If the note may be kept, answer "
            f"'keep it', and {KEPT_WHERE}. {SEEN_AFTERWARDS}If it belongs to somebody else, "
            f"say to whom. Answer 'dismiss' to drop it. The note:\n\n{statement}"
        ),
    )


def classify_route(
    *,
    correspondent_uid: str,
    pending_updates: list[tuple[Path, str]],
    updated_uids: list[str],
    created_uids: list[str] | None = None,
    admitted: "Collection[int] | None" = None,
    raw: "RawFile | None" = None,
) -> RouteVerdict:
    """Decide which proposed updates diverge from the correspondent's page.

    *correspondent_uid* is the uid :func:`resolve_correspondent_page` resolved
    the note's address to; an empty value yields an inactive verdict and the
    caller changes nothing.

    **Prevent or log — and why which.** athenaeum#1949's AC1 allows either
    ("A write from that file to a different person page is either prevented
    or logged with its reason"), and the two are not equally safe in the same
    situation, so the verdict picks between them on the one fact that
    distinguishes the observed defect from legitimate work:

    - **The correspondent's page was also written** (an update landed on
      *correspondent_uid*). Then a write to another person page is ordinary
      multi-person compilation -- the summary legitimately mentioned someone
      else -- and refusing it would be a regression. Recorded as
      :data:`DIVERGENCE_LOGGED`, applied unchanged.
    - **The correspondent's page was NOT written at all.** Then this is the
      observed shape exactly: a one-correspondent summary whose own
      correspondent received nothing, while an unrelated person's page was
      rewritten with no citation of the file. Recorded as
      :data:`DIVERGENCE_PREVENTED` and refused, so the unrelated write never
      reaches disk.

    ``admitted`` is the set of ``pending_updates`` indices that will ACTUALLY
    be written -- i.e. those that already passed the caller's own
    write-boundary guards. Pass it whenever the caller has such a guard, and
    note that it is load-bearing in BOTH directions:

    - a correspondent update that the caller is going to REFUSE must not
      count as "the correspondent was written". Computing ``reached`` from
      the merely-proposed list would leave it ``True`` while nothing landed
      on that page, and a genuinely misrouted sibling write would then be
      logged instead of prevented -- the defect this guard exists to stop,
      slipping through on a technicality;
    - a refused update to ANOTHER person is not a write at all, so it cannot
      be a misroute either, and must not be reported as one.

    ``None`` means "every pending update will be written", which is correct
    for a caller with no guard of its own.

    ``created_uids`` is accepted for completeness and is only ever consulted
    for the "was the correspondent written" question. A create mints a FRESH
    uid, so it can never equal an already-resolving correspondent's uid; the
    parameter exists so a caller does not have to reason about that, and
    passing it never changes a verdict today.

    Only PERSON-page updates are ever divergent. The target's type is read
    from the pending content's own rendered frontmatter -- the exact bytes
    that would land on disk -- so a company or project update from the same
    file is left entirely alone.

    For a *raw* whose writer may not read contact details the address is not resolved. Its
    person pages are written only when one of them has the correspondent's name; else the
    owner is asked (:attr:`RouteVerdict.asks`, :func:`route_question`).
    """
    will_write = (
        range(len(pending_updates)) if admitted is None else frozenset(admitted)
    )
    if raw is not None and not rights_of(raw).may_read():
        by_name = _route_by_name(correspondent_from_raw(raw), pending_updates, will_write)
        if by_name.asks or by_name.prevented:
            queue_file.require_to_ask(raw.ref)
        return by_name
    if not str(correspondent_uid).strip():
        return RouteVerdict()
    wanted = str(correspondent_uid).strip()

    reached = wanted in {
        str(updated_uids[i]).strip()
        for i in will_write
        if i < len(updated_uids)
    }
    if not reached and created_uids:
        reached = wanted in {str(u).strip() for u in created_uids}

    prevented: list[int] = []
    logged: list[int] = []
    reasons: list[str] = []
    for position, (path, content) in enumerate(pending_updates):
        if position not in will_write:
            # Already refused by the caller's own write-boundary guard, so
            # there is no write here to route, prevent, or report.
            continue
        uid = (
            str(updated_uids[position]).strip()
            if position < len(updated_uids)
            else ""
        )
        if uid == wanted:
            continue
        meta, _ = parse_frontmatter(content)
        page_type = ""
        if isinstance(meta, dict):
            raw_type = meta.get("type")
            page_type = str(raw_type).strip().casefold() if raw_type else ""
        if page_type != PERSON_ENTITY_TYPE:
            continue
        if reached:
            logged.append(position)
            reasons.append(
                f"{DIVERGENCE_LOGGED}: update to person page {uid or path.name!r} "
                f"from a note whose correspondent is {wanted!r}; the "
                "correspondent's own page was also written, so this is treated "
                "as ordinary multi-person compilation"
            )
        else:
            prevented.append(position)
            reasons.append(
                f"{DIVERGENCE_PREVENTED}: refused an update to person page "
                f"{uid or path.name!r} from a note whose correspondent is "
                f"{wanted!r} and whose correspondent page received no write at "
                "all -- the athenaeum#1949 misroute shape"
            )
    if prevented:  # the caller asks the owner about it, before it writes a page
        queue_file.require_to_ask(None if raw is None else raw.ref)
    return RouteVerdict(
        correspondent_uid=wanted,
        prevented=tuple(prevented),
        logged=tuple(logged),
        reasons=tuple(reasons),
    )


#: Issue athenaeum#2468 removed the durable compile-route ledger this module
#: used to write (``CompileRouteRecord``/``record_compile_route``, formerly
#: at ``_compile_route_records.jsonl`` in the cache dir) and its reader
#: (``read_compile_routes``) -- nothing outside this module's own tests ever
#: read it. :func:`classify_route`'s routing GUARD (preventing or logging a
#: misroute) is unchanged; only the durable per-file row is gone.
