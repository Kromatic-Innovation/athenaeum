# SPDX-License-Identifier: Apache-2.0
"""The shared UTC-ISO timestamp renderer, :func:`now_iso`, and the step timer.

Moved here verbatim from the file store module (athenaeum#3231): 63 modules
used it and most do no storage work, so importing it from the store module
tied them to storage for a clock. The step timer (:func:`phase_clock`,
:func:`log_step_done`, :func:`log_slow_step`) came from the librarian, which shares it
with the per-file compile (athenaeum#3349).

Layering: tier 0 foundation. Standard library only.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger(__name__)

#: The longest wait before something that failed is tried again. Shorter than a day, or a
#: nightly run that starts a little early would find it still waiting.
LONGEST_WAIT = timedelta(hours=20)


def now_iso(when: datetime | None = None) -> str:
    """Render *when* (or the current UTC instant, if omitted) as a UTC ISO-8601
    timestamp at **second precision**: ``"%Y-%m-%dT%H:%M:%SZ"`` (e.g.
    ``"2026-09-03T19:12:33Z"`` — no fractional seconds).

    THE single implementation of the UTC-ISO rendering rule issue athenaeum#1348
    found duplicated across 45 call sites and 13 independent module-private
    ``_now_iso()`` definitions, split between a microsecond-precision
    rendering (``datetime.isoformat()`` with its ``+00:00`` offset suffix
    swapped for a bare ``Z``) and a second-precision one (``datetime.strftime``
    with an explicit second-precision-then-``Z`` format string) — one of
    which, the second-precision form, is also the exact rendering every
    caller across the package that parses this value back with
    ``datetime.strptime("%Y-%m-%dT%H:%M:%SZ")`` expects. Second precision
    is the rendering kept here (not widened to also accept microseconds)
    because pinning the format in ONE place — rather than teaching every
    parser two shapes — is what makes a future drift back to microsecond
    rendering fail loudly instead of silently: any writer that reaches for
    this helper can no longer produce a timestamp a strict parser rejects.
    Mirrors :func:`append_line_durable` (issue athenaeum#980) as the
    package's shared-primitive home for this class of drift.

    A naive *when* (no ``tzinfo``) is assumed to already be UTC — the
    convention every existing caller in this package uses when it constructs
    one via ``datetime.now(timezone.utc)`` and later strips or never sets
    ``tzinfo``. An aware *when* is converted to UTC via
    :meth:`datetime.astimezone` rather than assumed.
    """
    dt = when if when is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_epoch() -> float:
    """The current time as seconds since the Unix epoch (UTC), with sub-second
    precision: the clock for expiries that :func:`now_iso`'s second precision
    cannot express (athenaeum#3234)."""
    return datetime.now(timezone.utc).timestamp()


def parse_ts(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string (``Z`` suffix accepted), else ``None``.

    The lenient ledger-reading parser: a non-string or empty value, or one
    ``datetime.fromisoformat`` rejects, is ``None``. A naive input stays
    naive (the caller decides); use :func:`parse_ts_utc` for an always-aware
    result (athenaeum#3385).
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_ts_utc(raw: Any) -> datetime | None:
    """Like :func:`parse_ts` but always timezone-aware UTC: a naive input is
    assumed UTC, an aware one is converted (athenaeum#3385)."""
    dt = parse_ts(raw)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


#: How far ahead of the clock a stored time may be and still count as "just now".
CLOCK_DRIFT = timedelta(minutes=5)


def stamp_is_ahead(elapsed: timedelta) -> bool:
    """Whether the time *elapsed* since a stored moment says the moment has not come yet.

    The clock was wrong then or is wrong now, so nobody knows how long ago it was. A
    caller that waits for some time to pass must not wait for that date: it treats the
    wait as over. Up to :data:`CLOCK_DRIFT` is ordinary drift and reads as no time.
    """
    return elapsed < -CLOCK_DRIFT


def phase_clock() -> tuple[float, float]:
    """A ``(wall, cpu)`` start mark for :func:`log_step_done` and ``librarian.log_phase_done``."""
    return time.monotonic(), time.process_time()


def log_step_done(name: str, start: tuple[float, float]) -> tuple[float, float]:
    """Log how long one step took and return the mark the next one starts at."""
    log.info(
        "step %s done: wall=%.1fs cpu=%.1fs",
        name,
        time.monotonic() - start[0],
        time.process_time() - start[1],
    )
    return phase_clock()


def log_slow_step(name: str, start: tuple[float, float]) -> None:
    """Name a per-file step only when it took long, as the first one does."""
    if time.monotonic() - start[0] >= 1.0:
        log_step_done(name, start)
