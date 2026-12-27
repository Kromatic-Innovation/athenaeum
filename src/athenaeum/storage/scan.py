# SPDX-License-Identifier: Apache-2.0
"""The one scan an index build makes of its folders, on disk or in memory."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from athenaeum.storage.filestore import ObjectMeta, StoreKey
from athenaeum.storage.routing import open_store
from athenaeum.storage.wiki_dir import dir_view, in_memory, scan_checks

__all__ = ["ScanStore"]


class ScanStore:
    """The listing and batch reads an index build makes of its folders (athenaeum#3221).

    One object over named folders: a folder on disk is answered by
    :class:`~athenaeum.storage.filestore.FilesystemStore`, one a live store keeps in memory
    through its own store, both in the shapes the index build compares.
    """

    def __init__(self, base: Path, roots: Mapping[str, Path]) -> None:
        self._held = {name: root for name, root in roots.items() if in_memory(root)}
        on_disk = {name: root for name, root in roots.items() if name not in self._held}
        self._disk = open_store(None, base, extra_surfaces=on_disk)

    def iter_meta(self, surface: str) -> Iterator[ObjectMeta]:
        """What the folder *surface* holds, at any depth, by name."""
        root = self._held.get(surface)
        if root is None:
            yield from self._disk.iter_meta(surface)
            return
        for meta in dir_view(root).files.list():
            yield ObjectMeta(StoreKey(surface, meta.key.name), meta.version, meta.size)

    def meta_of(self, key: StoreKey) -> ObjectMeta | None:
        """What :meth:`iter_meta` says of the one object *key*, without listing."""
        root = self._held.get(key.surface)
        if root is None:
            return self._disk.meta_of(key)
        meta = dir_view(root).files.meta(key.key)
        return None if meta is None else ObjectMeta(key, meta.version, meta.size)

    def read_many(self, keys: Sequence[StoreKey]) -> Mapping[StoreKey, bytes]:
        """The bytes of *keys*; a missing one is left out."""
        out: dict[StoreKey, bytes] = {}
        once_per_scan: dict[Any, Any] = {}
        for key in keys:
            root = self._held.get(key.surface)
            if root is None:
                continue
            with scan_checks(once_per_scan):
                data = dir_view(root).files.read(key.key)
            if data is not None:
                out[key] = data
        out.update(self._disk.read_many([k for k in keys if k.surface not in self._held]))
        return out
