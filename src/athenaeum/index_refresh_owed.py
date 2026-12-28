# SPDX-License-Identifier: Apache-2.0
"""The "index refresh owed" mark: pages changed and the search index does not know yet.

A command that changes pages leaves this mark before the first change and removes it
once the index is refreshed. A refresh that was busy, failed or was killed leaves it in
place, and the next ``athenaeum ingest`` sees it with one ``stat``, even when that tick
has nothing else to do. Without it a compile that was killed before its refresh would
stay unseen: its notes are gone, so no later tick finds work.

Each mark has its own token, so a refresh never removes one written after it began.

The mark lives at ``<cache_dir>/index-refresh-owed.json``, beside the index. It is
advisory: ``run``, ``session-end`` and ``reindex`` compare the index with the pages
themselves and need no mark.

Layering: L2 leaf. Imports :mod:`athenaeum.storage`, :mod:`athenaeum.clock` and
:mod:`athenaeum.page_changes` only.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

from athenaeum import page_changes
from athenaeum.clock import now_iso
from athenaeum.storage import ANY, local

log = logging.getLogger(__name__)

#: File name of the mark under the index cache dir.
MARK_NAME = "index-refresh-owed.json"


def owed(cache_dir: Path) -> bool:
    """Whether a refresh is owed: one ``stat``."""
    return local.probe(cache_dir / MARK_NAME).exists


def record(cache_dir: Path) -> None:
    """Leave a new mark. Never raises: a mark that cannot be written stops no command."""
    try:
        local.ensure_cache_root(cache_dir)
        local.state("index_refresh_owed", cache_dir=cache_dir).put(
            {"since": now_iso(), "token": uuid.uuid4().hex}, expect=ANY
        )
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("could not record that an index refresh is owed: %s", exc)


def current(cache_dir: Path) -> str | None:
    """The version of the mark as it is now; read it before a refresh begins."""
    if not owed(cache_dir):
        return None
    try:
        found = local.state("index_refresh_owed", cache_dir=cache_dir).get()
    except (OSError, ValueError, local.LocalRefusal):
        return "unreadable"
    return None if found is None else found.version


def settle(cache_dir: Path, seen: str | None) -> None:
    """The index was compared with the pages after *seen* was read: nothing is owed.

    A mark that changed since *seen* belongs to a later change and stays.
    """
    page_changes.settled()
    if seen is None or current(cache_dir) != seen:
        return
    try:
        local.state("index_refresh_owed", cache_dir=cache_dir).delete()
    except (OSError, local.LocalRefusal) as exc:
        log.warning("could not remove the index-refresh mark: %s", exc)
