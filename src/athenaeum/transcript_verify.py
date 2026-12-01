# SPDX-License-Identifier: Apache-2.0
"""Origin-traced transcript verification (issue athenaeum#260, slice A of athenaeum#259).

The librarian must cite the ULTIMATE source of a wiki fact — the user, an
external URL, a permanent document, or (when nothing can be established) an
honest ``inferred``. It must NEVER cite the raw ``auto-memory/...`` filename.

This module gives the librarian *read-only* access to session transcripts so
it can verify a ``user-stated`` claim against what the user actually wrote.
Transcripts live under ``<projects_root>/<scope>/*.jsonl`` (Claude Code's
session log layout). ``projects_root`` is injectable so tests never touch the
real ``~/.claude``.

Resolution rules (see ``policies/auto-memory-citation.md``):

- Claim found in the transcript as a *user-authored* message
  → ``("user-stated", "<session>#turn<N>")``.
- Claim found only in a non-user message that quotes a URL
  → ``("external", "<url>")``.
- Transcript missing / rolled off, or claim unverifiable
  → ``("inferred", <best-effort session ref>)`` — never the raw filename.

This module is strictly read-only; it never writes transcripts.

Layering: L0/L1-boundary primitive. Imports only :mod:`athenaeum.models` (the
L1 hub, for :data:`~athenaeum.models.DEFAULT_SOURCE_TYPE`) plus stdlib — no
config, no LLM client, no writes anywhere. Factoring rule: this module owns
ONLY reading + classifying a claim against ITS OWN originating-session
transcript; it must never write, mutate, or delete a transcript file, and
must never widen its read scope beyond the one ``{session_id}.jsonl`` named
by the caller (see the Quine S1 note above) — a wider scan risks
misattributing a claim to the wrong session.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from athenaeum.models import DEFAULT_SOURCE_TYPE
from athenaeum.storage import local


def default_projects_root() -> Path:
    """Resolve the transcript home, honoring ``CLAUDE_CONFIG_DIR`` (issue athenaeum#723).

    ``CLAUDE_CONFIG_DIR`` relocates the whole ``~/.claude`` tree (the standard
    Claude Code override); the transcript root sits at ``<config>/projects``.
    Falls back to ``~/.claude/projects`` when the variable is unset or empty.

    Resolved at CALL time (not import) so every ``transcript_verify`` caller —
    ``verify_user_stated``, ``classify_backfill_claim``, and
    ``push_metrics.run_reference_determination`` — honors a custom
    ``CLAUDE_CONFIG_DIR`` automatically, with no per-caller ``projects_root``
    plumbing. Best-effort semantics are unchanged: a missing transcript is still
    an honest "cannot determine," never a fabricated figure.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config_dir) if config_dir else Path.home() / ".claude"
    return base / "projects"


# Default transcript home. Overridable via the ``projects_root`` parameter so
# tests inject a synthetic tree and never read the operator's real sessions.
# Import-time snapshot of :func:`default_projects_root` kept for backward
# compatibility; live callers resolve via the function so a custom
# ``CLAUDE_CONFIG_DIR`` is honored at call time (issue athenaeum#723).
DEFAULT_PROJECTS_ROOT = default_projects_root()

_URL_RE = re.compile(r"https?://[^\s)>\]\"']+")


def _best_effort_ref(session_id: str, turn: int | None) -> str:
    """Session-anchored fallback ref — NEVER the raw ``auto-memory`` filename.

    Used for the ``inferred`` resolution. Cites session + turn when a turn is
    known, else the bare session id. Returns ``""`` only when there is no
    session to cite.
    """
    if not session_id:
        return ""
    if turn is not None:
        return f"{session_id}#turn{turn}"
    return str(session_id)


def _normalize(text: str) -> str:
    """Lowercase + collapse whitespace for tolerant substring matching."""
    return " ".join(text.split()).lower()


def _record_text(record: object) -> str:
    """Extract the plain text of a transcript record's message content.

    Tolerant of the two shapes Claude Code emits: ``message.content`` as a
    bare string, or as a list of typed blocks (``{"type": "text", "text": ...}``
    and tool blocks). Unknown shapes contribute the empty string rather than
    raising — a malformed line must not abort verification.
    """
    if not isinstance(record, dict):
        return ""
    message = record.get("message")
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = record.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                txt = block.get("text") or block.get("content")
                if isinstance(txt, str):
                    parts.append(txt)
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


def _is_user_record(record: object) -> bool:
    """True when a transcript record is a ``type: "user"`` record.

    Structural check ONLY — matches every record Claude Code writes with
    ``type: "user"`` (or ``message.role == "user"``), which includes
    sub-agent/background-task results, peer messages, ``isMeta`` records,
    and harness-wrapper text, not just records a human actually typed. Use
    :func:`_is_human_record` to tell those apart (issue athenaeum#2146).
    """
    if not isinstance(record, dict):
        return False
    if record.get("type") == "user":
        return True
    message = record.get("message")
    if isinstance(message, dict) and message.get("role") == "user":
        return True
    return False


#: Harness-wrapper tags that open a non-human ``type: "user"`` record on
#: transcripts predating the ``origin`` field (2.1.280 through 2.1.309 still
#: emit some records without it). Matched against the record's own text,
#: after stripping leading whitespace — see :func:`_is_human_record`.
_LEGACY_WRAPPER_PREFIXES = (
    "<task-notification",
    "<local-command-",
    "<system-reminder",
    "<command-name",
    "<command-message",
)


def _non_tool_result_text(record: dict) -> str:
    """A record's message text, with any ``tool_result`` blocks excluded.

    Shared body for :func:`_user_authored_text` (its public contract) and
    :func:`_is_human_record` (the legacy wrapper-prefix check) — exactly one
    place knows this content shape, so the two never drift (issue
    athenaeum#2146).
    """
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else record.get("content")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in _content_list(record):
        if isinstance(block, dict):
            if block.get("type") == "tool_result":
                continue
            txt = block.get("text")
            if isinstance(txt, str):
                parts.append(txt)
        elif isinstance(block, str):
            parts.append(block)
    return "\n".join(parts)


def _is_human_record(record: object) -> bool:
    """True iff *record* is a message a human actually typed (issue athenaeum#2146).

    ``_is_user_record`` over-counts: Claude Code also writes sub-agent and
    background-task results (``origin.kind: "task-notification"``), peer
    messages (``origin.kind: "peer"``), ``isMeta: true`` records, and (on
    older harness versions with no ``origin`` field at all)
    ``<system-reminder>``/``<local-command-stdout>``/slash-command-wrapper
    text as ``type: "user"`` records. This is the ONE shared gate used by
    :func:`_user_authored_text`, :func:`verify_user_stated`, and
    :func:`athenaeum.transcript_receipts._matching_human_utterance` — a
    record counts as human-authored only when ALL of these hold:

    - :func:`_is_user_record` is true;
    - the content is not a pure ``tool_result`` delivery (an artifact the
      agent read, never a human utterance — the existing
      :func:`_user_authored_text` exclusion);
    - ``isMeta`` is not ``True``;
    - when an ``origin`` dict is present, ``origin.kind == "human"`` — this
      is what excludes ``task-notification`` and ``peer`` records.
      ``promptSource`` (``typed``, ``queued``, or absent) is irrelevant once
      ``origin.kind == "human"``; a ``<command-message>`` slash-command
      invocation with ``origin.kind: "human"`` stays counted (operator
      ruling 4, 2026-10-28, epic athenaeum#2144 — slash-command arguments
      count as human-typed);
    - when ``origin`` is absent entirely (older harness versions), the
      content does not begin, after leading whitespace, with a known
      harness-wrapper tag (:data:`_LEGACY_WRAPPER_PREFIXES`). A legacy
      plain-text record with no ``origin`` and no wrapper prefix still
      counts — unchanged behavior for transcripts that predate the
      ``origin`` field.
    """
    if not _is_user_record(record):
        return False
    assert isinstance(record, dict)
    if record.get("isMeta") is True:
        return False
    text = _non_tool_result_text(record)
    if not text.strip():
        # Purely a tool_result delivery (or genuinely empty) -- not a human
        # utterance.
        return False
    origin = record.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") == "human"
    return not text.lstrip().startswith(_LEGACY_WRAPPER_PREFIXES)


def _iter_session_records(scope_dir: Path, session_id: str) -> list[object]:
    """Read the ORIGINATING session's ``{session_id}.jsonl`` into record dicts.

    Issue athenaeum#260 (Quine S1): the scan is restricted to the originating session's
    transcript, NOT every ``*.jsonl`` in the scope. Globbing the whole scope
    and then returning the caller-supplied ``session_id`` would let a claim
    that only appears in session B be falsely attributed to session A. One
    session = one file, so we read exactly that file.

    Malformed lines are skipped. Returns ``[]`` when the file is absent
    (transcript rolled off / missing).
    """
    name = f"{session_id}.jsonl"
    if not local.probe(scope_dir / name).is_file:
        return []
    try:
        data = local.host_dir("claude_projects", root=scope_dir).file(name).read()
        text = data.decode("utf-8")
    except (OSError, UnicodeDecodeError, local.LocalRefusal):
        return []
    return _parse_session_text(text)


def _parse_session_text(text: str) -> list[object]:
    """Parse transcript JSONL *text* into record dicts, skipping malformed lines.

    Split out of :func:`_iter_session_records` so a caller that already holds
    the file's text (athenaeum#2048: the receipt writer reads each transcript
    once and derives records, prefix digest and classification from that one
    read) parses it identically without a second file open.
    """
    records: list[object] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def verify_user_stated(
    scope: str,
    session_id: str,
    turn: int | None = None,
    claim: str = "",
    projects_root: Path | None = None,
) -> tuple[str, str]:
    """Resolve the origin-traced ``(source_type, source_ref)`` for a claim.

    Args:
        scope: The origin-scope directory name (path-hash identifier or
            ``_unscoped``) under ``projects_root``.
        session_id: The originating session id; anchors the fallback ref.
        turn: Optional turn number; included in a ``user-stated`` ref when a
            match is found, and in the ``inferred`` fallback ref when known.
        claim: The fact text to verify against the transcript. Matched as a
            whitespace-normalized, case-insensitive substring.
        projects_root: Transcript root. Defaults to ``~/.claude/projects``;
            inject a temp dir in tests.

    Returns:
        ``(source_type, source_ref)`` where ``source_type`` is one of
        :data:`athenaeum.models.SOURCE_TYPES` and ``source_ref`` is the
        ultimate reference — session+turn, URL, or (fallback) the session id.
        The ref is NEVER the raw ``auto-memory/...`` filename.
    """
    root = projects_root if projects_root is not None else default_projects_root()
    fallback = _best_effort_ref(session_id, turn)

    needle = _normalize(claim)
    if not needle:
        # Nothing to verify against — honest inferred.
        return DEFAULT_SOURCE_TYPE, fallback

    records = _iter_session_records(root / scope, session_id)
    if not records:
        # Transcript missing or rolled off — honest inferred (NOT user-stated).
        return DEFAULT_SOURCE_TYPE, fallback

    external_ref: str | None = None
    for record in records:
        text = _record_text(record)
        if not text or needle not in _normalize(text):
            continue
        if _is_human_record(record):
            # A human actually typed it → the user is the source (issue
            # athenaeum#2146: not every type: "user" record qualifies).
            ref = f"{session_id}#turn{turn}" if turn is not None else str(session_id)
            return "user-stated", ref
        # A non-user (agent / tool) message carrying the claim. If it quotes a
        # link, remember it as an external candidate — but keep scanning in
        # case a later user message confirms the same claim (user wins).
        if external_ref is None:
            url = _URL_RE.search(text)
            if url:
                # Strip trailing sentence punctuation the regex may have
                # swept in (e.g. "...startup." → "...startup").
                external_ref = url.group(0).rstrip(".,;:!?")

    if external_ref is not None:
        return "external", external_ref

    # Claim present nowhere we can attribute, or only in agent text without a
    # link — an unverifiable leap. Honest inferred.
    return DEFAULT_SOURCE_TYPE, fallback


# ---------------------------------------------------------------------------
# Backfill classification (issue athenaeum#328)
#
# The athenaeum#328 ``repair --backfill-sources`` pass re-examines memories whose source
# was DEFAULTED to ``claude:inferred`` and re-classifies each against its origin
# transcript. Unlike :func:`verify_user_stated` (which folds agent/tool text
# into an ``external`` URL check), the backfill needs to tell three channels
# apart:
#
#   ``user-stated``    — the CLAIM appears in a genuine human message.
#   ``agent-observed`` — the CLAIM appears in a tool-result / tool-output block
#                        the agent READ in-session (file contents, command
#                        output). Grounded in a real artifact, unlike a leap.
#   ``inferred``       — transcript present, but no support found. Confirm the
#                        existing ``inferred`` label (idempotency marker).
#
# A MISSING transcript is NOT "confirm inferred" — it is ``unavailable``: we
# could not verify, so the caller SKIPS the memory (never guesses).


@dataclass(frozen=True)
class BackfillClassification:
    """Outcome of classifying a defaulted-inferred claim against its transcript.

    Attributes:
        channel: one of ``"user-stated"``, ``"agent-observed"``,
            ``"inferred"`` (transcript present, no support — confirm), or
            ``"unavailable"`` (transcript missing/rolled off — SKIP, never
            guess).
        ref: session-anchored reference (``"<session>#turn<N>"`` or
            ``"<session>"``), or ``""``. NEVER a raw ``auto-memory`` filename.
        model: the assistant-turn model id for the ``agent-observed`` channel
            (empty when unavailable or not applicable).
    """

    channel: str
    ref: str = ""
    model: str = ""


def _content_list(record: object) -> list:
    """Return a transcript record's ``message.content`` list, or ``[]``."""
    if not isinstance(record, dict):
        return []
    message = record.get("message")
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = record.get("content")
    return content if isinstance(content, list) else []


def _user_authored_text(record: object) -> str:
    """Extract ONLY genuine human-authored text from a user record.

    Gated on :func:`_is_human_record` (issue athenaeum#2146) — a
    task-notification, peer, ``isMeta``, or legacy-wrapper record returns
    ``""`` here even though it carries ``type: "user"``. A tool result is
    delivered as a ``type: "user"`` record whose content is a list of
    ``tool_result`` blocks — that is an artifact the agent read, NOT a human
    utterance, so those blocks are EXCLUDED here too (they belong to
    :func:`_tool_result_text`). A bare-string content or ``{"type": "text"}``
    blocks are the real user message.
    """
    if not _is_human_record(record):
        return ""
    assert isinstance(record, dict)
    return _non_tool_result_text(record)


def _tool_result_text(record: object) -> str:
    """Extract text from tool-result / tool-output blocks the agent read.

    Handles the two shapes Claude Code emits for a tool result: an inline
    ``{"type": "tool_result", "content": <str|list>}`` block inside the message
    content, and the top-level ``toolUseResult`` mirror (a string, or a dict
    with ``stdout``/``text``/``content``). Unknown shapes contribute nothing
    rather than raising.
    """
    parts: list[str] = []
    for block in _content_list(record):
        if isinstance(block, dict) and block.get("type") == "tool_result":
            inner = block.get("content")
            if isinstance(inner, str):
                parts.append(inner)
            elif isinstance(inner, list):
                for sub in inner:
                    if isinstance(sub, dict):
                        t = sub.get("text")
                        if isinstance(t, str):
                            parts.append(t)
                    elif isinstance(sub, str):
                        parts.append(sub)
    if isinstance(record, dict):
        tur = record.get("toolUseResult")
        if isinstance(tur, str):
            parts.append(tur)
        elif isinstance(tur, dict):
            for key in ("stdout", "text", "content"):
                v = tur.get(key)
                if isinstance(v, str):
                    parts.append(v)
    return "\n".join(parts)


def _assistant_model(records: list[object]) -> str:
    """Return the first assistant turn's ``model`` id, or ``""`` when absent."""
    for record in records:
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        if isinstance(message, dict):
            model = message.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
        model = record.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    return ""


def classify_backfill_claim(
    scope: str,
    session_id: str,
    turn: int | None = None,
    claim: str = "",
    projects_root: Path | None = None,
) -> BackfillClassification:
    """Classify a defaulted-inferred claim against its origin transcript (athenaeum#328).

    Reads ONLY the originating session's transcript (one session = one file,
    per issue athenaeum#260 Quine S1) and matches ``claim`` as a whitespace-normalized,
    case-insensitive substring. Precedence: a genuine user message wins over a
    tool-result block; if neither matches, the claim is confirmed ``inferred``.
    A missing transcript yields ``unavailable`` — the caller must SKIP, never
    guess.

    Args:
        scope: origin-scope directory name under ``projects_root``.
        session_id: the originating session id.
        turn: optional turn number, carried into the ref when known.
        claim: the fact text to match (title/name, or first body line).
        projects_root: transcript root; defaults to ``~/.claude/projects``.
    """
    records = read_session_records(scope, session_id, projects_root=projects_root)
    return classify_backfill_records(records, session_id, turn, claim=claim)


def read_session_records(
    scope: str, session_id: str, *, projects_root: Path | None = None
) -> list[object]:
    """The ORIGINATING session's parsed transcript records — ONE read.

    The public face of :func:`_iter_session_records`, added in issue
    athenaeum#2159 so a caller that needs the records for TWO purposes (
    ``repair --backfill-sources`` classifies AND then attests against the
    witness ledger) can own the single read instead of each helper doing its
    own. :func:`classify_backfill_claim` routes through it too, so there is
    exactly one path to the transcript.

    Scope discipline is unchanged (issue athenaeum#260 Quine S1): exactly the
    one ``{session_id}.jsonl`` named by the caller, never a scope-wide glob.
    Returns ``[]`` when the transcript is absent or unreadable.
    """
    root = projects_root if projects_root is not None else default_projects_root()
    return _iter_session_records(root / scope, session_id)


def classify_backfill_records(
    records: list[object],
    session_id: str,
    turn: int | None = None,
    claim: str = "",
) -> BackfillClassification:
    """:func:`classify_backfill_claim` over already-parsed transcript *records*.

    Identical classification; the caller owns the (single) transcript read
    (athenaeum#2048). An empty *records* list is the ``"unavailable"`` case.
    """
    ref = _best_effort_ref(session_id, turn)
    if not records:
        # Transcript missing or rolled off — we cannot verify. SKIP (never
        # guess): this is distinct from "confirm inferred" (transcript present,
        # no support), which the caller treats as an idempotency-marker write.
        return BackfillClassification("unavailable", ref, "")

    needle = _normalize(claim)
    if not needle:
        # Nothing to match against, but the transcript exists — no support can
        # be established, so confirm the existing inferred label.
        return BackfillClassification("inferred", ref, "")

    # User-stated wins over an artifact match (a human confirmation outranks a
    # tool output carrying the same text).
    for record in records:
        text = _user_authored_text(record)
        if text and needle in _normalize(text):
            return BackfillClassification("user-stated", ref, "")

    for record in records:
        text = _tool_result_text(record)
        if text and needle in _normalize(text):
            return BackfillClassification(
                "agent-observed", ref, _assistant_model(records)
            )

    return BackfillClassification("inferred", ref, "")
