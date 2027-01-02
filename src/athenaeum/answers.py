# SPDX-License-Identifier: Apache-2.0
"""Pending questions: the records in ``_pending_questions.md``.

``_pending_questions.md`` is populated by ``tier4_escalate`` whenever Tier 3
surfaces an ambiguity or a principled contradiction. Each block starts with
a header like::

    ## [2026-04-20] Entity: "Acme Corp" (from sessions/20240406T120000Z-aabb.md)
    - [ ] Is Acme still Series A after the 2026 recapitalisation?
    **Conflict type**: principled
    **Description**: Prior wiki says Series A; new raw file implies Series B.

The user resolves a question by either:

1. Editing the file and flipping ``- [ ]`` to ``- [x]`` (typing answer text
   below the checkbox on subsequent lines).
2. Calling the MCP tool :func:`resolve_question` which does the same edit.

Running ``athenaeum ingest-answers`` then:

- Writes each ``[x]`` block as a raw intake file under
  ``raw/answers/{ISO-TS}-{entity-slug}.md`` with frontmatter naming the
  original source.
- Appends the processed block to ``_pending_questions_archive.md``
  (newest-first, append-only, never deleted) — UNLESS the block's class
  expects a write-back that could not happen (see below), in which case it
  is held instead.
- Leaves unanswered ``[ ]`` blocks in place.

Re-running with no new ``[x]`` blocks is a no-op. Malformed blocks are
skipped with a warning on stderr and a log entry; the rest of the file is
still processed.

Issue athenaeum#1804 — held write-backs: archiving an answered block whose
authorized write-back could not happen (no source ref resolved) destroys
the signal that something needs fixing. A detector-raised block (not
agent-raised, not a field-correction/schema-amendment — the latter's source
ref is unresolvable BY DESIGN, its batch retired by ``git rm`` once the
question is recorded) with a non-empty answer and zero resolved source refs
is instead left in ``_pending_questions.md`` with a
``**Write-back**: held — ...`` line naming the unresolved refs; the
provenance file under ``raw/answers/`` is still written once. A later run
either completes the write-back once the source resolves, or archives
without ever calling it once a human edits ``held`` to ``waived`` on that
line.

Defensive recovery: a block missing its ``- [ ]`` checkbox line (e.g. from
a stray or legacy escalation writer that didn't route through
``tier4_escalate``) is NOT silently dropped if it still carries a
``**Description**:`` line. The parser synthesizes an unchecked checkbox
from the first line of the description so the block becomes answerable, and
the repair is persisted on the next file rewrite. Only blocks with neither
a checkbox nor a description — i.e. no recoverable question — are skipped.

This module is the record of a pending question: how a block is written, parsed,
raised, listed and answered. Carrying out an answer, as described above, is
:mod:`athenaeum.answer_ingest`'s job (athenaeum#3332).

Layering: records (tier 4). It imports nothing above that tier; in particular
not :mod:`athenaeum.resolutions`, :mod:`athenaeum.corrections` or
:mod:`athenaeum.pii_attribution`.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable


from athenaeum import queue_file, storage
from athenaeum.clock import now_iso
from athenaeum.note_rights import (
    NOT_LOOKED_UP,
    OPT_OUT,
    OTHER_TEXT,
    answered_by_name,
    is_about_an_address,
    note_body,
    note_text,
)
from athenaeum.pagination import paginate
from athenaeum.pass_memo import kept, latest, one_pass, reading
from athenaeum.sidecar_blocks import (
    FENCE_CLOSE_RE,
    GENERIC_FENCE_OPEN_RE,
    escape_block_headers,
    escape_block_text,
    one_line,
    outside_fences,
    scan_fence_state,
    split_blocks,
)
from athenaeum.storage import local

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# File access: every read and write goes through the storage directory view
# ---------------------------------------------------------------------------

#: Bound on the re-plan loops: a read-modify-write that loses the race this
#: many times in a row gives up and says so rather than looping forever.
RMW_ATTEMPTS = 5


def _files_of(path: Path):
    """The files door of the directory view over *path*'s parent directory."""
    return storage.dir_view(path.parent).files


def read_text(path: Path) -> str | None:
    """The UTF-8 text of *path*, or ``None`` when there is no such file."""
    queue_file.refuse_folder(path)
    return queue_file.read_from(_files_of(path), path.name)


def read_versioned(path: Path) -> tuple[str | None, str | None]:
    """``(text, version)`` of *path*; ``(None, None)`` when there is no such file.

    The version is read BEFORE the bytes, so a write that lands in between makes
    the version older than the text: a later ``put(expect=version)`` then
    conflicts and the caller re-plans, never overwrites the newer bytes.

    A queue file is read this way to be changed, so all files of its queue have to be
    readable (:func:`athenaeum.queue_file.require`).
    """
    queue_file.require(path)
    files = _files_of(path)
    with queue_file.reading(path.name):
        found = files.meta(path.name)
    text = queue_file.read_from(files, path.name)
    if text is None:
        return None, None
    return text, None if found is None else found.version


def write_text(path: Path, text: str, *, expect: Any = storage.ANY) -> str:
    """Write *text* to *path* atomically (parents are created); returns the new version."""
    storage.refuse_if_moved(path)
    return _files_of(path).put(path.name, text.encode("utf-8"), expect=expect)


def _file_present(path: Path) -> bool:
    try:
        return local.probe(path).exists
    except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
        raise
    except OSError:  # athenaeum#4242: under a folder that cannot be searched
        return False



# Header grammar — matches `## [ISO-DATE] Entity: "{name}" (from {ref})`.
# ISO-DATE is intentionally a loose match (``[^\]]+``) so a future shift to
# datetime-with-time doesn't break the parser.
#
# Entity: between straight quotes, but tolerates backslash-escaped quotes
# (``\\"``) written by the renderer so names containing `"` round-trip.
# Unescape with :func:`_unescape_entity` after capture.
#
# Ref: greedy to the final ``)`` anchored at end-of-line. This lets raw paths
# that happen to contain parens (e.g. ``sessions/foo (v2).md``) round-trip
# without special-casing the renderer.
#
# The trailing ``$`` anchor + the outer grammar prevents greedy-runaway if a
# line somehow contains multiple ``)`` sequences.
_HEADER_RE = re.compile(
    r"^## \[(?P<date>[^\]]+)\] Entity: \""
    r"(?P<entity>(?:[^\"\\]|\\.)*)"
    r"\" \(from (?P<ref>.+)\)$"
)


def _unescape_entity(raw: str) -> str:
    """Unescape ``\\"`` and ``\\\\`` in a captured entity name.

    Paired with the renderer in :mod:`athenaeum.tiers` which escapes
    backslashes and then double quotes.
    """
    # Walk the string so we don't over-unescape adjacent sequences.
    out: list[str] = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            out.append(raw[i + 1])
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


# Any level-2 heading starts a new pending-question block. Unlike pending
# merges (which only breaks on its canonical ``Merge:`` header and absorbs other
# ``## `` lines as Draft body), a pending-question block with a MALFORMED header
# is preserved verbatim as its own block so a human can fix it — so the block
# boundary here is any ``## `` line, while only a real ``Entity:`` header
# (:data:`_HEADER_RE`) recovers a boundary swallowed by an unclosed fence.
_ANY_H2_RE = re.compile(r"^## ")

# Issue athenaeum#2516: one-shot-per-distinct-block WARNING dedup for
# `parse_block`'s malformed-header message — module-level so it persists
# across every parse within one process (mirrors the warn-once convention in
# `wiki_dedupe._WIKI_FALLBACK_WARNED` / `embedding._EMBED_TEXTS_NONE_WARNED`,
# generalized here to a *set* of content hashes rather than a single bool
# flag, since each distinct malformed block must still warn once on its own).
# Tests reset it the same way those siblings do: `monkeypatch.setattr(
# answers, "_MALFORMED_BLOCK_WARNED", set())`.
_MALFORMED_BLOCK_WARNED: set[str] = set()

# Checkbox grammar — ``- [ ]`` or ``- [x]`` (case-insensitive on ``x``).
CHECKBOX_RE = re.compile(r"^- \[(?P<state>[ xX])\]\s*(?P<question>.*)$")

# Issue athenaeum#912: single-line provenance-metadata tag recognized on a
# pending-question block, mirroring the existing ``**Fingerprint**:`` /
# ``**Also affects**:`` convention. Its presence (value ``"agent"``) is what
# :func:`athenaeum.decisions.question_to_decision` uses to distinguish an
# agent-raised item from a detector-raised one in ``list_pending_decisions``
# output — see :func:`raise_pending_question` below, the sole writer of this
# line.
_RAISED_BY_PREFIX = "**Raised by**:"
_RAISED_BY_AGENT = "agent"

# Issue athenaeum#2078 AC4: a dedicated, fenced ``**Observation**:`` field. The
# ``**Description**:`` line is single-paragraph by construction (the parser's
# continuation window closes at the first blank line), so an escalation that
# carried the parked observation after a blank line ("... the observation
# follows so the fact is not lost:\n\n<text>") lost that text on read-back --
# it fell through into ``answer_lines``. The observation now rides in its own
# backtick-fenced block, which ``split_blocks`` already treats as opaque body
# content (blank lines, ``---``, ``## `` and ``**Key**:`` lines inside it are
# all safe).
_OBSERVATION_PREFIX = "**Observation**:"


def _render_fenced_field(prefix: str, text: str) -> str:
    """Render *text* as a fenced ``<prefix>`` field (no trailing newline).

    Shared by :func:`render_observation_field` and
    :func:`render_conflicting_claims_field` (issue athenaeum#2519) — same
    fence-width-picking logic, different field prefix. The fence is one
    backtick longer than the longest backtick run in the text, so no line
    of the field's content can close it early.
    """
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    body = escape_block_headers(text.strip(chr(10)))
    return f"{prefix}\n{fence}text\n{body}\n{fence}"


def render_observation_field(text: str) -> str:
    """Render *text* as a fenced ``**Observation**:`` field (no trailing newline).

    The fence is one backtick longer than the longest backtick run in the
    text, so no line of the observation can close it early.
    """
    return _render_fenced_field(_OBSERVATION_PREFIX, text)


# Issue athenaeum#2519: a fenced field carrying the durable copy of the
# conflicting claims a contradiction question was raised over — the new
# raw claim plus the compiled page's conflicting content — captured by the
# raise site at the moment the question is created. Mirrors
# ``**Observation**:``'s fencing exactly (see that field's docstring for
# why a fence, not a plain multi-line value): a human's free-text answer
# can legitimately contain blank lines, ``---`` or ``## `` text, and this
# field is written BEFORE that answer exists, so it must not be mistaken
# for block-delimiting content either.
_CONFLICTING_CLAIMS_PREFIX = "**Conflicting claims**:"

# Issue athenaeum#2519: single-line metadata naming the compiled wiki page
# this contradiction's raw claim would have merged into, captured at raise
# time. A plain ``**Key**: value`` line (like ``**Fingerprint**:``) rather
# than a fenced field — a repo-relative path never spans multiple lines.
_COMPILED_PAGE_PREFIX = "**Compiled page**:"

# Issue athenaeum#2517: single-line metadata carrying the block's
# creation-time id disambiguator (see `_make_id`'s docstring and
# `mint_unique_block_id` below). A plain ``**Key**: value`` line, same shape
# as ``**Compiled page**:`` — never multi-line, never fenced, and NEVER
# recomputed once parsed: a human/agent edit to the description must not
# touch this line, or the id-stability guarantee breaks.
ID_SALT_PREFIX = "**Id salt**:"

#: The id a question had before its header or question line was rewritten to take a private
#: value out (:mod:`athenaeum.queue_scrub`), on a line between the two. It counts instead of
#: the one computed from them.
KEPT_ID_PREFIX = "**Id**:"
_KEPT_ID_RE = re.compile(r"\*\*Id\*\*: ([0-9a-f]{12})")


def render_conflicting_claims_field(text: str) -> str:
    """Render *text* as a fenced ``**Conflicting claims**:`` field (issue athenaeum#2519).

    No trailing newline — mirrors :func:`render_observation_field`'s shape
    exactly, just a different prefix.
    """
    return _render_fenced_field(_CONFLICTING_CLAIMS_PREFIX, text)

# Issue athenaeum#1990: the moment ``resolve_by_id`` flips a block's checkbox
# to ``[x]`` — the decision-time metric's paired counterpart to the header's
# raise date / the confirmation-only ``**Raised at**:`` line. Written by
# :func:`_rewrite_block_as_answered` on every answered block (question AND
# confirmation), not just confirmation blocks, unlike ``**Raised at**:``.
ANSWERED_AT_PREFIX = "**Answered at**:"
ANSWERED_BY_PREFIX = "**Answered by**:"
PAGES_AS_ASKED_PREFIX = "**Pages as asked**:"
#: The locations the pages of a question are in, written when the store keeps pages in
#: more than one. Read by :mod:`athenaeum.queue_access`.
PAGE_LOCATION_PREFIX = "**Page location**:"
REOPENED_PREFIX = "**Reopened**:"
# When an open question queued without its pages was first given them.
ASKED_FROM_PREFIX = "**Asked from**:"
# The digest of the answer the note written at a hold says, so a pass reads the
# notes only when the answer has changed since.
NOTED_PREFIX = "**Noted**:"
# The engine's own line, directly under ``**Answered at**:``. The digest is of
# the answer it was written with, so a rewritten answer is not the agent's.
_ANSWERED_BY_RE = re.compile(
    r"^\*\*Answered by\*\*: (?:agent:(?P<agent>.*)|(?P<unknown>unknown)) "
    r"\(answer (?P<digest>[0-9a-f]{12})\)$"
)


# A line of an answer that would end its block, or read as one of the block's own
# lines, is stored with one more leading backslash and read back without it.
_CUTS = r"\\*(?:---\s*$|##\s|\*\*|```|Members involved:)"
_ESCAPE_RE = re.compile(rf"^(\s*)(?={_CUTS})")
UNESCAPE_RE = re.compile(rf"^(\s*)\\(?={_CUTS})")


def _escaped_answer(answer: str) -> list[str]:
    """The lines of *answer* as the pending file stores them."""
    lines = answer.rstrip().splitlines()
    fence_len = 0
    for line in lines:
        fence_len = scan_fence_state(line, fence_len, fence_open_re=GENERIC_FENCE_OPEN_RE)
    # A closed fence is left to render; an open one would swallow what follows.
    return [
        line
        if line.lstrip().startswith("```") and not fence_len
        else _ESCAPE_RE.sub(r"\1\\", line)
        for line in lines
    ]


def answer_digest(pq: "PendingQuestion") -> str:
    lines = (line.strip() for line in answer_body(pq).splitlines())
    return hashlib.sha256("\n".join(filter(None, lines)).encode()).hexdigest()[:12]


def answer_predates_reopening(pq: "PendingQuestion", name: str, resolved_at: str) -> bool:
    """Whether an answer file was given to *pq* before it was put again."""
    if not pq.reopened_at:
        return False
    if pq.conflict_type.startswith("privacy-"):
        # The time is in the synced file, and one in the future would block every answer. An
        # answer to these is checked against the words of the question instead (athenaeum#4000).
        return name in pq.refused_answers
    if name in pq.refused_answers:
        return True
    try:
        given, reopened = (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            for value in (resolved_at, pq.reopened_at)
        )
        return given <= reopened
    except (TypeError, ValueError):
        return True  # no usable time: ask again rather than apply

# Issue athenaeum#1290: a "confirmation" decision — an agent narrowed scope
# mid-build and needs a durable, non-blocking place to flag "implemented X
# without Y, confirm?" that survives the session. Reuses the SAME
# `_pending_questions.md` block grammar `raise_pending_question` already
# writes (issue athenaeum#912) — a confirmation is a question block carrying
# extra structured metadata lines, never a second parallel queue. The kind
# tag distinguishes it from a plain agent-raised question in
# ``athenaeum.decisions.question_to_decision``; the six structured fields
# capture exactly what the pending-decisions consumer contract requires
# (see ``docs/reference/configuration.md``'s "confirmation-type consumer contract").
_DECISION_KIND_PREFIX = "**Decision kind**:"
_DECISION_KIND_CONFIRMATION = "confirmation"
_RAISER_PREFIX = "**Raiser**:"
_REPO_PREFIX = "**Repo**:"
_ISSUE_REF_PREFIX = "**Issue/PR**:"
_NARROWED_SCOPE_PREFIX = "**Narrowed scope**:"
_IMPLEMENTED_BEHAVIOR_PREFIX = "**Implemented behaviour**:"
_ALTERNATIVE_PREFIX = "**Alternative**:"
_RAISED_AT_PREFIX = "**Raised at**:"

# Maps a PendingQuestion attribute name to the block-line prefix that
# carries it. Used by both `parse_block` (read) and `raise_pending_question`
# (write) so the two can never drift out of sync on which keys exist.
_CONFIRMATION_FIELD_PREFIXES: dict[str, str] = {
    "decision_kind": _DECISION_KIND_PREFIX,
    "raiser": _RAISER_PREFIX,
    "repo": _REPO_PREFIX,
    "issue_ref": _ISSUE_REF_PREFIX,
    "narrowed_scope": _NARROWED_SCOPE_PREFIX,
    "implemented_behavior": _IMPLEMENTED_BEHAVIOR_PREFIX,
    "alternative": _ALTERNATIVE_PREFIX,
    "raised_at": _RAISED_AT_PREFIX,
}


@dataclass
class PendingQuestion:
    """Parsed view of one block in ``_pending_questions.md``.

    Returned by :func:`parse_pending_questions` and consumed by the MCP
    ``list_pending_questions`` / ``resolve_question`` tools. ``raw_block``
    preserves the exact source text of the block so callers can rewrite the
    file without losing formatting.
    """

    id: str
    entity: str
    source: str
    question: str
    conflict_type: str
    description: str
    created_at: str
    answered: bool
    answer_lines: list[str]
    raw_block: str
    # Issue athenaeum#198: claim-pair fingerprint embedded by tier4_escalate. Recovered
    # off the ``**Fingerprint**:`` line so resolution can persist the
    # adjudication to ``raw/_resolved_contradictions.jsonl``. Empty when the
    # block predates athenaeum#198 or carried no recoverable passage pair.
    fingerprint: str = ""
    # Issue athenaeum#157: entities sharing the same source-memory pair that
    # got merged into this block instead of getting their own. The
    # primary entity (header) is NOT included here. Empty by default
    # — only populated when the dedup path in tier4_escalate fires.
    also_affects: list[str] = field(default_factory=list)
    # Issue athenaeum#912: provenance marker recovered off an optional
    # ``**Raised by**:`` line. Empty ("") means the block came from a
    # detector (``tier4_escalate`) — every pre-athenaeum#912 block on disk lacks
    # this line, so "" must mean detector-raised for those blocks to keep
    # parsing identically. ``"agent"`` means the block was inserted via the
    # ``raise_decision`` MCP tool (:func:`raise_pending_question` below).
    raised_by: str = ""
    # Issue athenaeum#1990: the resolution-side twin of ``created_at`` /
    # ``raised_at`` — ISO-8601 UTC, stamped by ``resolve_by_id`` at the
    # moment the checkbox is flipped. "" means unanswered, or an answered
    # block that predates this field.
    answered_at: str = ""
    # Issue athenaeum#4194: the id of the AGENT that answered, off the
    # ``**Answered by**: agent:<id>`` line; "" for any other answer.
    answered_by_agent: str = ""
    # athenaeum#4242: on a question asked again because its answer was not in the
    # accepted words, that answer and the reason; "" otherwise.
    previous_answer: str = ""
    # True when the answerer said it was neither a person nor an agent.
    answerer_unknown: bool = False
    # Issue athenaeum#4194: when a question was put again, and the answer files
    # on disk then. No answer as old as that is applied to it.
    reopened_at: str = ""
    refused_answers: tuple[str, ...] = ()
    #: The answer a killed pass had applied when words were added below its mark.
    applied_answer: str = ""
    # Issue athenaeum#4194: ``<page id>=<hash>`` of both pages of a comparator
    # direction question as asked; "" on a block that predates it.
    pages_as_asked: str = ""
    # The locations stamped on the block; empty on one that has no stamp.
    page_locations: tuple[str, ...] = ()
    # Issue athenaeum#1290: ``"question"`` (the default, including every
    # pre-athenaeum#1290 block, which lacks a ``**Decision kind**:`` line) or
    # ``"confirmation"`` for an agent-raised "implemented X without Y,
    # confirm?" flag. Drives ``athenaeum.decisions.question_to_decision``'s
    # choice of ``type: "question"`` vs ``type: "confirmation"`` — a purely
    # ADDITIVE distinction; a plain question's parsed shape and payload are
    # completely unchanged by this field's existence.
    decision_kind: str = "question"
    # The remaining fields are populated ONLY on a ``decision_kind ==
    # "confirmation"`` block (empty string otherwise, including every
    # ordinary question). See ``_CONFIRMATION_FIELD_PREFIXES`` above for the
    # on-disk line each one is recovered from.
    raiser: str = ""
    repo: str = ""
    issue_ref: str = ""
    narrowed_scope: str = ""
    implemented_behavior: str = ""
    alternative: str = ""
    # Full ISO-8601 UTC timestamp (``**Raised at**:``) — finer-grained than
    # ``created_at`` (date-only, from the header), which the confirmation
    # AC's "a timestamp" field maps onto.
    raised_at: str = ""
    # Issue athenaeum#2078 AC4: the parked observation text recovered off the
    # fenced ``**Observation**:`` field. Empty on every block that predates
    # the field -- see :attr:`recovered_observation` for the legacy fallback.
    observation: str = ""
    # Issue athenaeum#2519: durable copy of the conflicting claims, recovered
    # off the fenced ``**Conflicting claims**:`` field. Empty on every block
    # that predates this change, and on every escalation that is not this
    # kind of contradiction (there is no field to recover).
    conflicting_claims: str = ""
    # Issue athenaeum#2519: the compiled wiki page this contradiction's raw
    # claim would have merged into, recovered off the ``**Compiled page**:``
    # line. Empty ("") means either a pre-athenaeum#2519 block (no field was
    # ever written) or a non-contradiction escalation — both fall back to
    # resolving the write-back against ``source`` the way every block did
    # before this change (see :func:`_block_source_refs`).
    compiled_page: str = ""
    # Issue athenaeum#2517: the creation-time id disambiguator, recovered off
    # the ``**Id salt**:`` line (minted once by `mint_unique_block_id` and
    # never recomputed). Empty ("") on every block that predates this
    # change — `_make_id` falls back to the pre-athenaeum#2517 (header,
    # question)-only hash for those, so an id already handed out (and
    # possibly cached by an MCP consumer, or embedded in an in-flight
    # answer) keeps resolving.
    id_salt: str = ""

    @property
    def recovered_observation(self) -> str:
        """The parked observation text, from the field or (legacy) the tail.

        Blocks written before athenaeum#2078 emitted the observation after a
        blank line, which the parser reads as the (unanswered) block's
        ``answer_lines``. An UNANSWERED block's answer lines are therefore
        the observation text for those legacy notice blocks.
        """
        if self.observation:
            return self.observation
        if not self.answered:
            return "\n".join(self.answer_lines).strip()
        return ""


def _make_id(header_line: str, question_text: str, salt: str = "") -> str:
    """Stable id derived from the header line + question text (+ salt).

    Idempotent across runs as long as the block text hasn't been edited —
    which is also when the id should change, because the block's identity
    has changed.

    Stability contract (locked by ``test_id_stable_across_checkbox_flip``
    and ``test_id_changes_when_question_edited``):

    - The id is a 12-hex-char SHA-1 prefix over header + question text
      (+ ``salt``, when non-empty — see below).
    - It is **stable** across description edits and across checkbox state
      flips (``[ ]`` ↔ ``[x]``). A handle obtained from
      :func:`list_unanswered` therefore remains valid for
      :func:`resolve_by_id` even after a description clarification edit.
    - It **changes** when the question text itself is edited. Changing
      the question is considered a new question — a new id is correct.

    This means MCP consumers can cache ``id`` values across a session
    without worrying about description-text churn invalidating them.

    Issue athenaeum#2517 — ``salt`` is a block's ``**Id salt**:`` value (see
    ``ID_SALT_PREFIX``): a creation-time disambiguator minted ONCE by
    :func:`mint_unique_block_id` and persisted verbatim in the block,
    never recomputed from live content. Folding it into the hash is what
    lets two blocks that happen to share an identical header + question
    (e.g. two detector items whose generic question line collapses to the
    same text and only their ``**Description**:`` differs — the failure
    mode athenaeum#2517 reports) get different ids, WITHOUT putting the
    description itself in the hash: unlike the description, the salt line
    is written once and never touched again, so a later free-text edit to
    the description still cannot change the id — the stability contract
    above keeps holding. ``salt=""`` (the default, and every block that
    predates this field) reproduces the EXACT pre-athenaeum#2517 hash —
    required so an id already handed out (cached by an MCP consumer, or
    embedded in an in-flight answer) keeps resolving via
    :func:`resolve_by_id`.
    """
    payload = f"{header_line.strip()}\n{question_text.strip()}"
    if salt:
        payload += f"\n{salt.strip()}"
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


# Issue athenaeum#2517 AC2: bound on the collision-retry loop in
# `mint_unique_block_id`. Each retry appends a new attempt number to the
# salt, which can never reproduce a prior candidate string within the same
# call — this bound only guards against a pathological infinite loop; it
# is not expected to ever be reached in practice.
_MAX_ID_SALT_ATTEMPTS = 10_000


def mint_unique_block_id(
    header_line: str,
    question_text: str,
    content: str,
    existing_ids: Iterable[str],
) -> tuple[str, str]:
    """Mint a ``(salt, id)`` pair for a brand-new block.

    Issue athenaeum#2517 AC1/AC2. Callers (:func:`raise_pending_question`,
    ``athenaeum.tiers.tier4_escalate``) write the returned ``salt`` into
    the new block's ``**Id salt**:`` line and use ``id`` as the block's
    id — exactly what ``parse_block`` will recompute (via ``_make_id``)
    when it later reads the persisted line back, so the id returned here
    is valid immediately, with no round-trip read required.

    ``content`` is the block's own ``**Description**:``/context text AT
    CREATION TIME — the salt is a short SHA-1 prefix over it. This is
    deliberately deterministic (not random, not wall-clock) rather than a
    generic nonce: it directly targets the collision athenaeum#2517
    reports (two detector items sharing a header + a generic question
    line, differing only in description) by construction, it keeps two
    identically-worded raises (same header, question, AND description —
    e.g. two "question" calls in the same test with the same args)
    reproducibly landing on the same id, and it never depends on the
    wall clock, which several existing golden/round-trip tests pin
    inputs specifically to keep ids reproducible (see
    ``test_self_declared_authority_removed.py``'s ``athenaeum#2120`` comment,
    pinning the header date for exactly this reason). Note this salt is
    captured ONCE, from *content* as it is at creation — the persisted
    ``**Id salt**:`` line is what `_make_id` reads back later, never a
    fresh hash of the (possibly since-edited) live description.

    AC2 — "the writer refuses or disambiguates on write instead of
    producing two blocks with one id" — is resolved here in favor of
    DISAMBIGUATE, never refuse: refusing to write a pending question (or
    an agent-raised decision) would silently drop the item, which is
    strictly worse than writing it under an id that merely took one extra
    retry to mint. When the first candidate already appears in
    *existing_ids* (two blocks share header + question + description
    verbatim — the only way this fires), a numbered suffix is appended to
    the content-derived salt and retried, up to `_MAX_ID_SALT_ATTEMPTS`
    times; each attempt number produces a distinct salt string, so the
    loop is guaranteed to terminate with an id not in *existing_ids*
    (barring a genuine SHA-1 collision, which is not a case any amount of
    retrying can address differently).
    """
    existing = set(existing_ids)
    base_salt = hashlib.sha1(content.strip().encode("utf-8")).hexdigest()[:12]
    salt = base_salt
    candidate = _make_id(header_line, question_text, salt)
    attempt = 1
    while candidate in existing and attempt < _MAX_ID_SALT_ATTEMPTS:
        attempt += 1
        salt = f"{base_salt}#{attempt}"
        candidate = _make_id(header_line, question_text, salt)
    return salt, candidate


def is_quoted_heading(block: str) -> bool:
    """Whether *block* is page text under its own ``## `` heading, not a question.

    Old writers put page text into a question unfenced, so a heading in it cuts the
    block (athenaeum#4248). Only a piece that is clearly no question counts: not
    ``## [...]``, no ``Entity:`` or ``(from `` in the header, and no checkbox,
    ``**Description**:`` or ``**Conflict type**:`` line.
    """
    lines = block.split("\n")
    header = lines[0]
    if not header.startswith("## ") or header[3:].lstrip().startswith("["):
        return False
    if "Entity:" in header or "(from " in header:
        return False
    return not any(
        CHECKBOX_RE.match(line.strip())
        or line.strip().startswith(("**Description**:", "**Conflict type**:"))
        for line in lines[1:]
    )


def join_question_blocks(parts: list[str]) -> str:
    """*parts* (the file's title, then its blocks) as the file's text.

    Page text under its own heading is written back below the block it follows, with
    no divider between, so the two are never separated.
    """
    text = parts[0]
    for part in parts[1:]:
        text += ("\n\n" if is_quoted_heading(part) else "\n\n---\n\n") + part
    return text + "\n"


#: How many quoted headings the warning names.
_NAMED_HEADINGS = 3


def _report_quoted_headings(blocks: list[str]) -> None:
    """One warning for a file's quoted headings, however many it holds."""
    headings = [b.split("\n", 1)[0] for b in blocks if is_quoted_heading(b)]
    if not headings:
        return
    key = hashlib.sha256("\n".join(headings).encode("utf-8")).hexdigest()[:12]
    if key in _MALFORMED_BLOCK_WARNED:
        return
    _MALFORMED_BLOCK_WARNED.add(key)
    log.warning(
        "pending_questions: %d heading(s) inside question text are not question "
        "headers; kept as written: %s",
        len(headings),
        ", ".join(repr(h[:60]) for h in headings[:_NAMED_HEADINGS])
        + (", ..." if len(headings) > _NAMED_HEADINGS else ""),
    )


#: The lines a question's writer puts below its checkbox. Text above the first of
#: them was typed there as the answer.
_QUESTION_FIELDS = (
    "**Conflict type**:",
    "**Description**:",
    _COMPILED_PAGE_PREFIX,
    _CONFLICTING_CLAIMS_PREFIX,
    ID_SALT_PREFIX,
    "**Fingerprint**:",
    _RAISED_BY_PREFIX,
)


def _scan_fences(lines: list[str]) -> tuple[list[str], bool]:
    """The lines not inside a closed fence, and whether a fence is open at the end."""
    out: list[str] = []
    fence_len = opened = 0
    for line in lines:
        was = fence_len
        fence_len = scan_fence_state(line, fence_len, fence_open_re=GENERIC_FENCE_OPEN_RE)
        if fence_len and not was:
            opened = len(out)
        out.append(line)
        if was and not fence_len:
            del out[opened:]
    return out, bool(fence_len)


def _has_question_field(text: str) -> bool:
    """Whether a field stands in *text*; a fence nobody closed hides none."""
    lines, _ = _scan_fences(text.split("\n"))
    return any(line.startswith(_QUESTION_FIELDS) for line in lines)


def _is_quoted_in_fence(lines: list[str], index: int, block: list[str]) -> bool:
    """Whether the question header at *index* is quoted in a fence of the answer *block*.

    Only when that fence closes before a divider, a field, a checkbox or another
    header: otherwise nobody closed it, and the header starts the next question.
    """
    _, is_open = _scan_fences(block)
    last = next((line.strip() for line in reversed(block) if line.strip()), "")
    if not is_open or last == "---":
        return False
    for at in range(index + 1, len(lines)):
        if not _scan_fences([*block, *lines[index : at + 1]])[1]:
            return True
        if (
            lines[at].strip() == "---"
            or lines[at].startswith(("## ", *_QUESTION_FIELDS))
            or CHECKBOX_RE.match(lines[at])
        ):
            return False
    return False


def _opens_with_checkbox(lines: list[str]) -> bool:
    """Whether the first line below the header in *lines* is a checkbox."""
    first = next((line for line in lines[1:] if line.strip()), "")
    return CHECKBOX_RE.match(first) is not None


def _is_damaged_question(lines: list[str]) -> bool:
    """Whether *lines*, under a header that does not parse, still look like a question."""
    return (
        "Entity:" in lines[0] or "(from " in lines[0] or _opens_with_checkbox(lines)
    )


def _is_answer_text(lines: list[str], index: int, block: list[str]) -> bool:
    """Whether the ``---`` or ``## `` line at *index* is text of the question *block*.

    A ``---`` divides questions only when a question follows it, or nothing does.
    A heading typed directly under the checkbox, above the question's own fields,
    belongs to the answer: no writer puts one there. A question's header does so
    only inside a fence.
    """
    at = index
    if lines[index].strip() == "---":
        at = next(
            (i for i in range(index, len(lines)) if lines[i].strip() not in ("", "---")), -1
        )
        if at < 0:
            return False
        if not _ANY_H2_RE.match(lines[at]):
            return True
    parses = _HEADER_RE.match(lines[at]) is not None
    if parses and (at != index or not _is_quoted_in_fence(lines, index, block)):
        return False
    end = next((i for i in range(at + 1, len(lines)) if _ANY_H2_RE.match(lines[i])), len(lines))
    piece = lines[at:end]
    if (
        _HEADER_RE.match(block[0])
        and _opens_with_checkbox(block)
        and (parses or not _is_damaged_question(piece))
        and not _has_question_field("\n".join(block))
    ):
        return True
    # The rule above a heading that stays below this question is kept with it.
    return at != index and is_quoted_heading("\n".join(piece))


_CUT = "cuts this question in two"


def cut_answer_reason(pq: PendingQuestion, following: str | None) -> str | None:
    """Why it is unsure that *pq* holds the whole answer typed for it, or ``None``.

    *following* is the block after it. A heading ends a block, so an answer with a
    heading in it can go on in the next one (athenaeum#4248).
    """
    if following is None:
        return None
    piece = following.split("\n")
    if not _has_question_field(pq.raw_block):
        whole = _HEADER_RE.match(piece[0]) and _opens_with_checkbox(piece)
        # A rewrite gives a question without a checkbox one, so the hold is remembered.
        if _has_question_field(following) and not (whole and _CUT not in pq.raw_block):
            return (
                f"the heading {piece[0][:60]!r} {_CUT}, so it is not clear "
                "where the answer ends; start that line with a backslash to keep it in the "
                "answer"
            )
        return None
    if _HEADER_RE.match(piece[0]) or not (
        is_quoted_heading(following) or not _has_question_field(following)
    ):
        return None
    if not answer_body(pq):
        return (
            "no answer stands above a heading inside the question's text, and one "
            "written below it would be left behind; write the answer above that heading"
        )
    notes = (PAGES_AS_ASKED_PREFIX, REOPENED_PREFIX, ASKED_FROM_PREFIX, SUPERSEDED_ANSWER_PREFIX)
    below = [
        line
        for line in pq.raw_block.split("\n")
        if line.strip() and not line.startswith(notes)
    ][2:]
    if below and not below[0].startswith(_QUESTION_FIELDS):
        return None  # the answer stands under the checkbox, above the fields
    return (
        f"the heading {piece[0][:60]!r} follows the answer, and it is not clear whether the "
        "text below it belongs to the answer; write the whole answer directly under the "
        "checkbox line, or start the heading with a backslash"
    )


def split_question_blocks(text: str) -> list[str]:
    """:func:`_split_blocks_text`, once for each text an answer pass still holds."""
    return list(latest("question blocks", text, lambda: _split_blocks_text(text)))


def _split_blocks_text(text: str) -> list[str]:
    """Split ``_pending_questions.md`` text into per-question blocks.

    Only a canonical question header (``## [DATE] Entity: "..." (from ...)`` —
    the :data:`_HEADER_RE` shape) starts a new block. A block's tail is the
    human's free-form answer, which may legitimately contain a fenced code block
    that itself holds bare ``---`` dividers or ``## `` headings. While inside
    that fence those lines are body content, never block delimiters — the file
    leader (``# Pending Questions``, blank lines, stray preamble) is still
    discarded, and each returned block starts with its ``## `` header.

    Historically this split naively on ``startswith("## ")`` and bare ``---``
    with NO fence tracking, so a ``---`` or ``## `` inside a human's fenced
    answer split the block and silently dropped the tail — taking the answer
    with it (the athenaeum#394 failure class, fixed in ``pending_merges`` only; audit M11
    / athenaeum#527). It now delegates to the shared
    :func:`athenaeum.sidecar_blocks.split_blocks` — the single fence-aware
    splitter — parameterized with the Entity header and a generic backtick
    fence-opener (a human answer may fence with any language, not just
    ```markdown), so the two sidecar splitters cannot diverge again.
    """
    blocks = split_blocks(
        text,
        block_header_re=_ANY_H2_RE,
        fence_open_re=GENERIC_FENCE_OPEN_RE,
        recovery_header_re=_HEADER_RE,
        context="pending_questions",
        is_body=_is_answer_text,
    )
    _report_quoted_headings(blocks)
    return blocks


def _synthesize_checkbox_block(lines: list[str]) -> list[str] | None:
    """Recover a checkbox-less block by inserting a synthesized ``- [ ]`` line.

    The well-formed escalation path (:func:`athenaeum.tiers.tier4_escalate`)
    always emits a ``- [ ]`` checkbox directly under the header. A stray or
    legacy writer that omits it produces a block the parser would otherwise
    skip forever. When such a block still carries a recoverable question —
    i.e. a ``**Description**:`` line — we synthesize an unchecked checkbox
    from the first non-empty line of that description and insert it right
    after the header, leaving every other line untouched.

    Returns the rewritten line list (header, synthesized checkbox, original
    remainder) or ``None`` when no description is present — a block with
    neither a checkbox nor a description carries no recoverable question and
    must still be skipped.
    """
    question: str | None = None
    for raw_line in lines[1:]:
        stripped = raw_line.strip()
        if stripped.startswith("**Description**:"):
            desc = stripped.removeprefix("**Description**:").strip()
            # First non-empty line of the description, trimmed to a single
            # checkbox row (no bullets). Mirrors tiers._question_from_description.
            for desc_line in desc.splitlines():
                cleaned = desc_line.strip().lstrip("-*").strip()
                if cleaned:
                    question = cleaned
                    break
            break

    if question is None:
        return None

    # Insert the synthesized checkbox immediately after the header. The
    # remaining lines (Conflict type, Description, etc.) are preserved.
    return [lines[0], f"- [ ] {question}", *lines[1:]]


def _stamp() -> str:
    """Local timestamp for the bare stderr warnings below (athenaeum#4159)."""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


@contextmanager
def parsing_each_block_once() -> Iterator[None]:
    """Within this context a file text the pass still holds is not split or parsed again.

    Each decision answer reads the whole pending file, so without this a pass
    costs answers times blocks (athenaeum#4242). Only the latest texts of each
    file are held, and nothing once the context ends. Outside it, as in a
    server answering a call, everything is parsed each time.
    """
    with one_pass():
        yield


def _parsed_blocks(text: str) -> dict[str, PendingQuestion | None]:
    """Every block of *text* parsed, by the block's own text."""

    def parse() -> dict[str, PendingQuestion | None]:
        return {
            b: parse_block(b, block_index=index)
            for index, b in enumerate(split_question_blocks(text), start=1)
        }

    return latest("questions", text, parse)


def parse_block(
    block_text: str, *, quiet: bool = False, block_index: int | None = None
) -> PendingQuestion | None:
    """:func:`_parse_block_text`, unless a text the pass holds has this block."""
    for parsed in kept("questions"):
        if block_text in parsed:
            return parsed[block_text]  # no caller changes a parsed block in place
    return _parse_block_text(block_text, quiet=quiet, block_index=block_index)


def _parse_block_text(
    block_text: str, *, quiet: bool = False, block_index: int | None = None
) -> PendingQuestion | None:
    """Parse one block. Returns ``None`` on malformed input.

    Args:
        block_text: The raw block text to parse.
        quiet: Issue athenaeum#1446 — when true, suppress the per-block
            ``[warn] skipping ... malformed header`` line printed to stderr.
            The paired ``log.warning`` call is left unconditional here; the
            caller (``ingest_answers``, via ``athenaeum ingest-answers
            --quiet``) suppresses it by raising the ``athenaeum.answers``
            logger's level instead, so the warning stays visible to
            ``caplog``-style capture even under ``--quiet``. Keyword-only;
            defaults to ``False`` so every existing caller (including
            ``resolve_by_id`` and ``parse_pending_questions``) is unaffected.
        block_index: Issue athenaeum#2516 — the 1-based position of this
            block within the file it came from (as split by
            :func:`split_question_blocks`), so the malformed-header warning below
            can name where the block sits. ``None`` (the default) when a
            caller parses a bare block with no file position available —
            the warning then falls back to naming the block by its header
            text alone.
    """
    lines = block_text.splitlines()
    if not lines:
        return None

    header_match = _HEADER_RE.match(lines[0])
    if not header_match:
        if is_quoted_heading(block_text):
            return None  # counted once per file by `split_question_blocks`
        # Issue athenaeum#2516: the pending-questions file is parsed many
        # times over the life of one process (e.g. a long-lived MCP server
        # answering repeated `decisions count`/`decisions list` calls) — one
        # malformed block otherwise re-prints this warning once per parse,
        # drowning out the real signal within thousands of identical lines.
        # Dedupe on a content hash of the block itself (not its file
        # position, which can drift between parses as earlier blocks are
        # fixed/archived) so the SAME malformed block warns at most once per
        # process, while two genuinely different malformed blocks — distinct
        # content, distinct hash — each still get their own warning.
        block_key = hashlib.sha256(block_text.encode("utf-8")).hexdigest()[:12]
        already_warned = block_key in _MALFORMED_BLOCK_WARNED
        _MALFORMED_BLOCK_WARNED.add(block_key)
        location = f"block #{block_index}" if block_index is not None else "block"
        if not already_warned:
            # athenaeum#4164: one report per block. The log record stands in
            # only when the stderr line is suppressed.
            log.log(
                logging.WARNING if quiet else logging.DEBUG,
                "Skipping %s with malformed header: %r",
                location,
                lines[0][:80],
            )
            if not quiet:
                print(
                    f"{_stamp()} [warn] skipping pending-question {location} with malformed "
                    f"header, preserved verbatim: {lines[0][:80]!r}",
                    file=sys.stderr,
                )
        return None

    # Find the checkbox line — first non-blank line after the header.
    # Only the engine writes above it, so a kept id counts there and nowhere else.
    checkbox_idx: int | None = None
    kept_id = ""
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "":
            continue
        if not kept_id and (kept := _KEPT_ID_RE.fullmatch(lines[idx].strip())):
            kept_id = kept.group(1)
            continue
        if CHECKBOX_RE.match(lines[idx]):
            checkbox_idx = idx
        break

    if checkbox_idx is None:
        # Defensive recovery: a block can lack the `- [ ]` line if it was
        # written by a stray/legacy escalation path that omits it (the
        # well-formed path is ``tier4_escalate``, which always emits the
        # checkbox). Rather than silently dropping a block that still
        # carries a recoverable question — i.e. has a ``**Description**:``
        # line — synthesize an unchecked checkbox from that description so
        # the block becomes answerable instead of being skipped forever.
        # Blocks with neither a checkbox nor a description are genuinely
        # unrecoverable and are still skipped.
        synthesized = _synthesize_checkbox_block(lines)
        if synthesized is None:
            # athenaeum#4164: once, like the malformed header above.
            block_key = hashlib.sha256(block_text.encode("utf-8")).hexdigest()[:12]
            if block_key in _MALFORMED_BLOCK_WARNED:
                return None
            _MALFORMED_BLOCK_WARNED.add(block_key)
            log.debug(
                "Skipping block without checkbox line and no recoverable "
                "question: %r",
                lines[0][:80],
            )
            print(
                f"{_stamp()} [warn] skipping pending-question block without `- [ ]` line: "
                f"{lines[0][:80]!r}",
                file=sys.stderr,
            )
            return None
        log.warning(
            "Recovering checkbox-less block by synthesizing `- [ ]` from "
            "description: %r",
            lines[0][:80],
        )
        print(
            f"{_stamp()} [warn] recovering pending-question block without `- [ ]` line "
            f"(synthesized checkbox from description): {lines[0][:80]!r}",
            file=sys.stderr,
        )
        lines = synthesized
        # Persist the repair: ``raw_block`` is what the file rewriters
        # (``ingest_answers`` / ``resolve_by_id``) write back, so rebuild
        # it from the now-well-formed lines. Otherwise the synthesized
        # checkbox would be discarded on the next rewrite and the block
        # would relapse to checkbox-less / unparseable.
        block_text = "\n".join(lines)
        checkbox_idx = 1

    cb_match = CHECKBOX_RE.match(lines[checkbox_idx])
    if cb_match is None:
        return None
    answered = cb_match.group("state").lower() == "x"
    question = cb_match.group("question").strip()

    conflict_type = ""
    description = ""
    answer_lines: list[str] = []
    also_affects: list[str] = []
    fingerprint = ""
    raised_by = ""
    answered_at = ""
    answered_by: re.Match[str] | None = None
    reopened_at = ""
    previous_answer = ""
    refused_answers: tuple[str, ...] = ()
    pages_as_asked = ""
    page_locations: tuple[str, ...] = ()
    # Issue athenaeum#1290: confirmation-only metadata, keyed by
    # PendingQuestion attribute name — see `_CONFIRMATION_FIELD_PREFIXES`.
    # Absent (empty dict) on every ordinary question block.
    confirmation_fields: dict[str, str] = {}
    # Issue athenaeum#2078 AC4: fenced ``**Observation**:`` field state.
    observation_lines: list[str] = []
    observation_fence = 0  # open fence's backtick length, 0 when none
    observation_pending = False  # saw the key, awaiting the fence opener
    # Issue athenaeum#2519: fenced ``**Conflicting claims**:`` field state —
    # same fence-tracking shape as the observation field above.
    conflicting_claims_lines: list[str] = []
    conflicting_claims_fence = 0
    conflicting_claims_pending = False
    compiled_page = ""
    # Issue athenaeum#2517: the creation-time id disambiguator, recovered
    # off `**Id salt**:` (see `ID_SALT_PREFIX`). "" for every pre-athenaeum#2517
    # block — `_make_id` falls back to the old hash for those.
    id_salt = ""

    def _match_confirmation_key(stripped_line: str) -> bool:
        """Recognize a `**<Confirmation key>**:` line; record it if found.

        Mirrors the `**Fingerprint**:` / `**Raised by**:` recognition
        pattern above (metadata, never leaked into `answer_lines`), but
        table-driven over `_CONFIRMATION_FIELD_PREFIXES` instead of one
        `if` per key — these eight keys only ever appear together, all on a
        `decision_kind == "confirmation"` block.
        """
        for field_name, prefix in _CONFIRMATION_FIELD_PREFIXES.items():
            if stripped_line.startswith(prefix):
                confirmation_fields[field_name] = stripped_line.removeprefix(
                    prefix
                ).strip()
                return True
        return False

    # Tracks whether we're still accumulating continuation lines into the
    # description field. A **Description**: line opens the window; the next
    # blank line or the next ``**Key**:`` style line closes it. This lets
    # multi-line descriptions (3+ lines) survive ingest instead of losing
    # everything after the first line.
    in_description = False

    remaining = lines[checkbox_idx + 1 :]
    # Where the engine writes its ``**Answered by**:`` line.
    stamped_at = [
        i for i, line in enumerate(remaining) if line.startswith(ANSWERED_AT_PREFIX)
    ]
    answered_by_at = stamped_at[-1] + 1 if stamped_at else -1
    for index, raw_line in enumerate(remaining):
        stripped = raw_line.strip()
        if observation_fence:
            close = FENCE_CLOSE_RE.match(stripped)
            if close and len(close.group("fence")) == observation_fence:
                observation_fence = 0
            else:
                observation_lines.append(raw_line)
            continue
        if observation_pending:
            observation_pending = False
            open_match = GENERIC_FENCE_OPEN_RE.match(stripped)
            if open_match:
                observation_fence = len(open_match.group("fence"))
                continue
        if stripped.startswith(_OBSERVATION_PREFIX):
            in_description = False
            inline = stripped.removeprefix(_OBSERVATION_PREFIX).strip()
            if inline:
                observation_lines.append(inline)
            else:
                observation_pending = True
            continue
        if conflicting_claims_fence:
            close = FENCE_CLOSE_RE.match(stripped)
            if close and len(close.group("fence")) == conflicting_claims_fence:
                conflicting_claims_fence = 0
            else:
                conflicting_claims_lines.append(raw_line)
            continue
        if conflicting_claims_pending:
            conflicting_claims_pending = False
            open_match = GENERIC_FENCE_OPEN_RE.match(stripped)
            if open_match:
                conflicting_claims_fence = len(open_match.group("fence"))
                continue
        if stripped.startswith(_CONFLICTING_CLAIMS_PREFIX):
            # Issue athenaeum#2519: durable copy of the conflicting claims —
            # metadata, must not leak into answer_lines as a phantom answer.
            in_description = False
            inline = stripped.removeprefix(_CONFLICTING_CLAIMS_PREFIX).strip()
            if inline:
                conflicting_claims_lines.append(inline)
            else:
                conflicting_claims_pending = True
            continue
        if stripped.startswith(_COMPILED_PAGE_PREFIX):
            # Issue athenaeum#2519: compiled-page path — metadata, must not
            # leak into answer_lines as a phantom answer.
            in_description = False
            compiled_page = stripped.removeprefix(_COMPILED_PAGE_PREFIX).strip()
            continue
        if stripped.startswith(ID_SALT_PREFIX):
            # Issue athenaeum#2517: creation-time id disambiguator — metadata,
            # must not leak into answer_lines, and never recomputed once
            # read (see `_make_id`'s stability contract).
            in_description = False
            id_salt = stripped.removeprefix(ID_SALT_PREFIX).strip()
            continue
        if index == answered_by_at and stripped.startswith(ANSWERED_BY_PREFIX):
            # athenaeum#4194: metadata. The same line anywhere else is part of
            # the answer somebody typed.
            in_description = False
            answered_by = _ANSWERED_BY_RE.match(stripped)
            continue
        if stripped.startswith(NOTED_PREFIX):
            in_description = False
            continue
        if stripped.startswith((REOPENED_PREFIX, ASKED_FROM_PREFIX)):
            in_description = False
            when, _, names = stripped.partition(":")[2].partition(" refused:")
            reopened_at = when.strip()
            refused_answers = tuple(n.strip() for n in names.split(",") if n.strip())
            continue
        if stripped.startswith(SUPERSEDED_ANSWER_PREFIX):
            # athenaeum#4194: history only, never part of the answer.
            in_description = False
            if REWORD_MARK in stripped:
                previous_answer = stripped.removeprefix(SUPERSEDED_ANSWER_PREFIX).strip()
            continue
        if stripped.startswith(PAGES_AS_ASKED_PREFIX):
            in_description = False
            pages_as_asked = stripped.removeprefix(PAGES_AS_ASKED_PREFIX).strip()
            continue
        if stripped.startswith(PAGE_LOCATION_PREFIX):
            in_description = False
            named = stripped.removeprefix(PAGE_LOCATION_PREFIX).split(",")
            page_locations += tuple(n.strip() for n in named if n.strip())
            continue
        if stripped.startswith("**Conflict type**:"):
            in_description = False
            conflict_type = stripped.removeprefix("**Conflict type**:").strip()
            continue
        if stripped.startswith("**Description**:"):
            in_description = True
            description = stripped.removeprefix("**Description**:").strip()
            continue
        if stripped.startswith("**Also affects**:"):
            # Issue athenaeum#157: dedup-merge tag. Comma-separated entity names
            # that share the source-memory pair with this block's primary
            # entity. Recognized as metadata so it does NOT leak into
            # answer_lines (which would forge a phantom user answer).
            in_description = False
            payload = stripped.removeprefix("**Also affects**:").strip()
            also_affects = [name.strip() for name in payload.split(",") if name.strip()]
            continue
        if stripped.startswith("**Fingerprint**:"):
            # Issue athenaeum#198: claim-pair fingerprint metadata. Recognized so it
            # does NOT leak into answer_lines (which would forge a phantom
            # user answer).
            in_description = False
            fingerprint = stripped.removeprefix("**Fingerprint**:").strip()
            continue
        if stripped.startswith(_RAISED_BY_PREFIX):
            # Issue athenaeum#912: provenance marker distinguishing an agent-raised
            # block (`raise_decision` MCP tool) from a detector-raised one.
            # Recognized as metadata for the same reason as **Fingerprint**:
            # above — it must not leak into answer_lines as a phantom answer.
            in_description = False
            raised_by = stripped.removeprefix(_RAISED_BY_PREFIX).strip()
            continue
        if stripped.startswith(ANSWERED_AT_PREFIX):
            # Issue athenaeum#1990: resolution timestamp — metadata, must not
            # leak into answer_lines as a phantom answer line.
            in_description = False
            answered_at = stripped.removeprefix(ANSWERED_AT_PREFIX).strip()
            continue
        if _match_confirmation_key(stripped):
            in_description = False
            continue
        if in_description:
            # Continuation: consume into description until we hit a terminator.
            # Blank line or another ``**Key**:`` tag closes the window.
            if stripped == "" or stripped.startswith("**"):
                in_description = False
                # A blank line is a pure terminator — drop it and move on.
                if stripped == "":
                    continue
                # A new **Key**: line — fall through to the key dispatchers above
                # by handling it here (the only other recognized key is
                # **Conflict type**, already handled). For unknown keys, treat
                # the line as answer body.
                if stripped.startswith("**Conflict type**:"):
                    conflict_type = stripped.removeprefix("**Conflict type**:").strip()
                    continue
                if stripped.startswith("**Also affects**:"):
                    payload = stripped.removeprefix("**Also affects**:").strip()
                    also_affects = [
                        name.strip() for name in payload.split(",") if name.strip()
                    ]
                    continue
                if stripped.startswith("**Fingerprint**:"):
                    fingerprint = stripped.removeprefix("**Fingerprint**:").strip()
                    continue
                if stripped.startswith(_RAISED_BY_PREFIX):
                    raised_by = stripped.removeprefix(_RAISED_BY_PREFIX).strip()
                    continue
                if stripped.startswith(ANSWERED_AT_PREFIX):
                    answered_at = stripped.removeprefix(ANSWERED_AT_PREFIX).strip()
                    continue
                if stripped.startswith(_COMPILED_PAGE_PREFIX):
                    compiled_page = stripped.removeprefix(_COMPILED_PAGE_PREFIX).strip()
                    continue
                if stripped.startswith(ID_SALT_PREFIX):
                    id_salt = stripped.removeprefix(ID_SALT_PREFIX).strip()
                    continue
                if _match_confirmation_key(stripped):
                    continue
                # Unknown **Key**: — treat as answer body.
                answer_lines.append(raw_line)
                continue
            # Plain continuation line: append, preserving raw formatting.
            description = (description + "\n" + raw_line).lstrip("\n")
            continue
        # Otherwise: treat as part of the user's answer body.
        answer_lines.append(raw_line)

    # Trim leading/trailing blank lines and rules from the answer body.
    while answer_lines and answer_lines[0].strip() in ("", "---"):
        answer_lines.pop(0)
    while answer_lines and answer_lines[-1].strip() in ("", "---"):
        answer_lines.pop()

    parsed = PendingQuestion(
        id=kept_id or _make_id(lines[0], question, id_salt),
        entity=_unescape_entity(header_match.group("entity")),
        source=header_match.group("ref"),
        question=question,
        conflict_type=conflict_type,
        description=description,
        created_at=header_match.group("date"),
        answered=answered,
        answer_lines=answer_lines,
        raw_block=block_text,
        fingerprint=fingerprint,
        also_affects=also_affects,
        raised_by=raised_by,
        answered_at=answered_at,
        reopened_at=reopened_at,
        refused_answers=refused_answers,
        pages_as_asked=pages_as_asked,
        page_locations=page_locations,
        previous_answer=previous_answer,
        decision_kind=confirmation_fields.get("decision_kind", "question"),
        raiser=confirmation_fields.get("raiser", ""),
        repo=confirmation_fields.get("repo", ""),
        issue_ref=confirmation_fields.get("issue_ref", ""),
        narrowed_scope=confirmation_fields.get("narrowed_scope", ""),
        implemented_behavior=confirmation_fields.get("implemented_behavior", ""),
        alternative=confirmation_fields.get("alternative", ""),
        raised_at=confirmation_fields.get("raised_at", ""),
        observation="\n".join(observation_lines).strip("\n"),
        conflicting_claims="\n".join(conflicting_claims_lines).strip("\n"),
        compiled_page=compiled_page,
        id_salt=id_salt,
    )
    # A line that does not match the answer beneath it names nobody: the
    # answerer is whoever rewrote it.
    if answered_by and answered_by.group("digest") == answer_digest(parsed):
        parsed.answered_by_agent = answered_by.group("agent") or ""
        parsed.answerer_unknown = bool(answered_by.group("unknown"))
    return parsed


def parse_pending_questions(pending_path: Path) -> list[PendingQuestion]:
    """Parse ``_pending_questions.md`` into :class:`PendingQuestion` objects.

    Malformed blocks are logged and skipped — a corrupt single block cannot
    poison the rest of the file.
    """
    with reading(str(pending_path)):
        text = read_text(pending_path)
        return [] if text is None else parse_pending_questions_text(text)


def parse_pending_questions_text(text: str) -> list[PendingQuestion]:
    """:func:`parse_pending_questions` for a caller that already holds the text."""
    parsed = _parsed_blocks(text)
    return [pq for b in split_question_blocks(text) if (pq := parsed[b]) is not None]


def block_digest(raw_block: str) -> str:
    """What identifies a block as it now reads, for a pass to remember it by."""
    return hashlib.sha256(raw_block.strip().encode("utf-8")).hexdigest()[:16]


def held_reason(pq: PendingQuestion) -> str | None:
    """Why *pq*'s recorded answer was held, or ``None`` when it is not held.

    Read from the ``**Write-back**: held`` line, which stays until the answer is
    applied or the line is edited to ``waived`` (athenaeum#4195).
    """
    match = WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
    if not pq.answered or match is None or match.group("state").lower() != "held":
        return None
    line = outside_fences(pq.raw_block)[match.start("state") :].split("\n", 1)[0]
    return line.partition("held")[2].strip(" \u2014-")


def render_archive_block(
    pq: PendingQuestion, archived_at: str, *, status_line: str | None = None
) -> str:
    """Render an archive entry for an answered block.

    Includes the original raw block verbatim plus a trailer noting when the
    answer was ingested. Newest-first is handled by the caller.

    Issue athenaeum#1804: *status_line*, when given, is inserted between the raw
    block and the ``**Archived**:`` trailer — used to stamp a no-write-back
    class (field-correction / schema-amendment) so the archive entry itself
    records that no source edit was attempted. Keyword-only; defaults to
    ``None`` so every existing caller renders byte-identically.
    """
    stamp = f"{status_line}\n\n" if status_line else ""
    return f"{pq.raw_block}\n\n" f"{stamp}" f"**Archived**: {archived_at}\n"

# Issue athenaeum#1850: the closed ratify/reject answer grammar for a
# field-correction question — deliberately NOT added to _VERDICT_TOKENS,
# which drives _writeback_source's enact/annotate machinery for the
# unrelated "source" write-back class. See parse_correction_answer.
RATIFY_TOKENS: frozenset[str] = frozenset(
    ("ratify", "ratified", "approve", "approved", "accept", "apply", "yes")
)
REJECT_TOKENS: frozenset[str] = frozenset(
    ("reject", "rejected", "decline", "deny", "no")
)

# ``**Member paths**: a, b`` — explicit source paths carried on the block.
MEMBER_PATHS_RE = re.compile(
    r"^\s*\*\*Member paths\*\*:\s*(?P<payload>.+)$", re.MULTILINE
)
# ``Members involved: a, b`` — the detector's source-attribution line on
# auto-memory contradiction blocks (issue athenaeum#210 follow-up). The refs are
# relative to the configured intake roots (default ``raw/auto-memory``), and
# the block's ``source:`` header points at a compiled wiki page rather than
# the raw memory — so this line is the only handle on the true source files.
MEMBERS_INVOLVED_RE = re.compile(
    r"^\s*Members involved:\s*(?P<payload>.+)$", re.MULTILINE
)
# ``Passage A: <text>`` / ``Passage 1: <text>`` inside the description.
_PASSAGE_RE = re.compile(r"^\s*Passage\s+\S+:\s*(?P<text>.+)$", re.MULTILINE)

# ``**Write-back**: held`` / ``**Write-back**: waived`` / ``**Write-back**:
# none`` — the stamp this module (issue athenaeum#1804) appends to a block whose
# write-back was held or skipped. Only the leading status token is captured;
# the rest of the line is free text (refs, a timestamp, a class name).
WRITEBACK_STATUS_RE = re.compile(
    r"^\s*\*\*Write-back\*\*:\s*(?P<state>\S+)", re.MULTILINE
)

# Issue athenaeum#2518: a `duplicate`-verdict FOLD question
# (`athenaeum.verdict_effects._apply_duplicate`) is raised with
# `raw_ref=f"comparator:{pair_key}"` -- a ref that never resolves to a file,
# by construction (it names a comparator PAIR, not a source memory). Routing
# it through `_writeback_source` is exactly athenaeum#1804's bug for this one
# block shape: every answer held forever, nothing ever folded. `duplicate`
# is used for no other escalation (verified: it is the only
# `conflict_type="duplicate"` call site in verdict_effects.py), so
# classifying on it alone is unambiguous. See `_writeback_class` and the
# `"fold"` branch in `ingest_answers` below -- the actual apply (via
# `athenaeum.pending_merges`) is injected by the caller as `fold_applier`
# (`_cmd_pending._resolve_fold_question`), never imported here: that edge
# would create an `answers` <-> `pending_merges` import cycle
# (`pending_merges` already imports from `answers` at module load; see
# `tests/test_import_graph_acyclic.py`, `ALLOWED_SCCS = []`).
FOLD_CONFLICT_TYPE = "duplicate"


def answer_body(pq: PendingQuestion) -> str:
    """Return ``pq``'s answer text with block-metadata lines stripped.

    Lifted out of :func:`_writeback_source` (issue athenaeum#1804) so
    :func:`ingest_answers` can classify a block (empty vs. non-empty answer)
    with the exact same filtering the write-back path uses. ``**Member
    paths**:``, ``Members involved:``, and ``Passage N:`` lines are block
    metadata the parser routes into ``answer_lines`` (none of them are
    recognized keys); the ``**Write-back**:`` stamp line this module appends
    is metadata too, added athenaeum#1804 — none of the four may masquerade as
    part of the user's answer.
    """
    return "\n".join(
        UNESCAPE_RE.sub(r"\1", line)
        for line in pq.answer_lines
        if not MEMBER_PATHS_RE.match(line)
        and not MEMBERS_INVOLVED_RE.match(line)
        and not _PASSAGE_RE.match(line)
        and not WRITEBACK_STATUS_RE.match(line)
    ).strip()


def first_answer_token(answer_body: str) -> str | None:
    """The lowercased leading token of *answer_body*'s first non-blank line.

    Split at the first ``:`` then at whitespace, one trailing ``.``/``!``
    stripped. ``None`` for an empty body, and for a first line with no token
    before its first ``:`` (e.g. an answer starting ``:thumbsup:``) -- which
    used to raise ``IndexError`` and abort the whole ``ingest_answers`` run.
    """
    for line in answer_body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        words = stripped.split(":", 1)[0].split()
        if not words:
            return None
        return words[0].strip().lower().rstrip(".!")
    return None


def ratify_or_reject(answer_body: str) -> str | None:
    """``"ratify"``, ``"reject"`` or ``None``: the closed grammar of *answer_body*."""
    token = first_answer_token(answer_body)
    if token in RATIFY_TOKENS:
        return "ratify"
    if token in REJECT_TOKENS:
        return "reject"
    return None


SUPERSEDED_ANSWER_PREFIX = "**Superseded answer**:"


def note_refused_answer(pending_path: Path, question_id: str, name: str) -> None:
    """Record on an open block that the answer file *name* was refused.

    It is reported once: a recorded name is skipped without a report.
    """
    text, version = read_versioned(pending_path)
    if text is None:
        return
    for pq in parse_pending_questions(pending_path):
        if pq.id != question_id or pq.answered or not pq.reopened_at:
            continue
        refused = ", ".join(sorted({*pq.refused_answers, name}))
        lines = [
            f"{line.partition(' refused:')[0]} refused: {refused}"
            if line.startswith((REOPENED_PREFIX, ASKED_FROM_PREFIX))
            else line
            for line in pq.raw_block.split("\n")
        ]
        try:
            write_text(
                pending_path,
                text.replace(pq.raw_block.rstrip("\n"), "\n".join(lines).rstrip("\n")),
                expect=version,
            )
        except storage.ConflictError:
            pass  # changed meanwhile: it is reported again next pass
        return


#: In the note of a question put again because its answer was not in the accepted
#: words; a second such answer is held instead (athenaeum#4242).
REWORD_MARK = "not one of the accepted words"


# ---------------------------------------------------------------------------
# MCP-facing helpers
# ---------------------------------------------------------------------------


#: So many characters of different notes one question for the owner shows. More of them are
#: the next question, so that none is ever cut or left out.
JOINED_NOTES_CHARS = 40_000


def address_not_looked_up(pq: PendingQuestion) -> bool:
    """Whether *pq* is about an address whose note waits (:mod:`athenaeum.note_rights`), or
    about a request not to be emailed."""
    return is_about_an_address(pq.conflict_type, pq.question)


def says_the_same(pq: PendingQuestion) -> tuple[str, ...] | None:
    """What two questions about an address nobody looked up share when their notes are equal;
    ``None`` for every other question."""
    if not address_not_looked_up(pq):
        return None
    return pq.question.partition(NOT_LOOKED_UP)[0], note_text(pq.observation)


def asks_the_same(pq: PendingQuestion) -> tuple[str, ...] | None:
    """What a question about an address nobody looked up has in common with others like it;
    ``None`` for every other question.

    Requests not to email one address are one question, which shows every different note.
    Any other statement is one with an equal note only, and so is a request that is answered
    with names: its question has the number of the addresses, not which they are. What its
    frontmatter says, such as the session, does not count there.
    """
    same = says_the_same(pq)
    if same is None or not same[0].startswith(OPT_OUT):
        return same
    return (same[0], note_body(same[1])) if answered_by_name(same[0]) else same[:1]


def asked_together(questions: Iterable[PendingQuestion]) -> dict[str, list[PendingQuestion]]:
    """For the owner's listings: by the id of each question :func:`asks_the_same` knows, all
    those listed as one with it. The first of them is the one that is listed."""
    groups: dict[tuple[bool, tuple[str, ...]], list[PendingQuestion]] = {}
    texts: dict[int, set[str]] = {}  # of the group that is being filled, by its identity
    size: dict[int, int] = {}
    found: dict[str, list[PendingQuestion]] = {}
    for pq in questions:
        same = asks_the_same(pq)
        if same is None:
            continue
        key = (pq.answered, same)
        group = groups.setdefault(key, [])
        text = note_text(pq.observation)
        more = 0 if text in texts.get(id(group), ()) else len(text)
        if group and size[id(group)] + more > JOINED_NOTES_CHARS:
            group, more = [], len(text)
            groups[key] = group
        texts.setdefault(id(group), set()).add(text)
        size[id(group)] = size.get(id(group), 0) + more
        group.append(pq)
        found[pq.id] = group
    return found


def different_notes(group: Iterable[PendingQuestion]) -> list[str]:
    """The notes the questions of *group* keep, each text once."""
    return list(dict.fromkeys(note_text(pq.observation) for pq in group))


def question_for_all(group: list[PendingQuestion]) -> str:
    """The question of *group* as it is listed: it says so when any of the notes has other text."""
    question = group[0].question
    if OTHER_TEXT in question or not any(OTHER_TEXT in pq.question for pq in group):
        return question
    return f"{question} {OTHER_TEXT}."


def list_unanswered(
    pending_path: Path,
    *,
    offset: int = 0,
    limit: int | None = None,
    shows: Callable[[PendingQuestion], bool] | None = None,
    joined: bool = False,
) -> list[dict]:
    """Return unanswered pending questions as dicts suitable for MCP output.

    With *joined* several notes that ask the same are one item, whose ``asked_by_notes``
    says how many and whose ``notes`` has each different text (:func:`asked_together`).

    *shows* leaves out each question it answers false for, before the slice; ``None``
    (every caller but the server) lists them all.

    Each dict has: ``id``, ``entity``, ``source``, ``question``,
    ``conflict_type``, ``description``, ``created_at``.

    Issue athenaeum#1431: ``offset``/``limit`` page over the result. The
    slice is applied AFTER the ``answered`` filtering above, so
    a page contains exactly the unanswered items —
    never a raw slice of the unfiltered file that then gets filtered down to
    fewer items than the caller asked for. ``offset`` defaults to ``0`` and
    is clamped to ``0`` if negative. ``limit`` defaults to ``None``, which
    means UNBOUNDED — this is deliberate and load-bearing: it preserves the
    existing behavior byte-for-byte for every direct caller (notably the
    ``athenaeum decisions`` CLI, whose ``_counts()`` helper must see every
    item — see ``src/athenaeum/_cmd_decisions.py``). A ``limit`` of ``0`` or
    a negative number is likewise treated as unbounded rather than yielding
    an empty page. Ordering is the file's block order, which is stable for a
    static backing file — consecutive pages neither duplicate nor skip items.
    """
    waiting = [
        pq
        for pq in parse_pending_questions(pending_path)
        if not pq.answered and (shows is None or shows(pq))
    ]
    together = asked_together(waiting) if joined else {}
    items = [
        {
            "id": pq.id,
            "entity": pq.entity,
            "source": pq.source,
            "question": question_for_all(together.get(pq.id, [pq])),
            "conflict_type": pq.conflict_type,
            "description": pq.description,
            "created_at": pq.created_at,
            # Issue athenaeum#912: "" for a detector-raised (tier4_escalate) block,
            # "agent" for one filed via `raise_pending_question` /
            # ``raise_decision``. Additive field — existing callers that
            # don't look at it are unaffected.
            "raised_by": pq.raised_by,
            # Not of a question about a withheld value: anyone who can write the synced file
            # could add one, and its words are not checked (athenaeum#4000).
            **(
                {"previous_answer": pq.previous_answer}
                if pq.previous_answer and not pq.conflict_type.startswith("privacy-")
                else {}
            ),
            **(
                {"asked_by_notes": len(group), "notes": different_notes(group)}
                if len(group := together.get(pq.id, [pq])) > 1
                else {}
            ),
        }
        for pq in waiting
        if together.get(pq.id, [pq])[0] is pq
    ]

    return paginate(items, offset=offset, limit=limit)["items"]


# ---------------------------------------------------------------------------
# Raise path (issue athenaeum#912): agent-side INSERT into the pending-decisions
# queue. Every prior write to `_pending_questions.md` originated from
# athenaeum's own detectors (`tier4_escalate`, above); there was no way for an
# agent that discovers something needing a human decision to file it here.
# The real harm this closes: during a 2026-08-06 contact-sync fix, a
# delegated agent flagged "I narrowed this to scalar fields — flag it if you
# meant the stricter reading" in free-form prose to its orchestrator. The
# orchestrator folded that flag into a summary next to an unrelated
# question; the human answered the other one, and the flag — never given a
# forcing function or persistent state — silently evaporated when the
# session ended.
#
# Design: the file-backed `_pending_questions.md` sidecar is exactly why a
# detector-raised item survives the session that created it — so an
# agent-raised item is appended through the SAME sidecar, in the SAME block
# grammar `tier4_escalate` writes, rather than inventing a second, parallel
# queue (which the issue itself notes "reproduces the original problem one
# level up"). The only new thing on disk is the optional ``**Raised by**:``
# provenance line (see `_RAISED_BY_PREFIX` above) — everything else
# (`list_pending_questions`, `list_pending_decisions`, `resolve_question`,
# `ingest_answers`) already knows how to read and resolve this exact block
# shape with zero special-casing.
# ---------------------------------------------------------------------------


#: Fields required on ``kind="confirmation"``, in the order they are
#: validated (issue athenaeum#1290) — the AC's own enumeration order
#: ("raiser, repo, issue/PR, the narrowed scope, the implemented behaviour,
#: the alternative"). Maps the ``raise_pending_question`` / ``raise_decision``
#: keyword name to the human-readable label used in a validation message.
_REQUIRED_CONFIRMATION_FIELDS: tuple[tuple[str, str], ...] = (
    ("raiser", "raiser"),
    ("repo", "repo"),
    ("issue_ref", "issue/PR"),
    ("narrowed_scope", "narrowed scope"),
    ("implemented_behavior", "implemented behaviour"),
    ("alternative", "alternative"),
)


def default_confirmation_question(
    *,
    repo: str,
    issue_ref: str,
    implemented_behavior: str,
    alternative: str,
) -> str:
    """Auto-phrase a confirmation's checkbox question from its structured fields.

    Issue athenaeum#1290: ``question``/``context`` are not among the AC's
    required confirmation fields (only raiser/repo/issue_ref/narrowed_scope/
    implemented_behavior/alternative/timestamp are) — but the block grammar
    (shared with plain questions) needs SOME checkbox text and description.
    Used by :func:`raise_pending_question` whenever a confirmation raise
    omits ``question`` — so a caller across the MCP tool AND the CLI can
    supply just the structured fields and get a sensibly-phrased block for
    free, mirroring how :func:`athenaeum.decisions._merge_question` phrases
    a merge proposal from its own structured fields.
    """
    return (
        f'Confirm: implemented "{implemented_behavior}" instead of '
        f'"{alternative}" on {repo}#{issue_ref}?'
    )


def default_confirmation_context(
    *,
    raiser: str,
    repo: str,
    issue_ref: str,
    narrowed_scope: str,
    implemented_behavior: str,
    alternative: str,
) -> str:
    """Auto-phrase a confirmation's standalone context from its structured fields.

    See :func:`default_confirmation_question` — same rationale, for the
    ``**Description**:`` field instead of the checkbox line.
    """
    return (
        f"Raised by {raiser} on {repo}#{issue_ref}. Narrowed scope: "
        f"{narrowed_scope}. Implemented instead: {implemented_behavior}. "
        f"Alternative not taken: {alternative}."
    )


def _entity_words(entity: str) -> str:
    """*entity* for a block's header. The same escaping tier4_escalate applies to one, so an
    entity containing a literal `"` or `\\` round-trips through the header grammar
    (:data:`_HEADER_RE`) instead of corrupting it."""
    return one_line(entity).replace("\\", "\\\\").replace('"', '\\"')


#: The source of a question somebody raised with ``raise_decision``.
AGENT_RAISED = "agent-raised"


def engine_text(pq: PendingQuestion) -> str:
    """The description of *pq* where the engine wrote it, else ``""``.

    An id in it leads to another item. In the text of whoever called ``raise_decision`` it
    leads nowhere.
    """
    return "" if pq.source == AGENT_RAISED else pq.description or ""


def raise_pending_question(
    pending_path: Path,
    question: str,
    context: str,
    *,
    entity: str = "",
    source: str = "",
    now: datetime | None = None,
    fingerprint: str = "",
    kind: str = "question",
    raiser: str = "",
    repo: str = "",
    issue_ref: str = "",
    narrowed_scope: str = "",
    implemented_behavior: str = "",
    alternative: str = "",
    conflict_type: str = "",
) -> dict:
    """Append a NEW agent-raised block to ``_pending_questions.md`` (athenaeum#912).

    Unlike every other writer of this file (:func:`tier4_escalate`, the sole
    detector-side writer), this is called directly from the ``raise_decision``
    MCP tool at agent request — so, unlike a detector item, there is no
    upstream claim-pair or contradiction to describe. ``context`` fills that
    role: it becomes the block's ``**Description**:`` field, which is exactly
    what a human reading ``list_pending_decisions`` on a LATER, DIFFERENT
    session sees — the whole point is that the item must be answerable
    without the originating session ever having existed. Validation refuses
    to accept a raise with no context for that reason: a question with no
    standalone context reproduces the "flag with no forcing function" failure
    this issue exists to close, just moved one layer down.

    Args:
        pending_path: Path to ``_pending_questions.md``.
        question: The question a human should answer. Rejected if empty or
            all-whitespace — UNLESS ``kind="confirmation"``, where an empty
            value is auto-phrased from ``implemented_behavior``/
            ``alternative``/``repo``/``issue_ref`` (issue athenaeum#1290:
            ``question`` is not one of a confirmation's required fields).
        context: Standalone context — what a human needs to answer this
            WITHOUT the originating session. Rejected if empty or
            all-whitespace; there is no default, deliberately (see above) —
            UNLESS ``kind="confirmation"``, same auto-phrasing exception as
            ``question``.
        entity: Optional short human-readable label for the header's
            ``Entity: "..."`` field. Defaults to a generic
            ``"(agent-raised decision)"`` when omitted (``kind="question"``)
            or ``"(confirmation: <repo>#<issue_ref>)"`` (``kind=
            "confirmation"``) — this is cosmetic only; the machine-readable
            provenance signal is the ``**Raised by**:`` line, not this
            label.
        source: Optional free-text provenance ref for the header's
            ``(from ...)`` field (mirrors a detector item's originating raw
            file). Defaults to the literal ``"agent-raised"`` when omitted.
            This is cosmetic provenance; it does not gate who sees the item.
        now: Injectable clock for tests. Defaults to the real UTC time.
        kind: ``"question"`` (default, unchanged behaviour) or
            ``"confirmation"`` (issue athenaeum#1290) — an agent-raised
            "implemented X without Y, confirm?" flag. On ``"confirmation"``
            every one of ``raiser``/``repo``/``issue_ref``/``narrowed_scope``/
            ``implemented_behavior``/``alternative`` below is REQUIRED (each
            rejected if empty/all-whitespace, same fail-closed posture as
            ``question``/``context`` above); an unrecognized ``kind`` is
            rejected too. Ignored (no validation, nothing written) when
            ``kind="question"`` — passing them is simply a no-op, so an
            existing ``kind="question"`` caller is entirely unaffected by
            this parameter's existence.
        raiser: Who/what narrowed scope (an agent name, a lane id, ...).
            Confirmation-only.
        repo: The ``owner/repo`` the narrowing happened in. Confirmation-only.
        issue_ref: The issue or PR number/reference the narrowing relates to.
            Confirmation-only.
        narrowed_scope: What was narrowed — the scope the agent DIDN'T cover.
            Confirmation-only.
        implemented_behavior: What the agent actually built instead.
            Confirmation-only.
        alternative: The road not taken — what a human might have wanted
            instead. Confirmation-only.
        conflict_type: What kind of question it is, for one whose answer athenaeum itself
            applies (athenaeum#4000). Never taken from a client: ``raise_decision`` does
            not offer it.

    Returns:
        A dict with ``ok`` (bool), ``error_code`` (``"invalid_question"`` |
        ``"missing_context"`` | ``"invalid_kind"`` |
        ``"missing_confirmation_field"`` | ``None``), ``message`` (str),
        ``decision_id`` (the id ``list_pending_questions`` /
        ``resolve_question`` will use for this item, computed the same way
        :func:`_make_id` computes it for any other block — ``None`` on
        failure), and ``raw_block`` (the rendered block text, ``None`` on
        failure). Never raises — every failure mode is a structured
        refusal, matching every other mutating MCP-facing helper in this
        module. (The legacy ``block`` / ``error`` aliases this dict used to
        carry for ``raw_block`` / ``message``-on-failure, mirroring
        :func:`resolve_by_id`, were removed in athenaeum#2460.)
    """
    if kind not in ("question", "confirmation"):
        msg = f'kind must be "question" or "confirmation", got {kind!r}'
        return {
            "ok": False,
            "error_code": "invalid_kind",
            "message": msg,
            "decision_id": None,
            "raw_block": None,
        }

    confirmation_values = {
        "raiser": raiser,
        "repo": repo,
        "issue_ref": issue_ref,
        "narrowed_scope": narrowed_scope,
        "implemented_behavior": implemented_behavior,
        "alternative": alternative,
    }
    if kind == "confirmation":
        for field_name, label in _REQUIRED_CONFIRMATION_FIELDS:
            if not confirmation_values[field_name].strip():
                msg = (
                    f"{label} must be non-empty for a confirmation raise "
                    "(issue athenaeum#1290) — every one of raiser/repo/"
                    "issue_ref/narrowed_scope/implemented_behavior/"
                    "alternative is required so a human reading this on a "
                    "LATER, DIFFERENT session has everything needed to "
                    "confirm without the originating session"
                )
                return {
                    "ok": False,
                    "error_code": "missing_confirmation_field",
                    "message": msg,
                    "decision_id": None,
                    "raw_block": None,
                }

    q = question.strip()
    ctx_arg = context.strip()
    if kind == "confirmation":
        # Issue athenaeum#1290: question/context are NOT among the AC's
        # required confirmation fields — auto-phrase them from the
        # structured fields (already validated non-empty above) rather than
        # forcing a caller to restate the same story twice.
        if not q:
            q = default_confirmation_question(
                repo=repo,
                issue_ref=issue_ref,
                implemented_behavior=implemented_behavior,
                alternative=alternative,
            )
        if not ctx_arg:
            ctx_arg = default_confirmation_context(
                raiser=raiser,
                repo=repo,
                issue_ref=issue_ref,
                narrowed_scope=narrowed_scope,
                implemented_behavior=implemented_behavior,
                alternative=alternative,
            )

    if not q:
        msg = "question must be non-empty"
        return {
            "ok": False,
            "error_code": "invalid_question",
            "message": msg,
            "decision_id": None,
            "raw_block": None,
        }
    ctx = ctx_arg
    if not ctx:
        msg = (
            "context must be non-empty — a human answering this on a later, "
            "different session needs standalone context; a contextless raise "
            "is never accepted (issue athenaeum#912)"
        )
        return {
            "ok": False,
            "error_code": "missing_context",
            "message": msg,
            "decision_id": None,
            "raw_block": None,
        }

    when = now or datetime.now(timezone.utc)
    created_at = when.strftime("%Y-%m-%d")
    if kind == "confirmation":
        default_entity = f"(confirmation: {repo.strip()}#{issue_ref.strip()})"
    else:
        default_entity = "(agent-raised decision)"
    ent = entity.strip() or default_entity
    ref = source.strip() or AGENT_RAISED
    header = f'## [{created_at}] Entity: "{_entity_words(ent)}" (from {one_line(ref)})'

    for _attempt in range(RMW_ATTEMPTS):
        existing_text_raw, existing_version = read_versioned(pending_path)
        existing_text = existing_text_raw or ""
        # Issue athenaeum#2517: ids already in THIS file, so the fresh id minted
        # below for a brand-new block cannot collide with one already on disk.
        existing_ids = {
            pq.id
            for b in split_question_blocks(existing_text)
            if (pq := parse_block(b, quiet=True)) is not None
        }
        # The salt is derived from `ctx` (the block's own context/description
        # text), so two calls with identical args and no on-disk collision mint
        # the identical id — see
        # test_plain_question_kind_is_byte_for_byte_unchanged, which relies on
        # exactly that determinism.
        id_salt, decision_id = mint_unique_block_id(header, q, ctx, existing_ids)

        lines = [
            header,
            f"- [ ] {one_line(q)}",
            "",
            *([f"**Conflict type**: {one_line(conflict_type)}"] if conflict_type else []),
            f"**Description**: {escape_block_text(ctx)}",
        ]
        if kind == "confirmation":
            raised_at_iso = now_iso(when)
            lines += [
                f"{_DECISION_KIND_PREFIX} {_DECISION_KIND_CONFIRMATION}",
                f"{_RAISER_PREFIX} {one_line(raiser.strip())}",
                f"{_REPO_PREFIX} {one_line(repo.strip())}",
                f"{_ISSUE_REF_PREFIX} {one_line(issue_ref.strip())}",
                f"{_NARROWED_SCOPE_PREFIX} {one_line(narrowed_scope.strip())}",
                f"{_IMPLEMENTED_BEHAVIOR_PREFIX} {one_line(implemented_behavior.strip())}",
                f"{_ALTERNATIVE_PREFIX} {one_line(alternative.strip())}",
                f"{_RAISED_AT_PREFIX} {raised_at_iso}",
            ]
        if fingerprint:
            lines += ["", f"**Fingerprint**: {one_line(fingerprint)}"]
        lines.append(f"{ID_SALT_PREFIX} {id_salt}")
        lines.append(f"{_RAISED_BY_PREFIX} {_RAISED_BY_AGENT}")
        block = ("\n".join(lines)).rstrip() + "\n"

        if existing_text.strip():
            new_content = existing_text.rstrip() + "\n\n---\n\n" + block
        else:
            new_content = "# Pending Questions\n\n" + block
        try:
            write_text(pending_path, new_content, expect=existing_version)
        except storage.ConflictError:
            continue  # the file changed since it was read: re-read, re-mint the id, re-plan
        break
    else:
        raise storage.ConflictError(f"{pending_path} kept changing; the question was not raised")

    log.info(
        "raise_pending_question: appended agent-raised block id=%s to %s",
        decision_id,
        pending_path,
    )
    return {
        "ok": True,
        "error_code": None,
        "message": "ok",
        "decision_id": decision_id,
        "raw_block": block,
    }


#: In the text of a question that got another id when it was reworded: the one it had.
FORMER_ID_RE = re.compile(r"\(its id was ([0-9a-f]+) before\)")


def id_not_found(question_id: str, questions: Iterable[PendingQuestion]) -> str:
    """The message for *question_id*, with the id it has now when it got another one."""
    now = next(
        (q.id for q in questions if question_id in FORMER_ID_RE.findall(q.description)), None
    )
    moved = f"; it is {now} now, because its page changed. Read it again" if now else ""
    return f"question id not found: {question_id}{moved}"


def question_as_read(question: str, context: str, entity: str) -> tuple[str, str, str]:
    """*question*, *context* and *entity* as :func:`parse_block` gives them for a block that
    was written with them, to compare one with what this machine would write (athenaeum#4000)."""
    block = (
        f'## [2000-01-01] Entity: "{_entity_words(entity)}" (from x)\n'
        f"- [ ] {one_line(question)}\n\n"
        f"**Description**: {escape_block_text(context)}\n\n**Fingerprint**: x\n"
    )
    read = _parse_block_text(block, quiet=True)
    assert read is not None
    return read.question, read.description, read.entity


def reword_open_question(
    pending_path: Path, question_id: str, *, question: str, context: str, entity: str
) -> bool:
    """Give the open question *question_id* another text, and its heading another *entity*;
    ``False`` when it is not open.

    For a question whose subject grew or moved (athenaeum#4000). An answer to the old text is
    ``stale`` then, because the fingerprint of an item covers its text. A new *question* also
    gives a new id.
    """
    for _attempt in range(RMW_ATTEMPTS):
        text, version = read_versioned(pending_path)
        if text is None:
            return False
        parts: list[str] = []
        found = False
        for block in split_question_blocks(text):
            pq = parse_block(block, quiet=True)
            if pq is None or pq.id != question_id:
                parts.append(block if pq is None else pq.raw_block)
                continue
            head, mark, rest = pq.raw_block.partition("**Description**: ")
            _, end, tail = rest.partition("\n\n**Fingerprint**:")
            box = f"- [ ] {pq.question}"
            if pq.answered or not mark or not end or box not in head:
                return False
            head = head.replace(box, f"- [ ] {one_line(question)}", 1)
            named = f'Entity: "{_entity_words(pq.entity)}"'
            head = head.replace(named, f'Entity: "{_entity_words(entity)}"', 1)
            parts.append(f"{head}{mark}{escape_block_text(context)}{end}{tail}")
            found = True
        if not found:
            return False
        try:
            body = join_question_blocks(["# Pending Questions", *parts])
            write_text(pending_path, body, expect=version)
            return True
        except storage.ConflictError:
            continue
    return False


def resolve_by_id(
    pending_path: Path,
    question_id: str,
    answer: str,
    *,
    answered_at: str | None = None,
    agent: str = "",
    unidentified: bool = False,
    for_all_shown: bool = False,
) -> dict:
    """Locate a block by id, flip ``[ ]`` -> ``[x]``, append the answer body. The open ones
    with an equal note (:func:`says_the_same`) get the answer too. With *for_all_shown*, for
    an answer that names what its author was shown, all that were listed with it do
    (:func:`asked_together`).

    *agent* is the id of the agent answering, when one is (athenaeum#4194);
    the block then records it. *unidentified* records an answerer that said it
    was neither a person nor an agent.

    Does NOT archive — archival happens on the next ``ingest_answers`` run
    so the write path stays small.

    Returns a dict shaped for machine inspection:

    - ``ok`` (bool): true on success, false on any error.
    - ``error_code`` (str | None): one of ``id_not_found``,
      ``already_answered``, ``file_missing``, ``invalid_answer`` when
      ``ok`` is false; ``None`` on success.
    - ``message`` (str): human-readable status / failure text.
    - ``resolved_block`` (str | None): the rewritten block on success;
      ``None`` otherwise.
    - ``not_taken_up`` (list, on success): the ids of the answered questions whose note has
      text the answer does not take up (:data:`athenaeum.note_rights.OTHER_TEXT`).

    (The legacy ``block`` / ``error`` aliases this dict used to carry for
    ``resolved_block`` / ``message``-on-failure were removed in
    athenaeum#2460.)
    """
    for _attempt in range(RMW_ATTEMPTS):
        text, version = read_versioned(pending_path)
        if text is None:
            msg = f"pending questions file not found: {pending_path}"
            return {
                "ok": False,
                "error_code": "file_missing",
                "message": msg,
                "resolved_block": None,
            }

        blocks = split_question_blocks(text)
        if not blocks:
            msg = "no pending question blocks in file"
            return {
                "ok": False,
                "error_code": "id_not_found",
                "message": msg,
                "resolved_block": None,
            }

        new_block_text: str | None = None
        rewritten_blocks: list[str] = []
        parsed = [parse_block(block, block_index=n) for n, block in enumerate(blocks, start=1)]
        open_ones = [pq for pq in parsed if pq is not None and not pq.answered]
        group = asked_together(open_ones).get(question_id, [])
        same = next((says_the_same(pq) for pq in group if pq.id == question_id), None)
        alike = {
            pq.id
            for pq in (group if for_all_shown else open_ones)
            if same is not None and (for_all_shown or says_the_same(pq) == same)
        }

        for block_text, pq in zip(blocks, parsed, strict=True):
            if pq is None:
                rewritten_blocks.append(block_text)
                continue
            # Use ``pq.raw_block`` rather than the raw split text: for a block
            # recovered from a checkbox-less source, ``raw_block`` already
            # carries the synthesized ``- [ ]`` line, so the repair persists in
            # the rewritten file. For normal blocks the two are identical.
            if pq.id != question_id:
                if not pq.answered and pq.id in alike:
                    rewritten_blocks.append(
                        _rewrite_block_as_answered(
                            pq.raw_block,
                            answer,
                            answered_at=answered_at,
                            agent=agent,
                            unidentified=unidentified,
                        )
                    )
                    continue
                rewritten_blocks.append(pq.raw_block)
                continue
            if pq.answered:
                msg = (
                    f"question {question_id} already answered; to change the answer, "
                    f"edit it under that question in {pending_path}"
                )
                return {
                    "ok": False,
                    "error_code": "already_answered",
                    "message": msg,
                    "resolved_block": None,
                }

            updated = _rewrite_block_as_answered(
                pq.raw_block,
                answer,
                answered_at=answered_at,
                agent=agent,
                unidentified=unidentified,
            )
            new_block_text = updated
            rewritten_blocks.append(updated)

        if new_block_text is None:
            msg = id_not_found(question_id, parse_pending_questions_text(text))
            return {
                "ok": False,
                "error_code": "id_not_found",
                "message": msg,
                "resolved_block": None,
            }

        primary_parts = ["# Pending Questions", *rewritten_blocks]
        primary_body = join_question_blocks(primary_parts)
        try:
            write_text(pending_path, primary_body, expect=version)
        except storage.ConflictError:
            continue  # changed since it was read: re-read and look the question up again

        return {
            "ok": True,
            "error_code": None,
            "message": "ok",
            "resolved_block": new_block_text,
            "not_taken_up": [
                pq.id
                for pq in open_ones
                if pq.id in {question_id, *alike} and OTHER_TEXT in pq.question
            ],
        }
    raise storage.ConflictError(f"{pending_path} kept changing; the answer was not recorded")


def _rewrite_block_as_answered(
    block_text: str,
    answer: str,
    *,
    answered_at: str | None = None,
    agent: str = "",
    unidentified: bool = False,
) -> str:
    """Flip the checkbox on ``block_text`` and insert ``answer`` beneath it.

    Preserves all other lines (header, conflict type, description) so the
    archive trail keeps full context. Also appends an ``**Answered at**:``
    line (issue athenaeum#1990) — the decision-time metric's resolution-side
    timestamp, paired with the header's raise date / the confirmation-only
    ``**Raised at**:`` line. ``answered_at`` defaults to the current instant
    (:func:`athenaeum.clock.now_iso`) when not supplied.
    """
    stamp = answered_at or now_iso()
    lines = block_text.splitlines()
    new_lines: list[str] = []
    answer_inserted = False

    for line in lines:
        match = CHECKBOX_RE.match(line)
        if match and not answer_inserted:
            new_lines.append(f"- [x] {match.group('question').strip()}")
            new_lines.append("")
            new_lines.extend(_escaped_answer(answer))
            new_lines.append("")
            new_lines.append(f"{ANSWERED_AT_PREFIX} {stamp}")
            answer_inserted = True
            continue
        new_lines.append(line)

    block = "\n".join(new_lines).rstrip() + "\n"
    if not (agent or unidentified):
        return block
    parsed = parse_block(block, block_index=1)
    if parsed is None:
        return block
    # One line, whatever the id holds.
    who = f"agent:{' '.join(agent.split())}" if agent else "unknown"
    marker = f"{ANSWERED_BY_PREFIX} {who} (answer {answer_digest(parsed)})"
    at = f"\n{ANSWERED_AT_PREFIX} {stamp}\n"
    head, _, tail = block.rpartition(at)
    return f"{head}{at}{marker}\n{tail}"
