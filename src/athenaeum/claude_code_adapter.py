# SPDX-License-Identifier: Apache-2.0
"""Claude Code ``UserPromptSubmit`` hook adapter (issue athenaeum#1621).

A Tier-1 (per-turn push) adapter per
``docs/extending/sidecar-adapter-contract.md`` §3: reads the hook's stdin
JSON (``{"prompt": ..., "session_id": ...}``), calls
:func:`athenaeum.context.build_context_for_turn` — the SAME per-turn
sequence ``athenaeum context --stdin-json`` runs, session-dedup bookkeeping
and push telemetry included, so this adapter can never independently drift
from that CLI's output or side effects — and prints one line of Claude
Code hook-output JSON wrapping the envelope's rendered text.

**SessionStart mode (issue athenaeum#2532).** Selected by ``--session-start``
on argv or ``hook_event_name == "SessionStart"`` in the payload. It emits the
decision-queue digest's ``headline`` as ``additionalContext`` (one line, no
page bodies) when ``actionable_now`` is non-empty and prints nothing
otherwise; it does no recall and writes no witness line. Same fail-safe axis
as the prompt path: any failure exits 0 with no output.

**Shell-hook parity (issue athenaeum#1661, plus one point closed directly by
the athenaeum#1361 lane).** The athenaeum#1361 cutover was refused
because this adapter drifted from the live shell hook
(``examples/claude-code/user-prompt-recall.sh``) on six points, closed
here:

1. **``config.env`` loading.** :func:`_load_config_env` loads
   ``<cache_dir>/config.env`` into the process env, mirroring the shell
   hook's ``source config.env`` under ``set -a``
   (``user-prompt-recall.sh:127-145``) — most importantly ``ANTHROPIC_API_KEY``,
   without which LLM topic extraction silently degrades to the regex
   fallback (the query-10 regression the athenaeum#1361 lane observed). Per the
   issue's explicit Plan item 1, **existing process env always wins over
   the file** — a key already set is never overwritten, the opposite of
   plain ``source``'s last-write-wins, and duplicated (not shared) from
   :func:`athenaeum._cmd_audit._load_cache_config_env`'s identical
   ``athenaeum#1667`` counterpart, since this module deliberately never
   imports a ``_cmd_*.py`` sibling (see "Entry-point form" below).
2. **``AUTO_RECALL`` kill switch.** :func:`_auto_recall_enabled` mirrors
   ``AUTO_RECALL="${AUTO_RECALL:-true}"`` plus
   ``[ "$AUTO_RECALL" = "true" ] || exit 0``
   (``user-prompt-recall.sh:146,698``): unset defaults to enabled, any
   value other than the exact string ``"true"`` disables — no output, exit
   0. A disabled turn still writes one ``declared`` skip row to the push
   ledger (issue athenaeum#2976; :func:`_record_declared_skip`) carrying
   only the reason, session id and timestamp.
3. **``SEARCH_BACKEND`` pass-through.** Read from the (now config.env-aware)
   process env and forwarded to :func:`~athenaeum.context.build_context_for_turn`
   as its ``search_backend`` argument, mirroring the shell default/override
   at ``user-prompt-recall.sh:147``. The adapter previously always used the
   function's ``"fts5"`` default, ignoring the knob entirely. Since issue
   athenaeum#2458 the fallback for an ABSENT ``SEARCH_BACKEND`` comes from
   :func:`athenaeum.recall_settings.resolve_search_backend` rather than a second
   copy of the default backend name.
4. **Minimum prompt length.** A prompt shorter than 8 characters produces no
   output, mirroring ``user-prompt-recall.sh:711``
   (``[ -z "$PROMPT" ] || [ ${#PROMPT} -lt 8 ]``) -- unless a previous turn
   was read from the transcript (issue athenaeum#3105, below), in which case
   the short prompt is searched with that turn as context.
5. **Preamble.** The rendered ``additionalContext`` is now
   ``f"{envelope['render']['preamble']}\\n{envelope['render']['text']}"``,
   matching the shell hook's final ``printf`` at
   ``user-prompt-recall.sh:1213`` byte-for-byte (the preamble text itself is
   single-sourced from :data:`athenaeum.context.PREAMBLE`, so the two
   callers of that constant can never drift independently).
6. **Recall-cap ceiling.** :func:`_resolve_recall_cap_ceiling` mirrors the
   shell hook's
   ``CEILING="${ATHENAEUM_RECALL_CAP_CEILING:-${RECALL_CAP_CEILING:-7}}"``
   plus its non-numeric/non-positive-value guard -- since issue
   athenaeum#2458 by DELEGATING all of that to
   :func:`athenaeum.recall_settings.resolve_recall_cap_ceiling` rather than
   re-implementing it (see that function's docstring here) -- and the result is now
   forwarded to :func:`~athenaeum.context.build_context_for_turn` as its
   ``n`` argument. Found by the athenaeum#1361 lane's own re-replay, not by
   athenaeum#1661: the adapter previously never passed ``n`` at all, so it
   silently rode the core's own ``n=3`` CLI-convenience default — a much
   larger drift than the LLM-topic regression athenaeum#1661 closed, since
   it lost bullets 4 through the ceiling (7 by default) on **every** turn,
   not just LLM-scored ones.

7. **Relevance-cap overflow notice (issue athenaeum#1905).** The shell
   hook's awk ``END`` block appends one line — "memory has N more matching
   results (...) that were withheld by the relevance cap — call ``recall``
   to see them." — whenever candidates fell past the ceiling or the
   push-token budget (``user-prompt-recall.sh``'s ``$OVERFLOW_TMPL``
   render). This adapter emitted no such line, and athenaeum#1894 measured
   the cost: ``push_breadcrumb_pull`` 80.0% -> 70.5% against the
   2026-09-19 shell-hook reading. **The fix is deliberately NOT in this
   module** — counting what a cap withheld is ranking-and-budget
   arithmetic, which AC2 below forbids here. It lives in
   :func:`~athenaeum.context.build_context`, which widens each backend's
   fetch past the ceiling, tallies the withheld candidates by entity type,
   and renders the line (through :mod:`athenaeum.recall_overflow`, shared
   with the MCP ``recall`` surface) into the same
   ``envelope["render"]["text"]`` this module already wraps. So this
   adapter needed no code change at all for point 7 — which is the point:
   a Tier-1 adapter that reads a value the core rendered cannot drift from
   the core, and it is precisely the awk *re*-implementation that drifted.

**No SQL, no ranking, no budget arithmetic lives here** (issue athenaeum#1621
AC2; enforced by ``tests/test_claude_code_adapter.py``'s source-level scan).
Every ranking/dedup/budget decision already happened inside
:func:`~athenaeum.context.build_context` before this module ever sees a
candidate — this module reads ``envelope["render"]["text"]``, a value the
core already rendered, and does nothing to it beyond wrapping.

**Witness ledger wiring (issue athenaeum#2149).** :func:`main` reads stdin
exactly ONCE, before anything else, and passes the raw text to
:func:`athenaeum_witness.record_turn` inside its own
``try``/``except`` — BEFORE both the ``AUTO_RECALL`` gate and the
``len(prompt) < 8`` early return, so a witness line is appended even on a
turn the recall path itself would skip. Gated on
``ATHENAEUM_WITNESS_LEDGER_ENABLED`` (:func:`_witness_ledger_enabled`,
default off), read after :func:`_load_config_env` — the same precedence as
``AUTO_RECALL``. The call is a single delegation with no arithmetic of its
own (AC2 forbids ``ast.BinOp`` in this module wholesale, and this call is no
exception): any exception the witness path raises — including an
``athenaeum_witness`` that is not installed — is caught here and appended
as ``{ts, error: <ExceptionClassName>, step}``, plus ``errno`` for an
``OSError``, to ``<cache_dir>/witness_hook_errors.jsonl`` by
:func:`_log_witness_error`
(an import failure at most once per UTC day, issue athenaeum#3308, since it
would otherwise repeat on every prompt), with no text and no stderr, so a
witness failure can NEVER surface as session noise or change this
adapter's stdout. :func:`witness_session_end` is the equivalent in-process
call for the ``SessionEnd`` hook, invoked by
:func:`athenaeum._cmd_index.cmd_session_end` rather than from this module's
own ``main`` (``SessionEnd`` has a different entry point entirely —
``athenaeum session-end``, not this console script).

``athenaeum_witness`` is imported lazily, function-local to the ``try`` block
that calls it — never at this module's top level — so a bare
``import athenaeum.claude_code_adapter`` (what
``tests/test_import_budget.py``'s pinned set for this module measures)
never pays for it, mirroring how :mod:`athenaeum.context` is already
deferred into :func:`main` for the same reason.

**Fail-safe axis (issue athenaeum#1621 AC3).** A recall failure must never
block a user's turn: a ``UserPromptSubmit`` hook that exits non-zero, or
writes to stderr, degrades the whole session (a failing hook surfaces to
the user as session noise). So :func:`main` wraps the entire core call in
one broad ``except Exception`` and, on ANY failure — a corrupt cache, a
locked index file, a malformed or absent stdin payload, anything — prints
nothing and exits 0. The same applies when the core legitimately finds no
matching pages: ``render_text([])`` returns ``""``, and wrapping an empty
string in hook-output JSON would inject a visible-but-empty context block
into every turn, so this adapter also prints nothing in that case,
matching AC3's "no matching pages" clause exactly.

**Entry-point form.** Packaged as a ``[project.scripts]`` console-script
(``athenaeum-claude-hook``, see ``pyproject.toml``) rather than a new
``athenaeum <subcommand>``: ``_cmd_context.py``'s own docstring is explicit
that routing a latency-sensitive caller through the installed ``athenaeum``
script pays ``athenaeum.cli.build_parser()``'s cost of importing every
``_cmd_*`` module up front, and that loading ``context.py`` by file path
buys nothing over an ordinary import (measured, not assumed — see that
module's docstring and
``docs/measurements/retrieval-entry-point-measurements.md``). A console
script sidesteps both: installing this package wires a small, dedicated
launcher that imports only this module (which itself imports
:mod:`athenaeum.context` directly, never :mod:`athenaeum.cli`), so a
``UserPromptSubmit`` command in ``settings.json`` is one path — the same
shape as the existing shell hooks under ``examples/claude-code/``, pointed
at a venv's ``bin/`` instead of a ``.sh`` file — with no ``-m`` flag or
``PYTHONPATH`` for an installer to get wrong. It remains invocable as
``python -m athenaeum.claude_code_adapter`` too (the ``__main__`` guard
below), for anyone exercising a source checkout before installing the
package.

Layering: L5 (presentation) — same tier as every ``_cmd_*.py`` module and
for the same reason (a process-level concern: stdin parsing, exit codes,
JSON output), but deliberately NOT one of the ``_cmd_*.py`` siblings
``cli.py``'s factoring rule governs, since it is deliberately unreachable
through ``athenaeum.cli``.

**Foreign-host guard (issues athenaeum#2371, athenaeum#2394).** Grok Build,
xAI's terminal agent, reads Claude Code's own ``.claude/settings.json`` hook
wiring, so an operator who installed this adapter as a ``UserPromptSubmit``
hook (and, per :func:`witness_session_end` / :func:`witness_session_end_anchor`
below, a ``SessionEnd`` hook calling ``athenaeum session-end``) can have it
invoked by a host it was never written for. Cursor does the same thing for a
second, unrelated reason: when its "Include Third-Party Plugins, Skills, and
Other Configs" setting is on (**on by default**), Cursor also loads
``~/.claude/settings.json`` and maps ``UserPromptSubmit`` to its own
``beforeSubmitPrompt`` hook event (plus ``SessionStart``/``SessionEnd`` to its
own equivalents) — per
https://cursor.com/docs/reference/third-party-hooks and
https://cursor.com/docs/hooks (both verified 2026-11-11).
:func:`_is_foreign_host_invocation` gates :func:`main` BEFORE
:func:`_witness_turn` runs (and the two ``witness_session_end*`` functions
gate on the same signal at their own entry), printing nothing and returning
0/no-op on any of four signals, checked in this order:

1. ``GROK_HOOK_EVENT`` present in the environment — Grok Build sets this on
   every hook subprocess it launches, for every event type, documented at
   https://docs.x.ai/build/features/hooks (verified 2026-11-10). Specific
   and free of ambiguity, but only catches Grok.
2. ``CURSOR_VERSION`` present in the environment — Cursor sets this (along
   with ``CURSOR_PROJECT_DIR``) on every hook subprocess it launches, per the
   same two Cursor URLs above. Specific and free of ambiguity, but only
   catches Cursor.
3. The stdin payload carrying any of ``hookEventName`` / ``sessionId`` /
   ``workspaceRoot`` — the camelCase spelling Grok's own hook payload uses
   for the keys Claude Code spells ``hook_event_name`` / ``session_id`` /
   (Claude Code has no ``workspaceRoot`` equivalent at all). This is a
   **blocklist**, not an allowlist: it is checked as "does this payload
   look like Grok's", never as "does this payload look like Claude Code's".
4. The stdin payload carrying either ``cursor_version`` or
   ``conversation_id`` — every Cursor hook payload carries
   ``conversation_id``, ``hook_event_name``, and ``cursor_version`` (per the
   same two Cursor URLs above); Claude Code emits neither key. Also a
   **blocklist**, same reasoning as point 3.

All four signals were deliberately chosen as things to reject, not things to
require. The issue's own second candidate discriminator — requiring
Claude's ``hook_event_name`` key to be present and treating its absence as
non-Claude — was considered and rejected, for Grok originally and again for
Cursor: this module's own test suite (``tests/test_claude_code_adapter.py``)
exercises the adapter with minimal stdin payloads of exactly
``{"prompt": ..., "session_id": ...}``, with no ``hook_event_name`` key at
all, and :func:`_read_hook_input` has never required one. An allowlist
shaped that way would silently no-op the hook for every one of those genuine
Claude Code invocations — the exact failure mode this guard exists to avoid
inflicting on *this* host, in the course of defending against a *different*
one. Worse, Cursor's own hook payload ALSO carries ``hook_event_name`` (per
the two Cursor URLs above), so that key's mere presence cannot even
distinguish Cursor from Claude Code, let alone serve as a positive Claude
Code identification — it is exactly as useless a discriminator for Cursor as
it was for Grok. A blocklist of markers that Claude Code itself never emits
carries the opposite, strictly smaller risk: it stays blind to some future
third host that happens to send none of these markers, rather than ever
mis-firing on a real Claude Code turn.

``athenaeum session-end`` (:func:`witness_session_end` /
:func:`witness_session_end_anchor`'s caller,
:func:`athenaeum._cmd_index.cmd_session_end`) takes no stdin payload at
all — it is a plain argparse CLI command, not a JSON-stdin hook reader —
so only the environment signals (``GROK_HOOK_EVENT``, ``CURSOR_VERSION``)
apply there; see each function's own docstring. It IS reachable from a Grok
or Cursor ``SessionEnd`` hook: both ``examples/claude-code/settings-snippet.json``'s
``SessionEnd`` block and this module's own "Witness ledger wiring" section
above describe wiring a ``SessionEnd`` hook command straight to
``athenaeum session-end``, and neither Grok's nor Cursor's hook loading is
scoped to ``UserPromptSubmit`` — both read ``.claude/settings.json``'s hook
arrays generally, per the sources cited above.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import signal
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import resolve_hook_budget_seconds
from athenaeum.config_core import DEFAULT_KNOWLEDGE_ROOT, resolve_cache_dir
from athenaeum.env_flags import env_bool
from athenaeum.recall_settings import resolve_recall_cap_ceiling, resolve_search_backend
from athenaeum.storage import local

#: Default periodic in-session anchor interval, in minutes (issue
#: athenaeum#2156), read hook-time via ``ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES``
#: (see :func:`_witness_anchor_interval_minutes`). ``0`` disables periodic
#: anchoring entirely. The hook never loads athenaeum.yaml, so the env var is
#: this knob's only home (the unread yaml key was removed in athenaeum#3380).
_WITNESS_ANCHOR_INTERVAL_MINUTES_DEFAULT = 15

# Issue athenaeum#2914: markup Claude Code injects into the prompt channel
# (background-task completion notices, messages from other agents, system
# reminders). This adapter supplies the patterns; the engine
# (`athenaeum.context`) owns the skip. Each requires its closing tag, so a
# stray literal opening tag in a person's own text is never swallowed.
_INJECTED_TEXT_PATTERNS = (
    r"<task-notification\b[^>]*>.*?</task-notification>",
    r"<teammate-message\b[^>]*>.*?</teammate-message>",
    r"<system-reminder\b[^>]*>.*?</system-reminder>",
)


#: Keys unique to Grok Build's camelCase hook payload (issue athenaeum#2371)
#: -- Claude Code's genuine payload spells the same concepts
#: ``hook_event_name`` / ``session_id`` and has no ``workspaceRoot``
#: equivalent at all, so a payload carrying ANY of these could only have
#: been built by a non-Claude-Code host. See the module docstring's
#: "Foreign-host guard" section for why this is a blocklist, not an
#: allowlist built around the genuine, snake_case key instead.
_FOREIGN_HOST_PAYLOAD_MARKER_KEYS = ("hookEventName", "sessionId", "workspaceRoot")


#: Keys unique to Cursor's hook payload (issue athenaeum#2394) -- every
#: Cursor hook payload carries ``conversation_id``, ``hook_event_name``, and
#: ``cursor_version`` (https://cursor.com/docs/reference/third-party-hooks,
#: https://cursor.com/docs/hooks, both verified 2026-11-11). ``hook_event_name``
#: is deliberately NOT included here -- Claude Code's own genuine payload
#: can carry that same key (see the module docstring's "Foreign-host guard"
#: section for why it was rejected as a discriminator for both hosts), but
#: Claude Code never emits ``cursor_version`` or ``conversation_id``, so a
#: payload carrying either could only have come from Cursor.
_FOREIGN_HOST_CURSOR_PAYLOAD_MARKER_KEYS = ("cursor_version", "conversation_id")


def _grok_env_marker_present() -> bool:
    """``GROK_HOOK_EVENT`` -- Grok Build sets this on every hook subprocess
    it launches, for every event type (issue athenaeum#2371;
    https://docs.x.ai/build/features/hooks, verified 2026-11-10). Any
    non-empty value counts; this adapter has no reason to care which event
    fired, only that the launching host was Grok."""
    return bool(os.environ.get("GROK_HOOK_EVENT"))


def _cursor_env_marker_present() -> bool:
    """``CURSOR_VERSION`` -- Cursor sets this (along with
    ``CURSOR_PROJECT_DIR``) on every hook subprocess it launches (issue
    athenaeum#2394; https://cursor.com/docs/reference/third-party-hooks,
    https://cursor.com/docs/hooks, both verified 2026-11-11). Any non-empty
    value counts; this adapter has no reason to care which event fired,
    only that the launching host was Cursor."""
    return bool(os.environ.get("CURSOR_VERSION"))


def _foreign_host_env_marker_present() -> bool:
    """``True`` if the current environment identifies the caller as EITHER
    Grok Build or Cursor (issues athenaeum#2371, athenaeum#2394) -- the
    single shared entry point :func:`_is_foreign_host_invocation` and both
    ``witness_session_end*`` functions call instead of naming
    :func:`_grok_env_marker_present` directly, so a third host's env signal
    can be added here once, in one place, rather than at every call site."""
    return _grok_env_marker_present() or _cursor_env_marker_present()


def _is_foreign_host_invocation(raw: str) -> bool:
    """``True`` if *raw* (the ``UserPromptSubmit`` stdin payload) or the
    current environment identifies the caller as a non-Claude-Code host
    (issues athenaeum#2371, athenaeum#2394). See the module docstring's
    "Foreign-host guard" section for the four signals checked -- two
    environment variables (``GROK_HOOK_EVENT``, ``CURSOR_VERSION``) and two
    payload-key blocklists (Grok's camelCase keys, Cursor's
    ``cursor_version``/``conversation_id``) -- and why all four are
    blocklist checks, never an allowlist built around Claude Code's own
    ``hook_event_name`` key (Cursor's payload carries that key too, so its
    presence cannot distinguish either foreign host from Claude Code).

    Never raises: a malformed payload simply fails the payload-shape check
    (the same fail-safe posture as :func:`_read_hook_input`), falling back
    to the environment-only signal.
    """
    if _foreign_host_env_marker_present():
        return True
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return False
    if not isinstance(payload, dict):
        return False
    if any(key in payload for key in _FOREIGN_HOST_PAYLOAD_MARKER_KEYS):
        return True
    return any(key in payload for key in _FOREIGN_HOST_CURSOR_PAYLOAD_MARKER_KEYS)


def _load_config_env(cache_dir: Path) -> None:
    """Load ``<cache_dir>/config.env`` into the process env (issue athenaeum#1661;
    mirrors the shell hook's ``source config.env`` under ``set -a`` at
    ``examples/claude-code/user-prompt-recall.sh:127-145``, and duplicates
    :func:`athenaeum._cmd_audit._load_cache_config_env`'s identical
    ``athenaeum#1667`` counterpart — see the module docstring's "Shell-hook
    parity" section for why this is a duplication, not a shared helper).

    ``KEY=VALUE`` lines only; blank lines and ``#``-comments are skipped.
    **Existing process env always wins** — a key already set (by the
    launcher's environment, or earlier this same process) is never
    overwritten by the file. A missing or unreadable file is a silent
    no-op. Values are NEVER printed or logged (issue athenaeum#1661 AC6) —
    this function has no ``print``/``log`` call on any path, by
    construction.
    """
    # `.joinpath(...)`, not `cache_dir / "config.env"`: the `/` operator
    # parses to an `ast.BinOp`, which this module's own AC2 guard
    # (`tests/test_claude_code_adapter.py::TestAC2NoRetrievalLogic`) forbids
    # wholesale as a clean proxy for "no budget arithmetic" — a false
    # positive for path-joining specifically, sidestepped here rather than
    # loosening the guard.
    try:
        raw_env = local.secret("config_env", cache_dir=cache_dir).read()
        if raw_env is None:
            return
        lines = raw_env.decode("utf-8").splitlines()
    except (OSError, local.LocalRefusal):
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = value.strip()


def _resolve_recall_cap_ceiling() -> int:
    """Mirrors the shell hook's ``CEILING`` resolution (issue athenaeum#1361
    replay finding, closing the parity gap athenaeum#1661 did not cover):
    ``user-prompt-recall.sh``'s
    ``CEILING="${ATHENAEUM_RECALL_CAP_CEILING:-${RECALL_CAP_CEILING:-7}}"``
    plus its ``case ''|*[!0-9]*) CEILING=7 ;; 0) CEILING=7 ;;`` guard against
    a non-numeric or non-positive override. ``RECALL_CAP_CEILING`` (no
    ``ATHENAEUM_`` prefix) is the name ``session-start-recall.sh`` caches
    ``recall.cap.ceiling`` into ``config.env`` under, mirroring
    ``PUSH_TOKEN_BUDGET``'s own cached-name shape; ``ATHENAEUM_RECALL_CAP_CEILING``
    is the explicit env override and always wins. Must run AFTER
    :func:`_load_config_env`, same as :func:`_auto_recall_enabled`, so a
    ceiling cached in ``config.env`` is honoured the same as one set
    directly in the launcher's environment.

    The core's own ``n`` default (3, see ``_cmd_context.py``) is a CLI
    convenience unrelated to this ceiling — this adapter must never fall
    back to it, or every turn silently loses whatever the shell hook would
    have rendered past the third bullet.

    **Issue athenaeum#2458: the number itself now comes from**
    :func:`athenaeum.recall_settings.resolve_recall_cap_ceiling`, not from a second
    hand-rolled env read with its own fallback literal. This function is
    reduced to the ONE thing the resolver cannot know: that
    ``RECALL_CAP_CEILING`` (no ``ATHENAEUM_`` prefix) is a hook-local
    CACHE of the yaml value, written by ``session-start-recall.sh``
    deliberately under that name so it can never shadow the resolver's
    own env > yaml precedence for a downstream Python caller. So it is
    handed to the resolver in the yaml POSITION (``recall.cap.ceiling``),
    which reproduces today's
    ``${ATHENAEUM_RECALL_CAP_CEILING:-${RECALL_CAP_CEILING:-7}}``
    precedence exactly, with the parse, the ``<= 0`` guard and the
    default all owned by the resolver. The hook still never loads
    ``athenaeum.yaml`` itself (see the module docstring).
    """
    cached = os.environ.get("RECALL_CAP_CEILING")
    cached_config: dict[str, Any] | None = None
    if cached:
        try:
            cached_value = int(cached)
        except ValueError:
            cached_value = 0
        if cached_value > 0:
            cached_config = {"recall": {"cap": {"ceiling": cached_value}}}
    return resolve_recall_cap_ceiling(cached_config)


def _auto_recall_enabled() -> bool:
    """``AUTO_RECALL`` gate: unset defaults to enabled; ``1``/``true``/``yes``/``on``
    (any case) keep it on and ``0``/``false``/``no``/``off`` turn it off, via
    the one environment on/off rule (:func:`athenaeum.env_flags.env_bool`).
    Must run AFTER :func:`_load_config_env`, so a kill switch cached in
    ``config.env`` is honoured the same as one set directly in the
    launcher's environment.
    """
    return env_bool("AUTO_RECALL", True)


def _witness_ledger_enabled() -> bool:
    """``ATHENAEUM_WITNESS_LEDGER_ENABLED`` gate (issue athenaeum#2149;
    default OFF, the opposite default of :func:`_auto_recall_enabled`, but
    read the same way: must run AFTER :func:`_load_config_env`, so a value
    cached in ``config.env`` is honoured the same as one set directly in
    the launcher's environment). Read with the one environment on/off rule
    (:func:`athenaeum.env_flags.env_bool`), the same as the nightly path, so
    ``1`` arms it as ``true`` does; unset stays disabled."""
    return env_bool("ATHENAEUM_WITNESS_LEDGER_ENABLED", False)


def _witness_anchor_interval_minutes() -> int:
    """``ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES`` (issue athenaeum#2156),
    read the same way as :func:`_auto_recall_enabled` /
    :func:`_witness_ledger_enabled`: must run AFTER :func:`_load_config_env`,
    so a value cached in ``config.env`` is honoured the same as one set
    directly in the launcher's environment -- the hook never loads
    ``athenaeum.yaml`` at all, so this env var is this knob's ONLY home
    (athenaeum#3380 removed the yaml key that mirrored it).

    Default 15 minutes; ``0`` disables periodic in-session anchoring
    entirely. A non-numeric or negative override falls back to the
    default rather than raising -- this is a hook-time env knob, not a
    yaml resolver, so it must degrade exactly like
    :func:`_resolve_recall_cap_ceiling` rather than ever becoming a second
    way for this adapter to fail a turn.
    """
    raw = os.environ.get("ATHENAEUM_WITNESS_ANCHOR_INTERVAL_MINUTES")
    if not raw:
        return _WITNESS_ANCHOR_INTERVAL_MINUTES_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        return _WITNESS_ANCHOR_INTERVAL_MINUTES_DEFAULT
    return value if value >= 0 else _WITNESS_ANCHOR_INTERVAL_MINUTES_DEFAULT


def _check_and_spawn_periodic_anchor() -> None:
    """The periodic in-session anchor check (issue athenaeum#2156): start
    at most one detached ``athenaeum-witness anchor`` process per interval,
    across concurrent sessions, when the newest anchor activity is at least
    that old. A single delegation to ``Ledger.spawn_anchor_if_due`` (issue
    athenaeum#3308) -- no arithmetic of its own beyond reading the interval,
    matching this module's AC2 guard. Zero added prompt latency: the child
    is detached with its stdio closed and never waited on.
    """
    interval = _witness_anchor_interval_minutes()
    if interval <= 0:
        # ``0`` disables periodic anchoring. The package also never spawns for
        # it, but deciding it here keeps the setting's meaning in athenaeum
        # and skips opening the ledger at all.
        return
    import athenaeum_witness

    athenaeum_witness.open_ledger().spawn_anchor_if_due(interval)


def _import_error_logged_today(cache_dir: Path, today: str) -> bool:
    """Whether ``witness_hook_errors.jsonl`` already holds an import-failure
    record dated *today* (``YYYY-MM-DD``, UTC). Read only on the import
    failure path, so a working install never pays for it."""
    records = local.ledger("witness_hook_errors", cache_dir=cache_dir).read(tolerant=True)
    for record in records:
        ts = str(record.get("ts", ""))
        if record.get("import_error") is True and ts[:10] == today:
            return True
    return False


def _log_witness_error(cache_dir: Path, exc: BaseException, step: str) -> None:
    """Append one ``{ts, error: <ExceptionClassName>, step}`` line to
    ``<cache_dir>/witness_hook_errors.jsonl`` (issue athenaeum#2149's silent
    no-op guard). *step* is one of :data:`athenaeum.storage.local.WITNESS_HOOK_STEPS`
    (anything else is written as ``unknown``). An ``OSError`` line also holds
    ``errno``, the symbolic name (``unknown`` when there is none). The exception
    message is never written (athenaeum#4357). Never raises itself — logging
    a witness failure must never become a second failure that reaches this adapter's own
    ``except Exception`` and gets swallowed with no trace at all.

    An :class:`ImportError` (``athenaeum-witness`` not installed) is logged
    at most once per UTC day (issue athenaeum#3308), marked
    ``import_error: true``: it would otherwise add a line on every prompt."""
    try:
        now = datetime.now(timezone.utc)
        entry: dict[str, Any] = {
            "ts": now.isoformat(),
            "error": type(exc).__name__,
            "step": step if step in local.WITNESS_HOOK_STEPS else "unknown",
        }
        if isinstance(exc, OSError):
            number = exc.errno
            name = errno.errorcode.get(number) if isinstance(number, int) else None
            entry["errno"] = name or "unknown"
        if isinstance(exc, ImportError):
            if _import_error_logged_today(cache_dir, now.date().isoformat()):
                return
            entry["import_error"] = True
        record = json.dumps(entry)
        local.ledger("witness_hook_errors", cache_dir=cache_dir).append_line(f"{record}\n")
    except Exception:  # noqa: BLE001 - logging a failure must never itself raise
        pass


def _read_hook_input(raw: str) -> tuple[str, str, str]:
    """Parse the ``UserPromptSubmit`` stdin payload into
    ``(prompt, session_id, transcript_path)``.

    Never raises: a malformed or absent payload degrades to an empty
    prompt, which :func:`main` then short-circuits on — the same fail-safe
    contract as a core failure (issue athenaeum#1621 AC3). An absent or
    non-string ``transcript_path`` is ``""`` (issue athenaeum#3105), which
    means prompt-only topic extraction.
    """
    try:
        payload: dict[str, Any] = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    prompt = str(payload.get("prompt") or "")
    session_id = str(payload.get("session_id") or "unknown")
    transcript_path = payload.get("transcript_path")
    if not isinstance(transcript_path, str):
        transcript_path = ""
    return prompt, session_id, transcript_path


def _safe_previous_turn(transcript_path: str, prompt: str) -> Any:
    """The previous conversation turn for topic extraction (issue
    athenaeum#3105), via :func:`athenaeum.turn_context.previous_turn_for_hook`
    -- ``None`` when the ``ATHENAEUM_PUSH_CONTEXT_CARRYOVER`` switch is off,
    the payload names no transcript, or the transcript is missing or
    unreadable. Function-local import, like :func:`_safe_session_notice`, so
    importing this module stays light; its own ``try`` so a failure here
    means prompt-only extraction, never a blocked prompt.
    """
    try:
        from athenaeum.turn_context import previous_turn_for_hook

        return previous_turn_for_hook(transcript_path, prompt)
    except Exception:  # noqa: BLE001 - an unreadable transcript must never block a prompt
        return None


def open_hook_store(root: Path) -> storage.StorageFacade:
    """The store of the knowledge root *root*, opened from its settings (athenaeum#3919).

    A hook opens its store like every other command: there is no settings-free store
    (the athenaeum#4109 ruling, applied to hooks on 2026-12-23). A storage config that
    cannot be opened raises; the caller skips its own work, says why on stdout with
    :func:`store_failure_output`, and still exits 0.
    """
    return storage.facade_for(root.expanduser())


def store_failure_message(skipped: str, exc: BaseException) -> str:
    """The one line a hook prints when its store cannot be opened (athenaeum#3919).

    *skipped* names the work the hook skipped (``recall``, ``capture``, ...), e.g.
    ``athenaeum: storage config invalid, recall skipped: <reason>``.
    """
    if isinstance(exc, storage.StorageConfigError):
        cause = "storage config invalid"
    else:
        cause = "knowledge store could not be opened"
    reason = " ".join(str(exc).split()) or type(exc).__name__
    return f"athenaeum: {cause}, {skipped} skipped: {reason}"


def store_failure_output(
    message: str, additional_context: str | None = None, event: str = "UserPromptSubmit"
) -> str:
    """Hook JSON that shows *message* to the user as ``systemMessage`` (athenaeum#3919).

    It goes to stdout because a deployment may run the hook as ``<command> 2>/dev/null
    || true``: stderr and the exit code are discarded there, so only stdout reaches the
    session. *additional_context* (a notice the turn would have shown anyway) rides
    along in the same object, since Claude Code reads one JSON object per hook run.
    """
    payload: dict[str, Any] = {"systemMessage": message}
    if additional_context:
        payload["hookSpecificOutput"] = {
            "hookEventName": event,
            "additionalContext": additional_context,
        }
    return json.dumps(payload)


def _recall_for_turn(
    prompt: str, session_id: str, transcript_path: str, **kwargs: Any
) -> dict[str, Any] | None:
    """Read the previous turn, apply the minimum-length gate, then run
    :func:`athenaeum.context.build_context_for_turn` (issue athenaeum#3105).

    One function so the transcript read and the recall share ONE foreground
    budget under :func:`_run_within_timeout`. Returns ``None`` (no output)
    when the prompt is blank, or shorter than 8 characters with no readable
    previous turn -- the pre-athenaeum#3105 gate, kept for prompt-only turns.
    """
    previous_turn = _safe_previous_turn(transcript_path, prompt)
    if not prompt.strip():
        return None
    if len(prompt) < 8 and previous_turn is None:
        return None

    from athenaeum.context import build_context_for_turn

    return build_context_for_turn(prompt, session_id, previous_turn=previous_turn, **kwargs)


def _witness_turn(cache_dir: Path, raw: str) -> None:
    """Gate, import, and delegate to
    :func:`athenaeum_witness.record_turn` for one
    ``UserPromptSubmit`` turn, then run the periodic in-session anchor
    check (issue athenaeum#2156) AFTER that ledger line has been appended
    -- the age comparison is always against the chain this very turn just
    extended. Any exception from either step — including ``athenaeum_witness``
    failing to import — is caught and logged via :func:`_log_witness_error`;
    this function itself never raises, and a periodic-anchor failure can
    no more block a prompt than the witness write it follows.
    """
    if not _witness_ledger_enabled():
        return
    step = "import"
    try:
        import athenaeum_witness

        step = "record-turn"
        athenaeum_witness.record_turn(raw, os.environ)
        step = "periodic-anchor"
        _check_and_spawn_periodic_anchor()
    except Exception as exc:  # noqa: BLE001 - a witness failure must never block a prompt
        _log_witness_error(cache_dir, exc, step)


def witness_session_end(cache_dir: Path) -> None:
    """The ``SessionEnd`` counterpart to :func:`_witness_turn`, called
    in-process from :func:`athenaeum._cmd_index.cmd_session_end` (issue
    athenaeum#2149) — ``SessionEnd`` has its own entry point
    (``athenaeum session-end``), not this console script's ``main``, but
    the gating and silent-no-op-guard shape are identical.

    The guard covers ``_load_config_env`` and the gate read too, not just
    the witness call. Those two ran outside it, so a malformed
    ``config.env`` -- one stray non-UTF-8 byte is enough for a
    ``UnicodeDecodeError`` -- escaped into
    :func:`athenaeum._cmd_index.cmd_session_end` and aborted the whole
    command. A witness that can break the thing it observes is worse than
    no witness: the entire point of this path is that it cannot affect the
    caller's result or exit code. :func:`main` already wraps its own
    ``_load_config_env`` call for the same reason.

    **Foreign-host guard (issues athenaeum#2371, athenaeum#2394).** Checked
    first, before even ``_load_config_env`` -- ``athenaeum session-end``
    takes no stdin payload (it is a plain argparse CLI command), so only the
    environment signals (``GROK_HOOK_EVENT``, ``CURSOR_VERSION``) apply
    here, via :func:`_foreign_host_env_marker_present`; see the module
    docstring's "Foreign-host guard" section for why this call site is
    reachable from a Grok or Cursor ``SessionEnd`` hook."""
    if _foreign_host_env_marker_present():
        return
    step = "load-config"
    try:
        _load_config_env(cache_dir)
        if not _witness_ledger_enabled():
            return
        step = "import"
        import athenaeum_witness

        step = "session-close"
        athenaeum_witness.close_session(os.environ)
    except Exception as exc:  # noqa: BLE001 - a witness failure must never block SessionEnd
        _log_witness_error(cache_dir, exc, step)


def witness_session_end_anchor(cache_dir: Path) -> None:
    """The SessionEnd anchor step (issue athenaeum#2156): anchors the
    current witness chain head as ``anchor`` lines in the local witness
    ledger (receipt partitions are anchored by the nightly pass, issue
    athenaeum#3307). Takes NO run lock — mirrors the
    design's lock rule that the hook path and SessionEnd both record
    anchors lock-free — and is self-gated/guarded exactly like
    :func:`witness_session_end`: ``ATHENAEUM_WITNESS_LEDGER_ENABLED`` (read
    after :func:`_load_config_env`), and any exception from either the
    gate read or the delegated anchor work is caught and logged via
    :func:`_log_witness_error` rather than ever affecting SessionEnd's own
    exit code.

    The actual work -- budget/deadline tracking and the anchor calls
    themselves -- lives in
    :mod:`athenaeum.witness_anchor`, a SEPARATE module from this one,
    deliberately: this module's own AC2 guard
    (``tests/test_claude_code_adapter.py::TestAC2NoRetrievalLogic``)
    forbids any arithmetic expression (``ast.BinOp``) anywhere in its
    source, and a wall-clock budget is unavoidably arithmetic. This
    function is therefore, like :func:`witness_session_end`, a single
    delegation call with no arithmetic of its own.

    **Foreign-host guard (issues athenaeum#2371, athenaeum#2394).** Same
    check, same reasoning, same place in the sequence as
    :func:`witness_session_end`'s own guard -- see that function's
    docstring and the module docstring's "Foreign-host guard" section.
    """
    if _foreign_host_env_marker_present():
        return
    step = "load-config"
    try:
        _load_config_env(cache_dir)
        if not _witness_ledger_enabled():
            return
        step = "import"
        from athenaeum.witness_anchor import run_session_end_anchor
        from athenaeum.witness_attestation import resolve_default_witness_dir

        step = "session-anchor"
        run_session_end_anchor(resolve_default_witness_dir())
    except Exception as exc:  # noqa: BLE001 - a witness failure must never block SessionEnd
        _log_witness_error(cache_dir, exc, step)


class _HookTimeoutExceeded(BaseException):
    """Raised by :func:`_run_within_timeout`'s alarm handler. Private --
    callers see it only inside their own ``try``/``except``.

    Deliberately ``BaseException``, not ``Exception`` (Seer finding on
    this issue's own PR): the SIGALRM handler can fire while execution is
    anywhere inside :func:`~athenaeum.context.build_context_for_turn`,
    including beneath one of its own broad, best-effort
    ``except Exception`` blocks (the vector leg, the LLM topic-extraction
    leg). A plain ``Exception`` subclass would be swallowed right there --
    no `step_timeout` recorded, and worse, the alarm is one-shot, so
    whatever ran AFTER the swallowed exception would then execute with no
    time bound left at all. Subclassing ``BaseException`` instead is the
    same reason ``KeyboardInterrupt``/``SystemExit`` do: a bare
    ``except Exception`` cannot catch it, so it always reaches this
    module's own ``except _HookTimeoutExceeded`` in :func:`main`,
    regardless of which inner frame it was raised from.
    """


def _run_within_timeout(timeout_seconds: int, fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Run *fn* bound by *timeout_seconds* (issue athenaeum#2204 AC1: this
    adapter SHARES the one foreground budget
    :func:`athenaeum.config.resolve_hook_budget_seconds` resolves, the same
    value ``session-start-recall.sh`` reads).

    Deliberately an OS-level ``signal.alarm`` timer, NOT a Python-side
    deadline/remaining-time computation: this module's own AC2 guard
    (``tests/test_claude_code_adapter.py::TestAC2NoRetrievalLogic``) forbids
    any arithmetic expression in this module's source wholesale, and
    ``signal.alarm(seconds)`` takes an absolute second count directly, so
    bounding a call this way needs no arithmetic at all here (the
    arithmetic, if any, lives inside the resolver this module only calls).

    POSIX-only (``signal.alarm`` doesn't exist on Windows, a declared
    non-goal for this issue) -- falls back to an unbounded call when
    unavailable, matching this module's existing fail-open posture rather
    than refusing to run at all.
    """
    if not hasattr(signal, "alarm"):
        return fn(*args, **kwargs)

    def _on_alarm(signum: int, frame: Any) -> None:
        raise _HookTimeoutExceeded()

    previous_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(timeout_seconds)
    try:
        return fn(*args, **kwargs)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)


def _safe_session_notice(cache_dir: Path, session_id: str) -> str | None:
    """:func:`athenaeum.hook_status.maybe_session_notice`, isolated (issue
    athenaeum#2204 AC9).

    Function-local import, matching this module's existing deferral of
    :mod:`athenaeum.context`/``athenaeum_witness`` -- keeps a plain
    ``import athenaeum.claude_code_adapter`` from paying for
    :mod:`athenaeum.hook_status` (``tests/test_import_budget.py``'s pinned
    set for this module). Wrapped in its own ``try``/``except``, same
    isolation shape as :func:`_witness_turn`: a failure here (corrupt
    status file, read-only cache dir) must never take down the recall call
    that follows it.
    """
    try:
        from athenaeum.hook_status import maybe_session_notice

        return maybe_session_notice(cache_dir, session_id)
    except Exception:  # noqa: BLE001 - a notice-check failure must never block a prompt
        return None


def _safe_vector_notice(cache_dir: Path, session_id: str) -> str | None:
    """:func:`athenaeum.hook_status.maybe_query_failure_notice`, isolated like
    :func:`_safe_session_notice`."""
    try:
        from athenaeum.hook_status import maybe_query_failure_notice

        return maybe_query_failure_notice(cache_dir, session_id)
    except Exception:  # noqa: BLE001 -- a notice must never block a prompt
        return None


def _safe_record_degradation(cache_dir: Path, hook: str, event: str, detail: str) -> None:
    """:func:`athenaeum.hook_status.record_degradation`, isolated the same
    way as :func:`_safe_session_notice` -- recording a degradation must
    never itself become a second failure."""
    try:
        from athenaeum.hook_status import record_degradation

        record_degradation(cache_dir, hook, event, detail)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - recording a degradation must never itself degrade
        pass


def _hook_output(additional_context: str, event: str = "UserPromptSubmit") -> str:
    """Wrap rendered text in Claude Code's hook-output envelope for *event*.

    Must be wrapped in ``hookSpecificOutput.hookEventName`` — a flat
    ``{"additionalContext": ...}`` payload is silently ignored by Claude
    Code (see ``examples/claude-code/user-prompt-recall.sh``'s own note on
    this same requirement).
    """
    return json.dumps(
        {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": additional_context,
            }
        }
    )


#: ``argv`` flag that selects the ``SessionStart`` mode (issue athenaeum#2532).
_SESSION_START_FLAG = "--session-start"

#: ``hook_event_name`` value Claude Code sends on a session start.
_SESSION_START_EVENT = "SessionStart"


def _is_session_start(argv: list[str] | None, raw: str) -> bool:
    """``True`` when this call is the ``SessionStart`` mode (issue athenaeum#2532):
    ``--session-start`` on argv, or ``hook_event_name == "SessionStart"`` in the
    stdin payload. Never raises."""
    if argv and _SESSION_START_FLAG in argv:
        return True
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("hook_event_name") == _SESSION_START_EVENT


def _session_start_headline(store: storage.StorageFacade) -> str:
    """The decision-queue digest's one-line headline, or ``""`` when no
    decision is actionable now (issue athenaeum#2532). When the queue cannot be read, a
    line that says so: a scheduled ``ingest`` reports that only where nobody looks.

    Reads the persisted queue only -- no model call. Function-local imports,
    same reason as the other lazy imports here (``tests/test_import_budget.py``).
    """
    from athenaeum import queue_file
    from athenaeum.decision_digest import queue_digest
    from athenaeum.storage import load_config

    root = store.directory()
    closed = queue_file.closed_notice(root.joinpath("wiki", queue_file.QUESTIONS_FILE))
    if closed:
        return closed
    digest = queue_digest(store, config=load_config(root))
    if not digest["actionable_now"]:
        return ""
    return " ".join(str(digest["headline"]).split())


def _run_session_start(cache_dir: Path, store: storage.StorageFacade) -> None:
    """Print the ``SessionStart`` ``additionalContext`` -- the digest headline,
    one line, no page bodies -- only when something is actionable now.

    Bounded by the same foreground budget as the prompt path; a timeout is
    recorded as a ``step_timeout`` degradation and prints nothing.
    """
    from athenaeum.killswitch import is_disabled

    # The retired shell hook honoured the recall kill switch; so does this.
    if is_disabled("recall", cache_dir=cache_dir):
        return
    timeout_seconds = resolve_hook_budget_seconds(None)
    try:
        headline = _run_within_timeout(timeout_seconds, _session_start_headline, store)
    except _HookTimeoutExceeded:
        _safe_record_degradation(
            cache_dir,
            "session-start-digest",
            "step_timeout",
            f"queue_digest exceeded the foreground hook budget ({timeout_seconds}s)",
        )
        return
    if headline:
        print(_hook_output(headline, _SESSION_START_EVENT))


def _record_declared_skip(cache_dir: Path, session_id: str) -> None:
    """Write the ``declared`` skip row for an ``AUTO_RECALL``-off turn
    (issue athenaeum#2976) via :func:`athenaeum.context.record_declared_skip`.

    Its own ``try`` so a failure here (including the lazy import) can never
    swallow the degradation notice printed just after it. Nothing from the
    prompt is passed: the row holds only the reason, session id and
    timestamp.
    """
    try:
        from athenaeum.context import record_declared_skip

        record_declared_skip(session_id, cache_dir=cache_dir)
    except Exception:  # noqa: BLE001 - telemetry must never block a prompt
        pass


def _start_step_timer() -> Any:
    """A :class:`athenaeum.context.HookStepTimer`, or ``None`` if unavailable
    (issue athenaeum#3732). The elapsed-time arithmetic lives in that class
    because this module's AC2 guard forbids arithmetic here."""
    try:
        from athenaeum.context import HookStepTimer

        return HookStepTimer()
    except Exception:  # noqa: BLE001 - telemetry must never block a prompt
        return None


def _record_budget_skip(
    cache_dir: Path, session_id: str, step: str, timer: Any, limit_seconds: int
) -> None:
    """Write the ``budget`` skip row (issue athenaeum#3732) via
    :func:`athenaeum.context.record_budget_skip`. Own ``try`` so a failure
    can never block the prompt or the degradation record."""
    try:
        from athenaeum.context import record_budget_skip

        record_budget_skip(session_id, step, timer, limit_seconds, cache_dir=cache_dir)
    except Exception:  # noqa: BLE001 - telemetry must never block a prompt
        pass


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the hook as the system caller ``hook`` (athenaeum#3237).

    The console script calls this with no arguments, so ``argv`` falls back to
    ``sys.argv[1:]``; otherwise ``--session-start`` (athenaeum#2532) would never
    reach :func:`_run_hook` from an installed ``athenaeum-claude-hook``.
    """
    if argv is None:
        argv = sys.argv[1:]
    from athenaeum import access
    from athenaeum.request_context import acting_as

    with acting_as(access.context.hook()), access.authorizing():
        return _run_hook(argv)


def _run_hook(argv: list[str] | None = None) -> int:
    """The hook itself. Always returns 0 — see the module docstring's
    fail-safe axis. ``argv`` is consulted only for ``--session-start``
    (issue athenaeum#2532); the hook input is read from stdin, per the
    ``UserPromptSubmit``/``SessionStart`` contract.
    """
    # A bare `logging.warning` with no handler falls to `logging.lastResort`,
    # which writes to stderr -- and this hook must never write to stderr
    # (fail-safe axis above). A NullHandler on the package logger stops that
    # for every library warning (e.g. query_topics' one-time regex-fallback
    # notice, athenaeum#2906) without touching the CLI path, which keeps its
    # own logging setup.
    logging.getLogger("athenaeum").addHandler(logging.NullHandler())
    try:
        cache_dir = resolve_cache_dir(None)
        _load_config_env(cache_dir)
        # Issue athenaeum#2538 (AC8): the store of the knowledge root (see
        # `open_hook_store`); the actual read (if any) happens lazily, inside
        # `context._resolve_parent_names`, only for a final candidate that
        # carries a `parent:` key. Threading this through is what lets the
        # per-turn bullet name a child's parent at all; omitting it would
        # leave the mechanism wired to nothing (`build_context` defaults
        # `store=None`, its pre-existing no-op).
        # Issue athenaeum#3096: the knowledge root is the configured
        # `KNOWLEDGE_ROOT` (process env, or the cache `config.env` just
        # loaded -- the same variable the shell hook reads), so this MUST sit
        # after `_load_config_env`; the default root only when none is set.
        # `.joinpath(...)`, not `/` -- this module's own AC2 guard
        # (`tests/test_claude_code_adapter.py::_scan_for_retrieval_logic`)
        # forbids ANY `ast.BinOp` in this source, and `Path.__truediv__`
        # parses as exactly that.
        knowledge_root = Path(os.environ.get("KNOWLEDGE_ROOT") or DEFAULT_KNOWLEDGE_ROOT)

        # Read stdin exactly once, before anything else below — the witness
        # call (issue athenaeum#2149) needs the raw text even on a turn the
        # recall path itself is about to skip (AUTO_RECALL off, or a prompt
        # shorter than 8 characters), so it runs BEFORE both of those gates.
        raw = sys.stdin.read()

        # Foreign-host guard (issues athenaeum#2371, athenaeum#2394): must
        # run before `_witness_turn` -- a non-Claude-Code host must write no
        # witness
        # line, record no push telemetry, and append to no seen-file, and
        # every one of those effects is downstream of `_witness_turn`/the
        # recall call below. See the module docstring's "Foreign-host
        # guard" section.
        if _is_foreign_host_invocation(raw):
            return 0

        # Issue athenaeum#2532: the SessionStart mode surfaces the decision
        # queue's headline and does nothing else -- no witness line, no
        # recall, no notice -- so it is routed before any per-turn work.
        if _is_session_start(argv, raw):
            try:
                session_store = open_hook_store(knowledge_root)
            except Exception as exc:  # noqa: BLE001 -- skip, say why, never block
                print(store_failure_output(store_failure_message("session-start digest", exc)))
                return 0
            _run_session_start(cache_dir, session_store)
            return 0

        _witness_turn(cache_dir, raw)

        # Issue athenaeum#2204 AC9: parsed here, before the AUTO_RECALL and
        # length gates below, so a degradation notice still surfaces on a
        # turn the recall path itself is about to skip — the notice is
        # about the HOOK's health, not about this particular prompt.
        prompt, session_id, transcript_path = _read_hook_input(raw)
        notice = _safe_session_notice(cache_dir, session_id)

        if not _auto_recall_enabled():
            # Issue athenaeum#2976: a declared-off turn still leaves one
            # content-free skip row, so it stays in the push-metrics
            # denominator rather than reading as a turn the hook never saw.
            _record_declared_skip(cache_dir, session_id)
            if notice:
                print(_hook_output(notice))
            return 0

        # Issue athenaeum#3105: the minimum-length gate itself now lives in
        # `_recall_for_turn`, because whether a short prompt is searched
        # depends on whether a previous turn can be read. A blank prompt is
        # still skipped here, before any transcript read.
        if not prompt.strip():
            if notice:
                print(_hook_output(notice))
            return 0

        # Issue athenaeum#2204 AC1: this adapter shares the ONE foreground
        # budget `session-start-recall.sh` reads, via the same resolver —
        # see `_run_within_timeout`'s docstring for why this is an
        # OS-level alarm rather than a Python-side deadline computation.
        # athenaeum#3919: the store is opened from its settings; when it cannot be,
        # this turn's recall is skipped and the user is told on stdout.
        try:
            store = open_hook_store(knowledge_root)
        except Exception as exc:  # noqa: BLE001 -- skip, say why, never block
            print(store_failure_output(store_failure_message("recall", exc), notice))
            return 0

        timeout_seconds = resolve_hook_budget_seconds(None)
        text = ""
        preamble = ""
        step_timer = _start_step_timer()
        try:
            envelope = _run_within_timeout(
                timeout_seconds,
                _recall_for_turn,
                prompt,
                session_id,
                transcript_path,
                cache_dir=cache_dir,
                # Issue athenaeum#2458: `SEARCH_BACKEND` is the hook-local
                # cache of the yaml `search_backend`, written by
                # `session-start-recall.sh` (which resolves it through
                # `resolve_search_backend`); the fallback when it is absent
                # comes from that same resolver rather than from a second
                # copy of the default name.
                search_backend=(
                    os.environ.get("SEARCH_BACKEND") or resolve_search_backend(None)
                ),
                n=_resolve_recall_cap_ceiling(),
                store=store,
                injected_patterns=_INJECTED_TEXT_PATTERNS,
            )
            if envelope is not None:
                text = envelope["render"]["text"]
                preamble = envelope["render"]["preamble"]
        except _HookTimeoutExceeded:
            # Issue athenaeum#3732: the per-session/turn record the viewer
            # exposes; step name is the degradation `hook` identity.
            _record_budget_skip(cache_dir, session_id, "user-prompt", step_timer, timeout_seconds)
            _safe_record_degradation(
                cache_dir,
                "user-prompt",
                "step_timeout",
                f"build_context_for_turn exceeded the foreground hook budget ({timeout_seconds}s)",
            )

        # A vector query that failed during THIS recall is said on this turn.
        vector_notice = _safe_vector_notice(cache_dir, session_id)
        if vector_notice:
            notice = f"{notice}\n{vector_notice}" if notice else vector_notice

        if text:
            body = f"{preamble}\n{text}"
            print(_hook_output(f"{notice}\n{body}" if notice else body))
        elif notice:
            print(_hook_output(notice))
    except Exception:  # noqa: BLE001 — a recall failure must never block a prompt (AC3)
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
