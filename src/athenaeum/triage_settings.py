# SPDX-License-Identifier: Apache-2.0
"""Settings for the triage lane's page reader (tier 1, athenaeum#4355).

The resolvers for the ``triage`` section of ``athenaeum.yaml``. No environment
variable overrides these keys. A value that cannot be used raises
``ValueError``: a mistyped limit must never turn into a larger one.

Import these from this module. :mod:`athenaeum.config` does not offer them.

This module imports nothing from athenaeum.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

#: The shipped researcher: frontmatter only, no model call.
RESEARCHER_DETERMINISTIC = "deterministic"

#: The researcher that reads the pages an item names with a model.
RESEARCHER_PAGE_READER = "page-reader"

TRIAGE_RESEARCHERS = (RESEARCHER_DETERMINISTIC, RESEARCHER_PAGE_READER)

DEFAULT_TRIAGE_MAX_ITEMS_PER_RUN = 50
DEFAULT_TRIAGE_MAX_USD_PER_RUN = 1.00


def _triage_value(config: Mapping[str, Any] | None, key: str) -> Any:
    """``triage.<key>``, or ``None`` when the section or the key is absent or blank."""
    section = config.get("triage") if isinstance(config, Mapping) else None
    if section is None:
        return None
    if not isinstance(section, Mapping):
        raise ValueError(f"triage must be a mapping, not {type(section).__name__}")
    return section.get(key)


def resolve_triage_researcher(config: Mapping[str, Any] | None) -> str:
    """Resolve ``triage.researcher``: who ``athenaeum triage run`` asks.

    ``deterministic``, the default, makes no model call. ``page-reader`` reads
    the pages an item names with a model and recommends an answer. Any other
    value raises ``ValueError``.
    """
    value = _triage_value(config, "researcher")
    if value is None:
        return RESEARCHER_DETERMINISTIC
    if value not in TRIAGE_RESEARCHERS:
        raise ValueError(
            f"triage.researcher must be one of {', '.join(TRIAGE_RESEARCHERS)}, not {value!r}"
        )
    return str(value)


def resolve_triage_max_items_per_run(config: Mapping[str, Any] | None) -> int:
    """Resolve ``triage.max_items_per_run``: the most items one run reads.

    Default 50. ``0`` reads nothing. Anything that is not a whole number of
    zero or more raises ``ValueError``.
    """
    value = _triage_value(config, "max_items_per_run")
    if value is None:
        return DEFAULT_TRIAGE_MAX_ITEMS_PER_RUN
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"triage.max_items_per_run must be a whole number of 0 or more, not {value!r}"
        )
    return value


def resolve_triage_max_usd_per_run(config: Mapping[str, Any] | None) -> float:
    """Resolve ``triage.max_usd_per_run``: the dollar limit of one run.

    Default 1.00. ``0`` reads nothing. Anything that is not a finite number of
    zero or more raises ``ValueError``.
    """
    value = _triage_value(config, "max_usd_per_run")
    if value is None:
        return DEFAULT_TRIAGE_MAX_USD_PER_RUN
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"triage.max_usd_per_run must be a number of 0 or more, not {value!r}")
    return float(value)


__all__ = [
    "DEFAULT_TRIAGE_MAX_ITEMS_PER_RUN",
    "DEFAULT_TRIAGE_MAX_USD_PER_RUN",
    "RESEARCHER_DETERMINISTIC",
    "RESEARCHER_PAGE_READER",
    "TRIAGE_RESEARCHERS",
    "resolve_triage_max_items_per_run",
    "resolve_triage_max_usd_per_run",
    "resolve_triage_researcher",
]
