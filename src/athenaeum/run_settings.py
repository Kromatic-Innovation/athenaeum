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
errors. :mod:`athenaeum.config` imports those names back, so
``from athenaeum.config import resolve_lock_timeout`` keeps working.

The ``librarian_*`` and ``session_end_*`` getters, their defaults and the batchable
knobs came from :mod:`athenaeum.librarian` (athenaeum#3350); import them from here,
``config`` does not offer them.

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


# Run-level API call budget.
# Raised 200 -> 800 (issue athenaeum#220): the 2026-06-11 nightly observed 404 calls
# hit the 200 cap with intake remaining — now that the athenaeum#187 confirmation
# pass runs at full coverage, a busy night legitimately needs more than 200
# calls, and the budget-tripped run stopped early while reporting success.
# The cap is a ceiling, not a target: quiet runs never approach it and pay
# nothing extra. Operators can override via `librarian.max_api_calls`
# (yaml), `ATHENAEUM_MAX_API_CALLS` (env), or `--max-api-calls` (CLI flag,
# wins over both).
# The budget is run-level: one TokenUsage is created at run start and
# threaded through the cluster/merge/reresolve phases, so their API spend
# counts against the cap. The entity-tier loop is the enforcement point —
# it is the last phase, so it defers remaining intake when the budget is
# spent. The merge-phase resolver additionally has its own per-run cap
# (`contradiction.resolve_max_per_run`). The default is
# `athenaeum.config.DEFAULT_LIBRARIAN_MAX_API_CALLS`, read through
# `athenaeum.config.resolve_max_api_calls`.

# Per-run intake batch size (issue athenaeum#232). Precedence: `--max-files` (CLI
# flag, wins) > `ATHENAEUM_MAX_FILES` (env) > `librarian.max_files` (yaml)
# > this default. Resolved by `librarian_max_files()` below.
DEFAULT_MAX_FILES = DEFAULT_LIBRARIAN_MAX_FILES

# Run-level wall-clock deadline in seconds (issue athenaeum#396). Budget caps
# (`--max-files` / `--max-api-calls`) bound how MUCH a run does, but nothing
# bounded how LONG it ran: a post-checkpoint phase that stopped making
# progress (the athenaeum#396 incident: a hung `claude -p` merge subprocess) ran ~15h
# holding the run-lock until externally killed. The nightly run's ~1h cap
# came from an external `timeout` wrapper, not athenaeum itself, so any
# un-wrapped run (a manual backlog drain) was unbounded. This default gives
# every run an INTERNAL deadline of roughly the nightly external cap so a
# manual/un-wrapped run is bounded by default. Precedence: `--max-runtime`
# (CLI flag, wins) > `ATHENAEUM_MAX_RUNTIME` (env) > `librarian.max_runtime`
# (yaml) > this default. Resolved by `librarian_max_runtime()` below. A
# resolved value <= 0 disables the deadline (explicit opt-out escape hatch).
DEFAULT_MAX_RUNTIME = 3600  # 1 hour

# SessionEnd path outer kill timeout + inner-runtime derivation (issue
# athenaeum#896). A SessionEnd wrapper that invokes ``athenaeum session-end``
# (the deployment's own hook script, not shipped here) may kill the process
# externally after ``KNOWLEDGE_REBUILD_TIMEOUT`` seconds
# (``timeout --signal=TERM``). Before this issue, ``cmd_session_end`` passed
# no ``max_runtime``, so the INNER deadline resolved to ``DEFAULT_MAX_RUNTIME``
# (3600s) — four times the wrapper's 900s outer default — so the
# graceful-stop path (partial-progress commit, issue athenaeum#337/athenaeum#396) could
# never win the race: every budget-tripped SessionEnd run was externally
# SIGTERM'd instead of exiting cleanly through ``_stop_on_deadline``.
#
# ``KNOWLEDGE_REBUILD_TIMEOUT`` is read by BOTH sides — such a wrapper
# script and :func:`session_end_outer_timeout` below — so the env var IS the
# single definition: set it once and both the external kill and this
# derivation move together. Documented in ``docs/reference/environment.md``.
DEFAULT_SESSION_END_OUTER_TIMEOUT = 900  # matches the wrapper's REBUILD_TIMEOUT default

# Slack subtracted from the outer timeout to get the inner deadline: time
# reserved for the graceful-stop commit itself (``git_snapshot``, deferred
# manifest write) plus the CLI's own startup/lock-acquire overhead to
# complete AFTER the inner deadline trips but BEFORE the outer kill would
# land. 120s comfortably covers both on the small, session-scoped diffs this
# path handles. Precedence: ``ATHENAEUM_SESSION_END_RUNTIME_MARGIN`` (env) >
# ``librarian.session_end_runtime_margin`` (yaml) > this default. Resolved
# by :func:`session_end_runtime_margin` below.
DEFAULT_SESSION_END_RUNTIME_MARGIN = 120

# Per-run caps ``cmd_session_end`` passes explicitly (issue athenaeum#896) instead of
# falling through to the nightly-run defaults (``DEFAULT_MAX_FILES`` = 50,
# ``DEFAULT_LIBRARIAN_MAX_API_CALLS`` = 800). SessionEnd is INCREMENTAL and
# SESSION-scoped (``session=`` narrows ``ingest``'s new/changed detection to
# one ``originSessionId``) — a single session's raw intake is a handful of
# files, not a whole night's backlog, so the nightly-sized windows are far
# more headroom than this path ever needs and would let a runaway run spend
# most of the (now much shorter, athenaeum#896) inner deadline before either cap
# bites. Kept conservative: generous enough for a genuinely busy session,
# small enough that the caps — not just the deadline — bound a runaway run.
SESSION_END_MAX_FILES = 20
SESSION_END_MAX_API_CALLS = 100

# Fraction of ``max_runtime`` the ENTITY phase may spend claiming new files
# (issue athenaeum#440). ``run_deadline`` is a single run-level budget shared by every
# phase, and the entity loop only stops when that WHOLE budget is gone — so a
# slow entity phase starves everything downstream of it. Measured on the live
# corpus: entity consumed 3690s of a 3944s window (93.6%), and the C4
# contradiction detector — which runs after it — got 0 seconds on every one of
# 10+ consecutive nights. Reserving a tail makes the downstream phases'
# budget structural instead of "whatever entity happens to leave": the entity
# loop stops CLAIMING new files once ``share * max_runtime`` is spent, defers
# the rest (resumable, exactly like the athenaeum#220 budget trip), and lets the run
# fall through to the auto-memory / C2-C4 block.
#
# NOTE the granularity: the check sits at the per-file boundary, so a file
# already started may overrun the share by its own duration. This bounds when
# the phase stops TAKING work, not when it stops working.
#
# Precedence: ``ATHENAEUM_ENTITY_RUNTIME_SHARE`` (env) >
# ``librarian.entity_runtime_share`` (yaml) > this default. A resolved value
# outside ``0 < share < 1`` disables the reserve entirely (entity may use the
# whole window) — the explicit opt-out that restores pre-athenaeum#440 behaviour.
DEFAULT_ENTITY_RUNTIME_SHARE = 0.6

# Fraction of ``max_runtime`` the wiki-dedup pass may spend, measured from the
# START of that phase (its own budget, not the run's). The pass is diagnostic
# and its pair backlog can be far larger than one night, so without its own
# limit it consumed the whole run deadline and starved the entity and
# auto-memory phases. 0.25 keeps it well inside the entity phase's own share
# (``DEFAULT_ENTITY_RUNTIME_SHARE``, 0.6 of ``max_runtime`` from run start), so
# those phases still start. Precedence: ``ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE``
# (env) > ``librarian.wiki_dedup_runtime_share`` (yaml) > this default. A
# numeric value outside ``0 < share < 1`` means no phase limit (dedup is
# bounded only by the run deadline, the behaviour before athenaeum#4135).
DEFAULT_WIKI_DEDUP_RUNTIME_SHARE = 0.25

# Consecutive-failure count at which a raw file is treated as stuck (skipped +
# surfaced) rather than retried again. Resolved via
# :func:`librarian_stuck_file_threshold` (env > yaml > this default).
DEFAULT_STUCK_FILE_THRESHOLD = 3

# Issue athenaeum#1185: base backoff window (seconds) BETWEEN a raw file's
# consecutive failures, BEFORE it crosses DEFAULT_STUCK_FILE_THRESHOLD and
# becomes permanently stuck. Resolved via
# :func:`librarian_stuck_file_backoff_base_seconds` (env > yaml > this
# default). The window for a file's Nth consecutive failure is
# ``base_seconds * 2 ** (N - 1)`` (exponential, doubling each failure) --
# see ``run_bookkeeping._stuck_backoff_seconds``. 3600 (1 hour) is deliberately LONGER than
# the ~30-minute run cadence, so a file's 2nd attempt is not simply "the
# very next scheduled run" (which would be no backoff at all in practice) --
# it genuinely skips at least one run, spacing the (still-bounded, still
# exactly DEFAULT_STUCK_FILE_THRESHOLD-many) attempts before quarantine
# across a wider window instead of three consecutive cadence ticks.
DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS = 3600

# Consecutive-bound-violation count at which a raw file is quarantined.
# Resolved via :func:`librarian_quarantine_threshold` (env > yaml > this
# default). Deliberately lower than DEFAULT_STUCK_FILE_THRESHOLD (issue
# athenaeum#898 AC 3 calls for a default of 2): a bound violation is a resource
# fact the run already measured directly, not an inferred-from-an-exception
# failure, so it warrants a shorter leash before the file is pulled from the
# discovery set entirely.
DEFAULT_QUARANTINE_THRESHOLD = 2

# Issue athenaeum#1177 (AC2): consecutive-zero-yield count at which the ALERT
# (distinct from the per-trip WARNING logged under librarian.ZERO_YIELD_PREFIX,
# which fires every zero-yield run regardless of streak length) escalates.
# Resolved via :func:`librarian_zero_yield_alert_threshold` (env > yaml >
# this default), mirroring DEFAULT_STUCK_FILE_THRESHOLD /
# DEFAULT_QUARANTINE_THRESHOLD's precedence exactly. At the observed ~40
# librarian runs/day, a default of 3 alerts within roughly two hours of
# zero-yield runs starting — the four-day silent incident this issue exists
# to prevent a recurrence of is ~160 runs; 3 is nowhere near that.
DEFAULT_ZERO_YIELD_ALERT_THRESHOLD = 3

# Consecutive-same-reason push failures at which the ALERT fires. 3 mirrors
# DEFAULT_STUCK_FILE_THRESHOLD / DEFAULT_ZERO_YIELD_ALERT_THRESHOLD's own
# default exactly: `push_after_run` is opt-in and typically runs once per
# nightly librarian invocation, so 3 consecutive same-reason failures means
# an operator is alerted within ~3 nightly cycles of a persistent problem
# (a real misconfiguration or a hard limit like GH001) rather than after the
# four-day / ~120-run silence the motivating incident actually ran to.
# Resolved via :func:`librarian_push_failure_alert_threshold` (env override
# only -- see that function's docstring for why `config` is not threaded
# through `librarian.git_push`).
DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD = 3


def librarian_max_api_calls(config: dict[str, object] | None = None) -> int:
    """Resolve the run-level API call cap from env > config > default.

    Issue athenaeum#220. Environment override wins over the YAML setting so an
    operator can bump the cap on a single run without editing config.
    Negative or non-numeric values fall back to
    :data:`~athenaeum.config.DEFAULT_LIBRARIAN_MAX_API_CALLS`. Mirrors
    :func:`athenaeum.resolutions.resolve_max_per_run`.
    """
    return resolve_max_api_calls(config)


def librarian_max_files(config: dict[str, object] | None = None) -> int:
    """Resolve the per-run intake batch size from env > config > default.

    Issue athenaeum#232. Mirrors :func:`librarian_max_api_calls` (athenaeum#220): the
    environment override wins over the YAML setting so a cron deployment
    can tune the window on a single run without editing config or the
    crontab command line. Negative or non-numeric values fall back to
    :data:`DEFAULT_MAX_FILES`.
    """
    return resolve_max_files(config)


def librarian_max_runtime(config: dict[str, object] | None = None) -> int:
    """Resolve the run-level wall-clock deadline (seconds) from env > config > default.

    Issue athenaeum#396. Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_MAX_RUNTIME`` env override wins over the YAML
    ``librarian.max_runtime`` key so a cron deployment can tune the deadline
    on a single run without editing config. The ``--max-runtime`` CLI flag
    (resolved by the caller) wins over both. Non-numeric values fall back to
    :data:`DEFAULT_MAX_RUNTIME`. Unlike the budget resolvers a non-positive
    value is a VALID explicit choice — it disables the deadline entirely
    (the escape hatch for an operator who wants an unbounded run) — so it is
    returned verbatim rather than clamped to the default.
    """
    env = os.environ.get("ATHENAEUM_MAX_RUNTIME")
    if env is not None:
        try:
            return int(env)
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("max_runtime")
            # bool is an int subclass — `max_runtime: yes` in yaml must not
            # silently become a 1-second deadline.
            if isinstance(raw, int) and not isinstance(raw, bool):
                return raw
    return DEFAULT_MAX_RUNTIME


def session_end_outer_timeout(config: dict[str, object] | None = None) -> int:
    """Resolve the SessionEnd wrapper's OUTER kill timeout (issue athenaeum#896).

    Reads ``KNOWLEDGE_REBUILD_TIMEOUT`` — the SAME env var, with the SAME
    900s default, that a deployment's SessionEnd wrapper script (not shipped
    in this repository) reads for its own
    ``timeout --signal=TERM "$REBUILD_TIMEOUT"`` wrap. That shared env var —
    not a constant duplicated in two places — is the "single definition both
    the wrapper and the derivation read": set it once and both the external
    kill and :func:`session_end_max_runtime` below move together.

    ``config`` is accepted for signature parity with the other
    ``librarian_*``/``session_end_*`` resolvers but is currently unused — the
    outer timeout has no YAML key, only the env var the wrapper also reads.
    A non-numeric env value falls back to
    :data:`DEFAULT_SESSION_END_OUTER_TIMEOUT`.
    """
    del config  # unused — see docstring
    env = os.environ.get("KNOWLEDGE_REBUILD_TIMEOUT")
    if env is not None:
        try:
            return int(env)
        except (TypeError, ValueError):
            pass
    return DEFAULT_SESSION_END_OUTER_TIMEOUT


def session_end_runtime_margin(config: dict[str, object] | None = None) -> int:
    """Resolve the margin subtracted from the outer timeout (issue athenaeum#896).

    Precedence mirrors the other resolvers:
    ``ATHENAEUM_SESSION_END_RUNTIME_MARGIN`` (env) >
    ``librarian.session_end_runtime_margin`` (yaml) >
    :data:`DEFAULT_SESSION_END_RUNTIME_MARGIN`. A negative or non-numeric
    value is rejected (falls through to the next source) — unlike
    ``max_runtime`` itself, a negative margin has no valid meaning here.
    """
    env = os.environ.get("ATHENAEUM_SESSION_END_RUNTIME_MARGIN")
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
            raw = cfg.get("session_end_runtime_margin")
            # bool is an int subclass — `session_end_runtime_margin: yes` in
            # yaml must not silently become a 1-second margin.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return DEFAULT_SESSION_END_RUNTIME_MARGIN


def session_end_max_runtime(config: dict[str, object] | None = None) -> int:
    """Derive SessionEnd's INNER ``max_runtime`` from the OUTER kill timeout.

    Issue athenaeum#896: before this, ``cmd_session_end`` passed no ``max_runtime``,
    so the inner deadline fell through to :data:`DEFAULT_MAX_RUNTIME` (3600s)
    — four times the wrapper's 900s outer default — so the graceful-stop
    path could never win the race against the wrapper's external
    ``timeout``. This mirrors the nightly path's existing
    outer-minus-margin shape applied to the SessionEnd
    wrapper's own outer value.

    ``inner = outer - margin``, clamped so the result is ALWAYS strictly
    positive and ALWAYS strictly less than ``outer`` for every ``outer >=
    2``: a flat subtraction alone could drive the candidate to zero or
    negative when the configured outer is small (or the margin is
    oversized), so the floor falls back to half of ``outer`` (rounded down,
    minimum 1s) rather than going non-positive, and a final clamp caps the
    result at ``outer - 1``.

    A resolved ``outer < 2`` — including ``<= 0``, meaning the wrapper's own
    ``timeout`` is DISABLED (coreutils ``timeout 0`` never kills) — has no
    external race to protect against and no meaningful margin to derive
    from (no strictly-positive integer is both ``> 0`` and ``< 1``): this
    falls back to :data:`DEFAULT_MAX_RUNTIME` rather than deriving a
    near-zero deadline from a pathological configuration. Callers that need
    the invariant to hold should not configure an outer timeout below 2s —
    a realistic wrapper deadline is always far larger.

    Out of scope (issue athenaeum#896): the nightly path computes its own inner
    runtime from ITS OWN outer scheduler value and margin — untouched here.
    """
    outer = session_end_outer_timeout(config)
    if outer < 2:
        return DEFAULT_MAX_RUNTIME
    margin = session_end_runtime_margin(config)
    candidate = outer - margin
    floor = max(1, outer // 2)
    inner = candidate if candidate >= floor else floor
    return min(inner, outer - 1)


def librarian_entity_runtime_share(config: dict[str, object] | None = None) -> float:
    """Resolve the entity phase's share of ``max_runtime`` from env > config > default.

    Issue athenaeum#440. Mirrors :func:`librarian_max_runtime` (athenaeum#396) in precedence, but
    the value is a FRACTION of the run deadline rather than a duration, so the
    reserve scales automatically when an operator retunes ``max_runtime``.

    Only ``0 < share < 1`` reserves anything. Any other resolved value —
    including a non-numeric string, a bool (``entity_runtime_share: yes``
    parses as ``True``, an int subclass, and must not become a 100% share), or
    an out-of-range number — disables the reserve and is returned as ``0.0``,
    restoring the pre-athenaeum#440 behaviour where the entity phase may consume the
    entire window. That is a valid explicit choice, not an error.

    In batch mode the share stops the applying of batch results between files;
    it does not bound how many files a batch claims, which are all submitted
    together (athenaeum#4159).
    """

    def _coerce(value: object) -> float | None:
        # bool is an int subclass — reject it before the numeric check.
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else 0.0

    env = os.environ.get("ATHENAEUM_ENTITY_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict) and "entity_runtime_share" in cfg:
            resolved = _coerce(cfg.get("entity_runtime_share"))
            if resolved is not None:
                return resolved
    return DEFAULT_ENTITY_RUNTIME_SHARE


def librarian_batch_mode(config: dict[str, object] | None = None) -> bool:
    """Resolve the Batch API opt-in from env > config > default off.

    Issue athenaeum#236. Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_BATCH_MODE`` env var wins over the yaml
    ``librarian.batch_mode`` key so a cron deployment can flip the mode on
    a single run; the CLI ``--batch-mode`` flag (resolved by the caller)
    wins over both. Unrecognized env values log a warning and fall through to the yaml key;
    non-bool yaml values fall through to the default (off).
    """
    return resolve_batch_mode(config)


#: The knobs the Batch API transport actually batches (issue athenaeum#1175).
#: Determined by reading ``batch.py``, not guessed: ``process_batch_run`` calls
#: ``execute_batch(..., knob=...)`` exactly twice — ``classify`` for the tier-2
#: batch and ``write`` for the tier-3 batch. Mirrors
#: :data:`athenaeum.batch_state.KNOBS`, which names the same two for the same
#: reason. Making a THIRD knob batchable is deliberately out of scope here;
#: the point of this tuple is that a config naming any other knob is a
#: mistake the operator gets told about rather than a silent no-op.
BATCHABLE_KNOBS = ("classify", "write")


def _librarian_batch_section(config: dict[str, object] | None) -> dict[str, object]:
    """The raw ``librarian.batch`` mapping, or ``{}``.

    Under the EXISTING ``librarian:`` parent — deliberately not a new
    ``llm.batch``. Batch is a property of how the librarian run is executed,
    not of the LLM routing layer, and putting it under ``llm.`` would separate
    it from ``librarian.batch_mode``, which it must fall back to.
    """
    if not isinstance(config, dict):
        return {}
    cfg = config.get("librarian")
    if not isinstance(cfg, dict):
        return {}
    section = cfg.get("batch")
    return section if isinstance(section, dict) else {}


def librarian_batch_knob(
    config: dict[str, object] | None, knob: str, *, default: bool
) -> bool:
    """Whether *knob* is batched this run (issue athenaeum#1175).

    Batch mode used to be GLOBAL — one flag for the whole run — but only two
    knobs are ever batched, and they shared it. The consequence: an operator
    could not batch the expensive ``write`` knob while keeping ``classify``
    synchronous. ``write`` is the overwhelming majority of spend and exactly
    where a 50% Batch API discount pays; ``classify`` is cheap and is the knob
    whose latency an operator most wants to keep interactive. It was both or
    neither.

    Resolution: an explicit ``librarian.batch.<knob>`` boolean wins; absent
    one, *default* — the run-level batch-mode value the caller already
    resolved from ``--batch-mode`` / ``ATHENAEUM_BATCH_MODE`` /
    ``librarian.batch_mode``. So a config that sets only ``batch_mode``
    behaves exactly as it did before this key existed.
    """
    raw = _librarian_batch_section(config).get(knob)
    return raw if isinstance(raw, bool) else default


def unbatchable_knobs_enabled(config: dict[str, object] | None) -> list[str]:
    """Knobs set ``librarian.batch.<knob>: true`` that CANNOT be batched.

    Returned so the caller can refuse the run loudly. Enabling batching for a
    knob no transport batches is a config ERROR, not a silent no-op: the
    operator has stated an intent the system will not honour, and finding that
    out from a spend report weeks later is the expensive way to learn it.

    A knob set to ``false`` is not reported. It states an accurate fact —
    that knob is not batched — and refusing it would break a config that
    merely spells out the status quo.
    """
    return sorted(
        knob
        for knob, value in _librarian_batch_section(config).items()
        if isinstance(knob, str) and knob not in BATCHABLE_KNOBS and value is True
    )


def librarian_stuck_file_threshold(config: dict[str, object] | None = None) -> int:
    """Resolve the consecutive-failure threshold before a raw file is stuck (athenaeum#663).

    Mirrors :func:`librarian_max_files` (athenaeum#232): the
    ``ATHENAEUM_STUCK_FILE_THRESHOLD`` env override wins over the yaml
    ``librarian.stuck_file_threshold`` key so a cron deployment can tune it on
    a single run. A file that has failed this many CONSECUTIVE runs on the same
    content is treated as stuck — skipped (so it stops burning the entity-phase
    budget every night) and surfaced as run state — rather than retried again.
    Must be ``>= 1`` (a threshold below 1 would quarantine a file on its very
    first transient failure, defeating the "N nights running" contract);
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_STUCK_FILE_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_STUCK_FILE_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("stuck_file_threshold")
            # bool is an int subclass — `stuck_file_threshold: yes` in yaml must
            # not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_STUCK_FILE_THRESHOLD


def librarian_stuck_file_backoff_base_seconds(
    config: dict[str, object] | None = None,
) -> int:
    """Resolve the base exponential-backoff window (seconds) between a raw
    file's consecutive failures, before it reaches
    :func:`librarian_stuck_file_threshold` (issue athenaeum#1185).

    Mirrors :func:`librarian_stuck_file_threshold` exactly: the
    ``ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS`` env override wins over the
    yaml ``librarian.stuck_file_backoff_base_seconds`` key. See
    :func:`athenaeum.run_bookkeeping._stuck_backoff_seconds` for how the base
    combines with a file's current failure count. Must be ``>= 0`` (``0`` disables backoff
    entirely -- every cadence tick is retry-eligible, the pre-athenaeum#1185
    behavior); non-numeric or bool values fall back to
    :data:`DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS`.
    """
    env = os.environ.get("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS")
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
            raw = cfg.get("stuck_file_backoff_base_seconds")
            # bool is an int subclass — `stuck_file_backoff_base_seconds: yes`
            # in yaml must not silently become a base of 1 second.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
                return raw
    return DEFAULT_STUCK_FILE_BACKOFF_BASE_SECONDS


def librarian_quarantine_threshold(config: dict[str, object] | None = None) -> int:
    """Resolve the consecutive-bound-violation threshold before quarantine (athenaeum#898).

    Mirrors :func:`librarian_stuck_file_threshold` (athenaeum#663) exactly: the
    ``ATHENAEUM_QUARANTINE_THRESHOLD`` env override wins over the yaml
    ``librarian.quarantine_threshold`` key so a cron deployment can tune it on
    a single run. A file that has exceeded ANY of its per-file bounds (byte
    size, LLM-call count, wall-clock — see :mod:`athenaeum.quarantine`) this
    many CONSECUTIVE runs on the same content is quarantined — physically
    moved out of the discovery set — rather than retried again. Must be
    ``>= 1`` (a threshold below 1 would quarantine a file on its very first
    over-bound run, defeating the "N runs running" contract, issue athenaeum#898 AC 3);
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_QUARANTINE_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_QUARANTINE_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("quarantine_threshold")
            # bool is an int subclass — `quarantine_threshold: yes` in yaml must
            # not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_QUARANTINE_THRESHOLD


def librarian_zero_yield_alert_threshold(
    config: dict[str, object] | None = None
) -> int:
    """Resolve the consecutive-zero-yield count at which the ALERT fires (issue athenaeum#1177).

    Mirrors :func:`librarian_stuck_file_threshold` (athenaeum#663) exactly: the
    ``ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD`` env override wins over the yaml
    ``librarian.zero_yield_alert_threshold`` key so a cron deployment can
    tune it on a single run. Distinct from the existing per-trip WARNING
    (``ZERO_YIELD_PREFIX``, logged every single zero-yield run) — this is
    the escalation AC2 asks for: after N CONSECUTIVE zero-yield runs, a
    louder, separately-greppable line fires. Must be ``>= 1`` (a threshold
    below 1 could never distinguish "just tripped" from "escalated"),
    non-numeric, non-positive, or bool values fall back to
    :data:`DEFAULT_ZERO_YIELD_ALERT_THRESHOLD`.
    """
    env = os.environ.get("ATHENAEUM_ZERO_YIELD_ALERT_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("zero_yield_alert_threshold")
            # bool is an int subclass — `zero_yield_alert_threshold: yes` in
            # yaml must not silently become a threshold of 1.
            if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
                return raw
    return DEFAULT_ZERO_YIELD_ALERT_THRESHOLD


def librarian_push_failure_alert_threshold() -> int:
    """Resolve the consecutive-same-reason push-failure count at which the
    ALERT fires (issue athenaeum#1229 part 4).

    Env-override only (``ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD`` >
    :data:`DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD`) -- deliberately NOT
    threaded through ``config`` like :func:`librarian_zero_yield_alert_threshold`
    is. ``librarian.git_push`` (unlike the zero-yield predicate, which only ever runs
    from inside ``_run_finalize_phase`` with a ``RunContext`` on hand) is a
    small leaf helper called from several independent sites across a run
    (the phase-boundary deadline trip, the finalize-phase push, a future
    call site) and is also directly unit-tested with a bare bool-returning
    fake standing in for it
    (``tests/test_librarian_push.py::_patch_git_push``,
    ``tests/test_librarian_deadline.py::_spy_git_push``) -- threading
    ``config`` through it would widen its signature, and every one of those
    test doubles, for a value an operator can already tune per-host via env
    var without any of that churn. Non-numeric, non-positive, or bool
    values fall back to :data:`DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD`,
    mirroring :func:`librarian_zero_yield_alert_threshold`'s own validation.
    """
    env = os.environ.get("ATHENAEUM_PUSH_FAILURE_ALERT_THRESHOLD")
    if env is not None:
        try:
            value = int(env)
            if value >= 1:
                return value
        except (TypeError, ValueError):
            pass
    return DEFAULT_PUSH_FAILURE_ALERT_THRESHOLD


def librarian_wiki_dedup_runtime_share(config: dict[str, object] | None = None) -> float:
    """Resolve the wiki-dedup phase's share of ``max_runtime`` from env > config > default.

    Issue athenaeum#4135. Mirrors :func:`librarian_entity_runtime_share` exactly:
    only ``0 < share < 1`` sets a phase limit. A numeric value outside that
    range (``0``, ``1``, negative, above 1) returns ``0.0``, meaning the pass
    has no limit of its own and is bounded only by the run deadline. An
    unusable value (non-numeric string, a bool such as ``yes``, ``None``) is
    ignored and the next source applies, ending at the default.
    """

    def _coerce(value: object) -> float | None:
        # bool is an int subclass — reject it before the numeric check.
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            share = float(value)
        except (TypeError, ValueError):
            return None
        return share if 0.0 < share < 1.0 else 0.0

    env = os.environ.get("ATHENAEUM_WIKI_DEDUP_RUNTIME_SHARE")
    if env is not None:
        resolved = _coerce(env)
        if resolved is not None:
            return resolved
    if config is not None:
        cfg = config.get("librarian") if isinstance(config, dict) else None
        if isinstance(cfg, dict) and "wiki_dedup_runtime_share" in cfg:
            resolved = _coerce(cfg.get("wiki_dedup_runtime_share"))
            if resolved is not None:
                return resolved
    return DEFAULT_WIKI_DEDUP_RUNTIME_SHARE
