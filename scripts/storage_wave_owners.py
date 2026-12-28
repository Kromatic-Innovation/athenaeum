#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Derive the storage-wave lane map and ``tests/storage_wave/owners.csv`` (athenaeum#3241).

Two files are generated, both committed:

``tests/storage_wave/module_lanes.csv``
    ``lane,module`` (lane first: a module name such as ``access.audit_log``
    followed by a lane name reads as a generic API key to the secret scanner):
    one row per module named in the Scope of a wave issue of the storage epic
    (athenaeum#3221, children athenaeum#3243 to athenaeum#3274). Built
    by ``--fetch``, which reads each issue body with ``gh``: the lane is the
    name in "Test files assigned to `<lane>`", the modules are the
    ``src/athenaeum/<module>.py`` bullets under "## Scope".

``tests/storage_wave/owners.csv``
    ``owning_lane,test_file`` (lane first: the issue names the columns the other
    way round, but a test path ending ``..._key_...py`` followed by a lane name
    reads as a generic API key to the secret scanner): the lane that owns each
    test file. The owner is
    the lane of the module the test is named after (``test_config_x.py`` ->
    ``config``), else the lane whose modules the test imports most (ties go to
    the lane name that sorts first; ``legacy-removal``, whose modules are deleted rather
    than migrated, never competes), else ``legacy-removal`` when the test imports one of
    its modules, else the shared lane ``wx-shared`` (athenaeum#3464, athenaeum#3496;
    ``unassigned`` remains only for a file that does not parse). A test listed in
    ``legacy_removal.txt`` is ``legacy-removal``'s. The one exception is a lane's own
    ``tests/storage_wave/test_<lane>_acceptance.py`` (lane id, hyphens as underscores),
    which is owned by that lane (athenaeum#3242).

Usage::

    python scripts/storage_wave_owners.py --fetch   # refresh module_lanes.csv from GitHub
    python scripts/storage_wave_owners.py           # regenerate owners.csv
    python scripts/storage_wave_owners.py --check   # exit 1 if owners.csv is stale
"""

from __future__ import annotations

import argparse
import ast
import csv
import io
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src" / "athenaeum"
TESTS = REPO / "tests"
WAVE_DIR = TESTS / "storage_wave"
MODULE_LANES = WAVE_DIR / "module_lanes.csv"
LEGACY_REMOVAL = WAVE_DIR / "legacy_removal.txt"
OWNERS = WAVE_DIR / "owners.csv"

EPIC_REPO = "Kromatic-Innovation/athenaeum"
#: athenaeum#3243 .. athenaeum#3274 and the raw screening issue (athenaeum#3495, added by
#: athenaeum#3464). athenaeum#3225 is not read: ``legacy_removal.txt`` lists what it owns.
WAVE_ISSUES = (*range(3243, 3275), 3495)
UNASSIGNED = "unassigned"
#: Owns the test files that import no module a wave issue claims (athenaeum#3496).
SHARED_LANE = "wx-shared"
#: athenaeum#3225: its modules are deleted or shimmed, so they never win an import vote.
LEGACY_LANE = "legacy-removal"
#: Modules whose name prefixes tests of other modules: a longer test name needs an import.
IMPORT_CONFIRMED_PREFIXES = frozenset({"cli"})

#: Harness files of the wave (athenaeum#3520): owned by the shared lane, so no lane's
#: scope covers them and a lane cannot edit the harness it is judged by.
HARNESS_FILES = (
    "tests/storage_wave/support.py",
    "tests/storage_wave/e2e/pipeline.py",
    "tests/storage_wave/e2e/test_whole_pipeline.py",
    "tests/storage_wave/test_support_guard.py",
)

#: Test directories that belong to the storage epic itself, not to a wave lane.
_SKIPPED_TEST_DIRS = frozenset({"storage", "storage_wave"})


def all_modules() -> dict[str, Path]:
    """Every module outside ``storage/``, by the name ``tier_map.txt`` uses."""
    modules: dict[str, Path] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel.parts[0] == "storage":
            continue
        if rel.name == "__init__.py" and len(rel.parts) > 1:
            # A package is named by its directory, at any depth (``access.providers``).
            name = ".".join(rel.parts[:-1])
        elif len(rel.parts) > 1:
            name = ".".join([*rel.parts[:-1], rel.stem])
        else:
            name = rel.stem
        modules[name] = path
    return modules


def parse_wave_body(body: str) -> tuple[str | None, list[str]]:
    """The lane name and the module names in the Scope of one wave issue body."""
    lane = re.search(r"assigned to `([^`]+)`", body)
    scope = re.search(r"## Scope\n(.*?)\n## ", body, re.S)
    modules = re.findall(r"`src/athenaeum/([^`]+)\.py`", scope.group(1)) if scope else []
    names = [m.replace("/", ".") for m in modules]
    # ``storage/`` is the package the wave migrates to, not a module of the lint.
    return (lane.group(1) if lane else None), [n for n in names if not n.startswith("storage.")]


def fetch_module_lanes() -> list[tuple[str, str]]:
    """Read every wave issue and return sorted ``(module, lane)`` rows."""
    rows: dict[str, str] = {}
    for number in WAVE_ISSUES:
        out = subprocess.run(
            ["gh", "issue", "view", str(number), "--repo", EPIC_REPO, "--json", "body"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        lane, modules = parse_wave_body(json.loads(out)["body"])
        if lane is None:
            continue
        for module in modules:
            if rows.setdefault(module, lane) != lane:
                raise SystemExit(f"{module} is claimed by {rows[module]} and {lane}")
    for module in read_legacy_modules():
        if rows.setdefault(module, LEGACY_LANE) != LEGACY_LANE:
            raise SystemExit(f"{module} is claimed by {rows[module]} and {LEGACY_LANE}")
    return sorted(rows.items())


def _legacy_entries(path: Path = LEGACY_REMOVAL) -> list[str]:
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def read_legacy_modules(path: Path = LEGACY_REMOVAL) -> list[str]:
    """The bare module names ``legacy_removal.txt`` gives to athenaeum#3225."""
    return [e for e in _legacy_entries(path) if "/" not in e and not e.endswith(".py")]


def read_legacy_tests(path: Path = LEGACY_REMOVAL) -> frozenset[str]:
    """The test files (repository-relative paths) ``legacy_removal.txt`` gives to athenaeum#3225."""
    return frozenset(e for e in _legacy_entries(path) if "/" in e or e.endswith(".py"))


def render_csv(header: tuple[str, str], rows: list[tuple[str, str]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue()


def read_module_lanes(path: Path = MODULE_LANES) -> dict[str, str]:
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["module"]: row["lane"] for row in csv.DictReader(handle)}


def read_owners(path: Path = OWNERS) -> dict[str, str]:
    with path.open(newline="", encoding="utf-8") as handle:
        return {row["test_file"]: row["owning_lane"] for row in csv.DictReader(handle)}


def imported_modules(tree: ast.AST, known: set[str]) -> list[str]:
    """Athenaeum modules (by tier-map name) a parsed file imports, with repeats."""
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "athenaeum" and len(parts) > 1 and parts[1] in known:
                    found.append(parts[1])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            parts = node.module.split(".")
            if parts[0] != "athenaeum":
                continue
            if len(parts) > 1 and parts[1] in known:
                found.append(parts[1])
            elif len(parts) == 1:
                found.extend(a.name for a in node.names if a.name in known)
    return found


def is_acceptance_file(path: Path) -> bool:
    """``tests/storage_wave/test_<lane>_acceptance.py``: a lane's own acceptance test."""
    return path.parent == WAVE_DIR and path.name.endswith("_acceptance.py")


def test_files() -> list[Path]:
    result = []
    for path in sorted(TESTS.rglob("test_*.py")):
        rel = path.relative_to(TESTS)
        if rel.parts[0] in _SKIPPED_TEST_DIRS and not is_acceptance_file(path):
            continue
        result.append(path)
    result.extend(REPO / name for name in HARNESS_FILES)
    return sorted(result)


def acceptance_lane(path: Path, module_lanes: dict[str, str]) -> str | None:
    """The lane of an acceptance file: its lane id with ``-`` written as ``_`` (athenaeum#3242)."""
    stem = path.stem.removeprefix("test_").removesuffix("_acceptance")
    for lane in set(module_lanes.values()):
        if lane.replace("-", "_") == stem:
            return lane
    return None


def owner_of(
    path: Path,
    module_lanes: dict[str, str],
    known: set[str],
    legacy_tests: frozenset[str] | None = None,
) -> str:
    if path.relative_to(REPO).as_posix() in HARNESS_FILES:
        return SHARED_LANE
    if is_acceptance_file(path):
        return acceptance_lane(path, module_lanes) or UNASSIGNED
    legacy_tests = read_legacy_tests() if legacy_tests is None else legacy_tests
    if path.relative_to(REPO).as_posix() in legacy_tests:
        return LEGACY_LANE
    stem = path.stem.removeprefix("test_")
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return UNASSIGNED
    imported = [m for m in imported_modules(tree, known) if m in module_lanes]
    # ``test_<module>.py`` names its module outright; ``test_<module>_x.py`` does too, except for
    # a name that is a prefix of unrelated tests (``cli`` prefixes ``test_cli_tool_*``), which only
    # counts when the test also imports the module. ``legacy-removal`` modules match exactly only.
    named = [
        m
        for m, lane in module_lanes.items()
        if stem == m.lstrip("_")
        or (
            lane != LEGACY_LANE
            and stem.startswith(m.lstrip("_") + "_")
            and (m not in IMPORT_CONFIRMED_PREFIXES or m in imported)
        )
    ]
    if named:
        return module_lanes[max(named, key=len)]
    votes = Counter(module_lanes[m] for m in imported if module_lanes[m] != LEGACY_LANE)
    if not votes:
        legacy = any(module_lanes[m] == LEGACY_LANE for m in imported)
        return LEGACY_LANE if legacy else SHARED_LANE
    top = max(votes.values())
    return min(lane for lane, count in votes.items() if count == top)


def build_owners() -> list[tuple[str, str]]:
    module_lanes = read_module_lanes()
    known = set(all_modules())
    return [
        (str(path.relative_to(REPO)), owner_of(path, module_lanes, known)) for path in test_files()
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fetch", action="store_true", help="refresh module_lanes.csv via gh")
    parser.add_argument("--check", action="store_true", help="fail if owners.csv is stale")
    args = parser.parse_args(argv)
    if args.fetch:
        rows = [(lane, module) for module, lane in fetch_module_lanes()]
        text = render_csv(("lane", "module"), rows)
        MODULE_LANES.write_text(text, encoding="utf-8")
        print(f"wrote {MODULE_LANES.relative_to(REPO)}")
        return 0
    text = render_csv(("owning_lane", "test_file"), [(lane, test) for test, lane in build_owners()])
    if args.check:
        if OWNERS.read_text(encoding="utf-8") != text:
            print("owners.csv is stale; run scripts/storage_wave_owners.py", file=sys.stderr)
            return 1
        return 0
    OWNERS.write_text(text, encoding="utf-8")
    print(f"wrote {OWNERS.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
