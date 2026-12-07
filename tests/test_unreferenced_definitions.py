# SPDX-License-Identifier: Apache-2.0
"""No top-level definition under ``src/athenaeum`` may be referenced by nothing.

Issue athenaeum#3382. ``scripts/count_unreferenced_definitions.py`` does an
``ast`` reference count over ``src/``, ``scripts/``, ``examples/``, ``skills/``
and ``tools/`` (a string that contains the name counts as a possible dynamic
use) and sorts every top-level function, class and constant into

* ``unreferenced`` -- nothing references it at all, and
* ``tests_only`` -- only ``tests/`` reference it.

Both groups fail this test unless the definition is allowed:

By rule (no name list):
  * a name in the package root's ``__all__``;
  * a name documented under ``docs/extending/``;
  * any definition in a module reached only when a default-off switch is on
    (``DEFAULT_OFF_MODULES``: the features measured under athenaeum#3368,
    athenaeum#3369 and athenaeum#3370);
  * the ``storage`` package and ``recall_metrics``, which other issues own.

By name: ``tests/unreferenced_definitions_allowlist.txt``, one
``name, reason`` per line. A line with no reason fails the test. A line whose
name is no longer flagged fails too, so the list cannot rot.
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWLIST = Path(__file__).resolve().parent / "unreferenced_definitions_allowlist.txt"

#: Modules reached only when a default-off switch is on; verified by
#: athenaeum#3368 (dimension / stale-claim / auto-apply / rule proposals,
#: signal mining), athenaeum#3369 (supersession, verdict ledger) and
#: athenaeum#3370 (fold reversal in ``unfold.py``; its scope-aware recall
#: module was removed by athenaeum#3742).
DEFAULT_OFF_MODULES = frozenset(
    {
        "auto_apply_proposals",
        "dimension_proposals",
        "rule_proposals",
        "scoped_claims",
        "signal_mining",
        "supersession",
        "tier_movement_proposals",
        "unfold",
        "verdict_effects",
        "verdicts",
    }
)
#: Owned by other issues; not counted here.
EXCLUDED_PREFIXES = ("src/athenaeum/storage/", "src/athenaeum/recall_metrics.py")

WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _load_counter():
    path = REPO_ROOT / "scripts" / "count_unreferenced_definitions.py"
    spec = importlib.util.spec_from_file_location("count_unreferenced_definitions", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # @dataclass resolves its module by name
    spec.loader.exec_module(module)
    return module


counter = _load_counter()


def _root_all() -> set[str]:
    tree = ast.parse((REPO_ROOT / "src" / "athenaeum" / "__init__.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return {
                e.value
                for e in ast.walk(node.value)
                if isinstance(e, ast.Constant) and isinstance(e.value, str)
            }
    raise AssertionError("package root has no __all__")


def _documented_names() -> set[str]:
    words: set[str] = set()
    for doc in (REPO_ROOT / "docs" / "extending").glob("*.md"):
        words.update(WORD.findall(doc.read_text(encoding="utf-8")))
    return words


def _read_allowlist() -> dict[str, str]:
    entries: dict[str, str] = {}
    for n, raw in enumerate(ALLOWLIST.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, reason = line.partition(",")
        assert sep and reason.strip(), (
            f"{ALLOWLIST.name}:{n}: every line needs `name, reason`: {raw!r}"
        )
        assert name.strip().isidentifier(), f"{ALLOWLIST.name}:{n}: {name!r} is not a name"
        assert name.strip() not in entries, f"{ALLOWLIST.name}:{n}: duplicate {name.strip()!r}"
        entries[name.strip()] = reason.strip()
    return entries


def _rule_allowed_names(raw) -> set[str]:
    root_all, documented = _root_all(), _documented_names()
    return {f.name for f in raw if _by_rule(f, root_all, documented)}


def _by_rule(finding, root_all: set[str], documented: set[str]) -> bool:
    return (
        finding.module.startswith(EXCLUDED_PREFIXES)
        or finding.name in root_all
        or finding.name in documented
        or finding.stem in DEFAULT_OFF_MODULES
    )


@functools.cache
def _scan():
    """``(raw, effective)``; allowed names count as live, so their helpers do too."""
    allow = _read_allowlist()
    return counter.scan_repo(REPO_ROOT, lambda raw: _rule_allowed_names(raw) | set(allow))


def test_no_unreferenced_top_level_definitions():
    _, effective = _scan()
    listing = "\n".join(f"  {f.module}:{f.line} {f.kind} {f.name} ({f.status})" for f in effective)
    assert not effective, (
        "top-level definitions that nothing references (athenaeum#3382). Delete them with "
        "their tests, or add `name, reason` to tests/unreferenced_definitions_allowlist.txt:\n"
        + listing
    )


def test_allowlist_has_a_reason_on_every_line():
    assert _read_allowlist() is not None  # the parser asserts the shape


def test_allowlist_names_are_still_flagged():
    """An entry for a name that is referenced (or gone) is stale: remove it."""
    raw, _ = _scan()
    stale = sorted(set(_read_allowlist()) - {f.name for f in raw})
    assert not stale, f"allow-list entries no longer flagged: {stale}"


def test_allowlist_does_not_duplicate_a_rule():
    raw, _ = _scan()
    ruled = _rule_allowed_names(raw)
    redundant = sorted(set(_read_allowlist()) & ruled)
    assert not redundant, f"allowed by rule already, drop from the allow-list: {redundant}"


class TestCounterFailsOnSyntheticDefinitions:
    """The counter is not vacuous: it flags a planted orphan."""

    PATH = "src/athenaeum/synthetic.py"

    def _names(self, modules, refs=None, tests=None, status=None):
        found = counter.find_unreferenced(modules, refs or {}, tests or {})
        return {f.name for f in found if status is None or f.status == status}

    def test_unreferenced_function_class_and_constant_are_flagged(self):
        src = "ORPHAN_CONST = 3\n\ndef orphan_fn():\n    return 1\n\nclass OrphanCls:\n    pass\n"
        assert self._names({self.PATH: src}, status="unreferenced") == {
            "ORPHAN_CONST",
            "orphan_fn",
            "OrphanCls",
        }

    def test_test_only_reference_is_its_own_group(self):
        src = "def orphan_fn():\n    return 1\n"
        use = "from athenaeum.synthetic import orphan_fn\norphan_fn()\n"
        tests = {"tests/test_synthetic.py": use}
        assert self._names({self.PATH: src}, tests=tests, status="tests_only") == {"orphan_fn"}
        assert self._names({self.PATH: src}, tests=tests, status="unreferenced") == set()

    def test_reference_from_another_module_clears_it(self):
        src = "def used_fn():\n    return 1\n"
        other = "from athenaeum.synthetic import used_fn\nused_fn()\n"
        assert self._names({self.PATH: src, "src/athenaeum/other.py": other}) == set()

    def test_string_mention_counts_as_dynamic_use(self):
        src = "def dispatched():\n    return 1\n"
        refs = {
            "scripts/run.py": "HANDLERS = {'k': 'dispatched'}\n",
            "pyproject.toml": "x = 'a.b:dispatched'",
        }
        assert self._names({self.PATH: src}, refs=refs) == set()

    def test_docstring_mention_does_not_count(self):
        src = "def orphan_fn():\n    return 1\n"
        other = '"""Mentions orphan_fn in prose only."""\n'
        assert self._names({self.PATH: src, "src/athenaeum/other.py": other}) == {"orphan_fn"}

    def test_helper_used_only_by_a_dead_function_is_dead_too(self):
        src = "def _helper():\n    return 1\n\ndef dead():\n    return _helper()\n"
        assert self._names({self.PATH: src}) == {"_helper", "dead"}

    def test_helper_used_by_module_level_code_is_live(self):
        src = "def _helper():\n    return 1\n\nVALUE_AT_IMPORT = None\n_helper()\n"
        assert "_helper" not in self._names({self.PATH: src})

    def test_registered_decorator_keeps_a_definition_live(self):
        src = "@registry.register\ndef handler():\n    return 1\n"
        assert self._names({self.PATH: src}) == set()


def test_synthetic_finding_would_fail_the_repo_gate(tmp_path):
    """End to end: a planted orphan in a copy of the layout trips ``scan_repo``."""
    pkg = tmp_path / "src" / "athenaeum"
    pkg.mkdir(parents=True)
    (pkg / "planted.py").write_text("def planted_orphan():\n    return 1\n", encoding="utf-8")
    found, _ = counter.scan_repo(tmp_path)
    assert [(f.name, f.status) for f in found] == [("planted_orphan", "unreferenced")]


@pytest.mark.parametrize("stem", sorted(DEFAULT_OFF_MODULES))
def test_default_off_modules_exist(stem):
    path = REPO_ROOT / "src" / "athenaeum" / f"{stem}.py"
    assert path.exists(), f"{stem} was renamed or removed"
