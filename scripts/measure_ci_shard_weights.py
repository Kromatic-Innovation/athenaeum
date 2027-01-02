#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Measure how long the units of the CI test shards take, from the logs of CI runs.

    python scripts/measure_ci_shard_weights.py RUN_ID [RUN_ID ...]          # report only
    python scripts/measure_ci_shard_weights.py --write RUN_ID [RUN_ID ...]  # new weights

A run is a run of ci.yml on GitHub, read with the ``gh`` command, or a log archive
already downloaded (``gh api repos/OWNER/REPO/actions/runs/ID/logs > ID.zip``). Give
runs in which every shard finished, the newest last: a unit that the last run no longer
has gets no weight.

How a unit (``unit_key`` in tests/ci_sharding.py) is measured:

* The ``-v`` log has a line with a time for each result of each worker. The time between
  two results of one worker counts for the later test, its setup included.
* Runners differ by up to a factor of two, in one run too. Every shard collects the same
  suite before its first test, so the time that takes tells how slow its runner is. The
  times of a shard are divided by that, relative to the median of all shards given.
* The weight is the median over the runs, because a unit still varies between them.

Units under ``--min-seconds`` get no weight of their own. Their average per test becomes
``default_seconds_per_test``.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import statistics
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from tests import ci_sharding  # noqa: E402

WEIGHTS = REPO_ROOT / "tests" / "ci_shard_weights.json"

#: A file that takes this long on one worker should be split.
SPLIT_SECONDS = 240

_LOG_NAME = re.compile(r"\d+_test \(shard (\d+)\)\.txt")
_RESULT = re.compile(
    r"\S+ \[(gw\d+)\] \[ *\d+%\] (?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (.+?)\s*"
)


@dataclass
class Shard:
    """What the log of one shard says."""

    collect_seconds: float
    wall_seconds: float
    tests: dict[str, float]


def _time(line: str) -> float:
    # GitHub writes seven digits of a second, one more than `datetime` keeps.
    return datetime.fromisoformat(line.lstrip("\ufeff")[:26] + "+00:00").timestamp()


def parse_shard_log(text: str) -> Shard:
    """The times in the log *text* of one shard job. ValueError when it ran no tests."""
    started = scheduled = ended = None
    last: dict[str, float] = {}
    tests: dict[str, float] = defaultdict(float)
    for line in text.splitlines():
        if started is None:
            if "##[group]Run pytest tests/ -n" in line:
                started = _time(line)
        elif scheduled is None:
            if "scheduling tests via" in line:
                scheduled = _time(line)
        elif match := _RESULT.fullmatch(line):
            worker, nodeid = match.groups()
            ended = _time(line)
            tests[nodeid] += ended - last.get(worker, scheduled)
            last[worker] = ended
    if started is None or scheduled is None or ended is None:
        raise ValueError("no test results in this log")
    return Shard(scheduled - started, ended - started, dict(tests))


def read_run(archive: bytes) -> dict[int, Shard]:
    """The shards in the log *archive* of one run, by number."""
    with zipfile.ZipFile(io.BytesIO(archive)) as logs:
        return {
            int(match[1]): parse_shard_log(logs.read(name).decode("utf-8", "replace"))
            for name in logs.namelist()
            if (match := _LOG_NAME.fullmatch(name))
        }


def fetch(run: str, repo: str) -> bytes:
    """The log archive of *run*: a local file, or the id of a run in *repo*."""
    if Path(run).is_file():
        return Path(run).read_bytes()
    return subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/runs/{run}/logs"], check=True, capture_output=True
    ).stdout


def slowness(runs: list[dict[int, Shard]]) -> list[dict[int, float]]:
    """How long each shard's runner needs for the same work; the median one needs 1.0."""
    usual = statistics.median(s.collect_seconds for run in runs for s in run.values())
    return [{n: s.collect_seconds / usual for n, s in run.items()} for run in runs]


def at_usual_speed(runs: list[dict[int, Shard]]) -> list[dict[str, float]]:
    """The seconds of every test in each run, on a runner of the median speed."""
    return [
        {test: t / slow[n] for n, shard in run.items() for test, t in shard.tests.items()}
        for run, slow in zip(runs, slowness(runs), strict=True)
    ]


def medians(runs: list[dict[str, float]], key: Callable[[str], str]) -> dict[str, float]:
    """The median seconds of each group of tests that the last run has."""
    sums = []
    for tests in runs:
        total: dict[str, float] = defaultdict(float)
        for test, seconds in tests.items():
            total[key(test)] += seconds
        sums.append(total)
    return {k: statistics.median(total[k] for total in sums if k in total) for k in sums[-1]}


def weigh(runs: list[dict[str, float]], min_seconds: float) -> dict[str, object]:
    """The content of tests/ci_shard_weights.json."""
    units = medians(runs, ci_sharding.unit_key)
    count = Counter(map(ci_sharding.unit_key, runs[-1]))
    small = [unit for unit, seconds in units.items() if seconds < min_seconds]
    default = sum(units[u] for u in small) / max(1, sum(count[u] for u in small))
    return {
        "default_seconds_per_test": round(default, 3),
        "units": {u: round(s, 1) for u, s in sorted(units.items()) if s >= min_seconds},
    }


def report(names: list[str], runs: list[dict[int, Shard]]) -> None:
    """Print how long the shards took, and how even the work in them was."""
    for name, run, slow in zip(names, runs, slowness(runs), strict=True):
        wall = [run[n].wall_seconds / 60 for n in sorted(run)]
        work = [sum(run[n].tests.values()) / slow[n] for n in sorted(run)]
        print(f"{name}: {len(run)} shards, {sum(len(s.tests) for s in run.values())} tests")
        print("  minutes per shard:", *(f"{m:.1f}" for m in wall))
        print("  runner slowness:  ", *(f"{slow[n]:.2f}" for n in sorted(run)))
        print(
            f"  slowest over mean: {max(wall) / statistics.mean(wall):.2f} by the clock,"
            f" {max(work) / statistics.mean(work):.2f} at equal runner speed"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("runs", nargs="+", metavar="RUN", help="run id, or a log archive (.zip)")
    parser.add_argument("--repo", default="Kromatic-Innovation/athenaeum")
    parser.add_argument("--min-seconds", type=float, default=10.0)
    parser.add_argument("--write", action="store_true", help=f"write {WEIGHTS.name}")
    args = parser.parse_args(argv)

    runs = [read_run(fetch(run, args.repo)) for run in args.runs]
    for name, run in zip(args.runs, runs, strict=True):
        if not run:
            parser.error(f"{name} has no log of a test shard")
    report(args.runs, runs)

    tests = at_usual_speed(runs)
    files = medians(tests, lambda nodeid: nodeid.split("::", 1)[0])
    for file, seconds in sorted(files.items(), key=lambda item: -item[1]):
        if seconds >= SPLIT_SECONDS and file not in ci_sharding.SPLIT_BY_FUNCTION:
            print(f"not split: {file} takes {seconds:.0f} s")
    if args.write:
        text = json.dumps(weigh(tests, args.min_seconds), indent=1) + "\n"
        WEIGHTS.write_text(text, encoding="utf-8")
        print(f"wrote {WEIGHTS.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
