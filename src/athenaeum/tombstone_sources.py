# SPDX-License-Identifier: Apache-2.0
"""Whether a merge proposal names a source that is already a tombstone (athenaeum#4154).

A leaf: the proposal writer, the reasoning screen and the audit sampler all ask
this, and none of them may import the queue code that answers the larger
question (:mod:`athenaeum.queue_tombstones`).
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from athenaeum import storage
from athenaeum.models import is_tombstone, parse_frontmatter


def tombstoned_sources(sources: Iterable[str]) -> list[str]:
    """The entries of *sources* that are readable tombstone pages.

    A missing or unreadable source is not reported: it is not known to be a
    tombstone. A relative path that does not resolve is left alone likewise.
    """
    found: list[str] = []
    for source in sources:
        path = Path(source).expanduser()
        try:
            raw = storage.dir_view(path.parent).pages.read(path.name)
            if raw is None:
                continue
            meta, _ = parse_frontmatter(raw.decode("utf-8"))
        except (OSError, ValueError, storage.BackendKeyError, storage.local.LocalRefusal):
            continue
        if is_tombstone(meta):
            found.append(source)
    return found
