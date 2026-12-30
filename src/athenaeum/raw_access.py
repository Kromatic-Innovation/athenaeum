# SPDX-License-Identifier: Apache-2.0
"""Which raw files a caller of the server is shown (athenaeum#4486).

``recall`` and the listing of entities also find raw files: memory files, and notes that wait
to be compiled. One that a privacy rule for whole pages picks is shown to those who may read
the private store the rule names, as its page would be. Its readers ask here before they
rank, count or cut anything.

A raw file that says no label is shown, also while a rule for a label keeps it out of commits
because its page may turn out to be private.

Layering: tier 4, records.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.storage import IndexedRoot, as_indexed_surface

__all__ = ["raw_files_shown"]

#: How much of a file is read for its frontmatter.
_HEAD_BYTES = 1 << 16


@functools.lru_cache(maxsize=8192)
def _stores_of(path: str, stamp: Any, rules: Any) -> frozenset[str] | None:
    """The private stores the rules name for the file at *path*, whose stamp is *stamp*;
    ``None`` when it cannot be read."""
    try:
        data = storage.read_file(path, _HEAD_BYTES)
    except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
        return None
    if data is None:
        return None
    text = data.decode("utf-8", "replace")
    picked = storage.raw_file_rules(rules, Path(path).name, text)
    return frozenset(rule.store for rule in picked)


def raw_files_shown(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    indexed_roots: Iterable[IndexedRoot],
) -> Callable[[str], bool] | None:
    """Whether the ambient caller is shown the indexed file with a given name; ``None`` when
    no rule keeps any from them. A name outside the raw folders is always shown."""
    rules = storage.label_rules(config)
    closed = {
        name
        for name in {rule.store for rule in rules.rules}
        if store.read_refusal(name) is not None
    }
    if not closed:
        return None
    folders = {s.prefix: s.root for s in map(as_indexed_surface, indexed_roots) if s.intake}
    once: dict[Any, Any] = {}

    @functools.cache
    def shown(name: str) -> bool:
        prefix, _, rest = name.partition("/")
        if not rest or prefix not in folders:
            return True
        path = folders[prefix] / rest
        try:
            with storage.scan_checks(once):
                stamp = storage.dir_view(path.parent).files.stamp(path.name)
                stores = _stores_of(str(path), stamp, rules)
        except (OSError, storage.local.LocalRefusal, storage.BackendKeyError):
            return False
        return stores is not None and stores.isdisjoint(closed)

    return shown
