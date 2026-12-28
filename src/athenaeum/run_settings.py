# SPDX-License-Identifier: Apache-2.0
"""Settings for the librarian run, its lock, sync, delta compile and reasoning triggers (tier 1).

The resolvers for the run-level ``librarian.*`` knobs: move-then-retire
(``librarian.retire``, ``librarian.live_session_guard*``), sync
(``librarian.push_after_run``, ``librarian.push_remote``,
``librarian.push_branch``, ``librarian.pull_before_run``), the delta compile
(``librarian.delta.*``, ``librarian.full_compile_every_days``), the reasoning
triggers (``librarian.reasoning_triggers.*``), the quiesce ceiling
(``librarian.quiesce.max_hours``), the drain advisory
(``librarian.drain_warn_days``), the run lock and heartbeats
(``librarian.lock_*``, ``librarian.heartbeat_interval``), the pending-batch
lease (``librarian.batch_lease_seconds``) and the run budgets and batch mode
(``librarian.max_api_calls``, ``librarian.max_files``,
``librarian.batch_mode``), moved out of :mod:`athenaeum.config`
(athenaeum#3337). Behaviour is unchanged: same keys, same defaults, same
errors. :mod:`athenaeum.config` imports every name here back, so
``from athenaeum.config import resolve_lock_timeout`` keeps working.

This module imports only :mod:`athenaeum.config_core` and tier 0 modules; it
never imports :mod:`athenaeum.config`.
"""

from __future__ import annotations

import os
from typing import Any

from athenaeum.config_core import _env_number
from athenaeum.env_flags import env_bool


def resolve_retire(config: dict[str, Any] | None) -> bool:
    """Resolve the move-then-retire opt-out from yaml ``librarian.retire`` (athenaeum#259).

    The move-then-retire pass (issue athenaeum#261) moves non-contradictory raw
    auto-memory into the wiki and ``git rm``s it. It is DEFAULT-ON
    (owner-confirmed): only ``librarian.retire: false`` in ``athenaeum.yaml``
    turns it off, and the ``athenaeum run --no-retire`` CLI flag overrides to
    off at the call site. No seed in ``_DEFAULTS`` (issue athenaeum#231) — the default
    lives here in code so it stays reachable. Non-bool yaml values fall through
    to the default (on).

    This is a deliberate, kept-configurable default, not a candidate for
    removal: an operator debugging what the compile pass just wrote, or who
    is not yet confident in a fresh wiki and wants every compiled page's raw
    source to stay inspectable in the intake queue, sets this ``false`` to
    keep raw auto-memory around after it is compiled (nothing is moved into
    the wiki or ``git rm``'d). See
    [the upgrading guide's "I want to turn move-then-retire off"](../guides/upgrading.md)
    for the full worked example.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("retire")
            if isinstance(raw, bool):
                return raw
    return True


#: Default quiet window (seconds) the live-session guard waits, past a
#: scope's most recent transcript activity, before treating that scope's
#: owning session as closed (issue athenaeum#1728). 30 minutes.
DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS = 1800


def resolve_live_session_guard_enabled(config: dict[str, Any] | None) -> bool:
    """Resolve the move-then-retire live-session guard opt-out (issue athenaeum#1728).

    Resolved from ``librarian.live_session_guard`` in ``athenaeum.yaml``.

    The move-then-retire pass (issue athenaeum#261) must not retire a memory
    file while the Claude Code session that owns its scope is still live --
    doing so races a session that might still amend or contradict the fact
    on disk. This guard is DEFAULT-ON: only ``librarian.live_session_guard:
    false`` turns it off, and the ``athenaeum run --no-live-session-guard``
    CLI flag overrides to off at the call site. No seed in ``_DEFAULTS``
    (issue athenaeum#231) -- the default lives here in code so it stays
    reachable. Non-bool yaml values fall through to the default (on).

    This is a deliberate, kept-configurable default: it exists so an
    operator running athenaeum against a scope they KNOW has no live
    session owner (for example a one-off batch import with no Claude Code
    transcript ever written for that scope) can set this ``false`` to get
    the pre-athenaeum#1728 retire behaviour back and stop files piling up
    HELD for a session that will never close. Held files are always counted
    and named in the run summary and ``--dry-run`` report regardless.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("live_session_guard")
            if isinstance(raw, bool):
                return raw
    return True


def resolve_live_session_guard_quiet_window_seconds(
    config: dict[str, Any] | None,
) -> int:
    """Resolve the live-session guard's quiet window in seconds (issue athenaeum#1728)
    from ``librarian.live_session_guard_quiet_window_seconds``.

    A scope is treated as still live when one of its Claude Code transcripts
    (``<projects_root>/<scope>/*.jsonl``) was modified within this many
    seconds of "now" -- the fallback signal used when no session-end marker
    for the scope is newer than the candidate file (see
    :mod:`athenaeum.live_session_guard`). Defaults to
    :data:`DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS` (30 minutes).
    ``bool`` (an ``int`` subclass) and non-positive/non-int yaml values fall
    through to the default. No seed in ``_DEFAULTS`` (issue athenaeum#231).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("live_session_guard_quiet_window_seconds")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return DEFAULT_LIVE_SESSION_GUARD_QUIET_WINDOW_SECONDS


def resolve_push_after_run(config: dict[str, Any] | None) -> bool:
    """Resolve the post-run ``git push`` opt-in (issue athenaeum#284).

    Closes the move-then-retire recovery gap: a scheduled nightly ``athenaeum
    run`` commits locally but, without this opt-in, never pushes — so the
    git-only retired-raw recovery story only holds on the machine that ran
    the librarian. With ``librarian.push_after_run: true`` (or the
    ``athenaeum run --push`` CLI override), the librarian invokes ``git push``
    after a successful run that produced at least one commit, using the
    operator's ambient git credentials. Default OFF: no push without explicit
    opt-in, and athenaeum itself handles no tokens/secrets. No seed in
    ``_DEFAULTS`` (issue athenaeum#231). Non-bool yaml values fall through to off.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_after_run")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_push_remote(config: dict[str, Any] | None) -> str:
    """Resolve the post-run push remote from ``librarian.push_remote`` (athenaeum#284).

    Defaults to ``origin`` — the conventional name the knowledge repo's
    remote will carry on every operator we ship to. A non-string or empty
    yaml value falls through to the default.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_remote")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return "origin"


def resolve_push_branch(config: dict[str, Any] | None) -> str | None:
    """Resolve the post-run push branch from ``librarian.push_branch`` (athenaeum#284).

    Returns ``None`` when unset (the librarian will push the knowledge repo's
    current branch, which is what nightly schedulers expect). A non-string
    or empty yaml value also returns ``None``.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("push_branch")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def resolve_pull_before_run(config: dict[str, Any] | None) -> bool:
    """Resolve the pre-run ``git pull`` opt-in (issue athenaeum#399).

    Symmetric to :func:`resolve_push_after_run` (athenaeum#284): with
    ``librarian.pull_before_run: true`` (or the ``athenaeum run --pull`` CLI
    override), the librarian invokes ``git pull --ff-only --autostash`` on
    the knowledge repo BEFORE the run starts, so the run compiles against
    origin's latest instead of a possibly-stale local checkout. Default OFF:
    a fresh install must never side-effect an operator's git remote, and
    athenaeum itself handles no credentials — pulls (like pushes) rely
    entirely on the operator's ambient git auth (credential helper / SSH).

    There is no shipped nightly cron wrapper in this repo, so pull and push
    both stay independently opt-in via yaml/CLI rather than being bundled
    into an assumed scheduler script. An operator wanting full bidirectional
    sync sets both ``pull_before_run: true`` and ``push_after_run: true`` in
    ``athenaeum.yaml``. Non-bool yaml values fall through to the default
    (off).
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("pull_before_run")
            if isinstance(raw, bool):
                return raw
    return False


def resolve_delta_max_affected_clusters(config: dict[str, Any] | None) -> int:
    """Resolve the delta closure's affected-cluster cap (athenaeum#370 PR2, default 8).

    When the change-closure fixpoint pulls in MORE than this many clusters, the
    delta is no longer a small local update — the run falls back to a full
    whole-corpus compile (fallback trigger D2) rather than churning most of the
    corpus through the "delta" path. ``librarian.delta.max_affected_clusters``;
    ``bool`` and non-positive / non-int values fall through to the default.
    """
    default = 8
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            delta_cfg = cfg.get("delta")
            if isinstance(delta_cfg, dict):
                raw = delta_cfg.get("max_affected_clusters")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_delta_max_affected_members(config: dict[str, Any] | None) -> int:
    """Resolve the delta closure's pooled-member cap (athenaeum#370 PR2, default 200).

    Companion to :func:`resolve_delta_max_affected_clusters`: when the pool of
    files entering the delta re-cluster exceeds this many members, fall back to
    a full compile (fallback trigger D2). Bounds the worst-case
    re-cluster cost so a pathological closure can never do MORE work than a full
    run. ``librarian.delta.max_affected_members``; ``bool`` and non-positive /
    non-int values fall through to the default.
    """
    default = 200
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            delta_cfg = cfg.get("delta")
            if isinstance(delta_cfg, dict):
                raw = delta_cfg.get("max_affected_members")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_full_compile_every_days(config: dict[str, Any] | None) -> int:
    """Resolve the periodic whole-corpus reconciliation cadence (issue athenaeum#463,
    default 7 days) from ``librarian.full_compile_every_days``.

    The live-client delta path (athenaeum#463) is a corpus-consistency optimization
    over the auto-memory C2-C4 compile; this cadence is its backstop. When the
    last successful whole-corpus compile (:func:`athenaeum.librarian.
    _load_full_compile_stamp`) is at least this many days old — or there has
    never been one — the next run forces a whole-corpus compile regardless of
    the delta gate, re-entering any TTL-decayed auto-suppressions and
    resolving drift a delta pass could not see. Note this key lives directly
    under ``librarian``, NOT under ``librarian.delta`` (it also bounds the
    non-live delta path indirectly via the stamp, but is a run-cadence
    setting, not a delta-mechanism setting). ``bool`` and non-positive /
    non-int values fall through to the default.
    """
    default = 7
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("full_compile_every_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return default


# ---------------------------------------------------------------------------
# Reasoning-tier triggers (issue athenaeum#909): configurable backlog-depth,
# elapsed-interval, and nightly-backstop knobs consumed by
# :mod:`athenaeum.reasoning_triggers`'s pure evaluator. Every resolver here
# copies :func:`resolve_full_compile_every_days`'s exact int/bool/positive-int
# guard shape. Deliberately NOT seeded into ``_DEFAULTS`` (see the NOTE at
# ``_DEFAULTS``'s definition above) — each trigger's "disabled" state (``None``,
# not a magic sentinel int) is only representable when the key is absent, and
# seeding a default here would make "operator explicitly configured this"
# indistinguishable from "unset".
# ---------------------------------------------------------------------------


def resolve_reasoning_trigger_backlog_files(config: dict[str, Any] | None) -> int | None:
    """Resolve the backlog-depth-by-file-count trigger threshold (issue athenaeum#909)
    from ``librarian.reasoning_triggers.backlog_files``.

    When the pending-reasoning raw-intake backlog (:func:`athenaeum.intake.
    discover_raw_files`) reaches or exceeds this many files, the backlog-depth
    trigger fires (see :mod:`athenaeum.reasoning_triggers`). ``None`` (the
    default — key unset) DISABLES this trigger entirely; it never fires on
    file count. ``bool`` and non-positive / non-int values fall through to
    disabled, same as an unset key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("backlog_files")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_backlog_bytes(config: dict[str, Any] | None) -> int | None:
    """Resolve the backlog-depth-by-byte-count trigger threshold (issue athenaeum#909)
    from ``librarian.reasoning_triggers.backlog_bytes``.

    ``M bytes`` is the LITERAL on-disk size of pending raw intake (sum of
    :func:`athenaeum.intake.discover_raw_files`'s files' ``stat().st_size``,
    via :func:`athenaeum.intake.discover_raw_backlog_bytes`) — not a cost or
    token estimate. When the backlog reaches or exceeds this many bytes, the
    backlog-depth trigger fires (see :mod:`athenaeum.reasoning_triggers`).
    ``None`` (the default — key unset) DISABLES this trigger entirely.
    ``bool`` and non-positive / non-int values fall through to disabled, same
    as an unset key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("backlog_bytes")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_interval_hours(config: dict[str, Any] | None) -> int | None:
    """Resolve the elapsed-interval trigger threshold in hours (issue athenaeum#909)
    from ``librarian.reasoning_triggers.interval_hours``.

    When at least this many hours have elapsed since the last completed
    triggered reasoning run (see :mod:`athenaeum.reasoning_triggers` and the
    reasoning-trigger last-run stamp), the interval trigger fires regardless
    of backlog depth — so a quiet night still gets a bounded, incremental
    look rather than going dark until the nightly backstop. ``None`` (the
    default — key unset) DISABLES this trigger entirely. ``bool`` and
    non-positive / non-int values fall through to disabled, same as an unset
    key.
    """
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("interval_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return None


def resolve_reasoning_trigger_nightly_backstop_hours(
    config: dict[str, Any] | None,
) -> int:
    """Resolve the nightly-backstop trigger threshold in hours (issue athenaeum#909,
    default 24) from ``librarian.reasoning_triggers.nightly_backstop_hours``.

    Unlike the other three reasoning triggers, the backstop is always ON —
    tying reasoning to a single nightly window is exactly the failure mode
    athenaeum#909 removes (a bad night goes invisible for 24h). The backstop fires
    when at least this many hours have elapsed since the last completed
    triggered reasoning run AND no other trigger fired this evaluation (see
    :mod:`athenaeum.reasoning_triggers`) — it is the demoted fallback, not the
    primary path. ``bool`` and non-positive / non-int values fall through to
    the default.
    """
    default = 24
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            triggers_cfg = cfg.get("reasoning_triggers")
            if isinstance(triggers_cfg, dict):
                raw = triggers_cfg.get("nightly_backstop_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


# ---------------------------------------------------------------------------
# Operator quiesce sentinel (issue athenaeum#1898): the config half of
# `athenaeum quiesce` / :mod:`athenaeum.quiesce`. One knob — the ceiling a
# `--for` request may not exceed — so a crashed or forgotten corpus-write
# lane can never pause the `--if-triggered` scheduler indefinitely by
# minting an enormous duration. Everything else the sentinel needs
# (holder/reason/created_at/expires_at) is supplied per-invocation on the
# CLI, not configured here.
# ---------------------------------------------------------------------------


def resolve_quiesce_max_hours(config: dict[str, Any] | None) -> int:
    """Resolve the quiesce sentinel's maximum ``--for`` duration in hours
    (issue athenaeum#1898, default 6) from ``librarian.quiesce.max_hours``.

    ``athenaeum quiesce --for <duration>`` (:mod:`athenaeum.quiesce`) rejects
    a request whose duration exceeds this many hours — see
    :func:`athenaeum.quiesce.write_quiesce`, which raises
    ``athenaeum.quiesce.QuiesceDurationExceeded`` rather than silently
    clamping. Like :func:`resolve_reasoning_trigger_nightly_backstop_hours`,
    this resolver is always ON — there is no "unset means unlimited" escape
    hatch, because an unbounded quiesce window would let one crashed lane's
    forgotten sentinel silently pause the scheduler forever, exactly the
    ``launchctl bootout`` fragility issue athenaeum#1898 replaces. ``bool``
    and non-positive / non-int values fall through to the default.
    """
    default = 6
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            quiesce_cfg = cfg.get("quiesce")
            if isinstance(quiesce_cfg, dict):
                raw = quiesce_cfg.get("max_hours")
                if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                    return raw
    return default


def resolve_drain_warn_days(config: dict[str, Any] | None) -> int:
    """Resolve the backlog-drain ETA warning threshold in days (issue athenaeum#470,
    default 3) from ``librarian.drain_warn_days``.

    At the end of any run that leaves raw intake undrained (and in ``athenaeum
    status``), the backlog-drain advisor (:func:`athenaeum.drain_advisor.build_advisory`)
    projects time-to-drain from observed throughput and emits a WARNING — naming
    the one-command ``athenaeum drain`` remedy — only when that projection
    EXCEEDS this many days. Below the threshold the run stays silent. Lives
    directly under ``librarian`` (a run-cadence advisory, not a delta/merge
    knob). ``bool`` and non-positive / non-int values fall through to the
    default.
    """
    default = 3
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("drain_warn_days")
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return default


def resolve_pre_entity_runtime_share(config: dict[str, Any] | None) -> float:
    """Resolve ``librarian.pre_entity_runtime_share`` (default ``0.3``).

    The most of ``max_runtime`` that the phases ahead of the entity tier (the
    shape-rule and field-correction passes, and the opted-in name-collision
    auto-merge) may spend TOGETHER, counted from the moment the run deadline
    starts.
    Their own shares (``librarian.shape_rules.runtime_share``,
    ``librarian.corrections.runtime_share``) still apply, but neither can run
    past this limit, so the entity tier always starts with most of the run
    left whatever those shares are set to. An ``ingest`` that found no new
    or changed raw file has nothing to compile and is not held to it.

    Only ``0 < share < 1`` is usable; anything else (a bool, a non-number, a
    value outside the range) resolves to the default, because there is no
    setting under which compiling the backlog may be starved.
    """
    default = 0.3
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("pre_entity_runtime_share")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0.0 < raw < 1.0:
                return float(raw)
    return default


def resolve_maintenance_scan_interval_hours(config: dict[str, Any] | None) -> float:
    """Resolve ``librarian.maintenance_scan_interval_hours`` (default ``24``).

    How often a triggered ``ingest`` tick re-runs each proposal-only
    maintenance scan (name collisions, qualified names, wiki dedup, signal
    mining with its dimension proposals, tier-movement proposals). A tick
    skips a scan that already ran within this many hours, and records the skip
    in the run summary. Page recompile follows the same interval on a tick,
    though it is not proposal-only. The nightly ``run`` is not affected: it
    runs every scan. ``0`` or a negative number turns the skip off, so every tick runs
    every scan; a bool or a non-number resolves to the default.
    """
    default = 24.0
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("maintenance_scan_interval_hours")
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                return float(raw) if raw > 0 else 0.0
    return default


def resolve_lock_timeout(config: dict[str, Any] | None, *, default: float = 0.0) -> float:
    """Resolve the default run-lock wait (seconds) from env > yaml > 0 (athenaeum#309).

    The single-machine run lock (:mod:`athenaeum.storage.runlock`) fails fast by default
    when another ``athenaeum run`` (or other mutating command) already holds
    ``<knowledge_root>/.athenaeum.lock``. Operators who prefer a mutating
    command to WAIT rather than exit — e.g. a manual run overlapping the nightly
    cron — can set a default block window::

        librarian:
          lock_timeout: 300   # seconds; 0 = fail-fast (default)

    Precedence: ``ATHENAEUM_LOCK_TIMEOUT`` env, then ``librarian.lock_timeout``
    yaml, then the command's own default (``0``, fail-fast, except for
    ``athenaeum run``, which waits 3600 seconds; athenaeum#3362). An explicit
    ``0`` in env or yaml is honoured as fail-fast. The per-command ``--wait``
    flag overrides this.
    No seed in ``_DEFAULTS`` (athenaeum#231) so the code default stays reachable. ``bool``
    and non-numeric values fall through to the command's default (3600 for
    ``athenaeum run``, otherwise 0); a negative value means fail-fast (0).
    """
    # Issue athenaeum#528: malformed env now WARNs + falls back (was a silent hard-zero).
    value = _env_number("ATHENAEUM_LOCK_TIMEOUT", float)
    if value is not None:
        return value if value > 0 else 0.0
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_timeout")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else 0.0
    return default


def resolve_heartbeat_interval(config: dict[str, Any] | None) -> float:
    """Resolve the progress-heartbeat emit interval (seconds) (athenaeum#398).

    The dark-zone phases (the entity phase, issue athenaeum#800; T3 merge; C4
    contradiction detection; the athenaeum#290 wiki-dedup pass; the athenaeum#188
    re-resolve pass) emit a periodic ``librarian-heartbeat`` progress line via
    :class:`athenaeum.progress.PhaseHeartbeat`
    so a stall in one of these phases is visible in the log and detectable by
    a watchdog. This resolves how often (in seconds) a slow/wedged phase
    emits a tick::

        librarian:
          heartbeat_interval: 60   # seconds; <= 0 = emit every tick

    Precedence: ``ATHENAEUM_HEARTBEAT_INTERVAL`` env, then
    ``librarian.heartbeat_interval`` yaml, then ``60.0`` (default). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    means "emit every tick" and returns ``0.0`` (NOT the default — 0 is a
    valid, distinct configuration, unlike ``resolve_lock_timeout``'s
    fail-fast collapse).
    """
    default = 60.0
    # Issue athenaeum#528: malformed env now WARNs + falls back to yaml/default (was a
    # silent return-default that skipped yaml).
    value = _env_number("ATHENAEUM_HEARTBEAT_INTERVAL", float)
    if value is not None:
        return value if value > 0 else 0.0
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("heartbeat_interval")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else 0.0
    return default


def resolve_lock_break_stale_after(config: dict[str, Any] | None) -> float | None:
    """Resolve the age at which a stale run-lock heartbeat is reported (athenaeum#397, default 6h).

    A contended :meth:`~athenaeum.storage.runlock.RunLock.acquire` that finds the
    holder alive but its heartbeat older than this many seconds logs a warning
    that the holder is asleep, stopped or hung, and names ``--force``. It does
    not break the lock. Despite its name, this setting no longer breaks
    anything: a laptop that slept longer than the threshold looks exactly like a
    hung run, and that run goes on writing when the laptop wakes. Only
    ``--force`` breaks the lock of a process that is still alive::

        librarian:
          lock_break_stale_after: 21600   # seconds; <= 0 disables the warning

    Precedence: ``ATHENAEUM_LOCK_BREAK_STALE_AFTER`` env, then
    ``librarian.lock_break_stale_after`` yaml, then ``21600.0`` (6h). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    disables this warning entirely (returns ``None``).
    """
    default = 21600.0
    # Issue athenaeum#528: malformed env now WARNs + falls back (was silent return-default).
    value = _env_number("ATHENAEUM_LOCK_BREAK_STALE_AFTER", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_break_stale_after")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


def resolve_lock_warn_stale_after(config: dict[str, Any] | None) -> float | None:
    """Resolve the loud-warning staleness threshold in seconds (athenaeum#397, default 2h).

    A contended :meth:`~athenaeum.storage.runlock.RunLock.acquire` logs a prominent
    "likely wedged" warning naming the holder once its heartbeat age exceeds
    this many seconds — independent of (and typically lower than)
    ``lock_break_stale_after``, whose warning replaces this one past its own
    threshold. Neither breaks the lock::

        librarian:
          lock_warn_stale_after: 7200   # seconds; <= 0 disables the warning

    Precedence: ``ATHENAEUM_LOCK_WARN_STALE_AFTER`` env, then
    ``librarian.lock_warn_stale_after`` yaml, then ``7200.0`` (2h). ``bool``
    and non-numeric values fall through to the default. A value ``<= 0``
    disables the warning entirely (returns ``None``).
    """
    default = 7200.0
    # Issue athenaeum#528: malformed env now WARNs + falls back (was silent return-default).
    value = _env_number("ATHENAEUM_LOCK_WARN_STALE_AFTER", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_warn_stale_after")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


def resolve_lock_heartbeat_interval(config: dict[str, Any] | None) -> float:
    """Resolve the run lock's guaranteed background bump interval (athenaeum#1271, default 30s).

    :class:`athenaeum.storage.runlock.RunLock` starts a daemon thread the moment a
    lock is acquired that refreshes the lockfile's ``heartbeat`` line every
    this-many seconds, independent of whatever the caller's own run loop is
    doing — see that module's "Staleness contract" docstring section for the
    full reasoning (this closes the gap where the ONLY bumps came from
    caller-driven phase/file-boundary ticks, which could go tens of minutes
    between bumps on one long phase even while fully healthy)::

        librarian:
          lock_heartbeat_interval: 30   # seconds

    Precedence: ``ATHENAEUM_LOCK_HEARTBEAT_INTERVAL`` env, then
    ``librarian.lock_heartbeat_interval`` yaml, then ``30.0`` — matching
    :data:`athenaeum.storage.runlock.HEARTBEAT_INTERVAL_SECONDS`, duplicated here as a
    literal rather than imported (this module stays L2 and does not import
    ``athenaeum.storage.runlock`` at module or function scope, mirroring how
    ``resolve_lock_break_stale_after``/``resolve_lock_warn_stale_after`` above
    hardcode their own defaults instead of reaching into ``runlock``). ``bool``
    and non-numeric values fall through to the default. Unlike
    ``lock_break_stale_after``/``lock_warn_stale_after`` there is no
    ``<= 0``-disables convention here — a non-positive value falls back to
    the default instead, so a stray ``0`` in config can never silently turn
    the heartbeat thread off (a live lock should always get one).
    """
    default = 30.0
    value = _env_number("ATHENAEUM_LOCK_HEARTBEAT_INTERVAL", float)
    if value is not None:
        return value if value > 0 else default
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("lock_heartbeat_interval")
            if raw is None or isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else default
    return default


#: Default pending-batch raw-file lease, in seconds (issue athenaeum#1143).
#:
#: 72h. Shorter than the Batch API's 29-day result retention, so a
#: still-collectible batch is always preferred over re-claiming its raw files.
#: Longer than the API's 24h processing ceiling, so a slow batch is not
#: abandoned mid-flight and its intake re-submitted at full price alongside it.
DEFAULT_BATCH_LEASE_SECONDS = 259200.0


def resolve_batch_lease_seconds(config: dict[str, Any] | None) -> float | None:
    """Resolve the pending-batch raw-file lease in seconds (athenaeum#1143, default 72h).

    :func:`athenaeum.batch_state.record_handle` leases the raw files a
    submitted-but-uncollected batch was built from for this many seconds, and
    the entity-phase claim loop skips a leased file until the lease expires —
    so a submit-and-exit run cannot have its own intake rediscovered and
    re-submitted, at full price, by the next run::

        librarian:
          batch_lease_seconds: 259200   # seconds; <= 0 disables leasing

    Precedence: ``ATHENAEUM_BATCH_LEASE_SECONDS`` env, then
    ``librarian.batch_lease_seconds`` yaml, then
    :data:`DEFAULT_BATCH_LEASE_SECONDS` (72h). ``bool`` and non-numeric values
    fall through to the default. A value ``<= 0`` disables leasing entirely
    (returns ``None``) — the explicit operator opt-out, matching the
    ``max_runtime`` escape-hatch convention and mirroring
    :func:`resolve_lock_break_stale_after`'s shape exactly.
    """
    default = DEFAULT_BATCH_LEASE_SECONDS
    value = _env_number("ATHENAEUM_BATCH_LEASE_SECONDS", float)
    if value is not None:
        return value if value > 0 else None
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("batch_lease_seconds")
            if raw is None:
                return default
            if isinstance(raw, bool):
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError):
                return default
            return value if value > 0 else None
    return default


#: Failed attempts on one pending batch before it is raised (athenaeum#4189).
DEFAULT_BATCH_FAILURE_REPORT_AFTER = 5


def resolve_batch_failure_report_after(config: dict[str, Any] | None) -> int:
    """Failed attempts on one batch before the run reports it (athenaeum#4189).

    At that count the run summary names the batch. A batch with that many
    failures about itself, the first at least three days ago, is retired, so its
    files are classified again. Files whose requests failed that many times
    in a row without counting against them are reported as needing a person
    (athenaeum#4222)::

        librarian:
          batch_failure_report_after: 5

    Precedence: ``ATHENAEUM_BATCH_FAILURE_REPORT_AFTER`` env, then
    ``librarian.batch_failure_report_after`` yaml, then
    :data:`DEFAULT_BATCH_FAILURE_REPORT_AFTER` (5). ``bool``, non-numeric and
    ``<= 0`` values fall through to the default.
    """
    value = _env_number("ATHENAEUM_BATCH_FAILURE_REPORT_AFTER", int)
    if value is None and isinstance(config, dict):
        cfg = config.get("librarian")
        raw = cfg.get("batch_failure_report_after") if isinstance(cfg, dict) else None
        if not isinstance(raw, bool):
            try:
                value = int(raw) if raw is not None else None
            except (TypeError, ValueError):
                value = None
    if value is None or value <= 0:
        return DEFAULT_BATCH_FAILURE_REPORT_AFTER
    return value


#: Run-level API call cap (``librarian.max_api_calls``).
DEFAULT_LIBRARIAN_MAX_API_CALLS = 800
#: Per-run intake batch size (``librarian.max_files``).
DEFAULT_LIBRARIAN_MAX_FILES = 50


def _resolve_librarian_budget(
    config: dict[str, object] | None, key: str, env_name: str, default: int
) -> int:
    env = os.environ.get(env_name)
    if env is not None:
        try:
            value = int(env)
            if value >= 0:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get(key)
            # bool is an int subclass: ``yes`` in yaml must not become a cap of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return default


def resolve_max_api_calls(config: dict[str, object] | None = None) -> int:
    """Resolve ``librarian.max_api_calls`` -- the run-level API call cap.

    A run stops starting new work once it has made this many API calls, and the
    rest of the intake waits for the next run. The ``--max-api-calls`` flag, where
    a command offers it, wins over this setting. Negative, non-numeric and boolean
    values fall back to the default.

    Precedence: environment variable ``ATHENAEUM_MAX_API_CALLS`` > yaml
    ``librarian.max_api_calls`` > code default (``800``).
    """
    return _resolve_librarian_budget(
        config, "max_api_calls", "ATHENAEUM_MAX_API_CALLS", DEFAULT_LIBRARIAN_MAX_API_CALLS
    )


def resolve_max_files(config: dict[str, object] | None = None) -> int:
    """Resolve ``librarian.max_files`` -- the per-run intake batch size.

    A run stops after processing this many files; the rest wait for the next
    run. The ``--max-files`` flag, where a command offers it, wins over this
    setting. Negative, non-numeric and boolean values fall back to the default.

    Precedence: environment variable ``ATHENAEUM_MAX_FILES`` > yaml
    ``librarian.max_files`` > code default (``50``).
    """
    return _resolve_librarian_budget(
        config, "max_files", "ATHENAEUM_MAX_FILES", DEFAULT_LIBRARIAN_MAX_FILES
    )


def resolve_batch_mode(config: dict[str, object] | None = None) -> bool:
    """Resolve ``librarian.batch_mode`` -- submit LLM calls through the Batch API.

    Off by default. The ``--batch-mode`` flag, where a command offers it, wins
    over this setting. An unrecognised environment value is logged and ignored,
    and a non-boolean yaml value reads as off.

    Precedence: environment variable ``ATHENAEUM_BATCH_MODE`` > yaml
    ``librarian.batch_mode`` > code default (off).
    """
    env_value = env_bool("ATHENAEUM_BATCH_MODE", None)
    if env_value is not None:
        return env_value
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("batch_mode")
            if isinstance(raw, bool):
                return raw
    return False
