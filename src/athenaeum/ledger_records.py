# SPDX-License-Identifier: Apache-2.0
"""Small helpers over ledger and outcome records (athenaeum#3385).

Every ``*_proposals`` module keeps an append-only JSONL ledger whose rows carry
a ``kind`` and an ``id``; a proposal is "resolved" once an ``approve`` or
``reject`` row names its id. These two helpers were copied into five modules
byte for byte; they live here once. ``count_by_reason`` tallies a pass's
per-page outcomes by their ``reason``, which three routine reports copied.

Layering: tier 4 records. Standard library only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Protocol

APPROVE_KIND = "approve"
REJECT_KIND = "reject"


def kind_ids(records: Iterable[Mapping[str, Any]], kind: str) -> set[str]:
    """The ids of every record whose ``kind`` is *kind*."""
    return {str(r.get("id")) for r in records if r.get("kind") == kind}


def resolved_ids(records: Iterable[Mapping[str, Any]]) -> set[str]:
    """The ids of every proposal an ``approve`` or ``reject`` record names."""
    return {str(r.get("id")) for r in records if r.get("kind") in (APPROVE_KIND, REJECT_KIND)}


class _HasReason(Protocol):
    @property
    def reason(self) -> str: ...


def count_by_reason(outcomes: Iterable[_HasReason]) -> dict[str, int]:
    """How many *outcomes* carry each ``reason``, sorted by reason."""
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.reason] = counts.get(outcome.reason, 0) + 1
    return dict(sorted(counts.items()))
