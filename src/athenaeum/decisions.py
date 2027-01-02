# SPDX-License-Identifier: Apache-2.0
"""Unified "human decisions needed" view (issue athenaeum#401).

Athenaeum accumulates two separate queues that need a human:

- **questions** — contradiction-detector escalations in
  ``wiki/_pending_questions.md`` (surfaced by ``athenaeum decisions``).
- **merges** — resolver merge proposals in ``wiki/_pending_merges.md``
  (previously reachable ONLY through the ``list_pending_merges`` MCP tool —
  no CLI, no briefing, so a real backlog could sit unseen for weeks).

This module builds ONE list that unifies both, each item tagged
``type: "question" | "merge"``, so any consumer (the ``decisions`` CLI, the
``merges`` CLI, a briefing sub-skill, or the ``list_pending_decisions`` MCP
tool) gets the whole queue in one call with a common shape. (Several more
item types have since joined the union — ``retraction``, ``audit``,
``quarantine``, ``proposed-rule``, and, as of issue athenaeum#1290,
``confirmation`` — see each ``*_to_decision`` function below; this
docstring's "two queues" framing predates them.)

``confirmation`` (issue athenaeum#1290) is an AGENT-raiseable item — an
agent that narrowed scope mid-build flags "implemented X without Y,
confirm?" through ``raise_decision`` (MCP) or
``athenaeum decisions raise-confirmation`` (CLI). Storage-wise it reuses the
``question`` queue's own file (``_pending_questions.md``) and block grammar
— see :func:`confirmation_to_decision` and
:func:`athenaeum.answers.raise_pending_question`'s ``kind="confirmation"``
path — so every existing question-queue mechanic (durability across a
session, ``resolve_question`` for closing it, the ``ingest-answers``
deferred-apply tick) already applies to it with zero special-casing; only
the unified VIEW's ``type`` tag and payload shape differ from a plain
question.

The hard requirement from the issue's live-triage comment: a merge item MUST
be expressed as **a question a human can actually answer**. A proposal shown
as ``merge_target_name=28e56467-…, cosine 0.84`` is undecidable; cosine
topic-similarity is not "should-merge" (0.92 wrongly fused *MCP Public Auth
Design* with *OAuth 2.1 Refresh-Token Rotation* — two different auth
systems). So every merge carries, per source page:

- the **human title** (frontmatter ``name:``, not the uuid-slug),
- a **one-line gist** (frontmatter ``description:`` or the first body line),

and a plainly-phrased ``summary`` question ("Merge these N pages into one? —
…") built from them, so a human can decide approve/reject without opening the
raw wiki files.

Layering: L4 domain/pipeline module. Aggregates OTHER L4 modules
(:mod:`athenaeum.answers`, :mod:`athenaeum.calibration`,
:mod:`athenaeum.pending_merges`, :mod:`athenaeum.quarantine`,
:mod:`athenaeum.retraction_cascade`, :mod:`athenaeum.rule_proposals`) into
one unified view and may import L3 services (``models``) freely. Factoring
rule:
this module only READS and re-shapes the three underlying queues into a
common item shape — it owns no queue's storage format or mutation path;
resolving/writing back to a given queue stays the owning module's job (e.g.
``answers.py`` for questions, ``merge.py``/``resolutions.py`` for merges).

Issue athenaeum#2934: the listing is also ONE listing across stores. Every
item names its owning store as ``store_id`` (``"personal"`` for the queues
above); a declared store's own queue (:mod:`athenaeum.store_decisions`) is
joined in when the owner holds ``answer`` on it, and contributes nothing
otherwise.

Issue athenaeum#1992 narrows that factoring rule for exactly the three types
its own AC3 names. ``merge`` and ``question``/``confirmation`` are the two
types that once had a REAL legacy CLI of their own (``athenaeum merges`` and
``athenaeum questions``, deprecated by athenaeum#1992 and removed in 0.24.0
by athenaeum#2457); ``audit`` has no legacy CLI of its own
(it was always only reachable through this module's union — see
:func:`audit_to_decision`'s own docstring and the PII-hazard note in
:func:`migrate_legacy_queues`), but AC3 names it explicitly alongside the
other two, so it gets the same treatment. For these three, this module now
OWNS a persisted unified-schema store (:func:`migrate_legacy_queues`,
:data:`MIGRATED_QUEUE_FILENAME`) that :func:`list_pending_decisions` reads
back FROM (sync-then-read, on every call) rather than re-deriving
independently — this is the first time this module has written anything to
disk, and the store is the thing actually consumed, not an unread mirror.
Mutation of an individual item's disposition still belongs to the owning
module (:func:`athenaeum.merge_resolution.resolve_merge`,
:func:`athenaeum.answers.resolve_by_id`,
:func:`athenaeum.calibration.record_audit_review`) unchanged — migrating/
re-syncing the store never calls any of them, by construction (see
:func:`migrate_legacy_queues`'s own docstring); an answer landing on a
legacy store is picked up on the VERY NEXT ``list_pending_decisions`` call,
since the sync is unconditional, not a cache. ``list_pending_decisions`` is
a READ api, so the store's write is fail-soft: a read-only knowledge store,
a permission error, or a full disk degrades PERSISTENCE (logged, never
raised — the same contract as
:func:`athenaeum.decision_budget.record_decision_answered`'s ledger
append), never the read itself, because the records that write just
attempted to persist are also what gets returned
(:attr:`MigrationReport.records`) — one construction, not two. The
remaining three types
(``retraction``, ``quarantine``, ``proposed-rule``) are ledger-derived,
ephemeral-by-design records outside AC3's named scope, so they stay pure
read-time projections, unchanged.

``_cmd_audit.py`` (the ``athenaeum audit`` CLI) is a DIFFERENT, unrelated
surface — page-freshness auditing (``last_audited``/``retirement_candidate``
written into each wiki page's own frontmatter), not a pending-decision
queue at all, with no disposition and no overlap with this module's own
``audit`` item type (calibration-sampled T1/T2 review). It is deliberately
NOT flagged deprecated by athenaeum#1992 — see the PR description for the
explicit reading of AC2 this rests on.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from athenaeum import storage
from athenaeum.answers import (
    PendingQuestion,
    asked_together,
    different_notes,
    engine_text,
    held_reason,
    parse_pending_questions,
    question_for_all,
)
from athenaeum.answers_closed import read_closed_answers
from athenaeum.auto_apply_proposals import list_pending_auto_apply_threshold_proposals
from athenaeum.calibration import (
    AUDIT_KIND,
    RECOMMENDATION_KIND,
    REVIEW_KIND,
    TRIAGE_REVIEW_CONFIRM,
    TRIAGE_REVIEW_OVERTURN,
    TRIAGE_TIER_NAME,
    read_calibration_ledger,
)
from athenaeum.decision_framing import (
    PRIVACY_CONFLICT_TYPES,
    PRIVACY_GROUP_CONFLICT_TYPE,
    STATE_HELD,
    answerable_as,
    frame_decision,
    privacy_rule_of,
    shown_presentation,
    state_digest_for,
    template_presentation,
    with_fixed_wording,
)
from athenaeum.decision_presentations import (
    load_presentations,
    save_presentations,
    stored_presentation,
)
from athenaeum.dimension_proposals import list_pending_dimension_proposals
from athenaeum.gone_merges import SHORT, GoneMerges
from athenaeum.merge_drop_guard import DROPS_VALUES_ERROR_CODE, bodies_only, item_drops
from athenaeum.models import parse_frontmatter
from athenaeum.note_names import public_ref
from athenaeum.note_rights import is_about_an_address
from athenaeum.page_labels import QUESTION_PREFIX
from athenaeum.page_recompile_queue import list_pending_page_recompile_plans
from athenaeum.pagination import paginate
from athenaeum.pending_merges import (
    PendingMerge,
    parse_pending_merges,
    source_finder,
)
from athenaeum.policy_pack_edit_proposals import (
    POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME,
    list_pending_policy_pack_edit_proposals,
)
from athenaeum.quarantine import list_pending_quarantine
from athenaeum.queue_file import QueueUnreadable
from athenaeum.queue_tombstones import hidden_item_ids
from athenaeum.relevance_policy_edit import (
    list_pending_proposals as list_pending_relevance_policy_edits,
)
from athenaeum.request_context import internal_listing
from athenaeum.resolutions import CLAIM_REMOVING_ACTIONS
from athenaeum.retraction_cascade import read_retraction_reviews
from athenaeum.rule_proposals import list_pending_rule_proposals
from athenaeum.schema_amendment_proposals import list_pending_schema_amendment_proposals
from athenaeum.sidecar_blocks import outside_fences
from athenaeum.store_decisions import PERSONAL_STORE_ID, collect_store_decisions
from athenaeum.tier_movement_proposals import (
    TIER_MOVEMENT_ITEM_TYPE,
    TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME,
    list_pending_tier_movement_proposals,
)
from athenaeum.triage_recommendations import PageMap, with_quotes
from athenaeum.verdicts import page_id_for_path

log = logging.getLogger(__name__)

# Keys the resolver appends to a pending-question block tail (issue athenaeum#126),
# re-extracted verbatim when ``--with-proposal`` is requested. Inherited from
# the removed ``athenaeum questions`` surface (issue athenaeum#2457), which is
# where this tuple used to be duplicated.
_PROPOSAL_KEYS = (
    "**Proposed resolution**:",
    "**Confidence**:",
    "**Rationale**:",
    "**Source precedence**:",
)

# A leading ``<uid>-`` slug prefix on a wiki filename (hex uid, 6+ chars) —
# stripped when falling back to a filename-derived title.
_UID_PREFIX_RE = re.compile(r"^[0-9a-f]{6,}-(?P<rest>.+)$")

# Conventional auto-memory filename prefixes (see the frontmatter ``type``);
# stripped for a friendlier fallback title when there is no ``name:``.
_MEMORY_PREFIXES = ("feedback_", "project_", "reference_", "user_", "recall_")

#: Every ``PendingQuestion.decision_kind`` value :func:`question_to_decision`
#: (and :func:`migrate_legacy_queues`'s own explicit dispatch) knows how to
#: route to a dedicated builder, or the plain-question default. Kept as its
#: own named set (issue athenaeum#1992) so an unrecognized kind is a loud,
#: logged gap rather than a silent fallthrough — see
#: :func:`migrate_legacy_queues`.
_KNOWN_QUESTION_DECISION_KINDS = frozenset({"question", "confirmation", "coordinate"})

# Cap for a one-line gist so a ``decisions list`` line stays readable.
_GIST_LIMIT = 160

# Fallback cap on rendered sources per merge item (issue athenaeum#431) used when a
# caller does not resolve its own value from config. Mirrors the code default
# in :func:`athenaeum.decision_settings.resolve_decisions_max_sources_per_merge` (kept as
# a plain literal here, not an import, to avoid a decisions->config->decisions
# import cycle risk; the two are covered by
# ``tests/test_bound_merge_read_path.py``'s config-parity check).
_DECISIONS_MAX_SOURCES_DEFAULT = 20

# Fallback per-item context cap (issue athenaeum#717) used when a caller does not
# resolve its own value from config. Mirrors the code default in
# :func:`athenaeum.decision_settings.resolve_decisions_max_item_context_tokens` (kept as a
# plain literal here for the same reason as the cap above — no
# decisions->config->decisions import risk; the two are covered by the
# config-parity check in ``tests/test_decision_framing.py``).
_DECISIONS_MAX_ITEM_CONTEXT_TOKENS_DEFAULT = 1500


#: What a text is to the caller a listing is built for: set for a remote one, so that a text
#: is masked before it is cut (:func:`athenaeum.queue_privacy.remote_view`).
_shown_as: ContextVar[Callable[[Any], Any] | None] = ContextVar("shown_as", default=None)


def _one_line(text: str, *, limit: int = _GIST_LIMIT) -> str:
    """Collapse ``text`` to a single trimmed line, truncated to ``limit``."""
    shown_as = _shown_as.get()
    collapsed = " ".join(text.split())
    collapsed = collapsed if shown_as is None else shown_as(collapsed)
    if len(collapsed) > limit:
        return collapsed[: limit - 1].rstrip() + "…"
    return collapsed


def _extract_proposal_block(raw_block: str) -> str:
    """Pull the trailing 4-key proposal block out of a question ``raw_block``.

    Inherited verbatim from the removed ``athenaeum questions`` surface
    (issue athenaeum#2457), so the ``decisions`` view renders exactly the
    proposal text that view did. Returns ``""`` when the block carries no
    proposal. A line inside a quoted field is not part of it.
    """
    proposal_lines: list[str] = []
    for line in outside_fences(raw_block).splitlines():
        stripped = line.strip()
        if any(stripped.startswith(key) for key in _PROPOSAL_KEYS):
            proposal_lines.append(stripped)
    return "\n".join(proposal_lines)


def _fallback_title(source: str) -> str:
    """Derive a readable title from a source path when frontmatter is absent.

    Strips a leading ``<uid>-`` wiki prefix (e.g.
    ``34f82884-auth-authentication`` -> ``auth-authentication``) or a
    conventional auto-memory prefix (``user_alice_a`` -> ``alice_a``) so the
    fallback is never a bare uuid-slug.
    """
    stem = Path(source).stem
    m = _UID_PREFIX_RE.match(stem)
    if m:
        return m.group("rest")
    for prefix in _MEMORY_PREFIXES:
        if stem.startswith(prefix):
            return stem[len(prefix) :]
    return stem


def _first_body_line(body: str) -> str:
    """First non-blank, non-heading line of a memory body (the gist fallback)."""
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return stripped
    return ""


# A whole title or file stem that is only a machine identifier (athenaeum#4239):
# a hexadecimal run or a UUID that mixes letters and digits.
_HEX_GROUPS_RE = re.compile(r"[0-9a-f]+(?:-[0-9a-f]+)*", re.IGNORECASE)
_UUID_GROUPS = [8, 4, 4, 4, 12]


def _is_identifier(text: str) -> bool:
    if _HEX_GROUPS_RE.fullmatch(text) is None:
        return False
    groups = [len(part) for part in text.split("-")]
    if groups != _UUID_GROUPS and (len(groups) > 1 or groups[0] < 8):
        return False
    return any(c.isdigit() for c in text) and any(c.isalpha() for c in text)


def source_info(
    source: str,
    *,
    may_read: Callable[[str], bool] | None = None,
    resolve: Callable[[str], Path | None] | None = None,
    hidden: Callable[[Path], bool] | None = None,
) -> dict:
    """Resolve one merge source path to ``{path, title, gist}``.

    ``title`` prefers the frontmatter ``name:``; ``gist`` prefers the
    frontmatter ``description:`` and otherwise falls back to the first body
    line. When the file is missing or unreadable, ``title`` degrades to a
    filename-derived slug and ``gist`` is empty — the item is still an
    answerable question, just without the page's own words.

    athenaeum#4239: ``problem`` (only then) is ``"file not found"`` or ``"file
    could not be read"``, or says the file is not one of the store's own and was
    not opened. *resolve* finds the file a stored source names; without
    it only an absolute path is ever called missing. A file *hidden* answers
    true for is named by its path alone (``private``).
    """
    path = (resolve(source) if resolve else None) or Path(source).expanduser()
    problem = ""
    title = ""
    gist = ""
    allowed = True
    try:
        allowed = may_read is None or may_read(str(path))
        raw = storage.dir_view(path.parent).pages.read(path.name) if allowed else None
        text = raw.decode("utf-8") if raw is not None else None
        if not allowed:
            problem = "not opened: it is not one of the store's own files"
        elif raw is None and (resolve is not None or path.is_absolute()):
            problem = "file not found"
    except (OSError, UnicodeDecodeError, storage.BackendKeyError, storage.local.LocalRefusal):
        text = None
        problem = "file could not be read"
    if text is not None:
        meta, body = parse_frontmatter(text)
        if isinstance(meta, dict):
            raw_name = meta.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                title = raw_name.strip()
            raw_desc = meta.get("description")
            if isinstance(raw_desc, str) and raw_desc.strip():
                gist = _one_line(raw_desc)
        if not gist:
            gist = _one_line(_first_body_line(body))
    # A file left unopened because it is not one of the store's own is still
    # marked when fewer may read it.
    private = (text is not None or not allowed) and hidden is not None and hidden(path)
    if private:
        title = gist = ""
    if not title:
        title = _fallback_title(source)
    info: dict[str, Any] = {"path": source, "title": title, "gist": gist}
    if private:
        info["private"] = True
    if problem:
        info["problem"] = problem
    return info


# ---------------------------------------------------------------------------
# Subject naming (issue athenaeum#2520): every item says WHICH pages it is
# about, by title plus path, never only by a hash / uid prefix / slug.
# ---------------------------------------------------------------------------

#: The ``(proposal <id>)`` marker a fold-widen question carries in its
#: description (:mod:`athenaeum.pending_merges` writes it) -- the only link
#: from that question back to the merge proposal, and so to the pages folded.
_PROPOSAL_REF_RE = re.compile(r"\(proposal (?P<id>[0-9a-f]{6,})\)")


class QueueView(Protocol):
    """What a listing asks about the caller it answers (:mod:`athenaeum.queue_access`)."""

    owner: bool

    @property
    def reads_everything(self) -> bool: ...

    @property
    def reads_notes(self) -> bool: ...

    def shows(self, item: Mapping[str, Any]) -> bool: ...


class SubjectResolver:
    """Resolves the raw identifiers a queue item carries (a page path, a uid
    or uid prefix, a slug, a proposal id) to ``{title, path, ref, resolved}``
    subject dicts a human can read.

    Read-only and best-effort: an identifier that cannot be resolved (page
    deleted, ledger row older than the data it needs) yields a subject that
    keeps the RAW id as its ``title`` with ``resolved: False`` rather than
    raising or dropping it -- the item stays answerable, exactly as
    :func:`source_info` degrades for a missing file. Constructed once per
    queue build so the pending-merge lookup is parsed at most once.
    """

    def __init__(
        self, store: storage.StorageFacade | None, *, location: str | None = None
    ) -> None:
        self.wiki_root: Path | None = None
        self._store = store
        self._may_act: Callable[..., bool] | None = None
        # A page a question names is found, and withheld, as a merge's source is.
        self._resolve: Callable[[str], Path | None] | None = None
        self._hidden: Callable[[Path], bool] | None = None
        if store is not None:
            self.wiki_root = store.directory("wiki", location=location)
            self._resolve = source_finder(store, location=location)
            self._hidden = _more_private_than_wiki(store, location)
        self._merges: dict[str, list[str]] | None = None
        self._names: list[str] | None = None
        self._name_set: set[str] = set()

    def may_read(self, source: str) -> bool:
        """Whether the file *source* names, if any, is one of the store's own."""
        path = Path(source).expanduser()
        if self._store is None or not storage.local.probe(path).is_file:
            return True
        if self._may_act is None:
            self._may_act = storage.own_files(self._store)
        return self._may_act(path)

    def page(self, source: str) -> dict:
        """Subject for a page path (title from frontmatter ``name:``)."""
        info = source_info(
            source, may_read=self.may_read, resolve=self._resolve, hidden=self._hidden
        )
        return {
            "title": info["title"],
            "path": info["path"],
            "ref": source,
            "resolved": storage.local.probe(Path(source).expanduser()).is_file,
        }

    def _page_names(self) -> list[str]:
        """The wiki directory's ``*.md`` filenames, sorted, listed once per
        resolver (athenaeum#4162: a listing per lookup made the queue cost grow
        with pending questions times wiki size)."""
        if self._names is None:
            names: list[str] = []
            if self.wiki_root is not None:
                view = storage.dir_view(self.wiki_root)
                if view.present():
                    try:
                        names = sorted(
                            m.key.name
                            for m in view.files.list("", recursive=False, pattern="*.md")
                        )
                    except OSError:
                        names = []
            self._names = names
            self._name_set = set(names)
        return self._names

    def _find(self, patterns: list[str]) -> Path | None:
        """First name, in pattern order then sorted, matching one of *patterns*."""
        names = self._page_names()
        if self.wiki_root is None:
            return None
        for pattern in patterns:
            hit = next(self._matches(names, pattern), None)
            if hit is not None:
                return self.wiki_root / hit
        return None

    def _matches(self, names: list[str], pattern: str) -> Iterator[str]:
        # The literal and leading-``*`` shapes skip fnmatch, which over a large
        # wiki, once per queue item, is slow by itself.
        if not any(c in pattern for c in "*?["):
            if pattern in self._name_set:
                yield pattern
        elif pattern.startswith("*") and not any(c in pattern[1:] for c in "*?["):
            yield from (n for n in names if n.endswith(pattern[1:]))
        else:
            yield from (n for n in names if fnmatch.fnmatchcase(n, pattern))

    def uid(self, uid: str) -> dict:
        """Subject for an entity uid (full or prefix): the page whose filename
        is ``<uid>.md`` or ``<uid>*-<slug>.md``."""
        uid = str(uid).strip()
        found = self._find([f"{uid}*.md"]) if uid else None
        if found is None:
            return {"title": uid, "path": "", "ref": uid, "resolved": False}
        subject = self.page(str(found))
        subject["ref"] = uid
        return subject

    def slug(self, slug: str) -> dict:
        """Subject for a page slug: ``<slug>.md`` or ``<uid>-<slug>.md``."""
        slug = str(slug).strip()
        found = self._find([f"{slug}.md", f"*-{slug}.md"]) if slug else None
        if found is None:
            return {"title": slug, "path": "", "ref": slug, "resolved": False}
        subject = self.page(str(found))
        subject["ref"] = slug
        return subject

    def proposal_sources(self, proposal_id: str) -> list[str]:
        """Source paths of the merge proposal ``proposal_id`` (live or
        archived), ``[]`` when no such proposal is on disk."""
        if self._merges is None:
            self._merges = {}
            if self.wiki_root is not None:
                for name in ("_pending_merges.md", "_pending_merges_archive.md"):
                    try:
                        for pm in parse_pending_merges(self.wiki_root / name):
                            self._merges.setdefault(pm.id, list(pm.sources))
                    except QueueUnreadable:
                        raise
                    except (OSError, UnicodeDecodeError, ValueError):
                        continue
        return self._merges.get(proposal_id, [])


def _subjects_text(subjects: list[dict]) -> str:
    """``"Title" (path); "Title" (path)`` -- the path is omitted for a subject
    that did not resolve to one."""
    return "; ".join(
        f'"{s["title"]}" ({s["path"]})' if s.get("path") else f'"{s["title"]}"'
        for s in subjects
    )


def _not_offered(source_infos: list[dict]) -> str:
    """Why a merge question should not be one of the daily items, else ``""``."""
    if not source_infos:
        return ""
    if all("problem" in info for info in source_infos):
        return "none of its source files can be read"
    if all(_is_identifier(info["title"]) and not info["gist"] for info in source_infos):
        return "its pages are named only by identifiers and have no text"
    return ""


def _more_private_than_wiki(
    store: storage.StorageFacade, location: str | None
) -> Callable[[Path], bool]:
    """Whether a file lies on a surface fewer may read than the wiki (athenaeum#4239)."""
    private = storage.roots_more_private_than(store, location=location)

    def hidden(path: Path) -> bool:
        found = storage.local.probe(path).resolved
        return any(found.is_relative_to(root) for root in private)

    return hidden


def _merge_question(target_name: str, source_infos: list[dict]) -> str:
    """Phrase a merge proposal as a plain, answerable question.

    e.g. ``Merge these 2 pages into "auth"? — "MCP Public Auth Design": <gist>;
    "OAuth 2.1 Refresh-Token Rotation": <gist>``. This is the field the
    live-triage comment on athenaeum#401 requires so cosine similarity alone can't
    mislead the human.
    """
    n = len(source_infos)
    titles = Counter(info["title"] for info in source_infos)
    parts = []
    for info in source_infos:
        title, gist, problem = info["title"], info["gist"], info.get("problem")
        if info.get("private"):
            parts.append(info["path"])
            continue
        part = f'"{title}"'
        if problem or titles[title] > 1 or _is_identifier(title):
            part += f' ({info["path"]})'
        if problem:
            part += f" [{problem}]"
        parts.append(f"{part}: {gist}" if gist else part)
    detail = "; ".join(parts) if parts else "(no readable sources)"
    noun = "page" if n == 1 else "pages"
    into = f'"{target_name}"' if target_name else "one page"
    return f"Merge these {n} {noun} into {into}? — {detail}"


def merge_to_rich(
    pm: PendingMerge,
    *,
    may_read: Callable[[str], bool] | None = None,
    resolve: Callable[[str], Path | None] | None = None,
    hidden: Callable[[Path], bool] | None = None,
) -> dict:
    """Convert a :class:`PendingMerge` to the ``merges`` CLI/MCP dict.

    Carries per-source ``title`` + ``gist`` and a phrased ``question`` so the
    output is decidable without opening the raw wiki files (issue athenaeum#401).

    Issue athenaeum#1170 code review: the phrased ``question`` uses
    ``pm.display_name or pm.merge_target_name`` — never bare
    ``merge_target_name`` — so a proposal whose ``merge_target_name`` is a
    machine-shaped value (e.g. :mod:`athenaeum.name_collisions` deliberately
    passes the canonical page's FILENAME STEM there, for correct
    fold-target derivation against an entity-template ``<uid>-<slug>.md``
    page) still asks a decidable, human-readable question — this module's
    own founding complaint (see module docstring) is exactly a proposal
    "shown as `merge_target_name=28e56467-…`" being undecidable.
    ``pm.display_name`` is ``""`` for every pre-athenaeum#1170 block, so this
    falls through to the unchanged ``merge_target_name`` behavior there.
    ``merge_target_name`` itself (the dict key below) is UNCHANGED — still
    the mechanical slug-derivation value, not the display one — so a
    caller resolving/approving by that field is unaffected.
    """
    source_infos = [
        source_info(s, may_read=may_read, resolve=resolve, hidden=hidden) for s in pm.sources
    ]
    # athenaeum#4239: an identifier is not printed as though it were a name.
    display = pm.display_name or (
        "" if _is_identifier(pm.merge_target_name) else pm.merge_target_name
    )
    return {
        "id": pm.id,
        "merge_target_name": pm.merge_target_name,
        "created_at": pm.created_at,
        "confidence": pm.confidence,
        "rationale": pm.rationale,
        "question": _merge_question(display, source_infos),
        "sources": source_infos,
    }


def merge_to_decision(
    pm: PendingMerge,
    *,
    max_sources: int = _DECISIONS_MAX_SOURCES_DEFAULT,
    may_read: Callable[[str], bool] | None = None,
    resolve: Callable[[str], Path | None] | None = None,
    hidden: Callable[[Path], bool] | None = None,
) -> dict:
    """Convert a :class:`PendingMerge` to a unified decision dict.

    Issue athenaeum#431 (read-path defense-in-depth): the decisions view previously
    rendered EVERY source of a merge with no cap, so a proposal with a very
    large source list could blow out a single decision item's payload. The
    rendered ``payload["sources"]`` list is capped to ``max_sources`` entries;
    when sources are omitted, ``payload["sources_omitted"]`` carries the
    accurate remainder count (``0`` when nothing was omitted, so a normal-
    sized merge's payload is unchanged from before this cap existed).
    ``max_sources <= 0`` disables the cap (all sources rendered).

    Args:
        pm: The pending merge to convert.
        max_sources: Cap on rendered sources — see
            :func:`athenaeum.decision_settings.resolve_decisions_max_sources_per_merge`
            for the config-resolved default (env > yaml > 20).
    """
    rich = merge_to_rich(pm, may_read=may_read, resolve=resolve, hidden=hidden)
    all_sources = rich["sources"]
    if max_sources > 0 and len(all_sources) > max_sources:
        shown_sources = all_sources[:max_sources]
        omitted = len(all_sources) - max_sources
    else:
        shown_sources = all_sources
        omitted = 0
    drops, unmerged = item_drops(pm), bodies_only(pm)  # athenaeum#4152
    withheld = _not_offered(all_sources)  # athenaeum#4239, judged before the cap
    return {
        "type": "merge",
        "id": rich["id"],
        "created_at": rich["created_at"],
        "summary": rich["question"],
        "confidence": rich["confidence"],
        **({"not_offered": withheld} if withheld else {}),
        "payload": {
            "merge_target_name": rich["merge_target_name"],
            "rationale": rich["rationale"],
            "sources": shown_sources,
            "sources_omitted": omitted,
            **({"dropped_fields": drops} if drops else {}),
            **({"body_only_sources": unmerged} if unmerged else {}),
        },
    }


def confirmation_to_decision(pq: PendingQuestion) -> dict:
    """Convert a confirmation-kind :class:`PendingQuestion` to a unified decision dict.

    A ``type: "confirmation"`` item (issue athenaeum#1290): an agent narrowed
    scope mid-build and raised "implemented X without Y, confirm?" through
    ``raise_decision`` (MCP) or ``athenaeum decisions raise-confirmation``
    (CLI). Storage-wise this is STILL a block in ``_pending_questions.md`` —
    :func:`question_to_decision` dispatches here purely on
    ``pq.decision_kind == "confirmation"``; nothing about resolution differs
    (the existing ``resolve_question`` tool / ``athenaeum ingest-answers``
    tick closes it exactly like any other question block, since both
    operate on the raw block text, never on ``type``).

    ``summary`` is a plainly-phrased confirm question — mirroring
    :func:`_merge_question`'s "never show a raw score, phrase it as
    something a human can answer" rule — built from the structured fields
    rather than reusing ``pq.question`` verbatim, so a bare/generic question
    string (as a default-generated one can be) never has to carry the whole
    story alone.
    """
    summary = (
        f'{pq.raiser} narrowed scope on {pq.repo}#{pq.issue_ref}: implemented '
        f'"{pq.implemented_behavior}" instead of "{pq.alternative}" '
        f"(scope narrowed: {pq.narrowed_scope}) — confirm?"
    )
    return {
        "type": "confirmation",
        "id": pq.id,
        "created_at": pq.created_at,
        "summary": summary,
        "confidence": None,
        "payload": {
            "raiser": pq.raiser,
            "repo": pq.repo,
            "issue_ref": pq.issue_ref,
            "narrowed_scope": pq.narrowed_scope,
            "implemented_behavior": pq.implemented_behavior,
            "alternative": pq.alternative,
            "raised_at": pq.raised_at,
            "question": pq.question,
            "context": pq.description,
            "raised_by": pq.raised_by,
        },
    }


def coordinate_to_decision(pq: PendingQuestion) -> dict:
    """Convert a coordinate-kind :class:`PendingQuestion` to a unified decision dict.

    A ``type: "coordinate"`` item (issue athenaeum#1993): a batched
    :func:`athenaeum.verdict_effects.queue_coordinate_batch` request for an
    ``underdetermined`` comparator pair/claim/cluster -- the comparator
    could not resolve a separator dimension on one or both sides, and needs
    a human to supply it. Storage-wise this is STILL a block in
    ``_pending_questions.md`` written by the DETECTOR side
    (:func:`athenaeum.tiers.tier4_escalate`) -- :func:`question_to_decision`
    dispatches here purely on ``pq.decision_kind == "coordinate"``, the
    SAME mechanism athenaeum#1290 added for ``confirmation`` (an
    AGENT-raised kind on the same file). Resolution differs: answering one
    goes through ``decision_framing.answerable_as("coordinate")`` to a
    dedicated applier (:mod:`athenaeum.decision_answers`), not the
    free-text question path.

    ``payload["members"]`` recovers the batch's per-pair dimension list
    from the block's machine-parseable marker
    (:func:`athenaeum.verdict_effects.parse_coordinate_batch_members`) --
    the only on-disk structure that survives into a LATER process (this
    one): the batch's :class:`~athenaeum.verdict_effects.EffectResult`
    lived only in the writer's call stack. ``payload["batch_ref"]`` is
    ``pq.source`` -- the header's ``(from ...)`` reference, which
    :func:`athenaeum.tiers.tier4_escalate` stamps from
    ``EscalationItem.raw_ref`` (:func:`athenaeum.verdict_effects._batch_ref`)
    -- the SAME id an answer must name via ``--id`` to resolve this item.
    """
    from athenaeum.verdict_effects import parse_coordinate_batch_members

    return {
        "type": "coordinate",
        "id": pq.id,
        "created_at": pq.created_at,
        "summary": pq.question,
        "confidence": None,
        "payload": {
            "batch_ref": pq.source,
            "conflict_type": pq.conflict_type,
            "description": pq.description,
            "members": parse_coordinate_batch_members(pq.description),
            "raised_by": pq.raised_by,
        },
    }


def _how_many(pq: PendingQuestion) -> str:
    """The number of values a question about several is about, as its text says."""
    if pq.conflict_type != PRIVACY_GROUP_CONFLICT_TYPE:
        return ""
    number, _, _ = pq.description.partition(" values.")
    return f" {number} values." if number.isdigit() else ""


def question_to_decision(
    pq: PendingQuestion,
    *,
    with_proposal: bool = False,
    resolver: SubjectResolver | None = None,
) -> dict:
    """Convert a :class:`PendingQuestion` to a unified decision dict.

    ``payload["raised_by"]`` (issue athenaeum#912) is ``""`` for a detector-raised
    block (every ``tier4_escalate`` block, including every block that
    predates athenaeum#912) and ``"agent"`` for one filed via the
    ``raise_decision`` MCP tool (:func:`athenaeum.answers.raise_pending_question`)
    — the queue's provenance signal so an agent-raised item is never
    mistaken for a corpus-detected contradiction.

    Issue athenaeum#1290: a block whose ``decision_kind`` is
    ``"confirmation"`` is delegated to :func:`confirmation_to_decision`
    instead — a DIFFERENT ``type`` in the unified view (``"confirmation"``,
    not ``"question"``) with a richer, structured payload. Issue athenaeum#1993
    adds a second such delegation: ``decision_kind == "coordinate"`` goes to
    :func:`coordinate_to_decision`. Both are purely ADDITIVE branches; an
    ordinary question's returned dict (``decision_kind == "question"``,
    true for every block that predates either issue and every plain
    ``raise_decision`` call) is byte-for-byte unchanged.
    """
    if pq.decision_kind == "confirmation":
        return confirmation_to_decision(pq)
    if pq.decision_kind == "coordinate":
        return coordinate_to_decision(pq)
    # The queue file is synced. Of a question about a withheld value only what an answer is
    # checked against is shown, so nobody can add words the owner would go by.
    checked = pq.conflict_type in PRIVACY_CONFLICT_TYPES
    is_date = re.fullmatch(r"\d{4}-\d\d-\d\d", pq.created_at)
    payload: dict = {
        "entity": pq.entity,
        "source": pq.source,
        "question": pq.question,
        "conflict_type": pq.conflict_type,
        "description": pq.description,
        "raised_by": pq.raised_by if not checked else "",
    }
    if pq.previous_answer and not checked:
        payload["previous_answer"] = pq.previous_answer
    if with_proposal and not checked:
        payload["proposal"] = _extract_proposal_block(pq.raw_block)
    subjects = [] if checked else _question_subjects(pq, resolver or SubjectResolver(None))
    if subjects:
        payload["subjects"] = subjects
    return {
        "type": "question",
        "id": pq.id,
        "created_at": pq.created_at if is_date or not checked else "",
        "summary": _with_subjects(pq.question, subjects) + _how_many(pq),
        "confidence": None,
        "payload": payload,
    }


def _with_subjects(question: str, subjects: list[dict]) -> str:
    """``question`` followed by the pages it concerns, when there are any and
    the question does not already name every one by title."""
    missing = [s for s in subjects if s["title"] not in question]
    if not missing:
        return question
    return f"{question} — pages: {_subjects_text(missing)}"


def _question_subjects(pq: PendingQuestion, resolver: SubjectResolver) -> list[dict]:
    """The pages a plain question concerns, by title plus path.

    The page its ``source`` points at, when that is a real file; and, for a
    fold-widen question (which names the canonical by slug and carries only a
    ``(proposal <id>)`` back-reference to what was folded), the folded
    pages recovered from that proposal.
    """
    subjects: list[dict] = []
    if pq.source and storage.local.probe(Path(pq.source).expanduser()).is_file:
        subjects.append(resolver.page(pq.source))
    elif pq.entity:
        slug_subject = resolver.slug(pq.entity)
        if slug_subject["resolved"]:
            subjects.append(slug_subject)
    ref = _PROPOSAL_REF_RE.search(engine_text(pq))
    if ref:
        known = {s["path"] for s in subjects}
        for src in resolver.proposal_sources(ref.group("id")):
            if src not in known:
                subjects.append(resolver.page(src))
    return subjects


def retraction_to_decision(rec: dict, *, resolver: SubjectResolver | None = None) -> dict:
    """Convert a retraction-cascade review record to a unified decision dict.

    A ``type: "retraction"`` item (issue athenaeum#435): a supporting source of a
    completed merge was retracted, so the merge is flagged for a human to
    decide whether it still holds. The merge is never auto-unmerged — this is
    purely a "please look" signal. ``confidence`` is ``None`` (there is no
    similarity score behind a retraction; it is a hard provenance fact).
    """
    slug = rec.get("canonical_slug") or "(unknown page)"
    ref = rec.get("retracted_ref", "")
    reason = rec.get("reason", "")
    reason_tail = f" (retraction reason: {_one_line(reason)})" if reason else ""
    payload: dict = {
        "merge_id": rec.get("merge_id"),
        "canonical_slug": rec.get("canonical_slug"),
        "retracted_ref": ref,
        "reason": reason,
    }
    page_tail = ""
    if rec.get("canonical_slug"):
        subject = (resolver or SubjectResolver(None)).slug(str(rec["canonical_slug"]))
        if subject["resolved"]:
            payload["subjects"] = [subject]
            page_tail = f" (page: {_subjects_text([subject])})"
    summary = (
        f'A retracted source "{ref}" supported the merge into "{slug}"{page_tail} — '
        f"review whether that merge still holds.{reason_tail}"
    )
    return {
        "type": "retraction",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": payload,
    }


def _with_recommendation(item: dict, suggestion: dict | None) -> dict:
    """*item* saying what an answerer who is not a person would decide."""
    if suggestion is None:
        return item
    who, verdict = suggestion.get("recommended_by"), suggestion.get("verdict")
    return {
        **item,
        "summary": f"{item['summary']} {who} recommends {verdict!r}; a person decides.",
        "payload": {**item["payload"], "recommended": {"by": who, "verdict": verdict}},
    }


def audit_to_decision(rec: dict, *, resolver: SubjectResolver | None = None) -> dict:
    """Convert a sampled tier-audit item to a unified decision dict (issue athenaeum#438).

    A ``type: "audit"`` item — distinguishable from an ordinary escalation —
    surfaces a randomly-sampled T1 reject, T2 approval, or (issue
    athenaeum#2219) above-threshold ATTRIBUTION placement for human
    calibration review. Confirming it leaves the tier's original decision
    untouched; overturning it records a calibration signal (and, for the
    attribution tier only, re-files the value through the placement
    executor — see
    :func:`athenaeum.pii_attribution.record_attribution_audit_review`; this
    function never does that itself). ``confidence`` is ``None``.

    **Masked values only (design §8.1).** *rec* is a raw calibration-ledger
    record — for the attribution tier, :func:`athenaeum.pii_attribution.
    _escalate_suspect_inner`'s sampler call site already masks ``reason``
    before it is ever written (:func:`athenaeum.pii.mask_contact_address`),
    so there is no raw contact value for this function to leak; it reads
    every field through verbatim, the same as it always has for T1/T2.
    """
    tier = rec.get("tier", "")
    verdict = rec.get("verdict", "")
    proposal_id = rec.get("proposal_id", "")
    reason = rec.get("reason", "")
    question_class = rec.get("question_class")
    reason_tail = f" (tier reason: {_one_line(reason)})" if reason else ""
    class_tail = f" [{question_class}]" if question_class else ""
    subjects = _audit_subjects(rec, resolver or SubjectResolver(None))
    ask = "confirm the verdict or overturn it"
    if tier == TRIAGE_TIER_NAME:
        # athenaeum#4358: only the pages still on disk are named.
        subjects = [s for s in subjects if s["resolved"]]
        ask = f"answer '{TRIAGE_REVIEW_CONFIRM}' or '{TRIAGE_REVIEW_OVERTURN}'"
    about = f" about {_subjects_text(subjects)}" if subjects else ""
    summary = (
        f"Calibration audit: tier {tier}{class_tail} returned {verdict!r} on "
        f"proposal {proposal_id}{about} — {ask}.{reason_tail}"
    )
    payload: dict = {
        "tier": tier,
        "verdict": verdict,
        "proposal_id": proposal_id,
        "reason": reason,
        "sample_rate": rec.get("sample_rate"),
        "question_class": question_class,
    }
    if subjects:
        payload["subjects"] = subjects
    return {
        "type": "audit",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": payload,
    }


def _audit_subjects(rec: dict, resolver: SubjectResolver) -> list[dict]:
    """The pages a calibration audit record is about.

    Records written since athenaeum#2520 carry the page paths (``sources``)
    and/or entity uids (``uids``) the tier decided over. An older record
    carries only ``proposal_id`` -- for a merge-proposal screen or a
    default-acceptance sample that is the pending merge's id, so the pages
    are recovered from the proposal itself when it is still on disk. Nothing
    resolvable -> ``[]`` (the item keeps its raw ``proposal_id`` wording).
    """
    subjects = [resolver.page(str(p)) for p in rec.get("sources") or []]
    subjects += [resolver.uid(str(u)) for u in rec.get("uids") or []]
    if not subjects:
        subjects = [
            resolver.page(p) for p in resolver.proposal_sources(str(rec.get("proposal_id", "")))
        ]
    return subjects


def _fmt_bound_value(bound: str, value: object) -> str:
    """Render a measured bound value: ``46 calls`` / ``912s`` / the bare value."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return str(value)
    if bound == "llm_calls":
        return f"{value:g} call(s)"
    if bound == "wall_clock":
        return f"{value:.0f}s"
    return f"{value:g}"


def _quarantine_attempt_history(rec: dict) -> str:
    """One-sentence retry history for a quarantine record (athenaeum#2075 AC4).

    Empty for a legacy record with no ``attempts``. Otherwise e.g. ``3
    attempts over 7 days, last 46 calls vs 24 allowed (llm_calls)``.
    """
    attempts = [a for a in (rec.get("attempts") or []) if isinstance(a, dict)]
    if not attempts:
        return ""
    last = attempts[-1]
    bound = str(last.get("bound") or rec.get("bound") or "")
    span = ""
    try:
        from datetime import datetime

        fmt = "%Y-%m-%dT%H:%M:%SZ"
        first_at = datetime.strptime(str(attempts[0].get("at")), fmt)
        last_at = datetime.strptime(str(last.get("at")), fmt)
        days = round((last_at - first_at).total_seconds() / 86400)
        span = f" over {days} day(s)" if days >= 1 else " on one day"
    except (TypeError, ValueError):
        pass
    final = ""
    if last.get("used") is not None and last.get("limit") is not None:
        final = (
            f", last {_fmt_bound_value(bound, last['used'])} vs "
            f"{_fmt_bound_value(bound, last['limit'])} allowed ({bound})"
        )
    n = len(attempts)
    steps = "; ".join(
        f"#{a.get('attempt', i + 1)} {a.get('bound', '?')} "
        f"{_fmt_bound_value(str(a.get('bound', '')), a.get('used'))}/"
        f"{_fmt_bound_value(str(a.get('bound', '')), a.get('limit'))}"
        for i, a in enumerate(attempts)
        if a.get("used") is not None
    )
    hist = f" Attempt history: {steps}." if steps else ""
    return f"{n} attempt(s){span}{final}.{hist}"


def quarantine_to_decision(rec: dict) -> dict:
    """Convert a quarantine ledger record to a unified decision dict (issue athenaeum#898).

    A ``type: "quarantine"`` item: a raw intake file was moved out of the
    discovery set after exceeding one of its per-file bounds (byte size, LLM
    call count, or wall-clock — see ``rec["bound"]``) on ``rec["violations"]``
    consecutive runs. ``confidence`` is ``None`` — there is no similarity
    score behind a resource-bound trip, it is a hard measured fact, mirroring
    :func:`retraction_to_decision` / :func:`audit_to_decision`. Reviewing
    this item (:func:`athenaeum.quarantine.release_quarantine`) is the ONLY
    way to return the file to the discovery set (AC 6) — there is no
    automatic un-quarantine path.
    """
    ref = rec.get("ref", "")
    bound = rec.get("bound", "")
    detail = rec.get("detail", "")
    violations = rec.get("violations", 0)
    detail_tail = f" ({_one_line(detail)})" if detail else ""
    history = _quarantine_attempt_history(rec)
    if history:
        # Issue athenaeum#2075 AC4: state the retry history and the bound it
        # finally failed, not a bare consecutive-run count.
        summary = (
            f'Raw intake file "{ref}" was quarantined after exhausting its retry '
            f"schedule: {history} Release it to return it to the discovery set "
            "(with a fresh schedule), or leave it quarantined."
        )
    else:
        summary = (
            f'Raw intake file "{ref}" was quarantined after exceeding its {bound} '
            f"bound on {violations} consecutive run(s){detail_tail} — release it "
            "to return it to the discovery set, or leave it quarantined."
        )
    return {
        "type": "quarantine",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "ref": ref,
            "source": rec.get("source"),
            "bound": bound,
            "detail": detail,
            "violations": violations,
            "quarantine_path": rec.get("quarantine_path"),
            "original_path": rec.get("original_path"),
            "attempts": rec.get("attempts") or [],
        },
    }


def proposed_rule_to_decision(rec: dict) -> dict:
    """Convert a rule-proposal ledger record to a unified decision dict (issue athenaeum#905).

    A ``type: "proposed-rule"`` item: the librarian drafted a candidate
    shape rule from ``rec["count"]`` records of one ``(source,
    key_fingerprint)`` shape that the deterministic shape-rules pass
    deferred to the reasoning tiers (``tier is None`` in
    ``_shape_rule_dispositions.jsonl`` -- see
    :mod:`athenaeum.rule_proposals` for why this, not a literal tier 2/3,
    is AC1's faithful reading). ``confidence`` is ``None`` -- there is no
    similarity score behind a drafted rule, mirroring
    :func:`quarantine_to_decision` / :func:`audit_to_decision`. Resolving
    this item is :func:`athenaeum.rule_proposals.approve_rule_proposal`
    (writes the rule into the rules directory in OBSERVE mode) or
    :func:`athenaeum.rule_proposals.reject_rule_proposal` (permanently
    suppresses this shape).
    """
    source = rec.get("source", "")
    key_fingerprint = rec.get("key_fingerprint", "")
    count = rec.get("count", 0)
    window_days = rec.get("window_days")
    impact = rec.get("projected_impact", "")
    summary = (
        f'The librarian drafted a candidate shape rule from {count} record(s) '
        f'from "{source}" (shape {key_fingerprint}) deferred to the reasoning '
        f'tiers over the last {window_days} day(s) -- approve to write it into '
        f'the rules directory in OBSERVE mode, or reject to suppress this '
        f'shape. Projected impact: {impact}'
    )
    return {
        "type": "proposed-rule",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "source": source,
            "key_fingerprint": key_fingerprint,
            "count": count,
            "window_days": window_days,
            "threshold": rec.get("threshold"),
            "rule_name": rec.get("rule_name"),
            "rule_yaml": rec.get("rule_yaml", ""),
            "projected_impact": impact,
            "rationale": rec.get("rationale", ""),
            "exemplar_refs": rec.get("exemplar_refs", []),
            "tier3_linked": rec.get("tier3_linked", False),
            "tier3_note": rec.get("tier3_note", ""),
        },
    }


def dimension_proposal_to_decision(rec: dict) -> dict:
    """Convert a dimension-proposal ledger record to a unified decision dict
    (issue athenaeum#2015, athenaeum#719 Plan step 3).

    A ``type: "dimension-proposal"`` item: the self-tuning loop's
    drafter (:mod:`athenaeum.dimension_proposals`) found a recurring
    missing-dimension shape and mechanically drafted a candidate axis for
    it. ``confidence`` is ``None`` -- there is no model score behind a
    deterministically-derived draft, mirroring
    :func:`proposed_rule_to_decision`. This item is deliberately visible
    but NOT YET answerable -- see
    :data:`athenaeum.decision_framing.ANSWERABLE_AS`'s own comment for why
    -- ratifying it is the next child's applier, not this one's.
    """
    name = rec.get("name", "")
    count = rec.get("count", 0)
    window_days = rec.get("window_days")
    ask_count = rec.get("ask_count", 0)
    summary = (
        f'The self-tuning loop drafted a candidate dimension "{name}" from '
        f"{count} recurring underdetermined pair(s) over the last "
        f"{window_days} day(s) -- approve to register it, rename to adopt "
        f"it under a different name, or reject to discard the proposal. "
        f"Backfilling it would cost {ask_count} human ask(s)."
    )
    return {
        "type": "dimension-proposal",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "name": name,
            "dimension_kind": rec.get("dimension_kind"),
            "null_semantics": rec.get("null_semantics"),
            "separates": rec.get("separates"),
            "applies_to": rec.get("applies_to", {}),
            "applies_to_narrowed": rec.get("applies_to_narrowed", False),
            "example_pairs": rec.get("example_pairs", []),
            "backfill_plan": rec.get("backfill_plan", {}),
            "ask_count": ask_count,
            "count": count,
            "window_days": window_days,
            "threshold": rec.get("threshold"),
        },
    }


def auto_apply_threshold_proposal_to_decision(rec: dict) -> dict:
    """Convert an auto-apply-threshold-proposal ledger record to a unified
    decision dict (issue athenaeum#2018, athenaeum#719 Plan step 6).

    A ``type: "auto-apply-threshold"`` item drafted by
    :mod:`athenaeum.auto_apply_proposals`. A resolver-action record (it carries
    ``evidence_days``) is rendered with the action, the reviewed and overturned
    counts and the period. ``confidence`` is ``None`` -- deterministically
    derived. Approving only changes a config-resolved floor; it never bypasses
    a decision already in flight.

    Attribution records (issue athenaeum#2219) carry ``direction`` (``"widen"``
    or ``"narrow"``), ``question_class``, ``overturn_rate`` and
    ``target_error_rate``, and are read defensively.
    """
    action = rec.get("action", "")
    current = rec.get("current_threshold")
    proposed = rec.get("proposed_threshold")
    direction = rec.get("direction", "widen")
    verb = "narrowing (raising)" if direction == "narrow" else "widening (lowering)"
    rate = rec.get("disagreement_rate", rec.get("overturn_rate"))
    rate_str = f"{rate:.0%}" if isinstance(rate, (int, float)) else "n/a"
    reviewed = rec.get("reviewed", 0)
    overturned = rec.get("overturned", 0)
    question_class = rec.get("question_class")
    class_tail = f" [{question_class}]" if question_class else ""
    evidence_days = rec.get("evidence_days")
    if evidence_days:
        warning = (
            " This action removes, replaces or deprecates a claim."
            if action in CLAIM_REMOVING_ACTIONS
            else ""
        )
        summary = (
            f'Of "{action}" verdicts from the last {evidence_days} days (since '
            f'{str(rec.get("evidence_since", ""))[:10]}), a reviewer checked '
            f"{reviewed} and overturned {overturned} ({rate_str}). The proposal "
            f'lowers the confidence needed to apply "{action}" without asking, '
            f"from {current} to {proposed}.{warning} Approve to apply it, or "
            f"reject to keep the current value."
        )
    else:
        summary = (
            f"The self-tuning loop found {overturned} of {reviewed} reviewed "
            f'"{rec.get("tier", "T1")}"{class_tail} audits overturned ({rate_str} '
            f'disagreement) and proposes {verb} the "{action}" auto-apply '
            f"floor from {current} to {proposed} -- approve to apply it, or "
            f"reject to keep the current floor."
        )
    return {
        "type": "auto-apply-threshold",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "action": action,
            "tier": rec.get("tier"),
            "direction": direction,
            "current_threshold": current,
            "proposed_threshold": proposed,
            "step": rec.get("step"),
            "disagreement_rate": rec.get("disagreement_rate"),
            "overturn_rate": rec.get("overturn_rate"),
            "trigger": rec.get("trigger"),
            "max_overturn_rate": rec.get("max_overturn_rate"),
            "evidence_days": evidence_days,
            "evidence_since": rec.get("evidence_since"),
            "target_error_rate": rec.get("target_error_rate"),
            "question_class": question_class,
            "sampled": rec.get("sampled", 0),
            "reviewed": reviewed,
            "overturned": overturned,
        },
    }


def tier_movement_proposal_to_decision(rec: dict) -> dict:
    """Convert a tier-movement-proposal ledger record to a unified decision
    dict (issue athenaeum#2019, athenaeum#719 Plan step 6).

    A ``type: "tier-movement-proposal"`` item: the self-tuning loop's
    drafter (:mod:`athenaeum.tier_movement_proposals`) found a claim whose
    push/reference usage crossed a configured low-value threshold.
    ``confidence`` is ``None`` -- deterministically derived, no model
    score, mirroring :func:`proposed_rule_to_decision` /
    :func:`dimension_proposal_to_decision`. There is no automatic tier to
    move the claim into (athenaeum#1514 retired that vocabulary) -- see
    :mod:`athenaeum.tier_movement_proposals`'s module docstring -- so this
    is advisory-review only.
    """
    claim_id = rec.get("claim_id", "")
    pushed_count = rec.get("pushed_count", 0)
    referenced_count = rec.get("referenced_count", 0)
    window_days = rec.get("window_days")
    summary = (
        f'Claim "{claim_id}" was pushed {pushed_count} time(s) but '
        f"referenced {referenced_count} time(s) in the last {window_days} "
        f"day(s) -- approve to flag it for human review, or reject to "
        f"dismiss the finding."
    )
    return {
        "type": "tier-movement-proposal",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "claim_id": claim_id,
            "pushed_count": pushed_count,
            "referenced_count": referenced_count,
            "window_days": window_days,
            "pushed_min": rec.get("pushed_min"),
            "referenced_max": rec.get("referenced_max"),
            "proposed_action": rec.get("proposed_action"),
            "rationale": rec.get("rationale"),
        },
    }


def policy_pack_edit_proposal_to_decision(rec: dict) -> dict:
    """Convert a policy-pack-edit-proposal ledger record to a unified
    decision dict (issue athenaeum#2019, athenaeum#719 Plan step 6).

    A ``type: "policy-pack-edit"`` item: a proposed diff to a named
    retention-policy pack (:mod:`athenaeum.policy_pack_edit_proposals`).
    ``confidence`` is ``None`` -- no detector-reported score, same
    convention as every other proposal builder in this module. This item
    is framed :data:`~athenaeum.decision_framing.REVERSIBILITY_IRREVERSIBLE`
    and is deliberately absent from
    :data:`athenaeum.decision_framing.ANSWERABLE_AS` -- the only path to an
    effective change is a future ratification applier's explicit human
    ``"approve"``, never an auto-apply threshold crossing (see
    :mod:`athenaeum.policy_pack_edit_proposals`'s module docstring).
    """
    pack_name = rec.get("pack_name", "")
    summary = (
        f'A proposed edit to policy pack "{pack_name}" is pending -- '
        f"approve to apply it, or reject to discard the proposal."
    )
    return {
        "type": "policy-pack-edit",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "pack_name": pack_name,
            "proposed_diff": rec.get("proposed_diff", {}),
            "rationale": rec.get("rationale"),
        },
    }


def relevance_policy_edit_to_decision(rec: dict) -> dict:
    """Convert a relevance-policy-edit proposal record to a unified decision
    dict (issue athenaeum#2649).

    A ``type: "relevance-policy-edit"`` item: a remote (``--transport http``)
    client asked to add one ``always`` / ``never`` capture rule to the
    relevance policy (:mod:`athenaeum.relevance_policy_edit`; a ``route``
    rule, athenaeum#2796, names a ``store``). Approving it
    appends the rule to ``wiki/_schema/relevance-policy.md`` with an audit
    record; rejecting it leaves the policy unchanged. ``confidence`` is
    ``None`` -- a client request, not a detector score.
    """
    rule = dict(rec.get("rule") or {})
    scope = ", ".join(
        f"{k}={rule[k]}" for k in ("type", "tag", "subject") if rule.get(k)
    )
    verdict = rule.get("verdict", "")
    effect = "always capture" if verdict == "always" else "never capture"
    if verdict == "route":
        effect = f"route to store {rule.get('store')}"
    summary = (
        f"A remote client asks to set the capture policy to {verdict} "
        f"({effect} facts matching {scope or 'nothing'}) -- approve to add the "
        f"rule to the relevance policy, or reject to leave the policy unchanged."
    )
    return {
        "type": "relevance-policy-edit",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "rule": rule,
            "rationale": rec.get("rationale"),
            "transport": rec.get("transport"),
        },
    }


def schema_amendment_proposal_to_decision(rec: dict) -> dict:
    """Convert a schema-amendment-proposal ledger record to a unified
    decision dict (issue athenaeum#2197).

    A ``type: "schema-amendment-proposal"`` item: a declared single-valued
    field group (:mod:`athenaeum.structured_upsert`'s
    ``REASON_FIELD_GROUP_MISFIT``) that keeps receiving a second, different
    value from what must be a different source record. ``confidence`` is
    ``None`` -- deterministically derived from the misfit count, no model
    score, same convention as every other proposal builder in this module.
    Same visible-but-not-yet-answerable posture as ``dimension-proposal``
    pre-ratification (see :mod:`athenaeum.schema_amendment_proposals`'s
    module docstring): adopting the amendment is each its own follow-up
    issue, never something this item or any applier enacts.
    """
    page_type = rec.get("page_type", "")
    field_group = rec.get("field_group", "")
    count = rec.get("affected_page_count", 0)
    amendment = rec.get("proposed_amendment", "")
    summary = (
        f"{count} page(s) of type {page_type!r} received a second, different "
        f"value for the {field_group!r} field group, which only holds one "
        f"value per page -- approve to treat the amendment below as adopted "
        f"deployment policy, or reject to dismiss the finding. Proposed "
        f"amendment: {amendment}"
    )
    return {
        "type": "schema-amendment-proposal",
        "id": rec.get("id"),
        "created_at": rec.get("created_at"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "page_type": page_type,
            "field_group": field_group,
            "affected_page_count": count,
            "affected_uids": rec.get("affected_uids", []),
            "proposed_amendment": amendment,
        },
    }


def page_recompile_plan_to_decision(rec: dict, *, resolver: SubjectResolver | None = None) -> dict:
    """Convert a queued page-recompile plan record to a unified decision
    dict (issue athenaeum#2547 AC7).

    A ``type: "page-recompile"`` item: the nightly page-recompile phase
    (:mod:`athenaeum.page_recompile_nightly`) drafted a plan for cutting one
    oversized page into a parent plus sub-pages, and it needs an operator's
    ``approve`` / ``approve-structure-only`` / ``reject``. ``confidence`` is
    ``None`` -- the planner's per-GROUP confidences are in the outline, and
    there is no single plan-level score to promote to this field, the same
    convention every other proposal builder in this module follows.

    **The payload is the plan OUTLINE and never a page body.** It is carried
    verbatim from the ledger record that
    :func:`athenaeum.page_recompile_queue.queue_plan_for_approval` wrote,
    which is itself the output of
    :func:`athenaeum.page_recompile_queue.build_plan_outline` -- the one
    place that projection happens. Nothing is re-derived here, so there is
    no second, drift-prone idea of what an item may carry.
    """
    outline = rec.get("outline")
    outline = dict(outline) if isinstance(outline, dict) else {}
    uid = str(rec.get("uid") or outline.get("uid") or "")
    page_name = str(outline.get("page_name") or uid or "(unknown page)")
    subjects: list[dict] = []
    if uid:
        subject = (resolver or SubjectResolver(None)).uid(uid)
        if subject["resolved"]:
            subjects.append(subject)
            if page_name == uid:  # the outline had no name; use the page's own title
                page_name = subject["title"]
            page_name = f"{page_name} ({subject['path']})"
    group_count = outline.get("group_count")
    page_chars = outline.get("page_chars")
    scope = str(rec.get("scope") or outline.get("scope") or "")
    summary = (
        f"Page {page_name} is {page_chars} characters and the recompile "
        f"planner proposes cutting it into a parent plus {group_count} "
        f"sub-page group(s) (scope: {scope or 'unknown'}) -- approve to "
        f"carry the plan out, approve-structure-only to authorise just the "
        f"in-page restructure, or reject to leave the page alone until it "
        f"changes."
    )
    rulings = outline.get("never_merge_rulings")
    if isinstance(rulings, list) and rulings:
        names = ", ".join(
            str(r.get("target_name") or r.get("target_uid"))
            for r in rulings
            if isinstance(r, dict)
        )
        summary += (
            f" Flag: this plan moves content onto or attaches page(s) this page "
            f"was previously ruled never-merge with (merge_rejected_with): "
            f"{names}. It is still approvable; check the ruling before approving."
        )
    return {
        "type": "page-recompile",
        "id": rec.get("id"),
        "created_at": rec.get("created_at") or rec.get("ts"),
        "summary": summary,
        "confidence": None,
        "payload": {
            "uid": uid,
            "content_hash": rec.get("content_hash"),
            "scope": scope,
            "outline": outline,
            **({"subjects": subjects} if subjects else {}),
        },
    }


def list_pending_decisions(
    store: storage.StorageFacade | None = None,
    *,
    with_proposal: bool = False,
    max_sources_per_merge: int = _DECISIONS_MAX_SOURCES_DEFAULT,
    max_item_context_tokens: int = _DECISIONS_MAX_ITEM_CONTEXT_TOKENS_DEFAULT,
    offset: int = 0,
    limit: int | None = None,
    include_sensitive: bool = False,
    vault_read_allowed: Callable[[str], bool] | None = None,
    location: str | None = None,
    stats: dict[str, int] | None = None,
    include_held: bool = False,
) -> list[dict]:
    """Unified list of pending questions + merges, oldest first.

    *include_held* (athenaeum#4195) adds the answered items whose answer could
    not be applied, each with ``state: held`` and ``hold_reason``. Off by
    default: such an item cannot be answered again, so a caller that offers or
    counts pending work leaves it out.

    *stats*, when given, receives ``hidden_total`` (athenaeum#4154).

    Issue athenaeum#3180: a field-correction block whose field is kept in a vault
    carries a reference, not the value. With *include_sensitive* the item shows
    the value, read through the entity read; otherwise it shows a redaction
    marker naming the field.

    Issue athenaeum#3220: *vault_read_allowed* is a served request's per-vault
    read check (the one ``recall`` and ``read_entity`` apply). It is asked only
    after *include_sensitive* passes, and a vault it
    refuses shows the same redaction marker; the item is still listed. ``None``
    (a stdio server, the command line) leaves the flag alone to decide.

    ``wiki_root`` is the directory holding ``_pending_questions.md`` and
    ``_pending_merges.md`` (i.e. ``<knowledge>/wiki``). Items are sorted by
    ``created_at`` ascending so the oldest decision — the one most at risk of
    rotting unseen — leads the list.

    ``max_sources_per_merge`` (issue athenaeum#431) caps how many sources are rendered
    per merge item — see :func:`merge_to_decision` and
    :func:`athenaeum.decision_settings.resolve_decisions_max_sources_per_merge` for the
    config-resolved default (env > yaml > 20). Callers that already loaded
    config (the CLI, the MCP tool) should resolve it there and pass it
    through; this default keeps direct callers working unchanged.

    Issue athenaeum#1992: for the three types with a real persisted
    disposition (``merge``, ``question``/``confirmation``, ``audit``), this
    function is no longer a from-scratch re-derivation — it SYNCS the
    unified-schema store (:func:`migrate_legacy_queues`, using this call's
    own ``with_proposal``/``max_sources_per_merge``) and then reads the
    ``item`` shape straight back from that store (:func:`load_migrated_queue`)
    rather than re-building it inline from ``parse_pending_merges`` /
    ``parse_pending_questions`` / the calibration ledger a second time. The
    sync is unconditional on every call — this is a real, idempotent,
    read-only-w.r.t.-the-legacy-stores rebuild (same cost as the old inline
    re-derivation plus one small JSONL write), not a cached snapshot that
    could go stale between an answer landing and the next list call.
    ``retraction`` / ``quarantine`` / ``proposed-rule`` stay pure
    ledger-derived read-time projections, unchanged — AC3's named scope is
    exactly the three migrated types.

    Issue athenaeum#1431: ``offset``/``limit`` page over the FINAL, unified,
    oldest-first list — the slice is applied AFTER the ``decisions.sort(...)``
    call below, not threaded into any of the per-kind sub-lists (in
    particular, this function's own internal question filtering above is
    never limited). Paging any one sub-list independently would break the
    queue-wide oldest-first ordering contract: questions, merges, retractions,
    audits, quarantine items, and proposed rules would each restart their own
    page boundary instead of interleaving by age. Because the slice happens
    strictly after the sort, the oldest-first contract holds ACROSS pages —
    page N's last item is always older than page N+1's first. ``offset``
    defaults to ``0`` and is clamped to ``0`` if negative. ``limit`` defaults
    to ``None`` (unbounded, preserving existing behavior for every direct
    caller — notably the ``athenaeum decisions`` CLI); ``0`` or a negative
    ``limit`` is likewise treated as unbounded rather than yielding an empty
    page. For a bounded call that also reports a total count, next-offset,
    and the effective limit, see :func:`list_pending_decisions_page`.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    page = _list_pending_decisions_unresolved(
        store,
        stats=stats,
        location=location,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        max_item_context_tokens=max_item_context_tokens,
        offset=offset,
        limit=limit,
        include_held=include_held,
    )
    _resolve_value_refs(
        page,
        store,
        location=location,
        include_sensitive=include_sensitive,
        vault_read_allowed=vault_read_allowed,
    )
    if include_sensitive:
        _show_withheld_values(
            page, store, location=location, vault_read_allowed=vault_read_allowed
        )
    return page


def _list_pending_decisions_unresolved(
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
    with_proposal: bool,
    max_sources_per_merge: int,
    max_item_context_tokens: int,
    offset: int,
    limit: int | None,
    stats: dict[str, int] | None = None,
    include_held: bool = False,
    view: QueueView | None = None,
    shown_as: Callable[[Any], Any] | None = None,
    shows_rule: Callable[[str], bool] | None = None,
    left_out: Callable[[dict], bool] | None = None,
) -> list[dict]:
    """:func:`list_pending_decisions` before its field-correction references are resolved."""
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    decisions = collect_unframed_decisions(
        store,
        location=location,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        stats=stats,
        include_held=include_held,
        view=view,
        shown_as=shown_as,
        shows_rule=shows_rule,
        left_out=left_out,
    )
    narrowed = view is not None and not view.reads_everything
    # Issue athenaeum#717: framing is applied to the WHOLE union, at the one
    # point every item passes through, so no item can enter the queue unframed
    # or carrying an over-cap context bundle. Because this is downstream of
    # every per-type builder, it is also the correct seam for the cap to be
    # checked AFTER any future batching rather than before it.
    #
    # Issue athenaeum#2528 (design athenaeum#2489 section 2.1): the
    # presentation each item carries is STORED. A stored entry is used only
    # for its exact (id, state_digest); an unframed or changed item gets the
    # deterministic template framing in-process and that is persisted here,
    # on the read, fail-soft (same posture as the queue store sync above).
    # A stored one may carry a recommendation drawn from any page, so a caller who may not
    # read them all is given the plain framing.
    stored = {} if narrowed else load_presentations(store, location=location)
    known_as_shown = (
        presentations_shown(
            store,
            stored,
            shown_as,
            location=location,
            with_proposal=with_proposal,
            max_sources_per_merge=max_sources_per_merge,
        )
        if shown_as is not None
        and any(isinstance(e["presentation"].get("recommendation"), dict) for e in stored.values())
        else {}
    )
    fresh: dict[str, dict] = {}
    framed_items: list[dict] = []
    for d in decisions:
        digest = state_digest_for(d)
        if shown_as is None:
            known = stored_framing(stored, d)
        else:
            known = shown_presentation(known_as_shown.get(str(d.get("id"))), d, shown_as)
        presented = known
        if presented is None and (narrowed or shown_as is not None):
            # athenaeum#4510: nothing is stored for this caller, so the time it was
            # framed is not now: the same item reads the same on every call.
            presented = template_presentation(d, framed_at=str(d.get("created_at") or ""))
        framed = frame_decision(
            d, max_context_tokens=max_item_context_tokens, stored_presentation=presented
        )
        if known is None and isinstance(d.get("id"), str) and not _always_framed_here(d):
            fresh[d["id"]] = {"state_digest": digest, "presentation": framed["presentation"]}
        framed_items.append(framed)
    decisions = framed_items
    # Not for a part of the queue, which would prune the rest, nor for a remote view of it.
    if not narrowed and shown_as is None:
        try:
            save_presentations(
                store,
                stored,
                fresh,
                prune=True,
                live_ids={d["id"] for d in decisions if isinstance(d.get("id"), str)},
                location=location,
            )
        except storage.AccessDenied:
            log.debug("decisions: the caller may not store the framing; listed without it")
    # athenaeum#4195: what can be answered comes first, so held items never
    # push new work off the first page.
    decisions.sort(key=lambda d: (d.get("state") == STATE_HELD, d["created_at"] or ""))
    # athenaeum#4155: recommendation quotes are read from the live pages here,
    # after the save and the fingerprint, so neither holds page text.
    page = paginate(decisions, offset=offset, limit=limit)["items"]
    page_map = PageMap(store, location=location)  # athenaeum#4353: listed once
    return [with_quotes(store, d, location=location, pages=page_map) for d in page]


def _replace_in_strings(node: object, views: dict[str, str], prefix: str = "vault:") -> object:
    if isinstance(node, str):
        for ref, shown in views.items():
            node = node.replace(f"{prefix}{ref}", shown)
        return node
    if isinstance(node, list):
        return [_replace_in_strings(x, views, prefix) for x in node]
    if isinstance(node, dict):
        return {k: _replace_in_strings(v, views, prefix) for k, v in node.items()}
    return node


def _as_shown(
    views: dict[str, str], shown_as: Callable[[Any], Any] | None
) -> dict[str, str]:
    """The texts of *views* as the caller is shown a text of the queue."""
    return views if shown_as is None else {ref: shown_as(text) for ref, text in views.items()}


def _is_question(item: dict) -> bool:
    return item.get("type") in ("question", "coordinate", "confirmation") and isinstance(
        item.get("payload"), dict
    )


def _text_left_out(path: Path) -> dict[str, dict[str, str]]:
    """By question id, the text of the questions in *path* that a listing does not carry."""
    out: dict[str, dict[str, str]] = {}
    for pq in parse_pending_questions(path):
        texts = {"observation": pq.observation, "conflicting_claims": pq.conflicting_claims}
        out[pq.id] = {name: text for name, text in texts.items() if text}
    return out


def _resolve_value_refs(
    items: list[dict],
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    include_sensitive: bool,
    vault_read_allowed: Callable[[str], bool] | None = None,
    shown_as: Callable[[Any], Any] | None = None,
) -> None:
    """Replace a field-correction reference in each item, in place (athenaeum#3180), and
    each pointer to a withheld value the caller may read (:mod:`athenaeum.queue_privacy`).

    Done on the page being returned, after the store and the framing, so the
    stored queue and presentations only ever hold the reference. The per-vault
    check (athenaeum#3220) is therefore asked only about values on that page.

    With *shown_as*, for a remote caller, it is applied first and no pointer is replaced.
    """
    from athenaeum.corrections import description_value_views
    from athenaeum.queue_privacy import address_owner, resolve_pointers
    from athenaeum.shown_text import ID_WITHHELD
    from athenaeum.storage import load_config
    from athenaeum.stricter_note import card_views, note_names, question_card

    wiki_root = store.directory("wiki", location=location)
    # The values are read through *store*: the store is the knowledge root, for its
    # default wiki and for a surface's wiki alike (athenaeum#3919).
    config = None
    if shown_as is not None:
        items[:] = shown_as(items)  # quotes of pages were added since
    shown = include_sensitive and shown_as is None
    # The listing leaves out the note and the claims of a question. Who asks for the
    # values gets them; for another local caller what is withheld in them is counted.
    left_out = (
        _text_left_out(wiki_root / "_pending_questions.md")
        if shown_as is None and any(_is_question(item) for item in items)
        else {}
    )
    for position, item in enumerate(items):
        texts = left_out.get(str(item.get("id")), {}) if _is_question(item) else {}
        if shown and texts:
            item = {**item, "payload": {**item["payload"], **texts}}
        items[position] = resolve_pointers(
            item,
            store,
            include_sensitive=shown,
            not_shown="" if shown else "\n".join(texts.values()),
            vault_read_allowed=vault_read_allowed,
        )
        if shown_as is None and _is_question(item):
            question = str(item["payload"].get("question") or "")
            note = left_out.get(str(item.get("id")), {}).get("observation", "")
            whose = address_owner(question, store, location=location, note=note)
            if whose:
                items[position]["address_belongs_to"] = whose
    stored = (
        {
            shown_as({"id": pq.id})["id"]: pq.description
            for pq in parse_pending_questions(wiki_root / "_pending_questions.md")
            if "vault:" in pq.description
        }
        if shown_as is not None
        else {}
    )
    for position, item in enumerate(items):
        payload = item.get("payload")
        description = payload.get("description") if isinstance(payload, dict) else None
        source = payload.get("source") if isinstance(payload, dict) else None
        # athenaeum#4490: by the source, since a listing without pointers has none left.
        if include_sensitive and isinstance(source, str) and source.startswith(QUESTION_PREFIX):
            config = config or storage.root_config(store)
            card = question_card(source, store, config, vault_read_allowed=vault_read_allowed)
            if card:
                replaced = _replace_in_strings(item, _as_shown(card, shown_as), "")
                assert isinstance(replaced, dict)
                item = items[position] = replaced
                payload = item.get("payload")
                description = payload.get("description") if isinstance(payload, dict) else None
        # A caller of this machine is told which note a question is from.
        if shown_as is None and isinstance(source, str) and source.startswith(QUESTION_PREFIX):
            config = config or storage.root_config(store)
            names = note_names(source, store, config)
            if names:
                replaced = _replace_in_strings(item, names, "")
                assert isinstance(replaced, dict)
                item = items[position] = replaced
                payload = item.get("payload")
        if include_sensitive and isinstance(description, str):
            # athenaeum#4490: the card of a stricter note has the question's details.
            config = config or load_config(wiki_root.parent)
            cards = card_views(
                description, store, config, vault_read_allowed=vault_read_allowed
            )
            if cards:
                replaced = _replace_in_strings(item, _as_shown(cards, shown_as), "")
                assert isinstance(replaced, dict)
                item = items[position] = replaced
        if not isinstance(description, str) or "vault:" not in description:
            continue
        if config is None:
            config = load_config(wiki_root.parent)
        if shown_as is not None:  # the reference is no word of a text a remote caller gets
            description = stored.get(str(item.get("id")), "")
        views = description_value_views(
            description,
            store,
            config,
            include_sensitive=include_sensitive,
            vault_read_allowed=vault_read_allowed,
        )
        if views and shown_as is not None:
            views = {ID_WITHHELD: text for text in views.values()}
        if views:
            replaced = _replace_in_strings(item, views)
            assert isinstance(replaced, dict)
            items[position] = replaced


def _show_withheld_values(
    items: list[dict],
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    vault_read_allowed: Callable[[str], bool] | None,
) -> None:
    """Add to each question about withheld values the values, as ``withheld_values``, and what
    a model took them for, by value, as ``model_views``.

    On the page being returned only, as :func:`_resolve_value_refs`: the queue never holds
    one (athenaeum#4000).
    """
    from athenaeum.privacy_questions import values_asked_about

    asked = [
        item
        for item in items
        if isinstance(payload := item.get("payload"), dict)
        and payload.get("conflict_type") in PRIVACY_CONFLICT_TYPES
    ]
    if not asked:
        return
    config = storage.load_config(store.directory())
    pending = store.directory("wiki", location=location) / "_pending_questions.md"
    marks = {q.id: q.fingerprint for q in parse_pending_questions(pending)}
    for item in asked:
        mark = marks.get(str(item["id"]))
        values = values_asked_about(store, config, mark, vault_read_allowed) if mark else {}
        item["withheld_values"] = list(values)
        views = {
            value: f'The page\'s words, chosen by a model and checked by nobody: "{seems}"'
            for value, seems in values.items()
            if seems
        }
        if views:
            item["model_views"] = views


def _shows_question_of(payload: Any, shows_rule: Callable[[str], bool]) -> bool:
    if not isinstance(payload, dict):
        return True
    kind, source = payload.get("conflict_type"), str(payload.get("source") or "")
    return kind not in PRIVACY_CONFLICT_TYPES or shows_rule(privacy_rule_of(source))


def collect_unframed_decisions(
    store: storage.StorageFacade | None = None,
    *,
    with_proposal: bool = False,
    max_sources_per_merge: int = _DECISIONS_MAX_SOURCES_DEFAULT,
    location: str | None = None,
    stats: dict[str, Any] | None = None,
    include_held: bool = False,
    hide_gone: bool = True,
    view: QueueView | None = None,
    shown_as: Callable[[Any], Any] | None = None,
    shows_rule: Callable[[str], bool] | None = None,
    left_out: Callable[[dict], bool] | None = None,
    each_rule: bool = False,
    read_only: bool = False,
) -> list[dict]:
    """Every pending decision item BEFORE framing, unsorted.

    *shown_as* is applied to every item for a remote caller, before a text is cut and before
    anything is counted or hashed (:func:`athenaeum.queue_privacy.remote_view`). Nothing is
    written then, nor with *read_only*: the stored queue is everybody's. *each_rule* lists
    every proposal for one capture rule, not the first alone, and every question of several
    that ask the same (:func:`athenaeum.answers.asked_together`).

    *left_out* says which stored items the caller is not told of
    (:func:`athenaeum.queue_access.NotToldRemotely`). They are in no count and no order.
    *shows_rule* leaves out each question about a value a privacy rule withheld that it
    answers false for: that there is a question, or how many values it is about, tells
    whether two values are equal (athenaeum#4000).

    The assembly half of :func:`list_pending_decisions`, split out (issue
    athenaeum#2529) so the digest can count and rank the queue without
    calling :func:`athenaeum.decision_framing.frame_decision`. See
    :func:`list_pending_decisions` for the per-type sources and the
    per-type rules; this performs the same legacy-queue store sync.

    *hide_gone* (athenaeum#4393) leaves out a merge with fewer than two source
    pages left, as the nightly run judges it
    (:class:`~athenaeum.gone_merges.GoneMerges`). The answer path passes
    ``False``: an answer already on its way must still find its item.

    *view* is the caller of the server this listing answers. An item it does not show
    is left out here, before anything is counted, and other stores' items are listed
    for the owner only. For a caller it holds something back from, nothing is written:
    the stored queue is everybody's. ``None``: the whole queue, for the command line
    and the engine's own runs.
    """
    if shown_as is not None and _shown_as.get() is None:
        token = _shown_as.set(shown_as)
        try:
            built = collect_unframed_decisions(
                store,
                with_proposal=with_proposal,
                max_sources_per_merge=max_sources_per_merge,
                location=location,
                stats=stats,
                include_held=include_held,
                hide_gone=hide_gone,
                view=view,
                shown_as=shown_as,
                left_out=left_out,
                each_rule=each_rule,
            )
        finally:
            _shown_as.reset(token)
        if shows_rule is not None:
            built = [d for d in built if _shows_question_of(d.get("payload"), shows_rule)]
        shown: list[dict] = shown_as(built)
        # In the order of what is shown, not of the stored ids they were built in.
        return sorted(shown, key=lambda d: (str(d.get("id") or ""), str(d.get("summary"))))
    narrowed = view is not None and not view.reads_everything
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    wiki_root = store.directory("wiki", location=location)
    # Whether the queue is the store's own default wiki, not a surface of it.
    default_wiki = location in (None, storage.DEFAULT_ADAPTER_NAME)
    resolver = SubjectResolver(store, location=location)

    # Issue athenaeum#1992: sync the unified store to the CURRENT legacy-file
    # / calibration-ledger state (this call's own with_proposal /
    # max_sources_per_merge shape it), then read every merge / question /
    # confirmation / audit item back FROM that store — it is the actual
    # queue for these three types, not a second, independently-derived
    # presentation of the same underlying data.
    #
    # Fail-soft (this is a READ api): when the store's disk write fails
    # (read-only knowledge store, permission error, full disk —
    # :func:`migrate_legacy_queues` never raises for this, it logs and
    # reports ``persisted=False``), read-back-from-disk is skipped in
    # favor of the records that write JUST ATTEMPTED to persist — the same
    # construction, not a second one, so there is no divergent shape
    # between the normal and degraded paths. Persistence degrades; the
    # read never does.
    report = migrate_legacy_queues(
        store,
        location=location,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        resolver=resolver,
        persist=not narrowed and shown_as is None and not read_only,
        refusal_ok=True,
    )
    migrated = (
        load_migrated_queue(store, location=location) if report.persisted else report.records
    )
    if view is not None and (narrowed or not view.reads_notes):
        migrated = [r for r in migrated if view.shows(r["item"])]
    if left_out is not None:
        migrated = [r for r in migrated if not left_out(r["item"])]

    # athenaeum#4154: an item whose every pair names a page that is no longer
    # live is never listed, whether or not a sweep has archived it yet.
    hidden = hidden_item_ids(storage.dir_view(wiki_root), names=resolver._page_names())
    if hide_gone:
        check = GoneMerges(
            store,
            raw=store.directory("raw", location=location),
            wiki=wiki_root,
            location=location,
        )
        hidden = hidden | {
            r["id"]
            for r in migrated
            if r.get("type") == "merge"
            and r.get("disposition") == "pending"
            and check.look(r["id"], r["sources"])[0] == SHORT
        }
    if stats is not None:
        # athenaeum#4242. A closed answer names its item only by id, so it cannot be placed.
        stats["not_applied"] = [] if narrowed else read_closed_answers(wiki_root)
        stats["hidden_total"] = sum(
            1 for r in migrated if r.get("disposition") == "pending" and r.get("id") in hidden
        )
    decisions: list[dict] = []
    for rec in migrated:
        if rec.get("disposition") not in ("pending", "held") or rec.get("id") in hidden:
            continue
        decisions.append({**rec["item"], "store_id": PERSONAL_STORE_ID})

    # Retraction/quarantine/proposed-rule/dimension-proposal items.
    # Ledger-derived, ephemeral by design, no
    # comparable legacy CLI to deprecate — outside athenaeum#1992's
    # named migration scope ("pending merges, pending questions, audit
    # items"), so they stay pure read-time projections, unchanged.
    decisions += [
        retraction_to_decision(rec, resolver=resolver)
        for rec in read_retraction_reviews(store, location=location)
    ]
    # Issue athenaeum#898: quarantined raw-intake files awaiting an operator's
    # release/leave-quarantined decision (AC 4/5).
    decisions += [
        quarantine_to_decision(rec)
        for rec in list_pending_quarantine(store, location=location)
    ]
    # Issue athenaeum#905: librarian-drafted rule proposals awaiting an
    # operator's approve/reject decision.
    decisions += [
        proposed_rule_to_decision(
            {**rec, "exemplar_refs": [public_ref(store, r) for r in rec.get("exemplar_refs", [])]}
        )
        for rec in list_pending_rule_proposals(store, location=location)
    ]
    # Issue athenaeum#2015 (athenaeum#719 Plan step 3): drafted
    # dimension proposals awaiting ratification -- visible in the
    # queue, framed, but not yet answerable (see
    # decision_framing.ANSWERABLE_AS's comment).
    decisions += [
        dimension_proposal_to_decision(rec)
        for rec in list_pending_dimension_proposals(store, location=location)
    ]
    # Issue athenaeum#2018 (athenaeum#719 Plan step 6): drafted
    # auto-apply-threshold proposals awaiting an operator's
    # approve/reject decision -- unlike dimension-proposal, it IS
    # answerable today (see decision_framing.ANSWERABLE_AS).
    decisions += [
        auto_apply_threshold_proposal_to_decision(rec)
        for rec in list_pending_auto_apply_threshold_proposals(
            store, location=location
        )
    ]
    # Issue athenaeum#2019 (athenaeum#719 Plan step 6): drafted
    # tier-movement and policy-pack-edit proposals, same
    # visible-but-framed posture as dimension-proposal above.
    # athenaeum#4238: listed only once the type has an answer path.
    if answerable_as(TIER_MOVEMENT_ITEM_TYPE) is not None:
        decisions += [
            tier_movement_proposal_to_decision(rec)
            for rec in list_pending_tier_movement_proposals(
                store,
                # A surface's ledger sits at that surface's root, not in the store's own wiki.
                ledger_path=(
                    None
                    if default_wiki
                    else wiki_root / TIER_MOVEMENT_PROPOSALS_LEDGER_FILENAME
                ),
            )
        ]
    decisions += [
        policy_pack_edit_proposal_to_decision(rec)
        for rec in list_pending_policy_pack_edit_proposals(
            store,
            # A surface's ledger sits at that surface's root, not in the store's own wiki.
            ledger_path=(
                None
                if default_wiki
                else wiki_root / POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME
            ),
        )
    ]
    # Issue athenaeum#2649: capture-rule edits filed by a remote client,
    # owner-only and answerable (approve applies the edit, audited).
    decisions += [
        relevance_policy_edit_to_decision(rec)
        for rec in list_pending_relevance_policy_edits(
            store, location=location, each=each_rule
        )
    ]
    # Issue athenaeum#2197: schema-amendment proposals -- a declared
    # single-valued field group that kept receiving a second, different
    # value. Same owner-only, visible-but-not-yet-answerable posture as
    # dimension-proposal/tier-movement-proposal/policy-pack-edit above
    # (no readable source-page path to authorize against for a
    # restricted caller; this module writes no resolution kind at all).
    decisions += [
        schema_amendment_proposal_to_decision(rec)
        for rec in list_pending_schema_amendment_proposals(store, location=location)
    ]
    # Issue athenaeum#2547: page-recompile plans the nightly phase
    # drafted and raised for approval. Same owner-only posture as the
    # proposal types above (the item names a page by uid and carries an
    # outline of it, not a readable compiled-wiki source path a
    # restricted caller could be authorized against), but -- unlike
    # them -- answerable from day one: its applier
    # (`decision_answers._apply_page_recompile_answer`) lands in the
    # same slice.
    decisions += [
        page_recompile_plan_to_decision(rec, resolver=resolver)
        for rec in list_pending_page_recompile_plans(store, location=location)
    ]
    # Issue athenaeum#2934: ONE listing across stores. The personal store's
    # items above each carry ``store_id: "personal"``; here join the
    # per-store queues of every store on which the owner holds ``answer``
    # (a store without it contributes nothing). Owner-only like the
    # proposal types above: a restricted caller sees no store's queue.
    # athenaeum#3919: *store*'s own configuration names the other stores, so they are
    # joined through *store*, for its default wiki and for a surface alike.
    if view is not None and narrowed:
        decisions = [d for d in decisions if view.shows(d)]
    if view is None or view.owner:
        decisions += _store_decisions(store)
    if left_out is not None:
        decisions = [d for d in decisions if not left_out(d)]
    decisions = _list_held_fold_once(decisions)
    decisions = _asked_once(decisions, wiki_root / "_pending_questions.md", each=each_rule)
    if include_held:
        return decisions
    return [d for d in decisions if d.get("state") != STATE_HELD]


def _always_framed_here(item: dict[str, Any]) -> bool:
    """Whether *item* is a question about a withheld value."""
    payload = item.get("payload")
    return isinstance(payload, dict) and payload.get("conflict_type") in PRIVACY_CONFLICT_TYPES


def stored_framing(
    stored: dict[str, dict[str, Any]], item: dict[str, Any]
) -> dict[str, Any] | None:
    """The stored presentation of *item* as it is now, ``None`` when there is none.

    Never one of a question about a withheld value (athenaeum#4000): the store of them is a
    synced file, and whoever can write there could change what "private" and "not private" are
    called, or recommend one. Such a question is always framed here, from the template.
    """
    if _always_framed_here(item):
        return None
    return with_fixed_wording(
        item, stored_presentation(stored, item.get("id"), state_digest_for(item))
    )


def _asked_once(decisions: list[dict], pending_path: Path, *, each: bool) -> list[dict]:
    """*decisions* with one item for the questions that ask the same.

    Its payload names all of them and holds each different note, so its fingerprint is
    another one when a note joins. With *each* the others stay too, with the same payload.
    """
    questions = [d for d in decisions if _is_question(d)]
    if not any(
        is_about_an_address(
            str(d["payload"].get("conflict_type")), str(d["payload"].get("question"))
        )
        for d in questions
    ):
        return decisions
    listed = {d.get("id") for d in questions}
    together = asked_together(
        pq for pq in parse_pending_questions(pending_path) if pq.id in listed
    )
    out = []
    for item in decisions:
        group = together.get(str(item.get("id")), []) if _is_question(item) else []
        if len(group) > 1:
            if group[0].id != item["id"] and not each:
                continue
            notes: dict[str, Any] = {
                "asked_together": [pq.id for pq in group],
                "notes": different_notes(group),
            }
            question = question_for_all(group)
            if question != group[0].question and item["id"] == group[0].id:
                notes["question"] = question
                added = question.removeprefix(group[0].question)
                item = {**item, "summary": f"{item['summary']}{added}"}
            item = {
                **item, "asked_by_notes": len(group), "payload": {**item["payload"], **notes}
            }
        out.append(item)
    return out


def presentations_shown(
    store: storage.StorageFacade,
    stored: dict[str, dict[str, Any]],
    shown_as: Callable[[Any], Any],
    *,
    location: str | None = None,
    with_proposal: bool = False,
    max_sources_per_merge: int = _DECISIONS_MAX_SOURCES_DEFAULT,
) -> dict[str, dict[str, Any]]:
    """By the id a remote caller is shown, the stored presentation of each item.

    *stored* is :func:`load_presentations`. An entry holds for the item as it is stored, so
    the queue is built once more to compare it, and nothing is written.
    """
    if not stored:
        return {}
    items = collect_unframed_decisions(
        store,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        location=location,
        include_held=True,
        read_only=True,
    )
    found: dict[str, dict[str, Any]] = {}
    for item in items:
        known = stored_framing(stored, item)
        shown = None if known is None else shown_as({"id": item["id"]})["id"]
        if known is not None and isinstance(shown, str):
            found[shown] = known
    return found


def _store_decisions(store: storage.StorageFacade) -> list[dict]:
    """Items of every other store the owner may answer for (fail-soft read)."""
    knowledge_dir = store.directory()
    from athenaeum.owner_settings import resolve_owner_asserter
    from athenaeum.storage import load_config

    try:
        config = load_config(knowledge_dir)
        # athenaeum#3486 disposition: the per-store queue listing runs as the owner (the
        # call is already owner-only by ``answer`` rights); a restricted caller never
        # reaches it, and the tool's per-vault gate decides which values leave.
        with internal_listing():
            return collect_store_decisions(store, config, resolve_owner_asserter(config))
    except Exception as exc:  # noqa: BLE001 - the personal listing must still come back
        log.warning("store decisions: skipped (%s)", type(exc).__name__)
        return []


def _list_held_fold_once(decisions: list[dict]) -> list[dict]:
    """*decisions* with a fold held on dropped values listed once.

    Its merge proposal stays open and takes the answer, so the proposal is kept,
    as held and with the reason, and the held question is not listed beside it.
    """
    merges = {
        frozenset(
            page_id_for_path(Path(s.get("path", "") if isinstance(s, dict) else s))
            for s in d["payload"]["sources"]
        ): d
        for d in decisions
        if d["type"] == "merge"
    }
    listed_elsewhere: set[int] = set()
    for item in decisions:
        reason = item.get("hold_reason") or ""
        source = str(item.get("payload", {}).get("source", ""))
        if item.get("state") != STATE_HELD or not reason.startswith(
            DROPS_VALUES_ERROR_CODE
        ):
            continue
        if merge := merges.get(frozenset(source.removeprefix("comparator:").split("+"))):
            merge["state"], merge["hold_reason"] = STATE_HELD, reason
            listed_elsewhere.add(id(item))
    return [d for d in decisions if id(d) not in listed_elsewhere]


def list_pending_decisions_page(
    store: storage.StorageFacade | None = None,
    *,
    with_proposal: bool = False,
    max_sources_per_merge: int = _DECISIONS_MAX_SOURCES_DEFAULT,
    max_item_context_tokens: int = _DECISIONS_MAX_ITEM_CONTEXT_TOKENS_DEFAULT,
    offset: int = 0,
    limit: int | None = None,
    include_sensitive: bool = False,
    vault_read_allowed: Callable[[str], bool] | None = None,
    shown_as: Callable[[Any], Any] | None = None,
    shows_rule: Callable[[str], bool] | None = None,
    location: str | None = None,
    view: QueueView | None = None,
    left_out: Callable[[dict], bool] | None = None,
) -> dict:
    """Bounded, self-describing page of :func:`list_pending_decisions`.

    Issue athenaeum#1431: the MCP boundary needs enough information for a
    caller to fetch the rest of an unbounded list without either transport
    truncating it — a plain JSON array can't carry a total count or a
    next-offset. This wraps :func:`list_pending_decisions` in an envelope::

        {
            "items": [...],       # this page's decisions, oldest first
            "total": <int>,       # the FULL unpaginated count
            "pending": <int>,     # of those, the ones awaiting an answer
            "held": <int>,        # of those, answered but not applied
            "offset": <int>,      # the clamped offset actually applied
            "limit": <int|None>,  # the effective limit actually applied
            "next_offset": <int|None>,  # offset for the next page, or None
            "hidden_total": <int>,  # items not listed because no pair is live
        }

    ``next_offset`` is ``offset + len(items)`` when more items remain past
    this page, otherwise ``None`` (the caller has reached the end).

    The full sorted list is built ONCE, with no limit, so ``total`` is exact
    and the slice below is taken from it — there is no double-fetch or
    separate counting pass. This is safe to do unconditionally: the issue's
    own measurement found that BUILDING the unified list is fast (~0.2s
    against the corpus that motivated this issue); the failure this issue
    fixes is in SERIALIZING an unbounded list over the MCP stdio transport,
    which is exactly what this envelope bounds.

    Field-correction references (athenaeum#3180) are resolved on the returned
    page only, after the slice, so a vault value is read -- and the per-vault
    check of athenaeum#3220 asked and audited -- only for an item the caller
    actually receives.

    *view* is the caller the page is for, *shown_as* what an item is to a remote one, and
    *left_out* what such a one is not told of, and *shows_rule* which questions about withheld
    values one is shown: see :func:`collect_unframed_decisions`.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    stats: dict[str, int] = {}
    all_decisions = _list_pending_decisions_unresolved(
        store,
        stats=stats,
        location=location,
        with_proposal=with_proposal,
        max_sources_per_merge=max_sources_per_merge,
        max_item_context_tokens=max_item_context_tokens,
        offset=0,
        limit=None,
        include_held=True,
        view=view,
        shown_as=shown_as,
        shows_rule=shows_rule,
        left_out=left_out,
    )
    envelope = paginate(all_decisions, offset=offset, limit=limit)
    envelope["held"] = sum(d.get("state") == STATE_HELD for d in all_decisions)
    envelope["pending"] = envelope["total"] - envelope["held"]
    envelope["hidden_total"] = stats.get("hidden_total", 0)
    _resolve_value_refs(
        envelope["items"],
        store,
        location=location,
        include_sensitive=include_sensitive,
        vault_read_allowed=vault_read_allowed,
        shown_as=shown_as,
    )
    if include_sensitive and shown_as is None:
        _show_withheld_values(
            envelope["items"], store, location=location, vault_read_allowed=vault_read_allowed
        )
    return envelope


def age_days(created_at: str, *, today: date | None = None) -> int | None:
    """Whole days between ``created_at`` (an ISO date/datetime) and ``today``.

    Returns ``None`` when ``created_at`` can't be parsed. Only the date
    portion is used, so a full ``YYYY-MM-DDThh:mm:ssZ`` timestamp works too.

    Delegates to :func:`athenaeum.metrics.days_since` (issue athenaeum#1990)
    — the shared L3 implementation :mod:`athenaeum.decision_budget` also
    uses, so the two never fork the same day-diff logic, and so this module
    does not need to import that one (which would close an import cycle:
    ``decisions`` already reaches ``quarantine``, and ``decision_budget``
    reaches both).
    """
    from athenaeum.metrics import days_since

    return days_since(created_at, today=today)


#: Issue athenaeum#1992: filename of the persisted unified-schema mirror of
#: every legacy merge + question record, written by
#: :func:`migrate_legacy_queues`. Lives directly under ``wiki_root`` (the
#: same directory as ``_pending_merges.md`` / ``_pending_questions.md``).
#: One JSON object per line, sorted by ``id`` so a re-run with no legacy
#: change produces a byte-identical file.
MIGRATED_QUEUE_FILENAME = "_decisions_queue.jsonl"


@dataclass(frozen=True)
class MigrationReport:
    """Outcome of one :func:`migrate_legacy_queues` run (issue athenaeum#1992).

    ``by_id`` maps every migrated record's PRESERVED legacy id to the
    disposition read from the legacy store/ledger at migration time
    (``"pending"``, ``"approved"``, ``"rejected"``, ``"answered"``,
    ``"confirmed"``, or ``"overturned"``) — the exact shape an id-set /
    disposition-drift comparison needs before and after a migration run
    (the issue's own test AC: "verified by id-set comparison, not by count
    alone").

    ``records`` is the exact in-memory list this run computed and attempted
    to persist to ``path`` — the SAME objects ``json.dumps`` serialized,
    before any write was attempted. ``persisted`` is ``False`` when writing
    ``path`` raised (fail-soft: logged as a warning, never raised to the
    caller — see :func:`migrate_legacy_queues`). A caller that needs the
    records regardless of persistence outcome (:func:`list_pending_decisions`)
    uses ``records`` directly when ``persisted`` is ``False``, rather than
    reading back a stale-or-missing ``path`` — this is "one construction,
    not two": ``records`` and whatever a successful write/read-back of
    ``path`` would yield are value-identical (every field is already a
    JSON-safe primitive), so the two paths never diverge in shape.
    """

    path: Path
    by_id: dict[str, str]
    merge_count: int
    question_count: int
    audit_count: int
    records: list[dict] = field(default_factory=list)
    persisted: bool = True

    @property
    def ids(self) -> set[str]:
        """The full set of migrated ids (merge + question + audit combined)."""
        return set(self.by_id)


def _merge_disposition(pm: PendingMerge) -> str:
    """The migration-stable disposition of one legacy merge proposal.

    A straight read of ``pm.resolved``/``pm.decision`` — the same two
    fields :func:`athenaeum.merge_resolution.resolve_merge` writes and
    ``_cmd_merges.py`` renders. Never invents a value: an unresolved record
    is ``"pending"``; a resolved record whose ``decision`` is neither
    ``"approve"`` nor ``"reject"`` (should not happen, but never silently
    misreported as either) comes back as ``"resolved"``.
    """
    if not pm.resolved:
        return "pending"
    if pm.decision == "approve":
        return "approved"
    if pm.decision == "reject":
        return "rejected"
    return "resolved"


#: What the operator can do with a held answer (athenaeum#4195).
_HELD_NEXT_STEP = (
    "Next: fix the cause, or change the answer in wiki/_pending_questions.md; "
    "the next `athenaeum ingest-answers` run tries again. To close it without "
    'applying it, change "held" to "waived" there.'
)


def _question_disposition(pq: PendingQuestion) -> str:
    """The migration-stable disposition of one legacy pending question."""
    if held_reason(pq) is not None:
        return "held"
    return "answered" if pq.answered else "pending"


def _audit_disposition(review: dict | None) -> str:
    """The migration-stable disposition of one calibration-ledger audit item.

    A straight read of whether a ``REVIEW_KIND`` record exists for this
    audit id, and if so, its own ``overturned`` field — the same field
    :func:`athenaeum.calibration.record_audit_review` writes. Never
    invents a value: no review record is ``"pending"``; a review's
    ``overturned=True``/``False`` becomes ``"overturned"``/``"confirmed"``.
    """
    if review is None:
        return "pending"
    return "overturned" if review.get("overturned") else "confirmed"


def migrate_legacy_queues(
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
    with_proposal: bool = False,
    max_sources_per_merge: int = _DECISIONS_MAX_SOURCES_DEFAULT,
    resolver: SubjectResolver | None = None,
    persist: bool = True,
    refusal_ok: bool = False,
) -> MigrationReport:
    """Migrate every legacy merge + question + audit record into the unified schema.

    With *refusal_ok*, a caller who may read the store but not write it gets the records,
    not persisted, as for any other failed write; a listing passes it. Without it (the
    command that was asked to migrate) the refusal is raised. *persist* ``False`` writes
    nothing.

    Issue athenaeum#717's AC group 1 (slice athenaeum#1992) requires this
    module to stop being a read-only view and become the actual queue for
    the three legacy surfaces named in AC3 — pending merges, pending
    questions (including every ``decision_kind`` that file carries —
    plain questions, ``confirmation``, ``coordinate``, and anything added
    later; see :data:`_KNOWN_QUESTION_DECISION_KINDS`), and
    calibration-sampled audit items. This is the function that makes that
    true, and :func:`list_pending_decisions` now calls it (with its own
    ``with_proposal``/``max_sources_per_merge``) on every listing rather
    than re-deriving the same shapes independently — the persisted file
    this writes is what gets read back, not a second, unread presentation
    of the same data.

    A pending-questions block's ``decision_kind`` gets an EXPLICIT,
    complete dispatch here (``confirmation`` ->
    :func:`confirmation_to_decision`, ``coordinate`` ->
    :func:`coordinate_to_decision`, otherwise ->
    :func:`question_to_decision`) — not a boolean special-case for one
    kind that lets every other kind fall through to a generic question.
    A real incident motivated this: the first revision of this function
    special-cased only ``confirmation``, so a ``coordinate`` item (issue
    athenaeum#1993, landed the same week) migrated as a type-``"question"``
    record — invisible as a coordinate item to any consumer that trusted
    the migrated record's own ``type`` field rather than digging into
    ``item["type"]``. An unrecognized ``decision_kind`` (neither a known
    kind nor the default) is now a LOGGED warning, not a silent
    reshape — the item still migrates (as the generic question shape, so
    nothing is dropped), but the gap is visible immediately rather than
    waiting for the next kind to hit the same trap.

    Read-only with respect to every LEGACY store: nothing here ever calls
    :func:`athenaeum.merge_resolution.resolve_merge`,
    :func:`athenaeum.answers.resolve_by_id`,
    :func:`athenaeum.calibration.record_audit_review`, or any other
    disposition mutator. It only *reads* ``_pending_merges.md`` /
    ``_pending_questions.md`` / the calibration ledger — every record,
    resolved AND unresolved/reviewed AND unreviewed — and writes the full
    union into :data:`MIGRATED_QUEUE_FILENAME` under ``wiki_root``,
    atomically (:meth:`athenaeum.storage.DirView.files` ``put``).

    Identity preservation: every record's ``id`` is the SAME id its owning
    store already assigned it (:class:`PendingMerge`'s content-addressed
    id / :class:`PendingQuestion`'s block-derived id /
    :func:`athenaeum.calibration.audit_item_id`'s ``(tier, proposal_id)``
    hash) — nothing is re-minted, so an id-set comparison against the
    legacy stores' own ids is exact, and running this twice with no legacy
    change produces a byte-identical file (idempotent; cheap enough to run
    on every list call — see :func:`list_pending_decisions` — as well as
    the standalone ``athenaeum decisions migrate`` CLI mode). Disposition
    preservation: :func:`_merge_disposition` / :func:`_question_disposition`
    / :func:`_audit_disposition` read each record's own fields with zero
    transformation, so migrating (or re-migrating any number of times) can
    never flip a disposition — the two PII-hazard proposals the issue's AC
    names stay exactly as unresolved/resolved as the legacy store already
    has them, because nothing in this function ever writes to that store.

    Returns a :class:`MigrationReport` (rather than ``None``) so a caller —
    the ``athenaeum decisions migrate`` CLI, :func:`list_pending_decisions`,
    or a test building a fixture legacy store — can inspect exactly what
    migrated without re-reading the written file.

    **Never raises on the write.** ``list_pending_decisions`` is a READ
    api that calls this on every listing, so a failure persisting
    :data:`MIGRATED_QUEUE_FILENAME` (read-only knowledge store, a
    permission error, a full disk) is caught, logged as a warning, and
    reported via :attr:`MigrationReport.persisted` — the same contract
    :func:`athenaeum.decision_budget.record_decision_answered` documents
    for its own incidental ledger write ("Never raises"). The computed
    :attr:`MigrationReport.records` are returned regardless, so a caller
    can still serve a correct, complete list even when nothing durable
    got written this time.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    wiki_root = store.directory("wiki", location=location)
    merges_path = wiki_root / "_pending_merges.md"
    questions_path = wiki_root / "_pending_questions.md"
    resolver = resolver or SubjectResolver(store, location=location)

    by_id: dict[str, str] = {}
    records: list[dict] = []

    merges = parse_pending_merges(merges_path)
    # Which surfaces are more private than the wiki does not differ by merge.
    hidden = _more_private_than_wiki(store, location) if merges else None
    find = source_finder(store, location=location)
    for pm in merges:
        disposition = _merge_disposition(pm)
        by_id[pm.id] = disposition
        records.append(
            {
                "id": pm.id,
                "type": "merge",
                "disposition": disposition,
                "resolved": pm.resolved,
                "decision": pm.decision,
                "created_at": pm.created_at,
                "answered_at": pm.answered_at,
                "sources": list(pm.sources),
                "item": merge_to_decision(
                    pm,
                    max_sources=max_sources_per_merge,
                    may_read=resolver.may_read,
                    resolve=find,
                    hidden=hidden,
                ),
            }
        )
    merge_count = len(records)

    for pq in parse_pending_questions(questions_path):
        disposition = _question_disposition(pq)
        by_id[pq.id] = disposition
        kind = pq.decision_kind
        if kind not in _KNOWN_QUESTION_DECISION_KINDS:
            # Issue athenaeum#1992 (generalized from the athenaeum#1993
            # coordinate-erasure finding): an unrecognized decision_kind
            # must be VISIBLE, never silently reshaped into a generic
            # question — the exact failure mode that made a real,
            # already-landed decision_kind ("coordinate") disappear from
            # the migrated store's type bookkeeping. This is a loud,
            # non-fatal degrade (same precedent as the fail-soft write
            # above: degrade loudly, never quietly) — the item still
            # migrates, as the best-effort generic question shape, but the
            # gap is logged so a future kind added to
            # :func:`question_to_decision` without a matching branch here
            # is caught immediately rather than silently absorbed.
            log.warning(
                "decisions: unrecognized question decision_kind %r (id=%s) "
                "-- no dedicated branch in migrate_legacy_queues; migrating "
                "as a generic question so nothing is dropped, but this "
                "kind needs its own branch here (and, if relevant, its own "
                "*_to_decision builder).",
                kind,
                pq.id,
            )
        # Explicit, complete dispatch — not a boolean special-case for one
        # kind that lets every OTHER kind silently fall through to
        # "question". Mirrors exactly the branches
        # :func:`question_to_decision` itself dispatches on internally;
        # the record's ``type`` is read back from the builder's own
        # ``item["type"]`` rather than duplicated as a second literal, so
        # the two can never diverge.
        if kind == "confirmation":
            item = confirmation_to_decision(pq)
        elif kind == "coordinate":
            item = coordinate_to_decision(pq)
        else:
            item = question_to_decision(pq, with_proposal=with_proposal, resolver=resolver)
        if disposition == "held":
            # athenaeum#4195: unfinished work, listed with what to do next.
            item["state"] = STATE_HELD
            item["hold_reason"] = f"{held_reason(pq)}. {_HELD_NEXT_STEP}"
        records.append(
            {
                "id": pq.id,
                "type": item["type"],
                "disposition": disposition,
                "resolved": pq.answered,
                "decision": "",
                "created_at": pq.created_at,
                "answered_at": pq.answered_at,
                "source": pq.source,
                "item": item,
            }
        )
    question_count = len(records) - merge_count

    ledger_records = read_calibration_ledger(store, location=location)
    reviews_by_id = {
        str(r.get("id")): r for r in ledger_records if r.get("kind") == REVIEW_KIND
    }
    suggestions = {
        str(r.get("id")): r for r in ledger_records if r.get("kind") == RECOMMENDATION_KIND
    }
    audit_records = [r for r in ledger_records if r.get("kind") == AUDIT_KIND]
    for rec in audit_records:
        audit_id = str(rec.get("id"))
        review = reviews_by_id.get(audit_id)
        disposition = _audit_disposition(review)
        by_id[audit_id] = disposition
        records.append(
            {
                "id": audit_id,
                "type": "audit",
                "disposition": disposition,
                "resolved": review is not None,
                "decision": "",
                "created_at": rec.get("created_at"),
                "answered_at": (review or {}).get("answered_at", ""),
                "item": _with_recommendation(
                    audit_to_decision(rec, resolver=resolver), suggestions.get(audit_id)
                ),
            }
        )
    audit_count = len(audit_records)

    records.sort(key=lambda r: r["id"])
    out_path = wiki_root / MIGRATED_QUEUE_FILENAME
    text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records)

    # Issue athenaeum#1992 (fail-soft): this is a READ path's incidental
    # persisted projection, not something a caller asked to write — same
    # shape as :func:`athenaeum.decision_budget.record_decision_answered`'s
    # ledger append, which documents "Never raises" and downgrades a write
    # failure to a warning. A read-only knowledge store, a permission
    # error, or a full disk must degrade PERSISTENCE, never the read: the
    # caller still gets ``records`` (see :attr:`MigrationReport.records`),
    # just not durably mirrored to disk this time.
    persisted = persist
    try:
        if persist:
            # a read's own copy: it is no sign that the owner's settings are in use
            with storage.no_settings_record():
                view = storage.dir_view(wiki_root)
                view.files.put(MIGRATED_QUEUE_FILENAME, text.encode("utf-8"))
    except storage.StorageConfigError:
        persisted = False  # settings that cannot be used stop writes, not this read
    except OSError as exc:
        persisted = False
        if not isinstance(exc, storage.AccessDenied):
            log.warning("decisions: failed to persist unified queue store %s: %s", out_path, exc)
        elif not refusal_ok:
            raise

    return MigrationReport(
        path=out_path,
        by_id=by_id,
        merge_count=merge_count,
        question_count=question_count,
        audit_count=audit_count,
        records=records,
        persisted=persisted,
    )


def load_migrated_queue(
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
) -> list[dict]:
    """Read back :data:`MIGRATED_QUEUE_FILENAME`, or ``[]`` if never migrated."""
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    wiki_root = store.directory("wiki", location=location)
    raw = storage.dir_view(wiki_root).files.read(MIGRATED_QUEUE_FILENAME)
    if raw is None:
        return []
    records: list[dict] = []
    for line in raw.decode("utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            records.append(json.loads(stripped))
    return records
