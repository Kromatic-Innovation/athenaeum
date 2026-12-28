# SPDX-License-Identifier: Apache-2.0
"""The storage package (storage epic athenaeum#3221).

Every name that ``athenaeum.storage`` exported when it was one module now lives
in :mod:`athenaeum.storage.routing`; :func:`load_config`, :func:`load_entity_index`
and :class:`PageLocator` live in :mod:`athenaeum.storage.loading`. This ``__init__``
imports nothing at module scope: a name resolves on first access, so importing a later storage
submodule (such as ``athenaeum.storage.local``) never pulls in
:mod:`athenaeum.config`. ``storage.local`` itself is served the same way.

The backend protocol, its conformance suite (:class:`BackendConformanceTests`),
:class:`MemoryBackend` and :class:`FilesBackend`
(athenaeum#3234) are served the same way, each from its own tier-0 module; the
helpers that emulate an optional capability (``append``, ``move``, ``changes``
and the rest) are reached as ``athenaeum.storage.backend.<helper>``.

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
    "ANY",
    "ARTIFACT_REGISTRY",
    "BUILTIN_BACKING_STORES",
    "CorpusPolicy",
    "DEFAULT_ADAPTER_NAME",
    "EXCLUDED",
    "IndexedRoot",
    "IndexedSurface",
    "IndexedSurfaceError",
    "PREVIOUS_READ_MAPPING",
    "PageLocator",
    "ScanStore",
    "REMOVED_ROUTING_KEYS",
    "RemovedRoutingKeysError",
    "RouteDecision",
    "STORE_RAW_DIRNAME",
    "AUTO_MEMORY_SKIP_NAMES",
    "out_of_scope_sources",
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
    "content_reader_for",
    "is_vault_record_name",
    "available_adapters",
    "declared_surfaces",
    "configured_excluded_fields",
    "configured_excluded_read_mapping",
    "configured_routes",
    "compile_placement",
    "placement_for",
    "Placement",
    "PlacementConflictError",
    "PlacementEntry",
    "PlacementTable",
    "Destination",
    "DiscardedPlacement",
    "append_ledger",
    "field_destination",
    "is_issued",
    "location_destination",
    "location_root",
    "move_record",
    "put_record",
    "record_destination",
    "records_root_for_read",
    "remove_record",
    "remove_record_entry",
    "value_class_destination",
    "vault_of_page",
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
    "legacy_multi_destination_routes",
    "known_backing_stores",
    "load_config",
    "entity_index_of",
    "load_entity_index",
    "load_schema_list",
    "local",
    "location_for_class",
    "surface_class_for_page_class",
    "resolve_excluded_fields",
    "rule_target_names",
    "rules_configured",
    "hold_requested",
    "hold_active",
    "raw_hold_for",
    "raw_hold",
    "note_discard",
    "note_vault_page",
    "open_history_store",
    "open_store",
    "deferred_journals",
    "quarantined_journals",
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
    "Backend",
    "BackendConformanceTests",
    "BackendError",
    "BackendKeyError",
    "Capabilities",
    "Change",
    "ChangeSet",
    "ConflictError",
    "FilesBackend",
    "InvalidCursorError",
    "KNOWLEDGE_ROOT_LAYOUT",
    "Key",
    "Lease",
    "LeaseHeldError",
    "LeaseLostError",
    "MemoryBackend",
    "Meta",
    "NamespaceLayout",
    "NotFoundError",
    "Page",
    "SURFACE_LAYOUT",
    "AccessDenied",
    "Authorizer",
    "AuthzDecision",
    "Caller",
    "DefaultAuthorizer",
    "using_authorizer",
    "using_stamper",
    "current_stamper_factory",
    "note_unlogged_refusal",
    "noting_unlogged_refusals",
    "Discard",
    "NoCallerError",
    "Ref",
    "SourceStamper",
    "StorageFacade",
    "VaultReadAsked",
    "acting_as",
    "close_facade",
    "open_facade",
    "resolve",
    "AdoptionReport",
    "Classifier",
    "ScreeningError",
    "Span",
    "free_or_matching_record_id",
    "value_from_vault_body",
    "POINTER_PREFIX",
    "SENSITIVITY_ROUTED_FLAG",
    "SensitivityRoutingError",
    "class_routing_action",
    "field_class_name",
    "pointer_pattern",
    "refuse_unrouted_value_classes",
    "screen_note_for_intake",
    "ErasureRouteRefused",
    "LEDGER_DIRNAME",
    "OffCorpusConfigError",
    "append_erasure_class_ledger",
    "append_erasure_class_verdict",
    "off_corpus_adapter_for",
    "off_corpus_configured",
    "off_corpus_page_stems",
    "off_corpus_root_for",
    "off_corpus_store_for",
    "route_erasure_class_write",
    "screen_raw_for_read",
    "GIT_MISSING_MESSAGE",
    "HistoryUnavailable",
    "InitResult",
    "owns_path",
    "place_file",
    "WikiView",
    "wiki_view",
    "CapabilityError",
    "DEFERRED_REPORT_SECONDS",
    "FilesystemStore",
    "HistoryError",
    "hooks_and_signing_enabled",
    "HistoryMismatchError",
    "LEASE_HELD",
    "LEASE_NOT_TAKEN",
    "LEASE_TAKEN",
    "LockHeld",
    "PullResult",
    "PushFailureReason",
    "PushResult",
    "ReadOnlySurfaceError",
    "Repository",
    "RunLock",
    "Store",
    "StoreCapabilities",
    "StoreConflictError",
    "StoreKey",
    "StoreKeyError",
    "StoreLease",
    "StoreLeaseHeldError",
    "UnknownSurfaceError",
    "ObjectMeta",
    "Record",
    "WorkingTreeNotCleanError",
    "has_raw_hold",
    "has_repository",
    "note_no_restore_point",
    "register_known_commands",
    "release_all_leases",
    "repository",
    "repository_root",
    "run_lock",
    "set_raw_hold",
    "DirView",
    "Stamp",
    "append_file",
    "dir_view",
    "scan_checks",
    "facade_for",
    "MISSING",
    "compile_wiki",
    "location_of",
    "root_arg",
    "question_may_act_on",
    "checked_files",
    "remember_checked",
    "own_files",
    "pin_checked",
    "refuse_if_moved",
    "refuse_if_any_moved",
    "roots_more_private_than",
    "as_store",
    "as_ref",
    "Resolved",
    "IntakeRoot",
    "extra_intake_name",
    "intake_root_containing",
    "intake_root_leads_to",
    "intake_roots_in_use",
    "intake_roots_status",
    "privacy_audit_report",
    "privacy_audit_rows",
    "record_intake_roots",
    "read_file",
    "redact_file",
    "remove_file",
    "erase_file",
    "render_privacy_audit_report",
    "write_file",
    "UndoCopyError",
    "UndoError",
    "UndoFiled",
    "find_undo",
    "find_undo_for_path",
    "forget_undo",
    "page_uid",
    "purge_undo",
    "put_undo",
    "put_undo_file",
    "put_undo_for_path",
    "read_undo",
    "removed_paths",
    "restore_undo",
    "undo_filed",
    "undo_operation",
    "Bounds",
    "Segments",
    "INLINE_ARCHIVE_BYTES",
    "archive_due_audit",
    "rotate_audit_if_due",
    "time_bounded",
    "count_read",
    "countable_read",
    "defer_archive",
    "flush_on_sigterm",
    "held_lock",
    "holds_lock",
    "flush_counts",
    "holding_ledger_lock",
    "is_own_read",
]


_LOADING_NAMES = frozenset(
    {
        "PageLocator",
        "load_config",
        "entity_index_of",
        "load_entity_index",
        "load_schema_list",
    }
)

#: Names served from the backend modules (athenaeum#3234), each from its own
#: module so that asking for one never imports ``routing`` (and so ``config``).
_BACKEND_MODULES: dict[str, str] = {
    **dict.fromkeys(
        (
            "ANY",
            "Backend",
            "BackendError",
            "BackendKeyError",
            "Capabilities",
            "Change",
            "ChangeSet",
            "ConflictError",
            "InvalidCursorError",
            "Key",
            "Lease",
            "LeaseHeldError",
            "LeaseLostError",
            "Meta",
            "NotFoundError",
            "Page",
        ),
        "athenaeum.storage.backend",
    ),
    **dict.fromkeys(
        ("FilesBackend", "KNOWLEDGE_ROOT_LAYOUT", "NamespaceLayout", "SURFACE_LAYOUT"),
        "athenaeum.storage.backends.files",
    ),
    "MemoryBackend": "athenaeum.storage.backends.memory",
    "BackendConformanceTests": "athenaeum.storage.conformance",
}


#: Names served from the facade modules (athenaeum#3237). ``open_facade`` is
#: ``athenaeum.storage.facade.open_store``: ``open_store`` here is the
#: store builder in ``routing``.
_FACADE_NAMES: dict[str, tuple[str, str]] = {
    # athenaeum#4171: the access ledgers' read counts, segments and bounds.
    "Bounds": ("athenaeum.storage.ledger_bounds", "Bounds"),
    "Segments": ("athenaeum.storage.ledger_bounds", "Segments"),
    "count_read": ("athenaeum.storage.ledger_bounds", "count"),
    "INLINE_ARCHIVE_BYTES": ("athenaeum.storage.ledger_bounds", "INLINE_ARCHIVE_BYTES"),
    "archive_due_audit": ("athenaeum.storage.ledger_bounds", "archive_due_audit"),
    "rotate_audit_if_due": ("athenaeum.storage.ledger_bounds", "rotate_audit_if_due"),
    "time_bounded": ("athenaeum.storage.ledger_bounds", "time_bounded"),
    "countable_read": ("athenaeum.storage.ledger_bounds", "countable"),
    "defer_archive": ("athenaeum.storage.ledger_bounds", "defer_archive"),
    "flush_on_sigterm": ("athenaeum.storage.ledger_bounds", "flush_on_sigterm"),
    "held_lock": ("athenaeum.storage.ledger_bounds", "held"),
    "holds_lock": ("athenaeum.storage.ledger_bounds", "holds"),
    "flush_counts": ("athenaeum.storage.ledger_bounds", "flush"),
    "holding_ledger_lock": ("athenaeum.storage.ledger_bounds", "busy"),
    "is_own_read": ("athenaeum.storage.ledger_bounds", "is_own_read"),
    "AccessDenied": ("athenaeum.request_context", "AccessDenied"),
    "Authorizer": ("athenaeum.storage.authz", "Authorizer"),
    "DefaultAuthorizer": ("athenaeum.storage.authz", "DefaultAuthorizer"),
    # athenaeum#3292: what the access module's authorizer needs from the seam.
    "AuthzDecision": ("athenaeum.storage.authz", "AuthzDecision"),
    "using_authorizer": ("athenaeum.storage.authz", "using_authorizer"),
    "using_stamper": ("athenaeum.storage.authz", "using_stamper"),
    "current_stamper_factory": ("athenaeum.storage.authz", "current_stamper_factory"),
    "SourceStamper": ("athenaeum.storage.authz", "SourceStamper"),
    "note_unlogged_refusal": ("athenaeum.storage.authz", "note_unlogged_refusal"),
    "noting_unlogged_refusals": ("athenaeum.storage.authz", "noting_unlogged_refusals"),
    "Caller": ("athenaeum.request_context", "Caller"),
    "acting_as": ("athenaeum.request_context", "acting_as"),
    "NoCallerError": ("athenaeum.storage.facade", "NoCallerError"),
    "StorageFacade": ("athenaeum.storage.facade", "StorageFacade"),
    "VaultReadAsked": ("athenaeum.storage.facade", "VaultReadAsked"),
    "content_reader_for": ("athenaeum.storage.facade", "content_reader_for"),
    "close_facade": ("athenaeum.storage.facade", "close_facade"),
    "open_facade": ("athenaeum.storage.facade", "open_store"),
    "owns_path": ("athenaeum.storage.facade", "owns_path"),
    "ScanStore": ("athenaeum.storage.scan", "ScanStore"),
    "place_file": ("athenaeum.storage.facade", "place_file"),
    # athenaeum#4360: opening a copy of a store that nothing may write to.
    "WRITE_OPERATIONS": ("athenaeum.storage.authz", "WRITE_OPERATIONS"),
    "is_within_path": ("athenaeum.storage.paths", "is_within_path"),
    "GIT_MISSING_MESSAGE": ("athenaeum.storage.backends.git", "GIT_MISSING_MESSAGE"),
    "HistoryUnavailable": ("athenaeum.storage.backends.git", "HistoryUnavailable"),
    "InitResult": ("athenaeum.storage.backends.git", "InitResult"),
    "quarantined_journals": ("athenaeum.storage.txn", "quarantined_journals"),
    "AdoptionReport": ("athenaeum.storage.screen", "AdoptionReport"),
    "AUTO_MEMORY_SKIP_NAMES": ("athenaeum.storage.screen", "AUTO_MEMORY_SKIP_NAMES"),
    "out_of_scope_sources": ("athenaeum.storage.screen", "out_of_scope_sources"),
    "Classifier": ("athenaeum.storage.screen", "Classifier"),
    "ScreeningError": ("athenaeum.storage.screen", "ScreeningError"),
    "Span": ("athenaeum.storage.screen", "Span"),
    # athenaeum#3775: the legacy routed-value writer's collision probe.
    "free_or_matching_record_id": ("athenaeum.storage.vault_records", "free_or_matching_record_id"),
    "value_from_vault_body": ("athenaeum.storage.vault_records", "value_from_vault_body"),
    # athenaeum#3526: the placement table's types.
    **dict.fromkeys(
        ("PlacementConflictError", "PlacementEntry"),
        ("athenaeum.storage.placement", ""),
    ),
    # athenaeum#3523: value routing for intake and the compile read, by the caller's
    # configuration. Named by a variable: the classifier module imports it from here.
    **dict.fromkeys(
        (
            "refuse_unrouted_value_classes",
            "screen_note_for_intake",
            "screen_raw_for_read",
            "write_raw_intake_screened",
        ),
        ("athenaeum.storage.value_routing", ""),
    ),
    # athenaeum#3526: where an erasure-class write goes, or the refusal.
    **dict.fromkeys(
        (
            "ErasureRouteRefused",
            "LEDGER_DIRNAME",
            "OffCorpusConfigError",
            "append_erasure_class_ledger",
            "append_erasure_class_verdict",
            "off_corpus_adapter_for",
            "off_corpus_configured",
            "off_corpus_page_stems",
            "off_corpus_root_for",
            "off_corpus_store_for",
            "route_erasure_class_write",
        ),
        ("athenaeum.storage.off_corpus_route", ""),
    ),
    **dict.fromkeys(
        (
            "POINTER_PREFIX",
            "SENSITIVITY_ROUTED_FLAG",
            "SensitivityRoutingError",
            "class_routing_action",
            "field_class_name",
            "pointer_pattern",
        ),
        ("athenaeum.storage.markers", ""),
    ),
    # athenaeum#3526: the generic placement entry points and the places they issue.
    **dict.fromkeys(
        (
            "Destination",
            "DiscardedPlacement",
            "append_ledger",
            "field_destination",
            "is_issued",
            "location_destination",
            "location_root",
            "move_record",
            "put_record",
            "record_destination",
            "records_root_for_read",
            "remove_record",
            "remove_record_entry",
            "value_class_destination",
            "vault_of_page",
        ),
        ("athenaeum.storage.place", ""),
    ),
    "deferred_journals": ("athenaeum.storage.txn", "deferred_journals"),
    "WikiView": ("athenaeum.storage.wiki_dir", "WikiView"),
    "wiki_view": ("athenaeum.storage.wiki_dir", "wiki_view"),
    "CapabilityError": ("athenaeum.storage.facade", "CapabilityError"),
    "run_lock": ("athenaeum.storage.facade", "run_lock"),
    # athenaeum#3517: the directory view, the file sugar and the facade lookup.
    **dict.fromkeys(
        (
            "DirView",
            "Stamp",
            "append_file",
            "dir_view",
            "erase_file",
            "read_file",
            "redact_file",
            "remove_file",
            "scan_checks",
            "write_file",
        ),
        ("athenaeum.storage.wiki_dir", ""),
    ),
    # athenaeum#3522: the view privacy audit's report.
    **dict.fromkeys(
        ("privacy_audit_report", "privacy_audit_rows", "render_privacy_audit_report"),
        ("athenaeum.storage.wiki_dir", ""),
    ),
    # athenaeum#3617: the shared rolling undo area.
    **dict.fromkeys(
        (
            "UndoCopyError",
            "UndoError",
            "UndoFiled",
            "find_undo",
            "find_undo_for_path",
            "forget_undo",
            "page_uid",
            "purge_undo",
            "put_undo",
            "put_undo_file",
            "put_undo_for_path",
            "read_undo",
            "removed_paths",
            "restore_undo",
            "undo_filed",
            "undo_operation",
        ),
        ("athenaeum.storage.undo", ""),
    ),
    "facade_for": ("athenaeum.storage.facade", "facade_for"),
    "MISSING": ("athenaeum.storage.facade", "MISSING"),
    "compile_wiki": ("athenaeum.storage.facade", "compile_wiki"),
    "location_of": ("athenaeum.storage.facade", "location_of"),
    "root_arg": ("athenaeum.storage.facade", "root_arg"),
    "question_may_act_on": ("athenaeum.storage.facade", "question_may_act_on"),
    "checked_files": ("athenaeum.storage.facade", "checked_files"),
    "remember_checked": ("athenaeum.storage.facade", "remember_checked"),
    "own_files": ("athenaeum.storage.facade", "own_files"),
    "pin_checked": ("athenaeum.storage.facade", "pin_checked"),
    "refuse_if_moved": ("athenaeum.storage.facade", "refuse_if_moved"),
    "refuse_if_any_moved": ("athenaeum.storage.facade", "refuse_if_any_moved"),
    "roots_more_private_than": ("athenaeum.storage.facade", "roots_more_private_than"),
    "as_ref": ("athenaeum.storage.facade", "as_ref"),
    "as_store": ("athenaeum.storage.facade", "as_store"),
    "Resolved": ("athenaeum.storage.facade", "Resolved"),
    "StoreLease": ("athenaeum.storage.filestore", "Lease"),
    "StoreLeaseHeldError": ("athenaeum.storage.filestore", "LeaseHeldError"),
}

_GIT = "athenaeum.storage.backends.git"
#: Named by a variable, like every facade name above: the package itself has no import
#: edge to the facade, which imports modules that import this package.
_FACADE = "athenaeum.storage.facade"

#: Names for the storage wave (athenaeum#3519): the repository handle and its results
#: and errors, the run lock and the sync lease, and the file store's names
#: (:mod:`athenaeum.storage.filestore`) that module signatures still spell. Each is
#: the object its home module defines, so an ``isinstance`` check or a
#: ``lock: RunLock`` annotation keeps working.
_WAVE_NAMES: dict[str, str] = {
    "ARTIFACT_REGISTRY": "athenaeum.storage.registry",
    "is_vault_record_name": "athenaeum.storage.registry",
    "HistoryError": "athenaeum.storage.backends.gitexec",
    # Read-only: whether git hooks and commit signing run for a store, resolved in
    # gitexec's order (env, config override, registered repo, default off). The init
    # notice reads it through the seam (Kromatic-Innovation/athenaeum#3532).
    "hooks_and_signing_enabled": "athenaeum.storage.backends.gitexec",
    **dict.fromkeys(
        (
            "HistoryMismatchError",
            "PullResult",
            "PushFailureReason",
            "PushResult",
            "Repository",
            "WorkingTreeNotCleanError",
            "has_raw_hold",
            "has_repository",
            "repository",
            "repository_root",
            "set_raw_hold",
        ),
        _GIT,
    ),
    **dict.fromkeys(("LockHeld", "RunLock"), "athenaeum.storage.runlock"),
    **dict.fromkeys(
        ("LEASE_HELD", "LEASE_NOT_TAKEN", "LEASE_TAKEN", "release_all_leases"),
        "athenaeum.storage.sync_lease",
    ),
    **dict.fromkeys(
        (
            "FilesystemStore",
            "ReadOnlySurfaceError",
            "Store",
            "StoreConflictError",
            "StoreKey",
            "StoreCapabilities",
            "StoreKeyError",
            "UnknownSurfaceError",
            "ObjectMeta",
            "Record",
            "note_no_restore_point",
            "register_known_commands",
        ),
        "athenaeum.storage.filestore",
    ),
    "DEFERRED_REPORT_SECONDS": "athenaeum.storage.txn",
    # The file store's own lease types. ``Lease`` and ``LeaseHeldError`` are taken by
    # the backend protocol's classes above, so the file store's are served under
    # these names (the package root re-exports them as ``Lease`` / ``LeaseHeldError``).
    # Declared external intake roots (athenaeum#3506).
    **dict.fromkeys(
        (
            "IntakeRoot",
            "extra_intake_name",
            "intake_root_containing",
            "intake_root_leads_to",
            "intake_roots_in_use",
            "intake_roots_status",
            "record_intake_roots",
        ),
        "athenaeum.storage.intake_roots",
    ),
}

#: The repository handle gets its authorization step and its lease from the facade
#: module, so that module is imported before a handle (or its class) is handed out.
_NEEDS_FACADE = frozenset({"Repository", "repository"})


def __getattr__(name: str) -> Any:
    if name.startswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if name == "local":
        return importlib.import_module("athenaeum.storage.local")
    if name == "paths":
        return importlib.import_module("athenaeum.storage.paths")
    if name == "page_changes":
        return importlib.import_module("athenaeum.storage.page_changes")
    if name == "raw_hold":
        return importlib.import_module("athenaeum.storage.raw_hold")
    if name in _FACADE_NAMES:
        module, attr = _FACADE_NAMES[name]
        return getattr(importlib.import_module(module), attr or name)
    if name in _BACKEND_MODULES:
        return getattr(importlib.import_module(_BACKEND_MODULES[name]), name)
    if name in _WAVE_NAMES:
        if name in _NEEDS_FACADE:
            importlib.import_module(_FACADE)
        return getattr(importlib.import_module(_WAVE_NAMES[name]), name)
    if name in _LOADING_NAMES:
        loading = importlib.import_module("athenaeum.storage.loading")
        return getattr(loading, name)
    routing = importlib.import_module("athenaeum.storage.routing")
    try:
        return getattr(routing, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
