"""Explicit per-run setting overrides, held for the duration of one run.

Issue athenaeum#3379. ``athenaeum drain`` needs a run to use the API provider and
a per-window dollar ceiling no matter what the operator's environment or yaml
say. It used to get that by writing ``os.environ``, which outlived the call: a
leak that is invisible out of process and a cross-test contaminant in one.

Now :func:`athenaeum.librarian.run` takes the overrides as keyword arguments and
holds them here with :func:`applied` for exactly the length of the run. The
resolvers that used to read the environment variable consult :func:`active`
first, so an override beats the environment and the yaml, and a caller that
passes none sees today's precedence unchanged. Nothing here touches
``os.environ``.

The value is process-wide, not a ``ContextVar``: the run's worker threads must
see it, as they saw the environment variable. :func:`applied` nests and always
puts the previous value back.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class RunOverrides:
    """Settings one run takes from its caller instead of the environment.

    ``provider`` replaces the GLOBAL provider chain (env ``ATHENAEUM_LLM_PROVIDER``
    > yaml ``llm.provider``); a per-step provider setting still outranks it, as it
    outranked the variable. ``spend_max_usd_per_run`` replaces the per-run dollar
    limit chain. ``spend_drain_budget`` marks that limit as the drain's own
    per-window budget, so a stop it causes is not blamed on a config key.
    """

    provider: str | None = None
    spend_max_usd_per_run: float | None = None
    spend_drain_budget: bool = False

    @property
    def empty(self) -> bool:
        return (
            self.provider is None
            and self.spend_max_usd_per_run is None
            and not self.spend_drain_budget
        )


_active: RunOverrides | None = None


def active() -> RunOverrides | None:
    """The overrides of the run in progress, or ``None``."""
    return _active


@contextlib.contextmanager
def applied(overrides: RunOverrides) -> Iterator[None]:
    """Hold *overrides* for the body, restoring the previous value on any exit."""
    global _active
    previous = _active
    _active = None if overrides.empty else overrides
    try:
        yield
    finally:
        _active = previous
