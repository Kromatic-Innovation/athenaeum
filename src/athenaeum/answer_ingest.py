# SPDX-License-Identifier: Apache-2.0
"""Carry out the answers to pending questions (athenaeum#3332).

:mod:`athenaeum.answers` holds the record of a pending question: how a block is
written, parsed, raised and answered. This module does what an answer says. It
writes the ruling onto the source files and compiled pages, applies a ratified
field correction, sends a lost statement back into intake, and archives the
block, or holds it in place when its write-back could not happen
(athenaeum#1804).

Layering: orchestration (tier 7). It uses :mod:`athenaeum.resolutions`,
:mod:`athenaeum.corrections` and :mod:`athenaeum.pii_attribution`, which the
record module may not import.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import sys
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from athenaeum.corrections import PointerMemo
    from athenaeum.entity_index_cache import PageMemo
    from athenaeum.models import EntityIndex, TokenUsage
    from athenaeum.pii_attribution import PageScans
    from athenaeum.provider import LLMBackend
from athenaeum import storage
from athenaeum.answer_targets import Places
from athenaeum.answers import (
    ANSWERED_AT_PREFIX,
    ANSWERED_BY_PREFIX,
    ASKED_FROM_PREFIX,
    CHECKBOX_RE,
    FOLD_CONFLICT_TYPE,
    MEMBER_PATHS_RE,
    MEMBERS_INVOLVED_RE,
    NOTED_PREFIX,
    PAGES_AS_ASKED_PREFIX,
    RATIFY_TOKENS,
    REJECT_TOKENS,
    REOPENED_PREFIX,
    REWORD_MARK,
    RMW_ATTEMPTS,
    SUPERSEDED_ANSWER_PREFIX,
    UNESCAPE_RE,
    WRITEBACK_STATUS_RE,
    PendingQuestion,
    answer_body,
    answer_digest,
    asks_the_same,
    block_digest,
    cut_answer_reason,
    first_answer_token,
    join_question_blocks,
    parse_block,
    parse_pending_questions,
    ratify_or_reject,
    read_text,
    read_versioned,
    render_archive_block,
    resolve_by_id,
    says_the_same,
    split_question_blocks,
    write_text,
)
from athenaeum.answers_closed import record_closed_answer
from athenaeum.clock import now_iso
from athenaeum.decision_framing import (
    NOT_PRIVATE_VERDICT,
    PRIVACY_CONFLICT_TYPES,
    RULE_VERDICT,
    read_privacy_verdict,
)
from athenaeum.fingerprint import (
    _member_key_str,
    _pair_text_from_passages,
    extract_passages,
    normalize_side,
    record_resolution,
)
from athenaeum.note_rights import (
    ANSWER_FOLLOWS,
    KEPT_WHERE,
    NOT_LOOKED_UP,
    OPT_OUT,
    OTHER_TEXT,
    SEVERAL,
    answered_by_name,
    where_the_rest_is,
)
from athenaeum.page_labels import PUBLIC_REF_PREFIX, QUESTION_PREFIX
from athenaeum.privacy_decide import UndecidedText
from athenaeum.queue_privacy import (
    QueuePrivacy,
    cut_text,
    note_answered_page,
    page_of_address,
    revealed,
)
from athenaeum.sidecar_blocks import (
    one_line,
    outside_fences,
)
from athenaeum.storage import local
from athenaeum.stricter_note import (
    LabelRefusedError,
    keep_pointers,
    label_rule,
    labels_differ,
    takes_unlabelled,
)
from athenaeum.triage_settled import HELD_MESSAGE, held_by

log = logging.getLogger(__name__)

#: How many ``-N`` suffixes a colliding answer note name tries before giving up.
_MAX_ANSWER_NAME_ATTEMPTS = 1000

#: What a read of a file that is gone or unreadable can raise (``OSError`` on
#: the old direct reads; the storage layer adds a refusal and a bad-name error).
_READ_ERRORS = (OSError, local.LocalRefusal, storage.BackendKeyError)
#: What withholding a value raises when its private place cannot be used.
_WITHHOLD_ERRORS = (*_READ_ERRORS, storage.AccessDenied, UndecidedText)
_NOTED_LINE_RE = re.compile(r"^\*\*Noted\*\*: (?P<digest>[0-9a-f]{12})$", re.MULTILINE)


class _CannotWithhold(Exception):
    """A value of a question could not be put away, so its text cannot be written."""


# ---------------------------------------------------------------------------
# Ingest pipeline
# ---------------------------------------------------------------------------


#: The last line of an answered block that has been applied and is on its way to the
#: archive. The digest is of the block above it, so a block edited since is not one.
_ARCHIVING_RE = re.compile(r"\n\*\*Archiving\*\*: (?P<digest>[0-9a-f]{16})[ \t]*\Z")
#: What :func:`render_archive_block` adds below a block.
_ARCHIVE_TRAILER_RE = re.compile(
    r"\n\n(?:\*\*Write-back\*\*: [^\n]*\n\n)?\*\*Archived\*\*: [0-9T:.Z+-]+\s*\Z"
)

#: That line with the trailer above it, wherever an edit has left them.
_STALE_MARK_RE = re.compile(
    r"(?:(?:\n+\*\*Write-back\*\*: [^\n]*)?\n+\*\*Archived\*\*: [0-9T:.Z+-]+[ \t]*)?"
    r"\n+\*\*Archiving\*\*: [0-9a-f]{16}[ \t]*(?=\n|\Z)"
)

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


def _sighting_held_line(reason: str, iso_ts: str) -> str:
    return (
        f"**Write-back**: held — {one_line(reason)} as of {iso_ts}; "
        'change "held" to "waived" to archive without a write'
    )


def _slugify(name: str) -> str:
    """Turn an entity name into a filesystem-safe slug."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "entity"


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
        UNESCAPE_RE.sub(r"\1", line)
        for line in pq.answer_lines
        if not WRITEBACK_STATUS_RE.match(line)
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


def _privacy_outcome(
    store: storage.StorageFacade, config: dict[str, Any] | None, pq: PendingQuestion
) -> tuple[str, str]:
    """Close the question about a withheld value whose answer ``decisions answer`` applied.

    The file is synced and does not show who wrote in it. So an answer written into it is
    applied only when it keeps the value private and changes no setting. The others are never
    applied from here, whatever the question says about itself: ``reopen`` opens the question
    again and says how to answer it.
    """
    from athenaeum.privacy_questions import (
        CLOSED_BY_A_RUN,
        settle_question,
        settled_before,
        withdrawn_rightly,
    )

    answer = answer_body(pq)
    if answer.startswith("withdrawn: ") and withdrawn_rightly(store, config, pq):
        return "closed", "its page was retired; the value stays private"
    verdict = read_privacy_verdict(pq.conflict_type, answer)
    if verdict in (RULE_VERDICT, NOT_PRIVATE_VERDICT):
        if settled_before(store, config, pq):
            return "applied", "it was settled before; nothing is changed"
        return "reopen", "this answer is not taken from this file. Give it in a terminal with: " + (
            privacy_answer_command(store, pq.id, verdict)
        )
    if (pq.answered_by_agent or pq.answerer_unknown) and answer not in CLOSED_BY_A_RUN:
        return "reopen", "only a person may answer this question"
    outcome, detail = settle_question(store, config, pq, answer)
    return {"refused": "reopen", "forbidden": "held"}.get(outcome, outcome), detail


def privacy_answer_command(store: storage.StorageFacade, question_id: str, verdict: str) -> str:
    """The command with which the owner gives *verdict* to a question."""
    said = json.dumps({"verdict": verdict})
    root = shlex.quote(str(store.directory()))
    return (
        f"athenaeum decisions answer --type question --id {question_id} "
        f"--answer {shlex.quote(said)} --shown-fingerprint current --path {root}"
    )


def _coordinate_outcome(pq: PendingQuestion) -> tuple[str, str]:
    if answer_body(pq).startswith(_COORDINATE_APPLIED_PREFIXES):
        return "applied", "the coordinate answer was applied when it was submitted"
    return "held", (
        "a coordinate batch takes a structured answer; submit it with "
        "`athenaeum decisions answer`"
    )

# Issue athenaeum#2705: a `classification_failed` notice (raised by the
# athenaeum#1126 address gate in `compile_file.process_one` /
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
    for m in MEMBER_PATHS_RE.finditer(outside_fences(raw_block)):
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
    for m in MEMBERS_INVOLVED_RE.finditer(outside_fences(raw_block)):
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

    Returns ``"privacy"`` for the question about a withheld value (athenaeum#4000, applied
    by :func:`athenaeum.privacy_questions.settle_question`), ``"agent"`` for an
    agent-raised block (:func:`raise_pending_question`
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
    if pq.conflict_type in PRIVACY_CONFLICT_TYPES:
        return "privacy"
    if pq.raised_by == "agent":
        return "agent"
    if pq.conflict_type == FOLD_CONFLICT_TYPE:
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


def parse_correction_answer(pq: PendingQuestion) -> str | None:
    """Classify ``pq``'s answer as the closed ratify/reject token (issue
    athenaeum#1850), or ``None`` when it is neither.

    Takes the first non-blank line of :func:`answer_body` (already strips
    the ``**Write-back**:`` stamp line, ``**Member paths**:``, ``Members
    involved:``, ``Passage N:``), splits off the first whitespace/colon
    -delimited token, lowercases it, and strips a single trailing ``.``/``!``.
    ``None`` covers an empty answer body and any unrecognized token — both
    mean "hold", never "guess"; the caller
    (:func:`_apply_field_correction`) never falls back to treating an
    unrecognized token as either verdict.
    """
    return ratify_or_reject(answer_body(pq))


def _parse_reingest_dismissal(answer_body: str) -> str | None:
    """Return the dismissal token leading *answer_body*, or ``None`` (athenaeum#2705).

    Same first-token rule as :func:`parse_correction_answer`
    (:func:`first_answer_token`). Only a token in
    :data:`_REINGEST_DISMISS_TOKENS` counts -- any other answer is a ruling
    to apply, never guessed to be a dismissal.
    """
    token = first_answer_token(answer_body)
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
            text = read_text(path)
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
        f"and {ANSWER_FOLLOWS}"
    )


#: An answer that keeps a statement about an address and says nothing else.
_KEEP_RE = re.compile(r"(?:yes|keep(?: it)?|approved?|confirm(?:ed)?)", re.IGNORECASE)


def _page_of_the_address(
    pq: PendingQuestion, answer_body: str, store: storage.StorageFacade, location: str | None
) -> str:
    """The uid of the page a statement about an address goes to, or ``""``.

    For a question whose note was written by somebody who may not know whose the address is
    (:mod:`athenaeum.note_rights`), once a person said to keep the statement.
    """
    if pq.answered_by_agent or not (
        KEPT_WHERE in pq.question or pq.question.startswith(OPT_OUT)
    ):
        return ""
    if not _KEEP_RE.fullmatch(_bare_text(answer_body)):
        return ""  # it says more, such as who it is; the librarian reads that
    return page_of_address(pq.question, store, location)


def _apply_opt_out(
    pq: PendingQuestion,
    statement: str,
    answer_body: str,
    store: storage.StorageFacade,
    index: "EntityIndex | None",
    location: str | None,
    config: dict[str, Any] | None,
) -> tuple[str, str]:
    """Mark the page a request not to be emailed is about, once a person said which.

    The mark is :func:`athenaeum.tier0_marks.mark_do_not_email`'s. The address itself is not
    in the reason: the page does not hold it.
    """
    from athenaeum.models import parse_frontmatter
    from athenaeum.pii import find_do_not_email_request, find_inline_emails

    if answered_by_name(pq.question):
        return _mark_the_named(pq, statement, answer_body, store, index, config)
    uid = _page_of_the_address(pq, answer_body, store, location)
    path = index.get_by_uid(uid) if index is not None and uid else None
    pages = {path: uid} if path is not None else {}
    if index is not None and not uid and not pq.answered_by_agent:
        pages = _pages_named(index, answer_body)
        if len(pages) > 1:
            return "held", _which_page(pages)
    if not pages:
        return "held", (
            "no page was marked; answer with the name of the page of the person who asks "
            "not to be emailed"
        )
    meta, text = parse_frontmatter(statement)
    addresses: dict[str, str] = {}
    text = storage.pointer_pattern().sub(
        lambda found: addresses.setdefault(found[0], f"a{len(addresses)}@withheld.invalid"), text
    )
    request = find_do_not_email_request(text)
    # Never the whole note: the page may be seen by others than the question is.
    reason = "asked for in a note" if request is None else request.reason
    for address in find_inline_emails(reason):
        reason = reason.replace(address, "the address")
    observed = (meta or {}).get("observed_at") or pq.created_at
    return _mark_pages(pages, cut_text(reason, 300), observed, store, config)


def _mark_pages(
    pages: dict[Path, str],
    reason: str,
    observed_at: object,
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
) -> tuple[str, str]:
    """Mark *pages*, which are given with their uids: all of them, or none when one of them
    cannot be marked. What is wrong with a page holds its question and stops no other."""
    from athenaeum.tier0_marks import mark_do_not_email

    changed = 0
    for dry_run in (True, False):
        for path, uid in pages.items():
            try:
                if not uid:
                    return "held", f"no page was marked; the page {path.name} has no uid"
                marked = mark_do_not_email(
                    uid,
                    path,
                    reason=reason,
                    observed_at=observed_at,
                    store=store,
                    config=config,
                    dry_run=dry_run,
                )
            except storage.ReadOnlySurfaceError as exc:
                return "held", str(exc)
            except ValueError:  # pydantic's too; its text quotes the page
                return "held", f"the page {path.name} has frontmatter that is not valid"
            if marked is None:
                return "held", f"the page {path.name} has no frontmatter to mark"
            changed += marked[1] and not dry_run
    return "marked", (
        f"marked do_not_email: {len(pages)} page(s)"
        f"{'' if changed == len(pages) else f', {len(pages) - changed} of them before'}"
    )


#: A name with the uid behind it, as the listing writes whose an address is.
_NAME_AND_UID = re.compile(r"(?P<name>.*?)\s*\((?P<uid>[^()\s]+)\)")


def _pages_named(index: "EntityIndex", said: str) -> dict[Path, str]:
    """The pages *said* names, with their uids: by name or alias, by uid, or by both as the listing
    writes them. More than one when several have the name."""
    for wanted in dict.fromkeys((said.strip(), said.strip().rstrip("."))):
        if pages := index.pages_called(wanted) if wanted else {}:
            return pages
        both = _NAME_AND_UID.fullmatch(wanted)
        given = both["uid"] if both else wanted
        for uid in dict.fromkeys((given, given.lower())):
            path = index.get_by_uid(uid) if uid else None
            if path is not None and (both is None or path in index.pages_called(both["name"])):
                return {path: uid}
    return {}


def _which_page(pages: dict[Path, str]) -> str:
    from athenaeum.models import is_tombstone, parse_frontmatter, parse_superseded_by

    shown = []
    for path, uid in pages.items():
        meta, _ = parse_frontmatter(read_text(path) or "")
        gone = " (superseded)" if parse_superseded_by(meta) else ""
        gone = " (retired or merged)" if is_tombstone(meta) else gone
        said = uid or f"the page {path.name}, which has no uid and cannot be marked"
        shown.append(f"{said}{gone}")
    return (
        f"no page was marked; {len(pages)} pages have that name, so answer with the uid of the "
        f"one that is meant: {', '.join(shown)}"
    )


def _drops_the_request(pq: PendingQuestion, answer: str, index: "EntityIndex | None") -> bool:
    """Whether *answer* to a request not to be emailed says to drop it. The name of a page can
    begin with such a word, or be one; only the word the question offers is never a name."""
    if _bare_text(answer) == "dismiss":
        return True
    if not _is_dismissal(answer):
        return False
    return index is None or not _pages_named(index, answer)


def _mark_the_named(
    pq: PendingQuestion,
    statement: str,
    answer_body: str,
    store: storage.StorageFacade,
    index: "EntityIndex | None",
    config: dict[str, Any] | None,
) -> tuple[str, str]:
    """Mark each page the answer names, for a request in a note with several addresses, or with
    one that may be somebody else's.

    No page is marked while one of the names is unknown. The reason names the question and
    not the sentence, which can name the others.
    """
    from athenaeum.models import parse_frontmatter

    found: dict[Path, str] = {}
    unknown = index is None or pq.answered_by_agent != ""
    for line in filter(str.strip, answer_body.splitlines() if index is not None else ()):
        said = line.strip().removeprefix("- ")
        assert index is not None
        last, comma, first = said.partition(",")
        # A name can have a comma or an "and" in it, or be written "Quill, Ada".
        whole = _pages_named(index, said) or (
            _pages_named(index, f"{first.strip()} {last}") if comma else {}
        )
        parts = [whole] if whole else [_pages_named(index, n) for n in _BETWEEN_NAMES.split(said)]
        for pages in parts:
            if len(pages) > 1:
                return "held", _which_page(pages)
            unknown = unknown or not pages
            found.update(pages)
    if unknown or not found:
        return "held", (
            "no page was marked; answer with the name of the page of each person who asks not "
            "to be emailed, one name on a line"
        )
    meta, _ = parse_frontmatter(statement)
    about = "several addresses" if SEVERAL in pq.question else "several people"
    reason = f"asked for in a note about {about} (question {pq.id})"
    observed = (meta or {}).get("observed_at") or pq.created_at
    return _mark_pages(found, reason, observed, store, config)


#: What stands between two names on one line of an answer.
_BETWEEN_NAMES = re.compile(r"\s*[,;&]\s*(?:and\s+)?|\s+and\s+", re.IGNORECASE)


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


def _answer_alike(pending_path: Path) -> None:
    """Give the answer somebody typed under one question to the open ones with an equal note."""
    text = read_versioned(pending_path)[0] or ""
    if NOT_LOOKED_UP not in text and OPT_OUT not in text:
        return
    questions = parse_pending_questions(pending_path)
    open_ones = {key: pq for pq in questions if not pq.answered and (key := says_the_same(pq))}
    for pq in questions if open_ones else []:
        key = says_the_same(pq)
        if key in open_ones and pq.answered and answer_body(pq):
            resolve_by_id(
                pending_path,
                open_ones.pop(key).id,
                answer_body(pq),
                agent=pq.answered_by_agent,
                unidentified=pq.answerer_unknown,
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
    index_of: "Callable[[], EntityIndex | None] | None" = None,
    config: dict[str, Any] | None = None,
    alike: Sequence[PendingQuestion] = (),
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

    - ``"marked"`` -- a request not to be emailed: the page is marked, and nothing is
      re-submitted.
    - ``"held"`` -- the same, and no page to mark was found. The question stays, until
      the answer to one of *alike*, the questions that ask the same, settles it.

    *lost_note* (athenaeum#4242) is an ordinary question whose note is gone and
    that names no page: the text the question stored goes back into intake with
    the answer. The outcome is ``"closed"`` when the answer is a dismissal or
    means nothing without the note.
    """
    raw_root = store.directory("raw", location=location)
    answer_text = answer_body(pq)
    if not answer_text:
        return "dismissed", "empty answer — nothing re-submitted"
    token = None if lost_note else _parse_reingest_dismissal(answer_text)
    if pq.question.startswith(OPT_OUT) and index_of is not None and not lost_note:
        token = "dismiss" if _drops_the_request(pq, answer_text, index_of()) else None
    if token is not None:
        return "dismissed", f"answer {token!r} directs no page write — nothing re-submitted"

    if lost_note:
        gone = f"the note raw/{pq.source} is gone"
        statement = pq.observation.strip() or "\n\n".join(extract_passages(pq.raw_block))
        origin = "stored text"
        if archived is not None and (pq.id, answer_body(pq)) in archived:
            return "reingested", f"{gone}; this answer was already re-submitted"
        if _is_dismissal(answer_text):
            return "closed", f"{gone} and the answer {one_line(answer_text)!r} asks for no change"
        if _is_bare_verdict(answer_text):
            return "closed", f"{gone} and the answer {answer_text!r} means nothing without it"
    else:
        statement, origin = _retained_reingest_statement(pq, roots)
    # A question from before :mod:`athenaeum.queue_privacy` holds the note as it was written.
    try:
        statement = QueuePrivacy(store, None, location=location).text(statement)
    except _WITHHOLD_ERRORS as exc:
        raise _CannotWithhold(type(exc).__name__) from exc
    if not statement and _is_bare_verdict(answer_text):
        return (
            "unrecoverable",
            f"no retained copy of the statement and source ref raw/{pq.source} "
            "no longer resolves, so the answer cannot be applied — re-submit "
            "the fact by hand if it still matters",
        )

    if pq.question.startswith(OPT_OUT) and index_of is not None:
        outcome = _apply_opt_out(pq, statement, answer_text, store, index_of(), location, config)
        for other in alike if outcome[0] == "held" else ():
            said = answer_body(other)
            if other.id != pq.id and said and _drops_the_request(other, said, index_of()):
                return "dismissed", "another note asks the same, and that was dismissed"
            if other.id != pq.id and said:
                again = _apply_opt_out(other, statement, said, store, index_of(), location, config)
                outcome = again if again[0] == "marked" else outcome
        return outcome
    if owner := _page_of_the_address(pq, answer_text, store, location):
        # Not in the note: it has the pointer of the address, and may be committed.
        note_answered_page(store, config, pq.id, owner)
    reingest_dir = raw_root / _REINGEST_DIR
    # `pq.id` is 12 hex chars; its first 8 make the name match intake's
    # canonical `<ts>-<8hex>.md` shape (`intake.RAW_FILE_RE`), and are what
    # makes a re-run after a crash find the note it already wrote.
    id8 = pq.id[:8]
    reingest_files = storage.dir_view(reingest_dir).files
    note = (
        _render_reingest_note(pq, statement, answer_text, resolved_at)
        if statement
        else _render_carried_note(pq, answer_text, resolved_at)
    )
    target = reingest_dir / f"{filename_ts}-{id8}.md"
    for _attempt in range(RMW_ATTEMPTS):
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
        | RATIFY_TOKENS
        | REJECT_TOKENS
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
            lines = answer_body(pq).splitlines()
            said = [line for line in lines if not line.startswith("**Archived**")]
            found.add((pq.id, "\n".join(said).strip()))
        memo.append(found)
    return memo[0]


def _settled_hold(pq: PendingQuestion, roots: list[Path], redirects: dict[Path, Path]) -> str:
    """Why the answer to *pq* has to wait for a person, or ``""`` (athenaeum#4361).

    A verdict that retires or deletes a page is not taken from an agent, or from somebody
    unknown, while triage's own answer about that page is unconfirmed.
    """
    from athenaeum.resolutions import ENACTING_ACTIONS

    if not (pq.answered_by_agent or pq.answerer_unknown) or pq.compiled_page:
        return ""
    verdict, _remainder = _parse_verdict(answer_body(pq))
    if verdict not in ENACTING_ACTIONS and verdict not in _HISTORICAL_VERDICTS:
        return ""
    paths = _resolve_source_files(_block_source_refs(pq), roots)
    held = held_by(redirects.get(path, path) for path in paths)
    return f"{HELD_MESSAGE} ({held})" if held else ""


def _applied_note(pq: PendingQuestion) -> str:
    """The note a killed pass wrote for *pq*, when its answer was added to since."""
    verdict, remainder = _parse_verdict(pq.applied_answer)
    return ((remainder if verdict is not None else "") or pq.applied_answer).strip()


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
    source files edited. A write-back failure must not block the
    provenance/archive path, so it is logged and never raised, except a page held for a
    value nobody cleared (:class:`~athenaeum.storage.HeldPublicWrite`, athenaeum#4002):
    the caller then keeps the question open.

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
        answer_text = answer_body(pq)
        if not answer_text:
            return 0

        refs = _block_source_refs(pq)
        member_paths = _resolve_source_files(refs, roots)
        if redirects:
            member_paths = list(dict.fromkeys(redirects.get(p, p) for p in member_paths))
        if not member_paths:
            return 0

        # athenaeum#4490: an answer has no label, so it is not written onto a page that
        # takes no unlabelled text; and no edit may carry text between pages whose labels
        # differ.
        if pq.compiled_page or _parse_verdict(answer_text)[0] not in ENACTING_ACTIONS:
            rule = label_rule(config, roots[0].parent)
            if not all(takes_unlabelled(p, rule) for p in member_paths):
                raise LabelRefusedError(
                    "a page of this answer has a label that takes no unlabelled text "
                    "(privacy.labels)"
                )
            if labels_differ(member_paths, rule):
                client = None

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
                pq, member_paths[0], answer_text, client=client, config=config, usage=usage
            )

        verdict, remainder = _parse_verdict(answer_text)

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
            # A page held from an agent was refused before this (:func:`_settled_hold`).
            result = enact_resolution(proposal, member_paths, by_person=True)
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
                    text, version = read_versioned(path)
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
                    answer_text, source_pairs, passages, client, config, usage=usage
                )
                if proposed:
                    edited = 0
                    for path, new_body in proposed.items():
                        new_body = keep_pointers(dict(source_pairs).get(path), new_body)
                        meta = path_to_meta.get(path, {})
                        text_out = (
                            render_frontmatter(meta) + "\n" + new_body if meta else new_body
                        )
                        try:
                            write_text(path, text_out, expect=path_to_version.get(path))
                        except storage.ConflictError:
                            # Changed since it was read: the proposal was made
                            # against stale text, so re-plan against the fresh one.
                            if not _replan_freetext_edit(
                                path, answer_text, passages, client, config, usage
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

        note = remainder if verdict is not None else answer_text
        note = (note or answer_text).strip()
        if not note:
            return 0
        edited = 0
        for path in member_paths:
            for _attempt in range(RMW_ATTEMPTS):
                try:
                    text, version = read_versioned(path)
                except (*_READ_ERRORS, UnicodeDecodeError):
                    text, version = None, None
                if text is None:
                    log.warning("answers: source missing/unreadable: %s", path)
                    break
                meta, body = parse_frontmatter(text)
                new_body = _annotate_body(body, note, replaces=_applied_note(pq))
                if new_body == body:
                    break
                try:
                    write_text(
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
    except (storage.HeldPublicWrite, LabelRefusedError):
        raise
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

    body = answer_body(pq)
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

    for _attempt in range(RMW_ATTEMPTS):
        try:
            text, version = read_versioned(path)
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
            write_text(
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

    for _attempt in range(RMW_ATTEMPTS):
        try:
            text, version = read_versioned(page_path)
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
        if new_body is not None:
            new_body = keep_pointers(body, new_body)
        if new_body is not None and new_body != body:
            write_text(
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
    new_body = _annotate_body(body, note, replaces=_applied_note(pq))
    if new_body == body:
        return 0
    write_text(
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
    answer_token = parse_correction_answer(pq)
    if answer_token is None:
        return "held", "answer is not a recognized ratify/reject token"

    description = revealed(pq.description, store).replace(storage.REVEALED_MARK, "")
    parsed = corrections.parse_escalated_correction(description)
    if isinstance(parsed, str):
        # With a value missing it cannot match its id. A reject needs no value.
        unread = corrections.withheld_correction_id(description)
        if unread is None:
            return "held", parsed
        if answer_token == "reject":
            who = "answerer unknown:" if pq.answerer_unknown else "operator"
            return "rejected", f"{who} rejected correction {unread}; no write"
        return "held", (
            "the value withheld from this question could not be read; "
            "make its private place readable, or answer reject"
        )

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
    body = answer_body(pq)
    if not body or not _block_source_refs(pq):
        return False
    return bool(pq.compiled_page) or _parse_verdict(body)[0] is None


def _ratifies_a_field_correction(blocks: list[str], *, quiet: bool = False) -> bool:
    """Whether any block is a field correction this run would ratify (athenaeum#3162).

    Mirrors the loop's own dispatch: a parseable block of the
    ``field-correction`` write-back class, not previously waived, whose answer
    is the ``ratify`` token. Only blocks that mention ``field-correction`` are
    parsed, and with the caller's *quiet*: :func:`parse_block` warns about a
    malformed header once per process, so parsing every block here would
    consume the warning the loop is meant to print.
    """
    for block_index, block_text in enumerate(blocks, start=1):
        if "field-correction" not in block_text:
            continue
        pq = parse_block(block_text, quiet=quiet, block_index=block_index)
        if pq is None or _writeback_class(pq) != "field-correction":
            continue
        status_match = WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
        if status_match and status_match.group("state").lower() == "waived":
            continue
        if parse_correction_answer(pq) == "ratify":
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
        old, version = read_versioned(path)
        if old is None or not all(mark in old for mark in marks):
            continue
        new = _render_answer_raw_file(pq, iso_ts)
        if _said(new) != _said(old):
            write_text(path, new, expect=version)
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


def _held_block(pq: PendingQuestion, held_line: str) -> str:
    """*pq*'s block with *held_line* below it and a note of the answer it is about."""
    block = f"{pq.raw_block.rstrip()}\n\n{one_line(held_line)}"
    # As the next pass reads it: a rule that ended the answer now has a line below it.
    held = parse_block(_without_stale_mark(block), quiet=True) or pq
    return f"{block}\n{NOTED_PREFIX} {answer_digest(held)}\n"


def _mark_archiving(rendered: str) -> str:
    """The archive entry *rendered*, as it stands in the queue until it is archived."""
    entry = rendered.rstrip()
    return f"{entry}\n**Archiving**: {block_digest(entry)}"


def _entry_being_archived(raw_block: str) -> str | None:
    """The archive entry an earlier pass left in the queue as *raw_block*, if it is one."""
    match = _ARCHIVING_RE.search(raw_block)
    if match is None:
        return None
    entry = raw_block[: match.start()]
    return entry + "\n" if block_digest(entry) == match.group("digest") else None


def _without_stale_mark(block: str) -> str:
    """*block* without the archiving lines, when it was edited after they were added."""
    if _entry_being_archived(block) is not None:
        return block
    return _STALE_MARK_RE.sub("", block)


def _applied_before(block: str) -> str:
    """The answer already applied from *block*, when text was only added below its mark."""
    match = re.search(r"\n\*\*Archiving\*\*: [0-9a-f]{16}", block)
    entry = _entry_being_archived(block[: match.end()]) if match else None
    if entry is None:
        return ""
    pq = parse_block(_ARCHIVE_TRAILER_RE.sub("", entry), quiet=True)
    return answer_body(pq) if pq is not None else ""


def _written_note(
    store: storage.StorageFacade, slug: str, text: str, location: str | None = None
) -> str | None:
    """The name of the answer note that already says *text*, whenever it was written.

    A pass that was killed after writing the note left the question in the queue.
    The store may have added its own provenance to the note's frontmatter.
    """
    answers_dir = _answers_dir_of(store, location)
    head, _, body = text.partition("\n---\n\n")
    wanted = {line for line in head.splitlines() if not line.startswith("resolved_at: ")}
    for info in storage.dir_view(answers_dir).files.list(pattern=f"*-{slug}*.md", recursive=False):
        found = read_text(answers_dir / info.key.name)
        found_head, _, found_body = (found or "").partition("\n---\n\n")
        said = set(found_head.splitlines())
        same_answerer = all(line in wanted for line in said if line.startswith("answered_by: "))
        if wanted <= said and same_answerer and found_body.strip() == body.strip():
            return info.key.name
    return None


def _deleted_before(
    pq: PendingQuestion, roots: list[Path], noted: Callable[[], str | None], *, marked: bool
) -> tuple[bool, str | None]:
    """``(done, why held)`` for an answer that deletes one file of a pair.

    The files are told apart by their order among those that are there, so once a
    killed pass has deleted one, the same answer would delete the next. *noted* names
    the answer note an earlier pass got as far as writing, if there is one. *marked*
    says that a pass had applied the block before it was edited: then nothing is
    deleted, whatever is there now.
    """
    from athenaeum.resolutions import _ENACT_DELETE_INDEX

    target = _ENACT_DELETE_INDEX.get(_parse_verdict(answer_body(pq))[0] or "")
    if target is None or pq.compiled_page:
        return False, None
    refs = list(dict.fromkeys(ref for r in _block_source_refs(pq) if (ref := r.strip())))
    if marked:
        return False, (
            f"an earlier pass had applied this answer before it was edited, so it may have "
            f"deleted a file already; the files are {', '.join(refs)}; to delete one now, "
            "remove the Archiving line"
        )
    missing = [ref for ref in refs if not _resolve_source_files([ref], roots)]
    if len(refs) > 1 and refs[0] in missing and refs[0].startswith("wiki/"):
        # The page a detector names; it is no side of the pair and never resolves here.
        missing.remove(refs.pop(0))
    if not missing or not noted():
        return False, None
    if len(refs) <= 2:
        return target < len(refs) and refs[target] in missing, None
    return False, (
        f"an earlier pass may have deleted a file for this answer already; missing: "
        f"{', '.join(missing)}"
    )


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


def _with_pages_as_asked(raw_block: str, value: str, *, note: str = "") -> str:
    """*raw_block* with a ``**Pages as asked**:`` line (and *note*) added."""
    added = [f"{PAGES_AS_ASKED_PREFIX} {value}", *([note] if note else [])]
    lines = raw_block.split("\n")
    at = next(
        (i for i, line in enumerate(lines) if line.startswith("**Conflict type**:")),
        len(lines),
    )
    return "\n".join([*lines[:at], *added, *lines[at:]])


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
        ANSWERED_AT_PREFIX,
        ANSWERED_BY_PREFIX,
        PAGES_AS_ASKED_PREFIX,
        REOPENED_PREFIX,
        ASKED_FROM_PREFIX,
        NOTED_PREFIX,
        "**Write-back**:",
    )
    kept = [line for line in lines if not line.strip().startswith(dropped)]
    for i, line in enumerate(kept):
        if CHECKBOX_RE.match(line):
            kept[i] = f"- [ ] {pq.question}"
            break
    answer = " ".join(answer_body(pq).split())
    why = why or (
        "the pages could not be shown to read as they did when this was asked, "
        "so please answer again"
    )
    note = f"{SUPERSEDED_ANSWER_PREFIX} {answer} -- not applied: {why}"
    reopened = f"{REOPENED_PREFIX} {now_iso()}"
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
    for _attempt in range(RMW_ATTEMPTS):
        fresh, version = read_versioned(pending_path)
        kept: list[str] = []
        for block in split_question_blocks(fresh or ""):
            pq = parse_block(block, quiet=True)
            original = pq.raw_block if pq is not None else block
            if original in archived:
                continue
            kept.append(held_rewrites.get(original, block if pq is None else pq.raw_block))
        body = join_question_blocks(["# Pending Questions", *kept])
        try:
            write_text(pending_path, body, expect=version)
        except storage.ConflictError:
            continue
        return
    raise storage.ConflictError(f"{pending_path} kept changing; the rewrite was not applied")


def _add_to_archive(archive_path: Path, entries: list[tuple[str, str]]) -> int:
    """Put *entries* (``(entity, archive entry)``) at the top of the archive.

    A block the archive already holds is not added again: a person may have pasted
    it back, or an earlier pass was killed after this step. Returns how many were added.
    """
    for _attempt in range(RMW_ATTEMPTS):
        archive_text, archive_version = read_versioned(archive_path)
        existing = archive_text or ""
        added: list[str] = []
        for entity, rendered in entries:
            block = _ARCHIVE_TRAILER_RE.sub("", rendered).rstrip()
            ends = (f"{block}\n\n**Write-back**:", f"{block}\n\n**Archived**:")
            if any(end in text for end in ends for text in (existing, *added)):
                print(
                    f"[warn] skipping duplicate archive entry for entity={entity}",
                    file=sys.stderr,
                )
                log.info("Skipping duplicate archive entry for entity=%s", entity)
                continue
            added.append(rendered)
        if not added:
            return 0

        # Newest first, under the header.
        combined = "# Answered Questions\n\n" + "\n\n---\n\n".join(added)
        rest = existing
        if existing.startswith("# Answered Questions"):
            _, _, rest = existing.partition("\n")
        combined += "\n\n---\n\n" + rest.lstrip() if existing.strip() else "\n"
        try:
            write_text(archive_path, combined, expect=archive_version)
        except storage.ConflictError:
            continue  # the archive changed since it was read: re-read and re-plan
        return len(added)
    raise storage.ConflictError(f"the archive {archive_path} kept changing; not updated")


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
            :func:`parse_block`) and, in combination with the caller
            raising the level of the ``athenaeum.answers`` and
            ``athenaeum.answer_ingest`` loggers, the per-block
            ``log.warning`` noise this function and ``parse_block`` both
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
    _answer_alike(pending_path)
    text, pending_version = read_versioned(pending_path)
    if text is None:
        return 0
    blocks = split_question_blocks(text)
    if not blocks:
        return 0
    #: The answered questions that ask the same, and what became of the first of them.
    alike: dict[tuple[str, ...], list[PendingQuestion]] = {}
    for twin in parse_pending_questions(pending_path) if NOT_LOOKED_UP in text else []:
        if twin.answered and (key := asks_the_same(twin)) is not None:
            alike.setdefault(key, []).append(twin)
    outcomes: dict[tuple[tuple[str, ...], str], tuple[str, str]] = {}
    # The text to look for in the queue file, where it is not the text to work on.
    in_file = {_without_stale_mark(block): block for block in blocks}
    blocks = list(map(_without_stale_mark, blocks))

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
    # ``(entity, archive entry)`` of every block that leaves the queue on this run.
    archived_new: list[tuple[str, str]] = []
    # Their blocks as the queue holds them once each is marked as applied.
    marked: set[str] = set()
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

    def wait_for_private_place(pq: PendingQuestion, why: str) -> None:
        """Leave the answered *pq* as it is for a later pass; the other answers go on."""
        unanswered.append(pq)
        log.warning(
            "answers: %s waits: a private value in it could not be put away (%s)", pq.id, why
        )
        if report is not None:
            report.held += 1
            report.could_not_apply.append(
                f"{pq.id}: a private value in it could not be put away ({why})"
            )

    for block_index, block_text in enumerate(blocks, start=1):
        if report is not None:
            report.blocks_done = block_index - 1
        pq = parse_block(block_text, quiet=quiet, block_index=block_index)
        if pq is None:
            # Malformed — preserve as-is in the primary file so the human
            # can see + fix it. Do not archive. Left as an unconditional
            # log.warning (issue athenaeum#1446): under `quiet`, the CLI
            # caller raises the `athenaeum.answer_ingest` logger's level rather
            # than this function structurally deleting the call, so the
            # record stays visible to caplog-style capture.
            # athenaeum#4164: `parse_block` already reported the block.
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

        if pq.answered and (entry := _entry_being_archived(pq.raw_block)) is not None:
            # An earlier pass applied this answer and was cut short before the
            # question had left the queue: only the move is left to finish.
            archived_new.append((pq.entity, entry))
            marked.add(pq.raw_block)
            ingested += 1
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
                    asked_from = f"{ASKED_FROM_PREFIX} {when}"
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
        status_match = WRITEBACK_STATUS_RE.search(outside_fences(pq.raw_block))
        existing_state = status_match.group("state").lower() if status_match else None

        will_hold = False
        repeated = False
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
        # A heading cuts the block there, so an answer written below it is not part
        # of this block, and archiving would leave that text behind in the queue.
        stranded = existing_state != "waived" and cut_answer_reason(
            pq, blocks[block_index] if block_index < len(blocks) else None
        )
        marked_text = in_file.get(block_text, block_text)
        was_marked = marked_text != block_text
        if was_marked:
            pq = replace(pq, applied_answer=_applied_before(marked_text))
        deleted_before, unsure = False, None
        # What the note about the answer says of the question: one from before
        # athenaeum.queue_privacy can name a value.
        step = QueuePrivacy(store, config, location=location)
        try:
            clean = step.question(pq)
            clean_block = step.text(pq.raw_block) if pq.fingerprint else ""
        except _WITHHOLD_ERRORS as exc:
            wait_for_private_place(pq, type(exc).__name__)
            continue
        if writeback_class == "source" and existing_state != "waived" and not stranded:
            note = _render_answer_raw_file(clean, iso_ts)
            deleted_before, unsure = _deleted_before(
                pq,
                source_roots,
                partial(_written_note, store, _slugify(clean.entity), note, location),
                marked=was_marked,
            )
            if unsure and was_marked and existing_state == "held":
                unanswered.append(pq)  # as it is, with its mark
                if report is not None:
                    report.held += 1
                continue
            if deleted_before and existing_state == "held":
                deleted_before, unsure = False, "the file this answer deletes is missing"
        acts_on_files = writeback_class in ("source", "reingest")
        # athenaeum#4490: a question about a stricter note names the note's card, not a
        # file. Its note is never "gone", and its answer goes nowhere without the label.
        # athenaeum#4583: one about a private page names no file either.
        about_private = acts_on_files and pq.source.startswith(PUBLIC_REF_PREFIX)
        kept_off = about_private or (acts_on_files and pq.source.startswith(QUESTION_PREFIX))
        if acts_on_files and existing_state != "waived" and answer_body(pq):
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
            and not kept_off
        ):
            same = asks_the_same(pq)
            repeated = same is not None and (same, answer_body(pq)) in outcomes
            try:
                if same is not None and repeated:
                    reingest_outcome = outcomes[same, answer_body(pq)]
                else:
                    reingest_outcome = _apply_reingest_answer(
                        pq,
                        store,
                        source_roots,
                        location=location,
                        resolved_at=iso_ts,
                        filename_ts=filename_ts,
                        index_of=_wiki_index,
                        config=cfg,
                        alike=[] if same is None else alike.get(same, []),
                    )
                if same is not None and reingest_outcome[0] != "held":
                    outcomes[same, answer_body(pq)] = reingest_outcome
            except _CannotWithhold as exc:
                wait_for_private_place(pq, str(exc))
                continue
            if reingest_outcome[0] == "unrecoverable":
                log.warning(
                    "answers: answer for entity=%s (id=%s) is unrecoverable "
                    "(athenaeum#2705): %s",
                    pq.entity,
                    pq.id,
                    reingest_outcome[1],
                )
        if stranded:
            will_hold, dead_hold = True, stranded
        elif reingest_outcome is not None and reingest_outcome[0] == "held":
            will_hold, dead_hold = True, reingest_outcome[1]
        elif deleted_before:
            pass
        elif unsure:
            will_hold, dead_hold = True, unsure
        elif foreign is not None:
            will_hold, dead_hold = True, foreign
        elif kept_off and existing_state != "waived" and answer_body(pq):
            if _is_dismissal(answer_body(pq)):
                lost_outcome = "closed", "the answer asks for no change"
            elif about_private:
                will_hold, dead_hold = True, (
                    "this question is about a private page, so its answer is written to no page; "
                    "make the change by hand, then answer `dismiss`"
                )
            else:
                will_hold, dead_hold = True, (
                    "the note has a stricter label, so this answer is not written or "
                    "re-submitted without it; put what it says on the note's page by hand"
                )
        elif writeback_class == "source" and existing_state != "waived":
            hold_body = answer_body(pq)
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
                    try:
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
                    except _CannotWithhold as exc:
                        wait_for_private_place(pq, str(exc))
                        continue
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
                if dead_hold is None and (waits := _settled_hold(pq, source_roots, redirects)):
                    dead_hold = waits
                    if report is not None:
                        report.could_not_apply.append(f"{pq.id}: {waits}")
                will_hold = dead_hold is not None
        elif writeback_class == "field-correction" and existing_state != "waived":
            if in_store_wiki:
                field_correction_outcome = _apply_field_correction(
                    pq, store, config=cfg, shared=shared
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
                        pq, store, location=found, config=cfg, shared=shared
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
                if REWORD_MARK in pq.raw_block:
                    fold_outcome = ("held", fold_outcome[1])
                else:
                    asked = _asked_again(
                        pq,
                        pq.pages_as_asked,
                        answer_files(pq.id) if answer_files else [],
                        why=f"{REWORD_MARK}: {fold_outcome[1]}",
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

        elif (
            writeback_class in ("comparator", "coordinate", "privacy")
            and existing_state != "waived"
        ):
            if writeback_class == "coordinate":
                ruling_outcome = _coordinate_outcome(pq)
            elif writeback_class == "privacy":
                ruling_outcome = _privacy_outcome(store, config, pq)
            elif comparator_applier is None:
                ruling_outcome = ("held", "no comparator applier wired into this run")
            else:
                ruling_outcome = comparator_applier(pq)
            if ruling_outcome[0] == "reword":
                if REWORD_MARK in pq.raw_block:
                    ruling_outcome = ("held", ruling_outcome[1])
                else:
                    asked = _asked_again(
                        pq,
                        pq.pages_as_asked,
                        answer_files(pq.id) if answer_files else [],
                        why=f"{REWORD_MARK}: {ruling_outcome[1]}",
                    )
                    held_rewrites[pq.raw_block] = asked
                    primary_dirty = True
                    unanswered.append(
                        replace(pq, raw_block=asked, answered=False, answer_lines=[])
                    )
                    if report is not None:
                        report.could_not_apply.append(f"{pq.id}: asked again in accepted words")
                    continue
            if ruling_outcome[0] == "reopen":
                asked = _asked_again(
                    pq,
                    pq.pages_as_asked,
                    answer_files(pq.id) if answer_files else [],
                    why=ruling_outcome[1],
                )
                held_rewrites[pq.raw_block] = asked
                primary_dirty = True
                unanswered.append(replace(pq, raw_block=asked, answered=False, answer_lines=[]))
                if report is not None:
                    report.could_not_apply.append(f"{pq.id}: open again; {ruling_outcome[1]}")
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
            reworded = bool(noted and noted.group("digest") != answer_digest(pq))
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
                    f"{NOTED_PREFIX} {answer_digest(pq)}", restamped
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
        if repeated or about_private or writeback_class == "privacy":
            pass  # the note about the first of them says it; one about a value gets none
        elif existing_state is None or (existing_state == "held" and unsaid and not refreshed):
            slug = _slugify(clean.entity)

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
                    clean, iso_ts, source_field=off_corpus_recall_source(recall_ref)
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
                raw_text = _render_answer_raw_file(clean, iso_ts)
                if _written_note(store, slug, raw_text, location) is None:
                    _write_new_answer_note(store, filename_ts, slug, raw_text, location)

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
        elif writeback_class in ("comparator", "coordinate", "privacy"):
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
                    if writeback_class == "privacy":
                        report.archived_no_writeback[writeback_class] = (
                            report.archived_no_writeback.get(writeback_class, 0) + 1
                        )
                    elif writeback_class == "comparator":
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
                    elif outcome == "marked":
                        report.corrections_applied += 1
                        report.notes.append(f"{pq.id}: {detail}")
                    else:
                        report.unrecoverable += 1
                    if OTHER_TEXT in pq.question:
                        report.notes.append(f"{pq.id}: {where_the_rest_is(archive_path, [pq.id])}")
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
        elif deleted_before:
            skip_writeback = True
            archive_status_line = (
                "**Write-back**: applied — an earlier pass was cut short after it had "
                "deleted the file this answer names; nothing more was deleted"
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
            if stranded:
                held_line = (
                    f"**Write-back**: held — {stranded} as of {iso_ts}; "
                    'change "held" to "waived" to archive without a write'
                )
            elif writeback_class == "field-correction":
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
            # The mark stays with an answer that deletes: it is why the answer is held.
            keep = replace(pq, raw_block=marked_text) if unsure and was_marked else pq
            new_raw_block = _held_block(keep, held_line)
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
            edited, not_written = 0, ""
            with storage.checked_files(checked) as seen:
                try:
                    edited = _writeback_source(
                        clean,
                        source_roots,
                        client=client,
                        config=config,
                        usage=usage,
                        redirects=redirects,
                    )
                except (storage.HeldPublicWrite, LabelRefusedError) as exc:
                    not_written = one_line(str(exc))
            if report is not None:
                report.files_written += edited
            # On an attempt, not on ``edited``: a write-back that raised
            # part-way returns 0.
            if writes_wiki:
                shared.invalidate()  # a later correction reads the page as it is now
            if seen.moved:
                not_written = f"{seen.moved[0]} moved since it was checked"
            if not_written:
                # A write refused because its file moved, or because the page would have a
                # value nobody cleared: the answer is not applied, so the question stays
                # open rather than being archived.
                if existing_state == "held":
                    unanswered.append(pq)
                else:
                    held_line = (
                        f"**Write-back**: held — {not_written} as of {iso_ts}; "
                        'change "held" to "waived" to archive without a write'
                    )
                    new_raw_block = _held_block(pq, held_line)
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
            verdict, _ = _parse_verdict(answer_body(pq))
            # Issue athenaeum#199: persist per-side anchors in the verdict's ORIGINAL
            # a/b orientation so the auto-apply lane can reconcile a swapped
            # re-surfacing of the same (order-independent-fingerprinted) pair.
            # side a = Passage 1 = pq.source = member_paths[0]; side b =
            # Passage 2. Normalized with the SAME helper the fingerprint uses.
            # Issue athenaeum#216 (follow-up to athenaeum#211): derive side passages from the
            # FULL raw block, not pq.description. ``parse_block`` truncates the
            # description at the first line starting with ``**`` (an intervening
            # bold passage line drops Passage 2), which silently emptied the
            # pair_text / side-norm anchors.
            # A question from before athenaeum.queue_privacy can hold values.
            side_passages = extract_passages(clean_block)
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
        entry = render_archive_block(archived_pq, iso_ts, status_line=archive_status_line)
        archived_new.append((pq.entity, entry))
        held_rewrites[pq.raw_block] = _mark_archiving(entry)
        marked.add(held_rewrites[pq.raw_block])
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

    rewrites = {in_file.get(old, old): new for old, new in held_rewrites.items()}
    if ingested == 0:
        # Nothing to archive: only a hold or a question asked again is recorded.
        kept = (in_file.get(pq.raw_block, pq.raw_block) for pq in unanswered)
        primary_parts = ["# Pending Questions", *kept]
        try:
            write_text(
                pending_path, join_question_blocks(primary_parts), expect=pending_version
            )
        except storage.ConflictError:
            _rewrite_primary_after_conflict(pending_path, set(), rewrites)
        return 0

    # Three writes, so that a run killed or refused after any of them loses nothing
    # and applies nothing twice: each applied block is marked in the queue, then
    # archived, and only then taken out of the queue. A later pass that finds a
    # marked block does the last two steps for it.
    if held_rewrites:
        _rewrite_primary_after_conflict(pending_path, set(), rewrites)
    _add_to_archive(archive_path, archived_new)
    _rewrite_primary_after_conflict(pending_path, marked, {})

    log.info("Ingested %d pending-question answer(s) from %s", ingested, pending_path)
    return ingested
