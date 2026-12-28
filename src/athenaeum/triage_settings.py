# SPDX-License-Identifier: Apache-2.0
"""Settings for the triage lane's page reader (tier 1, athenaeum#4355).

The resolvers for the ``triage`` section of ``athenaeum.yaml``. No environment
variable overrides these keys. A value that cannot be used raises
``ValueError``: a mistyped limit must never turn into a larger one.

Import these from this module. :mod:`athenaeum.config` does not offer them.

This module imports nothing from athenaeum.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

#: The shipped researcher: frontmatter only, no model call.
RESEARCHER_DETERMINISTIC = "deterministic"

#: The researcher that reads the pages an item names with a model.
RESEARCHER_PAGE_READER = "page-reader"

TRIAGE_RESEARCHERS = (RESEARCHER_DETERMINISTIC, RESEARCHER_PAGE_READER)

DEFAULT_TRIAGE_MAX_ITEMS_PER_RUN = 50
DEFAULT_TRIAGE_MAX_USD_PER_RUN = 1.00

#: The bar: the lowest share of the operator's answers a researcher must match,
#: over the fewest answers, before a kind of item may be settled without a
#: person. Both can be raised and neither can be lowered (athenaeum#4360).
DEFAULT_TRIAGE_MIN_AGREEMENT = 0.95
DEFAULT_TRIAGE_MIN_ANSWERS = 40

#: Every settled answer is offered for review until you have confirmed this many of its
#: kind. Can be raised and not lowered (athenaeum#4361).
DEFAULT_TRIAGE_CONFIRM_FIRST = 20

#: The kinds ``triage.auto_settle`` accepts: those with an entry in the table of
#: reversible answers, :data:`athenaeum.triage_kinds.REVERSIBLE_ANSWERS`.
TRIAGE_SETTLEABLE_KINDS = ("coordinate", "merge")

log = logging.getLogger(__name__)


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


@lru_cache(maxsize=None)  # one warning per value, though the bar is asked for often
def _raised(key: str, value: float, floor: float) -> None:
    log.warning("triage.%s is %s, below its lowest value; using %s", key, value, floor)


def resolve_triage_min_agreement(config: Mapping[str, Any] | None) -> float:
    """Resolve ``triage.min_agreement``: the share of answers that must agree.

    Default 0.95. A lower value is raised to the default, with a warning.
    Anything that is not a number, or is over 1, raises ``ValueError``.
    """
    value = _triage_value(config, "min_agreement")
    if value is None:
        return DEFAULT_TRIAGE_MIN_AGREEMENT
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value <= 1:
        raise ValueError(f"triage.min_agreement must be a number up to 1, not {value!r}")
    if value < DEFAULT_TRIAGE_MIN_AGREEMENT:
        _raised("min_agreement", value, DEFAULT_TRIAGE_MIN_AGREEMENT)
        return DEFAULT_TRIAGE_MIN_AGREEMENT
    return float(value)


def resolve_triage_min_answers(config: Mapping[str, Any] | None) -> int:
    """Resolve ``triage.min_answers``: the fewest answers the share is taken over.

    Default 40. A lower value is raised to the default, with a warning.
    Anything that is not a whole number raises ``ValueError``.
    """
    value = _triage_value(config, "min_answers")
    if value is None:
        return DEFAULT_TRIAGE_MIN_ANSWERS
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"triage.min_answers must be a whole number, not {value!r}")
    if value < DEFAULT_TRIAGE_MIN_ANSWERS:
        _raised("min_answers", value, DEFAULT_TRIAGE_MIN_ANSWERS)
        return DEFAULT_TRIAGE_MIN_ANSWERS
    return value


def resolve_triage_confirm_first(config: Mapping[str, Any] | None) -> int:
    """Resolve ``triage.confirm_first``: how many settled answers you review before sampling.

    Default 20. Until you have confirmed that many answers of a kind that triage
    settled with the present version, every one comes back to you as an audit item,
    whatever ``librarian.audit_sample_rate_agent_triage`` says. A lower value is
    raised to the default, with a warning. Anything that is not a whole number
    raises ``ValueError``.
    """
    value = _triage_value(config, "confirm_first")
    if value is None:
        return DEFAULT_TRIAGE_CONFIRM_FIRST
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"triage.confirm_first must be a whole number, not {value!r}")
    if value < DEFAULT_TRIAGE_CONFIRM_FIRST:
        _raised("confirm_first", value, DEFAULT_TRIAGE_CONFIRM_FIRST)
        return DEFAULT_TRIAGE_CONFIRM_FIRST
    return value


def resolve_triage_auto_settle(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Resolve ``triage.auto_settle``: the kinds of item triage may settle by itself.

    A list, empty by default. A kind in it is settled only while the page
    reader's measured agreement with you meets the bar. Only ``coordinate`` and
    ``merge`` can be listed: every other answer lacks a tested way back. Of a merge
    only the approval of a small one without personal data is given. Any other entry,
    or a value that is not a list, raises ``ValueError``.
    """
    value = _triage_value(config, "auto_settle")
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"triage.auto_settle must be a list of kinds, not {value!r}")
    for kind in value:
        if kind not in TRIAGE_SETTLEABLE_KINDS:
            raise ValueError(
                f"triage.auto_settle: {kind!r} cannot be settled without a person; "
                f"allowed: {', '.join(TRIAGE_SETTLEABLE_KINDS)}"
            )
    return tuple(dict.fromkeys(str(kind) for kind in value))


__all__ = [
    "DEFAULT_TRIAGE_MAX_ITEMS_PER_RUN",
    "DEFAULT_TRIAGE_MAX_USD_PER_RUN",
    "DEFAULT_TRIAGE_MIN_AGREEMENT",
    "DEFAULT_TRIAGE_MIN_ANSWERS",
    "RESEARCHER_DETERMINISTIC",
    "RESEARCHER_PAGE_READER",
    "TRIAGE_RESEARCHERS",
    "TRIAGE_SETTLEABLE_KINDS",
    "DEFAULT_TRIAGE_CONFIRM_FIRST",
    "resolve_triage_auto_settle",
    "resolve_triage_confirm_first",
    "resolve_triage_max_items_per_run",
    "resolve_triage_max_usd_per_run",
    "resolve_triage_min_agreement",
    "resolve_triage_min_answers",
    "resolve_triage_researcher",
]
