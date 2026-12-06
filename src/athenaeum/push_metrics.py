# SPDX-License-Identifier: Apache-2.0
"""Push-precision + coverage instrumentation (issue athenaeum#711, v6 MVP slice a).

The v6 memory-model epic's definition of done requires push precision to
"improve over a baseline recorded BEFORE any of this ships." That baseline
does not exist yet — nothing today records what ``recall`` pushes into a
session, so there is no way to compute precision (referenced / pushed) or a
coverage-floor miss rate. This module is the FIRST instrument: it ships
before any ranking/tiering change so the pre-change regime gets measured.

Three pieces:

- **Push records** (:func:`record_push`): one row per rendered recall hit,
  written the instant :func:`athenaeum.mcp_server._recall_via_backend`
  assembles the block a session receives. Durable, JSONL, append-only, under
  the cache dir — never inside the wiki corpus, so a push record can never
  become a claim or enter the embedded index. Contains ONLY ids, tiers,
  scopes, counts, and an estimated token cost — no claim content, no personal
  data. Person-entity ids are the opaque ``uid`` frontmatter field, never the
  filename (which embeds a name-derived slug, e.g. ``abc12345-jane-doe.md``).
- **Reference determination** (:func:`determine_references`): at session end,
  scans the ORIGINATING session's transcript (the same read-only surface
  :mod:`athenaeum.transcript_verify` uses) for each pushed id, and writes one
  reference-determination record marking which pushed ids were actually
  referenced afterward. ``precision = referenced / pushed`` per session.
- **Coverage audit** (:func:`build_coverage_worksheet`): samples N sessions'
  push records and emits a worksheet of the STRUCTURAL facts derivable from
  hash-only records — candidate-pool size, tier/scope concentration, and how
  much of a session's window-mate pool a tier/scope filter removes — plus the
  policy-set bounds those facts imply. It does NOT emit a per-candidate
  relevance-marking column or a ``coverage_miss_rate`` figure: push records
  retain only a query HASH (never the raw query text, by athenaeum#711
  design), so nothing recoverable exists to judge whether a candidate was
  actually relevant, and a "miss rate" computed anyway would be a policy-set
  bracket dressed as a measurement, not a measurement. See athenaeum#1036
  (the ruling that withdrew per-candidate marking from this module's scope)
  for the full rationale.

**Why reference-determination needed a small new hook instead of reusing
:mod:`athenaeum.transcript_verify` as-is:** ``verify_user_stated`` and
``classify_backfill_claim`` both answer "did the USER say this claim" (they
only match *user-authored* text, deliberately excluding tool output — see
their docstrings). Reference-determination asks a different question — "did
the CONSUMING SESSION make any use of this pushed id afterward" — which must
also match tool/assistant text quoting the pushed id or page name (an agent
that reads a recalled fact and acts on it never necessarily repeats it back
as if the user said it). Reusing the user-only matcher would systematically
undercount precision. :func:`determine_references` therefore calls the
already-public :func:`athenaeum.transcript_verify._iter_session_records`
(the one-session-one-file read primitive both surfaces share) and applies its
own whole-record text scan — the smallest new logic, not a parallel
transcript reader.

Layering: L3 service. Imports :mod:`athenaeum.config` (cache dir + the
enable/disable accessor) and :mod:`athenaeum.transcript_verify` (read-only
transcript access) at L2/L3. Consumed by :mod:`athenaeum.mcp_server` (write
side, push records), :mod:`athenaeum.librarian` (``session_end``, reference
determination), :mod:`athenaeum.context` (the sidecar adapter's push path,
issue athenaeum#1362), :mod:`athenaeum._cmd_push_metrics` (the CLI
``baseline`` + ``coverage-audit`` + ``record`` commands, the last of which is
the hook-path reporting entry point, issue athenaeum#1478), and
:mod:`athenaeum.follow_through` (the follow-through analyzer, issue
athenaeum#2301, which reuses this module's transcript-reading/id helpers —
``determine_references``, ``_find_session_transcript``, ``_parse_ts``,
``_appears_as_whole_token``, ``opaque_push_id_from_filename`` — rather than
re-parsing). Never imports either back.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.clock import parse_ts as _parse_ts
from athenaeum.config import resolve_cache_dir
from athenaeum.measurement_docs import get_git_sha as _get_git_sha
from athenaeum.measurement_docs import get_version as _get_version
from athenaeum.measurement_docs import rewrite_text
from athenaeum.storage import AccessDenied, BackendKeyError, dir_view, local
from athenaeum.text_overlap import distinctive_ngram_overlap

log = logging.getLogger(__name__)

#: Schema version stamped on every push / reference record.
SCHEMA_VERSION = 1

#: Filenames under the cache dir. Never under the wiki/raw corpus — the
#: acceptance criterion is issue athenaeum#749's (the build half of the
#: athenaeum#711 split, whose own ACs cover only the live-corpus baseline run):
#: records are "written to a durable, machine-readable location **outside the
#: wiki corpus** (so they never become claims and never enter the embedded
#: index)". Same discipline as ``detection_incomplete.json``, and the named
#: precedent issue athenaeum#969 cites verbatim for the decay-sweep ledger
#: ("a durable, machine-readable location outside the wiki corpus (same
#: discipline as ``_push_records.jsonl``)").
#:
#: **This constraint governs, and it was never retired** — see
#: :func:`durable_push_records_path` for the athenaeum#1591 ruling and the
#: evidence that athenaeum#980's R3 relocation overrode it without noticing it.
PUSH_RECORDS_FILENAME = "_push_records.jsonl"
REFERENCE_RECORDS_FILENAME = "_push_references.jsonl"

#: Char-per-token heuristic, matching the existing convention in
#: ``athenaeum.resolutions`` (``_CHARS_PER_TOKEN = 4``, "roughly 4 chars/token
#: for English markdown"). No tokenizer call is made at push time — the
#: render loop has no LLM in the loop — so this is an ESTIMATE, always
#: reported as such (``token_cost_estimated: true``), never presented as a
#: measured usage figure.
_CHARS_PER_TOKEN = 4

#: Environment variables carrying the consuming Claude Code session's id, in
#: PRECEDENCE order (issue athenaeum#734). Claude Code exports
#: ``CLAUDE_CODE_SESSION_ID`` to the stdio MCP servers it spawns;
#: ``CLAUDE_SESSION_ID`` — the name earlier code (``mcp_server``,
#: ``query_topics``) read — is set by NOTHING in the runtime, so the
#: ``if session_id:`` guard was always false and zero push records were ever
#: written. The older name is kept as a fallback so any environment that does
#: export it keeps working. Asserted explicitly in a test, so reading a name
#: nothing exports becomes a visible diff rather than a silent no-op.
SESSION_ID_ENV_VARS: tuple[str, ...] = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")

#: ``PushRecord.source`` value for a row written by :func:`record_hook_push`
#: (issue athenaeum#1478): the per-turn ``UserPromptSubmit`` recall hook's own
#: reporting call (``athenaeum push-metrics record``), as opposed to the MCP
#: ``recall`` path (source key omitted) or the ``athenaeum context`` sidecar
#: adapter (``"sidecar"``, issue athenaeum#1362). A named constant, not a bare
#: string literal, so every writer and every future reader (``usage-report``,
#: issue athenaeum#1479's tail) shares one spelling.
SOURCE_HOOK = "hook"


def resolve_session_id() -> str:
    """Resolve the consuming session's id from the environment, or ``""``.

    Reads :data:`SESSION_ID_ENV_VARS` in precedence order and returns the first
    non-empty value, else the empty string. This is the ONE place the session-id
    variable name is resolved (issue athenaeum#734): every call site — the
    ``mcp_server`` push-record path and ``query_topics`` spend recording — routes
    through it, so a future rename is a single-line change here rather than a
    silent divergence across sites (the exact defect athenaeum#734 fixes).
    """
    for name in SESSION_ID_ENV_VARS:
        value = os.environ.get(name)
        if value:
            return value
    return ""


# ---------------------------------------------------------------------------
# Session attribution for the MCP `recall` path (issue athenaeum#1541)
# ---------------------------------------------------------------------------

#: The ``_meta`` key Claude Code sets on every MCP ``tools/call`` frame
#: (issue athenaeum#1541). Established by raw frame capture against an
#: instrumented stdio server: an ``initialize`` frame carries only static
#: ``clientInfo``, and a ``tools/call`` frame carries only ``progressToken``
#: and this key. There is NO session field on the wire, and on stdio there is
#: no MCP transport session id at all — so this per-request id is the only
#: LIVE handle a long-lived server has on the conversation calling it.
TOOL_USE_ID_META_KEY = "claudecode/toolUseId"

#: :attr:`PushRecord.session_attribution` value when the recorded session id
#: was JOINED from the transcript containing this call's ``toolUseId``.
#: Authoritative, not inferred: the id is unique per request and the file
#: that contains it IS the calling conversation's transcript.
ATTRIBUTION_TRANSCRIPT = "transcript"

#: :attr:`PushRecord.session_attribution` value when the join could not be
#: made and the row fell back to the process environment's (possibly stale)
#: id — see :func:`resolve_session_id`. Issue athenaeum#1513's lesson is that
#: a substitution nobody can see is worse than one they can, so the fallback
#: is STAMPED rather than silent.
ATTRIBUTION_ENV_UNRESOLVED = "env-unresolved"

#: Bytes read from the END of a candidate transcript when hunting a
#: ``toolUseId``. ``recall`` is the demo's hot path and a live transcript
#: routinely runs to several MB, so a transcript is NEVER scanned whole: the
#: client appends the ``tool_use`` record immediately before issuing the call
#: (observed ~900ms ahead of it), so the id sits within the last few KB of
#: the live transcript by construction.
_TRANSCRIPT_TAIL_BYTES = 256 * 1024

#: Newest-first cap on how many transcripts in the scope directory are
#: tailed per attempt. The live one is almost always the first candidate;
#: this bounds the pathological case rather than describing the normal one.
_TRANSCRIPT_MAX_CANDIDATES = 12

#: Bounded retry for the "record not on disk yet" race. The ~900ms observed
#: lead is a MESSAGE timestamp, not a proven fsync, so a miss is retried a
#: few times with a short backoff before the loud fallback. Total added
#: latency on a miss is bounded by ``(attempts - 1) * delay``; a call with no
#: ``toolUseId`` at all does zero I/O and zero waiting.
_TRANSCRIPT_LOOKUP_ATTEMPTS = 3
_TRANSCRIPT_LOOKUP_DELAY_S = 0.075

#: Bound on the resolver's positive id->session cache, so a very long-lived
#: server cannot grow it without limit.
_TOOL_USE_CACHE_MAX = 512


@dataclass(frozen=True)
class SessionAttribution:
    """The session id a push record should be attributed to, plus HOW it was
    determined (issue athenaeum#1541).

    ``attribution`` is :data:`ATTRIBUTION_TRANSCRIPT` when *session_id* came
    from the transcript join and :data:`ATTRIBUTION_ENV_UNRESOLVED` when it
    fell back to the process environment. The distinction is stamped on the
    ledger row precisely so a reader can tell a joined attribution from a
    possibly-stale one WITHOUT re-deriving anything.
    """

    session_id: str
    attribution: str


def _scope_dir_name(project_dir: str) -> str:
    """Claude Code's ``~/.claude/projects/<scope>`` directory name for *project_dir*.

    The mangling is "every character that is not a letter, digit, or hyphen
    becomes a hyphen" — read off the real tree rather than from documentation:
    ``/srv/proj/athenaeum`` -> ``-srv-proj-athenaeum``, and
    ``/srv/proj/hestia/.claude/worktrees/agent-1`` ->
    ``-srv-proj-hestia--claude-worktrees-agent-1`` (the ``/.`` pair
    yielding two hyphens, an existing hyphen surviving).

    Used only to name ONE candidate directory, which must already exist to be
    accepted — a wrong guess resolves to nothing rather than to somebody
    else's transcripts.
    """
    return re.sub(r"[^A-Za-z0-9-]", "-", project_dir)


def _session_id_for_tool_use(record: dict[str, Any], tool_use_id: str) -> str | None:
    """Return the session id of *record* if it STRUCTURALLY issues *tool_use_id*.

    Deliberately not a substring test. Transcripts quote each other — an agent
    that reads a ``.jsonl`` embeds another session's ``toolUseId``s inside its
    own transcript as ordinary text — so a substring match would silently join
    to the wrong session, which is exactly the athenaeum#1513 failure shape
    this issue exists to avoid. Only an assistant ``tool_use`` CONTENT BLOCK
    whose ``id`` equals *tool_use_id* counts: that block is written by the
    client that is making this very call, and a quoted copy of it lands inside
    a string, never as a decoded block of the quoting record.

    The record's own ``sessionId`` field is preferred over the filename so a
    copied or renamed transcript cannot rename the session it describes.
    """
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if not isinstance(content, list):
        return None
    for block in content:
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("id") == tool_use_id
        ):
            sid = record.get("sessionId")
            return sid if isinstance(sid, str) and sid else ""
    return None


class ToolUseSessionResolver:
    """Resolve the CURRENT session id by joining a ``tools/call`` ``toolUseId``
    into the Claude Code transcript that contains it (issue athenaeum#1541).

    The defect this exists for: a stdio MCP server is spawned once per
    conversation and its ``os.environ`` is frozen at spawn, but Claude Code
    ROTATES a conversation's session id (compaction/resume) without restarting
    the server. :func:`resolve_session_id` therefore returns the id the
    conversation *started* with, forever, while the per-turn sidecar hook (a
    fresh process each turn) records the CURRENT id — so a session's pushes
    and its pulls land under different ids and the pushed-then-pulled overlap
    is structurally unrenderable.

    One instance is held for the life of a connection (one stdio server
    process = one conversation), which is what makes the caching below sound:

    - the SCOPE directory is resolved once (a rotated id keeps the same
      project scope, so the spawn id's own transcript locates it);
    - the last transcript that won a join is tried FIRST on the next call, so
      consecutive recalls in one conversation cost one tail read of one known
      path until the id rotates;
    - joined ids are memoised, which costs nothing to keep and matters only
      for a retried request.

    Every failure mode returns the env id stamped
    :data:`ATTRIBUTION_ENV_UNRESOLVED`. It never raises, and it never sweeps
    every scope directory looking for a match — an unbounded hunt for a
    plausible answer is how a wrong one gets found.

    **``env_fallback=False`` (issue athenaeum#2385).** The paragraph above
    assumes the env id is a MEANINGFUL fallback, which is true only when this
    process serves exactly one conversation. Under
    ``athenaeum serve --transport http`` one process serves many
    conversations from many clients for days, and ``os.environ`` names at
    best the operator's shell at start time — so attributing every client's
    recall to it files unrelated sessions' pushes under one id, which is a
    worse answer than no answer. Constructed with ``env_fallback=False``,
    every fallback path returns an EMPTY session id (still stamped
    :data:`ATTRIBUTION_ENV_UNRESOLVED`, so a caller that logs the stamp sees
    why), and :func:`athenaeum.mcp_server.recall_search` already skips
    ``record_push`` on a falsy session id — no new branch at the call site.
    A genuine ``toolUseId`` → transcript join still resolves and is still
    recorded: this turns off the GUESS, not the attribution.
    """

    def __init__(
        self,
        *,
        projects_root: Path | None = None,
        tail_bytes: int = _TRANSCRIPT_TAIL_BYTES,
        max_candidates: int = _TRANSCRIPT_MAX_CANDIDATES,
        attempts: int = _TRANSCRIPT_LOOKUP_ATTEMPTS,
        retry_delay: float = _TRANSCRIPT_LOOKUP_DELAY_S,
        sleep: Any = None,
        env_fallback: bool = True,
    ) -> None:
        self._env_fallback = env_fallback
        self._projects_root = projects_root
        self._tail_bytes = tail_bytes
        self._max_candidates = max_candidates
        self._attempts = max(1, attempts)
        self._retry_delay = retry_delay
        self._sleep = sleep
        self._scope_dir: Path | None = None
        self._last_transcript: Path | None = None
        self._joined: dict[str, str] = {}

    # -- public -------------------------------------------------------------

    def resolve(self, tool_use_id: str | None) -> SessionAttribution:
        """Resolve *tool_use_id* to the calling session, or fall back loudly.

        With ``env_fallback=False`` (issue athenaeum#2385) every fallback
        path yields an EMPTY session id instead of this process's
        environment id, which ``recall_search`` reads as "do not record a
        push at all". See the constructor's *env_fallback*.
        """
        env_id = resolve_session_id() if self._env_fallback else ""
        if not tool_use_id:
            # No id on the wire (a CLI caller, or a client that does not set
            # the key): straight to the stamped fallback, zero I/O, zero wait.
            return SessionAttribution(env_id, ATTRIBUTION_ENV_UNRESOLVED)
        cached = self._joined.get(tool_use_id)
        if cached:
            return SessionAttribution(cached, ATTRIBUTION_TRANSCRIPT)
        for attempt in range(self._attempts):
            try:
                found = self._scan(tool_use_id, env_id)
            except Exception:  # attribution must never break recall
                log.debug("push-metrics: toolUseId join failed", exc_info=True)
                found = None
            if found:
                if len(self._joined) >= _TOOL_USE_CACHE_MAX:
                    self._joined.clear()
                self._joined[tool_use_id] = found
                return SessionAttribution(found, ATTRIBUTION_TRANSCRIPT)
            if attempt + 1 < self._attempts:
                self._nap()
        log.debug(
            "push-metrics: could not join toolUseId to a transcript; "
            "attributing to the environment id and stamping it unresolved"
        )
        return SessionAttribution(env_id, ATTRIBUTION_ENV_UNRESOLVED)

    # -- internals ----------------------------------------------------------

    def _nap(self) -> None:
        sleep = self._sleep
        if sleep is None:
            import time

            sleep = time.sleep
        sleep(self._retry_delay)

    def _root(self) -> Path:
        if self._projects_root is not None:
            return self._projects_root
        from athenaeum.transcript_verify import default_projects_root

        return default_projects_root()

    def _scope(self, env_id: str) -> Path | None:
        """The project-scope directory this conversation's transcripts live in.

        Two independent sources, tried in order, because relying on either
        alone has a failure mode that produces exactly the stale attribution
        this class exists to prevent:

        1. **The spawn-time env id's own transcript.** A rotated id keeps its
           project scope, so the stale id is a perfectly good pointer to the
           right FOLDER even though it is a bad pointer to the right session.
        2. **The project directory, mangled into a scope name.** Source 1 is
           only as durable as the spawn id's transcript, and Claude Code rolls
           old transcripts off disk — so on a server that has outlived its
           spawn session's transcript (this deployment has run servers for
           days) source 1 stops resolving and every later recall would fall
           back for the life of the process. ``CLAUDE_PROJECT_DIR`` is
           exported to spawned MCP servers and does not decay; the process cwd
           is the same directory in practice and backs it up.

        Both sources name ONE directory, which must already exist — never a
        sweep across scopes looking for something plausible.

        Only a SUCCESSFUL resolution is cached. A miss is left uncached
        deliberately: latching a transient failure for the life of a
        long-lived connection is a one-way door, and re-resolving costs a
        couple of ``stat`` calls.
        """
        if self._scope_dir is not None:
            return self._scope_dir
        root = self._root()
        if env_id:
            located = _find_session_transcript(env_id, root)
            if located is not None:
                self._scope_dir = located[0]
                return self._scope_dir
        for raw in (os.environ.get("CLAUDE_PROJECT_DIR"), os.getcwd()):
            if not raw:
                continue
            candidate = root / _scope_dir_name(raw)
            if local.probe(candidate).is_dir:
                self._scope_dir = candidate
                return self._scope_dir
        return None

    def _candidates(self, scope_dir: Path) -> list[Path]:
        """Transcripts to tail, most-likely first.

        The last winner leads (consecutive recalls in one conversation land in
        the same file), then the scope's transcripts newest-mtime-first — which
        does double duty: the live transcript is the one being appended to, so
        mtime order is both the cheap order and the right tiebreak.
        """
        ordered: list[Path] = []
        if self._last_transcript is not None and local.probe(self._last_transcript).is_file:
            ordered.append(self._last_transcript)
        try:
            names = local.host_dir("claude_projects", root=scope_dir).list("*.jsonl")
        except OSError:
            return ordered
        entries = [scope_dir / name for name in names if Path(name).suffix == ".jsonl"]
        entries.sort(key=lambda p: local.probe(p).mtime or 0.0, reverse=True)
        for path in entries:
            if path not in ordered:
                ordered.append(path)
            if len(ordered) >= self._max_candidates:
                break
        return ordered

    def _scan(self, tool_use_id: str, env_id: str) -> str | None:
        scope_dir = self._scope(env_id)
        if scope_dir is None:
            return None
        needle = tool_use_id.encode("utf-8")
        for path in self._candidates(scope_dir):
            session_id = self._scan_one(path, tool_use_id, needle)
            if session_id:
                self._last_transcript = path
                return session_id
        return None

    def _scan_one(self, path: Path, tool_use_id: str, needle: bytes) -> str | None:
        try:
            blob, mid_file = local.export(path).read_tail(max(1, self._tail_bytes))
        except OSError:
            return None
        if needle not in blob:
            return None
        lines = blob.split(b"\n")
        if mid_file and lines:
            # The window almost certainly begins mid-record; that partial line
            # is unparseable and is dropped rather than guessed at.
            lines = lines[1:]
        for raw in lines:
            if needle not in raw:
                continue
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(record, dict):
                continue
            session_id = _session_id_for_tool_use(record, tool_use_id)
            if session_id is None:
                continue
            return session_id or path.stem
        return None


#: The registered ledger kind of each file this module appends to (see
#: ``athenaeum.storage.local``), by file name.
_LEDGER_KINDS = {
    PUSH_RECORDS_FILENAME: "push_records",
    REFERENCE_RECORDS_FILENAME: "push_references",
}

#: Refusals from the storage seam. A best-effort write never swallows one: it means the
#: location is not one this code may write, not that the disk failed.
_STORAGE_REFUSALS = (local.LocalRefusal, AccessDenied, BackendKeyError)


def _ledger_at(path: Path) -> local.Ledger:
    """The ledger of the cache file at *path* (``<cache_dir>/<ledger file name>``)."""
    try:
        kind = _LEDGER_KINDS[path.name]
    except KeyError:
        raise ValueError(f"{path.name!r} is not a push-metrics ledger") from None
    return local.ledger(kind, cache_dir=path.parent)


def _append_line(path: Path, line: str) -> None:
    """Append one line to the ledger at *path* durably (``O_APPEND`` + fsync), through the
    storage seam's ledger kind (issue athenaeum#980 S5 made this the one shared append)."""
    _ledger_at(path).append_line(line)


def push_records_path(cache_dir: Path | None = None) -> Path:
    """Resolve the push-records ledger path: ``<cache_dir>/_push_records.jsonl``."""
    return resolve_cache_dir(cache_dir) / PUSH_RECORDS_FILENAME


def durable_push_records_path(wiki_root: Path, *, cache_dir: Path | None = None) -> Path:
    """Always ``<cache_dir>/_push_records.jsonl`` — NEVER ``<wiki_root>/``.

    *wiki_root* is retained (every caller passes it) but is unused here: it
    is no longer a write target, and — since issue athenaeum#2467 removed
    the one-time stranded-ledger warning this function used to emit — it is
    no longer read either. A ``_push_records.jsonl`` left over at the
    withdrawn wiki-root location from before issue athenaeum#1591 moved
    this ledger is now simply ignored.

    **Issue athenaeum#1591 ruling — which of the two contracts governs.**
    This module's header forbade the wiki corpus while this function resolved
    into it. The archaeology settles it in the header's favour:

    - The location constraint is issue athenaeum#749 AC ("outside the wiki
      corpus (so they never become claims and never enter the embedded
      index)"). It was never retired. The athenaeum#911 design lock
      (``docs/extending/whole-store-adapter-design.md``) cites athenaeum#711
      only in §8, as a scheduling gate on athenaeum#718 — never the ledger
      location — and never cites athenaeum#749, "become claims", or the
      embedded index at all.
    - athenaeum#980 relocated this file by a purely mechanical rule ("is it
      named in §5.2's table?"), and neither R3 commit (``338cc0f3``,
      ``a3198878``) touched the header comment three lines above
      :data:`PUSH_RECORDS_FILENAME`. That is an override that did not notice
      the constraint, not a supersession that retired it.
    - PR athenaeum#1080's own "Ambiguities I resolved" §3 proves the R3 lane *honoured*
      this exact constraint wherever it saw it: ``_decay_sweep_records.jsonl``
      and ``_push_references.jsonl`` were classified ``operational``/
      ``store-durable`` and deliberately **not** relocated, because moving one
      into ``wiki_root`` "would directly conflict with that issue's own AC"
      (athenaeum#969 — which words its AC as "outside the wiki corpus (same
      discipline as ``_push_records.jsonl``)", making THIS ledger the cited
      precedent). Applied consistently, that same reasoning keeps this file in
      the cache dir.
    - R3 is therefore satisfied without ``wiki_root``: R3 requires a *class
      declaration*, and §5.3 requires only that an ``operational`` artifact
      share a restore point with the ``source`` it attests to. The registry
      already carries ``push-references-ledger`` as ``operational``/
      ``store-durable`` at ``location="cache dir"``, so "store-durable implies
      wiki root" is false on R3's own terms. Co-locating both halves also
      un-splits ``precision = referenced / pushed``, which athenaeum#1512
      flagged as a split-brain metric when the two ledgers diverge.

    Observed harm that forced the question (athenaeum#1591): on the live
    deployment a librarian run committed ``wiki/_push_records.jsonl`` into the
    knowledge corpus. Note that the commit itself is NOT what a relocation
    fixes — :meth:`athenaeum.storage.filestore.FilesystemStore.snapshot` is ``git add -A``
    over ``knowledge_root``, so telemetry anywhere inside the knowledge root
    gets committed either way. What the cache dir buys is that the ledger sits
    outside ``knowledge_root`` entirely, which is what athenaeum#749's AC
    actually asks for.

    The athenaeum#1512 *cache_dir*-is-not-an-isolation-signal caveat is now
    moot here — there is only one branch — but the CLI-layer fix in
    :func:`athenaeum._cmd_push_metrics._resolve_record_wiki_root` is kept: it
    is the surface that scopes ``--cache-dir`` for the operator, and this
    function is no longer the only thing standing between a scratch run and
    the live store.
    """
    canonical_path = push_records_path(cache_dir)
    return canonical_path


def reference_records_path(cache_dir: Path | None = None) -> Path:
    """Resolve the reference-determination ledger path."""
    return resolve_cache_dir(cache_dir) / REFERENCE_RECORDS_FILENAME


# ---------------------------------------------------------------------------
# Redaction — ids only, never content, never a name-derived slug
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """Char/4 token estimate (see module docstring). Never negative."""
    return max(0, len(text) // _CHARS_PER_TOKEN)


def opaque_push_id(filename: str, fm: dict[str, object] | None) -> str:
    """Return the id to record for one pushed page — NEVER a name-derived slug.

    - When the page carries a frontmatter ``uid`` (every compiled wiki entity
      does — person, project, concept, anything), that opaque hex id is
      returned. This is the ONLY safe id for a person page: the on-disk
      filename is ``<uid>-<slugified-name>.md`` (see
      :meth:`athenaeum.models.WikiEntity.filename`), so using the filename
      would leak a name-derived slug into a supposedly content-free record.
    - When there is no ``uid`` (a raw/auto-memory intake hit, not yet
      compiled into an entity), the indexed *filename* is used instead. Raw
      intake filenames are timestamp+hash (e.g.
      ``20260802T023311Z-3f0ea402.md``), never name-derived, so this fallback
      carries no PII.
    """
    if fm:
        uid = fm.get("uid")
        if isinstance(uid, str) and uid.strip():
            return uid.strip()
    return filename


#: Matches the leading ``<8-or-16-hex-uid-prefix>-`` an entity's on-disk filename
#: carries (``athenaeum.models.WikiEntity.filename``: ``<uid>-<slug>.md``).
#: A raw-intake filename (``<timestamp>Z-<hash>.md``, e.g.
#: ``20260802T023311Z-3f0ea402.md``) never matches: its 9th character is
#: ``T``, never ``-``, and a 16-hex uid is only matched when all 16 are hex.
#: Mirrors the pre-convergence shell hook's ``_pm_opaque_push_id`` case pattern
#: (issue athenaeum#1343, issue athenaeum#1362).
# A compiled entity's filename is `<uid>-<slug>.md`, or `<uid>.md` on a store
# that opted in to opaque file names (athenaeum#3077); both yield the bare uid.
_UID_PREFIX_RE = re.compile(r"^([0-9a-f]{16}|[0-9a-f]{8})(?:-|(?=\.md$))")


def opaque_push_id_from_filename(filename: str) -> str:
    """Return a PII-safe push id derived from a filename ALONE — no frontmatter.

    For a caller that only has an index row (issue athenaeum#1362's sidecar
    path: the FTS5 ``wiki`` table has no ``uid`` column, so
    :func:`opaque_push_id` — which requires *fm* to find one — is not
    usable there). Reproduces the pre-convergence shell hook's
    ``_pm_opaque_push_id`` behaviour in Python:

    - A compiled entity's filename (``<uid-prefix>-<slug>.md``, 8 or 16 hex) is
      truncated to just the uid prefix, so the name-derived slug
      never reaches the ledger. An opaque file name (``<uid>.md``, written on a
      store with ``opaque_filenames: true``) yields the same bare uid, so both
      name shapes record the id the MCP ``recall`` path records.
    - Anything else (a raw-intake filename, which is never name-derived) is
      recorded whole, same as :func:`opaque_push_id`'s no-``uid`` branch.

    Prefer :func:`opaque_push_id` when frontmatter is available (the MCP
    ``recall`` path) — it is exact rather than pattern-matched. This
    function exists only for a caller with no frontmatter to consult.
    """
    m = _UID_PREFIX_RE.match(filename)
    if m:
        return m.group(1)
    return filename


# ---------------------------------------------------------------------------
# Push records
# ---------------------------------------------------------------------------


@dataclass
class PushedItem:
    """One pushed page, as it will appear in a push record's ``items`` list.

    Every field is an id, a classification token, or a count — never content.

    ``tier`` is the ACCESS tier (frontmatter ``access:`` -> ``open``/
    ``internal``), not a retrieval-cost tier — kept as-is for backward
    compatibility with every existing reader of this field.

    A separate ``memory_tier`` field (issue athenaeum#1345 AC7) used to carry
    the retrieval-cost classification ``hot``/``warm``/``cold``/``refused``
    alongside it. Issue athenaeum#1514 retired that vocabulary, so this
    writer no longer emits the key — see :meth:`PushRecord.to_dict`.
    **Historical rows keep it**, and every reader of the ledger must keep
    tolerating both shapes: the key's ABSENCE means "written after the
    vocabulary was retired", not "unknown tier". The push-tail CLI contract
    (:data:`_TAIL_PUSH_ITEM_FIELDS`) still projects it, so an audit of
    pre-athenaeum#1514 traffic stays reproducible.
    """

    id: str
    tier: str
    scope: str
    token_cost: int
    #: Issue athenaeum#3731: why this page was pushed. ``score`` is the
    #: ranking path's own relevance score, in the backend's native scale
    #: (``docs/reference/data-formats.md``); ``rank`` is its 1-based position
    #: in the push; ``matched_terms`` is the subset of the row's
    #: ``query_terms`` the backend can attribute to the page. Each is
    #: ``None`` (key omitted from the row) when the writer has no value --
    #: never a guess -- so a row written before the field existed, or by a
    #: path that cannot attribute, simply lacks the key.
    score: float | None = None
    rank: int | None = None
    matched_terms: list[str] | None = None


@dataclass
class WithheldItem:
    """One candidate a push did NOT carry (issue athenaeum#3731).

    ``id`` comes from the same opaque-id function as :class:`PushedItem`, so
    the ledger stays content-free. ``reason`` is one of
    :data:`WITHHELD_REASONS`.
    """

    id: str
    score: float | None
    reason: str


#: Why a candidate was withheld from a push (issue athenaeum#3731).
WITHHELD_BELOW_FLOOR = "below_floor"
WITHHELD_CAP = "cap"
WITHHELD_BUDGET = "budget"


@dataclass
class PushRecord:
    """One push event: everything ``recall`` rendered into one response.

    Fields are exactly the issue athenaeum#711 acceptance list: session id, timestamp,
    the pushed claim/page ids, tier, matched scope, and token cost of the
    pushed block — plus a ``query`` HASH (never the raw query text, which can
    carry PII) so a later reproducibility check can correlate two pushes of
    the same query without storing content.

    ``source`` (issue athenaeum#1362, additive, SCHEMA_VERSION unchanged):
    ``"sidecar"`` for a row
    written by :func:`athenaeum.context.record_context_push` (the
    ``athenaeum context`` CLI adapter's unprompted push path); :data:`SOURCE_HOOK`
    (issue athenaeum#1478) for a row written by :func:`record_hook_push` (the
    per-turn ``UserPromptSubmit`` recall hook's own unprompted push, reported
    via ``athenaeum push-metrics record``); left at its default ``""`` for
    the MCP ``recall`` path, which must keep OMITTING the key entirely
    rather than writing an explicit ``"recall"`` value — every row written
    before issue athenaeum#1362 has no ``source`` key at all, and the
    documented reader rule (``docs/reference/configuration.md``) is "check
    for the specific value; an absent key, and ONLY an absent key, means an
    explicit ``recall`` push" — changing that default, or treating any
    unrecognized value as ``recall`` by elimination, would reinterpret
    either every historical row or every future third-source row.

    ``session_attribution`` (issue athenaeum#1541, additive, SCHEMA_VERSION
    unchanged — same precedent as ``source``) records HOW ``session_id`` was
    determined:
    :data:`ATTRIBUTION_TRANSCRIPT` when it was joined from the transcript
    carrying this call's ``toolUseId``, :data:`ATTRIBUTION_ENV_UNRESOLVED`
    when that join failed and the row fell back to the process environment's
    possibly-stale id. Default ``""`` (key omitted) for every writer that
    does not resolve attribution — including every row written before this
    field existed, which must keep reading as "provenance unknown" rather
    than being retroactively claimed as either value (AC5: history is not
    rewritten).

    **Deliberately NOT named or shaped like ``source``**, and never conflated
    with it: ``source`` says which WRITER produced the row (sidecar / hook /
    MCP recall); this says how much to trust the row's session id. Issue
    athenaeum#1542 owns ``source``'s semantics concurrently.
    """

    session_id: str
    ts: str
    query_hash: str
    backend: str
    items: list[PushedItem] = field(default_factory=list)
    source: str = ""
    session_attribution: str = ""
    skip_reason: str = ""
    #: Issue athenaeum#3732: set only on a ``skip_reason == "budget"`` row --
    #: ``{"step", "elapsed_ms", "budget_ms"}`` for the hook step that ran out
    #: of its foreground budget. ``None`` (key omitted) everywhere else.
    skipped: dict[str, Any] | None = None
    query_terms: list[str] | None = None
    extractor: str = ""
    #: Issue athenaeum#3070: how many linked-neighbour lines the per-turn push
    #: carried. ``None`` (key omitted) for every writer that does not render
    #: neighbours, and for every row written before the field existed.
    neighbour_lines: int | None = None
    #: Issue athenaeum#3731: the top-N candidates this push did NOT carry
    #: (``id``, ``score``, ``reason`` only), and the full count of them.
    #: ``None`` (keys omitted) for every writer that does not know its
    #: withheld set and for every row written before the field existed;
    #: ``[]`` / ``0`` means "knew, and nothing was withheld".
    withheld: list[WithheldItem] | None = None
    withheld_total: int | None = None
    #: Issue athenaeum#3739: whether the MCP ``recall`` caller passed a
    #: non-empty ``claimed_scope`` -- a yes/no flag only; the scope value is
    #: never written. Set only by the MCP ``recall`` path. ``None`` (key
    #: omitted) for every other writer (hook, sidecar) and for every row
    #: written before the field existed, which a reader must count as
    #: "unknown", never as ``False`` -- the same per-row optional-key rule as
    #: ``neighbour_lines``, so SCHEMA_VERSION is not bumped.
    claimed_scope_passed: bool | None = None

    @property
    def total_token_cost(self) -> int:
        return sum(item.token_cost for item in self.items)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "v": SCHEMA_VERSION,
            "session_id": self.session_id,
            "ts": self.ts,
            "query_hash": self.query_hash,
            "backend": self.backend,
            # ``memory_tier`` was emitted here until issue athenaeum#1514
            # retired the retrieval-cost vocabulary; SCHEMA_VERSION is
            # deliberately NOT bumped, for the same reason its addition did
            # not bump it — this is a per-item optional key, and every
            # documented reader rule for the ledger is already
            # "check for the specific value; an absent key means the writer
            # did not have one." Rows written before the removal keep theirs.
            "items": [
                _item_to_dict(it)
                for it in self.items
            ],
            "pushed_count": len(self.items),
            "token_cost": self.total_token_cost,
            "token_cost_estimated": True,
        }
        if self.source:
            d["source"] = self.source
        if self.session_attribution:
            d["session_attribution"] = self.session_attribution
        if self.skip_reason:
            d["skip_reason"] = self.skip_reason
        # Issue athenaeum#3732: optional on read, like ``skip_reason``.
        if self.skipped is not None:
            d["skipped"] = dict(self.skipped)
        # Issue athenaeum#2916: optional on read -- rows written before it
        # (and rows with the field switched off) carry neither key.
        if self.query_terms is not None:
            d["query_terms"] = list(self.query_terms)
        if self.extractor:
            d["extractor"] = self.extractor
        # Issue athenaeum#3070: optional on read, like `query_terms`.
        if self.neighbour_lines is not None:
            d["neighbour_lines"] = self.neighbour_lines
        # Issue athenaeum#3731: optional on read, like `neighbour_lines`.
        if self.withheld is not None:
            d["withheld"] = [
                _withheld_to_dict(w) for w in self.withheld
            ]
        if self.withheld_total is not None:
            d["withheld_total"] = self.withheld_total
        # Issue athenaeum#3739: optional on read; absent means "unknown".
        if self.claimed_scope_passed is not None:
            d["claimed_scope_passed"] = bool(self.claimed_scope_passed)
        return d


def _round_score(score: float) -> float:
    """Score as recorded in the ledger: 4 significant figures bounds the row's
    bytes without erasing a tiny score. FTS5 clamps a common term's idf to about
    1e-6, so fixed decimals would collapse every weak BM25 match to ``-0.0``."""
    return float(f"{float(score):.4g}")


def _item_to_dict(it: PushedItem) -> dict[str, Any]:
    """One ``items[]`` entry. Issue athenaeum#3731 keys appear only when set."""
    d: dict[str, Any] = {
        "id": it.id,
        "tier": it.tier,
        "scope": it.scope,
        "token_cost": it.token_cost,
    }
    if it.score is not None:
        d["score"] = _round_score(it.score)
    if it.rank is not None:
        d["rank"] = it.rank
    if it.matched_terms:
        d["matched_terms"] = list(it.matched_terms)
    return d


def _withheld_to_dict(w: WithheldItem) -> dict[str, Any]:
    """One ``withheld[]`` entry: id, score and reason, nothing else."""
    d: dict[str, Any] = {"id": w.id}
    if w.score is not None:
        d["score"] = _round_score(w.score)
    d["reason"] = w.reason
    return d


#: Issue athenaeum#3732: ``skip_reason`` of a turn whose hook step ran out of
#: its foreground budget. Lives here (not in ``context``) so the tail shaping
#: needs no ``context`` import.
SKIP_REASON_BUDGET = "budget"


def _query_hash(query: str) -> str:
    """Stable, content-free digest of a query string (never the raw text)."""
    import hashlib

    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:16]


def build_push_record(
    *,
    session_id: str,
    query: str,
    backend: str,
    hits: list[tuple[str, dict[str, object], int]],
    session_attribution: str = "",
    claimed_scope_passed: bool | None = None,
) -> PushRecord:
    """Build a :class:`PushRecord` from rendered recall hits.

    Args:
        session_id: the consuming session's id (``CLAUDE_CODE_SESSION_ID``, or
            the MCP caller's session id when available; resolved via
            :func:`resolve_session_id`). Never empty-string silently accepted
            by the writer — see :func:`record_push`.
        query: the raw recall query text. Only its hash is retained.
        backend: the search backend name actually used (``keyword`` /
            ``fts5`` / ``vector``) — the retrieval mechanism tier.
        hits: ``(filename, fm, tokens)`` for each hit actually RENDERED into
            the response (post Layer-C authorization / policy filtering — a
            hit dropped before rendering was never pushed). ``tokens`` is the
            CALLER's already-computed token estimate of the fully rendered
            recall block (issue athenaeum#1567) — this function does not
            re-estimate from text, so a caller that only has the 400-char
            snippet must size ``tokens`` from whatever it actually renders,
            never from the snippet alone (that undercounts and was the bug
            issue athenaeum#1567 fixed: the ledger used to saturate at 100
            tokens, one estimate_tokens(400-char snippet) away from the
            budget path's own number for the same hit).
        session_attribution: issue athenaeum#1541 — how *session_id* was
            determined (:data:`ATTRIBUTION_TRANSCRIPT` /
            :data:`ATTRIBUTION_ENV_UNRESOLVED`), normally
            :attr:`SessionAttribution.attribution` straight from
            :meth:`ToolUseSessionResolver.resolve`. Default ``""`` omits the
            key entirely, which is what a caller that did not resolve
            attribution must write — never a guessed value.
        claimed_scope_passed: issue athenaeum#3739 — whether the MCP
            ``recall`` caller passed a non-empty ``claimed_scope`` (see
            :func:`claimed_scope_was_passed`). Default ``None`` omits the key,
            which is what every writer other than MCP ``recall`` must write.
    """
    items: list[PushedItem] = []
    for filename, fm, tokens in hits:
        pid = opaque_push_id(filename, fm)
        access = fm.get("access") if fm else None
        tier = str(access).strip() if isinstance(access, str) and access.strip() else "internal"
        scope = "owner"
        roles = fm.get("audience") if fm else None
        if isinstance(roles, list) and roles:
            scope = ",".join(sorted(str(r) for r in roles if r))
        elif tier == "open":
            scope = "open"
        items.append(
            PushedItem(
                id=pid,
                tier=tier,
                scope=scope,
                token_cost=tokens,
            )
        )
    return PushRecord(
        session_id=session_id,
        ts=now_iso(),
        query_hash=_query_hash(query),
        backend=backend,
        items=items,
        session_attribution=session_attribution,
        claimed_scope_passed=claimed_scope_passed,
    )


def claimed_scope_was_passed(claimed_scope: object) -> bool:
    """Issue athenaeum#3739: did a ``recall`` caller pass a claimed scope?

    True only for a string with non-whitespace content. ``None``, ``""`` and a
    whitespace-only string are all "no scope": none of them names a scope, so
    counting them as passed would overstate how often callers scope a recall.
    """
    return isinstance(claimed_scope, str) and bool(claimed_scope.strip())


def record_push(
    record: PushRecord,
    *,
    cache_dir: Path | None = None,
    wiki_root: Path | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Append one push record to the durable ledger. Best-effort.

    No-ops (returns ``False``) when instrumentation is disabled
    (:func:`athenaeum.config.resolve_push_metrics_enabled`) or the record has
    no session id or no pushed items (nothing to measure). Every failure is
    swallowed and logged at warning level — a ledger write must NEVER break
    or slow the live recall path, but a silent failure here would produce the
    same "reads as zero forever" hazard athenaeum#568 fixed for the spend ledger.

    The one exception is a refusal from the storage seam (a *cache_dir* inside a
    store location): that is a misconfiguration, not a disk failure, so
    :class:`~athenaeum.storage.local.LocalRefusal` propagates. Every in-repo caller
    (``record_hook_push``, ``context.record_context_push``, the MCP ``recall`` path)
    wraps this call in its own best-effort guard, so recall is unaffected.

    *wiki_root*, when supplied, routes through
    :func:`durable_push_records_path`. Since issue athenaeum#1591 that
    resolves to the cache dir either way — both branches below now yield the
    same path, and *wiki_root* is otherwise unused (issue athenaeum#2467
    removed the stranded-ledger warning it used to enable).
    """
    try:
        from athenaeum.config import resolve_push_metrics_enabled

        if not resolve_push_metrics_enabled(config):
            return False
        if not record.session_id:
            return False
        # A skip row (``skip_reason`` set) carries no items by design: it
        # records that a turn was deliberately NOT pushed.
        if not record.items and not record.skip_reason:
            return False
        path = (
            durable_push_records_path(wiki_root, cache_dir=cache_dir)
            if wiki_root is not None
            else push_records_path(cache_dir)
        )
        _append_line(path, json.dumps(record.to_dict(), separators=(",", ":")) + "\n")
        return True
    except _STORAGE_REFUSALS:
        raise
    except Exception as exc:  # noqa: BLE001 — must never break recall
        log.warning(
            "push-metrics record write FAILED (%s): %s — this session's push "
            "will be invisible to the baseline/coverage commands",
            type(exc).__name__,
            exc,
        )
        return False


def record_hook_push(
    session_id: str,
    ids: Iterable[str],
    *,
    query: str = "",
    backend: str = "",
    cache_dir: Path | None = None,
    wiki_root: Path | None = None,
    config: dict[str, Any] | None = None,
) -> bool:
    """Route one hook-path push into the durable ledger, tagged :data:`SOURCE_HOOK`
    (issue athenaeum#1478).

    The per-turn ``UserPromptSubmit`` recall hook (a
    separate repo, out of this issue's scope) fires on EVERY prompt and
    injects wiki content unbidden — the highest-frequency recall moment in
    the system, and, before this issue, the only one with no push instrument
    at all. This issue's own comparison, measured on the operator's host:
    5657 spend rows against 200 push rows, because the hook's extractor
    (:mod:`athenaeum.query_topics`) records spend but nothing calls
    :func:`record_push` on that path.

    This is the **decided option 2** from the issue body: a small reporting
    entry point the hook calls with the ids it actually injected, rather
    than instrumenting inside :mod:`athenaeum.query_topics` and recording a
    superset of what the hook's own downstream ranking/rendering decided to
    show (option 1, rejected — a knowingly-approximate precision figure is
    worse than an absent one; see this function's caller,
    ``athenaeum push-metrics record`` in :mod:`athenaeum._cmd_push_metrics`).

    Routes through the SAME :func:`record_push` / :class:`PushRecord` /
    :class:`PushedItem` the MCP ``recall`` path and the sidecar adapter
    (:func:`athenaeum.context.record_context_push`, issue athenaeum#1362)
    already write through, so a hook-path row can never drift onto an
    independently-shaped ledger row.

    Args:
        session_id: the consuming Claude Code session's id. The CALLER is
            expected to have already resolved this (its own
            ``CLAUDE_CODE_SESSION_ID``/stdin payload, or
            :func:`resolve_session_id`) — this function performs no
            resolution of its own, so an empty string here is always a
            genuine, loud-in-the-caller no-op, never the silent-no-op shape
            issue athenaeum#734 caught once (a variable name read but never
            exported, so the guard was always false).
        ids: the ids ACTUALLY injected into the turn — opaque uids or raw-
            intake filenames, the same vocabulary :func:`opaque_push_id` /
            :func:`opaque_push_id_from_filename` produce. Each is passed
            through :func:`opaque_push_id_from_filename`, so a caller that
            hands through a raw compiled-entity filename (rather than an
            already-opaque id) still never leaks its name-derived slug.
            Blank/whitespace-only entries are dropped.
        query: optional raw query text; only its hash is ever retained (see
            :func:`_query_hash`) — never the caller's substrings.
        backend: optional retrieval-backend label, recorded as-is.

    Known limitation: the hook hands over ids only — no frontmatter, no
    rendered text, no audience string — so per-item ``tier``, ``scope``, and
    ``token_cost`` cannot be read from the caller. They are recorded at the
    same safe, documented defaults :func:`athenaeum.context.record_context_push`
    already uses for its own no-frontmatter case (``tier="internal"``,
    ``scope="owner"``), plus ``token_cost=0`` (no rendered text to size an
    estimate from) — never fabricated, and never omitted, since the record
    shape must stay indistinguishable from every other :func:`record_push`
    caller's (this issue's own acceptance criterion).

    Best-effort: catches everything and returns ``False`` without raising —
    same guarantee :func:`athenaeum.context.record_context_push` makes for
    the sidecar path. This call runs fire-and-forget, out of band of the
    turn it instruments (this issue's own constraint: "a ledger failure must
    never break the 3s recall budget"), so it must never leave a traceback
    in a backgrounded caller's stderr. Failures are logged at ``debug``
    (issue athenaeum#540 L19) — swallowed, never fully silent.
    """
    try:
        clean_ids = [str(i).strip() for i in ids if str(i).strip()]
        if not session_id or not clean_ids:
            return False
        items = [
            PushedItem(
                id=opaque_push_id_from_filename(pid),
                tier="internal",
                scope="owner",
                token_cost=0,
            )
            for pid in clean_ids
        ]
        record = PushRecord(
            session_id=session_id,
            ts=now_iso(),
            query_hash=_query_hash(query),
            backend=backend,
            items=items,
            source=SOURCE_HOOK,
        )
        return record_push(record, cache_dir=cache_dir, wiki_root=wiki_root, config=config)
    except Exception:  # must never break the turn this hook instruments
        log.debug("push-metrics: hook-path push recording failed", exc_info=True)
        return False


def read_push_records(
    cache_dir: Path | None = None,
    *,
    wiki_root: Path | None = None,
    include_skips: bool = False,
) -> list[dict[str, Any]]:
    """Read every push record. Tolerates a torn trailing line; never raises.

    Skip rows (a turn deliberately not pushed, ``skip_reason`` set; issue
    athenaeum#2914) share the ledger file but are NOT pushes: they are
    dropped here by default so every existing reader (coverage, baseline,
    liveness, usage) keeps counting only real pushes. Pass
    ``include_skips=True`` -- or use :func:`read_skip_records` -- to see them.

    *wiki_root*, when supplied, resolves via :func:`durable_push_records_path`
    — the SAME resolution :func:`record_push` uses, so a read against a given
    store always finds exactly what the matching write produced (never split
    across two locations). Since issue athenaeum#1591 both branches resolve to
    the cache dir, so this is now unconditionally true rather than true by
    matching-resolver construction.
    """
    path = (
        durable_push_records_path(wiki_root, cache_dir=cache_dir)
        if wiki_root is not None
        else push_records_path(cache_dir)
    )
    rows = _read_jsonl(path)
    if include_skips:
        return rows
    return [r for r in rows if not r.get("skip_reason")]


@dataclass
class ClaimedScopeSummary:
    """Issue athenaeum#3739: how often MCP ``recall`` calls passed a scope.

    Counts only, never a scope value, query or session id. ``recall_rows``
    are push rows with no ``source`` key (the documented reader rule for an
    explicit MCP ``recall`` push); hook and sidecar rows are excluded.
    ``unknown`` counts recall rows written before ``claimed_scope_passed``
    existed: they are kept out of both ``passed`` and ``not_passed``, and out
    of ``share_passed``'s denominator, rather than read as ``False``.
    """

    since: str | None
    recall_rows: int = 0
    passed: int = 0
    not_passed: int = 0
    unknown: int = 0

    @property
    def share_passed(self) -> float | None:
        known = self.passed + self.not_passed
        return self.passed / known if known else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "since": self.since,
            "recall_rows": self.recall_rows,
            "claimed_scope_passed_true": self.passed,
            "claimed_scope_passed_false": self.not_passed,
            "claimed_scope_passed_unknown": self.unknown,
            "share_passed": self.share_passed,
        }


def summarize_claimed_scope_passed(
    rows: Iterable[dict[str, Any]], *, since: datetime | None = None
) -> ClaimedScopeSummary:
    """Count MCP ``recall`` rows by ``claimed_scope_passed`` (issue athenaeum#3739).

    *rows* are raw push-ledger rows (:func:`read_push_records`). Skip rows and
    rows carrying any ``source`` (hook, sidecar, or a future writer) are not
    MCP ``recall`` rows and are ignored. With *since*, a row whose ``ts`` is
    missing, unparsable or earlier is outside the window. A non-boolean
    ``claimed_scope_passed`` value counts as unknown.
    """
    summary = ClaimedScopeSummary(since=since.isoformat() if since else None)
    for row in rows:
        if row.get("skip_reason") or row.get("source"):
            continue
        if since is not None:
            ts = _parse_ts(row.get("ts"))
            if ts is None or ts < since:
                continue
        summary.recall_rows += 1
        flag = row.get("claimed_scope_passed")
        if flag is True:
            summary.passed += 1
        elif flag is False:
            summary.not_passed += 1
        else:
            summary.unknown += 1
    return summary


def read_skip_records(
    cache_dir: Path | None = None, *, wiki_root: Path | None = None
) -> list[dict[str, Any]]:
    """Only the skip rows (issue athenaeum#2914), so the skip rate is
    ``len(skips) / (len(skips) + len(pushes))`` over a window."""
    return [
        r
        for r in read_push_records(cache_dir, wiki_root=wiki_root, include_skips=True)
        if r.get("skip_reason")
    ]


# ---------------------------------------------------------------------------
# Liveness assertion (issue athenaeum#1422)
# ---------------------------------------------------------------------------

#: Window size for the sidecar-liveness assertion below. The incident this
#: assertion exists to catch: the live ledger accumulated 186 total rows with
#: ZERO ``"source":"sidecar"`` rows before anyone noticed — the sidecar code
#: was merged, tested, and correct, but the deployed hook pointed at a
#: different (unwired) copy, so it never actually ran. 20 is chosen so the
#: SAME failure is flagged roughly an order of magnitude sooner than the 186
#: rows it took a human to notice it manually, while still being wide enough
#: to span several turns/sessions so one MCP-only session (no sidecar
#: activity, e.g. an agent that only ever calls `recall` explicitly) doesn't
#: read as a false FAIL by itself.
LIVENESS_WINDOW = 20

#: Outcome literals for :class:`LivenessResult`.
LIVENESS_PASS = "pass"
LIVENESS_FAIL = "fail"
LIVENESS_INCONCLUSIVE = "inconclusive"
#: issue athenaeum#1592 — distinct from LIVENESS_FAIL: FAIL means "the
#: window is full of untagged rows", STALE means "the ledger has stopped
#: advancing at all", a strictly stronger and unrelated finding.
LIVENESS_STALE = "stale"

#: Freshness threshold for the athenaeum#1592 recency predicate: the
#: newest row in a FULL (>= window) ledger must be no older than this, or
#: the assertion reports STALE regardless of tagging. The observed
#: incident: the ledger froze for almost three hours (source: athenaeum#1591,
#: the ledger had migrated to a second, unread location) while `liveness`
#: kept reporting PASS forever, because every one of its predicates was
#: about tagging/row-count, never time.
#:
#: One hour is chosen, not the incident's three, for the same reason
#: LIVENESS_WINDOW (20) undercuts the 186-row incident it was modeled on
#: by roughly an order of magnitude (see that constant's own comment): the
#: goal is to catch the SAME failure meaningfully sooner than a human
#: noticed it manually, not to reproduce the incident's own tolerance.
#: This predicate only fires once a FULL window (>= LIVENESS_WINDOW, i.e.
#: at least 20) of rows has already accumulated — see the INCONCLUSIVE
#: branch below — so by construction the system was recently active enough
#: to write 20 rows; going dark for a full hour immediately afterward is a
#: materially different signal than an idle weekend with no rows at all.
#: One hour is also generous enough to absorb any single ordinary gap
#: within a live session (a meeting, a long compile, a lunch break)
#: without alarming on it — the per-turn write cadence the hook path
#: instruments (issue athenaeum#1478) is normally minutes, not hours.
#:
#: This is a ledger-only signal and cannot distinguish "the sidecar path
#: broke" from "nobody used the system for over an hour after a burst of
#: 20 pushes" — both look identical from the ledger alone. See
#: :func:`check_sidecar_liveness`'s docstring for why that limitation is
#: stated here explicitly rather than papered over.
LIVENESS_STALE_AFTER = timedelta(hours=1)

#: AC3: the FAIL message's mandated next diagnostic step, verbatim — the
#: observed incident was a ready-time-clean, deploy-time-wrong artifact (two
#: merged PRs, an epic and four child issues, all aimed at a reference copy
#: wired to nothing), so the actionable next step is never "the code must be
#: broken" but "find out which copy is actually live."
_LIVENESS_NEXT_STEP = (
    "next step: determine which copy of the artifact is actually live before "
    "assuming the code is wrong"
)

#: Server-version states (issue athenaeum#1593), orthogonal to the ledger
#: `outcome` literals above: those ask "is the push-telemetry ledger
#: advancing and tagged correctly", this asks "is the CODE this running
#: process imported the same code currently INSTALLED on disk". A server can
#: be `SERVER_STATE_CURRENT` while the ledger reads FAIL, or `SERVER_STATE_STALE`
#: while the ledger reads PASS -- two different questions, never folded into
#: one field (see :class:`LivenessResult`'s own docstring on why `outcome`
#: is never inferred from other fields).
#:
#: The motivating incident (issue athenaeum#1593): a deploy reinstalled the
#: distribution at 2026-09-15 02:16 while two `athenaeum serve` processes
#: that started the day before kept running the PRE-install code -- nothing
#: surfaced it, because the only version ever read in the push-metrics path
#: was `_get_version()` (this process's own frozen belief about itself),
#: never compared against what is actually on disk.
SERVER_STATE_CURRENT = "current"
SERVER_STATE_STALE = "stale-server"
#: The installed distribution's version could not be determined at all (for
#: example a source checkout with no dist-info) -- absence of evidence, never
#: treated as evidence of staleness (that would false-alarm on every such
#: checkout, including this repo's own test suite in some layouts).
SERVER_STATE_UNKNOWN = "unknown"


@dataclass
class LivenessResult:
    """Outcome of one sidecar-liveness assertion run (issue athenaeum#1422;
    the recency predicate is issue athenaeum#1592).

    ``outcome`` is one of :data:`LIVENESS_PASS`, :data:`LIVENESS_FAIL`,
    :data:`LIVENESS_INCONCLUSIVE`, :data:`LIVENESS_STALE` — never inferred by
    a caller from the other fields, always this field directly, so "empty
    ledger reads as PASS" (the exact hazard AC2 rules out) cannot silently
    regress at a call site.

    ``server_state`` (issue athenaeum#1593) is a SEPARATE dimension, one of
    :data:`SERVER_STATE_CURRENT`, :data:`SERVER_STATE_STALE`,
    :data:`SERVER_STATE_UNKNOWN` — whether the CODE this process imported
    matches what is currently installed on disk. Always present, regardless
    of which ``outcome`` branch produced this result, so a stale server is
    never swallowed by an unrelated ledger-health finding.
    """

    outcome: str
    message: str
    window: int
    rows_checked: int
    sidecar_rows: int
    server_state: str = SERVER_STATE_UNKNOWN
    running_version: str = ""
    installed_version: str | None = None
    installed_version_mtime: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "message": self.message,
            "window": self.window,
            "rows_checked": self.rows_checked,
            "sidecar_rows": self.sidecar_rows,
            "server_state": self.server_state,
            "running_version": self.running_version,
            "installed_version": self.installed_version,
            "installed_version_mtime": self.installed_version_mtime,
        }


def check_sidecar_liveness(
    *,
    cache_dir: Path | None = None,
    wiki_root: Path | None = None,
    window: int = LIVENESS_WINDOW,
    now: datetime | None = None,
    running_version: str | None = None,
    installed_version: str | None = None,
    installed_version_mtime: float | None = None,
) -> LivenessResult:
    """Read-only assertion: does the push-telemetry ledger show the sidecar
    is actually running — AND actually advancing?

    *running_version*/*installed_version*/*installed_version_mtime* (issue
    athenaeum#1593) drive the SEPARATE ``server_state`` finding on every
    returned :class:`LivenessResult`, regardless of which ``outcome`` branch
    below fires. Defaults: *running_version* from :func:`_get_version` (this
    process's own belief, frozen the first time anything reads
    ``athenaeum.__version__``); *installed_version*/*installed_version_mtime*
    from a FRESH :func:`_installed_version_info` read of whatever is
    currently on disk. Callers pass explicit values only in tests, mirroring
    the *now* clock-injection shape below. ``server_state`` is
    :data:`SERVER_STATE_STALE` only when both versions are known AND differ
    — an unresolvable installed version (``None``, e.g. a source checkout
    with no dist-info) is :data:`SERVER_STATE_UNKNOWN`, never treated as
    evidence of staleness, and equal versions are always
    :data:`SERVER_STATE_CURRENT` (the required counter-example: matching
    versions must never warn).

    Reads the ledger via :func:`read_push_records` (the sanctioned reader —
    never re-parses the JSONL itself) and checks the most recent *window*
    rows for at least one ``"source":"sidecar"`` row, per the documented
    reader rule (``docs/reference/configuration.md`` §"The sidecar is a second
    writer"): ``rec.get("source") == "sidecar"`` marks a sidecar push; a
    missing key or any other value is an explicit ``recall`` push.

    *now* (issue athenaeum#1592) is the clock the recency predicate below
    compares the newest row's ``ts`` against; defaults to
    ``datetime.now(timezone.utc)``. Callers pass an explicit value only in
    tests — see :class:`TestSidecarLivenessRecency` for the clock-injection
    shape this enables (AC4): the same fixed ledger evaluated at two
    different instants, PASS before the threshold and STALE after it.

    Four outcomes, distinguished explicitly (AC2) — an empty or absent
    ledger NEVER reads as PASS, and a frozen ledger NEVER reads as PASS
    forever (the athenaeum#1592 defect: the original three-outcome version
    of this assertion asked only about TAGGING and ROW COUNT, never TIME,
    so a ledger frozen at any point in the past kept passing indefinitely
    because its last rows stayed sidecar-tagged forever):

    - :data:`LIVENESS_INCONCLUSIVE` — fewer than *window* rows recorded
      (this also covers an absent ledger: :func:`read_push_records` returns
      ``[]`` for a missing file, and ``0 < window``). Not enough signal to
      assert anything either way — including staleness: a system that has
      never accumulated a full window is indistinguishable, from the ledger
      alone, from one that is simply quiet, and must not be reported as
      broken just because its few rows happen to be old (AC2's negative
      case).
    - :data:`LIVENESS_STALE` — *window* rows exist, but the NEWEST one is
      older than :data:`LIVENESS_STALE_AFTER` as measured against *now*.
      Checked before the tag predicate below: a ledger that has stopped
      advancing at all is a strictly stronger, unrelated finding from
      whether its frozen rows happen to be tagged. This is a ledger-only
      signal and does NOT distinguish "the push path broke" from "nobody
      used the system for over the threshold" — both look identical from
      the ledger alone; see :data:`LIVENESS_STALE_AFTER`'s own comment for
      why that limitation is accepted rather than papered over, and why it
      only applies once a full window has accumulated.
    - :data:`LIVENESS_FAIL` — *window* rows exist, the newest is fresh, and
      NONE of the *window* is sidecar-tagged — the original observed
      incident's exact signature.
    - :data:`LIVENESS_PASS` — *window* rows exist, the newest is fresh, and
      at least one of them is sidecar-tagged.

    Never raises: this mirrors every other reader in this module (a ledger
    read must never be able to break the caller it's embedded in — see
    :func:`record_push`'s docstring for the write-side version of the same
    discipline). An unparsable newest-row ``ts`` cannot be distinguished
    from a frozen one, so it is reported as :data:`LIVENESS_STALE` rather
    than silently falling through to a tag-based PASS — the same
    "ambiguous signal never reads as PASS" discipline the INCONCLUSIVE
    branch already applies to row count.
    """
    if running_version is None:
        running_version = _get_version()
    if installed_version is None:
        installed_version, resolved_mtime = _installed_version_info()
        if installed_version_mtime is None:
            installed_version_mtime = resolved_mtime
    if installed_version is None:
        server_state = SERVER_STATE_UNKNOWN
    elif installed_version != running_version:
        server_state = SERVER_STATE_STALE
    else:
        server_state = SERVER_STATE_CURRENT

    def _result(outcome: str, message: str, rows_checked: int, sidecar_rows: int) -> LivenessResult:
        if server_state == SERVER_STATE_STALE:
            message = (
                f"{message} stale-server: running v{running_version}, installed "
                f"v{installed_version} on disk — restart the server to pick up "
                "the newer build (detection only; this never auto-restarts)."
            )
        return LivenessResult(
            outcome=outcome,
            message=message,
            window=window,
            rows_checked=rows_checked,
            sidecar_rows=sidecar_rows,
            server_state=server_state,
            running_version=running_version,
            installed_version=installed_version,
            installed_version_mtime=installed_version_mtime,
        )

    records = read_push_records(cache_dir, wiki_root=wiki_root)
    total = len(records)
    if total < window:
        return _result(
            LIVENESS_INCONCLUSIVE,
            (
                f"push-telemetry liveness: INCONCLUSIVE — {total} row(s) recorded "
                f"(ledger absent or under the {window}-row window); not enough "
                "signal to assert sidecar liveness yet."
            ),
            total,
            0,
        )
    current_time = now if now is not None else datetime.now(tz=timezone.utc)
    newest_ts = _parse_ts(records[-1].get("ts"))
    if newest_ts is None or (current_time - newest_ts) > LIVENESS_STALE_AFTER:
        stale_hours = LIVENESS_STALE_AFTER.total_seconds() / 3600
        if newest_ts is None:
            age_desc = "the newest row's timestamp is unparsable"
        else:
            age_hours = (current_time - newest_ts).total_seconds() / 3600
            age_desc = f"the newest row is {age_hours:.1f}h old"
        return _result(
            LIVENESS_STALE,
            (
                f"push-telemetry liveness: STALE — {window} rows recorded but "
                f"{age_desc}, past the {stale_hours:g}h freshness threshold; the "
                "ledger has stopped advancing (this does not by itself distinguish "
                "a broken push path from a system that has simply been idle for "
                "longer than the threshold)."
            ),
            window,
            0,
        )
    recent = records[-window:]
    sidecar_rows = sum(1 for rec in recent if rec.get("source") == "sidecar")
    if sidecar_rows == 0:
        return _result(
            LIVENESS_FAIL,
            (
                f"push-telemetry liveness: FAIL — 0/{window} of the most recent "
                f"rows are sidecar-tagged; {_LIVENESS_NEXT_STEP}."
            ),
            window,
            0,
        )
    return _result(
        LIVENESS_PASS,
        (
            f"push-telemetry liveness: PASS — {sidecar_rows}/{window} of the "
            "most recent rows are sidecar-tagged."
        ),
        window,
        sidecar_rows,
    )


def read_reference_records(cache_dir: Path | None = None) -> list[dict[str, Any]]:
    """Read every reference-determination record. Tolerates a torn trailing
    line; never raises. Public counterpart to :func:`read_push_records`
    (issue athenaeum#968): both are the sanctioned way to read these ledgers —
    :mod:`athenaeum.usage_report` uses
    this instead of reaching for the private :func:`_read_jsonl` helper.
    """
    return _read_jsonl(reference_records_path(cache_dir))


def read_recent_reference_records(
    last: int, cache_dir: Path | None = None
) -> list[dict[str, Any]]:
    """The latest reference record of each of the last *last* distinct sessions,
    oldest first (issue athenaeum#3733).

    Reads the reference ledger from its END and stops as soon as *last* distinct
    ``session_id`` values have been seen, so the cost is bounded by the tail, never by
    the ledger's length. A session with several records contributes only its newest
    (latest wins). A record with no ``session_id`` is skipped. ``last <= 0`` reads
    nothing. Torn and malformed lines are skipped; never raises.
    """
    if last <= 0:
        return []
    picked: dict[str, dict[str, Any]] = {}
    try:
        for rec in _ledger_at(reference_records_path(cache_dir)).iter_reversed():
            sid = rec.get("session_id")
            if not isinstance(sid, str) or not sid or sid in picked:
                continue
            picked[sid] = rec
            if len(picked) >= last:
                break
    except (OSError, local.LocalRefusal):
        return []
    return list(reversed(picked.values()))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Every record of the ledger at *path*; a torn or stray line is skipped, never raised."""
    try:
        return _ledger_at(path).read(tolerant=True)
    except (OSError, local.LocalRefusal):
        return []


# ---------------------------------------------------------------------------
# Tail (issue athenaeum#1479): the documented public NDJSON contract
# ---------------------------------------------------------------------------

#: Field allowlist for a shaped push-tail record (issue athenaeum#1479). Built
#: explicitly from the raw ledger dict rather than passed through unchanged —
#: that indirection is the whole point of this issue: the on-disk row (built by
#: :meth:`PushRecord.to_dict`) stays free to change; only fields named here are
#: promoted into the documented CLI-output contract. See
#: docs/reference/configuration.md ("push-metrics tail — the public NDJSON
#: contract") for the authoritative shape.
#:
_TAIL_PUSH_ITEM_FIELDS = ("id", "tier", "scope", "token_cost")

#: Per-item fields projected ONLY when the raw row actually carries them —
#: the same include-when-present rule ``source`` and ``session_attribution``
#: already follow at the record level, applied per item.
#:
#: ``memory_tier`` is RETAINED as a projectable field even though issue
#: athenaeum#1514 stopped WRITING it: this allowlist is a projection over the
#: RAW on-disk row, and the ledger's pre-athenaeum#1514 history still carries
#: the field. Dropping it outright would make that history unreadable through
#: the documented CLI surface — including the exact bucketed audit that
#: discharged athenaeum#1514's own evidence gate (athenaeum#1560). Moving it
#: here rather than leaving it in the tuple above is what keeps a
#: post-retirement row from being shaped as ``"memory_tier": null``, which
#: would break the documented string type for a field whose real answer is
#: "this writer had no tier to record".
#: Issue athenaeum#3731: ``score`` / ``rank`` / ``matched_terms`` follow the
#: same rule.
_TAIL_PUSH_ITEM_OPTIONAL_FIELDS = ("memory_tier", "score", "rank", "matched_terms")


def _shape_tail_push_item(item: dict[str, Any]) -> dict[str, Any]:
    """Project one raw ledger ``items[]`` entry onto the public tail shape.

    :data:`_TAIL_PUSH_ITEM_FIELDS` is always projected; each field in
    :data:`_TAIL_PUSH_ITEM_OPTIONAL_FIELDS` appears only when the raw entry
    actually carries it, so a post-athenaeum#1514 row (no ``memory_tier``)
    omits the key rather than reporting a ``null`` for it.
    """
    shaped = {name: item.get(name) for name in _TAIL_PUSH_ITEM_FIELDS}
    for name in _TAIL_PUSH_ITEM_OPTIONAL_FIELDS:
        if name in item:
            shaped[name] = item[name]
    return shaped


def _shape_tail_push_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Build one ``record_type: "push"`` tail object from a raw push-ledger row.

    ``source`` is included ONLY when the raw row carries a non-empty value
    (an explicit MCP ``recall`` push never had the key at all) — the same
    "absent key means recall" reader rule documented for the raw ledger
    carries through unchanged to this shaped, public form.

    ``session_attribution`` (issue athenaeum#1541) follows the identical
    include-only-when-present rule, for the identical reason: every row
    written before the field existed has no such key, and an absent key means
    "provenance unknown", never either of its two values.

    Per-item ``memory_tier`` follows the same rule from the other direction
    (issue athenaeum#1514): rows written BEFORE the retrieval-cost vocabulary
    was retired carry it and still project it; rows written after do not have
    the key and must not be shaped as though they did. See
    :func:`_shape_tail_push_item`.
    """
    shaped: dict[str, Any] = {
        "record_type": "push",
        "v": raw.get("v", SCHEMA_VERSION),
        "session_id": raw.get("session_id", ""),
        "ts": raw.get("ts", ""),
        "query_hash": raw.get("query_hash", ""),
        "backend": raw.get("backend", ""),
        "items": [
            _shape_tail_push_item(item) for item in raw.get("items", []) if isinstance(item, dict)
        ],
        "pushed_count": raw.get("pushed_count", 0),
        "token_cost": raw.get("token_cost", 0),
        "token_cost_estimated": raw.get("token_cost_estimated", True),
    }
    source = raw.get("source")
    if source:
        shaped["source"] = source
    attribution = raw.get("session_attribution")
    if attribution:
        shaped["session_attribution"] = attribution
    # Issue athenaeum#2916: include-only-when-present, like ``source``.
    terms = raw.get("query_terms")
    if isinstance(terms, list):
        shaped["query_terms"] = [str(t) for t in terms]
    extractor = raw.get("extractor")
    if extractor:
        shaped["extractor"] = extractor
    # Issue athenaeum#3070: include-only-when-present, like ``query_terms``.
    neighbour_lines = raw.get("neighbour_lines")
    if isinstance(neighbour_lines, int) and not isinstance(neighbour_lines, bool):
        shaped["neighbour_lines"] = neighbour_lines
    # Issue athenaeum#3731: include-only-when-present, like ``neighbour_lines``.
    withheld = raw.get("withheld")
    if isinstance(withheld, list):
        shaped["withheld"] = [
            {name: w[name] for name in ("id", "score", "reason") if name in w}
            for w in withheld
            if isinstance(w, dict)
        ]
    withheld_total = raw.get("withheld_total")
    if isinstance(withheld_total, int) and not isinstance(withheld_total, bool):
        shaped["withheld_total"] = withheld_total
    # Issue athenaeum#3739: include-only-when-present; absent means unknown.
    scope_passed = raw.get("claimed_scope_passed")
    if isinstance(scope_passed, bool):
        shaped["claimed_scope_passed"] = scope_passed
    return shaped


def _shape_tail_skip_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Build one ``record_type: "skip"`` tail object from a budget-skip row
    (issue athenaeum#3732). Content-free: session id, ts and the skip fields."""
    skipped = raw.get("skipped")
    skipped = skipped if isinstance(skipped, dict) else {}
    return {
        "record_type": "skip",
        "v": raw.get("v", SCHEMA_VERSION),
        "session_id": raw.get("session_id", ""),
        "ts": raw.get("ts", ""),
        "skip_reason": raw.get("skip_reason", ""),
        "step": skipped.get("step", ""),
        "elapsed_ms": skipped.get("elapsed_ms"),
        "budget_ms": skipped.get("budget_ms"),
    }


def _shape_tail_reference_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Build one ``record_type: "reference"`` tail object from a raw
    reference-determination ledger row. Same explicit-allowlist discipline as
    :func:`_shape_tail_push_record`."""
    return {
        "record_type": "reference",
        "v": raw.get("v", SCHEMA_VERSION),
        "session_id": raw.get("session_id", ""),
        "ts": raw.get("ts", ""),
        "pushed_count": raw.get("pushed_count", 0),
        "referenced_count": raw.get("referenced_count", 0),
        "referenced_ids": list(raw.get("referenced_ids", [])),
        "precision": raw.get("precision"),
    }


def _tail_sort_key(rec: dict[str, Any]) -> datetime:
    """Sort key for newest-last ordering. An unparsable/missing ``ts`` sorts
    first (oldest), never dropped — a malformed timestamp is a data problem to
    surface, not to hide by silent exclusion."""
    return _parse_ts(rec.get("ts")) or datetime.min.replace(tzinfo=timezone.utc)


def tail_records(
    *,
    cache_dir: Path | None = None,
    wiki_root: Path | None = None,
    session_id: str | None = None,
    since: datetime | None = None,
    follow: bool = False,
    poll_interval: float = 0.5,
    max_polls: int | None = None,
) -> Iterable[dict[str, Any]]:
    """Yield the documented NDJSON tail contract: one shaped object per push
    record and per reference-determination record, newest-last (issue
    athenaeum#1479).

    Read-only: only calls :func:`read_push_records` / :func:`read_reference_records`
    (which never mutate the ledgers), never a write path of any kind.

    Args:
        session_id: when given, only records whose raw ``session_id`` field
            equals this value (exact match) are emitted. Without it, a viewer
            process that itself calls ``recall`` observes its own pushes mixed
            into the stream — the reason this filter exists.
        since: when given, only records whose ``ts`` is at/after this
            (timezone-aware) bound are emitted. Callers pass the result of
            :func:`athenaeum.spend.parse_since`.
        follow: after draining every currently-on-disk record, keep polling
            the ledgers and yield newly-appended records as they land — like
            ``tail -f``. Without it, this generator drains and returns.
        poll_interval: seconds slept between polls while following. Callers
            needing a fast, deterministic test loop pass a small value
            (including ``0``); the CLI default (``0.5``) is a real wall-clock
            wait.
        max_polls: bounds the number of follow polls (``None`` = unbounded,
            the CLI's real behaviour — runs until the caller stops iterating,
            e.g. Ctrl-C). A test passes a small integer so the loop is
            provably bounded rather than relying on wall-clock luck.

    Both ledgers are re-read on every drain/poll (the same whole-file read
    :func:`compute_baseline` and :func:`build_coverage_worksheet` already do)
    — simple and correct for the append-only ledgers this reads, not tuned
    for a ledger too large to reread. Ties in ``ts`` are broken by push
    records before reference records, then by each ledger's own on-disk
    order (a stable sort over that concatenation) — deterministic, never an
    arbitrary interleaving.
    """

    def _matches(rec: dict[str, Any]) -> bool:
        if session_id is not None and rec.get("session_id") != session_id:
            return False
        if since is not None:
            ts = _parse_ts(rec.get("ts"))
            if ts is None or ts < since:
                return False
        return True

    seen_push = 0
    seen_ref = 0

    def _drain() -> list[dict[str, Any]]:
        nonlocal seen_push, seen_ref
        # Issue athenaeum#3732: read with skips so a budget-skip row reaches
        # the tail as ``record_type: "skip"``; every other skip row
        # (``declared``, ``harness_injected``) is still dropped here, so the
        # contract is unchanged for them.
        all_rows = read_push_records(cache_dir, wiki_root=wiki_root, include_skips=True)
        refs = read_reference_records(cache_dir)
        new_rows = all_rows[seen_push:]
        new_refs = refs[seen_ref:]
        seen_push = len(all_rows)
        seen_ref = len(refs)
        batch = [
            _shape_tail_skip_record(r)
            if r.get("skip_reason") == SKIP_REASON_BUDGET
            else _shape_tail_push_record(r)
            for r in new_rows
            if not r.get("skip_reason") or r.get("skip_reason") == SKIP_REASON_BUDGET
        ] + [_shape_tail_reference_record(r) for r in new_refs]
        batch = [rec for rec in batch if _matches(rec)]
        batch.sort(key=_tail_sort_key)
        return batch

    yield from _drain()

    if not follow:
        return

    import time

    polls = 0
    while max_polls is None or polls < max_polls:
        if poll_interval:
            time.sleep(poll_interval)
        yield from _drain()
        polls += 1


# ---------------------------------------------------------------------------
# Reference determination (session end)
# ---------------------------------------------------------------------------

# Issue athenaeum#1566: reference determination's REPORTED outcome. The
# determination itself is best-effort and must never break session end, so
# every failure path here is swallowed — but swallowed silently is exactly
# what made the viewer's `used` column read `pending` forever with nothing
# anywhere naming a cause. These constants give the caller (the CLI's
# `--references-only` mode, which a SessionEnd hook can invoke
# unconditionally) something to log and a non-zero status to report.
#: Issue athenaeum#1585: a pushed page counts as used when the assistant's own
#: text reproduces any distinctive 4-word shingle of it — i.e. overlap strictly
#: above zero. Expressed as a floor rather than a tuned cutoff on purpose: a
#: magic threshold would make the `used` column an artifact of the threshold.
CONTENT_SIGNAL_MIN_OVERLAP = 0.0

#: Matches a push id only as a WHOLE token — not embedded in a longer
#: alphanumeric run. Issue athenaeum#1585: the sidecar path records an 8-hex uid
#: PREFIX, so an unanchored substring test marked a page "used" whenever the
#: session happened to contain a git SHA, a hex dump, or another uid sharing
#: those 8 characters. ``-``/``_``/``.`` stay outside the class so a genuine
#: reference by filename (``<id>-<slug>.md``) still matches.
_ID_BOUNDARY = "[0-9A-Za-z]"

REFERENCE_DETERMINED = "determined"
"""A reference record was computed AND appended for this session."""

REFERENCE_ALREADY_DETERMINED = "already-determined"
"""An identical record already exists — skipped, so the ledger is not double-counted."""

REFERENCE_NOOP = "noop"
"""Nothing to determine (instrumentation off, no session id, nothing pushed). Not a failure."""

REFERENCE_UNDETERMINED = "undetermined"
"""Pushes exist but the evidence needed to judge them could not be read. A failure."""

REFERENCE_ERROR = "error"
"""An unexpected exception was swallowed. A failure."""

# Machine-readable causes, paired with the outcomes above.
REFERENCE_REASON_DISABLED = "push-metrics-disabled"
REFERENCE_REASON_NO_SESSION_ID = "no-session-id"
REFERENCE_REASON_NO_PUSH_RECORDS = "no-push-records"
REFERENCE_REASON_NO_PUSHED_IDS = "no-pushed-ids"
#: The session has skip rows (``skip_reason`` set) and no push rows: every
#: turn was deliberately not pushed (issue athenaeum#2976), which is not the
#: same fact as "no push record exists".
REFERENCE_REASON_PUSH_SKIPPED = "push-skipped"
REFERENCE_REASON_TRANSCRIPT_NOT_FOUND = "transcript-not-found"
REFERENCE_REASON_TRANSCRIPT_EMPTY = "transcript-empty"

#: Reasons that mean "there was nothing to determine" rather than "determination failed".
_REFERENCE_NOOP_REASONS = frozenset(
    {
        REFERENCE_REASON_DISABLED,
        REFERENCE_REASON_NO_SESSION_ID,
        REFERENCE_REASON_NO_PUSH_RECORDS,
        REFERENCE_REASON_NO_PUSHED_IDS,
        REFERENCE_REASON_PUSH_SKIPPED,
    }
)

#: Outcomes an operator (or a hook) should treat as a failure.
REFERENCE_FAILURE_OUTCOMES = frozenset({REFERENCE_UNDETERMINED, REFERENCE_ERROR})


@dataclass
class ReferenceResult:
    """Per-session reference-determination outcome."""

    session_id: str
    ts: str
    pushed_ids: list[str]
    referenced_ids: list[str]

    @property
    def precision(self) -> float | None:
        """``referenced / pushed``, or ``None`` when nothing was pushed."""
        if not self.pushed_ids:
            return None
        return len(self.referenced_ids) / len(self.pushed_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": SCHEMA_VERSION,
            "session_id": self.session_id,
            "ts": self.ts,
            "pushed_count": len(self.pushed_ids),
            "referenced_count": len(self.referenced_ids),
            "referenced_ids": sorted(self.referenced_ids),
            "precision": self.precision,
        }


@dataclass
class ReferenceDeterminationStatus:
    """What one reference-determination attempt did, and why (athenaeum#1566 AC2).

    ``result`` is the determination itself when there was one; ``outcome`` and
    ``reason`` are always populated, including on the paths where ``result`` is
    ``None``. ``failed`` / ``exit_code`` are the two derived views a caller
    needs: a hook logs the message and reports the status, and a CLI turns the
    same status into a process exit code — WITHOUT either of them having to
    re-derive "was that None a no-op or a failure".
    """

    session_id: str
    outcome: str
    reason: str | None = None
    result: ReferenceResult | None = None
    recorded: bool = False
    detail: str | None = None

    @property
    def failed(self) -> bool:
        """True when determination was owed but could not be produced."""
        return self.outcome in REFERENCE_FAILURE_OUTCOMES

    @property
    def exit_code(self) -> int:
        """``1`` on a failure, ``0`` otherwise — the status a hook can log."""
        return 1 if self.failed else 0

    @property
    def message(self) -> str:
        """One human-readable line naming the session id and the cause."""
        parts = [f"reference determination {self.outcome} for session {self.session_id}"]
        if self.reason:
            parts.append(f"reason={self.reason}")
        if self.detail:
            parts.append(self.detail)
        return ": ".join(parts) if len(parts) == 1 else " — ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session": self.session_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "recorded": self.recorded,
            "failed": self.failed,
            "exit_code": self.exit_code,
        }
        if self.result is not None:
            payload["pushed_count"] = len(self.result.pushed_ids)
            payload["referenced_count"] = len(self.result.referenced_ids)
            payload["precision"] = self.result.precision
        if self.detail:
            payload["detail"] = self.detail
        return payload


def _appears_as_whole_token(push_id: str, blob: str) -> bool:
    """True when *push_id* appears in *blob* delimited by non-alphanumerics.

    The rule ``determine_references``' docstring has always claimed and the
    code never implemented (issue athenaeum#1585). Anchoring is what keeps an
    8-hex sidecar push id from matching the first eight characters of an
    unrelated git SHA.
    """
    if not push_id:
        return False
    pattern = f"(?<!{_ID_BOUNDARY}){re.escape(push_id)}(?!{_ID_BOUNDARY})"
    return re.search(pattern, blob) is not None


def _strip_frontmatter(text: str) -> str:
    """Drop a leading YAML frontmatter block, so shingles come from prose only."""
    if not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    return text[end + 4 :] if end != -1 else text


def _pushed_page_texts(wiki_root: Path | None, pushed_ids: Sequence[str]) -> dict[str, str]:
    """Best-effort ``push id -> page prose``, for ids resolvable by FILENAME.

    A compiled entity page is ``<uid>-<slug>.md``, so BOTH recorded id shapes —
    the full uid (MCP ``recall`` path) and the 8-hex uid prefix (sidecar path)
    — are filename prefixes. One directory listing resolves every pushed id at
    once: no frontmatter reads, no index build, no corpus scan of page
    CONTENT beyond the handful of pages this session was actually offered.

    Ids that resolve to nothing are simply absent from the result — an honest
    "no content signal available for this one", never a fabricated empty string
    (which would read as "the page says nothing", a different claim).
    """
    wanted = [pid for pid in pushed_ids if pid]
    if wiki_root is None or not wanted:
        return {}
    files = dir_view(wiki_root).files
    try:
        names = sorted(meta.key.name for meta in files.list(recursive=False))
    except (OSError, *_STORAGE_REFUSALS):
        return {}
    texts: dict[str, str] = {}
    for pid in wanted:
        for name in names:
            if not name.endswith(".md") or not name.startswith(pid):
                continue
            try:
                raw = files.read(name)
                if raw is not None:
                    texts[pid] = _strip_frontmatter(raw.decode("utf-8", errors="replace"))
            except (OSError, *_STORAGE_REFUSALS):
                pass
            break
    return texts


def _find_session_transcript(session_id: str, projects_root: Path) -> tuple[Path, str] | None:
    """Locate ``<projects_root>/<scope>/<session_id>.jsonl`` by scanning scopes.

    Push records carry only a session id (mirroring ``CLAUDE_CODE_SESSION_ID``,
    the ambient identifier the rest of athenaeum already keys telemetry on —
    see ``query_topics.py`` and ``docs/reference/configuration.md`` "Ambient telemetry
    variable"), never the Claude Code project-path-hash "scope" directory
    name. There is no existing session-id -> scope registry anywhere in this
    codebase (``transcript_verify.verify_user_stated`` always takes scope as
    a caller-supplied argument), so this scans each scope directory for the
    one file named ``<session_id>.jsonl``. Session ids are UUIDs — a
    collision across two scopes is not a realistic concern. Returns
    ``(scope_dir, scope_name)`` for the first match, or ``None``.
    """
    if not local.probe(projects_root).is_dir:
        return None
    target = f"{session_id}.jsonl"
    try:
        names = local.host_dir("claude_projects", root=projects_root).list(dirs=True)
    except (OSError, local.LocalRefusal):
        return None
    for name in names:
        scope_dir = projects_root / name
        if local.probe(scope_dir / target).is_file:
            return scope_dir, name
    return None


def split_transcript_text_by_provenance(
    transcript_records: Sequence[object],
) -> tuple[str, str, str]:
    """Split one session's parsed transcript records into
    ``(author_blob, assistant_blob, echo_blob)`` by PROVENANCE (issue
    athenaeum#1585).

    - ``author_blob``: every user- or assistant-AUTHORED block (text the
      session itself wrote), never a ``tool_result``/``toolUseResult`` echo.
    - ``assistant_blob``: the assistant-authored subset of ``author_blob``.
    - ``echo_blob``: every ``tool_result``/``toolUseResult`` block — a tool's
      own output quoted back at the model (``recall``'s rendered hit block,
      a file read, a command's stdout), never authored by the session.

    Extracted out of :func:`_determine_references_with_reason` (issue
    athenaeum#2301) so a second caller needing the SAME split —
    :mod:`athenaeum.follow_through`, which must tell a genuine citation
    apart from an echo of the push's own delivery, see that module's
    docstring — does not re-derive it with a second transcript-scanning
    loop. :func:`_determine_references_with_reason` is unchanged in
    behavior: this is a pure extraction, not a new rule.
    """
    author_parts: list[str] = []
    assistant_parts: list[str] = []
    echo_parts: list[str] = []

    def _emit(text: object, *, role: str, echo: bool) -> None:
        if not isinstance(text, str) or not text:
            return
        if echo:
            echo_parts.append(text)
            return
        author_parts.append(text)
        if role == "assistant":
            assistant_parts.append(text)

    for trec in transcript_records:
        if not isinstance(trec, dict):
            continue
        message = trec.get("message")
        role = ""
        if isinstance(message, dict) and isinstance(message.get("role"), str):
            role = str(message["role"])
        elif isinstance(trec.get("type"), str):
            role = str(trec["type"])
        content = message.get("content") if isinstance(message, dict) else trec.get("content")
        if isinstance(content, str):
            _emit(content, role=role, echo=False)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    # A tool_result block is the model's INPUT, not its
                    # output: recall's own rendering, uid included, quoted
                    # back at it.
                    is_echo = block.get("type") == "tool_result"
                    _emit(block.get("text") or block.get("content"), role=role, echo=is_echo)
                    inner = block.get("content")
                    if isinstance(inner, list):
                        for sub in inner:
                            if isinstance(sub, dict):
                                _emit(sub.get("text"), role=role, echo=is_echo)
                elif isinstance(block, str):
                    _emit(block, role=role, echo=False)
        tur = trec.get("toolUseResult")
        if isinstance(tur, str):
            _emit(tur, role=role, echo=True)
        elif isinstance(tur, dict):
            for key in ("stdout", "text", "content"):
                _emit(tur.get(key), role=role, echo=True)

    return "\n".join(author_parts), "\n".join(assistant_parts), "\n".join(echo_parts)


def determine_references(
    session_id: str,
    *,
    cache_dir: Path | None = None,
    projects_root: Path | None = None,
    wiki_root: Path | None = None,
) -> ReferenceResult | None:
    """Determine which of *session_id*'s pushed ids were referenced afterward.

    Thin wrapper over :func:`_determine_references_with_reason` that discards
    the machine-readable reason — the historical signature, unchanged, so the
    ordinary ``session_end`` path and every existing caller behave exactly as
    before. Callers that need to tell "nothing to determine" apart from
    "could not determine" (issue athenaeum#1566 AC2) should use
    :func:`run_reference_determination_status` instead.
    """
    return _determine_references_with_reason(
        session_id,
        cache_dir=cache_dir,
        projects_root=projects_root,
        wiki_root=wiki_root,
    )[0]


def _determine_references_with_reason(
    session_id: str,
    *,
    cache_dir: Path | None = None,
    projects_root: Path | None = None,
    wiki_root: Path | None = None,
) -> tuple[ReferenceResult | None, str | None]:
    """:func:`determine_references`, plus WHY it declined when it returns ``None``.

    The second element is ``None`` on success, else one of the
    ``REFERENCE_REASON_*`` constants. Splitting the reason out is what lets
    :func:`run_reference_determination_status` report a *cheap no-op*
    (nothing was ever pushed for this session) differently from a *failure*
    (the transcript could not be read), which the uniform ``None`` this
    function's public wrapper returns cannot express.

    Reads this session's push records (from the ledger) and its transcript
    (read-only, via the same one-session-one-file primitive
    ``transcript_verify`` uses), then marks a pushed id "referenced" when
    EITHER of two signals fires (issue athenaeum#1585):

    * **Citation.** The id appears as a whole token — not embedded in a longer
      alphanumeric run — in user- or assistant-authored text. Tool results are
      excluded: recall's own output quoted back is an echo, not a citation.
      Whole-token matching is what this docstring claimed before any code
      implemented it, and it is what keeps an 8-hex sidecar push id from
      matching the first eight characters of an unrelated git SHA.
    * **Content.** The assistant's own text reproduces distinctive phrasing
      from the pushed page (a shared 4-word shingle, via
      :mod:`athenaeum.text_overlap`). This is the only signal that can reach
      content-only use: a breadcrumb delivers ``name — description`` and
      carries no id at all, so a session that acts on one without ever calling
      recall leaves no id anywhere for a substring rule to find.

    An id present ONLY in a tool result, with no content signal, is an echo and
    is not counted — unless the page's own text cannot be resolved, in which
    case the two readings are indistinguishable from here and the historical
    verdict stands rather than a confident "not used". Both signals are local,
    free and judge-free: no model call is made on this path.

    User-authored text still counts, which is why this must differ from
    ``verify_user_stated`` — see the module docstring.

    *wiki_root* is what makes the content signal available: pushed page text is
    resolved from it by filename prefix. Without it, only citation can fire.

    Returns ``None`` when there are no push records for this session (nothing
    to determine) or the transcript cannot be located (rolled off / never
    existed — an honest "cannot determine", never a fabricated 0 or 1).

    *wiki_root* (issue athenaeum#1591): forwarded to :func:`read_push_records`.
    """
    from athenaeum.transcript_verify import _iter_session_records, default_projects_root

    session_rows = [
        r
        for r in read_push_records(cache_dir, wiki_root=wiki_root, include_skips=True)
        if r.get("session_id") == session_id
    ]
    records = [r for r in session_rows if not r.get("skip_reason")]
    if not records:
        # Issue athenaeum#2976: a session whose only rows are skips was
        # deliberately not pushed; say so rather than "no push records".
        if session_rows:
            return None, REFERENCE_REASON_PUSH_SKIPPED
        return None, REFERENCE_REASON_NO_PUSH_RECORDS

    pushed_ids: list[str] = []
    for rec in records:
        for item in rec.get("items", []):
            pid = item.get("id")
            if isinstance(pid, str) and pid and pid not in pushed_ids:
                pushed_ids.append(pid)
    if not pushed_ids:
        return None, REFERENCE_REASON_NO_PUSHED_IDS

    root = projects_root if projects_root is not None else default_projects_root()
    located = _find_session_transcript(session_id, root)
    if located is None:
        return None, REFERENCE_REASON_TRANSCRIPT_NOT_FOUND
    scope_dir, _scope_name = located

    transcript_records = _iter_session_records(scope_dir, session_id)
    if not transcript_records:
        return None, REFERENCE_REASON_TRANSCRIPT_EMPTY

    # Issue athenaeum#1585: split the haystack by PROVENANCE. A uid the
    # assistant (or the operator) wrote is a citation; the same uid inside a
    # tool result is an echo of recall's own output, which the old single-blob
    # rule could not tell apart. The assistant's own text is additionally kept
    # on its own, because that — not a tool result echoing the page back — is
    # where evidence of having DRAWN ON the page's content lives. Issue
    # athenaeum#2301 extracted the split itself into
    # :func:`split_transcript_text_by_provenance` so a second caller needing
    # the identical split does not re-derive it.
    author_blob, assistant_blob, echo_blob = split_transcript_text_by_provenance(
        transcript_records
    )
    page_texts = _pushed_page_texts(wiki_root, pushed_ids)

    referenced: list[str] = []
    for pid in pushed_ids:
        cited = _appears_as_whole_token(pid, author_blob)
        page_text = page_texts.get(pid)
        drew_on_content = (
            page_text is not None
            and distinctive_ngram_overlap(page_text, assistant_blob) > CONTENT_SIGNAL_MIN_OVERLAP
        )
        if cited or drew_on_content:
            referenced.append(pid)
            continue
        # Echo-only, and no page text to judge it against: the two readings
        # are genuinely indistinguishable from here, so keep the historical
        # verdict rather than silently converting an unresolvable page into a
        # confident "not used".
        if _appears_as_whole_token(pid, echo_blob) and page_text is None:
            referenced.append(pid)
    return (
        ReferenceResult(
            session_id=session_id,
            ts=now_iso(),
            pushed_ids=pushed_ids,
            referenced_ids=referenced,
        ),
        None,
    )


def record_reference_result(
    result: ReferenceResult,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """Append one reference-determination record. Best-effort: a disk failure is logged and
    returns ``False``; a storage refusal (a *cache_dir* inside a store) propagates."""
    try:
        path = reference_records_path(cache_dir)
        _append_line(path, json.dumps(result.to_dict(), separators=(",", ":")) + "\n")
        return True
    except _STORAGE_REFUSALS:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "push-metrics reference-determination write FAILED (%s): %s",
            type(exc).__name__,
            exc,
        )
        return False


def _already_determined(
    result: ReferenceResult,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """True when this session's latest recorded determination is identical.

    Issue athenaeum#1566 AC3: the SessionEnd hook may now call the cheap
    ``--references-only`` path unconditionally AND still run the full
    ``session-end`` when the corpus changed. Both reach determination, so
    without this guard a corpus-changing session would append the same
    verdict twice and inflate ``reference_records`` / ``referenced_count``
    downstream. Only an *identical* verdict is skipped — a later run that
    sees more pushed ids, or more of them referenced, is genuinely new
    information and is still appended.
    """
    try:
        prior = [
            r
            for r in read_reference_records(cache_dir)
            if r.get("session_id") == result.session_id
        ]
    except Exception:  # noqa: BLE001 — an unreadable ledger must not block the write
        return False
    if not prior:
        return False
    latest = prior[-1]
    return latest.get("pushed_count") == len(result.pushed_ids) and list(
        latest.get("referenced_ids") or []
    ) == sorted(result.referenced_ids)


def run_reference_determination_status(
    session_id: str,
    *,
    cache_dir: Path | None = None,
    projects_root: Path | None = None,
    config: dict[str, Any] | None = None,
    wiki_root: Path | None = None,
) -> ReferenceDeterminationStatus:
    """Determine + durably record one session's reference outcome, REPORTING why.

    The full-fidelity entry point (issue athenaeum#1566).
    :func:`run_reference_determination` is the historical, result-only view of
    the same call and delegates here. Never raises — a reference-determination
    failure must not break ``session_end`` — but unlike the historical
    signature this one always says what happened, and logs a ``WARNING``
    naming the session id and the cause on every failure path, so a silent
    ``pending`` in the viewer is no longer indistinguishable from a
    determination that was never attempted.

    *wiki_root* (issue athenaeum#1591): forwarded to :func:`determine_references`
    for the push-records read half only — the reference-determination WRITE
    below stays under *cache_dir* (``_push_references.jsonl`` is not one of
    the artifacts §5.2's table names for relocation).
    """
    try:
        from athenaeum.config import resolve_push_metrics_enabled

        if not resolve_push_metrics_enabled(config):
            return ReferenceDeterminationStatus(
                session_id=session_id,
                outcome=REFERENCE_NOOP,
                reason=REFERENCE_REASON_DISABLED,
            )
        if not session_id:
            return ReferenceDeterminationStatus(
                session_id=session_id,
                outcome=REFERENCE_NOOP,
                reason=REFERENCE_REASON_NO_SESSION_ID,
            )
        result, reason = _determine_references_with_reason(
            session_id, cache_dir=cache_dir, projects_root=projects_root, wiki_root=wiki_root
        )
        if result is None:
            outcome = (
                REFERENCE_NOOP if reason in _REFERENCE_NOOP_REASONS else REFERENCE_UNDETERMINED
            )
            status = ReferenceDeterminationStatus(
                session_id=session_id, outcome=outcome, reason=reason
            )
            if status.failed:
                log.warning("push-metrics %s", status.message)
            else:
                log.debug("push-metrics %s", status.message)
            return status
        if _already_determined(result, cache_dir=cache_dir):
            return ReferenceDeterminationStatus(
                session_id=session_id,
                outcome=REFERENCE_ALREADY_DETERMINED,
                result=result,
                recorded=False,
            )
        recorded = record_reference_result(result, cache_dir=cache_dir)
        if not recorded:
            status = ReferenceDeterminationStatus(
                session_id=session_id,
                outcome=REFERENCE_ERROR,
                reason="record-write-failed",
                result=result,
                recorded=False,
            )
            log.warning("push-metrics %s", status.message)
            return status
        return ReferenceDeterminationStatus(
            session_id=session_id,
            outcome=REFERENCE_DETERMINED,
            result=result,
            recorded=True,
        )
    except Exception as exc:  # noqa: BLE001 — must never break session_end
        status = ReferenceDeterminationStatus(
            session_id=session_id,
            outcome=REFERENCE_ERROR,
            reason=type(exc).__name__,
            detail=str(exc),
        )
        log.warning("push-metrics reference-determination FAILED — %s", status.message)
        return status


def run_reference_determination(
    session_id: str,
    *,
    cache_dir: Path | None = None,
    projects_root: Path | None = None,
    config: dict[str, Any] | None = None,
    wiki_root: Path | None = None,
) -> ReferenceResult | None:
    """Determine + durably record one session's reference outcome. Best-effort.

    The entry point :func:`athenaeum.librarian.session_end` calls. Returns
    ``None`` (no-op, nothing written) when instrumentation is disabled, there
    is no session id, or :func:`determine_references` itself returns ``None``.
    Never raises — a reference-determination failure must not break
    ``session_end``.

    Result-only view of :func:`run_reference_determination_status`; callers
    that need to tell a no-op apart from a failure should call that instead.
    """
    return run_reference_determination_status(
        session_id,
        cache_dir=cache_dir,
        projects_root=projects_root,
        config=config,
        wiki_root=wiki_root,
    ).result


# ---------------------------------------------------------------------------
# Baseline (precision + coverage over a window)
# ---------------------------------------------------------------------------


@dataclass
class BaselineWindow:
    """Precision + coverage figures computed over a stated window.

    ``precision`` is ``None`` when the window has zero reference-determination
    records — the honest state before ANY session has run with instrumentation
    on, never a fabricated ``0.0`` or ``1.0``.

    ``excluded_sessions``/``excluded_push_record_count``/
    ``excluded_reference_record_count`` (issue athenaeum#791) report the
    operator-supplied ``exclude_sessions`` denylist's effect: which of the
    requested session ids actually had records inside this window, and how
    many push/reference records those sessions contributed. Always present
    (empty/zero when no exclusion was requested) so a contaminated window
    that WAS cleaned is visible in the output, not indistinguishable from a
    window that was never contaminated.

    ``skipped_turn_count``/``skipped_by_reason``/``skip_only_session_count``
    (issue athenaeum#2976) report skip rows (turns deliberately not pushed,
    ``skip_reason`` set) as their own figure. They are never folded into
    ``push_record_count`` or ``session_count``: a skipped turn is not a push,
    and a session whose only rows are skips is counted in
    ``skip_only_session_count`` rather than vanishing as "no push". An
    excluded session's skips are dropped too, counted in
    ``excluded_skip_record_count``, and the session is listed in
    ``excluded_sessions`` even when it has no push rows.
    """

    start: str
    end: str
    session_count: int
    push_record_count: int
    reference_record_count: int
    precision: float | None
    athenaeum_version: str
    git_sha: str
    excluded_sessions: tuple[str, ...] = ()
    excluded_push_record_count: int = 0
    excluded_reference_record_count: int = 0
    skipped_turn_count: int = 0
    skipped_by_reason: dict[str, int] = field(default_factory=dict)
    skip_only_session_count: int = 0
    excluded_skip_record_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": {"start": self.start, "end": self.end},
            "sessions": self.session_count,
            "push_records": self.push_record_count,
            "reference_records": self.reference_record_count,
            "precision": self.precision,
            "athenaeum_version": self.athenaeum_version,
            "git_sha": self.git_sha,
            "excluded_sessions": list(self.excluded_sessions),
            "excluded_push_records": self.excluded_push_record_count,
            "excluded_reference_records": self.excluded_reference_record_count,
            "skipped_turns": self.skipped_turn_count,
            "skipped_by_reason": dict(sorted(self.skipped_by_reason.items())),
            "skip_only_sessions": self.skip_only_session_count,
            "excluded_skipped_turns": self.excluded_skip_record_count,
        }


def _installed_version_info() -> tuple[str | None, float | None]:
    """Fresh read of the INSTALLED athenaeum distribution's version and the
    dist-info directory's mtime — independent of whatever this already-
    running process imported (issue athenaeum#1593).

    :func:`_get_version` above returns ``athenaeum.__version__``, which is
    resolved via ``importlib.metadata`` on first access and then CACHED into
    the module's own globals (see ``athenaeum/__init__.py``'s lazy
    ``__getattr__``) — exactly this process's frozen belief about itself for
    the rest of its life. That is the right thing for ``_get_version`` to
    report, but it means nothing about re-reading that attribute can ever
    notice a LATER reinstall of the on-disk distribution underneath a
    long-lived ``athenaeum serve`` process.

    This function instead calls ``importlib.metadata.distribution`` directly,
    every time it is called, which re-resolves against ``sys.path`` rather
    than returning a cached value — so it reflects whatever is installed
    RIGHT NOW even when that differs from what this process imported at
    startup. Returns ``(None, None)`` if the distribution cannot be found at
    all (a source checkout with no dist-info) — a caller must treat that as
    "unknown", never as evidence of a mismatch either way. Never raises.
    """
    import importlib.metadata

    try:
        dist = importlib.metadata.distribution("athenaeum")
    except importlib.metadata.PackageNotFoundError:
        return None, None
    return dist.version, local.package_mtime("athenaeum")


def _resolve_exclude_sessions(
    requested: Iterable[str], known_session_ids: Iterable[str]
) -> set[str]:
    """Resolve operator-supplied ``--exclude-session`` values to full session ids.

    Issue athenaeum#987: a bare exact-match denylist let a session-id PREFIX
    (`d5774338-7d8b` instead of the full `d5774338-7d8b-4152-a252-248d156f95ef`)
    match nothing and still exit 0 — a contaminated baseline published as if
    filtered. Each *requested* value must resolve to exactly one entry in
    *known_session_ids*:

    - an exact match, resolved as-is; else
    - an unambiguous prefix (exactly one known id starts with it), resolved
      to that id; else
    - a hard error — ``ValueError`` — when the value matches zero known ids
      (the athenaeum#987 silent-no-op case) or more than one (ambiguous:
      resolving it would silently pick a session the operator didn't name).

    Silent zero-match success is impossible: every requested value either
    resolves to exactly one real session or raises.
    """
    known = sorted({s for s in known_session_ids if s})
    resolved: set[str] = set()
    for value in requested:
        if not value:
            continue
        if value in known:
            resolved.add(value)
            continue
        matches = [sid for sid in known if sid.startswith(value)]
        if len(matches) == 1:
            resolved.add(matches[0])
        elif len(matches) == 0:
            raise ValueError(
                f"--exclude-session {value!r} matches no known session id "
                "(pass the full id or an unambiguous prefix)"
            )
        else:
            preview = ", ".join(matches[:5])
            if len(matches) > 5:
                preview += f", +{len(matches) - 5} more"
            raise ValueError(
                f"--exclude-session {value!r} is ambiguous: matches "
                f"{len(matches)} known session ids ({preview})"
            )
    return resolved


def compute_baseline(
    *,
    since: datetime | None = None,
    cache_dir: Path | None = None,
    repo_root: Path | None = None,
    exclude_sessions: Iterable[str] | None = None,
    wiki_root: Path | None = None,
) -> BaselineWindow:
    """Compute the push-precision baseline over ``[since, now]``.

    ``since=None`` means "the whole ledger" — the honest window when
    instrumentation has been on since it first shipped and no operator narrower
    window was requested. Never estimates a pre-instrumentation figure: a
    push record cannot exist before this instrument shipped, so a window that
    predates the ledger's first record simply contains zero records — reported
    truthfully, not backfilled.

    ``exclude_sessions`` (issue athenaeum#791): an explicit, operator-supplied
    denylist of KNOWN-synthetic session ids — e.g. a session id an operator
    has confirmed ran the test suite and leaked fixture pushes into the live
    ledger (the athenaeum#791 evidence: 75 of 120 push records at filing, all
    from one such session). Deliberately a denylist, not a heuristic: nothing
    here infers "synthetic" from record CONTENT (a push id being a bare
    filename rather than a uid is also the normal shape for a legitimate
    raw-intake page — see :func:`opaque_push_id` — so guessing from that shape
    would risk excluding real data). Excluded sessions' push and
    reference-determination records are dropped from ``session_count``,
    ``push_record_count``, ``reference_record_count``, and ``precision`` —
    but never silently: the excluded session ids and record counts are always
    on the returned :class:`BaselineWindow`, so a cleaned window still shows
    that it needed cleaning.

    Each requested value is resolved via :func:`_resolve_exclude_sessions`
    against every session id in the FULL ledger (push and reference records,
    not just the ``[since, now]`` window — a session that's real but simply
    has no records in this window is a legitimate no-op, not a typo). It may
    be the full session id or an unambiguous prefix of exactly one known id
    (issue athenaeum#987); a value matching zero or more-than-one known
    session ids raises ``ValueError`` rather than silently excluding nothing.

    *wiki_root* (issue athenaeum#1591): forwarded to :func:`read_push_records`
    for the push-records half of this window. The reference-determination
    ledger (``_push_references.jsonl``) is a separate artifact §5.2's table
    does not name, so it keeps resolving under *cache_dir* unchanged.
    """
    now = datetime.now(tz=timezone.utc)
    all_rows = read_push_records(cache_dir, wiki_root=wiki_root, include_skips=True)
    pushes = [r for r in all_rows if not r.get("skip_reason")]
    skips = [r for r in all_rows if r.get("skip_reason")]
    refs = _read_jsonl(reference_records_path(cache_dir))
    known_session_ids = {
        sid for r in (all_rows + refs) if isinstance(sid := r.get("session_id"), str) and sid
    }
    exclude_set = _resolve_exclude_sessions(exclude_sessions or (), known_session_ids)

    def _in_window(ts_raw: Any) -> bool:
        ts = _parse_ts(ts_raw)
        if ts is None:
            return False
        if since is not None and ts < since:
            return False
        return True

    pushes_in = [r for r in pushes if _in_window(r.get("ts"))]
    refs_in = [r for r in refs if _in_window(r.get("ts"))]

    excluded_pushes = [r for r in pushes_in if r.get("session_id") in exclude_set]
    excluded_refs = [r for r in refs_in if r.get("session_id") in exclude_set]
    # Issue athenaeum#2976: skip rows are windowed and excluded the same way,
    # so an excluded skip-only session is still reported as excluded.
    skips_window = [r for r in skips if _in_window(r.get("ts"))]
    excluded_skips = [r for r in skips_window if r.get("session_id") in exclude_set]
    skips_in = [r for r in skips_window if r.get("session_id") not in exclude_set]
    if exclude_set:
        pushes_in = [r for r in pushes_in if r.get("session_id") not in exclude_set]
        refs_in = [r for r in refs_in if r.get("session_id") not in exclude_set]

    found_excluded_sessions = sorted(
        {
            sid
            for r in (excluded_pushes + excluded_refs + excluded_skips)
            if isinstance(sid := r.get("session_id"), str) and sid
        }
    )

    sessions = {r.get("session_id") for r in pushes_in if r.get("session_id")}

    # Issue athenaeum#2976: skip rows in the same window, under the same
    # session denylist, reported as their own figure.
    skipped_by_reason: dict[str, int] = {}
    for r in skips_in:
        reason = str(r.get("skip_reason"))
        skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
    skip_only_sessions = {
        sid for r in skips_in if (sid := r.get("session_id")) and sid not in sessions
    }

    precision: float | None = None
    if refs_in:
        total_pushed = sum(int(r.get("pushed_count", 0) or 0) for r in refs_in)
        total_referenced = sum(int(r.get("referenced_count", 0) or 0) for r in refs_in)
        precision = (total_referenced / total_pushed) if total_pushed else None

    if since is not None:
        start_str = now_iso(since)
    else:
        start_str = "(instrument-enabled)"
    return BaselineWindow(
        start=start_str,
        end=now_iso(now),
        session_count=len(sessions),
        push_record_count=len(pushes_in),
        reference_record_count=len(refs_in),
        precision=precision,
        athenaeum_version=_get_version(),
        git_sha=_get_git_sha(repo_root),
        excluded_sessions=tuple(found_excluded_sessions),
        excluded_push_record_count=len(excluded_pushes),
        excluded_reference_record_count=len(excluded_refs),
        skipped_turn_count=len(skips_in),
        skipped_by_reason=skipped_by_reason,
        skip_only_session_count=len(skip_only_sessions),
        excluded_skip_record_count=len(excluded_skips),
    )


_SNAPSHOT_HEADER = """# Memory model measurements

Durable home for v6 (dimensional memory model) measurement artifacts.
Each `##` section is produced by one epic child issue and states, inline,
the reproducible command that generated it. This file is committed, and
the commands that write here never edit any other document.
"""

_SNAPSHOT_SECTION_HEADING = "## Push-precision and coverage baseline"


def render_snapshot_section(baseline: BaselineWindow, *, coverage_note: str) -> str:
    """Render one dated ``## Push-precision and coverage baseline`` entry.

    Machine-readable: every field the issue's acceptance criteria name
    (window start/end, #sessions, #push records, precision point estimate,
    coverage miss rate, athenaeum version + git SHA) appears as a `key:
    value` line so a later agent can parse this without an LLM.

    ``excluded_sessions``/``excluded_push_records``/``excluded_reference_records``
    (issue athenaeum#791) always appear — ``none``/``0`` when no
    ``--exclude-session`` was passed — so a snapshot that DID need to drop a
    known-synthetic session is visibly different from one that never had to,
    rather than the exclusion being invisible in the committed history.
    """
    precision_str = (
        f"{baseline.precision:.4f}"
        if baseline.precision is not None
        else "n/a — accrues as sessions run"
    )
    excluded_sessions_str = (
        ",".join(baseline.excluded_sessions) if baseline.excluded_sessions else "none"
    )
    lines = [
        _SNAPSHOT_SECTION_HEADING,
        "",
        f"### Snapshot {baseline.end}",
        "",
        "Reproduce with: `athenaeum push-metrics baseline`",
        "",
        f"- window_start: {baseline.start}",
        f"- window_end: {baseline.end}",
        f"- sessions: {baseline.session_count}",
        f"- push_records: {baseline.push_record_count}",
        f"- reference_records: {baseline.reference_record_count}",
        f"- precision: {precision_str}",
        f"- coverage_miss_rate: {coverage_note}",
        f"- excluded_sessions: {excluded_sessions_str}",
        f"- excluded_push_records: {baseline.excluded_push_record_count}",
        f"- excluded_reference_records: {baseline.excluded_reference_record_count}",
        f"- athenaeum_version: {baseline.athenaeum_version}",
        f"- git_sha: {baseline.git_sha}",
        "",
    ]
    return "\n".join(lines)


_COVERAGE_PENDING_NOTE = (
    "not measurable — push records retain only a query hash by design "
    "(athenaeum#711), so relevance is not recoverable and no miss rate can "
    "be computed; `athenaeum push-metrics coverage-audit` reports the "
    "structural facts that ARE derivable (candidate-pool size, tier/scope "
    "concentration, window-mate filter removal) plus policy-set bounds, "
    "never a measured rate (athenaeum#1036)"
)


def write_snapshot(
    baseline: BaselineWindow,
    *,
    docs_path: Path,
    coverage_note: str = _COVERAGE_PENDING_NOTE,
) -> Path:
    """Idempotently write/append the dated snapshot to *docs_path*.

    - File absent: write the header + one ``## Push-precision and coverage
      baseline`` section containing this one dated snapshot.
    - File present, no existing baseline section: append the section at EOF.
    - File present, baseline section exists: append a new dated ``###
      Snapshot <timestamp>`` sub-entry inside the existing section (never
      replaces an earlier snapshot, never corrupts the file — each run adds
      one dated entry, re-running is always safe).

    The whole-file replace is atomic, so a crash mid-write can never leave a torn
    file, and it is a compare-and-swap (:func:`athenaeum.measurement_docs.rewrite_text`):
    a writer that lands between the read and the write makes this re-read and re-apply
    its entry, so neither entry is lost; after five lost races
    :class:`~athenaeum.storage.ConflictError` is raised.

    Raises:
        ValueError: when *baseline* has zero reference-determination records
            (``reference_record_count == 0``) — precision is not computable,
            so the only thing there is to write is a placeholder. Issue
            athenaeum#795: a prior version wrote that placeholder
            unconditionally, and a run against a dead instrument (zero
            reference records) silently appended a meaningless dated entry
            into a tracked docs file. Writing nothing is the correct outcome
            here; nothing is written before this is raised. Callers that
            only want to INSPECT a baseline (valid or not) without writing —
            the exact read-only check the athenaeum#711 incident needed —
            should not call this function at all; see the CLI's
            ``--dry-run``.
    """
    if baseline.reference_record_count == 0:
        raise ValueError(
            "refusing to write snapshot: reference_records=0 in this window, "
            "so precision is not computable — nothing meaningful to record "
            "(athenaeum#795)"
        )

    new_entry = render_snapshot_section(baseline, coverage_note=coverage_note)

    def plan(existing: str | None) -> str:
        if existing is None:
            return _SNAPSHOT_HEADER + "\n" + new_entry
        if _SNAPSHOT_SECTION_HEADING not in existing:
            sep = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
            return existing + sep + new_entry
        # Section exists: append just the dated sub-entry (skip the repeated
        # section heading) right after the existing section's heading line so
        # snapshots accumulate newest-appended, oldest-first is unnecessary —
        # order of appearance simply mirrors run order.
        sub_entry_lines = new_entry.splitlines()[1:]  # drop the "## ..." heading
        sub_entry = "\n".join(sub_entry_lines).lstrip("\n")
        heading_idx = existing.index(_SNAPSHOT_SECTION_HEADING)
        insert_at = heading_idx + len(_SNAPSHOT_SECTION_HEADING)
        return existing[:insert_at] + "\n\n" + sub_entry + existing[insert_at:]

    rewrite_text(docs_path, plan)
    return docs_path


# ---------------------------------------------------------------------------
# Coverage audit worksheet
# ---------------------------------------------------------------------------


def sample_sessions(
    cache_dir: Path | None,
    n: int,
    *,
    seed: int | None = None,
    exclude_sessions: Iterable[str] | None = None,
    wiki_root: Path | None = None,
) -> list[str]:
    """Return up to *n* distinct session ids from the push-records ledger.

    Deterministic when *seed* is given (test seam); otherwise a fresh random
    sample each call. Sessions are sampled, not the raw record list, so a
    chatty session's many pushes don't crowd out the sample.

    ``exclude_sessions`` (issue athenaeum#986, same denylist semantics as
    :func:`compute_baseline`'s ``exclude_sessions`` — athenaeum#791): known-
    synthetic session ids are removed from the sampling pool entirely, so an
    excluded session can never be drawn into the sample.

    *wiki_root* (issue athenaeum#1591): forwarded to :func:`read_push_records`.
    """
    exclude_set = {s for s in (exclude_sessions or ()) if s}
    records = read_push_records(cache_dir, wiki_root=wiki_root)
    sessions = sorted(
        {
            sid
            for r in records
            if isinstance(sid := r.get("session_id"), str) and sid and sid not in exclude_set
        }
    )
    if len(sessions) <= n:
        return sessions
    rng = random.Random(seed)
    return sorted(rng.sample(sessions, n))


#: Opens every worksheet (issue athenaeum#1036 AC3): states, in plain
#: language, what this artifact cannot establish and why — so a reader of
#: the worksheet file carries the caveat without needing to know this issue
#: exists.
LIMITATION_STATEMENT = (
    "This worksheet cannot establish a measured coverage-floor miss rate. "
    "Push records store a query HASH, never the raw query text — a "
    "deliberate design decision (athenaeum#711) that keeps free-text "
    "content out of the ledger. Without the query, there is no way to "
    "re-run a session's search against the live index or ask a human "
    "reviewer whether a specific unpushed candidate was actually relevant "
    "to what that session was looking for — so no per-candidate relevance "
    "marking is possible, and no true miss rate can be recovered from these "
    "records. What follows are the structural facts that ARE derivable from "
    "hash-only records — candidate-pool size, tier/scope concentration, and "
    "how much of a session's window-mate pool a tier/scope filter removes — "
    "plus the policy-set bounds those facts imply. Every bound below is "
    "labelled policy-set, never measured (athenaeum#1036)."
)


def _tier_scope_concentration(items: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Structural fact: how concentrated the pushed set is in one tier/scope
    pairing (issue athenaeum#1036 AC2).

    ``degenerate`` is ``True`` when the sample contains at most one distinct
    tier/scope pairing — the case where a window-mate filter keyed on
    tier/scope pairing cannot discriminate at all (every window-mate item
    trivially shares the one pairing present), so any filter-removal figure
    computed over it would look like ordinary filter behaviour while
    actually measuring nothing. Callers must report this flag rather than
    silently averaging over it (athenaeum#1036 AC5).
    """
    counts: Counter[tuple[str, str]] = Counter()
    for item in items:
        counts[(str(item.get("tier", "")), str(item.get("scope", "")))] += 1
    total = sum(counts.values())
    if total == 0:
        return {
            "total_pushed_items": 0,
            "top_pairing": None,
            "top_pairing_item_count": 0,
            "share_of_pushed_items": None,
            "distinct_pairing_count": 0,
            "degenerate": False,
            "degenerate_note": None,
        }
    (top_tier, top_scope), top_count = counts.most_common(1)[0]
    distinct = len(counts)
    degenerate = distinct <= 1
    return {
        "total_pushed_items": total,
        "top_pairing": {"tier": top_tier, "scope": top_scope},
        "top_pairing_item_count": top_count,
        "share_of_pushed_items": top_count / total,
        "distinct_pairing_count": distinct,
        "degenerate": degenerate,
        "degenerate_note": (
            "every pushed item in this sample shares a single tier/scope "
            "pairing — the window-mate filter cannot discriminate on "
            "tier/scope here, so any filter-removal figure reported "
            "alongside this is an artifact of the degenerate distribution, "
            "not evidence of filter behaviour"
            if degenerate
            else None
        ),
    }


def _policy_set_bounds(pushed_count: int, candidate_pool_size: int) -> dict[str, Any]:
    """Policy-set endpoints of the miss-rate interval this design implies —
    explicitly labelled as policy-set, never measured, both endpoints named
    (issue athenaeum#1036 AC2).
    """
    denom = pushed_count + candidate_pool_size
    upper = (candidate_pool_size / denom) if denom else None
    return {
        "lower_bound": 0.0,
        "lower_bound_label": "none of the candidate-pool ids were relevant-missed",
        "upper_bound": upper,
        "upper_bound_label": (
            "every candidate-pool id was relevant-missed"
            if upper is not None
            else "undefined — pushed_count and candidate_pool_size are both 0"
        ),
        "note": "policy-set, not measured — see the worksheet's top-level 'limitation' field",
    }


def build_coverage_worksheet(
    *,
    n: int,
    wiki_root: Path,
    cache_dir: Path | None = None,
    seed: int | None = None,
    search_backend: str = "fts5",
    exclude_sessions: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build the coverage-audit worksheet payload for *n* sampled sessions.

    Issue athenaeum#1036 (operator ruling, option (c)): this worksheet
    reports STRUCTURAL facts derivable from hash-only push records — it does
    NOT emit a per-candidate relevance-marking column or a
    ``coverage_miss_rate`` figure. Push records retain only a query HASH,
    never the raw query text (deliberate athenaeum#711 design), so nothing
    recoverable exists to judge whether a candidate page was relevant to the
    session that didn't push it. See :data:`LIMITATION_STATEMENT` (also the
    worksheet's own ``limitation`` field) for the full statement.

    Per sampled session, the candidate pool is the set of pages pushed to
    ANY OTHER session **in the sample window** (issue athenaeum#986 — the
    other ``n - 1`` sampled sessions only, never the whole ledger corpus)
    that **share at least one tier/scope pairing** with this session's own
    pushed set — the honest structural signal available without storing raw
    query text. A page pushed only to a session outside the sample, or
    pushed with a tier/scope pairing this session never received, is never a
    candidate.

    The payload's ``structural_summary`` reports, over the whole sample:
    tier/scope concentration of the pushed set (:func:`_tier_scope_concentration`,
    flagging a degenerate single-pairing distribution rather than silently
    averaging over it), how much of each session's window-mate pool the
    tier/scope filter removes (aggregate + per-session range), and the
    policy-set miss-rate bounds those two facts imply
    (:func:`_policy_set_bounds`). Each session entry additionally carries its
    own ``candidate_pool_size`` and ``filter_removed_fraction``.

    ``exclude_sessions`` (issue athenaeum#986, same semantics as
    :func:`compute_baseline`'s ``exclude_sessions`` — athenaeum#791): known-
    synthetic session ids are dropped from the sampling pool AND from every
    other sampled session's candidate source, so a fixture/test session can
    never contaminate the worksheet. Excluded session ids actually present
    in the ledger, and how many push records they contributed, are always
    reported on the returned payload (``excluded_sessions`` /
    ``excluded_push_records``) — empty/zero when no exclusion was requested.

    Each requested ``exclude_sessions`` value is resolved via
    :func:`_resolve_exclude_sessions` against every session id in the full
    push-records ledger: the full session id, or an unambiguous prefix of
    exactly one known id (issue athenaeum#987). A value matching zero or
    more-than-one known session ids raises ``ValueError`` rather than
    silently excluding nothing.
    """
    records = read_push_records(cache_dir, wiki_root=wiki_root)
    known_session_ids = {
        sid for r in records if isinstance(sid := r.get("session_id"), str) and sid
    }
    exclude_set = _resolve_exclude_sessions(exclude_sessions or (), known_session_ids)
    excluded_records = (
        [r for r in records if r.get("session_id") in exclude_set] if exclude_set else []
    )
    if exclude_set:
        records = [r for r in records if r.get("session_id") not in exclude_set]

    session_ids = sample_sessions(
        cache_dir, n, seed=seed, exclude_sessions=exclude_set, wiki_root=wiki_root
    )

    by_session: dict[str, list[dict[str, Any]]] = {sid: [] for sid in session_ids}
    for rec in records:
        sid = rec.get("session_id")
        if sid in by_session:
            by_session[sid].append(rec)

    # Per-session pushed ids, tier/scope pairs, and raw pushed items
    # (undeduplicated — concentration is a fact about pushed ITEMS),
    # restricted to the sample window (the sampled sessions only — never
    # the whole ledger).
    session_pushed_ids: dict[str, set[str]] = {}
    session_pairs: dict[str, set[tuple[str, str]]] = {}
    session_items: dict[str, list[dict[str, Any]]] = {}
    for sid in session_ids:
        pushed: set[str] = set()
        pairs: set[tuple[str, str]] = set()
        items: list[dict[str, Any]] = []
        for rec in by_session[sid]:
            for item in rec.get("items", []):
                pid = item.get("id")
                if isinstance(pid, str):
                    pushed.add(pid)
                    pairs.add((str(item.get("tier", "")), str(item.get("scope", ""))))
                    items.append(item)
        session_pushed_ids[sid] = pushed
        session_pairs[sid] = pairs
        session_items[sid] = items

    all_sampled_items = [item for sid in session_ids for item in session_items[sid]]
    concentration = _tier_scope_concentration(all_sampled_items)

    sessions_out: list[dict[str, Any]] = []
    total_before_filter = 0
    total_after_filter = 0
    per_session_removed_fractions: list[float] = []
    for sid in session_ids:
        own_pushed = session_pushed_ids[sid]
        own_pairs = session_pairs[sid]
        before_filter: set[str] = set()
        after_filter: set[str] = set()
        for other_sid in session_ids:
            if other_sid == sid:
                continue
            for item in session_items[other_sid]:
                pid = item.get("id")
                if not isinstance(pid, str) or pid in own_pushed:
                    continue
                before_filter.add(pid)
                pair = (str(item.get("tier", "")), str(item.get("scope", "")))
                if pair in own_pairs:
                    after_filter.add(pid)
        pushed_ids = sorted(own_pushed)
        candidate_ids = sorted(after_filter)
        removed_fraction = 1 - (len(after_filter) / len(before_filter)) if before_filter else None
        if removed_fraction is not None:
            per_session_removed_fractions.append(removed_fraction)
        total_before_filter += len(before_filter)
        total_after_filter += len(after_filter)
        sessions_out.append(
            {
                "session_id": sid,
                "pushed": pushed_ids,
                "pushed_count": len(pushed_ids),
                "candidates_not_pushed": candidate_ids,
                "candidate_pool_size": len(candidate_ids),
                "window_mate_pool_before_filter": len(before_filter),
                "filter_removed_fraction": removed_fraction,
            }
        )

    aggregate_removed_fraction = (
        1 - (total_after_filter / total_before_filter) if total_before_filter else None
    )
    pushed_total = sum(s["pushed_count"] for s in sessions_out)
    candidate_total = sum(s["candidate_pool_size"] for s in sessions_out)

    found_excluded_sessions = sorted(
        {sid for r in excluded_records if isinstance(sid := r.get("session_id"), str) and sid}
    )

    return {
        "v": SCHEMA_VERSION,
        "generated": now_iso(),
        "wiki_root": str(wiki_root),
        "search_backend": search_backend,
        "sampled_session_count": len(session_ids),
        "limitation": LIMITATION_STATEMENT,
        "structural_summary": {
            "tier_scope_concentration": concentration,
            "window_mate_filter": {
                "before_filter_id_count": total_before_filter,
                "after_filter_id_count": total_after_filter,
                "removed_fraction": aggregate_removed_fraction,
                "removed_fraction_range": {
                    "min": min(per_session_removed_fractions)
                    if per_session_removed_fractions
                    else None,
                    "max": max(per_session_removed_fractions)
                    if per_session_removed_fractions
                    else None,
                },
            },
            "policy_set_miss_rate_bounds": _policy_set_bounds(pushed_total, candidate_total),
        },
        "sessions": sessions_out,
        "excluded_sessions": found_excluded_sessions,
        "excluded_push_records": len(excluded_records),
    }


def write_coverage_worksheet(worksheet: dict[str, Any], *, output_path: Path) -> Path:
    """Write the worksheet as a durable JSON file (never console-only)."""
    # ``private=True``: a new file is ``0600`` and an existing one keeps its mode, as the
    # atomic temp-file writer this replaces did.
    local.export(output_path).write(
        json.dumps(worksheet, indent=2, sort_keys=False) + "\n", private=True
    )
    return output_path
