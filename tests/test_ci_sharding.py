"""tests/ci_sharding.py: the CI shard partition must be complete, disjoint,
deterministic, and must keep every scheduling unit whole.

A dropped test would leave CI green while testing less, so these properties
are pinned here offline, and again at runtime by ci.yml's `coverage` job
(the shards' selected counts must sum to the collected total).
"""

from __future__ import annotations

import importlib
import inspect
import io
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from scripts import measure_ci_shard_weights as measure
from tests import ci_sharding
from tests.environ_support import child_environ

REPO_ROOT = Path(__file__).resolve().parent.parent

SPLIT_FILE = "tests/test_routed_type_pages.py"

NODEIDS = [
    "tests/test_a.py::test_one",
    "tests/test_a.py::TestK::test_two",
    "tests/test_b.py::test_three[x]",
    "tests/evals/test_recall_covers_grep.py::test_reach[core-pto]",
    "tests/evals/test_recall_covers_grep.py::test_reach[medium-pto]",
    "tests/evals/test_recall_covers_grep.py::test_print[core]",
    "tests/evals/test_recall_covers_grep.py::test_unparametrized",
    "tests/evals/test_hook_byte_equivalence_1912.py::test_sweep",
    "tests/evals/test_north_star_preflight.py::test_case_a",
    "tests/test_c.py::test_four",
    f"{SPLIT_FILE}::test_split_a[x-1]",
    f"{SPLIT_FILE}::test_split_a[y-2]",
    f"{SPLIT_FILE}::test_split_b",
    f"{SPLIT_FILE}::TestK::test_split_a",
]


def test_unit_key_is_the_file_except_for_split_modules() -> None:
    assert ci_sharding.unit_key("tests/test_a.py::TestK::test_two") == "tests/test_a.py"
    assert ci_sharding.unit_key("tests/test_b.py::test_three[x-y]") == "tests/test_b.py"
    grep = "tests/evals/test_recall_covers_grep.py"
    assert ci_sharding.unit_key(f"{grep}::test_reach[core-pto]") == f"{grep}[core]"
    assert ci_sharding.unit_key(f"{grep}::test_print[medium]") == f"{grep}[medium]"
    assert ci_sharding.unit_key(f"{grep}::test_unparametrized") == grep


def test_a_split_file_is_scheduled_by_function_with_all_its_cases() -> None:
    keys = [ci_sharding.unit_key(n) for n in NODEIDS if n.startswith(SPLIT_FILE)]
    assert keys == [
        f"{SPLIT_FILE}::test_split_a",
        f"{SPLIT_FILE}::test_split_a",
        f"{SPLIT_FILE}::test_split_b",
        f"{SPLIT_FILE}::TestK::test_split_a",
    ]


def _shared_state(module: ModuleType) -> list[str]:
    """What *module* builds once for several tests: wider fixtures, its own or imported
    ones, and the set-up functions of a module or a class."""
    own_classes = [
        c for c in vars(module).values() if inspect.isclass(c) and c.__module__ == module.__name__
    ]
    found = []
    for owner in (module, *own_classes):
        for name in dir(owner):
            value = inspect.getattr_static(owner, name)
            marker = getattr(getattr(value, "__func__", value), "_fixture_function_marker", None)
            # A session fixture is built once per worker whether or not files are split.
            if marker is not None and marker.scope not in ("function", "session"):
                found.append(f"{name} ({marker.scope} fixture)")
            elif name.lower() in ("setup_module", "setupmodule", "setup_class"):
                found.append(name)
            elif name == "setUpClass" and owner.__dict__.get(name) is not None:
                found.append(name)
    return found


@pytest.mark.parametrize("path", sorted(ci_sharding.SPLIT_BY_FUNCTION))
def test_a_split_file_shares_nothing_between_its_functions(path: str) -> None:
    assert (REPO_ROOT / path).is_file(), f"{path} is in SPLIT_BY_FUNCTION and does not exist"
    shared = _shared_state(importlib.import_module(path.removesuffix(".py").replace("/", ".")))
    assert not shared, (
        f"{path} is in SPLIT_BY_FUNCTION, and each worker would build this again: {shared}"
    )


def test_shared_state_of_a_file_is_found() -> None:
    module = ModuleType("tests.test_shared")
    exec(
        "import pytest\n"
        "@pytest.fixture(scope='module')\n"
        "def wide(): ...\n"
        "@pytest.fixture\n"
        "def narrow(): ...\n"
        "def setup_module(): ...\n"
        "class TestK:\n"
        "    @pytest.fixture(scope='class')\n"
        "    def in_class(self): ...\n"
        "    @classmethod\n"
        "    def setup_class(cls): ...\n",
        module.__dict__,
    )
    assert sorted(_shared_state(module)) == [
        "in_class (class fixture)",
        "setup_class",
        "setup_module",
        "wide (module fixture)",
    ]


@pytest.mark.parametrize("total", [1, 2, 3, 4, 7, 20])
def test_every_test_lands_in_exactly_one_shard(total: int) -> None:
    owner = ci_sharding.assign_units(NODEIDS, total)
    per_shard = {
        index: [n for n in NODEIDS if owner[ci_sharding.unit_key(n)] == index]
        for index in range(1, total + 1)
    }
    flattened = [n for shard in per_shard.values() for n in shard]
    assert sorted(flattened) == sorted(NODEIDS)
    assert all(1 <= shard <= total for shard in owner.values())


def test_assignment_is_independent_of_input_order() -> None:
    forward = ci_sharding.assign_units(NODEIDS, 3)
    backward = ci_sharding.assign_units(list(reversed(NODEIDS)), 3)
    assert forward == backward


def test_heavy_units_are_spread_across_shards() -> None:
    owner = ci_sharding.assign_units(NODEIDS, 2)
    core = owner["tests/evals/test_recall_covers_grep.py[core]"]
    # The two heaviest units must never share a shard.
    assert owner["tests/evals/test_north_star_preflight.py"] != core


def _log(start: int, scheduled: int, results: list[tuple[int, str, str]]) -> str:
    def at(second: int) -> str:
        return f"2027-01-02T10:{second // 60:02d}:{second % 60:02d}.1234567Z"

    return "\n".join(
        [
            f"{at(start)} ##[group]Run pytest tests/ -n auto --dist loadfile -v",
            f"{at(scheduled)} scheduling tests via _SplitHeavyModules",
            f"{at(scheduled)} {results[0][2]} ",
            *(f"{at(s)} [{w}] [  7%] PASSED {nodeid} " for s, w, nodeid in results),
        ]
    )


def _archive(*logs: str) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for number, log in enumerate(logs, 1):
            archive.writestr(f"{number + 4}_test (shard {number}).txt", log)
            archive.writestr(f"test (shard {number})/6_Run tests.txt", "the same lines again")
        archive.writestr("3_types.txt", "another job")
    return data.getvalue()


def test_weights_are_measured_per_worker_and_at_equal_runner_speed() -> None:
    # The second runner needs twice as long for the same collection.
    run = measure.read_run(
        _archive(
            _log(
                0,
                100,
                [(110, "gw0", "tests/test_a.py::t[a b]"), (130, "gw1", "tests/test_b.py::t")],
            ),
            _log(0, 200, [(240, "gw0", "tests/test_c.py::t"), (260, "gw0", "tests/test_c.py::u")]),
        )
    )
    assert {n: shard.wall_seconds for n, shard in run.items()} == {1: 130, 2: 260}
    tests = measure.at_usual_speed([run])
    assert measure.medians(tests, ci_sharding.unit_key) == pytest.approx(
        {"tests/test_a.py": 15, "tests/test_b.py": 45, "tests/test_c.py": 45}
    )
    assert measure.weigh(tests, min_seconds=20) == {
        "default_seconds_per_test": 15,
        "units": {"tests/test_b.py": 45, "tests/test_c.py": 45},
    }


def test_a_unit_the_last_run_no_longer_has_gets_no_weight() -> None:
    runs = [
        {"tests/test_a.py::t": 30.0, "tests/test_old.py::t": 90.0},
        {"tests/test_a.py::t": 50.0},
    ]
    assert measure.medians(runs, ci_sharding.unit_key) == {"tests/test_a.py": 40}


def test_every_weight_is_for_a_unit_that_can_exist() -> None:
    """A weight for a whole file that is split by function, or the reverse, steers nothing."""
    for unit in ci_sharding.UNIT_WEIGHT_SECONDS:
        scope = unit.split("::")[0].split("[")[0]
        assert ("::" in unit) == (scope in ci_sharding.SPLIT_BY_FUNCTION), unit


@pytest.mark.parametrize("spec", ["", "3", "0/3", "4/3", "1/0", "a/b", "1/3/5", "-1/3"])
def test_malformed_shard_spec_raises(spec: str) -> None:
    with pytest.raises(ValueError):
        ci_sharding.parse_shard(spec)


def test_assignment_is_identical_across_processes() -> None:
    """`hash()` is salted per process, so this guards against it creeping
    into the assignment: two fresh interpreters must agree."""
    code = (
        "import json, sys; sys.path.insert(0, sys.argv[1]);"
        "from tests import ci_sharding;"
        f"print(json.dumps(ci_sharding.assign_units({NODEIDS!r}, 3), sort_keys=True))"
    )
    outputs = {
        subprocess.run(
            [sys.executable, "-c", code, str(REPO_ROOT)],
            capture_output=True,
            text=True,
            check=True,
            env=child_environ({"PYTHONHASHSEED": seed}),
        ).stdout
        for seed in ("1", "2")
    }
    assert len(outputs) == 1
