#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that a storage-wave lane touched only what it owns (athenaeum#3241).

``python scripts/storage_wave_check.py <lane>`` exits non-zero when the branch
differs from ``origin/develop`` in any file other than:

* a ``src/athenaeum/<module>.py`` named in ``tests/storage_wave/done/<lane>.txt``;
* a test file ``tests/storage_wave/owners.csv`` assigns to the lane;
* the done file itself.

Test files assigned to the ``unassigned`` pseudo-lane (they import no module a
wave issue claims) belong to no lane: a lane that touches one fails with a
message telling it to ask the orchestrator.

"The branch" is the merge base of ``origin/develop`` and ``HEAD`` against the
working tree, plus untracked files, so uncommitted work is checked too.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import storage_wave_owners as owners  # noqa: E402

DONE_DIR = owners.WAVE_DIR / "done"


def read_done(lane: str, done_dir: Path = DONE_DIR) -> list[str]:
    path = done_dir / f"{lane}.txt"
    if not path.is_file():
        return []
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def allowed_files(
    lane: str,
    done_modules: list[str],
    module_paths: dict[str, Path],
    owner_rows: dict[str, str],
) -> set[str]:
    allowed = {f"tests/storage_wave/done/{lane}.txt"}
    for name in done_modules:
        if name in module_paths:
            allowed.add(str(module_paths[name].relative_to(REPO)))
        else:
            allowed.add(f"src/athenaeum/{name}.py")
    allowed.update(test for test, owner in owner_rows.items() if owner == lane)
    return allowed


def offending_files(changed: list[str], allowed: set[str]) -> list[str]:
    return sorted(set(changed) - allowed)


def unassigned_files(changed: list[str], owner_rows: dict[str, str]) -> list[str]:
    """Changed test files that belong to no lane."""
    return sorted(f for f in changed if owner_rows.get(f) == owners.UNASSIGNED)


def _git(*args: str) -> list[str]:
    out = subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.splitlines() if line]


def changed_files() -> list[str]:
    base = _git("merge-base", "origin/develop", "HEAD")[0]
    return sorted(
        set(_git("diff", "--name-only", base)) | set(_git("ls-files", "-o", "--exclude-standard"))
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lane", help="lane name, e.g. wa1-config")
    args = parser.parse_args(argv)
    lanes = set(owners.read_module_lanes().values())
    if args.lane not in lanes:
        print(f"unknown lane {args.lane!r}; known: {', '.join(sorted(lanes))}", file=sys.stderr)
        return 2
    allowed = allowed_files(
        args.lane, read_done(args.lane), owners.all_modules(), owners.read_owners()
    )
    changed = changed_files()
    unassigned = unassigned_files(changed, owners.read_owners())
    for path in unassigned:
        print(
            f"{path} is not assigned to any lane; ask the orchestrator before changing it",
            file=sys.stderr,
        )
    bad = [p for p in offending_files(changed, allowed) if p not in unassigned]
    for path in bad:
        print(f"outside lane {args.lane}: {path}", file=sys.stderr)
    return 1 if bad or unassigned else 0


if __name__ == "__main__":
    raise SystemExit(main())
