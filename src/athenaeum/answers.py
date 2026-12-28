# SPDX-License-Identifier: Apache-2.0
"""Pending-question answer ingestion.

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

Layering: L4 domain/pipeline module, part of the merge/contradiction SCC
(:mod:`athenaeum.merge`, :mod:`athenaeum.resolutions`, :mod:`athenaeum.tiers`).
May import L3 services freely (``filestore``, ``fingerprint``, etc.). Calls
into :mod:`athenaeum.resolutions` (e.g. for freetext-edit proposals) are
DEFERRED (function-local) imports to break the SCC's import cycle — this is
intentional cross-module wiring, not something to "fix" by hoisting to the
top of the file.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from athenaeum.corrections import PointerMemo
    from athenaeum.entity_index_cache import PageMemo
    from athenaeum.models import EntityIndex, TokenUsage
    from athenaeum.pii_attribution import PageScans
    from athenaeum.provider import LLMBackend

from athenaeum import storage
from athenaeum.answer_targets import Places
from athenaeum.answers_closed import record_closed_answer
from athenaeum.clock import now_iso
from athenaeum.fingerprint import (
    _member_key_str,
    _pair_text_from_passages,
    extract_passages,
    normalize_side,
    record_resolution,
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
_RMW_ATTEMPTS = 5

#: How many ``-N`` suffixes a colliding answer note name tries before giving up.
_MAX_ANSWER_NAME_ATTEMPTS = 1000

#: What a read of a file that is gone or unreadable can raise (``OSError`` on
#: the old direct reads; the storage layer adds a refusal and a bad-name error).
_READ_ERRORS = (OSError, local.LocalRefusal, storage.BackendKeyError)


def _files_of(path: Path):
    """The files door of the directory view over *path*'s parent directory."""
    return storage.dir_view(path.parent).files


def _read_text(path: Path) -> str | None:
    """The UTF-8 text of *path*, or ``None`` when there is no such file."""
    data = _files_of(path).read(path.name)
    return None if data is None else data.decode("utf-8")


def _read_versioned(path: Path) -> tuple[str | None, str | None]:
    """``(text, version)`` of *path*; ``(None, None)`` when there is no such file.

    The version is read BEFORE the bytes, so a write that lands in between makes
    the version older than the text: a later ``put(expect=version)`` then
    conflicts and the caller re-plans, never overwrites the newer bytes.
    """
    files = _files_of(path)
    found = files.meta(path.name)
    data = files.read(path.name)
    if data is None:
        return None, None
    return data.decode("utf-8"), None if found is None else found.version


def _write_text(path: Path, text: str, *, expect: Any = storage.ANY) -> str:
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
# `_parse_block`'s malformed-header message — module-level so it persists
# across every parse within one process (mirrors the warn-once convention in
# `wiki_dedupe._WIKI_FALLBACK_WARNED` / `embedding._EMBED_TEXTS_NONE_WARNED`,
# generalized here to a *set* of content hashes rather than a single bool
# flag, since each distinct malformed block must still warn once on its own).
# Tests reset it the same way those siblings do: `monkeypatch.setattr(
# answers, "_MALFORMED_BLOCK_WARNED", set())`.
_MALFORMED_BLOCK_WARNED: set[str] = set()

# Checkbox grammar — ``- [ ]`` or ``- [x]`` (case-insensitive on ``x``).
_CHECKBOX_RE = re.compile(r"^- \[(?P<state>[ xX])\]\s*(?P<question>.*)$")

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
_ID_SALT_PREFIX = "**Id salt**:"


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
_ANSWERED_AT_PREFIX = "**Answered at**:"
_ANSWERED_BY_PREFIX = "**Answered by**:"
_PAGES_AS_ASKED_PREFIX = "**Pages as asked**:"
_REOPENED_PREFIX = "**Reopened**:"
# When an open question queued without its pages was first given them.
_ASKED_FROM_PREFIX = "**Asked from**:"
# The digest of the answer the note written at a hold says, so a pass reads the
# notes only when the answer has changed since.
_NOTED_PREFIX = "**Noted**:"
_NOTED_LINE_RE = re.compile(r"^\*\*Noted\*\*: (?P<digest>[0-9a-f]{12})$", re.MULTILINE)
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
_UNESCAPE_RE = re.compile(rf"^(\s*)\\(?={_CUTS})")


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


def _answer_digest(pq: "PendingQuestion") -> str:
    lines = (line.strip() for line in _answer_body(pq).splitlines())
    return hashlib.sha256("\n".join(filter(None, lines)).encode()).hexdigest()[:12]


def answer_predates_reopening(pq: "PendingQuestion", name: str, resolved_at: str) -> bool:
    """Whether an answer file was given to *pq* before it was put again."""
    if not pq.reopened_at:
        return False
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
# carries it. Used by both `_parse_block` (read) and `raise_pending_question`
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
    # Issue athenaeum#4194: ``<page id>=<hash>`` of both pages of a comparator
    # direction question as asked; "" on a block that predates it.
    pages_as_asked: str = ""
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
    ``_ID_SALT_PREFIX``): a creation-time disambiguator minted ONCE by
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
    id — exactly what ``_parse_block`` will recompute (via ``_make_id``)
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
        _CHECKBOX_RE.match(line.strip())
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


def _split_blocks(text: str) -> list[str]:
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
            b: _parse_block(b, block_index=index)
            for index, b in enumerate(_split_blocks(text), start=1)
        }

    return latest("questions", text, parse)


def _parse_block(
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
            :func:`_split_blocks`), so the malformed-header warning below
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
            return None  # counted once per file by `_split_blocks`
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
    checkbox_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "":
            continue
        if _CHECKBOX_RE.match(lines[idx]):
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

    cb_match = _CHECKBOX_RE.match(lines[checkbox_idx])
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
    # off `**Id salt**:` (see `_ID_SALT_PREFIX`). "" for every pre-athenaeum#2517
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
        i for i, line in enumerate(remaining) if line.startswith(_ANSWERED_AT_PREFIX)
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
        if stripped.startswith(_ID_SALT_PREFIX):
            # Issue athenaeum#2517: creation-time id disambiguator — metadata,
            # must not leak into answer_lines, and never recomputed once
            # read (see `_make_id`'s stability contract).
            in_description = False
            id_salt = stripped.removeprefix(_ID_SALT_PREFIX).strip()
            continue
        if index == answered_by_at and stripped.startswith(_ANSWERED_BY_PREFIX):
            # athenaeum#4194: metadata. The same line anywhere else is part of
            # the answer somebody typed.
            in_description = False
            answered_by = _ANSWERED_BY_RE.match(stripped)
            continue
        if stripped.startswith(_NOTED_PREFIX):
            in_description = False
            continue
        if stripped.startswith((_REOPENED_PREFIX, _ASKED_FROM_PREFIX)):
            in_description = False
            when, _, names = stripped.partition(":")[2].partition(" refused:")
            reopened_at = when.strip()
            refused_answers = tuple(n.strip() for n in names.split(",") if n.strip())
            continue
        if stripped.startswith(_SUPERSEDED_ANSWER_PREFIX):
            # athenaeum#4194: history only, never part of the answer.
            in_description = False
            if _REWORD_MARK in stripped:
                previous_answer = stripped.removeprefix(_SUPERSEDED_ANSWER_PREFIX).strip()
            continue
        if stripped.startswith(_PAGES_AS_ASKED_PREFIX):
            in_description = False
            pages_as_asked = stripped.removeprefix(_PAGES_AS_ASKED_PREFIX).strip()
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
        if stripped.startswith(_ANSWERED_AT_PREFIX):
            # Issue athenaeum#1990: resolution timestamp — metadata, must not
            # leak into answer_lines as a phantom answer line.
            in_description = False
            answered_at = stripped.removeprefix(_ANSWERED_AT_PREFIX).strip()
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
                if stripped.startswith(_ANSWERED_AT_PREFIX):
                    answered_at = stripped.removeprefix(_ANSWERED_AT_PREFIX).strip()
                    continue
                if stripped.startswith(_COMPILED_PAGE_PREFIX):
                    compiled_page = stripped.removeprefix(_COMPILED_PAGE_PREFIX).strip()
                    continue
                if stripped.startswith(_ID_SALT_PREFIX):
                    id_salt = stripped.removeprefix(_ID_SALT_PREFIX).strip()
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

    # Trim leading/trailing blank lines from the answer body.
    while answer_lines and not answer_lines[0].strip():
        answer_lines.pop(0)
    while answer_lines and not answer_lines[-1].strip():
        answer_lines.pop()

    parsed = PendingQuestion(
        id=_make_id(lines[0], question, id_salt),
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
    if answered_by and answered_by.group("digest") == _answer_digest(parsed):
        parsed.answered_by_agent = answered_by.group("agent") or ""
        parsed.answerer_unknown = bool(answered_by.group("unknown"))
    return parsed


def parse_pending_questions(pending_path: Path) -> list[PendingQuestion]:
    """Parse ``_pending_questions.md`` into :class:`PendingQuestion` objects.

    Malformed blocks are logged and skipped — a corrupt single block cannot
    poison the rest of the file.
    """
    with reading(str(pending_path)):
        text = _read_text(pending_path)
        return [] if text is None else parse_pending_questions_text(text)


def parse_pending_questions_text(text: str) -> list[PendingQuestion]:
    """:func:`parse_pending_questions` for a caller that already holds the text."""
    parsed = _parsed_blocks(text)
    return [pq for b in _split_blocks(text) if (pq := parsed[b]) is not None]


# ---------------------------------------------------------------------------
# Ingest pipeline
# ---------------------------------------------------------------------------


_HELD_LINE_RE = re.compile(r"^\*\*Write-back\*\*: held.*$", re.MULTILINE)


def _held_outcome_line(writeback_class: str, detail: str, iso_ts: str) -> str:
    """The held line of a fold, comparator or coordinate answer."""
    way_out = (
        'answer "approve" or "reject", or change "held" to "waived" to archive '
        "without a write"
        if writeback_class == "fold"
        else 'change "held" to "waived" to archive without applying it'
    )
    return f"**Write-back**: held — {detail} as of {iso_ts}; {way_out}"


def block_digest(raw_block: str) -> str:
    """What identifies a block as it now reads, for a pass to remember it by."""
    return hashlib.sha256(raw_block.strip().encode("utf-8")).hexdigest()[:16]


def _sighting_held_line(reason: str, iso_ts: str) -> str:
    return (
        f"**Write-back**: held — {one_line(reason)} as of {iso_ts}; "
        'change "held" to "waived" to archive without a write'
    )


def held_reason(pq: PendingQuestion) -> str | None:
    """Why *pq*'s recorded answer was held, or ``None`` when it is not held.

    Read from the ``**Write-back**: held`` line, which stays until the answer is
    applied or the line is edited to ``waived`` (athenaeum#4195).
    """
    match = _WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
    if not pq.answered or match is None or match.group("state").lower() != "held":
        return None
    line = outside_fences(pq.raw_block)[match.start("state") :].split("\n", 1)[0]
    return line.partition("held")[2].strip(" \u2014-")


def _slugify(name: str) -> str:
    """Turn an entity name into a filesystem-safe slug."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "entity"


def _render_archive_block(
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


def _render_answer_raw_file(
    pq: PendingQuestion, resolved_at: str, *, source_field: str = "pending_question_answer"
) -> str:
    """Render the raw intake markdown for a resolved question.

    *source_field* defaults to the literal ``pending_question_answer`` this
    function always used before issue athenaeum#1116 AC2 — callers pass
    :func:`athenaeum.erasure.off_corpus_recall_source`'s output instead when
    the question's own source traces to an off-corpus recall
    (:func:`athenaeum.erasure.classify_by_provenance`), so the re-ingested
    fact's OWN provenance says where it came from rather than the next
    reader having to re-guess it from content.
    """
    body = "\n".join(
        _UNESCAPE_RE.sub(r"\1", line)
        for line in pq.answer_lines
        if not _WRITEBACK_STATUS_RE.match(line)
    ).strip()
    if not body:
        body = "(no answer body provided)"

    return (
        "---\n"
        f"source: {source_field}\n"
        f"original_source: raw/{pq.source}\n"
        f"entity: {pq.entity}\n"
        f"resolved_at: {resolved_at}\n"
        f"question: {pq.question}\n"
        + (f"answered_by: agent:{pq.answered_by_agent}\n" if pq.answered_by_agent else "")
        + "---\n\n"
        f"{body}\n"
    )


# ---------------------------------------------------------------------------
# Source write-back (issue athenaeum#197)
# ---------------------------------------------------------------------------
#
# Answering a pending question must APPLY the ratified verdict to the
# source-of-truth memory file(s), not merely emit a sibling provenance doc.
# Without this the same contradiction regenerates on every wiki build because
# the source memory was never edited. The edit reuses the canonical enact
# machinery in :mod:`athenaeum.resolutions` — no parallel editor here.

# Leading verdict token recognized at the head of a free-text answer, e.g.
# an answer body that starts with ``correct_a`` followed by the ratified text.
_VERDICT_TOKENS: frozenset[str] = frozenset(
    (
        "correct_a",
        "correct_b",
        "keep_a",
        "keep_b",
        "supersede",
        "supersedes",
        "deprecate",
        "deprecate_both",
        "archive",
        "forget_a",
        "forget_b",
        "retain_both_with_context",
        "not_a_conflict",
    )
)

# Single-source historical verdicts (athenaeum#197): a HUMAN answer can ask to archive
# / deprecate / supersede a named source outright. These are NOT in develop's
# resolver ``ENACTING_ACTIONS`` (a/b-indexed delete/mark); they take the
# whole-file ``deprecated: true`` marker path via ``_mark_member_frontmatter``.
_HISTORICAL_VERDICTS: frozenset[str] = frozenset(
    ("archive", "deprecate", "supersede", "supersedes")
)

# Issue athenaeum#1850: the closed ratify/reject answer grammar for a
# field-correction question — deliberately NOT added to _VERDICT_TOKENS,
# which drives _writeback_source's enact/annotate machinery for the
# unrelated "source" write-back class. See _parse_correction_answer.
_RATIFY_TOKENS: frozenset[str] = frozenset(
    ("ratify", "ratified", "approve", "approved", "accept", "apply", "yes")
)
_REJECT_TOKENS: frozenset[str] = frozenset(
    ("reject", "rejected", "decline", "deny", "no")
)

# ``**Member paths**: a, b`` — explicit source paths carried on the block.
_MEMBER_PATHS_RE = re.compile(
    r"^\s*\*\*Member paths\*\*:\s*(?P<payload>.+)$", re.MULTILINE
)
# ``Members involved: a, b`` — the detector's source-attribution line on
# auto-memory contradiction blocks (issue athenaeum#210 follow-up). The refs are
# relative to the configured intake roots (default ``raw/auto-memory``), and
# the block's ``source:`` header points at a compiled wiki page rather than
# the raw memory — so this line is the only handle on the true source files.
_MEMBERS_INVOLVED_RE = re.compile(
    r"^\s*Members involved:\s*(?P<payload>.+)$", re.MULTILINE
)
# ``Passage A: <text>`` / ``Passage 1: <text>`` inside the description.
_PASSAGE_RE = re.compile(r"^\s*Passage\s+\S+:\s*(?P<text>.+)$", re.MULTILINE)

# ``**Write-back**: held`` / ``**Write-back**: waived`` / ``**Write-back**:
# none`` — the stamp this module (issue athenaeum#1804) appends to a block whose
# write-back was held or skipped. Only the leading status token is captured;
# the rest of the line is free text (refs, a timestamp, a class name).
_WRITEBACK_STATUS_RE = re.compile(
    r"^\s*\*\*Write-back\*\*:\s*(?P<state>\S+)", re.MULTILINE
)

# Issue athenaeum#1804: conflict-type classes whose source ref can NEVER resolve at
# answer time by design. `librarian._run_correction_phase` escalates a
# field-correction/schema-amendment question with `raw_ref` pointing at the
# originating `.jsonl` correction batch (librarian.py:6262-6266), and
# `docs/design/field-corrections.md` Section 5.4 makes the question terminal
# once recorded — the batch is then retired by `git rm`
# (`corrections.retire_batch`). Write-back must never be attempted for these
# classes: if a batch ever DID resolve, `_writeback_source` would annotate or
# LLM-rewrite a raw `.jsonl` batch as if it were a memory file.
# Issue athenaeum#2526: a `short_name_escalated` notice is answered with a
# target page uid (+ optional rename), applied directly by
# `athenaeum.decision_answers._apply_short_name_escalated_answer` (page
# rename through the athenaeum#2488 primitive, then the parked observation
# attached to the target page) BEFORE this module's `ingest_answers` ever
# sees the answered block. Routing it through the default "source" class
# would try to `_writeback_source` the answer's own
# "attached to page uid=..." text against `pq.source` -- the raw file the
# Tier-3 create was suppressed for, which the librarian may already have
# unlinked (see `athenaeum.tiers.truncated_create_escalation`'s own "the
# escalation is the ONLY surviving copy" reasoning for the sibling notice
# shapes already in this set) -- holding the block forever, the exact
# "never archived, answer has no effect" bug issue athenaeum#2526 closes.
_NO_SOURCE_WRITEBACK_CONFLICT_TYPES: frozenset[str] = frozenset(
    ("field-correction", "schema-amendment", "short_name_escalated")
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
_FOLD_CONFLICT_TYPE = "duplicate"

# Issue athenaeum#4158: the other two refs that name no file. A comparator pair's
# answer is applied by the injected `comparator_applier`
# (`athenaeum.comparator_answers`); a coordinate batch was already applied by
# `decision_answers._apply_coordinate_answer` and only needs archiving.
_COMPARATOR_REF_PREFIX = "comparator:"
# Mirrors `verdict_effects.COORDINATE_BATCH_PREFIX`, which this module cannot import.
_COORDINATE_REF_PREFIX = "coordinate-batch:"
#: How `_apply_coordinate_answer` opens the answer it records.
_COORDINATE_APPLIED_PREFIXES = ("Coordinate(s) recorded", "dismissed (out of scope)")
#: The stamp a run before athenaeum#4158 left on these blocks.
_UNRESOLVED_HOLD_RE = re.compile(
    r"^\*\*Write-back\*\*: held — no source ref resolved.*$", re.MULTILINE
)


def _coordinate_outcome(pq: PendingQuestion) -> tuple[str, str]:
    if _answer_body(pq).startswith(_COORDINATE_APPLIED_PREFIXES):
        return "applied", "the coordinate answer was applied when it was submitted"
    return "held", (
        "a coordinate batch takes a structured answer; submit it with "
        "`athenaeum decisions answer`"
    )

# Issue athenaeum#2705: a `classification_failed` notice (raised by the
# athenaeum#1126 address gate in `librarian.process_one` /
# `batch.process_batch_run`) is raised AGAINST a raw note the librarian goes
# on to consume and remove on its normal schedule -- usually long before a
# human answers. Its answer is a ruling about WHICH entity the parked
# statement belongs to (or that it belongs to none), so annotating the raw
# note -- the "source" class's `_writeback_source` -- was never the right
# apply: it held every answer `no source ref resolved` forever once the note
# was gone. The block already carries a durable copy of the statement (the
# fenced `**Observation**:` field, athenaeum#2078 AC4); the apply re-submits
# that copy, plus the human's answer, as fresh raw intake under
# `_REINGEST_DIR`, so the librarian's next compile creates or updates the
# page the answer directs. See `_apply_reingest_answer`.
_REINGEST_CONFLICT_TYPES: frozenset[str] = frozenset(("classification_failed",))

#: Raw-intake source directory the athenaeum#2705 re-ingest notes land in.
#: Deliberately NOT ``raw/answers/`` -- that directory is skipped by intake
#: discovery (issue athenaeum#414), and the whole point of this note is that
#: the librarian compiles it.
_REINGEST_DIR = "question-answers"

# Issue athenaeum#2705: a leading answer token that directs NO page write --
# the statement is archived with the block and nothing is re-ingested.
# `not_a_conflict` is included because it is the existing source-class
# "no change" verdict (`_VERDICT_TOKENS`) and operators already answer notice
# blocks with it; treating it as "write nothing" is the conservative reading
# (the archive keeps the statement, so it can still be re-submitted by hand).
_REINGEST_DISMISS_TOKENS: frozenset[str] = frozenset(
    (
        "dismiss",
        "dismissed",
        "discard",
        "drop",
        "skip",
        "ignore",
        "reject",
        "rejected",
        "not_a_conflict",
        "not_a_person",
    )
)


def _parse_verdict(answer_body: str) -> tuple[str | None, str]:
    """Split a leading verdict token off an answer body.

    Returns ``(verdict, remainder)``. When the first non-blank line is a
    recognized verdict token (optionally followed by ``:`` or whitespace),
    that token is returned and the remainder is the rest of the body. When
    no token is present, returns ``(None, original_body)`` — the caller must
    NOT drop the free text; it is recorded as an authoritative annotation.
    """
    lines = answer_body.splitlines()
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines):
        return None, answer_body
    first = lines[idx].strip()
    token = first.split(":", 1)[0].split()[0].strip().lower() if first else ""
    if token in _VERDICT_TOKENS:
        # Anything after the token on the same line is the start of the value.
        same_line_rest = first[len(token) :].lstrip(": ").strip()
        rest_lines = lines[idx + 1 :]
        remainder_parts = []
        if same_line_rest:
            remainder_parts.append(same_line_rest)
        remainder_parts.extend(rest_lines)
        return token, "\n".join(remainder_parts).strip()
    return None, answer_body


def _extract_member_path_refs(raw_block: str) -> list[str]:
    """Return explicit ``**Member paths**:`` refs from a pending block."""
    refs: list[str] = []
    for m in _MEMBER_PATHS_RE.finditer(outside_fences(raw_block)):
        for part in m.group("payload").split(","):
            part = part.strip()
            if part:
                refs.append(part)
    return refs


def _extract_members_involved_refs(raw_block: str) -> list[str]:
    """Return ``Members involved:`` source refs from a pending block.

    Issue athenaeum#210 follow-up: auto-memory contradiction blocks carry their true
    source files on a ``Members involved:`` line (comma-separated, relative to
    the intake roots), while the block ``source:`` header names a compiled
    wiki page. Without recovering these refs the write-back resolves nothing
    and the source contradiction is never edited.
    """
    refs: list[str] = []
    for m in _MEMBERS_INVOLVED_RE.finditer(outside_fences(raw_block)):
        for part in m.group("payload").split(","):
            part = part.strip()
            if part:
                refs.append(part)
    return refs


def _resolve_source_files(refs: list[str], roots: list[Path]) -> list[Path]:
    """Resolve raw-relative source refs to existing files under ``roots``.

    Each ref is tried (in order) under each root; the first existing path
    wins. Refs that resolve nowhere are skipped — the caller logs and the
    provenance doc remains the durable audit trail. De-duplicated, order
    preserved.
    """
    out: list[Path] = []
    seen: set[Path] = set()
    for ref in refs:
        ref = ref.strip()
        if not ref:
            continue
        candidate = Path(ref)
        resolved: Path | None = None
        try:
            if candidate.is_absolute() and local.probe(candidate).is_file:
                resolved = candidate
            else:
                for root in roots:
                    trial = root / ref
                    if local.probe(trial).is_file:
                        resolved = trial
                        break
        except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
            raise
        except (OSError, ValueError):
            resolved = None  # a name the system cannot hold names no file
        if resolved is None:
            log.warning("answers: source ref did not resolve: %r", ref)
            continue
        found = local.probe(resolved)
        key = found.resolved
        # A link is followed: writing to its own path would replace the link
        # with a file and leave the one it leads to as it was.
        if found.is_symlink:
            resolved = key
        if key in seen:
            continue
        seen.add(key)
        out.append(resolved)
    return out


def _answer_body(pq: PendingQuestion) -> str:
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
        _UNESCAPE_RE.sub(r"\1", line)
        for line in pq.answer_lines
        if not _MEMBER_PATHS_RE.match(line)
        and not _MEMBERS_INVOLVED_RE.match(line)
        and not _PASSAGE_RE.match(line)
        and not _WRITEBACK_STATUS_RE.match(line)
    ).strip()


def _block_source_refs(pq: PendingQuestion) -> list[str]:
    """Return the source refs ``pq``'s write-back would resolve against.

    Lifted out of :func:`_writeback_source` (issue athenaeum#1804): resolver
    a/b order — ``pq.source`` is side a; ``**Member paths**:`` refs are the
    additional members the block involves (also-affects), side b onward;
    ``Members involved:`` (issue athenaeum#210 follow-up) covers the
    auto-memory-contradiction detector's own attribution line.

    Issue athenaeum#2519: when ``pq.compiled_page`` is set (a contradiction
    question that stored its own durable copy of the conflicting claims and
    the compiled page they landed in), that page IS the write-back target —
    returned alone, in place of ``pq.source``. ``pq.source`` names the raw
    file this kind of contradiction was raised against, which the librarian
    deletes on its normal intake-consumption schedule regardless of whether
    the question is still open; resolving against it would make the
    write-back depend on timing it will usually lose. A block raised before
    this change has ``compiled_page == ""`` and falls straight through to
    the pre-existing order below, unchanged.
    """
    if pq.compiled_page:
        return [pq.compiled_page]
    return [
        pq.source,
        *_extract_member_path_refs(pq.raw_block),
        *_extract_members_involved_refs(pq.raw_block),
    ]


def _writeback_class(pq: PendingQuestion) -> str:
    """Classify ``pq`` by whether this path ever expects a write-back.

    Returns ``"agent"`` for an agent-raised block (:func:`raise_pending_question`
    — the answer is consumed by whoever reads the archive, not written back
    to a source), ``"fold"`` for a `duplicate`-verdict fold question (issue
    athenaeum#2518 — never a source write-back; approve/reject is handed to
    the normal merge path instead, see the ``"fold"`` branch in
    :func:`ingest_answers`), ``"comparator"`` / ``"coordinate"`` (issue
    athenaeum#4158 — refs that name pages or a batch, never a file),
    ``"field-correction"`` / ``"schema-amendment"``
    / ``"short_name_escalated"`` (issue athenaeum#2526 — already applied
    directly by :func:`athenaeum.decision_answers._apply_short_name_escalated_answer`)
    for a block whose source ref is unresolvable by design, or already
    handled elsewhere (see :data:`_NO_SOURCE_WRITEBACK_CONFLICT_TYPES`),
    ``"reingest"`` for a ``classification_failed`` notice (issue
    athenaeum#2705 -- applied by re-submitting its retained statement plus
    the answer as fresh intake, see :func:`_apply_reingest_answer`), or
    ``"source"`` for every ordinary detector-raised block, where a
    write-back IS expected.
    """
    if pq.raised_by == "agent":
        return "agent"
    if pq.conflict_type == _FOLD_CONFLICT_TYPE:
        return "fold"
    if pq.source.startswith(_COORDINATE_REF_PREFIX):
        return "coordinate"
    if pq.source.startswith(_COMPARATOR_REF_PREFIX):
        return "comparator"
    if pq.conflict_type in _REINGEST_CONFLICT_TYPES:
        return "reingest"
    if pq.conflict_type in _NO_SOURCE_WRITEBACK_CONFLICT_TYPES:
        return pq.conflict_type
    return "source"


def _first_answer_token(answer_body: str) -> str | None:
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


def _parse_correction_answer(pq: PendingQuestion) -> str | None:
    """Classify ``pq``'s answer as the closed ratify/reject token (issue
    athenaeum#1850), or ``None`` when it is neither.

    Takes the first non-blank line of :func:`_answer_body` (already strips
    the ``**Write-back**:`` stamp line, ``**Member paths**:``, ``Members
    involved:``, ``Passage N:``), splits off the first whitespace/colon
    -delimited token, lowercases it, and strips a single trailing ``.``/``!``.
    ``None`` covers an empty answer body and any unrecognized token — both
    mean "hold", never "guess"; the caller
    (:func:`_apply_field_correction`) never falls back to treating an
    unrecognized token as either verdict.
    """
    return ratify_or_reject(_answer_body(pq))


def ratify_or_reject(answer_body: str) -> str | None:
    """``"ratify"``, ``"reject"`` or ``None``: the closed grammar of *answer_body*."""
    token = _first_answer_token(answer_body)
    if token in _RATIFY_TOKENS:
        return "ratify"
    if token in _REJECT_TOKENS:
        return "reject"
    return None


def _parse_reingest_dismissal(answer_body: str) -> str | None:
    """Return the dismissal token leading *answer_body*, or ``None`` (athenaeum#2705).

    Same first-token rule as :func:`_parse_correction_answer`
    (:func:`_first_answer_token`). Only a token in
    :data:`_REINGEST_DISMISS_TOKENS` counts -- any other answer is a ruling
    to apply, never guessed to be a dismissal.
    """
    token = _first_answer_token(answer_body)
    return token if token in _REINGEST_DISMISS_TOKENS else None


def _retained_reingest_statement(
    pq: PendingQuestion, roots: list[Path]
) -> tuple[str, str]:
    """Return ``(statement, origin)`` -- the text an athenaeum#2705 apply re-submits.

    The block's own fenced ``**Observation**:`` copy (athenaeum#2078 AC4) is
    preferred: it is written at raise time and survives the raw note being
    consumed, which is the whole point. When a block carries no such copy
    (it predates that field) the source raw note itself is used if it still
    resolves. ``("", "")`` means neither exists -- the answer is
    unrecoverable, and the caller reports it as such rather than holding it.
    """
    if pq.observation.strip():
        return pq.observation.strip(), "retained copy"
    for path in _resolve_source_files([pq.source], roots):
        try:
            text = _read_text(path)
        except (*_READ_ERRORS, UnicodeDecodeError):
            text = None
        if text is None:
            log.warning("answers: source missing/unreadable: %s", path)
            continue
        from athenaeum.models import parse_frontmatter

        _meta, body = parse_frontmatter(text)
        if body.strip():
            return body.strip(), f"source raw/{pq.source}"
    return "", ""


def _answer_source(pq: PendingQuestion) -> str:
    """The typed source of what *pq*'s answer says: whoever gave it.

    athenaeum#4194: an agent's answer is attributed to the agent.
    athenaeum#4044: an unknown answerer may be a person who gave no kind, so the
    value is protected as a person's; the source says nobody knows who answered.
    """
    if pq.answered_by_agent:
        return f"agent-observed:pending-question:{pq.id}:agent:{pq.answered_by_agent}"
    unknown = ":answerer-unknown" if pq.answerer_unknown else ""
    return f"user:pending-question:{pq.id}{unknown}"


def _ruling_heading(pq: PendingQuestion) -> str:
    if pq.answered_by_agent:
        return "Agent ruling"
    return "Ruling (answerer unknown)" if pq.answerer_unknown else "Operator ruling"


def _ruling_lead(pq: PendingQuestion) -> str:
    """Who answered, and how far the answer is to be trusted (athenaeum#4242)."""
    if pq.answered_by_agent:
        who = "An agent, not a person, answered it as follows; treat the answer as its reading of"
    elif pq.answerer_unknown:
        who = "An unidentified answerer answered it as follows; treat the answer as a reading of"
    else:
        who = "A human answered it as follows; treat the answer as authoritative about"
    return (
        f"{who} which entity the statement above belongs to "
        "and whether a page should be created or updated for it:"
    )


def _render_reingest_note(
    pq: PendingQuestion, statement: str, answer_body: str, resolved_at: str
) -> str:
    """Render the raw-intake note an athenaeum#2705 apply writes.

    The statement comes first, exactly as the librarian originally saw it;
    the human's ruling follows under its own heading so the classifier reads
    it as authoritative context for which entity the statement belongs to.
    Frontmatter carries a typed ``<type>:<ref>`` ``source`` (issue
    athenaeum#97) plus the original raw ref, so the compiled facts stay
    traceable to the question that released them.
    """
    return (
        "---\n"
        f"source: pending-question:{pq.id}\n"
        f"original_source: raw/{pq.source}\n"
        f"pending_question_id: {pq.id}\n"
        f"resolved_at: {resolved_at}\n"
        + (f"answered_by: agent:{pq.answered_by_agent}\n" if pq.answered_by_agent else "")
        + "---\n\n"
        f"{statement}\n\n"
        f"## {_ruling_heading(pq)}\n\n"
        "This statement was held back from compilation by a pending question "
        f"({pq.question}). {_ruling_lead(pq)}\n\n"
        f"{answer_body}\n"
    )


def _render_carried_note(pq: PendingQuestion, answer_body: str, resolved_at: str) -> str:
    """The raw-intake note for an answer kept without its note (athenaeum#4416).

    Unlike :func:`_render_reingest_note` there is no statement to go with it: the
    answer is the content, so its source is whoever gave it.
    """
    if pq.answered_by_agent:
        who = "An agent, not a person, answered it as follows."
    elif pq.answerer_unknown:
        who = "An unidentified answerer answered it as follows."
    else:
        who = "A human answered it as follows; treat what the answer says as authoritative."
    return (
        "---\n"
        f"source: {_answer_source(pq)}\n"
        f"original_source: raw/{pq.source}\n"
        f"pending_question_id: {pq.id}\n"
        f"resolved_at: {resolved_at}\n"
        + (f"answered_by: agent:{pq.answered_by_agent}\n" if pq.answered_by_agent else "")
        + "---\n\n"
        f"## {_ruling_heading(pq)}\n\n"
        f"A pending question about {pq.entity} asked: {pq.question}\n\n"
        "The note it came from is gone and the question kept none of its text. Apply "
        "what the answer says by itself; where it only makes sense with the missing "
        f"note, change nothing. {who}\n\n"
        f"{answer_body}\n"
    )


def _apply_reingest_answer(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    roots: list[Path],
    *,
    location: str | None = None,
    resolved_at: str,
    filename_ts: str,
    lost_note: bool = False,
    archived: "set[tuple[str, str]] | None" = None,
) -> tuple[str, str]:
    """Apply an answered ``classification_failed`` notice (issue athenaeum#2705).

    Returns ``(outcome, detail)``; never raises past the caller's archive
    path. ``outcome`` is one of:

    - ``"reingested"`` -- the retained statement plus the answer were written
      as a fresh raw-intake note under ``raw/question-answers/``; the
      librarian's next compile creates or updates the page the answer
      directs. Idempotent: a note already written for this block id (a run
      that crashed before rewriting the pending file) is reused, not
      duplicated.
    - ``"dismissed"`` -- the answer leads with a
      :data:`_REINGEST_DISMISS_TOKENS` token, or is empty: nothing is
      written, the block (with its statement) is archived. The first word
      decides here, whatever follows it; for a *lost_note* it does not, see
      :func:`_is_dismissal`.
    - ``"carried-over"`` -- there is no statement left to go with the answer,
      but the answer says something by itself, so its own text was written as
      the note (athenaeum#4416). Idempotent in the same way.
    - ``"unrecoverable"`` -- the block has no retained copy, its source raw
      note no longer resolves, and the answer is one word that means nothing
      without them. Reported, never held: holding it would wait forever on a
      file that was consumed by design.

    *lost_note* (athenaeum#4242) is an ordinary question whose note is gone and
    that names no page: the text the question stored goes back into intake with
    the answer. The outcome is ``"closed"`` when the answer is a dismissal or
    means nothing without the note.
    """
    raw_root = store.directory("raw", location=location)
    answer_body = _answer_body(pq)
    if not answer_body:
        return "dismissed", "empty answer — nothing re-submitted"
    token = None if lost_note else _parse_reingest_dismissal(answer_body)
    if token is not None:
        return "dismissed", f"answer {token!r} directs no page write — nothing re-submitted"

    if lost_note:
        gone = f"the note raw/{pq.source} is gone"
        statement = pq.observation.strip() or "\n\n".join(extract_passages(pq.raw_block))
        origin = "stored text"
        if archived is not None and (pq.id, _answer_body(pq)) in archived:
            return "reingested", f"{gone}; this answer was already re-submitted"
        if _is_dismissal(answer_body):
            return "closed", f"{gone} and the answer {one_line(answer_body)!r} asks for no change"
        if _is_bare_verdict(answer_body):
            return "closed", f"{gone} and the answer {answer_body!r} means nothing without it"
    else:
        statement, origin = _retained_reingest_statement(pq, roots)
    if not statement and _is_bare_verdict(answer_body):
        return (
            "unrecoverable",
            f"no retained copy of the statement and source ref raw/{pq.source} "
            "no longer resolves, so the answer cannot be applied — re-submit "
            "the fact by hand if it still matters",
        )

    reingest_dir = raw_root / _REINGEST_DIR
    # `pq.id` is 12 hex chars; its first 8 make the name match intake's
    # canonical `<ts>-<8hex>.md` shape (`intake.RAW_FILE_RE`), and are what
    # makes a re-run after a crash find the note it already wrote.
    id8 = pq.id[:8]
    reingest_files = storage.dir_view(reingest_dir).files
    note = (
        _render_reingest_note(pq, statement, answer_body, resolved_at)
        if statement
        else _render_carried_note(pq, answer_body, resolved_at)
    )
    target = reingest_dir / f"{filename_ts}-{id8}.md"
    for _attempt in range(_RMW_ATTEMPTS):
        existing = sorted(
            m.key.name
            for m in reingest_files.list(pattern=f"*-{id8}.md", recursive=False)
        )
        if existing:
            target = reingest_dir / existing[0]
            break
        try:
            # Create-only: losing the race to a concurrent run means its note now
            # exists, and the next pass of this loop finds and reuses it.
            reingest_files.put(target.name, note.encode("utf-8"), expect=None)
            break
        except storage.ConflictError:
            continue
    else:
        raise storage.ConflictError(f"could not write the re-ingest note for block {pq.id}")
    rel = target.relative_to(raw_root).as_posix()
    if not statement:
        return (
            "carried-over",
            f"the note raw/{pq.source} is gone and the question stored no text from it; "
            f"the answer itself was submitted as raw/{rel} for the next librarian run",
        )
    return (
        "reingested",
        f"{origin} + answer re-submitted as raw/{rel} for the next librarian run",
    )


# athenaeum#4242: answers that are only a choice between things the lost note held.
_BARE_ANSWERS: frozenset[str] = frozenset(
    ("yes", "no", "a", "b", "both", "neither", "approve", "approved", "confirm", "confirmed")
)


# athenaeum#4416: "dismiss", or "dismiss: <why>" on one line. A longer answer that
# opens with such a word ("Drop the second title; hers is X") is an instruction.
_DISMISSAL_RE = re.compile(
    r"(?:dismiss|dismissed|moot)(?:\s*[:,\u2013\u2014-].*|\s+because\b.*)?", re.IGNORECASE
)


def _bare_text(answer_body: str) -> str:
    return answer_body.strip().rstrip(".!:").strip().lower()


def _is_dismissal(answer_body: str) -> bool:
    """Whether *answer_body* only says that nothing is to be done."""
    text = _bare_text(answer_body)
    return text in _REINGEST_DISMISS_TOKENS or bool(_DISMISSAL_RE.fullmatch(text))


def _is_bare_verdict(answer_body: str) -> bool:
    """Whether *answer_body* is one recognised token with no words of its own."""
    text = _bare_text(answer_body)
    return text in (
        _BARE_ANSWERS
        | _VERDICT_TOKENS
        | _RATIFY_TOKENS
        | _REJECT_TOKENS
        | _REINGEST_DISMISS_TOKENS
    )


_RESUBMITTED_RE = re.compile(r"^\*\*Write-back\*\*: (?:reingested|carried-over)\b", re.MULTILINE)


def _resubmitted_answers(
    archive_path: Path, memo: "list[set[tuple[str, str]]]"
) -> set[tuple[str, str]]:
    """``(id, answer)`` of every archived block already re-submitted, read once."""
    if not memo:
        found: set[tuple[str, str]] = set()
        for pq in parse_pending_questions(archive_path):
            if not _RESUBMITTED_RE.search(pq.raw_block):
                continue
            lines = _answer_body(pq).splitlines()
            said = [line for line in lines if not line.startswith("**Archived**")]
            found.add((pq.id, "\n".join(said).strip()))
        memo.append(found)
    return memo[0]


def _writeback_source(
    pq: PendingQuestion,
    roots: list[Path],
    *,
    client: "LLMBackend | None" = None,
    config: "dict | None" = None,
    usage: "TokenUsage | None" = None,
    redirects: "dict[Path, Path] | None" = None,
) -> int:
    """Apply ``pq``'s ratified answer to its source memory file(s).

    *redirects* maps a folded page a ref names to the page that survived it
    (:func:`_dead_page_plan`); the edit goes to the survivor.

    Resolves the primary ``pq.source`` plus any ``**Member paths**:`` refs,
    parses a leading verdict token (falling back to a non-destructive
    annotation for free text), and delegates the actual edit to
    :func:`athenaeum.resolutions.enact_resolution`. Returns the number of
    source files edited. Never raises — a write-back failure must not block
    the provenance/archive path.

    When ``verdict`` is ``None`` (pure free-text answer) and a live Anthropic
    ``client`` is provided, the LLM-backed proposer
    (:func:`athenaeum.resolutions.propose_freetext_source_edits`) is invoked
    to interpret the ruling as a concrete source-file edit. The annotation
    path is used as a fallback when the proposer returns no edits or when
    ``client is None``. ``retain_both_with_context`` / ``not_a_conflict``
    verdicts always annotate (do not call the proposer).

    When ``usage`` is a :class:`athenaeum.models.TokenUsage`, the proposer
    call is metered into it (athenaeum#248): this function bumps ``api_calls`` once per
    attempted proposer call (the caller counts attempts, mirroring the athenaeum#239
    convention) and the proposer accumulates the response's token + cache
    counts. Verdict paths that make no API call leave ``usage`` untouched.
    """
    try:
        from athenaeum.resolutions import (
            ENACTING_ACTIONS,
            ResolutionProposal,
            _annotate_body,
            _mark_member_frontmatter,
            enact_resolution,
        )

        # Issue athenaeum#1804: filtering + ref-list construction moved to
        # module-level helpers so `ingest_answers` can classify a block with
        # the exact same rules before deciding whether to call this
        # function at all.
        answer_body = _answer_body(pq)
        if not answer_body:
            return 0

        refs = _block_source_refs(pq)
        member_paths = _resolve_source_files(refs, roots)
        if redirects:
            member_paths = list(dict.fromkeys(redirects.get(p, p) for p in member_paths))
        if not member_paths:
            return 0

        # Issue athenaeum#2519: a contradiction question with a stored
        # compiled-page target writes back DIRECTLY to that page. It names
        # exactly one file, not an a/b member PAIR, so none of the
        # pair-oriented machinery below applies — an enacting verdict like
        # `forget_a` would otherwise sail past the `len(member_paths) <=
        # idx` guard at index 0 and DELETE the compiled page itself, and
        # `archive`/`supersede` would mark a live wiki entity `deprecated`
        # over a free-text answer. Routed to its own small helper instead,
        # which only ever proposes an edit or annotates — never enacts.
        if pq.compiled_page:
            return _writeback_compiled_page(
                pq, member_paths[0], answer_body, client=client, config=config, usage=usage
            )

        verdict, remainder = _parse_verdict(answer_body)

        # --- Enacting verdicts: reuse develop's canonical enact machinery. ---
        # correct_*/forget_* DELETE the wrong/transient member file;
        # keep_*/deprecate_both MARK frontmatter (superseded_by/deprecated).
        if verdict in ENACTING_ACTIONS:
            proposal = ResolutionProposal(
                recommended_winner="neither",
                action=verdict,  # type: ignore[arg-type]
                rationale=(
                    f"answered by agent:{pq.answered_by_agent} via pending question"
                    if pq.answered_by_agent
                    else "answered by an unidentified answerer via pending question"
                    if pq.answerer_unknown
                    else "human-ratified via pending-question answer"
                ),
                confidence=1.0,
            )
            result = enact_resolution(proposal, member_paths)
            return 1 if result is not None else 0

        # --- Historical / archive a single named source (athenaeum#197). ---
        # ``archive`` / ``deprecate`` / ``supersede`` mark the source(s)
        # ``deprecated: true`` (whole-file inactive) — reuse the existing
        # frontmatter marker rather than a new editor.
        if verdict in _HISTORICAL_VERDICTS:
            edited = 0
            for path in member_paths:
                if _mark_member_frontmatter(path, "deprecated", True):
                    edited += 1
            return edited

        # --- Non-destructive: retain_both_with_context / not_a_conflict, or
        # free-text with no verdict token.
        #
        # For explicit non-destructive verdicts (retain_both_with_context /
        # not_a_conflict) always annotate — "keep both" means no mutation.
        #
        # For pure free-text (verdict is None): FIRST try the LLM-backed
        # proposer to interpret the ruling as a concrete source-file edit.
        # If the proposer returns edits, apply them (re-attaching frontmatter).
        # If the proposer returns nothing (no client, API failure, unchanged
        # body), fall back to the annotation path below.
        # ---
        from athenaeum.models import parse_frontmatter, render_frontmatter

        if verdict is None and client is not None:
            # Free-text path: try LLM-backed source edit proposer.
            from athenaeum.resolutions import propose_freetext_source_edits

            passages = extract_passages(pq.description)
            # Build (path, body) pairs for the proposer.
            source_pairs: list[tuple[Path, str]] = []
            path_to_meta: dict[Path, dict] = {}
            path_to_version: dict[Path, str | None] = {}
            for path in member_paths:
                try:
                    text, version = _read_versioned(path)
                except (*_READ_ERRORS, UnicodeDecodeError):
                    text, version = None, None
                if text is None:
                    log.warning("answers: source missing/unreadable: %s", path)
                    continue
                meta, body = parse_frontmatter(text)
                source_pairs.append((path, body))
                path_to_meta[path] = meta or {}
                path_to_version[path] = version

            if source_pairs:
                # athenaeum#248: count one attempt per proposer call at the call site
                # (the callee accumulates tokens but never bumps api_calls,
                # mirroring the athenaeum#239 convention). Bump BEFORE the call so an
                # API failure still counts as an attempt.
                if usage is not None:
                    usage.api_calls += 1
                proposed = propose_freetext_source_edits(
                    answer_body, source_pairs, passages, client, config, usage=usage
                )
                if proposed:
                    edited = 0
                    for path, new_body in proposed.items():
                        meta = path_to_meta.get(path, {})
                        text_out = (
                            render_frontmatter(meta) + "\n" + new_body if meta else new_body
                        )
                        try:
                            _write_text(path, text_out, expect=path_to_version.get(path))
                        except storage.ConflictError:
                            # Changed since it was read: the proposal was made
                            # against stale text, so re-plan against the fresh one.
                            if not _replan_freetext_edit(
                                path, answer_body, passages, client, config, usage
                            ):
                                continue
                        edited += 1
                    if edited:
                        log.info(
                            "answers: freetext proposer edited %d source file(s) "
                            "for entity=%s",
                            edited,
                            pq.entity,
                        )
                        return edited
                # Proposer returned no edits — fall through to annotation.

        note = remainder if verdict is not None else answer_body
        note = (note or answer_body).strip()
        if not note:
            return 0
        edited = 0
        for path in member_paths:
            for _attempt in range(_RMW_ATTEMPTS):
                try:
                    text, version = _read_versioned(path)
                except (*_READ_ERRORS, UnicodeDecodeError):
                    text, version = None, None
                if text is None:
                    log.warning("answers: source missing/unreadable: %s", path)
                    break
                meta, body = parse_frontmatter(text)
                new_body = _annotate_body(body, note)
                if new_body == body:
                    break
                try:
                    _write_text(
                        path,
                        render_frontmatter(meta) + "\n" + new_body if meta else new_body,
                        expect=version,
                    )
                except storage.ConflictError:
                    continue  # changed under us: re-read and annotate the fresh text
                edited += 1
                break
            else:
                log.warning("answers: source kept changing, not annotated: %s", path)
        return edited
    except Exception:
        log.exception("answers: source write-back failed for entity=%s", pq.entity)
        return 0


def _dead_page_plan(
    pq: PendingQuestion,
    roots: list[Path],
    *,
    wiki_dir: Path,
    index_of: "Callable[[], EntityIndex | None]",
) -> "tuple[str | None, dict[Path, Path]]":
    """``(why to hold, redirects)`` for the wiki pages an answer would write to.

    A raw memory is not judged. A folded page is followed to its survivor for
    an edit or a note; a verdict that deletes or retires a side is held instead,
    because on the survivor it would do something other than what was answered.
    A superseded or retired page is held.
    """
    from athenaeum import corrections
    from athenaeum.resolutions import ENACTING_ACTIONS

    body = _answer_body(pq)
    if not body:
        return None, {}
    paths = _resolve_source_files(_block_source_refs(pq), roots)
    if pq.compiled_page:
        paths = paths[:1]
    wiki = local.probe(wiki_dir).resolved
    verdict, _ = _parse_verdict(body)
    acts_on_the_page = not pq.compiled_page and (
        verdict in ENACTING_ACTIONS or verdict in _HISTORICAL_VERDICTS
    )
    redirects: dict[Path, Path] = {}
    for path in paths:
        inside = local.probe(path).resolved.is_relative_to(wiki)
        state = corrections.dead_page_state(path)
        if state is None:
            continue
        if not inside:
            # A page of another wiki is dead too (athenaeum#4044). Only a page is
            # ever folded, and only a page has a uid: a raw memory is not judged.
            if state != "folded" and not corrections.page_uid(path):
                continue
            return (
                f"page {path.name} is {state} and is not in this wiki; nothing was written",
                {},
            )
        if acts_on_the_page:
            return (
                f"page {path.name} is {state}, so the verdict {verdict!r} is not applied; "
                "nothing was written",
                {},
            )
        index = index_of()
        if index is None:
            return f"page {path.name} is {state} and its wiki is not the store's", {}
        survivor, why = corrections.live_page(path, index=index)
        if survivor is None:
            return why or f"page {path.name} is {state}; nothing was written", {}
        redirects[path] = survivor
    return None, redirects


def _replan_freetext_edit(
    path: Path,
    answer_body: str,
    passages: list[str],
    client: "LLMBackend | None",
    config: "dict | None",
    usage: "TokenUsage | None",
) -> bool:
    """Re-propose and write one source edit after its file changed under the first try.

    Re-reads the file, asks the proposer again against the fresh body (counted as
    one more API attempt) and writes with the fresh version; bounded. ``False``
    when nothing was written (the file went away, the proposer had no edit, or
    the file kept changing).
    """
    from athenaeum.models import parse_frontmatter, render_frontmatter
    from athenaeum.resolutions import propose_freetext_source_edits

    for _attempt in range(_RMW_ATTEMPTS):
        try:
            text, version = _read_versioned(path)
        except (*_READ_ERRORS, UnicodeDecodeError):
            text, version = None, None
        if text is None:
            log.warning("answers: source missing/unreadable: %s", path)
            return False
        meta, body = parse_frontmatter(text)
        if usage is not None:
            usage.api_calls += 1
        proposed = propose_freetext_source_edits(
            answer_body, [(path, body)], passages, client, config, usage=usage
        )
        new_body = proposed.get(path)
        if new_body is None:
            return False
        try:
            _write_text(
                path,
                render_frontmatter(meta) + "\n" + new_body if meta else new_body,
                expect=version,
            )
        except storage.ConflictError:
            continue
        return True
    log.warning("answers: source kept changing, edit not applied: %s", path)
    return False


def _writeback_compiled_page(
    pq: PendingQuestion,
    page_path: Path,
    answer_body: str,
    *,
    client: "LLMBackend | None",
    config: "dict | None",
    usage: "TokenUsage | None",
) -> int:
    """Apply ``pq``'s ratified answer directly to its stored compiled page.

    Issue athenaeum#2519: a contradiction question whose source ref names a
    raw file (a session transcript or assistant note) stores its own
    durable copy of the conflicting claims and the compiled page they
    landed in, at raise time — because the librarian deletes that raw file
    on its normal intake-consumption schedule regardless of whether the
    question is still open. This is where the stored copy gets used: the
    write-back targets *page_path* directly, never attempting to resolve
    the (likely already-deleted) raw source.

    Unlike :func:`_writeback_source`'s member-pair machinery, there is
    exactly ONE target file and no a/b orientation here, so this never
    calls :func:`athenaeum.resolutions.enact_resolution` (an enacting
    verdict deletes or marks one side of a PAIR; there is no pair) and
    never marks the page ``deprecated`` for an ``archive``/``supersede``
    token. It always either (a) proposes a concrete edit via the LLM
    free-text proposer — using ``pq.conflicting_claims`` as context in
    place of a raw source's body when the description carries no ``Passage
    N:`` lines of its own — or (b) falls back to a non-destructive
    annotation, mirroring :func:`_writeback_source`'s own free-text branch.
    Never raises — a write-back failure must not block the provenance/
    archive path; returns 0 on any failure.
    """
    from athenaeum.models import parse_frontmatter

    passages = extract_passages(pq.description)
    if not passages and pq.conflicting_claims:
        passages = [pq.conflicting_claims]

    for _attempt in range(_RMW_ATTEMPTS):
        try:
            text, version = _read_versioned(page_path)
        except (*_READ_ERRORS, UnicodeDecodeError):
            text, version = None, None
        if text is None:
            log.warning("answers: compiled page missing/unreadable: %s", page_path)
            return 0
        meta, body = parse_frontmatter(text)
        try:
            return _writeback_compiled_page_once(
                pq,
                page_path,
                answer_body,
                meta=meta,
                body=body,
                version=version,
                passages=passages,
                client=client,
                config=config,
                usage=usage,
            )
        except storage.ConflictError:
            continue  # the page changed since it was read: re-read and re-plan
    log.warning("answers: compiled page kept changing, not written back: %s", page_path)
    return 0


def _writeback_compiled_page_once(
    pq: PendingQuestion,
    page_path: Path,
    answer_body: str,
    *,
    meta: dict,
    body: str,
    version: str | None,
    passages: list[str],
    client: "LLMBackend | None",
    config: "dict | None",
    usage: "TokenUsage | None",
) -> int:
    """One read-plan-write pass of :func:`_writeback_compiled_page`.

    Raises :class:`~athenaeum.storage.ConflictError` when the page changed since
    it was read; the caller re-reads and re-plans.
    """
    from athenaeum.models import render_frontmatter
    from athenaeum.resolutions import _annotate_body

    if client is not None:
        from athenaeum.resolutions import propose_freetext_source_edits

        # athenaeum#248: one attempt per proposer call, counted before the
        # call so an API failure still counts as an attempt — mirrors
        # _writeback_source's own convention.
        if usage is not None:
            usage.api_calls += 1
        proposed = propose_freetext_source_edits(
            answer_body, [(page_path, body)], passages, client, config, usage=usage
        )
        new_body = proposed.get(page_path)
        if new_body is not None and new_body != body:
            _write_text(
                page_path,
                render_frontmatter(meta) + "\n" + new_body if meta else new_body,
                expect=version,
            )
            log.info(
                "answers: freetext proposer edited compiled page %s for entity=%s",
                page_path,
                pq.entity,
            )
            return 1
        # Proposer returned nothing — fall through to annotation.

    # Non-destructive annotation fallback. Strip a leading verdict token
    # (e.g. "not_a_conflict: ...") the same way _writeback_source's own
    # non-enacting branch does, purely for a clean annotation note — no
    # verdict here ever dispatches to enact/historical machinery.
    _verdict, remainder = _parse_verdict(answer_body)
    note = remainder if _verdict is not None else answer_body
    note = (note or answer_body).strip()
    if not note:
        return 0
    new_body = _annotate_body(body, note)
    if new_body == body:
        return 0
    _write_text(
        page_path,
        render_frontmatter(meta) + "\n" + new_body if meta else new_body,
        expect=version,
    )
    return 1


# ---------------------------------------------------------------------------
# Field-correction ratified apply (issue athenaeum#1850)
# ---------------------------------------------------------------------------
#
# An answered field-correction question is NOT a "source" write-back — its
# `raw_ref` points at a `.jsonl` correction batch already retired by
# `corrections.retire_batch` (docs/design/field-corrections.md §5.4), so there is no
# source file left to edit. The block itself carries everything a
# deterministic apply needs, on its `**Description**:` continuation lines
# (`corrections.parse_escalated_correction`). Ratifying re-drives
# `corrections.process_correction_record` in its ratified mode rather than
# adding a second writer.


class _CorrectionPass:
    """What the field corrections of one ``ingest-answers`` pass share (athenaeum#4184).

    One entity index, attribution context, registry and set of surface record
    indexes, each built on first use, so a pass that needs none reads nothing.
    Surface records this pass writes are re-indexed as they are written; a write
    that changes what the entity index or the context was built from (a page's
    uid, name, type, aliases or body) drops both, to be rebuilt on next use.
    """

    def __init__(self) -> None:
        self._store: storage.StorageFacade | None = None
        self._location: str | None = None
        self._config: "dict | None" = None
        self._content: Any = None
        self._registry: "dict[str, Any] | None" = None
        # athenaeum#4197: what a rebuild does not have to read again.
        self._page_records: "PageMemo" = {}
        self._page_scans: "PageScans" = {}
        self._pointer_maps: "PointerMemo" = {}
        self.filename_only = False
        #: athenaeum#4242: where a missing page could still be.
        self.places: "Places | None" = None
        self.invalidate()

    def bind(
        self,
        store: storage.StorageFacade,
        location: str | None,
        config: "dict | None",
        reader: Any,
    ) -> None:
        self._store, self._location, self._config = store, location, config
        self._content = reader

    def invalidate(self) -> None:
        """Forget everything built from the corpus; the next use rebuilds it."""
        from athenaeum import corrections

        self._index: "EntityIndex | None" = None
        self._pointer_maps.clear()
        self._context: Any = None
        self.surfaces = corrections.SurfaceRecordIndexes()

    def indexes_any(self, paths: "Iterable[Path]") -> bool:
        """Whether any of *paths* is in the wiki the built index covers."""
        if self._index is None:
            return False
        wiki = local.probe(self._index.wiki_directory()).resolved
        return any(local.probe(p).resolved.is_relative_to(wiki) for p in paths)

    def pointer_maps(self) -> Any:
        from athenaeum import corrections

        return corrections.sharing_pointer_maps(self._pointer_maps)

    def registry(self) -> "dict[str, Any]":
        from athenaeum import corrections_registry

        if self._registry is None:
            assert self._store is not None
            self._registry = corrections_registry.load_target_registry(self._store)
        return self._registry

    def index(self) -> "EntityIndex":
        from athenaeum.entity_index_cache import reusing_records
        from athenaeum.storage import load_entity_index

        if self._index is None:
            assert self._store is not None
            self._index = load_entity_index(
                self._store,
                reader=self._content,
                location=self._location,
                read_records=reusing_records(self._page_records, self._content),
            )
        return self._index

    def context(self) -> Any:
        from athenaeum import pii_attribution

        if self._context is None:
            assert self._store is not None
            with pii_attribution.reusing_page_scans(self._page_scans):
                self._context = pii_attribution.build_attribution_context(
                    self._store,
                    self._config,
                    excluded_index=self.surfaces.contacts(self._store, self._config),
                    entity_index=self.index(),
                )
        return self._context

    def lookup(self, store: Any, uid: str, location: str | None) -> "EntityIndex | None":
        """The :func:`~athenaeum.entity_index_cache.sharing_entity_index` lookup."""
        from athenaeum.entity_index_cache import page_by_uid_filename
        from athenaeum.models import EntityIndex
        from athenaeum.storage import entity_index_of

        assert self._store is not None
        default = (None, storage.DEFAULT_ADAPTER_NAME)
        if store is not self._store or (
            location != self._location
            and not (location in default and self._location in default)
        ):
            return None
        if self.filename_only and self._index is None:
            # A rejected correction is not a reason to index the corpus.
            reader = self._content
            page = page_by_uid_filename(
                self._store, uid, reader=reader, location=self._location
            )
            parsed = (
                EntityIndex.read_page_record(page, reader=reader) if page is not None else None
            )
            if page is not None and parsed is not None:
                return entity_index_of(
                    self._store, [(page, parsed[0])], location=self._location
                )
        return self.index()

    def page_state(self, path: Path) -> "tuple[object, str] | None":
        """What the index and the context take from the page at *path*."""
        from athenaeum.models import EntityIndex, decode_text, parse_frontmatter

        reader = self._content
        parsed = EntityIndex.read_page_record(path, reader=reader)
        if parsed is None:
            return None
        _, body = parse_frontmatter(decode_text(reader.read(path)))
        return parsed[0], body.strip()


def _apply_field_correction(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    config: "dict | None",
    shared: _CorrectionPass | None = None,
) -> tuple[str, str]:
    """:func:`_apply_one_field_correction` against the pass's *shared* state."""
    from athenaeum.entity_index_cache import sharing_entity_index
    from athenaeum.storage import content_reader_for

    # The knowledge root is the store's (athenaeum#3919).
    reader = content_reader_for(store.directory(), config)
    shared = shared or _CorrectionPass()
    shared.bind(store, location, config, reader)
    shared.filename_only = False
    with sharing_entity_index(shared.lookup), shared.pointer_maps():
        return _apply_one_field_correction(
            pq, store, location=location, config=config, shared=shared
        )


def _apply_one_field_correction(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    location: str | None,
    config: "dict | None",
    shared: _CorrectionPass,
) -> tuple[str, str]:
    """Ratify or reject one answered field-correction block.

    Returns ``(outcome, detail)`` where ``outcome`` is ``"applied"``,
    ``"rejected"`` or ``"held"``. Never calls :func:`_writeback_source` or
    :mod:`athenaeum.resolutions`'s free-text proposer — this branch re-drives
    :func:`athenaeum.corrections.process_correction_record` instead of the
    source-annotation/enact machinery those serve, and never reaches the LLM.

    An unrecognized/empty answer, or a block that does not parse as a
    :class:`~athenaeum.corrections.EscalatedCorrection`
    (:func:`athenaeum.corrections.parse_escalated_correction`), always
    returns ``"held"`` — including for a ``reject`` answer, because a block
    that cannot be trusted to BE the correction it claims to be cannot be
    trusted to be safely dismissed either. A well-formed ``reject`` needs no
    further validation: nothing is written either way.
    """
    from athenaeum import corrections

    # The knowledge root is the store's; the wiki is its wiki at *location*, so a wiki
    # that is a surface of the store still works.
    knowledge_arg = store
    answer_token = _parse_correction_answer(pq)
    if answer_token is None:
        return "held", "answer is not a recognized ratify/reject token"

    parsed = corrections.parse_escalated_correction(pq.description)
    if isinstance(parsed, str):
        return "held", parsed

    if answer_token == "reject":
        if parsed.value_ref is not None:
            # athenaeum#3180: the question is resolved; its pending value goes.
            shared.filename_only = True
            try:
                corrections.drop_pending_value(parsed, knowledge_arg, config)
            except Exception as exc:  # noqa: BLE001 — held, retried next run
                return "held", f"pending value could not be removed ({type(exc).__name__})"
        who = "answerer unknown:" if pq.answerer_unknown else "operator"
        return "rejected", f"{who} rejected correction {parsed.correction_id}; no write"

    # answer_token == "ratify"
    missing = _missing_target_uid(parsed.target, shared)
    if missing and shared.places is not None:
        what = f"the page {missing}"
        gone, why = shared.places.judge(
            pq.raw_block,
            what,
            partial(shared.places.page_state, missing),
            now_iso(),
            pages=True,
        )
        if not gone:
            return "held", why
        if parsed.value_ref is not None:
            shared.filename_only = True
            try:
                corrections.drop_pending_value(parsed, knowledge_arg, config)
            except Exception as exc:  # noqa: BLE001 — held, retried next run
                return "held", f"pending value could not be removed ({type(exc).__name__})"
        return "closed", f"the page the correction names no longer exists: {why}"
    # athenaeum#3162: a configuration still setting the removed corrections
    # routing key applies no correction.
    corrections.refuse_removed_sensitive_fields(config)
    if parsed.value_ref is not None:
        # athenaeum#3180: the value is on the target's vault record; fetched
        # now, through the entity read, never at parse time. Unreadable or not
        # this block's own: held, nothing written.
        resolved = corrections.resolve_pending_value(parsed, knowledge_arg, config)
        if isinstance(resolved, str):
            return "held", resolved
        parsed = resolved
    registry_entities = shared.registry()
    # Issue athenaeum#1850: the ratified write is attributed to the OPERATOR,
    # never to the original proposer's `Source:` text (kept only as
    # provenance prose in the archive stamp below) — this is the exact
    # in-repo minting pattern `repair.py:611` uses for a user-stated source.
    # It parses to type=user (rank 1, precedence.py), and is what lets
    # `process_correction_record`'s ratified mode skip §6.2 entirely: the
    # operator IS the highest-precedence source, so there is nothing left
    # to arbitrate.
    ratified_source = _answer_source(pq)
    raw_record = {
        "record": "correction",
        "target": parsed.target,
        "op": parsed.op,
        "field": parsed.field,
        "value": parsed.value,
        "source": ratified_source,
        "observed_at": date.today().isoformat(),
    }
    envelope: dict[str, Any] = {
        "schema_version": parsed.schema_version,
        "submitter": None,
        "defaults": {},
    }
    # athenaeum#4184: resolve the target before anything that reads the corpus.
    # A target the registry alone rules out needs no index, and only a target
    # that resolves needs the attribution context (athenaeum#2210) -- a ratified
    # correction to any other is held before the seam is reached.
    if corrections.target_needs_index(parsed.target, registry_entities):
        index = shared.index()
    else:
        from athenaeum.storage import entity_index_of

        index = entity_index_of(store, location=location)
    resolution = corrections.resolve_target_for_apply(
        parsed.target,
        index=index,
        registry_entities=registry_entities,
        store=store,
        config=config,
        excluded_index=shared.surfaces.contacts(store, config),
    )
    page = resolution.path if resolution.kind == "existing" else None
    before = shared.page_state(page) if page is not None else None
    result = corrections.process_correction_record(
        raw_record,
        envelope,
        index=index,
        store=knowledge_arg,
        registry_entities=registry_entities,
        config=config,
        ratified_source=ratified_source,
        attribution_context=shared.context() if page is not None else None,
        surface_indexes=shared.surfaces,
    )
    if page is not None and shared.page_state(page) != before:
        shared.invalidate()
    if result.disposition in ("applied", "routed-elsewhere", "recorded-as-prose", "noop"):
        if parsed.value_ref is not None:
            try:
                corrections.drop_pending_value(parsed, knowledge_arg, config)
            except Exception as exc:  # noqa: BLE001 — held, a re-run re-applies as a noop
                return "held", f"applied; pending value could not be removed ({type(exc).__name__})"
        page_name = result.entity_path.name if result.entity_path is not None else "?"
        return "applied", f"{result.disposition} to {page_name} ({result.reason})"
    return "held", result.reason


def _missing_target_uid(target: Any, shared: "_CorrectionPass") -> str:
    """The uid a correction names when no indexed page has it, else ``""``.

    A name or handle may never have had a page, so its absence says nothing: such
    a correction stays held (athenaeum#4242).
    """
    uid = target.get("uid") if isinstance(target, dict) else None
    if not isinstance(uid, str) or not uid.strip():
        return ""
    return "" if shared.index().get_by_uid(uid.strip()) is not None else uid.strip()


@dataclass
class IngestAnswersReport:
    """Optional accumulator threaded through :func:`ingest_answers` (issue athenaeum#1804).

    Populated in place when a caller passes ``report=IngestAnswersReport()``;
    ``ingest_answers`` itself keeps returning a plain ``int`` (answers moved
    to the archive this run) for full back-compat with every existing call
    site. Every field defaults to 0/empty so an accumulator is usable
    standalone before a run.

    Attributes:
        files_written: Source memory files actually edited by
            :func:`_writeback_source` this run (summed across every call —
            the CLI's "source files written" line).
        held: Blocks that ended this run in ``held`` status — newly held
            plus still-held-and-still-unresolved. Not archived.
        waived: Blocks archived this run whose status line already said
            ``waived`` (write-back was skipped by human waiver, not
            attempted).
        archived_no_writeback: Blocks archived this run whose class never
            calls :func:`_writeback_source` by design (see
            :data:`_NO_SOURCE_WRITEBACK_CONFLICT_TYPES`), keyed by class
            name. Issue athenaeum#1850: this is ``"schema-amendment"`` ONLY
            now — a field-correction's ratified apply counts into
            ``corrections_applied``/``corrections_rejected``/``held``
            instead, since it now writes back (to its target page, not a
            "source" file).
        corrections_applied: Issue athenaeum#1850 — field-correction blocks
            archived this run whose ratified apply reached the target page
            (dispositions ``applied``/``routed-elsewhere``/
            ``recorded-as-prose``/``noop``).
        corrections_rejected: Issue athenaeum#1850 — field-correction blocks
            archived this run whose answer was ``reject`` (no write).
        folds_applied: Issue athenaeum#2518 — fold-question blocks archived
            this run whose "approve" answer folded the pair
            (``fold_applier`` returned ``"folded"``).
        folds_rejected: Issue athenaeum#2518 — fold-question blocks archived
            this run whose answer was "reject" (no pages changed).
        folds_refused: Issue athenaeum#2518 — fold-question blocks archived
            this run whose "approve" was refused by one of the normal merge
            path's safety checks (``fold_applier`` returned ``"refused"``).
        reingested: Issue athenaeum#2705 — ``classification_failed`` blocks
            archived this run whose answer was applied by re-submitting the
            retained statement plus the answer as fresh raw intake.
        reingest_dismissed: Issue athenaeum#2705 — ``classification_failed``
            blocks archived this run whose answer directed no page write.
        unrecoverable: Issue athenaeum#2705 — ``classification_failed``
            blocks archived this run whose answer could not be applied
            because neither a retained copy nor the source raw note exists
            and it says nothing by itself.
            Reported here (and logged as a warning) instead of held.
        blocks_total: athenaeum#4184 -- blocks the pass read, for progress.
        blocks_done: athenaeum#4184 -- blocks the pass has finished with.
        erasure_refused: athenaeum#3526 -- answered blocks left pending this run
            because they re-ingest an off-corpus recall and no off-corpus
            location is configured (the answer is never written to the ordinary
            raw intake tree). Not archived, not counted as ingested.
    """

    files_written: int = 0
    blocks_total: int = 0
    blocks_done: int = 0
    held: int = 0
    waived: int = 0
    archived_no_writeback: dict[str, int] = field(default_factory=dict)
    corrections_applied: int = 0
    corrections_rejected: int = 0
    folds_applied: int = 0
    folds_rejected: int = 0
    folds_refused: int = 0
    reingested: int = 0
    reingest_dismissed: int = 0
    unrecoverable: int = 0
    #: athenaeum#4158: comparator rulings applied, coordinate blocks archived, and
    #: one "<id>: <why>" for each of either that is still held.
    comparator_applied: int = 0
    coordinates_archived: int = 0
    #: One "<id> (<pages>): <effect>" per comparator ruling applied.
    rulings_applied: list[str] = field(default_factory=list)
    could_not_apply: list[str] = field(default_factory=list)
    #: athenaeum#4044: one line per answer applied that a person should check.
    notes: list[str] = field(default_factory=list)
    erasure_refused: int = 0
    #: athenaeum#4242: one "<id> (<entity>): <why>" per answer closed unapplied.
    closed: list[str] = field(default_factory=list)
    #: athenaeum#4416: one "<id> (<entity>): <what>" per answer whose note is gone
    #: and whose own text went into intake.
    carried_over: list[str] = field(default_factory=list)
    #: athenaeum#4242: every answered block still in the queue that this pass dealt
    #: with, as it reads now.
    seen_blocks: set[str] = field(default_factory=set)
    #: Answered blocks left because applying them would call a model while paid
    #: calls are held, by the digest of each.
    spend_held: set[str] = field(default_factory=set)


def _asks_a_model(pq: PendingQuestion) -> bool:
    """Whether writing *pq*'s answer back to its sources would call a model.

    Only an answer in free text does, or one about a compiled page.
    """
    if _writeback_class(pq) != "source":
        return False
    body = _answer_body(pq)
    if not body or not _block_source_refs(pq):
        return False
    return bool(pq.compiled_page) or _parse_verdict(body)[0] is None


def _ratifies_a_field_correction(blocks: list[str], *, quiet: bool = False) -> bool:
    """Whether any block is a field correction this run would ratify (athenaeum#3162).

    Mirrors the loop's own dispatch: a parseable block of the
    ``field-correction`` write-back class, not previously waived, whose answer
    is the ``ratify`` token. Only blocks that mention ``field-correction`` are
    parsed, and with the caller's *quiet*: :func:`_parse_block` warns about a
    malformed header once per process, so parsing every block here would
    consume the warning the loop is meant to print.
    """
    for block_index, block_text in enumerate(blocks, start=1):
        if "field-correction" not in block_text:
            continue
        pq = _parse_block(block_text, quiet=quiet, block_index=block_index)
        if pq is None or _writeback_class(pq) != "field-correction":
            continue
        status_match = _WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
        if status_match and status_match.group("state").lower() == "waived":
            continue
        if _parse_correction_answer(pq) == "ratify":
            return True
    return False


def _refresh_answer_note(
    store: storage.StorageFacade,
    pq: PendingQuestion,
    iso_ts: str,
    location: str | None = None,
) -> bool:
    """Bring the note written when *pq*'s answer was held up to its current text.

    Returns whether a note for *pq* was found. One that already says the same is
    left as it is.
    """
    answers_dir = _answers_dir_of(store, location)
    files = storage.dir_view(answers_dir).files
    marks = (
        f"original_source: raw/{pq.source}\n",
        f"entity: {pq.entity}\n",
        f"question: {pq.question}\n",
    )

    def _said(text: str) -> str:
        return "".join(
            line for line in text.splitlines(True) if not line.startswith("resolved_at:")
        )

    for info in sorted(files.list(), key=lambda i: i.key.name, reverse=True):
        if not (info.key.name.endswith(".md") and f"-{_slugify(pq.entity)}" in info.key.name):
            continue
        path = answers_dir / info.key.name
        old, version = _read_versioned(path)
        if old is None or not all(mark in old for mark in marks):
            continue
        new = _render_answer_raw_file(pq, iso_ts)
        if _said(new) != _said(old):
            _write_text(path, new, expect=version)
        return True
    return False


def _answers_dir_of(store: storage.StorageFacade, location: str | None = None) -> Path:
    """The ``answers/`` directory of the raw side of *store* (at *location*)."""
    return store.directory("raw", location=location) / "answers"


def _free_answer_name(
    store: storage.StorageFacade, filename_ts: str, slug: str, location: str | None = None
) -> str:
    """The first ``<ts>-<slug>[-N].md`` that is not yet in ``answers/``."""
    files = storage.dir_view(_answers_dir_of(store, location)).files
    name = f"{filename_ts}-{slug}.md"
    counter = 1
    while files.meta(name) is not None:
        name = f"{filename_ts}-{slug}-{counter}.md"
        counter += 1
    return name


def _write_new_answer_note(
    store: storage.StorageFacade,
    filename_ts: str,
    slug: str,
    text: str,
    location: str | None = None,
) -> str:
    """Create the raw answer note under the first free name and return that name.

    Create-only: two answers resolved in the same second race for one name, and
    the loser takes the next counter rather than replacing the winner's note.
    """
    answers_dir = _answers_dir_of(store, location)
    files = storage.dir_view(answers_dir).files
    name = f"{filename_ts}-{slug}.md"
    for counter in range(1, _MAX_ANSWER_NAME_ATTEMPTS + 1):
        try:
            files.put(name, text.encode("utf-8"), expect=None)
            return name
        except storage.ConflictError:
            name = f"{filename_ts}-{slug}-{counter}.md"
    raise storage.ConflictError(f"no free answer note name under {answers_dir}")


_SUPERSEDED_ANSWER_PREFIX = "**Superseded answer**:"


def _with_pages_as_asked(raw_block: str, value: str, *, note: str = "") -> str:
    """*raw_block* with a ``**Pages as asked**:`` line (and *note*) added."""
    added = [f"{_PAGES_AS_ASKED_PREFIX} {value}", *([note] if note else [])]
    lines = raw_block.split("\n")
    at = next(
        (i for i, line in enumerate(lines) if line.startswith("**Conflict type**:")),
        len(lines),
    )
    return "\n".join([*lines[:at], *added, *lines[at:]])


def note_refused_answer(pending_path: Path, question_id: str, name: str) -> None:
    """Record on an open block that the answer file *name* was refused.

    It is reported once: a recorded name is skipped without a report.
    """
    text, version = _read_versioned(pending_path)
    if text is None:
        return
    for pq in parse_pending_questions(pending_path):
        if pq.id != question_id or pq.answered or not pq.reopened_at:
            continue
        refused = ", ".join(sorted({*pq.refused_answers, name}))
        lines = [
            f"{line.partition(' refused:')[0]} refused: {refused}"
            if line.startswith((_REOPENED_PREFIX, _ASKED_FROM_PREFIX))
            else line
            for line in pq.raw_block.split("\n")
        ]
        try:
            _write_text(
                pending_path,
                text.replace(pq.raw_block.rstrip("\n"), "\n".join(lines).rstrip("\n")),
                expect=version,
            )
        except storage.ConflictError:
            pass  # changed meanwhile: it is reported again next pass
        return


#: In the note of a question put again because its answer was not in the accepted
#: words; a second such answer is held instead (athenaeum#4242).
_REWORD_MARK = "not one of the accepted words"


def _asked_again(
    pq: PendingQuestion, pages_line: str, answer_files: list[str], why: str = ""
) -> str:
    """*pq* as an open question again, its answer kept as superseded.

    *answer_files* are the answers on disk for it now: each was given before
    this, so none of them is applied again.
    """
    lines = pq.raw_block.split("\n")
    remaining = list(pq.answer_lines)
    for i in range(len(lines) - 1, -1, -1):
        if remaining and lines[i] == remaining[-1]:
            remaining.pop()
            del lines[i]
    dropped = (
        _ANSWERED_AT_PREFIX,
        _ANSWERED_BY_PREFIX,
        _PAGES_AS_ASKED_PREFIX,
        _REOPENED_PREFIX,
        _ASKED_FROM_PREFIX,
        _NOTED_PREFIX,
        "**Write-back**:",
    )
    kept = [line for line in lines if not line.strip().startswith(dropped)]
    for i, line in enumerate(kept):
        if _CHECKBOX_RE.match(line):
            kept[i] = f"- [ ] {pq.question}"
            break
    answer = " ".join(_answer_body(pq).split())
    why = why or (
        "the pages could not be shown to read as they did when this was asked, "
        "so please answer again"
    )
    note = f"{_SUPERSEDED_ANSWER_PREFIX} {answer} -- not applied: {why}"
    reopened = f"{_REOPENED_PREFIX} {now_iso()}"
    if refused := sorted({*pq.refused_answers, *answer_files}):
        reopened += f" refused: {', '.join(refused)}"
    body = "\n".join(kept).rstrip("\n")
    added = f"{note}\n{reopened}"
    if pages_line:
        return _with_pages_as_asked(body, pages_line, note=added) + "\n"
    return f"{body}\n{added}\n"


def _rewrite_primary_after_conflict(
    pending_path: Path, archived: set[str], held_rewrites: dict[str, str]
) -> None:
    """Re-plan the primary pending-questions rewrite against the file as it is now.

    ``ingest_answers`` planned its rewrite from the text it read at the start; the
    file changed since (a question raised or answered meanwhile). Re-read it and
    apply what this run decided to the fresh blocks: a block this run archived is
    dropped, a block it newly held gets its stamped text, and every other block
    (including ones added meanwhile) is kept as it is now. Bounded; raises
    :class:`~athenaeum.storage.ConflictError` when the file will not hold still.
    """
    for _attempt in range(_RMW_ATTEMPTS):
        fresh, version = _read_versioned(pending_path)
        kept: list[str] = []
        for block in _split_blocks(fresh or ""):
            pq = _parse_block(block, quiet=True)
            original = pq.raw_block if pq is not None else block
            if original in archived:
                continue
            kept.append(held_rewrites.get(original, block if pq is None else pq.raw_block))
        body = join_question_blocks(["# Pending Questions", *kept])
        try:
            _write_text(pending_path, body, expect=version)
        except storage.ConflictError:
            continue
        return
    raise storage.ConflictError(f"{pending_path} kept changing; the rewrite was not applied")


def ingest_answers(
    pending_path: Path,
    store: storage.StorageFacade,
    *,
    location: str | None = None,
    client: "LLMBackend | None" = None,
    config: "dict | None" = None,
    quiet: bool = False,
    report: IngestAnswersReport | None = None,
    fold_applier: "Callable[[PendingQuestion], tuple[str, str]] | None" = None,
    comparator_applier: "Callable[[PendingQuestion], tuple[str, str]] | None" = None,
    on_names_changed: "Callable[[], None] | None" = None,
    answer_files: "Callable[[str], list[str]] | None" = None,
    comparator_stamper: "Callable[[PendingQuestion], str] | None" = None,
    should_stop: "Callable[[], bool] | None" = None,
    places: "Places | None" = None,
    skip_blocks: "frozenset[str]" = frozenset(),
    hold_model_calls: bool = False,
    edit: Any = None,
) -> int:
    """Parse resolved items from ``pending_path``, write raw intake, archive.

    Walks ``_pending_questions.md``; for each ``[x]`` block writes a file
    under ``raw/answers/`` with frontmatter linking back to the original
    source, then moves the block to ``_pending_questions_archive.md``
    (newest-first, append-only). ``[ ]`` blocks are left in place.

    Idempotent: calling again with no new ``[x]`` blocks is a no-op.
    Malformed blocks emit a warning and are skipped.

    Issue athenaeum#1804 — held write-backs: a detector-raised (not agent-raised,
    not field-correction/schema-amendment) block with a non-empty answer
    whose source refs ALL fail to resolve is NOT archived. It stays in
    ``pending_path`` and gains a ``**Write-back**: held — ...`` line naming
    the unresolved refs; the provenance file under ``raw/answers/`` is still
    written (once). A later run either completes the write-back (the source
    came back) or, if a human edits ``held`` to ``waived`` on that line,
    archives without ever calling the write-back. Field-correction /
    schema-amendment blocks — whose source ref is unresolvable by design,
    see :data:`_NO_SOURCE_WRITEBACK_CONFLICT_TYPES` — and agent-raised /
    empty-answer blocks keep archiving unconditionally (never held); the
    former two are stamped ``**Write-back**: none`` in their archive entry.

    Args:
        pending_path: Path to ``_pending_questions.md``.
        store: The store whose raw intake receives the answers (they land in
            ``raw/answers/``). *location* names the raw location when it is not the
            store's default one.
        client: Optional live Anthropic client. When provided, free-text
            answers invoke the LLM-backed proposer to generate source-file
            edits instead of falling back to annotation-only. Keyword-only;
            defaults to ``None`` so every existing caller is unaffected.
        config: Optional athenaeum config dict. Forwarded to the resolver
            for model selection. Keyword-only; defaults to ``None``.
        quiet: Issue athenaeum#1446 — when true, suppress the per-block
            ``[warn] skipping ... malformed header`` print (forwarded to
            :func:`_parse_block`) and, in combination with the caller
            raising the ``athenaeum.answers`` logger's level, the per-block
            ``log.warning`` noise this function and ``_parse_block`` both
            emit. This function does not itself touch logger levels — see
            ``athenaeum._cmd_pending.cmd_ingest_answers`` for that half.
            Keyword-only; defaults to ``False`` so every existing caller is
            unaffected and the unflagged CLI path is byte-for-byte
            unchanged.
        report: Issue athenaeum#1804 — optional :class:`IngestAnswersReport`
            accumulator, updated in place. Keyword-only; defaults to
            ``None`` so every existing caller is unaffected. The function's
            return value stays a plain ``int`` regardless.
        fold_applier: Issue athenaeum#2518 — callback invoked for an answered
            ``"fold"``-class block (see :func:`_writeback_class`) in place of
            :func:`_writeback_source`, which this block's `comparator:`
            source ref could never resolve against. Takes the
            :class:`PendingQuestion` and returns ``(outcome, detail)`` where
            ``outcome`` is ``"folded"``, ``"refused"``, ``"rejected"``, or
            ``"held"`` — never raises. This module cannot do the apply
            itself: it would need :mod:`athenaeum.pending_merges`, which
            already imports FROM this module at load time, so the reverse
            edge would be an import cycle (see
            ``tests/test_import_graph_acyclic.py``). The production caller
            (``athenaeum._cmd_pending.cmd_ingest_answers``, which already
            imports both modules) supplies the real implementation
            (``_resolve_fold_question``); ``None`` (the default) holds every
            fold question instead of crashing, so a caller that does not
            thread this through degrades safely rather than silently
            dropping the answer.

        on_names_changed: called after a field correction is applied, since it
            can add a page or change which names a page answers to.
        comparator_applier: Issue athenaeum#4158 — the same seam for a comparator
            pair's ``principled`` / ``ambiguous`` question; returns
            ``("applied" | "held", detail)``. ``None`` holds the block.

        edit: Issue athenaeum#3295 — who the ``[x]`` edits are attributed to when
            they did not happen on this machine: the
            :class:`athenaeum.access.acts.SyncedEdit` of a hand edit that
            arrived by sync (signed, so attributed to the signing installation,
            or unsigned, so quarantined). ``None`` (the default) is a hand
            edit here, attributed to the operator. Under an ``access:`` block
            the answers are applied only when THAT actor holds ``approve``;
            this run, scheduled as the librarian, never authorises one.

    Returns:
        Count of answers moved to the archive on this run (a held block is
        NOT counted — it stays in ``pending_path``).
    """
    raw_root = store.directory("raw", location=location)
    text, pending_version = _read_versioned(pending_path)
    if text is None:
        return 0
    blocks = _split_blocks(text)
    if not blocks:
        return 0

    # Issue athenaeum#1116: bound unconditionally (not only inside the
    # best-effort try block below) so the AC2 off-corpus routing check
    # further down always has a knowledge_root even if config loading fails.
    knowledge_root = raw_root.parent
    # Issue athenaeum#197: roots under which a block's source ref(s) are resolved for
    # write-back. raw_root first (auto-memory sources live there), then the
    # wiki root (``pending_path.parent``) for wiki-side memories.
    #
    # Issue athenaeum#210 follow-up: the detector attributes auto-memory contradictions
    # via ``Members involved:`` refs that are relative to the configured intake
    # roots (default ``raw/auto-memory``), not to ``raw/`` directly. Add the
    # auto-memory root and any configured extra intake roots so those refs
    # resolve to the real source files instead of nothing.
    source_roots = [raw_root, raw_root / "auto-memory", pending_path.parent]
    # athenaeum#4242: looked at before anything is written below.
    places = places or Places(
        store, config, raw=raw_root, wiki=pending_path.parent, location=location
    )
    archive_memo: list[set[tuple[str, str]]] = []
    not_reached: set[str] = set()
    archive_path = pending_path.parent / "_pending_questions_archive.md"
    cfg: dict | None = config
    if cfg is None:
        # athenaeum#3295: the approve gate below reads the config, so a config that
        # exists but cannot be loaded must not read as a single-user install.
        from athenaeum import access as _access

        try:
            cfg = _access.acts.load_gate_config(store)
        except Exception as exc:  # noqa: BLE001 -- fail closed: apply nothing
            log.warning(
                "ingest_answers: config under %s could not be loaded (%s: %s); "
                "no answer applied",
                knowledge_root,
                type(exc).__name__,
                exc,
            )
            return 0
    try:
        from athenaeum.config import resolve_extra_intake_roots

        for extra in resolve_extra_intake_roots(knowledge_root, cfg):
            if extra not in source_roots:
                source_roots.append(extra)
    except Exception:  # noqa: BLE001 -- extra intake roots are best-effort; defaults suffice
        pass

    # A question acts only on files of its own store. Read once for the pass.
    _may_act = storage.own_files(store, config=cfg)

    # athenaeum#3295: the checkbox answers are the recorded actor's, not the
    # librarian's; with no right to approve, none of them is applied.
    from athenaeum import access as _access

    if not _access.acts.edit_permitted(
        "ingest-answers", edit, config=cfg, store=store
    ):
        log.warning(
            "ingest_answers: the recorded actor of the edits to %s may not approve; "
            "no answer applied",
            pending_path.name,
        )
        return 0

    # athenaeum#248: meter the LLM calls this run makes (the free-text proposer is the
    # only API call on the ingest-answers path). The accumulator is threaded
    # into _writeback_source; a one-line cost summary is emitted at the end of
    # a run that made >= 1 API call. No budget enforcement on this path.
    from athenaeum.models import TokenUsage

    usage = TokenUsage()

    unanswered: list[PendingQuestion] = []
    archived_new: list[str] = []
    # Parallel arrays used only for dedup-skip logging and for matching each
    # rendered archive block back to the raw block text that originated it.
    _archived_entities: list[str] = []
    _archived_raw_blocks: list[str] = []
    ingested = 0
    # Issue athenaeum#1804: a run whose only change is a newly-held block still
    # rewrites `pending_path` even though nothing was archived (`ingested`
    # stays 0) — see the early-return check below.
    primary_dirty = False
    # Original block text -> the text this run rewrites it to (a newly-held block's
    # stamped copy), so a re-plan against a changed file can reapply just that.
    held_rewrites: dict[str, str] = {}

    now = datetime.now(timezone.utc)
    iso_ts = now_iso(now)
    filename_ts = now.strftime("%Y%m%dT%H%M%SZ")

    # athenaeum#3162: a configuration still setting the removed
    # ``librarian.corrections.sensitive_fields`` key is refused BEFORE any block
    # is processed when this run would ratify a field correction, so the
    # refusal never lands mid-loop after earlier blocks were written back and
    # archived (a partial run, re-done on the retry). A run with no ratified
    # field correction keeps going: answers that are not corrections are not
    # corrections processing.
    if _ratifies_a_field_correction(blocks, quiet=quiet):
        from athenaeum import corrections as _corrections

        _corrections.refuse_removed_sensitive_fields(config)

    shared = _CorrectionPass()  # athenaeum#4184: built once, for every correction
    shared.places = places

    # The pending file sits in the store's own wiki: the store alone says so.
    in_store_wiki = (
        location in (None, storage.DEFAULT_ADAPTER_NAME)
        and store.directory() == knowledge_root
        and store.directory("wiki") == pending_path.parent
    )

    def _wiki_index() -> "EntityIndex | None":
        """The index of the store's wiki, shared with the corrections.

        ``None``, with nothing built, when the pending file is in another wiki:
        the pass's index belongs to the wiki its corrections are for.
        """
        from athenaeum.storage import content_reader_for

        if not in_store_wiki:
            return None
        shared.bind(store, None, cfg, content_reader_for(knowledge_root, cfg))
        return shared.index()

    if report is not None:
        report.blocks_total = len(blocks)

    for block_index, block_text in enumerate(blocks, start=1):
        if report is not None:
            report.blocks_done = block_index - 1
        pq = _parse_block(block_text, quiet=quiet, block_index=block_index)
        if pq is None:
            # Malformed — preserve as-is in the primary file so the human
            # can see + fix it. Do not archive. Left as an unconditional
            # log.warning (issue athenaeum#1446): under `quiet`, the CLI
            # caller raises the `athenaeum.answers` logger's level rather
            # than this function structurally deleting the call, so the
            # record stays visible to caplog-style capture.
            # athenaeum#4164: `_parse_block` already reported the block.
            log.log(
                logging.WARNING if quiet else logging.DEBUG,
                "Preserving malformed block verbatim in primary file.",
            )
            unanswered.append(
                PendingQuestion(
                    id="malformed",
                    entity="",
                    source="",
                    question="",
                    conflict_type="",
                    description="",
                    created_at="",
                    answered=False,
                    answer_lines=[],
                    raw_block=block_text,
                )
            )
            continue

        if pq.answered and block_digest(pq.raw_block) in skip_blocks:
            unanswered.append(pq)  # athenaeum#4242: an earlier pass dealt with it
            continue
        if pq.answered and hold_model_calls and _asks_a_model(pq):
            if report is not None:
                report.spend_held.add(block_digest(pq.raw_block))
            unanswered.append(pq)  # left as it is until a call may be made
            continue
        if pq.answered and should_stop is not None and should_stop():
            not_reached.add(pq.id)
            unanswered.append(pq)  # athenaeum#4242: out of time, left as it is
            continue

        if not pq.answered:
            # athenaeum#4194: a direction question queued without its pages.
            if comparator_stamper is not None and not pq.pages_as_asked:
                if value := comparator_stamper(pq):
                    # No answer given before now was about the pages recorded.
                    when = now_iso()
                    refused = tuple(sorted(answer_files(pq.id) if answer_files else []))
                    asked_from = f"{_ASKED_FROM_PREFIX} {when}"
                    if refused:
                        asked_from += f" refused: {', '.join(refused)}"
                    stamped = _with_pages_as_asked(pq.raw_block, value, note=asked_from)
                    held_rewrites[pq.raw_block] = stamped
                    primary_dirty = True
                    pq = replace(
                        pq,
                        raw_block=stamped,
                        pages_as_asked=value,
                        reopened_at=when,
                        refused_answers=refused,
                    )
            unanswered.append(pq)
            continue

        # --- Issue athenaeum#1804: classify before archiving -----------------
        # A detector-raised ("source" class) block whose answer authorizes a
        # write-back that cannot happen right now (non-empty answer, zero
        # resolved refs) is HELD rather than archived — see
        # `_writeback_class`/`_NO_SOURCE_WRITEBACK_CONFLICT_TYPES` above and
        # the function docstring. `existing_state` recovers a status this
        # function stamped on a PRIOR run, off the block's own raw text (the
        # only place that survives a checkbox-preserving rewrite).
        writeback_class = _writeback_class(pq)
        status_match = _WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
        existing_state = status_match.group("state").lower() if status_match else None

        will_hold = False
        hold_refs: list[str] = []
        # athenaeum#4164 lane: a dead page a source write-back must not touch.
        dead_hold: str | None = None
        redirects: dict[Path, Path] = {}
        # Issue athenaeum#1850: (outcome, detail) from the ratified-apply
        # attempt, computed here (before the provenance write below) so a
        # field-correction block's hold/apply/reject status is known before
        # deciding whether this run needs to write anything at all — the
        # same early-evaluation shape the "source" class already uses for
        # its own hold_refs resolution check just above.
        field_correction_outcome: tuple[str, str] | None = None
        # Issue athenaeum#2518: the fold-question twin of
        # `field_correction_outcome`, computed the same way (before deciding
        # whether this run needs to write anything) so a fold's
        # folded/refused/rejected/held status is known up front.
        fold_outcome: tuple[str, str] | None = None
        # Issue athenaeum#4158: ("applied" | "held", detail) for a comparator
        # pair or a coordinate batch.
        ruling_outcome: tuple[str, str] | None = None
        # Issue athenaeum#2705: the classification_failed twin -- never
        # held. A block an earlier run stamped `held — no source ref
        # resolved` (before this class existed) has existing_state "held"
        # and is re-applied here on its next run.
        reingest_outcome: tuple[str, str] | None = None
        # athenaeum#4242: the note is gone for good and the answer is settled here.
        lost_outcome: tuple[str, str] | None = None
        gone_reason = ""
        foreign: str | None = None
        checked: dict[str, str] = {}
        # A heading in an old question's unfenced text cuts the block there, so an
        # answer written below it is not part of this block. With no answer above
        # it, archiving would leave that answer behind in the queue file.
        stranded = (
            existing_state != "waived"
            and not _answer_body(pq)
            and block_index < len(blocks)
            and is_quoted_heading(blocks[block_index])
        )
        acts_on_files = writeback_class in ("source", "reingest")
        if acts_on_files and existing_state != "waived" and _answer_body(pq):
            refs = _block_source_refs(pq)
            if writeback_class == "reingest":
                refs = [pq.source, *refs]  # read even when a compiled page is named
            for path in _resolve_source_files(refs, source_roots):
                storage.remember_checked(checked, path)
                if not _may_act(path):
                    foreign = (
                        f"{path} is not a file a question may change; nothing was "
                        "written to it"
                    )
                    break
        if (
            writeback_class == "reingest"
            and existing_state != "waived"
            and not foreign
            and not stranded
        ):
            reingest_outcome = _apply_reingest_answer(
                pq,
                store,
                source_roots,
                location=location,
                resolved_at=iso_ts,
                filename_ts=filename_ts,
            )
            if reingest_outcome[0] == "unrecoverable":
                log.warning(
                    "answers: answer for entity=%s (id=%s) is unrecoverable "
                    "(athenaeum#2705): %s",
                    pq.entity,
                    pq.id,
                    reingest_outcome[1],
                )
        if stranded:
            will_hold, dead_hold = True, (
                "no answer stands above a heading inside the question's text, and one "
                "written below it would be left behind; write the answer above that heading"
            )
        elif foreign is not None:
            will_hold, dead_hold = True, foreign
        elif writeback_class == "source" and existing_state != "waived":
            hold_body = _answer_body(pq)
            hold_refs = _block_source_refs(pq)
            if hold_body and not _resolve_source_files(hold_refs, source_roots):
                from athenaeum.erasure import classify_by_provenance

                try:
                    recalled = classify_by_provenance(pq.source)
                except ValueError:
                    recalled = False
                gone = False
                if not pq.compiled_page and not recalled:
                    unclear = partial(places.note_state, hold_refs, source_roots)
                    gone, gone_reason = places.judge(
                        pq.raw_block, f"the note raw/{pq.source}", unclear, iso_ts, pages=False
                    )
                    if not gone:
                        gone_reason = f"no source ref resolved; {gone_reason}"
                if gone:
                    lost_outcome = _apply_reingest_answer(
                        pq,
                        store,
                        source_roots,
                        location=location,
                        resolved_at=iso_ts,
                        filename_ts=filename_ts,
                        lost_note=True,
                        archived=_resubmitted_answers(archive_path, archive_memo),
                    )
                else:
                    will_hold = True
            else:
                with shared.pointer_maps():
                    dead_hold, redirects = _dead_page_plan(
                        pq,
                        source_roots,
                        wiki_dir=pending_path.parent,
                        index_of=_wiki_index,
                    )
                for survivor in redirects.values():
                    storage.remember_checked(checked, survivor)
                    if not _may_act(survivor):
                        dead_hold = (
                            f"{survivor} is not a file a question may change; nothing "
                            "was written to it"
                        )
                will_hold = dead_hold is not None
        elif writeback_class == "field-correction" and existing_state != "waived":
            if in_store_wiki:
                field_correction_outcome = _apply_field_correction(
                    pq, store, config=config, shared=shared
                )
            else:
                # The pending file's folder names the wiki location of this store. A
                # folder that is none of its wikis is refused: the block stays pending
                # rather than correcting a page of another wiki (athenaeum#3919).
                try:
                    found = storage.location_of(store, pending_path.parent, "wiki")
                except TypeError as exc:
                    field_correction_outcome = ("held", str(exc))
                else:
                    field_correction_outcome = _apply_field_correction(
                        pq, store, location=found, config=config, shared=shared
                    )
            if field_correction_outcome[0] == "held":
                will_hold = True
            elif on_names_changed is not None:
                on_names_changed()
        elif writeback_class == "fold" and existing_state != "waived":
            if fold_applier is None:
                fold_outcome = (
                    "held",
                    "no fold_applier wired into this ingest_answers call "
                    "(issue athenaeum#2518)",
                )
            else:
                fold_outcome = fold_applier(pq)
                # athenaeum#4197: a refusal or an error can follow a partial
                # write, so the applier says whether it wrote; one that does
                # not say is taken to have.
                if getattr(fold_outcome, "wrote", True):
                    shared.invalidate()
            if fold_outcome[0] == "reword":
                if _REWORD_MARK in pq.raw_block:
                    fold_outcome = ("held", fold_outcome[1])
                else:
                    asked = _asked_again(
                        pq,
                        pq.pages_as_asked,
                        answer_files(pq.id) if answer_files else [],
                        why=f"{_REWORD_MARK}: {fold_outcome[1]}",
                    )
                    held_rewrites[pq.raw_block] = asked
                    primary_dirty = True
                    unanswered.append(
                        replace(pq, raw_block=asked, answered=False, answer_lines=[])
                    )
                    if report is not None:
                        report.could_not_apply.append(f"{pq.id}: asked again in accepted words")
                    continue
            if fold_outcome[0] == "held":
                will_hold = True

        elif writeback_class in ("comparator", "coordinate") and existing_state != "waived":
            if writeback_class == "coordinate":
                ruling_outcome = _coordinate_outcome(pq)
            elif comparator_applier is None:
                ruling_outcome = ("held", "no comparator applier wired into this run")
            else:
                ruling_outcome = comparator_applier(pq)
            if ruling_outcome[0] == "reword":
                if _REWORD_MARK in pq.raw_block:
                    ruling_outcome = ("held", ruling_outcome[1])
                else:
                    asked = _asked_again(
                        pq,
                        pq.pages_as_asked,
                        answer_files(pq.id) if answer_files else [],
                        why=f"{_REWORD_MARK}: {ruling_outcome[1]}",
                    )
                    held_rewrites[pq.raw_block] = asked
                    primary_dirty = True
                    unanswered.append(
                        replace(pq, raw_block=asked, answered=False, answer_lines=[])
                    )
                    if report is not None:
                        report.could_not_apply.append(f"{pq.id}: asked again in accepted words")
                    continue
            if ruling_outcome[0] == "reask":
                asked = _asked_again(
                    pq, ruling_outcome[1], answer_files(pq.id) if answer_files else []
                )
                held_rewrites[pq.raw_block] = asked
                primary_dirty = True
                unanswered.append(replace(pq, raw_block=asked, answered=False, answer_lines=[]))
                if report is not None:
                    report.could_not_apply.append(
                        f"{pq.id}: the pages may not read as they did when it was asked, so the "
                        "question is open again"
                    )
                continue
            if ruling_outcome[0] == "held":
                will_hold = True
                if report is not None:
                    report.could_not_apply.append(f"{pq.id}: {ruling_outcome[1]}")

        refreshed = reworded = False
        noted = None
        if existing_state == "held":
            noted = _NOTED_LINE_RE.search(pq.raw_block)
            reworded = bool(noted and noted.group("digest") != _answer_digest(pq))
            # Still held: read the notes only if the answer changed since.
            if not will_hold or reworded:
                refreshed = _refresh_answer_note(store, pq, iso_ts, location)
        if will_hold and existing_state == "held":
            # Still unresolved/unactionable, nothing changed this run: no
            # provenance rewrite, no fingerprint, no archive — leave the
            # block byte-identical (AC2's "second run ... primary file is
            # byte-identical"; athenaeum#1850 reuses this exact machinery for a
            # field-correction block that still cannot act, including
            # keeping the FIRST held line even when this run's reason text
            # differs from what produced it).
            # Issue athenaeum#4158: a "no source ref resolved" stamp on a ref
            # that never could resolve is replaced once with the real reason.
            restamped = pq.raw_block
            if ruling_outcome is not None and _UNRESOLVED_HOLD_RE.search(pq.raw_block):
                line = one_line(f"**Write-back**: held — {ruling_outcome[1]} as of {iso_ts}")
                restamped = _UNRESOLVED_HOLD_RE.sub(lambda _: line, pq.raw_block)
            elif shown := ruling_outcome or fold_outcome:
                # athenaeum#4195: the reason shown is the current one. The date
                # alone moving rewrites nothing.
                if f"held — {shown[1]} as of " not in pq.raw_block:
                    line = one_line(_held_outcome_line(writeback_class, shown[1], iso_ts))
                    restamped = _HELD_LINE_RE.sub(lambda _: line, pq.raw_block)
            current = gone_reason or next(
                (
                    outcome[1]
                    for outcome in (field_correction_outcome, fold_outcome)
                    if outcome and outcome[0] == "held"
                ),
                "",
            )
            sighted = "seen missing since" in current or "seen missing since" in restamped
            if current and sighted and f"held — {current} as of " not in restamped:
                line = _sighting_held_line(current, iso_ts)
                restamped = _HELD_LINE_RE.sub(lambda _: line, restamped)
            if refreshed:
                restamped = _NOTED_LINE_RE.sub(
                    f"{_NOTED_PREFIX} {_answer_digest(pq)}", restamped
                )
            if restamped != pq.raw_block:
                held_rewrites[pq.raw_block] = restamped
                primary_dirty = True
                pq = replace(pq, raw_block=restamped)
            unanswered.append(pq)
            if report is not None:
                report.held += 1
            continue

        # Write raw intake file — retry with a counter if the slug collides
        # within the same second (two answers resolved in the same run).
        # Skipped when provenance was already written on an earlier run
        # (existing_state is "held" [refs now resolve] or "waived"), unless no
        # note is left to bring up to date and the answer was reworded since.
        # A block held before ``**Noted**:`` cannot say, so it is noted again,
        # except a re-ingest, whose own note carries the answer.
        unsaid = reworded or (noted is None and writeback_class != "reingest")
        if existing_state is None or (existing_state == "held" and unsaid and not refreshed):
            slug = _slugify(pq.entity)

            # Issue athenaeum#1116 AC2: classify by PROVENANCE, never re-guess from
            # content — a question raised against off-corpus-recalled content
            # (``pq.source`` shaped ``recall-offcorpus:<ref>``, issue athenaeum#985 AC5)
            # means the ratified answer re-ingests that same off-corpus lineage.
            from athenaeum.erasure import classify_by_provenance, off_corpus_recall_source
            from athenaeum.provenance import parse_source

            recall_ref: str | None = None
            try:
                # ``pq.source`` is usually a bare file path (the pending-question
                # header's "(from <ref>)" — see ``_HEADER_RE``), not a
                # ``"<type>:<ref>"`` provenance scalar; ``parse_source`` raises
                # ValueError on that legacy/non-scalar shape rather than
                # returning None (issue athenaeum#97's retired bare-slug form).
                # That is exactly the common case here, so it is caught and
                # treated as "not provenance-taintable" — never re-guessed from
                # content, just not classifiable by provenance at all.
                if classify_by_provenance(pq.source):
                    parsed_source = parse_source(pq.source)
                    if parsed_source is not None:
                        recall_ref = parsed_source.ref
            except ValueError:
                recall_ref = None

            if recall_ref is not None:
                raw_text = _render_answer_raw_file(
                    pq, iso_ts, source_field=off_corpus_recall_source(recall_ref)
                )
                # Operator ruling (athenaeum#3526): a re-ingested off-corpus recall is
                # written to the off-corpus location the storage seam resolves, or the
                # write is refused. It never lands in the ordinary raw intake tree.
                # The name is chosen against the ordinary answers/ directory, as it
                # always was; the note itself is written to the surface.
                answer_filename = _free_answer_name(store, filename_ts, slug, location)
                relpath = f"answers/{answer_filename}"
                try:
                    storage.route_erasure_class_write(
                        config,
                        Path(knowledge_root),
                        relpath,
                        raw_text.encode("utf-8"),
                        subject=f"answer for entity {pq.entity!r} (off-corpus recall)",
                    )
                except storage.ErasureRouteRefused as exc:
                    # Refused, not lost: the answered block stays in the pending file
                    # (never archived), is retried on the next run, and is counted.
                    log.error(
                        "answers: %s (source=%s) - left pending (athenaeum#3526)",
                        exc,
                        pq.source,
                    )
                    unanswered.append(pq)
                    if report is not None:
                        report.erasure_refused += 1
                    continue
                log.info(
                    "answers: routed re-ingested off-corpus recall %s off-corpus "
                    "(athenaeum#1116 AC2, source=%s)",
                    relpath,
                    pq.source,
                )
            else:
                _write_new_answer_note(
                    store, filename_ts, slug, _render_answer_raw_file(pq, iso_ts), location
                )

        # Issue athenaeum#1804/#1850: schema-amendment blocks never call
        # _writeback_source — the batch is retired by git rm once the
        # question is recorded (see _NO_SOURCE_WRITEBACK_CONFLICT_TYPES). A
        # field-correction block ALSO never calls _writeback_source (same
        # retired-batch reason) but, unlike schema-amendment, it now has its
        # own ratified-apply write path (field_correction_outcome, computed
        # above) instead of a permanent "none" stamp. A waived block already
        # had its (non-)write-back decided by the human editing held ->
        # waived, so it is not re-attempted either.
        skip_writeback = False
        archive_status_line: str | None = None
        closed_reason = ""  # athenaeum#4242
        if writeback_class == "field-correction":
            skip_writeback = True
            if existing_state == "waived":
                if report is not None:
                    report.waived += 1
            elif not will_hold:
                assert field_correction_outcome is not None
                outcome, detail = field_correction_outcome
                if outcome == "applied" and pq.answerer_unknown and report is not None:
                    report.notes.append(
                        f"{pq.id}: ratified, answerer unknown; the value is protected as a "
                        "person's. Give --answerer-kind to record who answered"
                    )
                archive_status_line = f"**Write-back**: {outcome} — {one_line(detail)}"
                if outcome == "closed":
                    closed_reason = detail
                elif report is not None:
                    if outcome == "applied":
                        report.corrections_applied += 1
                    else:
                        report.corrections_rejected += 1
        elif writeback_class == "fold":
            # Issue athenaeum#2518: a fold question never calls
            # _writeback_source either (its `comparator:` ref never
            # resolves) — `fold_outcome`, computed above via `fold_applier`,
            # is the ONLY record of what happened. Unlike field-correction,
            # an unresolvable answer or missing page went to `will_hold`
            # above; everything reaching this branch is "folded", "refused",
            # or "rejected" — never "held" (AC4: approve/reject never end
            # held).
            skip_writeback = True
            if existing_state == "waived":
                if report is not None:
                    report.waived += 1
            elif not will_hold:
                assert fold_outcome is not None
                outcome, detail = fold_outcome
                archive_status_line = f"**Write-back**: {outcome} — {one_line(detail)}"
                if outcome == "closed":
                    closed_reason = detail
                elif report is not None:
                    if outcome == "folded":
                        report.folds_applied += 1
                    elif outcome == "rejected":
                        report.folds_rejected += 1
                    else:
                        report.folds_refused += 1
        elif writeback_class in ("comparator", "coordinate"):
            skip_writeback = True
            if existing_state == "waived":
                if report is not None:
                    report.waived += 1
            elif not will_hold:
                assert ruling_outcome is not None
                outcome, detail = ruling_outcome
                archive_status_line = f"**Write-back**: {outcome} — {one_line(detail)}"
                if outcome == "closed":
                    closed_reason = detail
                elif report is not None:
                    if writeback_class == "comparator":
                        report.comparator_applied += 1
                        report.rulings_applied.append(f"{pq.id} ({pq.entity}): {detail}")
                    else:
                        report.coordinates_archived += 1
        elif writeback_class == "reingest":
            # Issue athenaeum#2705: applied above by `_apply_reingest_answer`
            # (never via _writeback_source -- the raw note it would annotate
            # is consumed by design). Held only when it names another file.
            skip_writeback = True
            if existing_state == "waived":
                if report is not None:
                    report.waived += 1
            elif not will_hold:
                assert reingest_outcome is not None
                outcome, detail = reingest_outcome
                archive_status_line = f"**Write-back**: {outcome} — {one_line(detail)}"
                if report is not None:
                    if outcome == "reingested":
                        report.reingested += 1
                    elif outcome == "carried-over":
                        report.carried_over.append(f"{pq.id} ({pq.entity}): {detail}")
                    elif outcome == "dismissed":
                        report.reingest_dismissed += 1
                    else:
                        report.unrecoverable += 1
        elif writeback_class == "schema-amendment":
            skip_writeback = True
            archive_status_line = (
                f"**Write-back**: none — {writeback_class} blocks never write "
                "back to source; the batch is retired once recorded (see "
                "athenaeum#1804) — re-submit the ratified change through its own applier"
            )
            if report is not None:
                report.archived_no_writeback[writeback_class] = (
                    report.archived_no_writeback.get(writeback_class, 0) + 1
                )
        elif writeback_class == "short_name_escalated":
            # Issue athenaeum#2526: already fully applied (target page rename
            # + parked-observation attach) by `decision_answers.
            # _apply_short_name_escalated_answer`, BEFORE this function's
            # checkbox-flip-triggered pass ever runs. Nothing left to write
            # back — this block only needs archiving.
            skip_writeback = True
            archive_status_line = (
                f"**Write-back**: none — {writeback_class} answers are applied "
                "directly (page rename + parked-observation attach, issue "
                "athenaeum#2526) by the decision-answer applier, before this "
                "pass ever sees the answered block"
            )
            if report is not None:
                report.archived_no_writeback[writeback_class] = (
                    report.archived_no_writeback.get(writeback_class, 0) + 1
                )
        elif lost_outcome is not None:
            skip_writeback = True
            outcome, detail = lost_outcome
            archive_status_line = f"**Write-back**: {outcome} — {one_line(detail)}"
            if outcome == "closed":
                closed_reason = detail
            elif report is not None:
                if outcome == "carried-over":
                    report.carried_over.append(f"{pq.id} ({pq.entity}): {detail}")
                else:
                    report.reingested += 1
        elif existing_state == "waived":
            skip_writeback = True
            if report is not None:
                report.waived += 1

        if will_hold:
            # First transition into hold this run (existing_state is None —
            # the still-held/still-unresolved case returned above).
            if writeback_class == "field-correction":
                assert field_correction_outcome is not None
                _, hold_detail = field_correction_outcome
                held_line = (
                    f"**Write-back**: held — {hold_detail} as of {iso_ts}; answer "
                    '"ratify" or "reject", or change "held" to "waived" to '
                    "archive without a write"
                )
            elif writeback_class == "fold":
                assert fold_outcome is not None
                held_line = _held_outcome_line("fold", fold_outcome[1], iso_ts)
            elif gone_reason:
                held_line = _sighting_held_line(gone_reason, iso_ts)
            elif dead_hold is not None:
                held_line = (
                    f"**Write-back**: held — {dead_hold} as of {iso_ts}; "
                    'change "held" to "waived" to archive without a write'
                )
            elif ruling_outcome is not None:
                held_line = _held_outcome_line(writeback_class, ruling_outcome[1], iso_ts)
            else:
                held_line = (
                    "**Write-back**: held — no source ref resolved ("
                    + ", ".join(r for r in hold_refs if r.strip())
                    + f") as of {iso_ts}; restore the source or change \"held\" to "
                    '"waived" to archive without a write'
            )
            held_line = f"{one_line(held_line)}\n{_NOTED_PREFIX} {_answer_digest(pq)}"
            new_raw_block = pq.raw_block.rstrip("\n") + "\n\n" + held_line + "\n"
            unanswered.append(replace(pq, raw_block=new_raw_block))
            held_rewrites[pq.raw_block] = new_raw_block
            primary_dirty = True
            if report is not None:
                report.held += 1
            continue

        # Issue athenaeum#197/#210: apply the ratified verdict to the source memory
        # file(s). The provenance doc above is the audit trail and is ALWAYS
        # written first; this write-back is what stops the contradiction from
        # regenerating on the next wiki build. Failures are swallowed inside
        # _writeback_source so the audit/archive path is never blocked.
        # Issue athenaeum#210: thread client/config so free-text answers can use the
        # LLM-backed proposer to enact source edits instead of annotating only.
        if skip_writeback:
            edited = 0
        else:
            # athenaeum#4184: looked up first, as an enacted verdict can delete one.
            # A redirect's survivor is in the same wiki as the ref that named it.
            writes_wiki = shared.indexes_any(
                _resolve_source_files(_block_source_refs(pq), source_roots)
            )
            with storage.checked_files(checked) as seen:
                edited = _writeback_source(
                    pq,
                    source_roots,
                    client=client,
                    config=config,
                    usage=usage,
                    redirects=redirects,
                )
            if report is not None:
                report.files_written += edited
            # On an attempt, not on ``edited``: a write-back that raised
            # part-way returns 0.
            if writes_wiki:
                shared.invalidate()  # a later correction reads the page as it is now
            if seen.moved:
                # A write refused because its file moved: the answer is not applied,
                # so the question stays open rather than being archived.
                if existing_state == "held":
                    unanswered.append(pq)
                else:
                    held_line = (
                        f"**Write-back**: held — {seen.moved[0]} moved since it was "
                        f'checked as of {iso_ts}; change "held" to "waived" to archive '
                        "without a write"
                    )
                    held_line = f"{one_line(held_line)}\n{_NOTED_PREFIX} {_answer_digest(pq)}"
                    new_raw_block = pq.raw_block.rstrip("\n") + "\n\n" + held_line + "\n"
                    unanswered.append(replace(pq, raw_block=new_raw_block))
                    held_rewrites[pq.raw_block] = new_raw_block
                    primary_dirty = True
                if report is not None:
                    report.held += 1
                continue
        if edited:
            log.info(
                "answers: wrote ratified verdict back to %d source file(s) "
                "for entity=%s",
                edited,
                pq.entity,
            )

        # Issue athenaeum#198: persist the human resolution to the fingerprint cache so
        # the settled claim-pair stops re-escalating on future pages.
        # resolved_by="human" is load-bearing for sibling athenaeum#199 (only human
        # verdicts auto-apply there). No-op when the block carried no
        # fingerprint (pre-athenaeum#198 block or no recoverable passage pair).
        if pq.fingerprint and not closed_reason:  # a closed answer settled nothing
            verdict, _ = _parse_verdict(_answer_body(pq))
            # Issue athenaeum#199: persist per-side anchors in the verdict's ORIGINAL
            # a/b orientation so the auto-apply lane can reconcile a swapped
            # re-surfacing of the same (order-independent-fingerprinted) pair.
            # side a = Passage 1 = pq.source = member_paths[0]; side b =
            # Passage 2. Normalized with the SAME helper the fingerprint uses.
            # Issue athenaeum#216 (follow-up to athenaeum#211): derive side passages from the
            # FULL raw block, not pq.description. ``_parse_block`` truncates the
            # description at the first line starting with ``**`` (an intervening
            # bold passage line drops Passage 2), which silently emptied the
            # pair_text / side-norm anchors.
            side_passages = extract_passages(pq.raw_block)
            side_a_norm = (
                normalize_side(side_passages[0]) if len(side_passages) >= 1 else None
            )
            side_b_norm = (
                normalize_side(side_passages[1]) if len(side_passages) >= 2 else None
            )
            # Issue athenaeum#211 + athenaeum#216: persist member_key and pair_text so the
            # decision-log matcher can suppress re-detections that share the
            # same member pair even when the passage text drifted. The real
            # source attribution is the ``Members involved:`` line (the block
            # ``source:`` header is a compiled wiki page, not a memory pair).
            # Derive the key from it the SAME way the matcher does:
            # ``_member_key_str`` sorts+dedups, so feeding it the same
            # ``Members involved:`` refs yields a key identical to the one
            # ``tiers`` computes via ``_pair_key_from_description``.
            _answer_refs = [
                *_extract_members_involved_refs(pq.raw_block),
                *_extract_member_path_refs(pq.raw_block),
            ]
            _answer_member_key = _member_key_str(_answer_refs)
            _answer_pair_text: str | None = (
                _pair_text_from_passages(side_passages[0], side_passages[1])
                if len(side_passages) >= 2
                else None
            )
            record_resolution(
                store,
                fingerprint=pq.fingerprint,
                verdict=verdict or "human-answered",
                # athenaeum#4194: an agent's answer is never a human verdict.
                resolved_by=(
                    "agent"
                    if pq.answered_by_agent
                    else "unknown" if pq.answerer_unknown else "human"
                ),
                source_verdict_id=pq.id,
                resolved_at=iso_ts,
                side_a_norm=side_a_norm,
                side_b_norm=side_b_norm,
                member_key=_answer_member_key,
                pair_text=_answer_pair_text,
            )

        archived_pq = pq
        if ruling_outcome is not None:
            # athenaeum#4158: the archive states what happened, not the old hold.
            archived_pq = replace(
                pq, raw_block=_UNRESOLVED_HOLD_RE.sub("", pq.raw_block).rstrip("\n") + "\n"
            )
        if closed_reason or lost_outcome is not None:
            # The old held line would read as the state of this block.
            archived_pq = replace(
                archived_pq,
                raw_block=_NOTED_LINE_RE.sub(
                    "", _HELD_LINE_RE.sub("", archived_pq.raw_block)
                ).rstrip("\n"),
            )
        if closed_reason:
            record_closed_answer(
                pending_path.parent,
                answer_id=pq.id,
                entity=pq.entity,
                reason=closed_reason,
                closed_at=iso_ts,
            )
            if report is not None:
                report.closed.append(f"{pq.id} ({pq.entity}): {closed_reason}")
        archived_new.append(
            _render_archive_block(archived_pq, iso_ts, status_line=archive_status_line)
        )
        _archived_entities.append(pq.entity)
        _archived_raw_blocks.append(pq.raw_block)
        ingested += 1

    if report is not None:
        # athenaeum#4242: every answered block still queued that this pass handled.
        for pq in unanswered:
            if pq.answered and pq.id != "malformed" and pq.id not in not_reached:
                report.seen_blocks.add(block_digest(pq.raw_block))

    # athenaeum#248: one cost summary per run that made >= 1 API call (the free-text
    # proposer). Mirrors the librarian's run-summary format string in
    # ``librarian.run`` (tokens in/out, cache written/read, estimated cost).
    # No line is emitted when zero API calls were made. The per-call cache
    # DEBUG log in ``propose_freetext_source_edits`` is unchanged; this is
    # additive. Placed before the early ``ingested == 0`` return so a run that
    # attempted the proposer but ingested nothing still reports its spend.
    if usage.api_calls > 0:
        log.info(
            "Token usage: %d API calls, %d input + %d output = %d total"
            " (cache: %d written, %d read) (~$%.4f estimated)",
            usage.api_calls,
            usage.input_tokens,
            usage.output_tokens,
            usage.total_tokens,
            usage.cache_creation_input_tokens,
            usage.cache_read_input_tokens,
            usage.estimated_cost_usd,
        )
    # Issue athenaeum#378: persist the answers-ingest spend to the durable ledger,
    # tagged with the resolved provider so the free-text proposer's metered
    # (or subscription) usage is answerable from data. Best-effort.
    # Issue athenaeum#786: resolved via the ``resolve`` knob — this ingest path's only
    # LLM call is ``resolutions.propose_freetext_source_edits`` (knob="resolve",
    # threaded through ``_answer_freetext`` above), so tagging the row with the
    # SAME knob's resolved provider keeps this ledger row accurate when
    # ``llm.providers.resolve`` differs from the global ``llm.provider``. No
    # ``llm.providers.resolve`` key resolves identically to the pre-athenaeum#786
    # global-only call (AC6).
    from athenaeum import spend
    from athenaeum.provider import resolve_provider

    spend.record_spend(
        usage,
        run_type=spend.RUN_TYPE_ANSWERS,
        provider=resolve_provider(config, knob="resolve"),
        config=config,
    )

    # Issue athenaeum#1804: previously this returned whenever `ingested == 0`,
    # which also skipped the rewrite for a run whose ONLY change was a block
    # newly transitioning to held (never archived, so `ingested` stays 0
    # for it) — that block's `**Write-back**: held` stamp would be silently
    # dropped on the floor. `primary_dirty` covers exactly that case.
    if ingested == 0 and not primary_dirty:
        return 0

    # Rewrite the primary file — keep the header, keep unanswered blocks.
    primary_parts = ["# Pending Questions"]
    for pq in unanswered:
        primary_parts.append(pq.raw_block)
    primary_body = join_question_blocks(primary_parts)
    try:
        _write_text(pending_path, primary_body, expect=pending_version)
    except storage.ConflictError:
        _rewrite_primary_after_conflict(
            pending_path, set(_archived_raw_blocks), held_rewrites
        )

    if ingested == 0:
        # Only a newly-held block changed this run — the primary file was
        # rewritten above to persist its stamp, but there is nothing new to
        # archive.
        return 0

    # Append to archive, newest-first.
    archive_path = pending_path.parent / "_pending_questions_archive.md"
    for _attempt in range(_RMW_ATTEMPTS):
        archive_text, archive_version = _read_versioned(archive_path)
        existing_archive = archive_text or ""

        # Dedup guard — if the raw block text of an answered item already appears
        # in the existing archive, skip re-appending it. Protects against the
        # "user re-pasted an already-answered block into the primary file"
        # failure mode noted in Quine Q5.
        filtered_archived: list[str] = []
        for rendered, raw_block, entity in zip(
            archived_new, _archived_raw_blocks, _archived_entities
        ):
            if raw_block.strip() and raw_block in existing_archive:
                print(
                    f"[warn] skipping duplicate archive entry for entity={entity}",
                    file=sys.stderr,
                )
                log.info("Skipping duplicate archive entry for entity=%s", entity)
                continue
            filtered_archived.append(rendered)

        if not filtered_archived:
            # Nothing new to archive — we still ingested raw intake files above.
            log.info(
                "Ingested %d answer(s) but archive already contained all of them; "
                "no archive update.",
                ingested,
            )
            return ingested

        new_section = "\n\n---\n\n".join(filtered_archived)
        if existing_archive.strip():
            # newest-first: new answers go at the top, under the header.
            if existing_archive.startswith("# Answered Questions"):
                # Split off the header so we can prepend under it.
                _, _, rest = existing_archive.partition("\n")
                combined = (
                    "# Answered Questions\n\n" + new_section + "\n\n---\n\n" + rest.lstrip()
                )
            else:
                combined = (
                    "# Answered Questions\n\n"
                    + new_section
                    + "\n\n---\n\n"
                    + existing_archive.lstrip()
                )
        else:
            combined = "# Answered Questions\n\n" + new_section + "\n"

        try:
            _write_text(archive_path, combined, expect=archive_version)
        except storage.ConflictError:
            continue  # the archive changed since it was read: re-read and re-plan
        break
    else:
        raise storage.ConflictError(f"the archive {archive_path} kept changing; not updated")

    log.info("Ingested %d pending-question answer(s) from %s", ingested, pending_path)
    return ingested


# ---------------------------------------------------------------------------
# MCP-facing helpers
# ---------------------------------------------------------------------------


def list_unanswered(
    pending_path: Path,
    *,
    offset: int = 0,
    limit: int | None = None,
) -> list[dict]:
    """Return unanswered pending questions as dicts suitable for MCP output.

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
    items = [
        {
            "id": pq.id,
            "entity": pq.entity,
            "source": pq.source,
            "question": pq.question,
            "conflict_type": pq.conflict_type,
            "description": pq.description,
            "created_at": pq.created_at,
            # Issue athenaeum#912: "" for a detector-raised (tier4_escalate) block,
            # "agent" for one filed via `raise_pending_question` /
            # ``raise_decision``. Additive field — existing callers that
            # don't look at it are unaffected.
            "raised_by": pq.raised_by,
            **({"previous_answer": pq.previous_answer} if pq.previous_answer else {}),
        }
        for pq in parse_pending_questions(pending_path)
        if not pq.answered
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
    ref = source.strip() or "agent-raised"
    # Same escaping tier4_escalate applies to a header entity name, so an
    # entity containing a literal `"` or `\` round-trips through the header
    # grammar (`_HEADER_RE`) instead of corrupting it.
    escaped_entity = one_line(ent).replace("\\", "\\\\").replace('"', '\\"')
    header = f'## [{created_at}] Entity: "{escaped_entity}" (from {one_line(ref)})'

    for _attempt in range(_RMW_ATTEMPTS):
        existing_text_raw, existing_version = _read_versioned(pending_path)
        existing_text = existing_text_raw or ""
        # Issue athenaeum#2517: ids already in THIS file, so the fresh id minted
        # below for a brand-new block cannot collide with one already on disk.
        existing_ids = {
            pq.id
            for b in _split_blocks(existing_text)
            if (pq := _parse_block(b, quiet=True)) is not None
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
        lines.append(f"{_ID_SALT_PREFIX} {id_salt}")
        lines.append(f"{_RAISED_BY_PREFIX} {_RAISED_BY_AGENT}")
        block = ("\n".join(lines)).rstrip() + "\n"

        if existing_text.strip():
            new_content = existing_text.rstrip() + "\n\n---\n\n" + block
        else:
            new_content = "# Pending Questions\n\n" + block
        try:
            _write_text(pending_path, new_content, expect=existing_version)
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


def resolve_by_id(
    pending_path: Path,
    question_id: str,
    answer: str,
    *,
    answered_at: str | None = None,
    agent: str = "",
    unidentified: bool = False,
) -> dict:
    """Locate a block by id, flip ``[ ]`` -> ``[x]``, append the answer body.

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

    (The legacy ``block`` / ``error`` aliases this dict used to carry for
    ``resolved_block`` / ``message``-on-failure were removed in
    athenaeum#2460.)
    """
    for _attempt in range(_RMW_ATTEMPTS):
        text, version = _read_versioned(pending_path)
        if text is None:
            msg = f"pending questions file not found: {pending_path}"
            return {
                "ok": False,
                "error_code": "file_missing",
                "message": msg,
                "resolved_block": None,
            }

        blocks = _split_blocks(text)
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

        for block_index, block_text in enumerate(blocks, start=1):
            pq = _parse_block(block_text, block_index=block_index)
            if pq is None:
                rewritten_blocks.append(block_text)
                continue
            # Use ``pq.raw_block`` rather than the raw split text: for a block
            # recovered from a checkbox-less source, ``raw_block`` already
            # carries the synthesized ``- [ ]`` line, so the repair persists in
            # the rewritten file. For normal blocks the two are identical.
            if pq.id != question_id:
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
            msg = f"question id not found: {question_id}"
            return {
                "ok": False,
                "error_code": "id_not_found",
                "message": msg,
                "resolved_block": None,
            }

        primary_parts = ["# Pending Questions", *rewritten_blocks]
        primary_body = join_question_blocks(primary_parts)
        try:
            _write_text(pending_path, primary_body, expect=version)
        except storage.ConflictError:
            continue  # changed since it was read: re-read and look the question up again

        return {
            "ok": True,
            "error_code": None,
            "message": "ok",
            "resolved_block": new_block_text,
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
        match = _CHECKBOX_RE.match(line)
        if match and not answer_inserted:
            new_lines.append(f"- [x] {match.group('question').strip()}")
            new_lines.append("")
            new_lines.extend(_escaped_answer(answer))
            new_lines.append("")
            new_lines.append(f"{_ANSWERED_AT_PREFIX} {stamp}")
            answer_inserted = True
            continue
        new_lines.append(line)

    block = "\n".join(new_lines).rstrip() + "\n"
    if not (agent or unidentified):
        return block
    parsed = _parse_block(block, block_index=1)
    if parsed is None:
        return block
    # One line, whatever the id holds.
    who = f"agent:{' '.join(agent.split())}" if agent else "unknown"
    marker = f"{_ANSWERED_BY_PREFIX} {who} (answer {_answer_digest(parsed)})"
    at = f"\n{_ANSWERED_AT_PREFIX} {stamp}\n"
    head, _, tail = block.rpartition(at)
    return f"{head}{at}{marker}\n{tail}"
