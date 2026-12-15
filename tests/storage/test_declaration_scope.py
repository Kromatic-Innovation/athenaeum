# SPDX-License-Identifier: Apache-2.0
"""The pin of a declaration is keyed the same whichever way the path is spelt (athenaeum#3300).

History spells the surface directory as the pusher committed it (``Wiki/``); the loader
spells it as configured (``wiki/``). On a volume that folds case they are one directory,
so they must be one scope, or the recorded arrival and the pin never meet.
Runs in the macOS ``storage suite on a folding volume`` job.
"""

from __future__ import annotations

from pathlib import Path

from athenaeum import sync_integrate
from athenaeum.access import arrival
from tests.env_contract import require


def test_a_surface_spelt_differently_in_history_has_the_same_scope(tmp_path: Path) -> None:
    require("case_folding_volume")
    (tmp_path / "wiki" / "_store").mkdir(parents=True)
    recorded = sync_integrate._declaration_scope(tmp_path, "Wiki/_store/access.yaml")
    read = sync_integrate._scope_of(tmp_path / "wiki")
    assert recorded == read


def test_an_arrival_recorded_under_the_history_spelling_marks_the_configured_surface(
    tmp_path: Path,
) -> None:
    require("case_folding_volume")
    surface = tmp_path / "wiki"
    (surface / "_store").mkdir(parents=True)
    data = b"version: 1\n"
    cache = tmp_path / "c"
    arrival.record_declaration_arrival(
        sync_integrate._declaration_scope(tmp_path, "Wiki/_store/access.yaml"),
        data,
        cache_dir=cache,
    )
    # the file the pusher's push put in the tree is a recorded arrival, so nothing is pinned
    assert (
        arrival.trusted_declaration(sync_integrate._scope_of(surface), data, cache_dir=cache)
        is None
    )
