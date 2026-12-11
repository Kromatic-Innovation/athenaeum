# SPDX-License-Identifier: Apache-2.0
"""Vault record ids and bodies, readable without the routing layer (athenaeum#3775).

The legacy routed-value writer (:mod:`athenaeum.sensitivity_routing`) has to ask
whether a vault record id is free or already holds the value it is about to write.
That probe reads a vault record, so it lives in the storage package. It lives in
this module, not in :mod:`athenaeum.storage.screen`, because ``screen`` imports the
storage package and :mod:`athenaeum.storage.routing`, both of which reach
``sensitivity_routing`` again: an import from ``screen`` would grow that import
cycle. This module imports only :mod:`athenaeum.models` and
:mod:`athenaeum.storage.wiki_dir`, and ``screen`` takes its id rule and body
parser from here.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from athenaeum.models import parse_frontmatter
from athenaeum.storage.wiki_dir import dir_view

__all__ = [
    "MAX_ID_PROBES",
    "RECORD_ID_NAMESPACE",
    "candidate_record_id",
    "free_or_matching_record_id",
    "value_from_vault_body",
]

#: The namespace every vault record id is derived in (the same value
#: :mod:`athenaeum.sensitivity_routing` uses; a test pins the two together).
RECORD_ID_NAMESPACE = uuid.UUID("6f2b8b53-7c2e-4f1a-9b0e-6a2d6a9b6d1a")

#: How many deterministic ids a collision probe tries before failing closed.
MAX_ID_PROBES = 64


def candidate_record_id(base: str, probe: int) -> str:
    """The deterministic id for collision probe *probe* from *base* (probe 0 is *base*)."""
    return base if not probe else uuid.uuid5(RECORD_ID_NAMESPACE, f"{base}|{probe}").hex


def value_from_vault_body(body: str) -> str | None:
    """Invert the vault record body shape, or ``None`` if it does not match.

    A record body is ``"<one-line prose>\\n\\n<value>\\n"``. Splitting on the first
    blank line recovers the value, blank lines inside it included, and exactly one
    trailing newline is removed.
    """
    parts = body.split("\n\n", 1)
    if len(parts) != 2:
        return None
    value_section = parts[1]
    return value_section[:-1] if value_section.endswith("\n") else value_section


def free_or_matching_record_id(vault: Path, base: str, value: str) -> str | None:
    """The first id from *base* whose record in *vault* is absent or already holds *value*.

    The collision probe of the legacy routed-value writer. It answers only "free, or
    already holds this value" by naming the id; the stored value never leaves this
    function. Candidates are :func:`candidate_record_id`'s, in order. ``None`` means
    every one of the :data:`MAX_ID_PROBES` candidates holds a different value, and the
    caller fails closed.
    """
    records = dir_view(vault).pages
    for probe in range(MAX_ID_PROBES):
        candidate = candidate_record_id(base, probe)
        try:
            raw = records.read(f"{candidate}.md")
        except OSError:
            return candidate
        if raw is None:
            return candidate
        if value_from_vault_body(parse_frontmatter(raw.decode("utf-8"))[1]) == value:
            return candidate
    return None
