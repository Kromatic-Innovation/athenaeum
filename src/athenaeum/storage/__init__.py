# SPDX-License-Identifier: Apache-2.0
"""The storage package (storage epic athenaeum#3221).

Every name that ``athenaeum.storage`` exported when it was one module now lives
in :mod:`athenaeum.storage.routing`; :func:`load_config`, :func:`load_entity_index`
and :class:`PageLocator` live in :mod:`athenaeum.storage.loading`. This ``__init__``
imports nothing at module scope: a name resolves on first access, so importing a later storage
submodule (such as ``athenaeum.storage.local``) never pulls in
:mod:`athenaeum.config`. ``storage.local`` itself is served the same way.

``from athenaeum.storage import X`` and ``storage.X`` keep working for every
name the old module had, private names included. The lookup is not cached on
the package, so a test that patches a name on :mod:`athenaeum.storage.routing`
is seen by every reader. Patch ``athenaeum.storage.routing.X``, not
``athenaeum.storage.X``: code inside ``routing`` reads its own globals.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "BUILTIN_BACKING_STORES",
    "CorpusPolicy",
    "DEFAULT_ADAPTER_NAME",
    "EXCLUDED",
    "IndexedRoot",
    "IndexedSurface",
    "IndexedSurfaceError",
    "PREVIOUS_READ_MAPPING",
    "PageLocator",
    "REMOVED_ROUTING_KEYS",
    "RemovedRoutingKeysError",
    "RouteDecision",
    "STORE_RAW_DIRNAME",
    "SUGGEST_ROUTES_COMMAND",
    "StorageAdapter",
    "StorageConfigError",
    "StorageRoute",
    "StorageTargetError",
    "StoreBuildSpec",
    "StoreFactory",
    "SurfaceNotIndexedError",
    "UndeclaredMapping",
    "UndeclaredVaultDataError",
    "WIKI_MARKDOWN_EMBEDDED",
    "apply_to_targets",
    "as_indexed_surface",
    "available_adapters",
    "configured_excluded_fields",
    "configured_excluded_read_mapping",
    "configured_routes",
    "corpus_policy_for_class",
    "declared_compile_refusal",
    "declared_compile_refusal_of",
    "discard_counts",
    "discard_rule_for_field_any_type",
    "discarded_page_types",
    "gathered_surface_mounts",
    "inside_git_repository",
    "is_embedded",
    "is_excluded",
    "is_merge_eligible",
    "is_read_only_path",
    "is_recallable",
    "is_sensitive",
    "known_backing_stores",
    "load_config",
    "load_entity_index",
    "local",
    "location_for_class",
    "note_discard",
    "note_vault_page",
    "open_store",
    "page_embedding_disabled",
    "page_is_embedded",
    "page_write_root_for_class",
    "page_write_root_for_store",
    "read_only_surface_of",
    "read_only_surface_roots",
    "refuse_read_only_write",
    "refuse_removed_routing_keys",
    "register_adapter",
    "register_store_backend",
    "removed_routing_keys_message",
    "require_declared_for_sensitive_read",
    "require_writable_path",
    "require_writable_paths",
    "reset_discard_counts",
    "reset_vault_page_counts",
    "resolve_adapter_for_class",
    "resolve_indexed_surfaces",
    "resolve_locator_surfaces",
    "resolve_store_for_class",
    "route_for",
    "route_for_sensitivity_class",
    "route_target_summary",
    "routed_fields_for_mapped_class",
    "routed_storage_mapping",
    "routes_yaml",
    "storage_policy_configured",
    "store_opaque_filenames",
    "surface_read_permitted",
    "surface_root_for_class",
    "surface_visibility",
    "target_root",
    "undeclared_vault_mappings",
    "undeclared_vault_summary",
    "unregister_store_backend",
    "validate_indexed_surfaces",
    "vault_for_path",
    "vault_page_counts",
    "vault_page_roots",
    "vault_route_for_page_type",
    "write_raw_intake",
    "write_raw_intake_screened",
]


_LOADING_NAMES = frozenset({"PageLocator", "load_config", "load_entity_index"})


def __getattr__(name: str) -> Any:
    if name.startswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name == "local":
        return importlib.import_module("athenaeum.storage.local")
    if name in _LOADING_NAMES:
        loading = importlib.import_module("athenaeum.storage.loading")
        return getattr(loading, name)
    routing = importlib.import_module("athenaeum.storage.routing")
    try:
        return getattr(routing, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
