"""Deterministic test-suite sharding for CI.

ci.yml's `test` job runs the suite as a matrix of N runner shards, and each
shard runs its slice under pytest-xdist (`--dist loadfile`). This module is
the pure half: given every collected nodeid, it decides which shard owns each
one. tests/conftest.py is the pytest half (the `--ci-shard` option, the
collection filter, and the xdist scheduler, which share `unit_key` below).

Three properties keep this safe, and tests/test_ci_sharding.py pins them:

* **Partition.** Every unit lands in exactly one shard. The `coverage` job in
  ci.yml also checks at runtime that the shards' selected counts sum to the
  collected total, so a dropped test fails the gate instead of passing.
* **Determinism.** Every process computes the same assignment: each xdist
  worker in each shard collects independently. There is no `hash()` (it is
  salted per process) and no reliance on set or dict order. Units are sorted
  with a full tie-break.
* **Unit integrity.** The assignment unit is the same as the xdist scheduling
  unit (`unit_key`), so a module's module-scoped fixtures still build once.

The weights only steer balance, never correctness. A stale weight costs some
wall clock and can never drop or duplicate a test.

The weights are in tests/ci_shard_weights.json. To measure them again, give
some recent successful CI runs of develop or the merge queue (ten is a good
number) to the script that writes the file:

    python scripts/measure_ci_shard_weights.py --write RUN_ID RUN_ID ...

It also prints how even the shards of those runs were, and names the files that
have grown large enough to belong in `SPLIT_BY_FUNCTION`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

#: Modules whose xdist work unit is split by the FIRST param id of each test
#: (e.g. `[core-...]` / `[medium-...]`). Each one parametrizes an expensive
#: module-scoped fixture by that id, so splitting by it still builds each
#: fixture instance exactly once, just on separate workers or shards.
SPLIT_BY_LEADING_PARAM = frozenset({"tests/evals/test_recall_covers_grep.py"})

#: Files scheduled by test function, each function with all its cases, because the
#: whole file would take 240 s or more on one worker. A shard cannot finish before its
#: longest unit does. Only for a file without a module- or class-scoped fixture, which
#: every worker would build again: tests/test_ci_sharding.py fails on one that has any.
SPLIT_BY_FUNCTION = frozenset(
    {
        "tests/test_4188_batch_money_gaps.py",
        "tests/test_4189_batch_backoff.py",
        "tests/test_4222_batch_request_errors.py",
        "tests/test_4282_update_without_uid.py",
        "tests/test_4307_past_cap.py",
        "tests/test_4375_no_model_reachable.py",
        "tests/test_4534_queue_file_not_readable.py",
        "tests/test_4562_note_tried_again.py",
        "tests/test_4589_do_not_email_somebody_else.py",
        "tests/test_batch_mode.py",
        "tests/test_do_not_email_several_4553.py",
        "tests/test_frontmatter_start.py",
        "tests/test_ingest_tick_scan_resume.py",
        "tests/test_ledger_rows.py",
        "tests/test_ledger_rows_more.py",
        "tests/test_ledger_rows_split.py",
        "tests/test_location_away_4580.py",
        "tests/test_machine_failures_hold_no_note.py",
        "tests/test_note_rights.py",
        "tests/test_note_with_a_private_page.py",
        "tests/test_owner_memory_bridge_2690.py",
        "tests/test_page_rules_memory.py",
        "tests/test_page_rules_notes.py",
        "tests/test_privacy_held_again.py",
        "tests/test_privacy_names.py",
        "tests/test_privacy_put_back.py",
        "tests/test_privacy_questions.py",
        "tests/test_private_type_cards.py",
        "tests/test_routed_type_pages.py",
        "tests/test_session_end.py",
        "tests/test_stricter_note.py",
        "tests/test_suspect_records_4517.py",
    }
)

_MEASURED = json.loads(
    Path(__file__).with_name("ci_shard_weights.json").read_text(encoding="utf-8")
)

#: Measured worker-seconds of a unit under 4-way xdist contention on a GitHub-hosted
#: 4-vCPU runner. How they are measured: scripts/measure_ci_shard_weights.py.
UNIT_WEIGHT_SECONDS: dict[str, float] = _MEASURED["units"]

#: What one test of a unit without a weight counts as: the measured average.
DEFAULT_SECONDS_PER_TEST: float = _MEASURED["default_seconds_per_test"]


def unit_key(nodeid: str) -> str:
    """The indivisible scheduling unit for *nodeid*: its file, or for a
    `SPLIT_BY_LEADING_PARAM` module, its file plus leading param id, or for a
    `SPLIT_BY_FUNCTION` module, the test function without its case."""
    scope = nodeid.split("::", 1)[0]
    if scope in SPLIT_BY_FUNCTION:
        return nodeid.split("[", 1)[0]
    if scope in SPLIT_BY_LEADING_PARAM and "[" in nodeid:
        leading = nodeid.split("[", 1)[1].split("-", 1)[0].rstrip("]")
        return f"{scope}[{leading}]"
    return scope


def parse_shard(spec: str) -> tuple[int, int]:
    """`"2/3"` -> `(2, 3)`. Raises ValueError on anything malformed, so a bad
    value fails the run loudly instead of silently running all or nothing."""
    index_text, sep, total_text = spec.partition("/")
    if not sep or not index_text.isdigit() or not total_text.isdigit():
        raise ValueError(f"--ci-shard must look like INDEX/TOTAL (e.g. 2/3), got {spec!r}")
    index, total = int(index_text), int(total_text)
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"--ci-shard {spec!r}: need 1 <= INDEX <= TOTAL and TOTAL >= 1")
    return index, total


def unit_seconds(key: str, tests: int) -> float:
    """The expected worker-seconds of the unit *key*, which holds *tests* tests."""
    return UNIT_WEIGHT_SECONDS.get(key, tests * DEFAULT_SECONDS_PER_TEST)


def assign_units(nodeids: Iterable[str], total: int) -> dict[str, int]:
    """Map each unit of *nodeids* to a 1-based shard index.

    Uses greedy longest-processing-time bin packing: heaviest unit first,
    each onto the currently lightest shard, with ties broken by unit name and
    then by shard index, so the result is a pure function of the input."""
    counts: dict[str, int] = {}
    for nodeid in nodeids:
        key = unit_key(nodeid)
        counts[key] = counts.get(key, 0) + 1
    weighted = sorted(
        ((unit_seconds(key, count), key) for key, count in counts.items()),
        key=lambda pair: (-pair[0], pair[1]),
    )
    load = [0.0] * total
    owner: dict[str, int] = {}
    for weight, key in weighted:
        lightest = min(range(total), key=lambda i: (load[i], i))
        load[lightest] += weight
        owner[key] = lightest + 1
    return owner
