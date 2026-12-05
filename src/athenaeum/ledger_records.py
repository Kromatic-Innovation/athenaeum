# SPDX-License-Identifier: Apache-2.0
"""Id sets over a proposals ledger's decision records (athenaeum#3385).

Every ``*_proposals`` module keeps an append-only JSONL ledger whose rows carry
a ``kind`` and an ``id``; a proposal is "resolved" once an ``approve`` or
``reject`` row names its id. These two helpers were copied into five modules
byte for byte; they live here once.

Layering: tier 4 records. Standard library only.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

APPROVE_KIND = "approve"
REJECT_KIND = "reject"


def kind_ids(records: Iterable[Mapping[str, Any]], kind: str) -> set[str]:
    """The ids of every record whose ``kind`` is *kind*."""
    return {str(r.get("id")) for r in records if r.get("kind") == kind}


def resolved_ids(records: Iterable[Mapping[str, Any]]) -> set[str]:
    """The ids of every proposal an ``approve`` or ``reject`` record names."""
    return {str(r.get("id")) for r in records if r.get("kind") in (APPROVE_KIND, REJECT_KIND)}
