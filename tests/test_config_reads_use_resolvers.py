# SPDX-License-Identifier: Apache-2.0
"""Every configuration key is read through a ``resolve_*`` function in ``athenaeum.config``.

``docs/reference/configuration.md`` is generated from the resolvers in
``athenaeum/config.py``, so a key read anywhere else is a setting the page does
not list (and ``docs/guides/stability.md`` classes an undocumented key as
internal). This test scans ``src/athenaeum`` for those reads and fails on any
that is not in :data:`ALLOWED`, which names each exception and why it stands.

Detector heuristic (kept deliberately narrow so it does not drown in false
positives; it is a syntactic approximation, not data-flow analysis):

* A *config-valued name* is a function parameter or local named ``config``,
  ``cfg``, ``conf`` or ending in ``_config`` / ``_cfg``, plus any local assigned
  from a read of one (``section = config.get("librarian")``), tracked per
  function with the dotted path read so far.
* A *read* is ``name.get("literal", ...)`` or ``name["literal"]`` on a
  config-valued name or a path derived from one, including through ``or {}`` and
  conditional expressions.
* Only *leaf* reads count: a read whose path is a prefix of another read in the
  same function (``config.get("librarian")`` followed by
  ``section.get("max_files")``) is a section hand-off, not a setting.
* Keys that are not lower-case identifiers (``SEARCH_BACKEND``, an environment
  cache) are ignored, so a dict named ``config`` holding ``config.env`` lines is
  not mistaken for ``athenaeum.yaml``.
* ``config.py`` itself is skipped: it is where resolvers live.

Known blind spots: a mapping loaded straight from ``yaml.safe_load`` under a name
that does not look like a config, and a read through a helper such as
``_get(config, "key")``. Those are not detected; add the name pattern or the
helper to the detector when one turns up.

The allow-list entries are ``(path under src/athenaeum, function, dotted key)``.
An entry that no longer matches a read fails the test, so the list cannot rot.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "athenaeum"

_CONFIG_NAME = re.compile(r"^(config|cfg|conf|.+_config|.+_cfg)$")
_YAML_KEY = re.compile(r"^[a-z][a-z0-9_]*$")


def _literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _read(node: ast.AST) -> tuple[ast.AST, str] | None:
    """``(receiver, key)`` when *node* is ``recv.get("key", ...)`` or ``recv["key"]``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
        and _literal(node.args[0]) is not None
    ):
        return node.func.value, str(_literal(node.args[0]))
    if isinstance(node, ast.Subscript) and _literal(node.slice) is not None:
        return node.value, str(_literal(node.slice))
    return None


def _path(node: ast.AST, known: dict[str, str]) -> str | None:
    """Dotted path of *node* below a config-valued name, or ``None`` if it is not one."""
    if isinstance(node, ast.Name):
        if node.id in known:
            return known[node.id]
        return "" if _CONFIG_NAME.match(node.id) else None
    read = _read(node)
    if read is not None:
        base = _path(read[0], known)
        if base is not None:
            return f"{base}.{read[1]}".strip(".")
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return _path(node.values[0], known)
    if isinstance(node, ast.IfExp):
        found = _path(node.body, known)
        return found if found is not None else _path(node.orelse, known)
    return None


def find_config_reads(source: str) -> set[tuple[str, str]]:
    """``(function, dotted key)`` for each leaf configuration read in *source*."""
    found: set[tuple[str, str]] = set()
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        known: dict[str, str] = {}
        for _ in range(3):  # a chain of assignments settles within a few passes
            for node in ast.walk(fn):
                if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    path = _path(node.value, known)
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if path is not None:
                        for target in targets:
                            if isinstance(target, ast.Name):
                                known[target.id] = path
        paths: set[str] = set()
        for node in ast.walk(fn):
            read = _read(node)
            if read is None:
                continue
            base = _path(read[0], known)
            if base is not None and _YAML_KEY.match(read[1]):
                paths.add(f"{base}.{read[1]}".strip("."))
        for path in paths:
            if not any(other != path and other.startswith(path + ".") for other in paths):
                found.add((fn.name, path))
    return found


def scan_src() -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for file in sorted(SRC.rglob("*.py")):
        # ``config.py`` and the modules whose names it offers (``config_core``
        # and every ``*_settings.py``, athenaeum#3335) are where resolvers live.
        if file.parent == SRC and (
            file.name in ("config.py", "config_core.py") or file.name.endswith("_settings.py")
        ):
            continue
        rel = file.relative_to(SRC).as_posix()
        for fn, key in find_config_reads(file.read_text(encoding="utf-8")):
            found.add((rel, fn, key))
    return found


_REMOVED = "removed key, read only to refuse it"
_SECTION = "reads a whole section only to hand it to its own parser; not a setting"
_OWN_BLOCK = (
    "reads its own settings block through a module-local parser; the block is "
    "not in the generated reference"
)
_BYPASS = (
    "the key has a resolver in config.py and is documented; this site reads the raw "
    "value instead of calling it"
)
_GAP = (
    "a resolver defined outside config.py, so the generated reference omits "
    "the key; known gap, to be moved into config.py"
)
_DOCUMENTED = (
    "a resolver that lives beside the policy type it builds (athenaeum#3343); "
    "scripts/gen_config_reference.py scans its module, so the key is documented"
)
_UNRESOLVED = (
    "the key has no resolver anywhere and is not in the generated reference; "
    "known gap, needs a resolver in config.py"
)

#: ``(path under src/athenaeum, function, dotted key)`` -> why the read stands.
ALLOWED: dict[tuple[str, str, str], str] = {
    ("access/deployment.py", "_policy", "access"): _SECTION,
    ("access/directories/__init__.py", "_directory_block", "access.directory"): _OWN_BLOCK,
    ("access/policy.py", "load_policy", "access"): _SECTION,
    (
        "access/providers/__init__.py",
        "select_provider_name",
        "access.identity.provider",
    ): _OWN_BLOCK,
    ("claude_code_lifecycle.py", "_config_lines", "search_backend"): _BYPASS,
    ("claude_code_lifecycle.py", "_config_lines", "vector.provider"): _UNRESOLVED,
    ("clusters.py", "resolve_cluster_output_path", "librarian.cluster_output"): _GAP,
    ("clusters.py", "resolve_rotation_retention", "librarian.rotation_retention"): _GAP,
    (
        "corrections.py",
        "_removed_sensitive_fields_entries",
        "librarian.corrections.sensitive_fields",
    ): _REMOVED,
    ("corrections.py", "run_trust_dryrun", "librarian"): _SECTION,
    ("decision_notify.py", "refuse_corpus_notify_block", "decisions"): _SECTION,
    ("decision_provider.py", "resolve_decision_provider", "llm.decision_providers"): _OWN_BLOCK,
    ("decision_provider.py", "resolve_decision_provider", "provider"): _OWN_BLOCK,
    ("decision_provider.py", "resolve_decision_provider", "redact_outbound"): _OWN_BLOCK,
    ("dimensions.py", "resolve_dimensions", "dimensions"): _DOCUMENTED,
    ("doctor.py", "_witness_ledger_on", "librarian.witness_ledger_enabled"): _BYPASS,
    ("drain.py", "resolve_drain_runtime", "librarian.max_runtime"): _GAP,
    ("generic_headings.py", "_config_str_list", "librarian"): _SECTION,
    (
        "intake.py",
        "_raise_if_knowledge_root_is_actually_raw_root",
        "recall.extra_intake_roots",
    ): _BYPASS,
    ("librarian.py", "_librarian_batch_section", "librarian.batch"): _GAP,
    ("librarian.py", "librarian_entity_runtime_share", "librarian.entity_runtime_share"): _GAP,
    (
        "librarian.py",
        "librarian_wiki_dedup_runtime_share",
        "librarian.wiki_dedup_runtime_share",
    ): _GAP,
    ("librarian.py", "librarian_max_runtime", "librarian.max_runtime"): _GAP,
    ("librarian.py", "librarian_quarantine_threshold", "librarian.quarantine_threshold"): _GAP,
    (
        "librarian.py",
        "librarian_stuck_file_backoff_base_seconds",
        "librarian.stuck_file_backoff_base_seconds",
    ): _GAP,
    ("librarian.py", "librarian_stuck_file_threshold", "librarian.stuck_file_threshold"): _GAP,
    (
        "librarian.py",
        "librarian_zero_yield_alert_threshold",
        "librarian.zero_yield_alert_threshold",
    ): _GAP,
    ("librarian.py", "session_end_runtime_margin", "librarian.session_end_runtime_margin"): _GAP,
    ("pii_attribution.py", "_get_attribution_model", "models.attribution"): _OWN_BLOCK,
    ("pii_restore.py", "safe_email_exact", "pii.restore.safe_email_exact"): _OWN_BLOCK,
    ("provider.py", "resolve_max_tokens", "max_tokens"): _GAP,
    ("provider.py", "resolve_provider", "llm.providers"): _GAP,
    ("provider.py", "resolve_thinking", "thinking"): _GAP,
    ("reasoning_tiers.py", "_warn_if_tier_model_knob_inert", "models"): _SECTION,
    ("recovery_yield.py", "resolve_threshold", "librarian.recovery_yield_threshold"): _GAP,
    ("resolutions.py", "resolve_auto_apply", "resolve.auto_apply"): _GAP,
    ("resolutions.py", "resolve_auto_apply_threshold", "resolve.auto_apply_threshold"): _GAP,
    (
        "resolutions.py",
        "resolve_auto_apply_threshold_for",
        "resolve.auto_apply_threshold_per_action",
    ): _GAP,
    ("resolutions.py", "resolve_full_body_token_cap", "resolve.full_body_token_cap"): _GAP,
    ("resolutions.py", "resolve_max_per_run", "contradiction.resolve_max_per_run"): _GAP,
    ("scoped_claims.py", "from_config", "scope.locale"): _OWN_BLOCK,
    ("scoped_claims.py", "from_config", "scope.org"): _OWN_BLOCK,
    ("sensitivity_routing.py", "classify", "enabled"): _OWN_BLOCK,
    ("sensitivity_routing.py", "routed_classes_in", "enabled"): _OWN_BLOCK,
    ("spend.py", "_knob_configs", "spend"): _SECTION,
    ("storage/markers.py", "class_routing_action", "classes"): _OWN_BLOCK,
    ("storage/intake_roots.py", "_extras", "recall.extra_intake_roots"): _OWN_BLOCK,
    ("storage/intake_roots.py", "_intake_positions", "recall.extra_intake_roots"): _OWN_BLOCK,
    ("storage/routing.py", "_raw_storage_table", "storage"): _SECTION,
    ("storage/routing.py", "main_store_backend", "storage.backend"): _OWN_BLOCK,
    ("storage/value_routing.py", "_route_values", "enabled"): _OWN_BLOCK,
    ("storage/value_routing.py", "refuse_unrouted_value_classes", "enabled"): _OWN_BLOCK,
    ("tiers.py", "_config_str_list", "librarian"): _SECTION,
    ("tiers.py", "resolve_exclude_code_artifacts", "librarian.exclude_code_artifacts"): _GAP,
    (
        "tiers.py",
        "resolve_mention_density_min_occurrences",
        "librarian.mention_density_min_occurrences",
    ): _GAP,
    (
        "tiers.py",
        "resolve_mention_density_specificity_chars",
        "librarian.mention_density_specificity_chars",
    ): _GAP,
    ("tiers.py", "resolve_oversize_page_action", "librarian.oversize_page_action"): _GAP,
    ("wiki_dedupe.py", "_queue_cross_store_question", "access"): _SECTION,
}


def test_no_configuration_read_bypasses_a_resolver() -> None:
    unexpected = sorted(scan_src() - set(ALLOWED))
    assert not unexpected, (
        "configuration keys read outside athenaeum.config; add a resolve_* function there "
        "(so docs/reference/configuration.md lists the key) or, with a reason, ALLOWED:\n"
        + "\n".join(f"  {path}::{fn}  {key}" for path, fn, key in unexpected)
    )


def test_allow_list_has_no_stale_entries() -> None:
    stale = sorted(set(ALLOWED) - scan_src())
    assert not stale, f"ALLOWED entries that no longer match a read; delete them: {stale}"


def test_every_allow_list_entry_carries_a_reason() -> None:
    assert all(reason.strip() for reason in ALLOWED.values())


def test_detector_finds_literal_key_reads_on_a_loaded_config() -> None:
    source = (
        "def a(config):\n"
        "    section = config.get('librarian') or {}\n"
        "    return section.get('max_files'), section['max_api_calls']\n"
        "def b(cfg):\n"
        "    return cfg.get('search_backend')\n"
    )
    assert find_config_reads(source) == {
        ("a", "librarian.max_files"),
        ("a", "librarian.max_api_calls"),
        ("b", "search_backend"),
    }


def test_detector_ignores_env_caches_other_mappings_and_computed_keys() -> None:
    source = (
        "def b(config):\n"
        "    return config.get('SEARCH_BACKEND')\n"
        "def c(row):\n"
        "    return row.get('max_files')\n"
        "def d(config):\n"
        "    return config.get(name)\n"
    )
    assert find_config_reads(source) == set()


def test_the_previously_bypassing_keys_now_go_through_resolvers() -> None:
    reads = {key for _, _, key in scan_src()}
    for key in (
        "llm.provider",
        "librarian.max_api_calls",
        "librarian.max_files",
        "librarian.batch_mode",
        "librarian.cluster_threshold",
        "librarian.type_gate_allowed_types",
        "librarian.type_gate_excluded_keys",
        "librarian.create_name_escalate_max_chars",
        "auto_recall",
    ):
        assert key not in reads, key


def test_notify_settings_are_read_through_the_resolver(tmp_path: Path, monkeypatch) -> None:
    # load_settings names its mapping ``raw``, which the scan above does not treat
    # as configuration, so this read is checked by calling it instead.
    from athenaeum import decision_notify

    seen: list[object] = []
    real = decision_notify.resolve_decisions_notify

    def spy(config):
        seen.append(config)
        return real(config)

    monkeypatch.setattr(decision_notify, "resolve_decisions_notify", spy)
    path = tmp_path / "notify.yaml"
    path.write_text("decisions:\n  attention: push\n  notify:\n    trigger: daily\n")
    settings = decision_notify.load_settings(path)
    assert seen == [{"decisions": {"attention": "push", "notify": {"trigger": "daily"}}}]
    assert settings.trigger == "daily"
