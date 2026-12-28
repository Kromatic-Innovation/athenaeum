# SPDX-License-Identifier: Apache-2.0
"""``athenaeum.config`` offers a settings module's name only when it is pinned here.

The resolvers moved into ``config_core`` and the per-area ``*_settings.py``
modules (athenaeum#3335), and importers read them from there (athenaeum#3344).
This file keeps ``config`` from becoming the address for everything again:

* a name a settings module defines and ``config`` offers, but that is not
  pinned here, fails, so a new re-export is a deliberate, reviewed pin edit;
* a pinned name missing from ``config`` (or no longer the SAME object the
  settings module defines) fails, so the pin stays accurate;
* a module that imports a settings module's name through ``config`` fails,
  pinned or not: the pin is for ``config`` and for scripts outside the package;
* a settings module that is not in the pin fails.

Modules are discovered by glob (``config_core.py`` and ``*_settings.py``), not
a hand-kept list; only the NAMES each one offers are pinned.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from athenaeum import config

_PKG = Path(config.__file__).resolve().parent
_REPO = Path(__file__).resolve().parent.parent

# Two reasons to be here, and no others:
#
# * HOOK: ``examples/claude-code/session-start-recall.sh`` reads the name from
#   ``athenaeum.config``. Operators run a COPY of that script, which does not
#   change when the package does; without the name the copy drops to its shell
#   fallback with no error. Keep these until such a copy may be refused.
# * USED: ``config.py`` calls it in a resolver that lives there.
PINNED: dict[str, tuple[str, ...]] = {
    "attribution_settings": (),
    "audit_settings": (),
    "config_core": (
        "StorageConfigError",  # USED
        "env_number",  # USED
        "_load_config_from_disk",  # USED
        "_resolve_positive_int_knob",  # USED
        # ``config_core`` names its logger ``athenaeum.config``, so the two
        # modules' ``logger`` is one object though ``config`` defines its own.
        "logger",
        "parse_config",  # HOOK
    ),
    "corrections_settings": (),
    "decision_settings": (),
    "intake_settings": (),
    "merge_settings": (),
    "owner_settings": (),
    "page_settings": (),
    "recall_settings": (
        "resolve_recall_cap_ceiling",  # HOOK
        "resolve_search_backend",  # HOOK
    ),
    "receipt_settings": ("resolve_writer_registry_path",),  # USED
    "run_settings": (),
    "serve_settings": (),
    "spend_settings": (),
    "storage_settings": (),
    "triage_settings": (),
    "trust_policy_settings": (),
}


def _discovered_modules() -> list[str]:
    return sorted(["config_core", *(p.stem for p in _PKG.glob("*_settings.py"))])


def _defined_names(module_name: str) -> set[str]:
    """Names a module defines at top level (functions, classes, assignments)."""
    tree = ast.parse((_PKG / f"{module_name}.py").read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def test_pin_covers_exactly_the_discovered_modules() -> None:
    assert sorted(PINNED) == _discovered_modules()


@pytest.mark.parametrize("module_name", sorted(PINNED))
def test_every_pinned_name_is_offered_by_config(module_name: str) -> None:
    module = importlib.import_module(f"athenaeum.{module_name}")
    for name in PINNED[module_name]:
        assert hasattr(module, name), f"{module_name} no longer defines {name}"
        assert hasattr(config, name), f"athenaeum.config no longer offers {name}"
        assert getattr(config, name) is getattr(module, name), (
            f"athenaeum.config.{name} is not the object {module_name} defines"
        )


@pytest.mark.parametrize("module_name", sorted(PINNED))
def test_config_offers_no_unpinned_name_from_the_module(module_name: str) -> None:
    module = importlib.import_module(f"athenaeum.{module_name}")
    offered = {
        name
        for name in _defined_names(module_name)
        if hasattr(config, name) and getattr(config, name) is getattr(module, name)
    }
    unpinned = sorted(offered - set(PINNED[module_name]))
    assert not unpinned, f"config offers names from {module_name} that are not pinned: {unpinned}"


def test_pins_have_no_duplicates() -> None:
    every = [name for names in PINNED.values() for name in names]
    assert len(every) == len(set(every)), "a name is pinned under two modules"


def _names_read_through_config(tree: ast.Module) -> set[str]:
    """Names taken from ``config``: ``from athenaeum.config import x``, or ``y.x``
    where ``y`` is ``config`` imported as a module."""
    names: set[str] = set()
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "athenaeum.config":
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module == "athenaeum":
            aliases.update(a.asname or a.name for a in node.names if a.name == "config")
        elif isinstance(node, ast.Import):
            aliases.update(a.asname or a.name for a in node.names if a.name == "athenaeum.config")
    if aliases:
        names.update(
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and ast.unparse(node.value) in aliases
        )
    return names


def test_no_module_reads_a_settings_name_through_config() -> None:
    moved = set().union(*(_defined_names(m) for m in PINNED)) - {"logger"}
    offenders = {}
    for root in ("src", "tests", "scripts"):
        for path in sorted((_REPO / root).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "config" not in text or path == Path(__file__).resolve():
                continue
            hit = sorted(_names_read_through_config(ast.parse(text)) & moved)
            if hit:
                offenders[str(path.relative_to(_REPO))] = hit
    assert not offenders, f"import these from the module that defines them: {offenders}"


def test_the_scan_sees_each_way_of_reading_through_config() -> None:
    for source in (
        "from athenaeum.config import resolve_model",
        "from athenaeum import config\nconfig.resolve_model",
        "import athenaeum.config as c\nc.resolve_model",
        "import athenaeum.config\nathenaeum.config.resolve_model",
    ):
        assert _names_read_through_config(ast.parse(source)) == {"resolve_model"}


def test_the_example_hook_still_finds_its_names_on_config() -> None:
    hook = (_REPO / "examples" / "claude-code" / "session-start-recall.sh").read_text(
        encoding="utf-8"
    )
    for name in ("parse_config", "resolve_recall_cap_ceiling", "resolve_search_backend"):
        assert name in hook
        assert hasattr(config, name)
