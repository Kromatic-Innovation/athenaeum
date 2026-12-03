# SPDX-License-Identifier: Apache-2.0
"""Every ``resolve_*`` in the configuration code must be used (athenaeum#3380).

A resolver nothing calls documents a key as live while doing nothing: the
generated configuration reference lists it and an operator sets it to no
effect. This test walks every module under ``src/`` with ``ast`` and fails
when a ``resolve_*`` defined in ``config.py`` is referenced nowhere outside
its own body. A reference is a ``Name`` / ``Attribute`` / import alias, or a
string constant equal to the name (``getattr`` and string-keyed tables).
A test-only caller does not count.
"""

from __future__ import annotations

import ast
import functools
import logging
from pathlib import Path

import pytest

from athenaeum.config import (
    _REMOVED_CONFIG_KEYS,
    find_removed_config_keys,
    parse_config,
)

_SRC = Path(__file__).resolve().parent.parent / "src"
_CONFIG_FILES = (_SRC / "athenaeum" / "config.py",)

# Resolvers kept on purpose although nothing under src/ calls them yet.
# Each entry needs a reason; add one only when work that will call it is planned.
_ALLOWED_UNCALLED = {
    "resolve_writer_registry_path": "planned writer-registry work reads it",
    "resolve_dimension_proposals_enabled": "athenaeum#3647 wires it into the librarian",
    "resolve_dimension_proposals_dry_run": "athenaeum#3647 wires it into the librarian",
}


@functools.cache
def _defined_resolvers() -> dict[str, ast.FunctionDef]:
    found: dict[str, ast.FunctionDef] = {}
    for path in _CONFIG_FILES:
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("resolve_"):
                found[node.name] = node
    return found


@functools.cache
def _uncalled_resolvers() -> frozenset[str]:
    resolvers = _defined_resolvers()
    referenced: set[str] = set()
    for path in _SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "resolve_" not in text:  # cheap prefilter: skip files that cannot match
            continue
        tree = ast.parse(text)
        own: dict[int, str] = {}
        if path in _CONFIG_FILES:
            for name, fn in resolvers.items():
                own.update({id(n): name for n in ast.walk(fn)})
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.alias):
                name = node.name.rsplit(".", 1)[-1]
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                name = node.value
            else:
                continue
            if name in resolvers and own.get(id(node)) != name:
                referenced.add(name)
    return frozenset(set(resolvers) - referenced)


def test_every_config_resolver_has_a_caller_in_src() -> None:
    assert _defined_resolvers(), "found no resolve_* in the configuration code; the scan is broken"
    uncalled = _uncalled_resolvers()
    unexpected = sorted(uncalled - set(_ALLOWED_UNCALLED))
    assert not unexpected, (
        "resolve_* with no caller under src/ (delete it and its key, add the key to "
        f"_REMOVED_CONFIG_KEYS, or allow-list it with a reason): {unexpected}"
    )


def test_allow_list_has_no_stale_entries() -> None:
    uncalled = _uncalled_resolvers()
    stale = sorted(n for n in _ALLOWED_UNCALLED if n not in uncalled)
    assert not stale, f"allow-listed resolvers that are gone or now called: {stale}"
    assert all(_ALLOWED_UNCALLED.values())


_REMOVED_BY_3380 = [
    "librarian.dimensions_registry_epoch",
    "librarian.dimensions_tree_epoch",
    "librarian.min_merge_mean_similarity",
    "librarian.receipt_anchor.anchor_interval_minutes",
    "librarian.verdict_epoch_batch_interval_days",
    "librarian.compatible_recheck_days",
    "librarian.compatible_recheck_writes",
    "librarian.sibling_widening_budget",
    "librarian.sibling_widening_min_similarity",
    "librarian.sibling_widening_classes",
    "librarian.policy_pack_edit_proposals_enabled",
]


def _nested(dotted: str) -> dict:
    node: object = 1
    for part in reversed(dotted.split(".")):
        node = {part: node}
    return node  # type: ignore[return-value]


@pytest.mark.parametrize("key", _REMOVED_BY_3380)
def test_old_config_with_removed_key_loads_and_prints_the_notice(
    key: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import yaml

    assert key in _REMOVED_CONFIG_KEYS
    text = yaml.safe_dump(_nested(key))
    with caplog.at_level(logging.WARNING, logger="athenaeum.config"):
        config = parse_config(text, tmp_path)
    assert [k for k, _ in find_removed_config_keys(config)] == [key]
    assert any(
        "Ignoring removed config key" in r.getMessage() and key in r.getMessage()
        for r in caplog.records
    )
