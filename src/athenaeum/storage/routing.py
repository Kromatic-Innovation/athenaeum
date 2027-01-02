# SPDX-License-Identifier: Apache-2.0
"""Pluggable storage-surface layer — entity class → surface + corpus policy (issue athenaeum#429).

This module generalizes the "PII lives on an excluded path" idea (athenaeum#427) into a
**config-swappable storage-adapter layer**. Each *entity class* (the wiki
frontmatter ``type:`` — ``person``, ``concept``, ``reference``, a future
``pii`` class, …) resolves to a **storage surface**: a ``backing_store`` plus a
``corpus_policy`` declaring whether that surface participates in the embedded /
recallable / merge-eligible corpus. Which surface a class maps to is a
**configuration choice, changeable later** — not a hardcoded path.

Two adapters ship built in:

``wiki-markdown-embedded`` (the default)
    The current behavior, unchanged. Backing store is the flat markdown
    ``wiki/`` tree; corpus policy is all-true (embedded + recallable +
    merge-eligible). **Every entity class maps here unless config says
    otherwise**, so a knowledge base with no ``storage:`` config behaves
    byte-for-byte as it did before this layer existed — "the wiki is just the
    default adapter."

``excluded``
    A surface OUTSIDE ``wiki/`` (default ``excluded/``) whose corpus policy is
    all-false: nothing on it is embedded, recalled, or merged. This is what
    athenaeum#427's PII / archival-contact surface consumes — routed through this
    adapter, **not a hardcoded exclusion path**. Because an excluded surface's
    root lives outside the corpus scanners' search set (``wiki/`` + configured
    ``recall.extra_intake_roots``), its pages are excluded from embed / recall /
    merge **by construction** — the fail-closed property athenaeum#427 requires.

Adding a new surface (a new store or a new corpus policy) is **config + an
adapter registration, no core change**: define it under ``storage.adapters`` in
``athenaeum.yaml`` (or call :func:`register_adapter` from code) and map an
entity class to it under ``storage.mapping``. The deferred skill-file-sync
surface (athenaeum#426's out-of-scope idea) is a future consumer of exactly this seam.

Naming note — this is a STORAGE-surface adapter, a different concept from the
source → raw-intake *adapter* documented in ``docs/extending/adapter-contract.md`` and
the bundled ``adapter-authoring`` skill. An intake adapter turns an external
source into ``raw/`` files; a storage adapter governs where a compiled entity
class is persisted and whether that surface joins the corpus. They sit on
opposite ends of the pipeline and never collide.

Like :class:`athenaeum.search.SearchBackend` and
:func:`athenaeum.provider.build_llm_client`, this is an INTERNAL seam: it is
importable but not part of the stable ``__all__`` surface, and its signatures
may change between minor releases until the extension point is promoted with a
companion ``docs/extending/storage-adapter-contract.md``.

Layering: L1 (data model — storage-surface resolution for wiki entity
classes). Imports :mod:`athenaeum.storage.filestore` (L0) for the actual write and
:mod:`athenaeum.config` (L2) to resolve adapters/mapping — the one place in
this module's assigned L0/L1 set that legitimately reaches up to L2, because
"which surface a class maps to" is explicitly a config-owned decision (see
above). Factoring rule: this module owns ONLY surface resolution + the
generic write-through-the-resolved-surface path; it must never itself decide
corpus policy for a specific entity beyond what ``storage.mapping`` says.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

import athenaeum.storage.registry as _registry
from athenaeum import privacy_rules
from athenaeum._rights_port import store_rights_resolver
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.config_core import StorageConfigError, UnusableConfig
from athenaeum.owner_settings import resolve_owner_asserter
from athenaeum.page_labels import LabelConfigError, labelled, labels_of
from athenaeum.storage import keep_local, load_config, local, paths
from athenaeum.storage.backend import page_changes
from athenaeum.storage.backends.gitexec import set_repo_hooks_and_signing
from athenaeum.storage.config_file import settings_in_file
from athenaeum.storage.declared_type import fold_type
from athenaeum.storage.filestore import (
    FilesystemStore,
    ReadOnlySurfaceError,
    Store,
    atomic_write_text,
)
from athenaeum.storage.placement import (
    Placement,
    PlacementConflictError,
    PlacementTable,
    build_placement_table,
)
from athenaeum.storage.raw_hold import STORE_RAW_DIRNAME, RawHold, make_raw_hold
from athenaeum.storage_settings import (
    ALL_PAGE_TYPES,
    HISTORY_VALUES,
    PREVIOUS_READ_MAPPING,
    PRIVATE_RECORD_CLASS,
    class_shorthand_rules,
    known_class_fields,
    resolve_hold_unscreened_raw,
    resolve_sensitivity_routing,
    resolve_storage_adapters,
    resolve_storage_git_hooks_and_signing,
    resolve_storage_history,
    resolve_storage_mapping,
    resolve_storage_routes,
)

# One-directional edge, real (not deferred): athenaeum.storage.filestore (L0/L1) imports
# NOTHING from this module (see its module docstring's "Layering" note), so
# this module importing athenaeum.storage.filestore here carries no cycle —
# tests/test_import_graph_acyclic.py's zero-tolerance SCC guard (baseline
# pinned to `[]` since issue athenaeum#640) would fail loudly if it did.

if TYPE_CHECKING:
    from athenaeum.storage.wiki_dir import DirView


@dataclass(frozen=True)
class CorpusPolicy:
    """Whether a storage surface participates in each corpus capability.

    The three capabilities are orthogonal:

    * ``embedded`` — pages are indexed into the FTS5 / vector store.
    * ``recallable`` — pages are eligible to be returned by ``recall``.
    * ``merge_eligible`` — pages may be proposed for wiki-dedup consolidation.

    The default surface (``wiki``) is all-true; the ``excluded`` surface is
    all-false. A partially-specified custom adapter FAILS CLOSED — an omitted
    capability defaults to ``False`` (see :func:`_policy_from_mapping`) so a
    typo can never accidentally leak a surface into recall.
    """

    embedded: bool
    recallable: bool
    merge_eligible: bool

    @classmethod
    def all(cls) -> "CorpusPolicy":
        """Full corpus participation — the default wiki surface."""
        return cls(embedded=True, recallable=True, merge_eligible=True)

    @classmethod
    def none(cls) -> "CorpusPolicy":
        """No corpus participation — the excluded surface (athenaeum#427)."""
        return cls(embedded=False, recallable=False, merge_eligible=False)

    @property
    def in_corpus(self) -> bool:
        """True when the surface participates in ANY corpus capability."""
        return self.embedded or self.recallable or self.merge_eligible


@dataclass(frozen=True)
class StorageAdapter:
    """A resolved storage surface: where a class lives + its corpus policy.

    ``surface_root`` is a path relative to the knowledge root (``"wiki"`` for
    the default surface, ``"excluded"`` for the built-in excluded surface). An
    absolute value is honored verbatim, so an operator can point a surface at a
    location entirely outside the knowledge tree.
    """

    name: str
    backing_store: str
    surface_root: str
    corpus_policy: CorpusPolicy
    #: Whether a delete on this surface is a true erasure (design note §4.5
    #: R2, athenaeum#2615). Defaults to ``True`` — what every surface has
    #: always been. ``purgeable: false`` in config declares the surface
    #: non-purgeable, so a destructive operation on it is refused unless the
    #: surface is also versioned (inside a git working tree).
    purgeable: bool = True
    #: ``read_only: true`` in config declares the surface a mount this install
    #: pulls and indexes but never writes (athenaeum#2621). Every write path
    #: refuses it with :class:`ReadOnlySurfaceError`. Default ``False``.
    read_only: bool = False
    #: How widely the pages on this surface are shared (athenaeum#2619):
    #: higher = more widely shared. ``0`` (the default, and the built-in wiki
    #: surface's fixed rank) is the most private. A page may not link to a
    #: page on a LOWER-ranked (more private) surface; an unranked deployment
    #: has every surface at 0, so nothing is refused.
    visibility: int = 0
    #: ``sync_mode: fast_forward`` in config narrows a store that declares
    #: ``integrate`` so this install never merges (athenaeum#2935, design note
    #: §3.3). ``integrate`` here can never widen: a store that does not declare
    #: it ignores the local value and reports that. ``None`` (default) = follow
    #: the store's declaration.
    sync_mode: str | None = None
    #: ``store_id`` in config names the store this entry mounts (access S4,
    #: design note §5). When set, a fetched declaration carrying a different id
    #: refuses the mount. ``None`` (default) = no id pinned, nothing compared.
    store_id: str | None = None
    #: ``opaque_filenames: true`` in config makes every NEW page written to this
    #: surface carry a uid-only file name (``<uid>.md``) instead of
    #: ``<uid>-<slug-of-name>.md``, so a listing of the store does not reveal whose
    #: records it holds (athenaeum#3077). Pages already on disk keep their names.
    #: Default ``False`` (today's names).
    opaque_filenames: bool = False
    #: ``sensitive: true`` in config marks the location a vault: a read of a
    #: value held here returns a redaction marker unless the caller sets the
    #: read flag (athenaeum#3161). It is a separate place with a read gate, NOT
    #: encryption. A sensitive location is never in the main index, so every
    #: ``corpus_policy`` capability must be false. Default ``False``; the
    #: built-in :data:`EXCLUDED` location is sensitive.
    sensitive: bool = False
    #: ``history: git | none`` in config overrides ``storage.history`` for this
    #: one location (athenaeum#3160), so a location that is its own git
    #: repository keeps its own history while the rest of the installation has
    #: none, or the reverse. ``None`` (default) = follow the installation.
    history: str | None = None
    #: ``backend: files | git | memory`` in config names the facade backend that
    #: holds this location (athenaeum#3237). ``None`` (default) = ``git`` when the
    #: location declares git history and a repository exists, else ``files``. The
    #: legacy store (:func:`open_store`) holds files only and refuses ``memory``.
    backend: str | None = None

    def resolve_root(self, knowledge_root: Path) -> Path:
        """Absolute on-disk root for this surface under *knowledge_root*."""
        candidate = Path(self.surface_root).expanduser()
        if candidate.is_absolute():
            return candidate
        return knowledge_root / candidate


# ---------------------------------------------------------------------------
# Built-in adapters
# ---------------------------------------------------------------------------

#: The default adapter every entity class maps to absent explicit config.
#: Backed by the flat ``wiki/`` markdown tree, full corpus participation —
#: expresses today's behavior so an unconfigured base is byte-identical.
DEFAULT_ADAPTER_NAME = "wiki-markdown-embedded"

WIKI_MARKDOWN_EMBEDDED = StorageAdapter(
    name=DEFAULT_ADAPTER_NAME,
    backing_store="wiki-markdown",
    surface_root="wiki",
    corpus_policy=CorpusPolicy.all(),
)

#: The built-in excluded surface athenaeum#427's PII / archival-contact pages consume.
#: Lives OUTSIDE ``wiki/`` (so it is excluded by construction) with no corpus
#: participation.
EXCLUDED = StorageAdapter(
    name="excluded",
    backing_store="markdown",
    surface_root="excluded",
    corpus_policy=CorpusPolicy.none(),
    sensitive=True,
)

_BUILTIN_ADAPTERS: dict[str, StorageAdapter] = {
    WIKI_MARKDOWN_EMBEDDED.name: WIKI_MARKDOWN_EMBEDDED,
    EXCLUDED.name: EXCLUDED,
}

#: Code-registered custom adapters (the in-process extension point). Separate
#: from builtins so :func:`register_adapter` can never clobber the default
#: surface, and from config-defined adapters so precedence stays legible.
_REGISTERED_ADAPTERS: dict[str, StorageAdapter] = {}


def _require_vault_not_in_corpus(adapter: StorageAdapter) -> None:
    """Refuse a sensitive location with any corpus capability: a vault is never indexed."""
    if adapter.sensitive and adapter.corpus_policy.in_corpus:
        raise StorageConfigError(
            f"storage.adapters.{adapter.name} is sensitive but its corpus_policy "
            "has a capability set to true; a sensitive location is never in the "
            "main index -- set embedded, recallable and merge_eligible to false"
        )


def register_adapter(adapter: StorageAdapter, *, replace: bool = False) -> None:
    """Register a custom storage adapter in-process (the code extension point).

    The complement to the ``storage.adapters`` YAML block: a consumer that
    ships an adapter in code (e.g. athenaeum#426's skill-file-sync surface) registers it
    here so it becomes resolvable by name in ``storage.mapping`` — no change to
    the embed / recall / merge core required.

    A built-in adapter name (``wiki-markdown-embedded``, ``excluded``) can never
    be shadowed. Re-registering a custom name raises unless *replace* is set, so
    two consumers silently colliding on a name is a loud error, not a
    last-write-wins surprise.
    """
    _require_vault_not_in_corpus(adapter)
    if adapter.name in _BUILTIN_ADAPTERS:
        raise StorageConfigError(
            f"cannot register adapter {adapter.name!r}: it shadows a built-in adapter"
        )
    if adapter.name in _REGISTERED_ADAPTERS and not replace:
        raise StorageConfigError(
            f"adapter {adapter.name!r} is already registered "
            "(pass replace=True to override)"
        )
    _REGISTERED_ADAPTERS[adapter.name] = adapter


def _coerce_bool(value: Any, *, default: bool) -> bool:
    """Coerce a YAML policy value to bool, falling back to *default*.

    Only real ``bool`` values (and the literal strings ``true``/``false``,
    since YAML sometimes hands back strings for quoted values) are honored;
    anything else uses *default* — the fail-closed ``False`` for an omitted
    capability. ``bool`` is deliberately NOT derived from arbitrary truthiness
    (``1``/``"yes"``) so a malformed value never accidentally opens a surface.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return default


def _policy_from_mapping(raw: Any) -> CorpusPolicy:
    """Build a :class:`CorpusPolicy` from a config ``corpus_policy`` mapping.

    FAIL-CLOSED: each capability defaults to ``False`` when omitted or
    malformed. A custom surface participates in the corpus only where it
    explicitly opts in — a half-written policy excludes, it does not leak.
    """
    if not isinstance(raw, dict):
        return CorpusPolicy.none()
    return CorpusPolicy(
        embedded=_coerce_bool(raw.get("embedded"), default=False),
        recallable=_coerce_bool(raw.get("recallable"), default=False),
        merge_eligible=_coerce_bool(raw.get("merge_eligible"), default=False),
    )


def _visibility_from_config(name: str, raw: Any) -> int:
    """The ``visibility`` rank of one adapter entry: absent -> 0, else a non-negative int."""
    if raw is None:
        return 0
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise StorageConfigError(
            f"storage.adapters.{name}.visibility must be a non-negative integer, "
            f"got {raw!r}"
        )
    return raw


# ---------------------------------------------------------------------------
# Store implementation registry (athenaeum#3165)
# ---------------------------------------------------------------------------

#: The ``backing_store`` names that resolve to the filesystem implementation.
#: They cannot be shadowed by :func:`register_store_backend`.
BUILTIN_BACKING_STORES: tuple[str, ...] = ("markdown", "wiki-markdown")

#: The ``backend`` values the storage facade can build a location from
#: (athenaeum#3237); mixed values across locations are allowed.
FACADE_BACKENDS: tuple[str, ...] = ("files", "git", "memory")


def main_store_backend(config: dict[str, Any] | None) -> str | None:
    """``storage.backend``: the backend of the main store, or ``None`` when unset.

    ``memory`` (athenaeum#3517) makes the storage facade keep the knowledge root in a
    :class:`~athenaeum.storage.backends.memory.MemoryBackend` and create nothing on
    disk. ``files`` and ``git`` say nothing new: ``storage.history`` still decides
    between them. Any other value is a :class:`StorageConfigError`.
    """
    storage_cfg = config.get("storage") if isinstance(config, dict) else None
    raw = storage_cfg.get("backend") if isinstance(storage_cfg, dict) else None
    if raw is None:
        return None
    if raw not in FACADE_BACKENDS:
        raise StorageConfigError(
            f"storage.backend must be one of {list(FACADE_BACKENDS)}, got {raw!r}"
        )
    return str(raw)


@dataclass(frozen=True)
class StoreBuildSpec:
    """Everything :func:`open_store` hands a registered store factory.

    One spec describes ONE store instance that addresses every location this
    configuration makes available. *roots* maps surface name to resolved root
    directory; implementations with no filesystem backing may ignore it.
    """

    config: dict[str, Any] | None
    knowledge_root: Path
    roots: Mapping[str, Path]
    non_purgeable_surfaces: frozenset[str]
    read_only_surfaces: frozenset[str]
    history: str
    surface_history: Mapping[str, str]
    write_gate: Callable[[str], str | None]


StoreFactory = Callable[[StoreBuildSpec], Store]

#: Code-registered implementations, keyed by ``backing_store`` name. The
#: built-in filesystem names are deliberately absent: they are handled inside
#: :func:`open_store`, the one place ``FilesystemStore`` is constructed.
_STORE_BACKENDS: dict[str, StoreFactory] = {}


def register_store_backend(name: str, factory: StoreFactory) -> None:
    """Register a store implementation under the ``backing_store`` value *name*.

    *factory* receives a :class:`StoreBuildSpec` and returns a
    :class:`~athenaeum.storage.filestore.Store`. Adapters whose ``backing_store`` is *name*
    then share the one instance :func:`open_store` builds through it. The
    built-in names (``markdown``, ``wiki-markdown``) cannot be shadowed, and a
    name already registered raises rather than being silently replaced.
    """
    if not isinstance(name, str) or not name.strip():
        raise StorageConfigError("store backend name must be a non-empty string")
    name = name.strip()
    if name in BUILTIN_BACKING_STORES:
        raise StorageConfigError(
            f"cannot register store backend {name!r}: it shadows a built-in "
            "filesystem implementation"
        )
    if name in _STORE_BACKENDS:
        raise StorageConfigError(f"store backend {name!r} is already registered")
    _STORE_BACKENDS[name] = factory


def unregister_store_backend(name: str) -> None:
    """Remove a registration made by :func:`register_store_backend` (no-op if absent)."""
    _STORE_BACKENDS.pop(name, None)


def known_backing_stores() -> tuple[str, ...]:
    """Every ``backing_store`` value that currently resolves, built-ins first."""
    return BUILTIN_BACKING_STORES + tuple(sorted(_STORE_BACKENDS))


def _validate_backing_store(value: str, key: str) -> str:
    """*value* (stripped) when it names a known implementation, else a loud error."""
    value = value.strip()
    if value not in BUILTIN_BACKING_STORES and value not in _STORE_BACKENDS:
        known = ", ".join(repr(n) for n in known_backing_stores())
        raise StorageConfigError(
            f"{key} is {value!r}, which is not a known store implementation. "
            f"Known values: {known}. Write 'markdown' for files on a filesystem."
        )
    return value


def _validate_history(raw: Any, key: str) -> str:
    """*raw* when it is a valid history value (``git`` / ``none``), else a loud error."""
    if not isinstance(raw, str) or raw.strip() not in HISTORY_VALUES:
        raise StorageConfigError(f"{key} must be 'git' or 'none', got {raw!r}")
    return raw.strip()


_log = logging.getLogger(__name__)

#: Adapter names already warned about a redundant ``backing_store`` key, so
#: each warns once per process however often the config is resolved.
_REDUNDANT_BACKING_STORE_WARNED: set[str] = set()


def _warn_if_backing_store_redundant(name: str, raw: dict[str, Any]) -> None:
    """Warn once per process when ``backing_store: markdown`` sits beside ``backend``.

    With ``backend`` set, the reader below already defaults ``backing_store``
    to ``markdown``, so an explicit ``markdown`` builds the same adapter and
    the line can be deleted (athenaeum#3663). No other value warns:
    ``wiki-markdown`` changes ``StorageAdapter.backing_store``, a registered
    implementation has no ``backend`` equivalent, and with no ``backend`` the
    store backend is chosen when the store is opened. athenaeum never edits
    ``athenaeum.yaml``; this only reports.
    """
    if raw.get("backend") is None or "backing_store" not in raw:
        return
    value = raw["backing_store"]
    if not isinstance(value, str) or value.strip() != "markdown":
        return
    if name in _REDUNDANT_BACKING_STORE_WARNED:
        return
    _REDUNDANT_BACKING_STORE_WARNED.add(name)
    _log.warning(
        "storage.adapters.%s sets both backend and backing_store: markdown. "
        "backing_store is redundant here (it defaults to markdown when backend "
        "is set) and the line can be deleted; athenaeum does not edit the file.",
        name,
    )


def _adapter_from_config(name: str, raw: Any) -> StorageAdapter:
    """Build a :class:`StorageAdapter` from one ``storage.adapters`` entry."""
    if not isinstance(raw, dict):
        raise StorageConfigError(
            f"storage.adapters.{name} must be a mapping, got {type(raw).__name__}"
        )
    backend = raw.get("backend")
    if backend is not None and backend not in FACADE_BACKENDS:
        raise StorageConfigError(
            f"storage.adapters.{name}.backend must be one of {list(FACADE_BACKENDS)}, "
            f"got {backend!r}"
        )
    backing_store = raw.get("backing_store", "markdown" if backend is not None else None)
    _warn_if_backing_store_redundant(name, raw)
    surface_root = raw.get("surface_root")
    if not isinstance(backing_store, str) or not backing_store.strip():
        raise StorageConfigError(
            f"storage.adapters.{name}.backing_store must be a non-empty string"
        )
    backing_store = _validate_backing_store(
        backing_store, f"storage.adapters.{name}.backing_store"
    )
    if not isinstance(surface_root, str) or not surface_root.strip():
        raise StorageConfigError(
            f"storage.adapters.{name}.surface_root must be a non-empty string"
        )
    read_only = raw.get("read_only", False)
    if not isinstance(read_only, bool):
        raise StorageConfigError(
            f"storage.adapters.{name}.read_only must be a boolean (true/false), "
            f"got {read_only!r}"
        )
    sync_mode = raw.get("sync_mode")
    if sync_mode is not None and sync_mode not in ("fast_forward", "integrate"):
        raise StorageConfigError(
            f"storage.adapters.{name}.sync_mode must be 'fast_forward' or 'integrate', "
            f"got {sync_mode!r}"
        )
    store_id = raw.get("store_id")
    if store_id is not None and (not isinstance(store_id, str) or not store_id.strip()):
        raise StorageConfigError(
            f"storage.adapters.{name}.store_id must be a non-empty string, got {store_id!r}"
        )
    opaque_filenames = raw.get("opaque_filenames", False)
    if not isinstance(opaque_filenames, bool):
        raise StorageConfigError(
            f"storage.adapters.{name}.opaque_filenames must be a boolean (true/false), "
            f"got {opaque_filenames!r}"
        )
    sensitive = raw.get("sensitive", False)
    if not isinstance(sensitive, bool):
        raise StorageConfigError(
            f"storage.adapters.{name}.sensitive must be a boolean (true/false), "
            f"got {sensitive!r}"
        )
    history = raw.get("history")
    if history is not None:
        history = _validate_history(history, f"storage.adapters.{name}.history")
    adapter = StorageAdapter(
        name=name,
        read_only=read_only,
        history=history,
        backend=backend,
        opaque_filenames=opaque_filenames,
        sensitive=sensitive,
        sync_mode=sync_mode,
        store_id=store_id.strip() if store_id else None,
        backing_store=backing_store.strip(),
        surface_root=surface_root.strip(),
        corpus_policy=_policy_from_mapping(raw.get("corpus_policy")),
        purgeable=_coerce_bool(raw.get("purgeable"), default=True),
        visibility=_visibility_from_config(name, raw.get("visibility")),
    )
    _require_vault_not_in_corpus(adapter)
    return adapter


@dataclass(frozen=True)
class DeclaredSurface:
    """Where one adapter keeps its pages, for asking what is on disk."""

    name: str
    root: Path
    sensitive: bool
    #: The built-in excluded surface, whose folder is only made when first used.
    made_when_used: bool


def declared_surfaces(knowledge_root: Path, config: dict[str, Any] | None) -> list[DeclaredSurface]:
    """Every surface an adapter declares, built in or configured, indexed or not.

    For asking whether a page is anywhere on disk (athenaeum#4242); a write asks
    the store where it goes instead.
    """
    return [
        DeclaredSurface(
            name,
            adapter.resolve_root(knowledge_root),
            adapter.sensitive,
            name == EXCLUDED.name,
        )
        for name, adapter in available_adapters(config).items()
    ]


def available_adapters(config: dict[str, Any] | None) -> dict[str, StorageAdapter]:
    """Resolve every adapter available to this config, keyed by name.

    Precedence, lowest to highest: built-ins, then code-:func:`register_adapter`
    entries, then ``storage.adapters`` YAML definitions. A config or code
    adapter that reuses a BUILT-IN name raises :class:`StorageConfigError` — the
    default surfaces are protected so config can never silently redefine what
    ``wiki-markdown-embedded`` means.
    """
    adapters: dict[str, StorageAdapter] = dict(_BUILTIN_ADAPTERS)
    for name, adapter in _REGISTERED_ADAPTERS.items():
        adapters[name] = adapter
    for name, raw in resolve_storage_adapters(config).items():
        if name in _BUILTIN_ADAPTERS:
            raise StorageConfigError(
                f"storage.adapters.{name} shadows a built-in adapter — "
                "pick a different name"
            )
        adapters[name] = _adapter_from_config(name, raw)
    return adapters


def resolve_adapter_for_class(
    entity_class: str | None,
    config: dict[str, Any] | None,
) -> StorageAdapter:
    """Resolve the storage adapter for *entity_class* — the layer's entry point.

    Reads the ``storage.mapping`` (entity-class → adapter-name) table; a class
    with no explicit mapping (including ``None`` / empty) resolves to the
    default :data:`WIKI_MARKDOWN_EMBEDDED` surface, so default behavior is
    byte-identical. A mapping that names an unknown adapter raises
    :class:`StorageConfigError` (loud — never a silent fallback that could route
    an excluded class into the corpus).
    """
    cls = (entity_class or "").strip()
    adapter_name = DEFAULT_ADAPTER_NAME
    if cls:
        # The placement table says where a whole page type goes (athenaeum#3526); the
        # surface classes the field rules derive are not page types, so they are not in it.
        derived = None
        if cls.startswith(_ROUTE_SURFACE_PREFIX):
            derived = _route_tables(config)[0].get(cls)
        adapter_name = derived or placement_for(config, page_type=cls).location or adapter_name
    adapters = available_adapters(config)
    adapter = adapters.get(adapter_name)
    if adapter is None:
        raise StorageConfigError(
            f"storage.mapping routes class {cls!r} to unknown adapter "
            f"{adapter_name!r}; known adapters: {sorted(adapters)}"
        )
    return adapter


def chosen_private_root(
    config: dict[str, Any] | None,
    knowledge_root: Path,
    *,
    surface_class: str = PRIVATE_RECORD_CLASS,
) -> Path | None:
    """The folder *config* chooses for private records, ``None`` when it chooses none.

    ``None`` is the unconfigured case: the class resolves to the default ``wiki/``, where
    nothing private may go, so the attribution files use the built-in ``excluded``
    location instead and stay out of commits. Every part that has to know asks here: where
    the files are put, what a commit leaves out, whose rights decide, what doctor says.
    Raises :class:`StorageConfigError` for settings that do not resolve.
    """
    root = resolve_adapter_for_class(surface_class, config).resolve_root(knowledge_root)
    return None if same_folder(root, WIKI_MARKDOWN_EMBEDDED.resolve_root(knowledge_root)) else root


def uses_fallback(config: dict[str, Any] | None, knowledge_root: Path) -> bool:
    """Whether the attribution files of the store opened with *config* are in the built-in
    ``excluded`` location only because nobody chose a place for them.

    Nobody grants rights on a location nobody configured, so there the rights on the
    default location decide, as when the files were in its ``wiki/``. ``False`` whenever
    the settings cannot answer: the location's own rights then decide. With no *config*
    (``None`` or empty) the store's own file answers.
    """
    if isinstance(config, UnusableConfig):
        return False
    try:
        settings = config or settings_in_file(knowledge_root)
        return chosen_private_root(settings, knowledge_root) is None
    except StorageConfigError:
        return False


def same_folder(one: Path, other: Path) -> bool:
    try:
        return os.path.samefile(one, other)
    except OSError:  # one of them is not there yet
        return local.probe(one).resolved == local.probe(other).resolved


#: The chosen private folder of each store opened in this process, by knowledge root.
_PRIVATE_ROOTS: dict[str, Path | None] = {}
#: The settings each of them was opened with.
_OPENED_WITH: dict[str, dict[str, Any]] = {}


def note_private_root(config: dict[str, Any] | None, knowledge_root: Path) -> None:
    """Remember where a store being opened with *config* keeps private records, for a
    location that is not beside the store's ``athenaeum.yaml``. No config changes nothing."""
    if config is None:
        return
    key = os.path.abspath(knowledge_root)
    _PRIVATE_ROOTS.pop(key, None)
    _OPENED_WITH.pop(key, None)
    if isinstance(config, UnusableConfig):
        return  # the defaults standing in for settings nobody could read
    _OPENED_WITH[key] = config
    try:
        _PRIVATE_ROOTS[key] = chosen_private_root(config, Path(key))
    except StorageConfigError:
        pass  # no answer holds


def settings_over(folder: Path) -> list[tuple[Path, dict[str, Any]]]:
    """``(store root, settings)`` of each store whose location *folder* may be.

    As for :func:`_place_of`: beside an ``athenaeum.yaml`` the file on disk decides alone,
    else the settings of the stores opened in this process do. Raises for a file that
    cannot be used.
    """
    root = folder.parent
    if settings_in_file(root) is not None:
        return [(root, load_config(root, enforce_spend_ledger=False))]
    return [(Path(home), config) for home, config in _OPENED_WITH.items()]


def _place_of(folder: Path) -> keep_local.PlaceOf:
    """:func:`keep_local.set_place_of`'s answer.

    A folder beside an ``athenaeum.yaml`` is that store's, and the file on disk decides,
    not what a caller passed in. Any other folder is chosen only when a store opened in
    this process chose it.
    """
    root = folder.parent
    settings = settings_in_file(root)
    if settings is not None:
        chosen = chosen_private_root(settings, root)
    else:
        opened = [found for found in _PRIVATE_ROOTS.values() if found is not None]
        chosen = next((found for found in opened if same_folder(found, folder)), None)
        chosen = chosen or _PRIVATE_ROOTS.get(os.path.abspath(root))
    if chosen is None:
        unset = [Path(home) for home, found in _PRIVATE_ROOTS.items() if found is None]
        if any(same_folder(EXCLUDED.resolve_root(home), folder) for home in unset):
            return keep_local.PlaceOf.FALLBACK
        return keep_local.PlaceOf.UNKNOWN
    if same_folder(chosen, folder):
        return keep_local.PlaceOf.CHOSEN
    return keep_local.PlaceOf.ELSEWHERE


keep_local.set_place_of(_place_of)


def surface_visibility(name: str, config: dict[str, Any] | None) -> int:
    """The visibility rank of the surface called *name* (athenaeum#2619).

    *name* is a surface name as :class:`~athenaeum.storage.PageLocator` reports
    it: ``"wiki"`` for the default surface (an alias of
    :data:`DEFAULT_ADAPTER_NAME`) or an adapter name. The built-in wiki surface
    is rank 0, the most private. An adapter that declares no ``visibility``,
    and a name that matches no adapter, are also 0 -- so an unranked
    deployment is judged identically everywhere and refuses nothing.
    """
    adapter = available_adapters(config).get(
        DEFAULT_ADAPTER_NAME if name == "wiki" else name
    )
    return adapter.visibility if adapter is not None else 0


# ---------------------------------------------------------------------------
# Consumer / writer convenience predicates
# ---------------------------------------------------------------------------


def storage_policy_configured(config: dict[str, Any] | None) -> bool:
    """Whether this config defines any non-default storage policy (issue athenaeum#532).

    ``True`` only when ``storage.mapping`` or ``storage.adapters`` is present and
    non-empty — i.e. when some entity class could resolve to a surface other than
    the all-true default ``wiki-markdown-embedded``. When ``False``, every class
    is guaranteed full corpus participation, so the ``embedded`` / ``recallable``
    enforcement gates (index-build scan, recall render) can short-circuit to
    their pre-athenaeum#532 behavior as a strict no-op. Consulted at the recall render
    layer so a base with no ``storage:`` config pays nothing and behaves exactly
    as before — including for edge cases like an unreadable (stale-index) hit.
    """
    if not config:
        return False
    return bool(
        resolve_storage_mapping(config)
        or resolve_storage_adapters(config)
        or resolve_storage_routes(config)
    )


def corpus_policy_for_class(
    entity_class: str | None,
    config: dict[str, Any] | None,
) -> CorpusPolicy:
    """Corpus policy for *entity_class* (default surface → all-true)."""
    return resolve_adapter_for_class(entity_class, config).corpus_policy


def is_embedded(entity_class: str | None, config: dict[str, Any] | None) -> bool:
    """Whether pages of *entity_class* are embedded into the index."""
    return corpus_policy_for_class(entity_class, config).embedded


def page_embedding_disabled(meta: Mapping[str, Any] | None) -> bool:
    """Whether *meta* carries a page-level ``embedded: false`` override (issue athenaeum#716).

    This is the per-page counterpart to :func:`is_embedded`'s class-level
    corpus policy. The shipped mechanism resolved ``embedded`` on entity
    class + config ONLY — there was no page-level read of an ``embedded:``
    frontmatter key anywhere on the read/index path before this issue (an
    athenaeum#716 external design review finding). Negative-only BY
    CONSTRUCTION: only the literal bool ``False`` triggers an override;
    ``embedded: true``, any other value, or the key's absence all return
    ``False`` here — see :func:`page_is_embedded` for why a page can never
    use this to force itself INTO an index its class is excluded from.
    General-purpose, not fold-specific: a wiki-dedup tombstone
    (:func:`athenaeum.models.stamp_tombstone`) is the first consumer, but
    athenaeum#718's cold-tier demotion is meant to reuse this same seam.
    """
    return isinstance(meta, Mapping) and meta.get("embedded") is False


def page_is_embedded(
    meta: Mapping[str, Any] | None,
    entity_class: str | None,
    config: dict[str, Any] | None,
) -> bool:
    """Final per-page embed decision: class policy AND the page override.

    ``True`` only when the class-level policy (:func:`is_embedded`) allows it
    AND the page itself has not opted out via ``embedded: false``
    (:func:`page_embedding_disabled`). There is no code path here that can
    turn a class-level ``False`` into ``True`` — a page cannot set
    ``embedded: true`` to escape an ``excluded`` adapter, or any class whose
    corpus policy already says no, by setting its own frontmatter (issue
    athenaeum#716 external review: "note the asymmetry deliberately").
    """
    if page_embedding_disabled(meta):
        return False
    return is_embedded(entity_class, config)


def is_recallable(entity_class: str | None, config: dict[str, Any] | None) -> bool:
    """Whether pages of *entity_class* are eligible for recall."""
    return corpus_policy_for_class(entity_class, config).recallable


def is_merge_eligible(entity_class: str | None, config: dict[str, Any] | None) -> bool:
    """Whether pages of *entity_class* may be proposed for wiki-dedup merge."""
    return corpus_policy_for_class(entity_class, config).merge_eligible


def is_excluded(entity_class: str | None, config: dict[str, Any] | None) -> bool:
    """Whether *entity_class* is fully outside the corpus (no capability)."""
    return not corpus_policy_for_class(entity_class, config).in_corpus


def is_sensitive(location: str, config: dict[str, Any] | None) -> bool:
    """Whether the storage *location* (adapter name) is marked sensitive.

    THE one predicate for "is this location a vault" (athenaeum#3161);
    :attr:`RouteDecision.sensitive` is computed from it.

    Raises:
        StorageConfigError: *location* is not a known adapter.
    """
    adapters = available_adapters(config)
    if location not in adapters:
        raise StorageConfigError(
            f"unknown storage location {location!r}; known locations: {sorted(adapters)}"
        )
    return adapters[location].sensitive


# ---------------------------------------------------------------------------
# The one resolver for "where is this field / page type stored" (athenaeum#3158)
# ---------------------------------------------------------------------------
#
# Two configuration keys answer that question: ``storage.routes`` (which fields
# of a page type are kept off the page, and where) and ``storage.mapping`` (the
# short form of a whole-page-type route), plus the free-text value-routing class
# rule in ``sensitivity_routing``. athenaeum#3162 removed the corrections-only
# ``librarian.corrections.sensitive_fields`` table and athenaeum#3173 removed
# ``storage.excluded_fields`` and ``storage.excluded_read_mapping``; corrections
# route through ``route_for(page_type, field)`` like every other writer.


@dataclass(frozen=True)
class RouteDecision:
    """Where a field or a whole page type is stored, as :func:`route_for` decides it.

    Attributes:
        targets: Ordered location (adapter) names the value is stored in. Empty
            when a single field is kept on the page, or when a rule discards it
            (see :attr:`discarded`).
        rule: The configuration entry that decided (for example
            ``"storage.mapping.pii"``; ``"storage.routes[2]"`` for a rule with
            ``to: []``), or ``None`` when no entry did and a default applied.
        sensitive: True when a target is a sensitive location
            (:func:`is_sensitive`) -- a vault with a read gate. A location that
            is merely outside the corpus (an archive) is not sensitive.
    """

    targets: tuple[str, ...]
    rule: str | None
    sensitive: bool

    @property
    def discarded(self) -> bool:
        """True when a rule with ``to: []`` decided: the value is stored nowhere.

        Distinct from "kept on the page", which is ``targets == ()`` with
        ``rule is None`` (no rule matched). A discard names its rule.
        """
        return not self.targets and self.rule is not None


def configured_excluded_read_mapping(config: dict[str, Any] | None) -> dict[str, str]:
    """Page type -> derived surface class, for the page types with ``storage.routes`` field rules.

    A pass-through so :func:`surface_class_for_page_class` reads
    the table through this module rather than from ``config`` directly.
    """
    return dict(_route_tables(config)[2])


def configured_excluded_fields(config: dict[str, Any] | None) -> dict[str, tuple[str, ...]]:
    """Derived surface class -> the fields ``storage.routes`` rules name for it.

    A pass-through so :func:`resolve_excluded_fields` reads the
    table through this module rather than from ``config`` directly.
    """
    return dict(_route_tables(config)[1])


def routed_fields_for_mapped_class(
    surface_class: str, config: dict[str, Any] | None
) -> tuple[str, ...]:
    """Fields ``storage.routes`` sends to the location *surface_class* is mapped to.

    A class named in ``storage.mapping`` (``pii: excluded``) is the location's
    record collection; a ``storage.routes`` field rule to that same location
    fills it. The rule's fields are held under a derived class
    (:func:`configured_excluded_fields`), so a read naming the mapped class
    (``read_entities(surface_class="pii")``) finds them here (athenaeum#3224).
    Empty for a class that is not mapped, and for rules aimed at another
    location. Rule order, each field once.
    """
    location = resolve_storage_mapping(config).get(surface_class)
    if location is None:
        return ()
    mapping, fields, _ = _route_tables(config)
    found: dict[str, None] = {}
    for derived, names in fields.items():
        if mapping.get(derived) == location:
            found.update(dict.fromkeys(names))
    return tuple(found)


def surface_class_for_page_class(
    page_class: str | None,
    config: dict[str, Any] | None,
) -> str:
    """The surface class whose excluded record holds *page_class*'s excluded fields.

    Resolution: a page type with ``storage.routes`` field rules answers the
    derived surface class its rules are held under; any other page class is
    IDENTITY (it joins a same-named surface). There is no built-in table: a
    ``person`` page's record is read through a ``storage.routes`` rule that
    names ``person``.

    Answering this question is NOT the same as deciding a join should happen.
    A page class whose mapped surface class is not actually excluded (every
    class on a base that maps only ``pii: excluded``) resolves fine here and
    must then be refused by :func:`is_excluded` at the call
    site — otherwise a read would scan the WIKI ROOT as if it were an excluded
    surface. This function maps; the gate decides.
    """
    cls = (page_class or "").strip()
    if not cls:
        return ""
    configured = configured_excluded_read_mapping(config)
    return next((at for name, at in configured.items() if name.casefold() == cls.casefold()), cls)


def resolve_excluded_fields(
    surface_class: str,
    config: dict[str, Any] | None,
    record_meta: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Which frontmatter fields on an excluded record are DATA, for *surface_class*.

    Only declared fields (athenaeum#3170): the fields a ``storage.routes``
    rule names for the page type (folded into a per-class table, read through
    :func:`configured_excluded_fields`), or, for a class named
    in ``storage.mapping``, the fields routed to the location it maps to
    (athenaeum#3224). A class with no declaration has no data fields and yields
    ``()``.

    There is no built-in list any more. Before athenaeum#3170 the ``pii`` class
    fell back to :data:`athenaeum.pii.BUILTIN_CONTACT_FIELDS` and any other class to every
    field on the record minus :data:`athenaeum.pii.EXCLUDED_RECORD_BOOKKEEPING_FIELDS`. An
    installation that relied on either is now refused before it writes and on
    a sensitive read (:func:`undeclared_vault_mappings`), and
    :mod:`athenaeum.vault_declaration` prints the rules that reproduce it.

    *record_meta* is accepted for the call shape and no longer consulted.
    """
    del record_meta
    configured = configured_excluded_fields(config).get(surface_class)
    if configured is not None:
        return tuple(configured)
    # A class named in ``storage.mapping`` (``pii: excluded``) holds the fields
    # the routes send to its location, though they are filed under a derived
    # class (athenaeum#3224).
    return routed_fields_for_mapped_class(surface_class, config)


# ---------------------------------------------------------------------------
# The removed keys: refuse, and print the routes that replace them (athenaeum#3173)
# ---------------------------------------------------------------------------

#: The two keys athenaeum#3173 removed, in the order the refusal names them.
REMOVED_ROUTING_KEYS = ("storage.excluded_fields", "storage.excluded_read_mapping")

# ``PREVIOUS_READ_MAPPING`` (the one non-identity entry the removed read mapping shipped
# with) is defined in :mod:`athenaeum.config` and re-exported here and by
# :mod:`athenaeum.storage`; this layer holds no page type or class of its own.


class RemovedRoutingKeysError(StorageConfigError):
    """``storage.excluded_fields`` or ``storage.excluded_read_mapping`` is set.

    Raised by :func:`configured_routes`, so by the first command that reads or
    writes a routed field. The message carries the ``storage.routes`` entries
    that reproduce what the removed keys did.
    """


def _raw_storage_table(config: dict[str, Any] | None, key: str) -> Any:
    storage_cfg = config.get("storage") if isinstance(config, dict) else None
    return storage_cfg.get(key) if isinstance(storage_cfg, dict) else None


def routes_yaml(entries: Sequence[tuple[str, tuple[str, ...] | None, str]]) -> str:
    """``(page type, fields or None, location)`` entries as a ``storage.routes`` block to paste."""
    lines = ["storage:", "  routes:"]
    for page_type, fields, location in entries:
        lines.append(f"    - page_type: {page_type}")
        if fields is not None:
            lines.append(f"      fields: [{', '.join(fields)}]")
        lines.append(f"      to: [{location}]")
    return "\n".join(lines)


def removed_routing_keys_message(config: dict[str, Any] | None) -> str | None:
    """The refusal text for a configuration that still sets a removed key, else ``None``.

    The only reader of the removed keys. A key counts as set when it holds a
    non-empty value. The replacement is built from what the keys did: each
    ``storage.excluded_fields.<class>`` list was read off the records of the
    location ``storage.mapping.<class>`` names, for the page types that class
    was read through (``storage.excluded_read_mapping``, else the previous
    ``person`` -> ``pii`` default, else the class itself).
    """
    raw_fields = _raw_storage_table(config, "excluded_fields")
    raw_read = _raw_storage_table(config, "excluded_read_mapping")
    set_keys = [
        key
        for key, raw in zip(REMOVED_ROUTING_KEYS, (raw_fields, raw_read), strict=True)
        if raw
    ]
    if not set_keys:
        return None
    read_table: dict[str, str] = dict(PREVIOUS_READ_MAPPING)
    if isinstance(raw_read, dict):
        for page_type, surface in raw_read.items():
            if isinstance(page_type, str) and page_type.strip():
                if isinstance(surface, str) and surface.strip():
                    read_table[page_type.strip()] = surface.strip()
    mapping = resolve_storage_mapping(config)
    entries: list[tuple[str, tuple[str, ...] | None, str]] = []
    unplaced: list[str] = []
    replaced_mapping: list[str] = []
    if isinstance(raw_fields, dict):
        for surface, listed in raw_fields.items():
            if not isinstance(surface, str) or not surface.strip() or not isinstance(listed, list):
                continue
            surface = surface.strip()
            fields = tuple(f.strip() for f in listed if isinstance(f, str) and f.strip())
            location = mapping.get(surface)
            if not fields:
                continue
            if not location:
                unplaced.append(surface)
                continue
            page_types = [p for p, s in read_table.items() if s == surface and p != surface]
            if not page_types and read_table.get(surface, surface) == surface:
                page_types = [surface]
            for page_type in page_types:
                if page_type == surface:
                    entries.append((page_type, None, location))
                    replaced_mapping.append(f"storage.mapping.{page_type}")
                entries.append((page_type, fields, location))
    lines = [
        f"{' and '.join(f'`{k}`' for k in set_keys)} "
        f"{'was' if len(set_keys) == 1 else 'were'} removed in athenaeum#3173: "
        "`storage.routes` names a page type and its fields directly. Nothing was read "
        "or written."
    ]
    if entries:
        lines.append(
            "Add these entries to `storage.routes` in athenaeum.yaml (merge them with any "
            "`routes:` list you already have); they read and write exactly what the removed "
            "keys did:"
        )
        lines.append("")
        lines.append(routes_yaml(entries))
        lines.append("")
        lines.append(
            "Then delete " + " and ".join(f"`{k}`" for k in set_keys) + " from athenaeum.yaml."
        )
        if replaced_mapping:
            lines.append(
                "A page type named by a route cannot also sit in `storage.mapping`; delete "
                + ", ".join(f"`{k}`" for k in sorted(set(replaced_mapping)))
                + " (the whole-page rule above replaces it)."
            )
    else:
        lines.append(
            "The removed keys name no field that is kept off a page here; delete "
            + " and ".join(f"`{k}`" for k in set_keys)
            + " from athenaeum.yaml."
        )
    adapters = available_adapters(config)
    unmarked = sorted(
        {
            loc
            for _, fields, loc in entries
            if fields is not None and loc in adapters and not adapters[loc].sensitive
        }
    )
    if unmarked:
        lines.append(
            "A field rule needs a sensitive target: mark " + ", ".join(unmarked)
            + " `sensitive: true` under `storage.adapters` (and keep it outside the corpus)."
        )
    if unplaced:
        lines.append(
            "These classes have a field list but no `storage.mapping` entry, so their fields "
            "were never kept off the page and no rule is printed for them: "
            + ", ".join(sorted(unplaced))
            + "."
        )
    lines.append(
        "Records already written stay where they are; no file moves. "
        f"`{SUGGEST_ROUTES_COMMAND}` prints rules for data no rule covers."
    )
    return "\n".join(lines)


def refuse_removed_routing_keys(config: dict[str, Any] | None) -> None:
    """Raise :class:`RemovedRoutingKeysError` when a removed routing key is set."""
    message = removed_routing_keys_message(config)
    if message is not None:
        raise RemovedRoutingKeysError(message)


# ---------------------------------------------------------------------------
# Undeclared vault data -- the configuration half (athenaeum#3170)
# ---------------------------------------------------------------------------
#
# Nothing is private unless the operator declares it. Before athenaeum#3170 a
# class mapped to a location outside the corpus got a field list it never
# wrote: the four contact fields for ``pii``, every field on the record for
# any other class. That default is gone, so an installation that relied on it
# has records outside the corpus that no rule covers. This half needs no file
# access and runs at load; the record scan is in :mod:`athenaeum.vault_declaration`.


@dataclass(frozen=True)
class UndeclaredMapping:
    """A ``storage.mapping`` entry to a location outside the corpus that no rule names.

    Attributes:
        surface_class: The ``storage.mapping`` key (for example ``"pii"``).
        location: The location (adapter name) it maps to.
    """

    surface_class: str
    location: str


class UndeclaredVaultDataError(RuntimeError):
    """The installation holds data outside the corpus that no rule declares.

    Raised by a command that writes pages or records before it writes
    anything, and by a read that asks for sensitive values. The message says
    what to declare; ``athenaeum storage status --suggest-routes`` prints the
    same rules. *mappings* lists the configuration entries that triggered it.
    """

    def __init__(self, message: str, mappings: Sequence[UndeclaredMapping] = ()) -> None:
        super().__init__(message)
        self.mappings: tuple[UndeclaredMapping, ...] = tuple(mappings)


def _locations_named_by_rules(
    config: dict[str, Any] | None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Locations a ``storage.routes`` rule names, and the fields privacy rules keep in each.

    A privacy rule says where its own fields go and nothing about the rest of a
    location, so it is reported by field (athenaeum#3998).
    """
    named: set[str] = set()
    kept: dict[str, set[str]] = {}
    for route in configured_routes(config):
        if route.setting is None:
            named.update(route.to)
            continue
        for location in route.to:
            kept.setdefault(location, set()).update(route.fields or ())
    return named, kept


def undeclared_vault_mappings(config: dict[str, Any] | None) -> tuple[UndeclaredMapping, ...]:
    """The ``storage.mapping`` entries whose data no rule declares (athenaeum#3170).

    An entry counts when its location is outside the corpus (no corpus
    capability), no ``storage.routes`` rule names the location, and privacy rules
    do not keep the mapped class's fields there. A class with no known field list
    is never declared by a privacy rule. Pure: reads
    *config* only. An installation with no location outside the corpus in use
    returns ``()``. A mapping to an unknown location is left to the check that
    already refuses it.
    """
    mapping = resolve_storage_mapping(config)
    if not mapping:
        return ()
    adapters = available_adapters(config)
    named, kept = _locations_named_by_rules(config)
    found: list[UndeclaredMapping] = []
    for surface_class, location in mapping.items():
        adapter = adapters.get(location)
        if adapter is None or adapter.corpus_policy.in_corpus:
            continue
        if location in named:
            continue
        fields = known_class_fields(str(surface_class))
        if fields and set(fields) <= kept.get(location, set()):
            continue
        found.append(UndeclaredMapping(str(surface_class), str(location)))
    return tuple(found)


#: The command that prints the rules a refusal names.
SUGGEST_ROUTES_COMMAND = "athenaeum storage status --suggest-routes"


def undeclared_vault_summary(mappings: Sequence[UndeclaredMapping]) -> str:
    """One sentence naming *mappings*, for a read error or a report line."""
    entries = ", ".join(f"storage.mapping.{m.surface_class} -> {m.location}" for m in mappings)
    return (
        f"undeclared vault data: {entries} sends records outside the corpus, but no "
        "storage.routes rule says which fields are kept there (athenaeum no longer "
        f"assumes a built-in list). Run `{SUGGEST_ROUTES_COMMAND}` for the rules that "
        "keep the previous behaviour."
    )


def require_declared_for_sensitive_read(config: dict[str, Any] | None) -> None:
    """Raise :class:`UndeclaredVaultDataError` when a sensitive read cannot be answered.

    With undeclared vault data a read cannot tell a field it was never told
    about from an absent one, so it refuses instead of reporting the field as
    absent. Configuration only; no file access.
    """
    mappings = undeclared_vault_mappings(config)
    if mappings:
        raise UndeclaredVaultDataError(undeclared_vault_summary(mappings), mappings)


# ---------------------------------------------------------------------------
# storage.routes -- one rule per "this goes there" (athenaeum#3166)
# ---------------------------------------------------------------------------
#
# A rule names a page type (optionally a list of its fields) or a sensitivity
# class, and one target location. ``storage.mapping`` stays as the short form of
# a whole-page-type rule. The rules are folded into the same tables the older
# keys filled (the page-type mapping, the per-class field lists and the
# page-type read mapping) so every reader goes through one set of tables.

#: Prefix of the surface class a page type's field rules are folded into. A
#: surface class is the name the older tables key a record collection by; a
#: field rule has no such name, so it gets a derived one that no page type or
#: operator-chosen class can collide with in practice.
_ROUTE_SURFACE_PREFIX = "routes."


@dataclass(frozen=True)
class StorageRoute:
    """One validated ``storage.routes`` rule.

    Exactly one of ``page_type`` / ``sensitivity_class`` is set. ``fields`` is
    ``None`` for a whole-page-type rule. ``to`` holds the one destination, or
    nothing for a rule that discards (``to: []``, athenaeum#3168). A rule has one
    destination (athenaeum#3526): :func:`configured_routes` refuses a list of
    several, and only :func:`legacy_multi_destination_routes` (for ``athenaeum
    doctor``) returns a rule with more. ``index`` is the rule's position in
    ``storage.routes``.
    """

    to: tuple[str, ...]
    page_type: str | None = None
    sensitivity_class: str | None = None
    fields: tuple[str, ...] | None = None
    index: int = 0
    #: The setting a rule compiled from elsewhere (a privacy rule) comes from.
    setting: str | None = None

    @property
    def discard(self) -> bool:
        return not self.to

    @property
    def rule_name(self) -> str:
        """The name a discard decision and its counter carry."""
        return self.setting or f"storage.routes[{self.index}]"


def _route_error(index: int, message: str) -> StorageConfigError:
    return StorageConfigError(f"storage.routes[{index}] {message}")


def _parse_route(index: int, raw: Any) -> StorageRoute:
    if not isinstance(raw, dict):
        raise _route_error(index, f"must be a mapping, got {type(raw).__name__}")
    known = ("page_type", "sensitivity_class", "fields", "to")
    unknown = sorted(str(k) for k in raw if k not in known)
    if unknown:
        raise _route_error(
            index,
            f"has unknown key(s) {unknown}; a rule takes page_type (or "
            "sensitivity_class), fields and to",
        )
    page_type = raw.get("page_type")
    sens_class = raw.get("sensitivity_class")
    if (page_type is None) == (sens_class is None):
        raise _route_error(index, "must name exactly one of page_type or sensitivity_class")
    key_name = "page_type" if page_type is not None else "sensitivity_class"
    key_value = page_type if page_type is not None else sens_class
    if not isinstance(key_value, str) or not key_value.strip():
        raise _route_error(index, f"{key_name} must be a non-empty string, got {key_value!r}")
    to = raw.get("to")
    if isinstance(to, str):
        # ``to: vault`` is the one destination; ``to: [vault]`` says the same.
        to = [to]
    if not isinstance(to, list) or not all(isinstance(t, str) and t.strip() for t in to):
        raise _route_error(
            index, f"to must be a location name or a list of at most one, got {raw.get('to')!r}"
        )
    # An empty list discards. Two or more are refused in configured_routes; doctor's
    # one-release reader (legacy_multi_destination_routes) takes them as they stand.
    fields: tuple[str, ...] | None = None
    if "fields" in raw:
        if sens_class is not None:
            raise _route_error(index, "a sensitivity_class rule takes no fields")
        raw_fields = raw["fields"]
        if (
            not isinstance(raw_fields, list)
            or not raw_fields
            or not all(isinstance(f, str) and f.strip() for f in raw_fields)
        ):
            raise _route_error(
                index, f"fields must be a non-empty list of names, got {raw_fields!r}"
            )
        fields = tuple(f.strip() for f in raw_fields)
    return StorageRoute(
        to=tuple(t.strip() for t in to),
        page_type=key_value.strip() if page_type is not None else None,
        sensitivity_class=key_value.strip() if sens_class is not None else None,
        fields=fields,
        index=index,
    )


def _multi_destination_error(route: StorageRoute) -> StorageConfigError:
    """The refusal of a rule that names several destinations, with the fix printed."""
    subject = route.page_type or route.sensitivity_class
    kept = route.to[0]
    return _route_error(
        route.index,
        f"({subject}) names {len(route.to)} destinations {list(route.to)}; a route takes one "
        "destination, because one piece of information has one place. Keep one: "
        f"`to: [{kept}]` (reads already used {kept!r}, the first). Run `athenaeum doctor` to "
        "list copies left on the others.",
    )


def legacy_multi_destination_routes(config: dict[str, Any] | None) -> tuple[StorageRoute, ...]:
    """The ``storage.routes`` rules that name several destinations, read as they stand.

    For ``athenaeum doctor`` alone, for one release after multi-destination routes
    were removed (athenaeum#3526): :func:`configured_routes` refuses such a config,
    and doctor still has to find the copies it left. Each rule is parsed but not
    checked against the locations; ``to`` keeps its order, the first being the one
    reads used. Empty when no rule names more than one. Raises
    :class:`StorageConfigError` for a malformed rule or list.
    """
    raw = resolve_storage_routes(config)
    if not raw:
        return ()
    if not isinstance(raw, list):
        raise StorageConfigError(
            f"storage.routes must be a list of rules, got {type(raw).__name__}"
        )
    parsed = (_parse_route(i, item) for i, item in enumerate(raw))
    return tuple(route for route in parsed if len(route.to) > 1)


def configured_routes(config: dict[str, Any] | None) -> tuple[StorageRoute, ...]:
    """The validated ``storage.routes`` rules (athenaeum#3166); empty when unset.

    A rule with ``to: []`` discards: what it names is stored nowhere
    (athenaeum#3168). Raises :class:`StorageConfigError` for: a malformed rule; a
    ``to`` naming more than one location (a route has one destination;
    athenaeum#3526); two rules
    naming the same page type and field, the same whole page type, or the same sensitivity
    class (there is no ordering between rules); a page type named both in ``storage.routes`` and in
    ``storage.mapping``; a ``to`` that is not a known location; a field rule whose target is not
    ``sensitive`` (:func:`is_sensitive`); and field rules of one page type that
    name different locations. Raises :class:`RemovedRoutingKeysError` (a
    :class:`StorageConfigError`) while a removed key, ``storage.excluded_fields`` or
    ``storage.excluded_read_mapping``, is set (athenaeum#3173).
    """
    refuse_removed_routing_keys(config)
    rules = privacy_rules.parse_rules(config)
    _check_private_part(config)
    pages = privacy_rules.page_rules(config)
    raw = resolve_storage_routes(config)
    if not raw and not rules and not pages:
        # No rules, but the other settings can still disagree with each other.
        build_placement_table((), config)
        return ()
    raw = raw or []
    if not isinstance(raw, list):
        raise StorageConfigError(
            f"storage.routes must be a list of rules, got {type(raw).__name__}"
        )
    # A page type is the same whatever its letter case: the first spelling stands for all.
    spelling: dict[str, str] = {}
    parsed = [_parse_route(i, item) for i, item in enumerate(raw)]
    routes = tuple(
        route
        if route.page_type is None
        else replace(
            route, page_type=spelling.setdefault(route.page_type.casefold(), route.page_type)
        )
        for route in parsed
    )
    respelt = {was.index for was, now in zip(parsed, routes) if was.page_type != now.page_type}
    for route in routes:
        if len(route.to) > 1:
            raise _multi_destination_error(route)

    seen: dict[tuple[str, str, str | None], tuple[str, ...]] = {}
    for route in routes:
        kind = "page_type" if route.page_type is not None else "sensitivity_class"
        subject = route.page_type if route.page_type is not None else route.sensitivity_class
        assert subject is not None
        for name in route.fields if route.fields is not None else (None,):
            key = (kind, subject, name)
            if key in seen and route.index in respelt and seen[key] == route.to:
                continue  # one rule in two spellings
            if key in seen:
                where = f"{kind} {subject!r}" + (f" field {name!r}" if name else "")
                raise StorageConfigError(
                    f"storage.routes names {where} more than once; there is no ordering "
                    "between rules, so each page type (and field) takes one rule"
                )
            seen[key] = route.to

    mapping = resolve_storage_mapping(config)
    field_target: dict[str, tuple[str, ...]] = {}
    adapters = available_adapters(config)
    for route in routes:
        for target in route.to:
            if target not in adapters:
                raise StorageConfigError(
                    f"storage.routes routes {route.page_type or route.sensitivity_class!r} to "
                    f"unknown location {target!r}; known locations: {sorted(adapters)}"
                )
        if route.page_type is None:
            continue
        folded = {name.casefold(): place for name, place in mapping.items()}
        same_place = route.page_type not in mapping and route.to == (
            folded.get(route.page_type.casefold()),
        )
        if route.page_type.casefold() in folded and not same_place:
            raise StorageConfigError(
                f"page type {route.page_type!r} is named in both storage.routes and "
                "storage.mapping; keep one"
            )
        if route.fields is None or route.discard:
            continue
        for target in route.to:
            if not adapters[target].sensitive:
                raise StorageConfigError(
                    f"storage.routes sends fields of {route.page_type!r} to location "
                    f"{target!r}, which is not marked sensitive: true; a field rule "
                    "needs a sensitive target"
                )
        if field_target.setdefault(route.page_type, route.to) != route.to:
            raise StorageConfigError(
                f"storage.routes sends fields of {route.page_type!r} to more than one "
                "location; a page type's field rules share one target"
            )
    # Last, so every older refusal keeps its message: two settings placing one thing apart.
    if rules or pages:
        routes = _with_privacy_routes(routes, rules, pages, config, adapters)
    else:
        build_placement_table(routes, config)
    return routes


def _check_private_part(config: dict[str, Any] | None) -> None:
    """``privacy.labels.private_part`` names a location that is private (athenaeum#4490)."""
    labels = labels_of(config)
    if labels is None:
        return
    adapters = available_adapters(config)
    adapter = adapters.get(labels.store)
    if adapter is None or not adapter.sensitive or adapter.corpus_policy.in_corpus:
        raise LabelConfigError(
            f"privacy.labels.private_part names location '{labels.store}', which is "
            f"{'unknown' if adapter is None else 'not private'}. Name a location marked "
            "sensitive: true that the corpus does not index."
        )


def warn_class_routes(config: dict[str, Any] | None) -> None:
    """Say once that routing by sensitivity class is deprecated (athenaeum#3998).

    For the store's opening. A configuration that cannot be read says nothing here.
    """
    privacy_rules.warn_deprecated(
        privacy_rules.deprecation_notices(
            config,
            lambda name: compile_placement(config).placement_for(value_class=name),
            lambda name: route_for_sensitivity_class(name, config) is not None,
        )
    )


class _PrivacyRuleConflict(privacy_rules.PrivacyRuleError, PlacementConflictError):
    """A placement conflict one side of which is a privacy rule."""


def _with_privacy_routes(
    routes: tuple[StorageRoute, ...],
    rules: tuple[privacy_rules.PrivacyRule, ...],
    pages: privacy_rules.PageRules,
    config: dict[str, Any] | None,
    adapters: Mapping[str, StorageAdapter],
) -> tuple[StorageRoute, ...]:
    """*routes* plus one all-types field route for each privacy rule with an ``in:``,
    and one whole-page route for each rule that selects a page type.

    Adding them here, not to the table alone, shows them to every reader of the
    routes. A rule without ``in:`` places nothing of its own. A rule that selects a label
    is no route: a route is keyed by page type (:func:`page_rule_for`).
    """
    privacy_rules.check_locations(rules, adapters)
    privacy_rules.check_page_stores(pages, adapters)
    added = tuple(
        StorageRoute(
            to=(rule.location,),
            page_type=ALL_PAGE_TYPES,
            fields=rule.fields,
            setting=rule.source,
        )
        for rule in rules
        if rule.location is not None
    ) + tuple(
        StorageRoute(to=(rule.store,), page_type=rule.page_type, fields=None, setting=rule.source)
        for rule in pages.rules
        if rule.page_type is not None
    )
    every = routes + added
    try:
        table = build_placement_table(every, config)
    except PlacementConflictError as exc:
        raise _PrivacyRuleConflict(str(exc)) from exc
    shared: StorageRoute | None = None
    for route in every:
        if route.page_type != ALL_PAGE_TYPES or route.fields is None or route.discard:
            continue
        shared = shared or route
        if route.to != shared.to:
            raise privacy_rules.PrivacyRuleError(
                f"{route.rule_name} keeps a field of every page type in {route.to[0]!r}, but "
                f"{shared.rule_name} keeps one in {shared.to[0]!r}. Fields kept for every "
                "page type share one location. Point both at the same location."
            )
    privacy_rules.check_destinations(rules, config=config, table=table, adapters=adapters)
    return every


def rule_target_names(
    config: dict[str, Any] | None, page_type: str | None = None
) -> frozenset[str]:
    """Locations a ``storage.routes`` rule names; with *page_type*, only rules that
    apply to that page type (a rule for a sensitivity class applies to any)."""
    return frozenset(
        name
        for rule in configured_routes(config)
        if page_type is None or rule.page_type in (None, page_type)
        for name in rule.to
    )


def compile_placement(config: dict[str, Any] | None) -> PlacementTable:
    """Every placement setting compiled into one table, one destination per key.

    Raises :class:`PlacementConflictError` (a :class:`StorageConfigError`) when two
    settings place the same information in different locations, and whatever
    :func:`configured_routes` raises for a malformed rule (athenaeum#3526).
    """
    return build_placement_table(configured_routes(config), config)


def placement_for(
    config: dict[str, Any] | None,
    *,
    page_type: str | None = None,
    field: str | None = None,
    value_class: str | None = None,
    erasure: bool = False,
    on_page: bool = False,
) -> Placement:
    """Where a record, field, class of value or erasure-class record goes (athenaeum#3526).

    Resolution order for field ``F`` of page type ``T``: the ``(T, F)`` rule, the rule for
    ``F`` on every page type, the rule for the whole of ``T``, then the value stays on the
    page. Pure; see :meth:`PlacementTable.placement_for`.
    """
    return compile_placement(config).placement_for(
        page_type=page_type,
        field=field,
        value_class=value_class,
        erasure=erasure,
        on_page=on_page,
    )


def _route_surface_class(page_type: str) -> str:
    return f"{_ROUTE_SURFACE_PREFIX}{page_type}"


def _route_tables(
    config: dict[str, Any] | None,
) -> tuple[dict[str, str], dict[str, tuple[str, ...]], dict[str, str]]:
    """What the routes add to (mapping, excluded fields, excluded read mapping)."""
    mapping: dict[str, str] = {}
    fields: dict[str, tuple[str, ...]] = {}
    read_mapping: dict[str, str] = {}
    for route in configured_routes(config):
        if route.page_type is None or route.discard:
            continue
        if route.fields is None:
            mapping[route.page_type] = route.to[0]
            continue
        surface = _route_surface_class(route.page_type)
        mapping[surface] = route.to[0]
        fields[surface] = tuple(dict.fromkeys(fields.get(surface, ()) + route.fields))
        read_mapping[route.page_type] = surface
    return mapping, fields, read_mapping


def _full_storage_mapping(config: dict[str, Any] | None) -> dict[str, str]:
    """``storage.mapping`` plus what the routes fold in (derived surface classes included)."""
    return {**resolve_storage_mapping(config), **_route_tables(config)[0]}


def routed_storage_mapping(config: dict[str, Any] | None) -> dict[str, str]:
    """Class -> location for every page type and sensitivity class that is routed whole.

    ``storage.mapping`` entries plus the ``storage.routes`` rules without
    ``fields`` and the ``sensitivity_class`` rules (a rule with ``to: []``
    names no location and is left out). For the readers that report
    on where a class goes (doctor, the sensitivity lint, ``storage move-type``);
    the routing itself goes through :func:`route_for`.
    """
    merged = dict(resolve_storage_mapping(config))
    for route in configured_routes(config):
        if route.fields is None and not route.discard:
            name = route.page_type if route.page_type is not None else route.sensitivity_class
            assert name is not None
            merged[name] = route.to[0]
    return merged


def route_for_sensitivity_class(
    sensitivity_class: str, config: dict[str, Any] | None
) -> RouteDecision | None:
    """The ``storage.routes`` rule for a sensitivity class, or ``None`` when none names it.

    ``None`` means "no rule": the caller keeps its own fallback, so a class with
    no rule behaves as it did before ``storage.routes`` existed.

    A setting that is a shorthand for a class-of-value route (``access.contact_details:
    {protect: <location>}`` is one; :func:`athenaeum.storage_settings.class_shorthand_rules`
    compiles it) is that route: it answers under its own setting's name, ahead of a
    ``storage.routes`` rule for the class (athenaeum#3304). This function names no
    class of its own (athenaeum#3526).

    Raises:
        StorageConfigError: a shorthand is malformed, or names an unknown location.
    """
    # Validate every placement setting first: a shorthand answers before any rule is
    # read, and two settings that place one class apart must be refused whichever of
    # them this call would have used (athenaeum#3526).
    routes = configured_routes(config)
    try:
        shorthands = class_shorthand_rules(config)
    except ValueError as exc:
        raise StorageConfigError(str(exc)) from exc
    for value_class, location, setting in shorthands:
        if value_class == sensitivity_class:
            return _decision_for_adapter_names((location,), setting, config)
    for route in routes:
        if route.sensitivity_class == sensitivity_class:
            if route.discard:
                return RouteDecision((), route.rule_name, False)
            return _decision_for_adapter_names(
                route.to, f"storage.routes.sensitivity_class.{sensitivity_class}", config
            )
    return None


_V = TypeVar("_V")


class _ByPageType(dict[str, _V]):
    """A table by page type, whatever its letter case."""

    def __setitem__(self, page_type: str, value: _V) -> None:
        super().__setitem__(page_type.casefold(), value)

    def __getitem__(self, page_type: str) -> _V:
        return super().__getitem__(page_type.casefold())

    def __contains__(self, page_type: object) -> bool:
        return isinstance(page_type, str) and super().__contains__(page_type.casefold())


def _as_written(page_type: str | None, config: dict[str, Any] | None) -> str:
    """*page_type* as ``storage.routes`` or ``storage.mapping`` spells it, if one names it."""
    name = (page_type or "").strip()
    named = [route.page_type for route in configured_routes(config) if route.page_type]
    named.extend(resolve_storage_mapping(config))
    return next((each for each in named if each.casefold() == name.casefold()), name)


def _discard_rules(
    config: dict[str, Any] | None,
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """``(page types discarded whole, page type -> {field -> rule})`` from ``to: []`` rules."""
    whole: dict[str, str] = _ByPageType()
    fields: dict[str, dict[str, str]] = {}
    for route in configured_routes(config):
        if not route.discard or route.page_type is None:
            continue
        if route.fields is None:
            whole[route.page_type] = route.rule_name
        else:
            for name in route.fields:
                fields.setdefault(route.page_type, {})[name] = route.rule_name
    return whole, fields


def discard_rule_for_field_any_type(field: Any, config: dict[str, Any] | None) -> str | None:
    """The first ``to: []`` rule that names *field* on any page type, else ``None``.

    For a writer that has not yet resolved which page type a value belongs to
    and must not let a value some rule discards reach a ledger or a handoff note
    in the meantime. Not a routing answer: :func:`route_for` is.
    """
    if not isinstance(field, str):
        return None
    try:
        discarded_fields = _discard_rules(config)[1]
    except StorageConfigError:
        # A bad table is reported where the write asks route_for; this probe
        # must not raise from a writer that promises not to.
        return None
    for fields in discarded_fields.values():
        if field in fields:
            return fields[field]
    return None


def discarded_page_types(config: dict[str, Any] | None) -> dict[str, str]:
    """Page type -> rule name for every page type a ``to: []`` rule discards whole.

    The capture gates feed this to the intake decision (athenaeum#3168): a page
    type listed here is not captured.
    """
    return _discard_rules(config)[0]


# Per-rule count of values discarded this run (athenaeum#3168). Rule names only:
# never a value, and never anything computed from one.
_DISCARD_COUNTS: dict[str, int] = {}
_DISCARD_LOCK = threading.Lock()


def note_discard(rule: str | None) -> None:
    """Count one discarded value against *rule* (a rule name, never a value)."""
    if not rule:
        return
    with _DISCARD_LOCK:
        _DISCARD_COUNTS[rule] = _DISCARD_COUNTS.get(rule, 0) + 1


def discard_counts() -> dict[str, int]:
    """A snapshot of the per-rule discard counters, for the run summary."""
    with _DISCARD_LOCK:
        return dict(sorted(_DISCARD_COUNTS.items()))


def reset_discard_counts() -> None:
    """Zero the counters (the start of a run)."""
    with _DISCARD_LOCK:
        _DISCARD_COUNTS.clear()



# ---------------------------------------------------------------------------
# Applying a change to named targets
# ---------------------------------------------------------------------------
#
# A route has one destination (athenaeum#3526), so storage no longer copies a
# value to several. These two stay exported because athenaeum-trust's
# ``trust_repair`` calls them with a list of targets of its own; callers in this
# package pass one.


class StorageTargetError(RuntimeError):
    """A write, removal or erasure on one of the named targets failed.

    Names the target and the failure class, never a value. Targets earlier in the
    list may already hold the change; every operation is idempotent per target,
    so re-running completes the rest.
    """

    def __init__(self, target: str, cause: BaseException | str, *, action: str = "write") -> None:
        self.target = target
        detail = cause if isinstance(cause, str) else type(cause).__name__
        super().__init__(
            f"{action} on storage target {target!r} failed ({detail}); targets before it "
            "may already hold the change, re-run to complete the rest"
        )


def apply_to_targets(
    targets: Sequence[str], apply_one: Callable[[str], None], *, action: str = "write"
) -> None:
    """Call *apply_one* for each target in order; the first failure raises, naming it.

    Success means every target accepted the change. Nothing is logged and skipped.
    """
    for name in targets:
        try:
            apply_one(name)
        except StorageTargetError:
            raise
        except Exception as exc:
            raise StorageTargetError(name, exc, action=action) from exc


def target_root(name: str, config: dict[str, Any] | None, knowledge_root: Path) -> Path:
    """Absolute on-disk root of the location called *name*."""
    adapters = available_adapters(config)
    if name not in adapters:
        raise StorageConfigError(
            f"unknown storage location {name!r}; known locations: {sorted(adapters)}"
        )
    return adapters[name].resolve_root(knowledge_root)


def inside_git_repository(path: Path) -> bool:
    """Whether *path* (which need not exist yet) is inside a git working tree."""
    for candidate in (path.resolve(), *path.resolve().parents):
        if (candidate / ".git").exists():
            return True
    return False


def route_target_summary(
    config: dict[str, Any] | None, knowledge_root: Path
) -> list[dict[str, Any]]:
    """One row per ``storage.routes`` rule: its destination and whether it sits inside git.

    ``destination`` is ``None`` for a rule that discards. ``in_git`` is true when the
    destination is inside a git repository, where an erasure does not reach history
    (athenaeum#3169). Read-only; no value is read.
    """
    rows: list[dict[str, Any]] = []
    for route in configured_routes(config):
        destination = route.to[0] if route.to else None
        rows.append(
            {
                "rule": route.rule_name,
                "subject": route.page_type or route.sensitivity_class,
                "destination": destination,
                "in_git": destination is not None
                and inside_git_repository(target_root(destination, config, knowledge_root)),
            }
        )
    return rows


def _decision_for_adapter_names(
    names: Sequence[str], rule: str | None, config: dict[str, Any] | None
) -> RouteDecision:
    adapters = available_adapters(config)
    for name in names:
        if name not in adapters:
            raise StorageConfigError(
                f"unknown storage location {name!r}; known locations: {sorted(adapters)}"
            )
    return RouteDecision(
        targets=tuple(names),
        rule=rule,
        sensitive=any(is_sensitive(name, config) for name in names),
    )


def _decision_for_class(
    entity_class: str, rule: str | None, config: dict[str, Any] | None
) -> RouteDecision:
    adapter = resolve_adapter_for_class(entity_class, config)
    return _decision_for_adapter_names((adapter.name,), rule, config)


def _excluded_field_names(
    surface_class: str, config: dict[str, Any] | None, record_meta: Mapping[str, Any] | None
) -> tuple[str, ...]:
    return tuple(resolve_excluded_fields(surface_class, config, record_meta))


def _field_rule(surface_class: str, config: dict[str, Any] | None) -> str:
    if surface_class.startswith(_ROUTE_SURFACE_PREFIX):
        return f"storage.routes.{surface_class[len(_ROUTE_SURFACE_PREFIX):]}"
    return f"storage.mapping.{surface_class}"


def route_for(
    page_type: str | None,
    field: str | None = None,
    *,
    config: dict[str, Any] | None,
    record_meta: Mapping[str, Any] | None = None,
    surface_class: str | None = None,
) -> RouteDecision:
    """The ordered locations a field, or a whole page type, is stored in.

    Pure: reads *config* (and the in-memory *record_meta*) only -- no file
    access, no clock. It computes from the configuration keys that exist today
    and adds none. Three questions, one function:

    * ``route_for(page_type, config=...)`` -- a whole page type. The answer is
      the ``storage.mapping`` entry, as :func:`resolve_adapter_for_class` gives
      it; ``rule`` is ``"storage.mapping.<type>"``, or ``None`` when the type is
      unmapped and the default wiki surface applies.
    * ``route_for(page_type, field, config=...)`` -- one field of a page of that
      type. The surface class comes from
      :func:`surface_class_for_page_class`, the field list from
      :func:`resolve_excluded_fields`, and the class must be
      outside the corpus (:func:`is_excluded`). ``targets`` is empty when the
      value is kept on the page. *record_meta* is only consulted for a class
      with no configured or built-in field list, whose list is the record's own
      frontmatter minus bookkeeping.
      A field no rule of that page type places is then asked of the rule for
      the field on every page type (``page_type: "*"``, athenaeum#3526); the default
      rule for the values the engine writes does not apply to a value already on a
      page, so it leaves one where it is.
    * ``route_for(None, field, config=..., surface_class=...)`` -- the read
      path's form. The excluded-field join receives an ALREADY-RESOLVED surface
      class (never a page type) and its callers decide whether a join should
      happen at all, so this form skips both the page-class mapping and the
      :func:`is_excluded` gate: it answers only "is *field* on this surface
      class's field list", with ``targets`` the class's adapter when it is and
      empty when it is not.
    * ``route_for(None, field, config=...)`` -- no page type and no surface
      class: nothing to route by, so the field is kept on the page.

    **One fallback remains** (the second was removed by athenaeum#3168): the
    FIELD path falls back to the WIKI: a field of a class that is not outside the
    corpus, or not on its field list, is kept on the page (``targets == ()``,
    ``rule is None``). ``sensitivity_routing`` (free-text values) used to fall
    back to the built-in EXCLUDED location for a class with no rule; it now
    refuses such a class at load instead, so there is no value-routing fallback.

    **Discard (athenaeum#3168).** A ``storage.routes`` rule with ``to: []``
    answers with empty ``targets`` AND its ``rule`` set (``discarded`` is
    true): the page type, or the named fields of it, are stored nowhere. This
    is not the "no rule matched" answer, which also has empty ``targets`` but
    ``rule is None``. The read-path form (``surface_class=``) is not affected:
    a discarded value was never stored.

    Raises:
        StorageConfigError: A mapping names a location that is not a known
            adapter.
    """
    if surface_class is not None:
        if field is None or field not in _excluded_field_names(surface_class, config, record_meta):
            return RouteDecision((), None, False)
        return _decision_for_class(surface_class, _field_rule(surface_class, config), config)

    if page_type is None or not page_type.strip():
        return RouteDecision((), None, False)
    page_type = _as_written(page_type, config)

    # A ``to: []`` rule decides first: its decision has no targets and names the
    # rule (athenaeum#3168), which is what tells it apart from "no rule matched".
    discarded_whole, discarded_fields = _discard_rules(config)
    if page_type.strip() in discarded_whole:
        return RouteDecision((), discarded_whole[page_type.strip()], False)
    if field is not None and field in discarded_fields.get(page_type.strip(), {}):
        return RouteDecision((), discarded_fields[page_type.strip()][field], False)

    if field is None:
        cls = page_type.strip()
        if cls in resolve_storage_mapping(config):
            return _decision_for_class(cls, f"storage.mapping.{cls}", config)
        if cls in _route_tables(config)[0]:
            return _decision_for_class(cls, f"storage.routes.{cls}", config)
        # No mapping entry: the default wiki surface, in the corpus. Answered
        # without resolving the adapter table, exactly as the value-routing
        # path never resolved it for an unmapped class.
        return RouteDecision((DEFAULT_ADAPTER_NAME,), None, False)

    surface_class = surface_class_for_page_class(page_type, config)
    if (
        surface_class
        and is_excluded(surface_class, config)
        and field in _excluded_field_names(surface_class, config, record_meta)
    ):
        return _decision_for_class(surface_class, _field_rule(surface_class, config), config)
    # No rule of this page type places the field: a rule that names it on every page type
    # does (a field rule outranks the whole-type rule, so the whole type is not asked).
    placed = placement_for(config, page_type=page_type.strip(), field=field, on_page=True)
    if placed.origin == "all-types field":
        if placed.location is None:
            return RouteDecision((), placed.rule, False)
        return _decision_for_adapter_names((placed.location,), placed.rule, config)
    return RouteDecision((), None, False)


def off_page_fields(
    config: dict[str, Any] | None,
) -> Callable[[str, Iterable[str]], list[str]]:
    """A check for :func:`athenaeum.schemas.validate_wiki_meta`'s inline-contact lint.

    The returned function takes a page type and field names, and gives back the names a
    storage rule routes off that page (to a location, or to nowhere). It gives none when
    *config* is ``None`` or the storage configuration is invalid. The schemas sit below
    storage, so their caller hands them the rules this way (athenaeum#3353).
    """

    def off_page(page_type: str, names: Iterable[str]) -> list[str]:
        if config is None:
            return []
        found: list[str] = []
        for name in names:
            try:
                decision = route_for(page_type, name, config=config)
            except StorageConfigError:
                return []
            if decision.targets or decision.discarded:
                found.append(name)
        return found

    return off_page


def surface_root_for_class(
    entity_class: str | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> Path:
    """Absolute on-disk root where pages of *entity_class* are persisted.

    The writer-facing entry point athenaeum#427's PII surface consumes: instead of
    hardcoding ``knowledge_root / "contacts"``, a writer asks the layer where a
    class lives and gets the surface root its adapter resolves to (``wiki/`` for
    the default, the configured excluded root for an excluded class).
    """
    return resolve_adapter_for_class(entity_class, config).resolve_root(knowledge_root)


def location_for_class(entity_class: str | None, config: dict[str, Any] | None) -> str:
    """The name of the storage location *entity_class* is held in (athenaeum#3176)."""
    return resolve_adapter_for_class(entity_class, config).name


@dataclass(frozen=True)
class Ref:
    """A logical reference to one stored object (athenaeum#3237).

    *namespace* is a backend namespace (``pages``, ``raw``, ``queue``, ``ledgers``,
    ``state``, ``config``, ``quarantine``); *name* the name in it. *page_type*
    (pages only) is what :func:`route_for` routes by. *location* pins the
    location. With a *page_type* the location must be one routing chose (a pinned
    location never overrides routing, vault routing or a discard rule); without
    one it is used as given, which is how ``ref_for_path`` refs (a path already
    says where it is) and non-routed namespaces work.
    """

    namespace: str
    name: str
    page_type: str | None = None
    location: str | None = None


@dataclass(frozen=True)
class Discard:
    """:func:`resolve`'s answer when a ``to: []`` rule stores the value nowhere."""

    rule: str


def resolve(
    ref: Ref, field: str | None = None, *, config: dict[str, Any] | None
) -> list[tuple[str, Any]] | Discard:
    """Where *ref* (or one *field* of it) is stored: ``[(location, Key)]`` or :class:`Discard`.

    Pure, from today's :func:`route_for` tables. Only an artifact whose declaration
    places it by page type (:func:`athenaeum.storage.registry.placement`: a page) of a
    known page type is routed; every other namespace lives in the default location. A
    value :func:`route_for` keeps on the page (no targets, no rule) resolves to
    the default location; a rule with several targets resolves to all of them,
    in order.
    """
    from athenaeum.storage.backend import Key

    key = Key(ref.namespace, ref.name)
    # The artifact's declaration, not the caller, says whether its page type places it.
    routed = (
        _registry.placement(ref.namespace, ref.name) == _registry.PLACEMENT_BY_PAGE_TYPE
        and ref.page_type is not None
    )
    if not routed and field is not None and ref.location is not None:
        raise ValueError("a field cannot be routed without a page type; drop the pinned location")
    if not routed:
        return [(ref.location or DEFAULT_ADAPTER_NAME, key)]
    decision = route_for(cast(str, ref.page_type), field, config=config)
    if decision.discarded:
        return Discard(cast(str, decision.rule))
    targets = decision.targets or (DEFAULT_ADAPTER_NAME,)
    if ref.location is not None and ref.location not in targets:
        raise ValueError(
            f"{ref.location!r} is not where a {ref.page_type!r} page"
            f"{' field ' + repr(field) if field else ''} is stored (routing says "
            f"{list(targets)}); a pinned location cannot override routing"
        )
    return [(target, key) for target in targets]


def surface_read_permitted(
    check: Callable[[str], bool] | None,
    surface_class: str,
    config: dict[str, Any] | None,
) -> bool:
    """Whether a sensitive read of *surface_class*'s excluded record may open it.

    *check* is a per-vault predicate (a location name in, a boolean out) a
    served process supplies for the request it is answering; ``None`` -- a local
    stdio server and the command line -- means the sensitive-read flag alone
    decides. A surface class that is not outside the corpus has no vault, so
    nothing is asked. The check is made before the record is looked up.
    """
    if check is None or not is_excluded(surface_class, config):
        return True
    return check(location_for_class(surface_class, config))


class PrivateStoreAway(ReadOnlySurfaceError):
    """A private store is not there now, such as one on a disk that is not connected
    (athenaeum#4486). A note that needs it is not at fault: it waits and is tried again."""


class SurfaceNotIndexedError(StorageConfigError):
    """A compile write was routed to a surface that is not indexed (athenaeum#2618).

    ``storage.mapping`` sends the class to a surface whose corpus policy has
    ``embedded: false`` (e.g. the built-in ``excluded`` surface). The compile
    paths write pages that join the corpus, so they refuse rather than park
    them where recall can never see them; only the excluded-surface writers
    (PII, corrections, storage migration) may write there.
    """


def page_write_root_for_class(
    entity_class: str | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> Path:
    """Directory a NEW page of *entity_class* is written to (athenaeum#2618).

    The compile write paths (entity creation, batch apply, page recompile)
    call this once per entity instead of assuming ``wiki/``. With no
    ``storage.mapping`` for the class it is the default wiki surface, so an
    unconfigured deployment writes to the same paths as before. Raises
    :class:`SurfaceNotIndexedError` when the class maps to a surface that is
    not indexed, :class:`ReadOnlySurfaceError` when it maps to a surface
    declared ``read_only`` (athenaeum#2621), and :class:`StorageConfigError`
    for an unknown adapter.
    """
    adapter = resolve_adapter_for_class(entity_class, config)
    return _write_root_for_adapter(
        adapter,
        entity_class,
        config,
        knowledge_root,
        vault_ok=vault_route_for_page_type(entity_class, config) == adapter.name,
    )


def vault_route_for_page_type(page_type: str | None, config: dict[str, Any] | None) -> str | None:
    """The vault a whole page type is written to by a ``storage.routes`` rule, else ``None``.

    A rule with no ``fields`` for *page_type* whose primary target (the first
    of ``to``) is sensitive (:func:`is_sensitive`) sends whole pages of the type
    to that vault (athenaeum#3174). ``storage.mapping`` entries, field rules,
    discards and a target that is merely outside the corpus are not vault
    routes, so the compile write guard stays closed for them.
    """
    cls = (page_type or "").strip()
    if not cls:
        return None
    for route in configured_routes(config):
        if route.page_type is None or route.page_type.casefold() != cls.casefold():
            continue
        if route.fields is not None or route.discard:
            continue
        return route.to[0] if is_sensitive(route.to[0], config) else None
    return None


def location_off_the_index(page_type: str | None, config: dict[str, Any] | None) -> str | None:
    """The location outside the search index that a setting sends whole pages of *page_type*
    to, else ``None``. It is a vault, or compile refuses to write a page there."""
    adapter = resolve_adapter_for_class(page_type, config)
    if adapter.name == DEFAULT_ADAPTER_NAME or adapter.corpus_policy.embedded:
        return None
    return adapter.name


def types_off_the_index(config: dict[str, Any] | None) -> dict[str, str]:
    """Each page type a setting keeps outside the index, as
    :func:`athenaeum.storage.fold_type` spells it -> its location (athenaeum#3174)."""
    named = [route.page_type for route in configured_routes(config) if route.page_type]
    named.extend(resolve_storage_mapping(config))
    found = {fold_type(name): location_off_the_index(name, config) for name in named if name != "*"}
    return {name: location for name, location in found.items() if location is not None}


#: The folder of a private location that holds the pages a privacy rule sent there whole
#: (athenaeum#4486). Apart from the contact records at the top of the location: a page and
#: the record of the same person have one uid, and often one file name.
WHOLE_PAGES_DIR = "whole-pages"


def page_rule_for(
    meta: Mapping[str, Any] | None, config: dict[str, Any] | None
) -> privacy_rules.PageRule | None:
    """The privacy rule that keeps the page with frontmatter *meta* in a private store."""
    return privacy_rules.page_rules(config).rule_for(meta)


def label_rules(config: dict[str, Any] | None) -> privacy_rules.PageRules:
    """The privacy rules that pick whole pages; none when they cannot be read, which
    :func:`whole_page_types` answers by holding every raw file."""
    try:
        return privacy_rules.page_rules(config)
    except StorageConfigError:
        return privacy_rules.PageRules()


#: Before the file name of a folded page there: the text it had before the fold. Such a file
#: has the page's uid and is no page.
FOLDED_TEXT_PREFIX = "_folded-"


def whole_page_name(filename: str) -> str:
    """The ``pages`` name of the page file *filename* in a location that keeps it whole."""
    return f"{WHOLE_PAGES_DIR}/{filename}"


def whole_page_write_root(location: str, config: dict[str, Any] | None, home: Path) -> Path:
    """The folder of *location* a page rule's pages are written to.

    Raises :class:`ReadOnlySurfaceError`, which every caller answers by keeping what it has,
    when the location may not be written, is inside a folder that is read as public, or, as
    :class:`PrivateStoreAway`, is a folder elsewhere that is not there now (a disk that is
    not connected): making it would put the page in a place that disappears under the disk.
    """
    adapter = available_adapters(config)[location]
    root = _write_root_for_adapter(adapter, "whole page", config, home, vault_ok=True)
    if any(_is_within(root, home / public) for public in ("wiki", "raw")):
        raise ReadOnlySurfaceError(
            f"location {location!r} is inside wiki/ or raw/, so a page kept there is not private"
        )
    if not local.probe(root).is_dir and not _is_within(root, home):
        raise PrivateStoreAway(f"location {location!r} is not there: {root} does not exist")
    return root / WHOLE_PAGES_DIR


def whole_page_folders(
    config: dict[str, Any] | None, knowledge_root: Path
) -> list[tuple[str, Path]]:
    """``(location, folder)`` of every folder that holds only whole private pages.

    A private location counts once it has the folder, whether or not a rule still names it,
    so a page stays readable when its rule is changed or removed.
    """
    named = {rule.store for rule in privacy_rules.page_rules(config).rules}
    return [
        (name, folder)
        for name, adapter in available_adapters(config).items()
        if is_sensitive(name, config) and not adapter.corpus_policy.in_corpus
        for folder in [adapter.resolve_root(knowledge_root) / WHOLE_PAGES_DIR]
        if name in named or local.probe(folder).is_dir
    ]


def vault_page_roots(config: dict[str, Any] | None, knowledge_root: Path) -> dict[str, Path]:
    """Vault name -> root for every vault that holds whole pages: one a page type is routed
    to (athenaeum#3174) or one with pages a privacy rule sent there (athenaeum#4486)."""
    roots: dict[str, Path] = {
        name: folder.parent for name, folder in whole_page_folders(config, knowledge_root)
    }
    for route in configured_routes(config):
        if route.page_type is None or route.fields is not None or route.discard:
            continue
        name = route.to[0]
        if name not in roots and is_sensitive(name, config):
            roots[name] = available_adapters(config)[name].resolve_root(knowledge_root)
    return roots


def vault_for_path(path: Path, config: dict[str, Any] | None, knowledge_root: Path) -> str | None:
    """The vault *path* is under, when a page-type rule sends whole pages there (athenaeum#3174).

    Decided by file identity (:func:`athenaeum.storage.paths.is_within_path`), so a
    case alias or a symlinked spelling of a vault is the same vault. Fails closed:
    a path the kernel cannot resolve is reported as under the first vault rather
    than as under none, so a sensitive page is never treated as ordinary.
    """
    for name, root in vault_page_roots(config, knowledge_root).items():
        if _protected_within(path, root, proper=True):
            return name
    return None


# Pages written to each vault this run (athenaeum#3174): vault names and counts
# only -- never a title, a uid or any body text.
_VAULT_PAGE_COUNTS: dict[str, int] = {}
_VAULT_PAGE_LOCK = threading.Lock()


def note_vault_page(vault: str | None) -> None:
    """Count one page written to *vault* (a location name, never page content)."""
    if not vault:
        return
    with _VAULT_PAGE_LOCK:
        _VAULT_PAGE_COUNTS[vault] = _VAULT_PAGE_COUNTS.get(vault, 0) + 1


def vault_page_counts() -> dict[str, int]:
    """A snapshot of the per-vault page counts, for the run summary."""
    with _VAULT_PAGE_LOCK:
        return dict(sorted(_VAULT_PAGE_COUNTS.items()))


def reset_vault_page_counts() -> None:
    """Zero the per-vault counts (the start of a run)."""
    with _VAULT_PAGE_LOCK:
        _VAULT_PAGE_COUNTS.clear()


def _write_root_for_adapter(
    adapter: StorageAdapter,
    entity_class: str | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    *,
    vault_ok: bool = False,
) -> Path:
    """The write-guard checks shared by the type-derived and store-named routes.

    *vault_ok* lifts only the not-indexed refusal, and only for a sensitive
    adapter reached through a page-type rule (athenaeum#3174).
    """
    if adapter.read_only:
        raise ReadOnlySurfaceError(
            f"entity class {entity_class!r} maps to surface {adapter.name!r}, which is "
            "declared read_only; compile never writes a page there"
        )
    declared = declared_compile_refusal(adapter.name, config, knowledge_root)
    if declared:
        raise ReadOnlySurfaceError(
            f"entity class {entity_class!r} maps to surface {adapter.name!r}, but {declared}"
        )
    if not adapter.corpus_policy.embedded and not (vault_ok and adapter.sensitive):
        raise SurfaceNotIndexedError(
            f"entity class {entity_class!r} maps to surface {adapter.name!r}, which is "
            "not indexed (embedded: false); compile cannot write pages there"
        )
    return adapter.resolve_root(knowledge_root)


def page_write_root_for_store(
    store: str,
    entity_class: str | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> Path:
    """Directory a NEW page is written to for the store an intake decision named.

    ``personal`` is the default wiki surface; any other word names a configured
    adapter. Same guards as :func:`page_write_root_for_class` (read-only,
    declared-refusal, not-indexed). A store this install does not hold raises
    :class:`StorageConfigError`. Intake routing S3a (athenaeum#2999).
    """
    adapters = available_adapters(config)
    if "personal" in adapters:
        raise StorageConfigError(
            "storage.adapters.personal collides with the reserved store word "
            "'personal' (the default wiki surface) -- pick a different adapter name"
        )
    name = DEFAULT_ADAPTER_NAME if store == "personal" else store
    adapter = adapters.get(name)
    if adapter is None:
        raise StorageConfigError(
            f"intake decision names store {store!r}, which this install does not hold"
        )
    return _write_root_for_adapter(
        adapter,
        entity_class,
        config,
        knowledge_root,
        vault_ok=vault_route_for_page_type(entity_class, config) == adapter.name,
    )


def store_opaque_filenames(store: str, config: dict[str, Any] | None) -> bool:
    """Whether new pages written to *store* get uid-only file names (athenaeum#3077).

    *store* is an intake-decision store word (``personal`` is the default wiki
    surface, which cannot opt in). A store this install does not hold is ``False``.
    """
    name = DEFAULT_ADAPTER_NAME if store == "personal" else store
    adapter = available_adapters(config).get(name)
    return bool(adapter is not None and adapter.opaque_filenames)


def resolve_store_for_class(
    entity_class: str | None,
    config: dict[str, Any] | None,
    knowledge_root: Path,
) -> Store:
    """Store-backed counterpart to :func:`surface_root_for_class` (issue athenaeum#976).

    Same fail-closed resolution as :func:`surface_root_for_class` — an
    *entity_class* that ``storage.mapping`` routes to an unknown adapter
    raises :class:`StorageConfigError` here too — but returns a
    :class:`athenaeum.storage.filestore.Store` handle instead of a bare
    :class:`~pathlib.Path`.

    Lives HERE, alongside :func:`surface_root_for_class` (the issue's
    acceptance criterion), rather than in :mod:`athenaeum.storage.filestore` the way
    ``docs/extending/whole-store-adapter-design.md`` §6.4's layering paragraph
    describes. That module is deliberately built with no import of this one
    (see its docstring) so this module can import IT — a real, one-directional,
    module-level import — without the two forming a 2-node import-graph SCC
    (``tests/test_import_graph_acyclic.py``, zero-tolerance since issue
    athenaeum#640). This is the one place S1's contract reading departs from
    the design note's stated module split; the resulting shape still honors
    D5 ("the existing seam is extended, never forked") — there is exactly one
    ``resolve_store_for_class`` implementation, defined here, and
    :class:`~athenaeum.storage.filestore.FilesystemStore` has no second entry point.

    Builds a ``{surface_name: root}`` mapping from every adapter this
    *config* makes available (:func:`available_adapters`) — not just the one
    *entity_class* resolves to — so the returned :class:`Store` can address
    any configured surface via ``StoreKey.surface``, matching the protocol's
    "keys carry surface" shape (design note §6.2 D2) rather than binding one
    store instance to one surface.
    """
    resolve_adapter_for_class(entity_class, config)  # fail-closed validation only
    return open_store(config, knowledge_root)


def open_store(
    config: dict[str, Any] | None,
    knowledge_root: Path,
    *,
    extra_surfaces: Mapping[str, Path] | None = None,
) -> FilesystemStore:
    """The one place production code builds a :class:`~athenaeum.storage.filestore.FilesystemStore`
    (issue athenaeum#2614).

    Returns a store whose surface map carries every surface this *config*
    makes available (:func:`available_adapters`, keyed by adapter name), so a
    capability check made against it answers for the configured layout rather
    than the default one. A *config* of ``None`` (or one with no ``storage:``
    section) yields the built-in surfaces only, which is what every caller
    that built ``FilesystemStore(knowledge_root, {})`` by hand effectively had
    — those surfaces are only ever addressed by ``StoreKey.surface``, which
    such callers did not use.

    *extra_surfaces* adds caller-private surfaces (``{name: root}``) on top of the
    configured ones — for a module that addresses its own internal surface
    names (quarantine, the search index build) and has no config to derive
    them from. An extra root wins over a configured surface of the same name.

    ``tests/storage_wave/test_storage_boundary.py`` fails the build if any other
    production module constructs a ``FilesystemStore`` directly.
    """
    if main_store_backend(config) == "memory":
        raise StorageConfigError(
            "storage.backend is 'memory', which only the storage facade can open "
            "(athenaeum.storage.facade.open_store)"
        )
    return _open_filesystem_store(
        config,
        knowledge_root,
        available_adapters(config),
        history=resolve_storage_history(config),
        extra_surfaces=extra_surfaces,
    )


def _open_filesystem_store(
    config: dict[str, Any] | None,
    knowledge_root: Path,
    adapters: Mapping[str, StorageAdapter],
    *,
    history: str,
    extra_surfaces: Mapping[str, Path] | None = None,
    hold_raw: bool = True,
) -> FilesystemStore:
    """The store addressing *adapters*' locations, for :func:`open_store` and
    :func:`open_history_store`. *hold_raw* is false when *knowledge_root* is no directory."""
    roots: dict[str, Path] = {
        name: adapter.resolve_root(knowledge_root)
        for name, adapter in adapters.items()
    }
    if extra_surfaces:
        roots.update(extra_surfaces)
    # athenaeum#3507: a store opened WITH a config records its hooks-and-signing setting
    # against its own roots; one opened without (``config=None``) records nothing, so it
    # cannot switch another store's setting off.
    if config is not None:
        enabled = resolve_storage_git_hooks_and_signing(config)
        for git_root in (knowledge_root, *roots.values()):
            set_repo_hooks_and_signing(git_root, enabled)
    non_purgeable = {
        name for name, adapter in adapters.items() if not adapter.purgeable
    }
    read_only = {name for name, adapter in adapters.items() if adapter.read_only}
    surface_history = {
        name: adapter.history
        for name, adapter in adapters.items()
        if adapter.history is not None
    }
    spec = StoreBuildSpec(
        config=config,
        knowledge_root=knowledge_root,
        roots=roots,
        non_purgeable_surfaces=frozenset(non_purgeable),
        read_only_surfaces=frozenset(read_only),
        history=history,
        surface_history=surface_history,
        write_gate=lambda surface: declared_compile_refusal(surface, config, knowledge_root),
    )
    # Declared FilesystemStore: existing callers use its extras (sync_repos,
    # surface_repo, ...) that the ``Store`` protocol does not carry. A
    # registered implementation reaches them only if it provides the same
    # attributes; narrowing callers to the protocol is a separate change.
    store = cast(FilesystemStore, _store_factory_for(adapters)(spec))
    note_private_root(config, Path(knowledge_root))
    # athenaeum#3178: with a routing or discard rule configured and
    # librarian.hold_unscreened_raw on, whole-directory commits leave unscreened
    # raw files out.
    # No config leaves a registered hold alone, as raw_screening.install_raw_hold does.
    if config is not None and hold_raw:
        from athenaeum.storage.backends.git import set_raw_hold
        from athenaeum.storage.wiki_dir import dir_view

        root = Path(os.path.abspath(knowledge_root))
        set_raw_hold(root, raw_hold_for(lambda: dir_view(root), config))
    return store


def open_history_store(
    config: dict[str, Any] | None, knowledge_root: Path
) -> FilesystemStore:
    """The part of a store that can have git history, for restore points and repositories.

    For a caller that asks whether the store is versioned, takes a snapshot, or lists the
    repositories its locations live in (athenaeum#3221). A store with no location in
    memory gets :func:`open_store`'s answer. A location in memory has no history and is in
    no repository, so it is left out: the main store in memory declares ``history: none``
    and is not versioned, a snapshot commits nothing for it, and any read or write of it
    through this store raises
    :class:`~athenaeum.storage.filestore.UnknownSurfaceError`. Content goes through the
    storage facade.
    """
    memory_main = main_store_backend(config) == "memory"
    adapters = available_adapters(config)
    in_memory = {
        name
        for name, adapter in adapters.items()
        if adapter.backend == "memory" or (memory_main and adapter.backend is None)
    }
    if not in_memory:
        return open_store(config, knowledge_root)
    return _open_filesystem_store(
        config,
        knowledge_root,
        {name: adapter for name, adapter in adapters.items() if name not in in_memory},
        history="none" if memory_main else resolve_storage_history(config),
        hold_raw=not memory_main,
    )


def rules_configured(config: dict[str, Any] | None) -> bool:
    """True when at least one routing or discard rule is configured.

    A rule is ``sensitivity.routing.enabled`` (value routing) or any
    ``storage.routes`` entry (a field, page-type or class route, or a discard), or a
    privacy rule that picks whole pages. A
    configuration that cannot be read counts as configured: the hold then errs
    toward keeping values out of commits.
    """
    try:
        if resolve_sensitivity_routing(config).get("enabled", False):
            return True
    except ValueError:
        return True
    if labelled(config):  # athenaeum#4490
        return True
    try:
        return bool(configured_routes(config) or privacy_rules.page_rules(config))
    except StorageConfigError:
        return True


def hold_requested(config: dict[str, Any] | None) -> bool:
    """``librarian.hold_unscreened_raw`` (default on); an unreadable value reads as on."""
    try:
        return resolve_hold_unscreened_raw(config)
    except StorageConfigError:
        return True


def hold_active(config: dict[str, Any] | None) -> bool:
    """The hold is on AND at least one rule exists; with no rule nothing is held."""
    return hold_requested(config) and rules_configured(config)


def raw_hold_for(
    root_view: Callable[[], DirView], config: dict[str, Any] | None
) -> RawHold | None:
    """The hold *config* asks for over *root_view* (see
    :func:`athenaeum.storage.raw_hold.make_raw_hold`), or ``None``."""
    # athenaeum#4490, athenaeum#4561
    if hold_active(config) or labelled(config) or privacy_rules.own_rules(config):
        return make_raw_hold(root_view, config)
    return None


def _store_factory_for(adapters: Mapping[str, StorageAdapter]) -> StoreFactory:
    """The factory that builds the one store addressing *adapters*' locations.

    Adapters sharing an implementation share one instance. The built-in
    surfaces are always present and are filesystem-backed, so a single
    registered implementation takes over the whole store (it addresses every
    location); two distinct registered implementations cannot share one store
    and are refused (mixed implementations are out of scope).
    """
    used: set[str] = set()
    for name, adapter in adapters.items():
        if adapter.backend == "memory":
            raise StorageConfigError(
                f"storage adapter {name!r} uses backend 'memory', which only the storage "
                "facade can open (athenaeum.storage.facade.open_store)"
            )
        used.add(
            _validate_backing_store(
                adapter.backing_store, f"storage adapter {name!r} backing_store"
            )
        )
    custom = sorted(used - set(BUILTIN_BACKING_STORES))
    if len(custom) > 1:
        raise StorageConfigError(
            f"storage adapters use more than one store implementation "
            f"({', '.join(repr(n) for n in custom)}); one store addresses every "
            "location, so every adapter must use the same non-filesystem "
            "backing_store (or 'markdown')"
        )
    if custom:
        return _STORE_BACKENDS[custom[0]]
    return _filesystem_store_factory


def _filesystem_store_factory(spec: StoreBuildSpec) -> Store:
    return FilesystemStore(
        spec.knowledge_root,
        dict(spec.roots),
        non_purgeable_surfaces=spec.non_purgeable_surfaces,
        read_only_surfaces=spec.read_only_surfaces,
        history=spec.history,
        surface_history=spec.surface_history,
        write_gate=spec.write_gate,
    )


# ---------------------------------------------------------------------------
# Read-only surfaces: the ONE path-based write guard (athenaeum#2621)
# ---------------------------------------------------------------------------


def read_only_surface_roots(
    config: dict[str, Any] | None, knowledge_root: Path
) -> dict[str, Path]:
    """``{surface name: resolved root}`` for every surface declared ``read_only``."""
    if config is None:
        config = load_config(knowledge_root)
    return {
        name: adapter.resolve_root(knowledge_root).resolve()
        for name, adapter in available_adapters(config).items()
        if adapter.read_only
    }


def declared_compile_refusal(
    surface: str, config: dict[str, Any] | None, knowledge_root: Path
) -> str | None:
    """Why the surface named *surface* refuses a write for lack of declared compile.

    The declaration layer of the write guard (design note §9, access S3): a
    surface whose ``_store/access.yaml`` does not grant the owner compile is
    refused, whatever its adapter's ``read_only`` says. It can only narrow:
    ``None`` (no refusal) when the surface has no declaration, or the rights held
    include compile. A declaration that is invalid, or a directory that cannot
    answer, holds the owner as a reader only, so it refuses. Rights come from the
    run-start table (:func:`athenaeum.store_rights.declared_surface_rights`); this
    is called only on a write, never on the recall path.
    """
    if config is None:
        config = load_config(knowledge_root)
    adapter = available_adapters(config).get(surface)
    if adapter is None:
        return None
    root = adapter.resolve_root(knowledge_root)
    rights = store_rights_resolver().declared_surface_rights(root, resolve_owner_asserter(config))
    if rights is None or "compile" in rights:
        return None
    held = ",".join(sorted(rights)) or "none"
    return (
        "its store declaration does not grant this install compile "
        f"(rights held: {held}); a page there is never written from here"
    )


def declared_compile_refusal_of(
    path: Path, config: dict[str, Any] | None, knowledge_root: Path
) -> tuple[str, str] | None:
    """``(surface, reason)`` when *path* lies on a surface the declaration refuses.

    Containment is decided by file identity, so a case alias of the surface is the
    surface. Fails closed: a path the kernel cannot resolve is treated as lying on
    every surface, so the surface's declaration is consulted and refuses it.
    """
    if config is None:
        config = load_config(knowledge_root)
    for name, adapter in available_adapters(config).items():
        root = adapter.resolve_root(knowledge_root)
        if _protected_within(path, root):
            reason = declared_compile_refusal(name, config, knowledge_root)
            if reason:
                return name, reason
    return None


def read_only_surface_of(
    path: Path, config: dict[str, Any] | None, knowledge_root: Path
) -> str | None:
    """The read-only surface *path* lives on, else ``None``.

    Containment is decided by file identity (:func:`athenaeum.storage.paths.is_within_path`),
    so a case alias or a symlinked spelling of the surface is the surface. Fails
    closed: a path the kernel cannot resolve is reported as on the first read-only
    surface, never as on none, so a write guard cannot be bypassed by an
    unresolvable spelling.
    """
    roots = read_only_surface_roots(config, knowledge_root)
    for name, root in roots.items():
        if _protected_within(path, root):
            return name
    return None


def is_read_only_path(
    path: Path, config: dict[str, Any] | None, knowledge_root: Path
) -> bool:
    """Whether *path* lies under a surface declared ``read_only``."""
    return read_only_surface_of(path, config, knowledge_root) is not None


def require_writable_path(
    path: Path,
    knowledge_root: Path,
    config: dict[str, Any] | None = None,
    *,
    op: str = "write",
) -> None:
    """Raise :class:`ReadOnlySurfaceError` when *path* is on a read-only surface.

    The ONE guard for writers that write through a bare ``Path`` instead of
    the store (compile, structured upsert, merge, fold, repair, retire,
    migration): each calls it with the page it is about to change or remove,
    BEFORE the write. A deployment declaring no ``read_only`` surface pays one
    config read and gets a no-op.
    """
    surface = read_only_surface_of(path, config, knowledge_root)
    if surface is not None:
        raise ReadOnlySurfaceError(
            f"{op} refused on {path}: it lives on surface {surface!r}, declared "
            "read_only (a shared mount this install never writes)"
        )
    refused = declared_compile_refusal_of(path, config, knowledge_root)
    if refused is not None:
        raise ReadOnlySurfaceError(
            f"{op} refused on {path}: it lives on surface {refused[0]!r}, and {refused[1]}"
        )


def require_writable_paths(
    paths: Sequence[Path],
    knowledge_root: Path,
    config: dict[str, Any] | None = None,
    *,
    op: str = "write",
) -> None:
    """:func:`require_writable_path` over *paths*, reading the config once.

    Used at the entry of an apply operation, so it refuses whole before the
    first page is changed rather than half-way through.
    """
    if config is None:
        config = load_config(knowledge_root)
    for path in paths:
        require_writable_path(path, knowledge_root, config, op=op)


def refuse_read_only_write(
    path: Path,
    knowledge_root: Path,
    config: dict[str, Any] | None = None,
    *,
    op: str = "write",
) -> str | None:
    """Non-raising form of :func:`require_writable_path` for a batch writer.

    Returns the refusal message (``"ReadOnlySurfaceError: ..."``) when *path*
    is on a read-only surface, else ``None``. A writer that loops over many
    pages (compile) uses this to skip the one page, log the refusal and carry
    on, rather than abort the run; the page is left byte-for-byte untouched.
    """
    try:
        require_writable_path(path, knowledge_root, config, op=op)
    except ReadOnlySurfaceError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


# ---------------------------------------------------------------------------
# Indexed surfaces: the ONE derivation of "which roots feed the search index"
# ---------------------------------------------------------------------------


class IndexedSurfaceError(StorageConfigError):
    """Raised when the set of indexed roots is unsafe or ambiguous.

    Two cases, both refused at config resolution (never at scan time):

    * an indexed root that equals, contains, or sits inside the root of a
      surface that is NOT indexed (``embedded: false``, e.g. the built-in
      ``excluded`` surface) -- the data that surface keeps out of the index
      would otherwise be one overlapping directory away from entering it;
    * two indexed roots that would produce the same indexed-name prefix, so
      their pages would collide (or silently shadow each other) in the index.
    """


@dataclass(frozen=True)
class IndexedSurface:
    """One non-wiki root the index scans: its indexed-name *prefix* + *root*.

    Indexed names are ``<prefix>/<relpath>``. A configured storage surface
    uses its surface (adapter) name as the prefix, so renaming the folder it
    lives in does not orphan its index rows. A bare ``recall.extra_intake_roots``
    entry keeps its historical prefix, the folder basename.
    """

    prefix: str
    root: Path
    #: True for a raw-intake root (a bare ``recall.extra_intake_roots`` entry),
    #: False for a configured storage surface of compiled pages. Only intake
    #: roots are subject to the relevance-policy ``never`` filter at index time
    #: (athenaeum#2648).
    #: (Excluded from equality: it is a scan hint, not part of a surface's identity.)
    intake: bool = field(default=False, compare=False)


#: What the index scan and the hit-path resolvers accept per extra root: a
#: bare :class:`~pathlib.Path` (prefix = folder basename, the historical shape)
#: or an :class:`IndexedSurface` carrying its own prefix.
IndexedRoot = Path | IndexedSurface


def as_indexed_surface(item: IndexedRoot) -> IndexedSurface:
    """Normalize a bare :class:`~pathlib.Path` to its :class:`IndexedSurface`."""
    # Duck-typed on purpose (not ``isinstance(item, IndexedSurface)``): a test
    # that reloads this module mints a second IndexedSurface class, and an
    # isinstance check would then turn a surface into a bad Path (athenaeum#2616).
    if isinstance(item, (str, os.PathLike)):
        path = Path(item)
        return IndexedSurface(prefix=path.name, root=path, intake=True)
    return item


def _protected_within(path: Path | str, root: Path, *, proper: bool = False) -> bool:
    """Whether *path* is *root* or inside it, by file identity, for a protection check.

    Fails closed: a path the kernel cannot resolve (a symlink loop, ``..`` through a
    missing directory) or a root that cannot be examined answers ``True``, because a
    protection check must never answer "not protected" for a path it could not
    judge. *proper* excludes *root* itself.
    """
    try:
        if not paths.is_within_path(path, root):
            return False
        return not (proper and paths.is_within_path(root, path))
    except (paths.PathRefused, OSError):
        return True


def _is_within(inner: Path, outer: Path) -> bool:
    return _protected_within(inner, outer)


def validate_indexed_surfaces(
    indexed: Sequence[IndexedSurface],
    non_indexed: Mapping[str, Path],
    *,
    wiki_root: Path | None = None,
) -> None:
    """Refuse an unsafe or ambiguous indexed-root set (see :class:`IndexedSurfaceError`).

    *indexed* is the list of non-wiki indexed roots; *non_indexed* maps the
    name of each surface that is not indexed to its root. *wiki_root*, when
    given, reserves the ``wiki`` prefix (an indexed root whose prefix is
    ``wiki`` would shadow wiki hits); it is not overlap-checked, because
    surfaces inside ``wiki/`` are filtered per page class at scan time.
    """
    entries = list(indexed)
    # The default wiki surface is deliberately NOT in the overlap check: a
    # non-indexed surface rooted at or inside ``wiki/`` is the supported
    # athenaeum#532 shape, kept out of the index per page class by the
    # scan-time ``is_embedded`` filter (both scans walk the page and drop it).
    # Refusing it here would break existing deployments. *wiki_root* only
    # reserves the ``wiki`` prefix.
    checked: list[tuple[str, Path]] = [(e.prefix, e.root) for e in entries]
    seen: dict[str, Path] = {}
    for entry in entries:
        if "/" in entry.prefix or not entry.prefix:
            raise IndexedSurfaceError(
                f"indexed root {entry.root} has an unusable index prefix "
                f"{entry.prefix!r}: it must be non-empty and contain no '/'"
            )
        if entry.prefix == "wiki":
            raise IndexedSurfaceError(
                f"indexed root {entry.root} would use the reserved index prefix "
                "'wiki' -- rename the surface or folder"
            )
        if entry.prefix in seen:
            raise IndexedSurfaceError(
                f"indexed roots {seen[entry.prefix]} and {entry.root} share the "
                f"index prefix {entry.prefix!r}; their pages would collide in the "
                "index -- rename one"
            )
        seen[entry.prefix] = entry.root
    # Overlap is decided by file identity; a root the kernel cannot resolve counts as
    # overlapping (the refusal side), never as clear (athenaeum#3513).
    for label, root in checked:
        for ex_name, ex_root in non_indexed.items():
            if _is_within(root, ex_root) or _is_within(ex_root, root):
                raise IndexedSurfaceError(
                    f"indexed root {root} ({label!r}) overlaps the root of the "
                    f"non-indexed surface {ex_name!r} ({ex_root}): it equals, "
                    "contains, or sits inside it, so excluded pages could enter "
                    "the index -- move one of them"
                )
    if wiki_root is not None:
        # Intake routing S15 (§8.1): a store's raw intake is never indexed -- a
        # message waiting for a store is not something the member's assistant
        # recalls. Refuse a root that is, holds or sits inside it, however it
        # got on the list (a surface, or ``recall.extra_intake_roots``).
        store_raw = wiki_root.parent / "raw" / STORE_RAW_DIRNAME
        for label, root in checked:
            if _is_within(root, store_raw) or _is_within(store_raw, root):
                raise IndexedSurfaceError(
                    f"indexed root {root} ({label!r}) equals, contains, or sits inside "
                    f"{store_raw}, a store's raw intake: messages waiting for a store "
                    "are never indexed or recalled -- remove it (for example from "
                    "recall.extra_intake_roots)"
                )


def gathered_surface_mounts(
    knowledge_root: Path, config: dict[str, Any] | None
) -> dict[str, tuple[Path, str | None]]:
    """``{name: (root, store_id)}`` of the surfaces the index gather mount-checks.

    Exactly the surfaces :func:`resolve_indexed_surfaces` tests for a mount
    refusal: ``embedded: true``, outside ``wiki/``, present on disk. Run-start
    reporting uses this so it never reports a surface the gather does not refuse.
    """
    wiki_root = knowledge_root / "wiki"
    out: dict[str, tuple[Path, str | None]] = {}
    for name, adapter in available_adapters(config).items():
        root = adapter.resolve_root(knowledge_root)
        if not adapter.corpus_policy.embedded:
            continue
        if _protected_within(root, wiki_root):  # by identity; unresolvable counts as inside
            continue
        if local.probe(root).is_dir:
            out[name] = (root, adapter.store_id)
    return out


def _declared_unmounted(
    name: str, root: Path, asserter: Mapping[str, Any] | None, store_id: str | None
) -> bool:
    """Whether the surface *name* is a declared store this install refuses to mount."""
    state = store_rights_resolver().declared_mount_state(name, root, asserter, store_id)
    return state.refusal is not None


def resolve_indexed_surfaces(
    knowledge_root: Path,
    config: dict[str, Any] | None,
    *,
    indexed_roots: list[Path] | None = None,
) -> list[IndexedSurface]:
    """The ONE resolver for the non-wiki roots the search index scans (athenaeum#2616).

    Used by both index backends' callers and by the hit-path resolvers, so
    what is indexed and what a hit resolves back to can never drift apart.
    Returns, in order: every configured storage surface whose corpus policy is
    ``embedded: true`` (prefix = surface name), then every
    ``recall.extra_intake_roots`` entry (prefix = folder basename, unchanged).
    The default wiki surface is not listed -- its names are bare, so an
    existing index needs no rebuild. With no extra surface configured the
    result is exactly today's extra-roots list, hence a byte-identical index.

    Raises :class:`IndexedSurfaceError` when an indexed root equals/contains/is
    inside a non-indexed surface root (including the case where that root is
    ALSO listed as an extra intake root), or two indexed roots share a prefix.
    The scan-time ``pii:`` flag filter stays as the second layer.

    A surface that is a declared store on which this install does not hold read
    (or whose adapter ``store_id`` differs from the declaration's) is left out
    (access S4, athenaeum#2989), so it is neither indexed nor recalled; nothing
    on disk is deleted. This is the one gather point for both the index build
    and recall, so the two cannot disagree.

    *indexed_roots* overrides the config's extra intake roots (callers that have
    already resolved them).
    """
    if config is None:
        config = load_config(knowledge_root)
    wiki_root = knowledge_root / "wiki"
    indexed: list[IndexedSurface] = []
    non_indexed: dict[str, Path] = {}
    unmounted: set[Path] = set()
    asserter = resolve_owner_asserter(config)
    for name, adapter in available_adapters(config).items():
        root = adapter.resolve_root(knowledge_root)
        if adapter.corpus_policy.embedded:
            if _protected_within(root, wiki_root):  # by identity; unresolvable counts as inside
                # The default wiki surface, or a surface inside it: the wiki
                # walk already scans these pages flat under bare names, so
                # listing them again would index them twice.
                continue
            if local.probe(root).is_dir:
                # Access S4: a declared store this install cannot read is not
                # mounted -- not indexed, so not recalled. Nothing is deleted.
                if _declared_unmounted(name, root, asserter, adapter.store_id):
                    unmounted.add(root.resolve())
                    continue
                indexed.append(IndexedSurface(prefix=name, root=root.resolve()))
        else:
            non_indexed[name] = root
    if indexed_roots is None:
        indexed_roots = resolve_extra_intake_roots(knowledge_root, config)
    already = {s_.root for s_ in indexed}
    indexed.extend(
        IndexedSurface(prefix=r.name, root=r, intake=True)
        for r in indexed_roots
        if r.resolve() not in already  # a surface also listed as an extra root
        and r.resolve() not in unmounted  # ... or one this install does not mount
    )
    validate_indexed_surfaces(indexed, non_indexed, wiki_root=wiki_root)
    return indexed


def resolve_locator_surfaces(
    knowledge_root: Path, config: dict[str, Any] | None = None
) -> list[IndexedSurface]:
    """The extra surfaces :class:`~athenaeum.storage.PageLocator` reads pages from (athenaeum#2617).

    The configured storage surfaces :func:`resolve_indexed_surfaces` includes
    (``embedded: true``, outside ``wiki/``), with its exclusion guards. Bare
    ``recall.extra_intake_roots`` entries are raw-intake folders, not page
    stores, so they are left out: a deployment with no extra storage surface
    gets ``[]`` and the historical wiki-only lookup.
    """
    return resolve_indexed_surfaces(knowledge_root, config, indexed_roots=[])


_RAW_INTAKE_FILENAME_RETRIES = 5


def _intake_filename() -> str:
    """A fresh UTC-timestamp + short-id ``.md`` raw-intake file name."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{timestamp}-{uuid.uuid4().hex[:8]}.md"


def _facade_raw_target(target_dir: Path) -> tuple[Any, Ref] | None:
    """The live facade that owns *target_dir* and the raw ``Ref`` of the directory, or ``None``.

    Matched against the open stores' location roots (a memory store's token
    included) by identity, so any spelling of the directory finds its store. ``None``
    when no live facade owns the directory or it is not inside the ``raw`` namespace
    of one.
    """
    # ``facade`` imports this module, and the import graph is pinned acyclic
    # (tests/test_import_graph_acyclic.py), so it is looked up by name: a facade
    # can only be live if its module has been imported.
    facade_mod = sys.modules.get("athenaeum.storage.facade")
    if facade_mod is None:
        return None
    probe_name = os.path.join(os.path.abspath(os.fspath(target_dir)), "probe.md")
    owner = None
    # Containment is decided by identity (``storage.paths``), as ``facade_for`` does, so a
    # symlinked temp dir, a case alias or a ``..`` spelling of the directory all match.
    for live in sorted(list(facade_mod._OPEN_FACADES), key=lambda f: f._serial, reverse=True):
        for root, _name in live._tokens:
            try:
                names = facade_mod._paths.names_within(probe_name, [root])[0]
            except facade_mod._paths.PathRefused:
                continue
            if names:
                owner, probe_name = live, os.path.join(os.path.abspath(root), *names)
                break
        if owner is not None:
            break
    if owner is None:
        return None
    try:
        # ``ref_for_path`` classifies files, so name a file under the directory.
        probe = owner.ref_for_path(probe_name)
    except ValueError:
        return None
    if probe.namespace != "raw":
        return None
    return owner, probe


def write_raw_intake(target_dir: Path, content: str) -> Path:
    """Persist one raw-intake file atomically under *target_dir* (issue athenaeum#534, M13).

    Mints a UTC-timestamp + short-id ``.md`` filename and writes it, retrying the
    (astronomically unlikely) filename collision. Returns the written path. This
    keeps the L5 MCP presentation layer out of the L0 filesystem: it validates +
    injects frontmatter, then delegates the write here.

    When *target_dir* is in the ``raw`` namespace of a store a live facade holds
    (athenaeum#3247), the file is created through that facade's raw space, so a
    memory-backed store is written in memory and never reaches the disk; the
    files backend writes the same bytes, name and ``0600`` mode, atomically.
    Otherwise (no store holds the directory) the directory is created and the file
    written via :func:`athenaeum.storage.filestore.atomic_write_text`, so an interrupted
    ``remember()`` never leaves a truncated intake file for the next compile to parse.
    """
    through = _facade_raw_target(target_dir)
    if through is not None:
        owner, probe = through
        directory = probe.name.rpartition("/")[0]
        prefix = f"{directory}/" if directory else ""
        data = content.encode("utf-8")
        from athenaeum.storage.backend import ConflictError  # the backend's "already exists"

        for _ in range(_RAW_INTAKE_FILENAME_RETRIES):
            name = _intake_filename()
            try:
                owner.raw.put(f"{prefix}{name}", data, expect=None, location=probe.location)
            except ConflictError:
                continue
            return Path(os.path.abspath(os.fspath(target_dir))) / name
        raise FileExistsError(
            f"could not mint a unique raw-intake filename under {target_dir} "
            f"after {_RAW_INTAKE_FILENAME_RETRIES} attempts"
        )

    target_dir.mkdir(parents=True, exist_ok=True)

    filepath: Path | None = None
    for _ in range(_RAW_INTAKE_FILENAME_RETRIES):
        candidate = target_dir / _intake_filename()
        if not candidate.exists():
            filepath = candidate
            break
    else:
        raise FileExistsError(
            f"could not mint a unique raw-intake filename under {target_dir} "
            f"after {_RAW_INTAKE_FILENAME_RETRIES} attempts"
        )

    page_changes.note(filepath.name)
    atomic_write_text(filepath, content)
    return filepath
