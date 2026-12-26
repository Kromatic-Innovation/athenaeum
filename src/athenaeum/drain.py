# SPDX-License-Identifier: Apache-2.0
"""One-command supervised API+batch drain of the raw-intake backlog (issue athenaeum#470).

When the raw-intake backlog outgrows the nightly caps, the operator used to find
out only by reading logs, and the API+batch remedy lived as tribal knowledge
spread across env vars and flags. This module is the supervised remedy:

* **Drain orchestrator** — :func:`run_drain`, a thin loop over the existing
  :func:`athenaeum.librarian.run` machinery. It forces the API+batch path (the
  athenaeum#236 50%-token-discount transport) and an UNBOUNDED run (batch block-polls; a
  finite deadline wastes the submitted batch), and guards a MANDATORY
  cumulative dollar ceiling across every intake window.

The companion **ETA advisor** — the pure estimators over the athenaeum#378 spend ledger
and :func:`~athenaeum.drain_advisor.build_advisory` — moved to the
:mod:`athenaeum.drain_advisor` leaf in issue athenaeum#640. It formerly lived here, but
because :mod:`athenaeum.librarian` and :mod:`athenaeum.status` both need
``build_advisory`` while sitting BELOW this orchestrator (``run_drain`` calls
``librarian.run``), they reached back UP into this module for it — the
``librarian`` <-> ``drain`` / ``status`` -> ``drain`` back-edges of a residual
import SCC. Hoisting the advisor down to a leaf dissolved that cycle.

Athenaeum performs no credential handling (issue athenaeum#284/#330): the drain requires
``ANTHROPIC_API_KEY`` in the environment and errors out naming that requirement
if it is absent — it never mints, guesses, or hardcodes a credential.

Layering: L4 domain/pipeline module — a thin orchestration wrapper ABOVE
:mod:`athenaeum.librarian` (imported via a deferred/function-local import to
avoid a top-level cycle with the librarian's own module graph; keep it deferred,
don't hoist it). Otherwise imports only the L3 :mod:`athenaeum.spend` service.
Factoring rule: only the supervised-loop orchestration belongs here; the ETA
estimation lives in :mod:`athenaeum.drain_advisor`, the actual intake/merge
machinery stays in :mod:`athenaeum.librarian`, and CLI arg parsing/gating stays
in :mod:`athenaeum._cmd_drain`.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from athenaeum import spend, storage
from athenaeum.storage import local

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

log = logging.getLogger(__name__)

#: Names of the environment variables the drain's two settings stand in for.
#: The drain no longer writes them (issue athenaeum#3379): it forces the API
#: transport and maps its remaining budget onto the per-run ceiling by passing
#: explicit overrides to :func:`athenaeum.librarian.run`, which beat both yaml
#: and these variables for that one run and leave the process environment alone
#: (they used to be written and restored, issue athenaeum#2421). Kept as the
#: names of the variables the overrides outrank.
PROVIDER_ENV = "ATHENAEUM_LLM_PROVIDER"
SPEND_CEILING_ENV = "ATHENAEUM_SPEND_MAX_USD_PER_RUN"


# ---------------------------------------------------------------------------
# Drain orchestrator + pre-flight guards (the ETA advisor moved to
# :mod:`athenaeum.drain_advisor` in issue athenaeum#640 to break the librarian/status
# import back-edges into this L4 orchestrator)
# ---------------------------------------------------------------------------


def check_api_key(env: dict[str, str] | None = None) -> str | None:
    """Return an error string when ``ANTHROPIC_API_KEY`` is absent, else None."""
    environ = env if env is not None else os.environ
    if not environ.get("ANTHROPIC_API_KEY"):
        return (
            "athenaeum drain requires ANTHROPIC_API_KEY in the environment: the "
            "drain runs the metered API + Batch path (issue athenaeum#236) and athenaeum "
            "performs no credential handling (issue athenaeum#284/#330). Set "
            "ANTHROPIC_API_KEY and retry."
        )
    return None


def check_batch_deadline(*, max_runtime: int) -> str | None:
    """Return an error string when a finite run deadline is in effect.

    The drain always runs batch mode, which block-polls the Anthropic Batch API;
    a finite wall-clock deadline kills the run mid-batch, wasting the submitted
    (already-billed) batch. The drain therefore requires an UNBOUNDED run.
    """
    if (
        isinstance(max_runtime, int)
        and not isinstance(max_runtime, bool)
        and max_runtime > 0
    ):
        return (
            f"athenaeum drain requires an unbounded run, but a finite run deadline "
            f"is in effect (max_runtime={max_runtime}s via ATHENAEUM_MAX_RUNTIME / "
            f"librarian.max_runtime). Batch mode block-polls the Anthropic Batch "
            f"API; a bounded window is a known failure mode (the run is killed "
            f"mid-batch, wasting the submitted batch). Unset the deadline (or set "
            f"it to 0) and retry."
        )
    return None


def resolve_drain_runtime(
    config: dict[str, Any] | None, env: dict[str, str] | None = None
) -> int:
    """Resolve the run deadline the drain would face: env > yaml > 0 (unbounded).

    Unlike :func:`athenaeum.librarian.librarian_max_runtime` (default 3600s), the
    drain default is UNBOUNDED (0): the drain forces ``max_runtime=0``. A finite
    value here means the operator EXPLICITLY set one, which
    :func:`check_batch_deadline` then refuses.
    """
    environ = env if env is not None else os.environ
    raw_env = environ.get("ATHENAEUM_MAX_RUNTIME")
    if raw_env is not None:
        try:
            return int(raw_env)
        except (TypeError, ValueError):
            pass
    if isinstance(config, dict):
        cfg = config.get("librarian")
        if isinstance(cfg, dict):
            raw = cfg.get("max_runtime")
            if isinstance(raw, int) and not isinstance(raw, bool):
                return raw
    return 0


def _ledger_writable(ledger_path: Path) -> bool:
    """Return True if the spend ledger at *ledger_path* can be appended to.

    Issue athenaeum#568 (H1): :func:`run_drain`'s MANDATORY cumulative dollar ceiling is
    computed by re-reading this ledger every window (:func:`drain_spend_usd`).
    If ledger writes fail silently — bad ``ATHENAEUM_SPEND_LEDGER`` path, wrong
    permissions, a full disk — ``drain_spend_usd`` returns ``0.0`` forever and
    the total spend becomes ``max_usd × number_of_windows``: unbounded real
    dollars, with the guard the docstring calls MANDATORY reading blind. So we
    probe writability up front using the same ``O_APPEND | O_CREAT`` open the
    real writer (:func:`spend._append_line`) uses, and abort loudly on failure
    rather than proceed. Creating an empty ledger file here is harmless — an
    empty ledger is valid and is exactly what the first real write would make.
    """
    # Creates the parents and the file with an empty append, the same ``O_APPEND | O_CREAT``
    # open as the real writer. ``False`` means the open failed with an ``OSError``; a
    # refusal (a path inside a store) is not an ``OSError`` and propagates.
    if local.ledger("spend_ledger", override=ledger_path).ensure_writable():
        return True
    log.error(
        "athenaeum drain: spend ledger %s is NOT writable — the "
        "cumulative dollar ceiling re-reads this ledger every window, so "
        "proceeding would spend up to $max_usd PER WINDOW with no "
        "cumulative bound. Aborting (issue athenaeum#568). Fix ATHENAEUM_SPEND_LEDGER "
        "/ permissions / free disk space and retry.",
        ledger_path,
    )
    return False


def _per_day_limit_label(limit: Any) -> str:
    origin = "the shipped default" if limit.is_default else "set by you"
    return f"${limit.value:.2f} ({origin})"


def per_day_limit_warning(max_usd: float, config: dict[str, Any] | None) -> str | None:
    """Pre-flight warning when ``--max-usd`` exceeds the per-day dollar limit (athenaeum#3372).

    The drain maps its budget onto the per-run ceiling only, so the per-day
    limit still applies to every window and ends the drain once today's spend
    reaches it, however large ``--max-usd`` is. Returns ``None`` when no
    per-day limit is in force or it is not below ``--max-usd``.
    """
    from athenaeum.config import spend_usd_per_day_limit

    limit = spend_usd_per_day_limit(config)
    if limit.value is None or max_usd <= limit.value:
        return None
    return (
        f"WARNING: --max-usd ${max_usd:g} is above the per-day dollar limit in "
        f"force, {_per_day_limit_label(limit)}. Each window also stops once "
        f"today's spend reaches that limit, so the drain will stop at about "
        f"${limit.value:.2f} for the day, not ${max_usd:g}. To raise it for this "
        "drain, set ATHENAEUM_SPEND_MAX_USD_PER_DAY to a larger number (or "
        "none for no limit), or set spend.max_usd_per_day in athenaeum.yaml."
    )


def per_day_limit_stop_note(
    config: dict[str, Any] | None,
    ledger_path: Path,
    store: StorageFacade | None = None,
) -> str | None:
    """A sentence naming the per-day limit when it has been reached, else None.

    Appended to the zero-progress exit so a window that made no progress
    because the per-day limit stopped it says so (athenaeum#3372). Counts
    outstanding batch reservations the way the limit check does, so a stop
    caused by in-flight batches is named too (athenaeum#3407).
    """
    from athenaeum.config import spend_usd_per_day_limit

    try:
        limit = spend_usd_per_day_limit(config)
        if limit.value is None:
            return None
        ledger_usd = spend.spend_today(ledger_path, config=config)["api_usd"]
        in_flight = (
            spend.outstanding_reservation_usd(store) if store is not None else 0.0
        )
    except Exception as exc:  # noqa: BLE001 — a hint must never break the drain
        log.debug("drain: per-day limit stop note skipped (%s): %s", type(exc).__name__, exc)
        return None
    today = ledger_usd + in_flight
    if today < limit.value:
        return None
    spent = f"${today:.2f} spent today"
    if in_flight:
        spent += f" (${ledger_usd:.2f} billed plus ${in_flight:.2f} committed in flight)"
    return (
        f"The per-day dollar limit stopped it: {spent} against "
        f"a limit of {_per_day_limit_label(limit)}. Raise it with "
        "ATHENAEUM_SPEND_MAX_USD_PER_DAY (or spend.max_usd_per_day in "
        "athenaeum.yaml), or set it to none / null for no limit, then re-run."
    )


def drain_spend_usd(ledger_path: Path, *, since: datetime) -> float:
    """Sum metered API dollars recorded in the ledger since *since*.

    The drain-session cumulative-spend accounting: reads the athenaeum#378 ledger
    (tolerating torn lines) and sums ``estimated_cost_usd`` across every
    non-subscription record written since the drain started. Subscription
    (``claude-cli``) rows are always $0 and skipped.
    """
    total = 0.0
    for record in spend.read_ledger(ledger_path, since=since):
        if record.get("provider") == spend.PROVIDER_CLAUDE_CLI:
            continue
        total += float(record.get("estimated_cost_usd", 0.0) or 0.0)
    return total


#: The locations a store alone stands for; a surface's folder needs passing instead.
_DEFAULT_LOCATIONS = (None, storage.DEFAULT_ADAPTER_NAME)


def run_drain(
    *,
    store: StorageFacade,
    raw_store: StorageFacade,
    raw_location: str | None = None,
    raw_folder: str | None = None,
    wiki_store: StorageFacade,
    wiki_location: str | None = None,
    max_usd: float,
    max_files: int | None,
    config: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
    run_fn: Callable[..., int] | None = None,
    backlog_fn: Callable[[Path], int] | None = None,
    now: datetime | None = None,
    heartbeat: Callable[[], None] | None = None,
) -> int:
    """Loop intake windows through the API+batch path until the backlog drains.

    Stops when (a) the raw backlog is empty, (b) the CUMULATIVE dollar ceiling
    (*max_usd*, mapped across the whole drain — not per window) trips, or (c) a
    window makes zero progress (stopped loudly, never spinning). Assumes the
    pre-flight guards (API key, deadline, confirmation) already passed — the CLI
    handler runs those. Forces ``provider=api``, ``batch_mode=True``, and
    ``max_runtime=0`` on every window. Returns an int exit code (0 on a clean
    completion / ceiling stop; nonzero on a zero-progress stop).

    Both env writes it makes -- the forced ``provider=api`` and the per-window
    spend ceiling -- are RESTORED to their entry values (or absence) on every
    exit path, including an exception (issue athenaeum#2421).

    *run_fn* / *backlog_fn* are injectable seams for testing; they default to
    :func:`athenaeum.librarian.run` and a live ``discover_raw_files`` count.

    *store* is the knowledge store; *raw_store* with *raw_location* is its raw intake and
    *wiki_store* with *wiki_location* its wiki. Each is a store and the location in it
    (``None`` for the store's default one, a surface's name otherwise), so a caller may
    set them independently (athenaeum#3919).

    *heartbeat* (issue athenaeum#1230) is the caller's already-acquired run
    lock's :meth:`~athenaeum.storage.runlock.RunLock.heartbeat`, forwarded straight
    into each window's ``run_fn`` call exactly like ``cmd_run``'s athenaeum#526
    (H10) fix does for the nightly path. This loop deliberately forces
    ``max_runtime=0`` (batch mode block-polls the Anthropic Batch API, which
    can itself take hours) and the CLI wrapper holds ONE run lock across the
    ENTIRE multi-window drain — of every acquisition site in this codebase,
    an unbounded batch drain is the one most likely to actually exceed
    ``break_stale_after``'s 6h default, so it must heartbeat even though the
    original athenaeum#1230 report was about ``ingest``, not ``drain``.
    """
    from athenaeum.librarian import EXIT_GRACEFUL_PARTIAL, discover_raw_files
    from athenaeum.librarian import run as librarian_run

    run_fn = run_fn or librarian_run
    from athenaeum.storage import content_reader_for

    raw_dir = raw_store.directory("raw", location=raw_location)
    wiki_dir = wiki_store.directory("wiki", location=wiki_location)

    # athenaeum#3919: ``librarian.run`` takes a root as a store, which stands for the
    # store's default location only, or as the folder of any other (a surface). Hand it
    # the store for the former and the folder for the latter, so a surface keeps its
    # location.
    raw_arg = raw_store if raw_location in _DEFAULT_LOCATIONS else raw_dir
    wiki_arg = wiki_store if wiki_location in _DEFAULT_LOCATIONS else wiki_dir

    def _raw_backlog(intake_dir: Path) -> int:
        return len(
            discover_raw_files(
                raw_store,
                config,
                reader=content_reader_for(intake_dir.parent, config),
                location=raw_location,
                raw_folder=raw_folder,
            )
        )

    backlog_fn = backlog_fn or _raw_backlog
    ledger_path = ledger_path or spend.resolve_ledger_path(config)

    # Issue athenaeum#568 (H1): the cumulative dollar ceiling below is only as trustworthy
    # as the ledger it reads. Verify the ledger is writable BEFORE spending a
    # cent — abort rather than run a blind drain whose per-window ceiling would
    # never sum to a cumulative bound (see :func:`_ledger_writable`).
    if not _ledger_writable(ledger_path):
        return 1

    drain_start = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    # Issue athenaeum#3379: the forced provider and the per-window ceiling go to
    # each window's `run_fn` as arguments. Env outranks yaml inside
    # `librarian.run()` (issue athenaeum#378), and the run-level overrides outrank
    # both, so nothing here touches `os.environ` and nothing can outlive the call.
    # Force the API path: batch mode is Anthropic-endpoint-only (issue
    # athenaeum#330), so a claude-cli-configured repo must be overridden for
    # the drain. Loud, not silent — the operator asked for a batch drain.
    if os.environ.get(PROVIDER_ENV) != "api":
        log.info("athenaeum drain: forcing provider=api (batch mode is API-only).")

    window = 0
    while True:
        spent = drain_spend_usd(ledger_path, since=drain_start)
        remaining = max_usd - spent
        if remaining <= 0:
            log.warning(
                "athenaeum drain: cumulative spend ceiling reached "
                "($%.2f/$%.2f across %d window(s)) — stopping.",
                spent,
                max_usd,
                window,
            )
            return 0
        backlog = backlog_fn(raw_dir)
        if backlog <= 0:
            log.info(
                "athenaeum drain: raw backlog empty — done "
                "(%d window(s), $%.2f spent).",
                window,
                spent,
            )
            return 0

        # Map the drain's REMAINING budget onto the per-run dollar ceiling for
        # THIS window, as an explicit override that beats env and yaml (issue
        # athenaeum#378). The cumulative guard is the loop re-reading spend
        # from the ledger each pass.
        log.info(
            "athenaeum drain: window %d — backlog %d, $%.2f of $%.2f spent, "
            "$%.2f remaining this window.",
            window + 1,
            backlog,
            spent,
            max_usd,
            remaining,
        )

        rc = run_fn(
            raw_store=raw_arg,
            # athenaeum#3919: a window compiles the same folder the backlog counts.
            **({} if raw_folder is None else {"raw_folder": raw_folder}),
            wiki_store=wiki_arg,
            store=store,
            max_files=max_files,
            max_runtime=0,
            batch_mode=True,
            install_signal_handlers=False,
            # Issue athenaeum#1230: see this function's docstring — thread the
            # run lock's heartbeat into every window so a multi-hour batch
            # drain's heartbeat age tracks progress, not the drain's total
            # wall time.
            heartbeat=heartbeat,
            provider_override="api",
            spend_max_usd_per_run_override=round(remaining, 6),
            # Marks that ceiling as the drain's own budget, so a window it
            # stops is not blamed on a config key (athenaeum#3372).
            spend_drain_budget=True,
        )
        window += 1

        new_backlog = backlog_fn(raw_dir)
        if new_backlog >= backlog:
            # athenaeum#3919: the stop note's lookup takes a store. The knowledge root's own
            # store stands for its own wiki; any other wiki has no store to read in-flight
            # reservations from, so the note names the billed spend alone. The note is a
            # hint that must never break the drain, so a store that will not open falls
            # back to the root's detached store.
            note_store: StorageFacade | None = None
            knowledge_dir = store.directory()
            if wiki_dir == knowledge_dir / "wiki":
                try:
                    note_store = storage.facade_for(knowledge_dir, config)
                except Exception:  # noqa: BLE001 - a hint must never break the drain
                    note_store = store
            day_note = per_day_limit_stop_note(config, ledger_path, note_store)
            log.error(
                "athenaeum drain: window %d made ZERO progress (backlog %d → "
                "%d) — stopping loudly to avoid a spin. %s",
                window,
                backlog,
                new_backlog,
                day_note
                or (
                    "Inspect wiki/_deferred_work.md and any failed files."
                    if raw_folder is None
                    else f"Inspect any failed files under raw/{raw_folder}."
                ),
            )
            return 1
        if rc not in (0, EXIT_GRACEFUL_PARTIAL):
            # A window that still made progress but exited nonzero (e.g. some
            # files failed): log it and keep draining — the zero-progress guard
            # above terminates the loop once only-undrainable files remain.
            # Issue athenaeum#897: this drain loop forces max_runtime=0 and
            # install_signal_handlers=False on every window, so no deadline trip
            # or external kill reaches it. EXIT_GRACEFUL_PARTIAL can still come
            # back from a window whose batch poll failed (athenaeum#4188).
            log.warning(
                "athenaeum drain: window %d run exited %d but made progress "
                "(%d → %d); continuing.",
                window,
                rc,
                backlog,
                new_backlog,
            )
