# SPDX-License-Identifier: Apache-2.0
"""Whether a merge proposal names a source that is already a tombstone (athenaeum#4154).

A leaf: the proposal writer, the reasoning screen and the audit sampler all ask
this, and none of them may import the queue code that answers the larger
question (:mod:`athenaeum.queue_tombstones`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

from athenaeum import storage
from athenaeum.models import (
    TOMBSTONE_STATUS,
    is_tombstone,
    parse_frontmatter,
    tombstone_target,
)


def is_folded(meta: Mapping[str, object] | None) -> bool:
    """A fold tombstone, by the engine's own test (not merely a ``folded_into`` key)."""
    if not meta:
        return False
    return meta.get("status") == TOMBSTONE_STATUS or tombstone_target(meta) is not None


def _read_meta(source: str) -> dict[str, object] | None:
    path = Path(source).expanduser()
    try:
        raw = storage.dir_view(path.parent).pages.read(path.name)
        if raw is None:
            return None
        return parse_frontmatter(raw.decode("utf-8"))[0]
    except (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal):
        return None


def tombstoned_sources(sources: Iterable[str]) -> list[str]:
    """The entries of *sources* that are readable tombstone pages.

    A missing or unreadable source is not reported: it is not known to be a
    tombstone. A relative path that does not resolve is left alone likewise.
    """
    return [s for s in sources if is_tombstone(_read_meta(s))]


def sources_are_settled(sources: Iterable[str]) -> bool:
    """Whether the pages need no decision: any is folded, or all are tombstones.

    One reversibly ``retired`` page beside a live one is not settled.
    """
    metas = [_read_meta(s) for s in sources]
    return any(is_folded(m) for m in metas) or (
        bool(metas) and all(is_tombstone(m) for m in metas)
    )
