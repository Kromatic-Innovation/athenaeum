#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that a storage-wave lane touched only what it owns (athenaeum#3241).

``python scripts/storage_wave_check.py <lane>`` exits non-zero when the branch
differs from ``origin/develop`` in any file other than:

* a ``src/athenaeum/<module>.py`` named in ``tests/storage_wave/done/<lane>.txt``
  that ``tests/storage_wave/module_lanes.csv`` assigns to the lane;
* a test file ``tests/storage_wave/owners.csv`` assigns to the lane;
* the done file itself;
* the shrink-only allowlists in ``SHARED_ALLOWLISTS`` (a lane deletes the line for what it fixed).

A done file that names a module ``module_lanes.csv`` gives to another lane, or
to no lane, grants nothing and fails the check (athenaeum#3481): a lane cannot
widen its own scope by listing a module.

Test files assigned to the ``unassigned`` pseudo-lane (a file that does not parse)
belong to no lane: a lane that touches one fails with a
message telling it to ask the orchestrator.

"The branch" is the merge base of ``origin/develop`` and ``HEAD`` against the
working tree, plus untracked files, so uncommitted work is checked too. Renames
count as a deletion of the old name and an addition of the new one, so moving a
file out of the lane's scope is caught.

``python scripts/storage_wave_check.py --resolve-lane <branch>`` prints the lane
a branch belongs to, or nothing when it is not a wave branch; CI runs the check
for every pull request whose branch resolves to a lane. A branch belongs to a
lane when its name contains the lane id (``wave/wa1-config``), or when it starts
``<prefix>/<issue number>`` and that issue's body says "assigned to
`<lane>`" or its title names exactly one lane.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import storage_wave_owners as owners  # noqa: E402

DONE_DIR = owners.WAVE_DIR / "done"

#: The one file a lane is most tempted to regenerate; the scope failure names the way out.
FROZEN_FILE = "tests/storage_wave/frozen_signatures.txt"
FROZEN_GUIDANCE = (
    "do not regenerate it: it is frozen until athenaeum#3225. Keep the signature (put new "
    "arguments on a private helper) and remove the new cross-lane import"
)

#: Shrink-only allowlists any lane may edit (it deletes the line for what it fixed):
#: ``test_invariants.py`` and ``test_seam_monkeypatch_lint.py`` read them (athenaeum#3602).
SHARED_ALLOWLISTS = (
    "tests/storage_wave/oserror_swallow_allowlist.txt",
    "tests/storage_wave/seam_monkeypatch_allowlist.txt",
)


def read_done(lane: str, done_dir: Path = DONE_DIR) -> list[str]:
    path = done_dir / f"{lane}.txt"
    if not path.is_file():
        return []
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def foreign_done_modules(
    lane: str, done_modules: list[str], module_lanes: dict[str, str]
) -> list[tuple[str, str | None]]:
    """``(module, owning lane or None)`` for each done module that is not *lane*'s."""
    return [
        (name, module_lanes.get(name)) for name in done_modules if module_lanes.get(name) != lane
    ]


def known_lanes(module_lanes: dict[str, str], owner_rows: dict[str, str]) -> set[str]:
    """Lanes that own a module, plus lanes that own only test files (``wx-shared``)."""
    return (set(module_lanes.values()) | set(owner_rows.values())) - {owners.UNASSIGNED}


def allowed_files(
    lane: str,
    done_modules: list[str],
    module_paths: dict[str, Path],
    owner_rows: dict[str, str],
    module_lanes: dict[str, str],
) -> set[str]:
    allowed = {f"tests/storage_wave/done/{lane}.txt", *SHARED_ALLOWLISTS}
    foreign = {name for name, _owner in foreign_done_modules(lane, done_modules, module_lanes)}
    for name in done_modules:
        if name in foreign:
            continue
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


def _git(*args: str, repo: Path = REPO) -> list[str]:
    out = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.splitlines() if line]


def changed_files(repo: Path = REPO, base_ref: str = "origin/develop") -> list[str]:
    """Paths that differ from the merge base; a rename reports both names."""
    base = _git("merge-base", base_ref, "HEAD", repo=repo)[0]
    return sorted(
        set(_git("diff", "--name-only", "--no-renames", base, repo=repo))
        | set(_git("ls-files", "-o", "--exclude-standard", repo=repo))
    )


_BRANCH_ISSUE = re.compile(r"^[^/]+/(\d+)(?:-|$)")
_ASSIGNED = re.compile(r"assigned to `([^`]+)`")


class AmbiguousLane(ValueError):
    """A branch or issue names more than one lane."""


def _lanes_named(text: str, lanes: set[str]) -> list[str]:
    return sorted(
        lane
        for lane in lanes
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(lane)}(?![A-Za-z0-9])", text)
    )


def _one_lane(found: list[str], where: str) -> str | None:
    if len(found) > 1:
        raise AmbiguousLane(f"{where} names more than one lane: {', '.join(found)}")
    return found[0] if found else None


def fetch_issue(number: int) -> tuple[str, str]:
    """``(title, body)`` of an issue in this repository, read with ``gh``."""
    out = subprocess.run(
        ["gh", "issue", "view", str(number), "-R", owners.EPIC_REPO, "--json", "title,body"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    data = json.loads(out)
    return data["title"], data["body"]


def lane_for_branch(branch: str, lanes: set[str], issue=fetch_issue) -> str | None:
    """The lane *branch* belongs to, or None when it is not a wave branch.

    ``legacy-removal`` (athenaeum#3225) never resolves: that issue closes the epic and edits
    files no lane owns (``pyproject.toml``, the tier fixtures), so it is not scope-checked.
    """
    lanes = lanes - {owners.LEGACY_LANE}
    lane = _one_lane(_lanes_named(branch, lanes), f"branch {branch!r}")
    if lane:
        return lane
    match = _BRANCH_ISSUE.match(branch)
    if not match:
        return None
    title, body = issue(int(match.group(1)))
    assigned = sorted({name for name in _ASSIGNED.findall(body) if name in lanes})
    lane = _one_lane(assigned, f"issue {match.group(1)} body")
    return lane or _one_lane(_lanes_named(title, lanes), f"issue {match.group(1)} title")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("lane", nargs="?", help="lane name, e.g. wa1-config")
    group.add_argument(
        "--resolve-lane",
        metavar="BRANCH",
        help="print the lane BRANCH belongs to (nothing if none) and exit",
    )
    args = parser.parse_args(argv)
    module_lanes = owners.read_module_lanes()
    lanes = known_lanes(module_lanes, owners.read_owners())
    if args.resolve_lane is not None:
        try:
            print(lane_for_branch(args.resolve_lane, lanes) or "")
        except (AmbiguousLane, subprocess.CalledProcessError) as exc:
            print(f"cannot resolve the lane of {args.resolve_lane!r}: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.lane not in lanes:
        print(f"unknown lane {args.lane!r}; known: {', '.join(sorted(lanes))}", file=sys.stderr)
        return 2
    done = read_done(args.lane)
    foreign = foreign_done_modules(args.lane, done, module_lanes)
    for name, owner in foreign:
        print(
            f"done/{args.lane}.txt lists {name}, which module_lanes.csv assigns to "
            f"{owner or 'no lane'}",
            file=sys.stderr,
        )
    allowed = allowed_files(
        args.lane, done, owners.all_modules(), owners.read_owners(), module_lanes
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
        hint = f" -- {FROZEN_GUIDANCE}" if path == FROZEN_FILE else ""
        print(f"outside lane {args.lane}: {path}{hint}", file=sys.stderr)
    return 1 if bad or unassigned or foreign else 0


if __name__ == "__main__":
    raise SystemExit(main())
