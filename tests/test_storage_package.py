# SPDX-License-Identifier: Apache-2.0
"""``athenaeum.storage`` is a package whose names resolve lazily (athenaeum#3232).

``storage.py`` moved unchanged to ``storage/routing.py``. Every name the old
module exported must still import from ``athenaeum.storage``, and importing the
package alone must not import ``athenaeum.config`` or a settings module
(each imports ``config_core``, so that is the name checked).
"""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

#: The public names the single-module ``athenaeum.storage`` defined or re-exported,
#: plus the private registries other tests and modules read through it.
FORMER_NAMES: tuple[str, ...] = (
    "BUILTIN_BACKING_STORES",
    "CorpusPolicy",
    "DEFAULT_ADAPTER_NAME",
    "EXCLUDED",
    "IndexedRoot",
    "IndexedSurface",
    "IndexedSurfaceError",
    "PREVIOUS_READ_MAPPING",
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
    "_BUILTIN_ADAPTERS",
    "_REGISTERED_ADAPTERS",
)


#: Former names whose definition has since moved out of ``routing``.
MOVED_SINCE: dict[str, str] = {"write_raw_intake_screened": "value_routing"}


@pytest.mark.parametrize("name", FORMER_NAMES)
def test_every_former_name_still_imports_from_the_package(name: str) -> None:
    package = importlib.import_module("athenaeum.storage")
    home = importlib.import_module(f"athenaeum.storage.{MOVED_SINCE.get(name, 'routing')}")
    assert getattr(package, name) is getattr(home, name)


def test_every_public_routing_name_is_served_by_the_package() -> None:
    package = importlib.import_module("athenaeum.storage")
    routing = importlib.import_module("athenaeum.storage.routing")
    missing = [n for n in vars(routing) if not n.startswith("_") and not hasattr(package, n)]
    assert missing == []


def test_dunder_probes_do_not_import_routing_and_unknown_names_raise() -> None:
    code = (
        "import sys, athenaeum.storage as s\n"
        "assert not hasattr(s, '__wrapped__')\n"
        "assert 'athenaeum.storage.routing' not in sys.modules\n"
        "try:\n"
        "    s.no_such_name\n"
        "except AttributeError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('no AttributeError')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_a_name_patched_on_the_package_does_not_reach_routing() -> None:
    """Why tests patch ``athenaeum.storage.routing.X``: ``routing`` reads its own globals.

    The package attribute is set by hand and removed in ``finally``:
    ``monkeypatch.setattr`` would write the resolved original back into the
    package on undo and leave a stale copy that shadows every later patch.
    """
    package = importlib.import_module("athenaeum.storage")
    routing = importlib.import_module("athenaeum.storage.routing")
    real = routing.route_for
    package.route_for = lambda *a, **k: None  # type: ignore[attr-defined]
    try:
        assert routing.route_for is real
    finally:
        del package.route_for
    assert package.route_for is real


def test_importing_the_package_does_not_import_config() -> None:
    code = (
        "import sys\n"
        "import athenaeum.storage\n"
        "assert 'athenaeum.config_core' not in sys.modules, 'config imported by the package'\n"
        "from athenaeum.storage import route_for\n"
        "assert 'athenaeum.config_core' in sys.modules, 'the lazy name should load routing'\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
