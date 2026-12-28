# SPDX-License-Identifier: Apache-2.0
"""The one place that decides where an erasure-class write goes (athenaeum#3526).

Erasure-class content (a page derived from erasure-class basis, an answer that
re-ingests an off-corpus recall, a retention-pack erasure page, an erasure-class
verdict) must never land in the ordinary, git-tracked corpus. This module is the
seam's decision: a writer hands it the bytes and says what they are, and the bytes
go to the configured off-corpus location, or the write is **refused** with
:class:`ErasureRouteRefused` and nothing is written anywhere. A writer outside the
storage package no longer resolves the off-corpus root, adapter or store to choose a
location itself; it asks this module, or reads through
:func:`athenaeum.off_corpus.off_corpus_root` (a read-side address, not a write
target).

Operator ruling (athenaeum#3526, 2026-12-14): refuse. The warn-and-keep fallbacks
that wrote such content into the ordinary corpus when no off-corpus location is
configured are gone. To configure one, set ``off_corpus.enabled: true`` and
``off_corpus.adapter`` to a ``storage.adapters`` surface whose root lies outside the
knowledge root (``docs/reference/configuration.md`` "Off-corpus store").

What counts as erasure-class stays the classifiers' decision
(:mod:`athenaeum.erasure`); this module decides only the location.

Layering: the storage seam. It imports :mod:`athenaeum.config` and the storage
modules below it, never :mod:`athenaeum.off_corpus` (which delegates here) or
:mod:`athenaeum.search`; the index rebuild that follows an erasure stays with the
caller.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from athenaeum.config_core import StorageConfigError
from athenaeum.storage import local
from athenaeum.storage.filestore import FilesystemStore, Store, StoreKey
from athenaeum.storage.routing import StorageAdapter, available_adapters, placement_for
from athenaeum.storage_settings import resolve_off_corpus_enabled

__all__ = [
    "LEDGER_DIRNAME",
    "ErasureRouteRefused",
    "OffCorpusConfigError",
    "append_erasure_class_ledger",
    "append_erasure_class_verdict",
    "off_corpus_adapter_for",
    "off_corpus_configured",
    "off_corpus_page_stems",
    "off_corpus_root_for",
    "off_corpus_store_for",
    "route_erasure_class_write",
]

#: Ledger-shard directory name in the off-corpus store; mirrors the in-git verdict
#: ledger's own directory name so the two shards read as one concept at two places.
LEDGER_DIRNAME = "_verdicts"


class OffCorpusConfigError(ValueError):
    """Raised when ``off_corpus.*`` config is missing, unknown, or names a
    surface that resolves inside the git working tree (D6: fail closed,
    loudly -- mirrors :class:`athenaeum.storage.StorageConfigError`)."""


class ErasureRouteRefused(OffCorpusConfigError):
    """An erasure-class write was refused: no off-corpus location is configured.

    Nothing was written, to the corpus or anywhere else. A subclass of
    :class:`OffCorpusConfigError`, the error these paths raised before the refusal
    was named, so an existing ``except OffCorpusConfigError`` still catches it.
    """

    def __init__(self, subject: str) -> None:
        self.subject = subject
        super().__init__(
            f"erasure-class write refused: {subject}; no off-corpus location is "
            "configured (off_corpus.enabled=false), and erasure-class content is never "
            "written to the ordinary corpus. Set off_corpus.enabled and off_corpus.adapter "
            "(docs/reference/configuration.md 'Off-corpus store')"
        )


def off_corpus_adapter_for(config: dict[str, Any] | None) -> StorageAdapter | None:
    """The configured off-corpus adapter; ``None`` when off-corpus is disabled.

    Raises :class:`OffCorpusConfigError` when enabled but ``off_corpus.adapter`` is
    unset or names an adapter ``storage.adapters`` does not know (never a silent
    fallback).
    """
    if not resolve_off_corpus_enabled(config):
        return None
    # The placement table says where erasure-class records go (athenaeum#3526); a
    # configuration whose placement settings disagree has no answer, so it is refused.
    try:
        name = placement_for(config, erasure=True).location
    except StorageConfigError as exc:
        raise OffCorpusConfigError(str(exc)) from exc
    if not name:
        raise OffCorpusConfigError(
            "off_corpus.enabled is true but off_corpus.adapter names no "
            "storage.adapters entry — set off_corpus.adapter to the name of "
            "the storage.adapters surface that backs the off-corpus store "
            "(see docs/reference/configuration.md 'Off-corpus store')"
        )
    adapters = available_adapters(config)
    adapter = adapters.get(name)
    if adapter is None:
        raise OffCorpusConfigError(
            f"off_corpus.adapter names unknown storage adapter {name!r}; "
            f"known adapters: {sorted(adapters)}"
        )
    return adapter


def off_corpus_configured(config: dict[str, Any] | None, knowledge_dir: Path | None = None) -> bool:
    """Whether an erasure-class write has an off-corpus location to go to.

    With *knowledge_dir* the root is validated too (:func:`off_corpus_root_for`), so a
    root inside the knowledge root raises :class:`OffCorpusConfigError` as the write would.
    Without it only the adapter is resolved. A predicate for a caller that must decide
    before it has anything to write; the write itself still goes through
    :func:`route_erasure_class_write`.
    """
    if knowledge_dir is None:
        return off_corpus_adapter_for(config) is not None
    return off_corpus_root_for(config, knowledge_dir) is not None


def off_corpus_root_for(config: dict[str, Any] | None, knowledge_dir: Path) -> Path | None:
    """The off-corpus surface's validated on-disk root; ``None`` when disabled.

    Raises :class:`OffCorpusConfigError` when the root resolves to *knowledge_dir* or
    beneath it: a genuine erasure needs a root outside the git working tree.
    """
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        return None
    resolved_knowledge_root = local.probe(Path(knowledge_dir)).resolved
    root = local.probe(adapter.resolve_root(resolved_knowledge_root)).resolved
    try:
        inside = local.is_within(root, resolved_knowledge_root)
    except local.LocalRefusal:
        inside = True  # not provably outside: fail closed
    if inside:
        raise OffCorpusConfigError(
            f"off_corpus adapter {adapter.name!r} surface_root {root} resolves "
            f"inside knowledge_root {resolved_knowledge_root} — an off-corpus "
            "surface must live OUTSIDE the git working tree for a delete to be "
            "a true erasure (docs/extending/whole-store-adapter-design.md §4.4/§8); set "
            "storage.adapters.<name>.surface_root to an absolute path outside "
            "the knowledge root"
        )
    return root


def off_corpus_store_for(config: dict[str, Any] | None, knowledge_dir: Path) -> Store | None:
    """The off-corpus :class:`~athenaeum.storage.filestore.Store`; ``None`` when disabled.

    Constructed with the off-corpus root itself as its ``knowledge_root``, so its
    ``versioned`` capability reads ``False`` and ``purgeable`` ``True`` for a physically
    correct reason.
    """
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        return None
    root = off_corpus_root_for(config, knowledge_dir)
    assert root is not None  # off_corpus_adapter_for already returned non-None
    return FilesystemStore(root, {adapter.name: root})


def route_erasure_class_write(
    config: dict[str, Any] | None,
    knowledge_dir: Path,
    key: str,
    data: bytes,
    *,
    subject: str,
) -> None:
    """Write erasure-class *data* at *key* in the off-corpus store, or refuse.

    *subject* names what is being written, never its content (a page filename, an
    entity). Raises :class:`ErasureRouteRefused` when no off-corpus location is
    configured: nothing is written. An invalid ``off_corpus.*`` configuration raises
    :class:`OffCorpusConfigError` as always.
    """
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        raise ErasureRouteRefused(subject)
    store = off_corpus_store_for(config, knowledge_dir)
    assert store is not None  # the adapter resolved
    store.put(StoreKey(surface=adapter.name, key=key), data)


def append_erasure_class_ledger(
    config: dict[str, Any] | None,
    knowledge_dir: Path,
    key: str,
    data: bytes,
    *,
    subject: str,
) -> None:
    """Append *data* to the ledger shard *key* in the off-corpus store, or refuse."""
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        raise ErasureRouteRefused(subject)
    store = off_corpus_store_for(config, knowledge_dir)
    assert store is not None
    store.append(StoreKey(surface=adapter.name, key=key), data)


def append_erasure_class_verdict(
    config: dict[str, Any] | None,
    knowledge_dir: Path,
    entry_dict: dict[str, Any],
    *,
    at: str,
    facade: Any = None,
) -> Path:
    """Append one verdict entry to the off-corpus ledger shard, or refuse.

    The shard is ``_verdicts/<YYYY-MM>.jsonl``, partitioned by the verdict's *at*
    date as the in-git ledger is. With a *facade* (a
    :class:`athenaeum.storage.StorageFacade`) the append goes through it at the same
    path. Returns the shard's path. Raises :class:`ErasureRouteRefused` when off-corpus
    is not configured.
    """
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        raise ErasureRouteRefused("an erasure-class verdict")
    month = (at or date.today().isoformat())[:7]
    line = (json.dumps(entry_dict, separators=(",", ":")) + "\n").encode("utf-8")
    shard = f"{LEDGER_DIRNAME}/{month}.jsonl"
    if facade is not None:
        off_corpus_root_for(config, knowledge_dir)  # still refuses a root inside the knowledge root
        facade.pages.append(shard, line, location=adapter.name, whole_lines=True)
    else:
        store = off_corpus_store_for(config, knowledge_dir)
        assert store is not None
        store.append(StoreKey(surface=adapter.name, key=shard), line)
    root = off_corpus_root_for(config, knowledge_dir)
    assert root is not None
    return root / LEDGER_DIRNAME / f"{month}.jsonl"


def off_corpus_page_stems(config: dict[str, Any] | None, knowledge_dir: Path) -> list[str]:
    """File stems of every object in the off-corpus store; ``[]`` when disabled.

    The erasure-class slug set the taint classifier checks a page's basis against: a
    page already held off-corpus is erasure-class.
    """
    adapter = off_corpus_adapter_for(config)
    if adapter is None:
        return []
    store = off_corpus_store_for(config, knowledge_dir)
    assert store is not None
    return [Path(meta.key.key).stem for meta in store.iter_meta(adapter.name)]
