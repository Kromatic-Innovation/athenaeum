# SPDX-License-Identifier: Apache-2.0
"""The stored id of a queue item, found by the one a remote caller was shown.

Where an item is answered, either id names it (:mod:`athenaeum.queue_ids`).

Layering: tier 7 (orchestration).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from athenaeum import storage
from athenaeum.queue_ids import SHOWN_ID, open_remote_ids

__all__ = ["stored_id"]


def _answerable_ids(store: storage.StorageFacade, *, location: str | None) -> Iterator[str]:
    """The ids of the questions and merges in the queue, answered ones included, and of
    every other item that is listed."""
    from athenaeum.answers import parse_pending_questions
    from athenaeum.decisions import collect_unframed_decisions
    from athenaeum.pending_merges import parse_pending_merges

    wiki = storage.side_view(store, "wiki", location=location).root
    for pq in parse_pending_questions(wiki / "_pending_questions.md"):
        yield pq.id
    for merge in parse_pending_merges(wiki / "_pending_merges.md"):
        yield merge.id
    for item in collect_unframed_decisions(
        store,
        location=location,
        include_held=True,
        hide_gone=False,
        read_only=True,
        each_rule=True,
    ):
        if isinstance(item.get("id"), str):
            yield item["id"]


def stored_id(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    given: str,
    *,
    location: str | None = None,
) -> str:
    """The stored id *given* stands for: itself, unless it is one a remote caller was shown.

    One that stands for nothing here is returned as it is, and then names no item.
    """
    if not isinstance(given, str) or not SHOWN_ID.fullmatch(given.strip()):
        return given
    ids = open_remote_ids(store, config if config is not None else storage.own_config(store))
    for stored in _answerable_ids(store, location=location):
        if ids.of(stored) == given.strip():
            return stored
    return given
