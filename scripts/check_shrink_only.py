#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Fail when a pull request adds a line to a file that may only shrink (athenaeum#3355).

Some test fixtures list what breaks a rule today, such as
``tests/fixtures/tier_exceptions.txt``. The test that reads such a file fails on a
violation the file does not list, and adding the line would silence it. This check
stops that: it compares each file at the head commit with the same file at the merge
base of base and head, and fails if the head has an entry the merge base did not.

An entry is a line with its comment and surrounding space removed, together with the
``[section]`` it sits under, so moving a line to another section is an addition.
Order, blank lines and comments do not count. A file that does not exist at the merge
base is new, and there is nothing to compare. A file that cannot be read at the head
is an error, not a pass.

``--allow-additions true`` reports the additions and passes; CI sets it from the
``layering-exception`` label. Standard library only: the CI job installs nothing.

    python3 scripts/check_shrink_only.py --base-sha A --head-sha B FILE [FILE ...]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

LABEL = "layering-exception"


def entries(text: str) -> set[str]:
    """The entries of a file, each as ``[section] line``; comments are dropped."""
    found: set[str] = set()
    section = ""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif line:
            found.add(f"{section} {line}".strip())
    return found


def added_entries(base: str, head: str) -> list[str]:
    """The entries of ``head`` that ``base`` does not have, sorted."""
    return sorted(entries(head) - entries(base))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def check_file(repo: Path, merge_base: str, head: str, path: str, *, allowed: bool) -> bool:
    """Print what ``path`` adds between the two commits. True when it may pass."""
    # `ls-tree` prints nothing for a missing path and fails on a bad commit.
    if not _git(repo, "ls-tree", "--name-only", merge_base, "--", path).strip():
        print(f"{path} does not exist at the merge base {merge_base}; nothing to compare.")
        return True
    added = added_entries(
        _git(repo, "show", f"{merge_base}:{path}"), _git(repo, "show", f"{head}:{path}")
    )
    if not added:
        print(f"{path} adds no line.")
        return True
    print(f"{path} adds:")
    for entry in added:
        print(f"  {entry}")
    if allowed:
        print(f"The pull request carries the {LABEL} label; the additions are allowed.")
        return True
    print(
        f"::error file={path}::{path} adds a line. Fix the import, or add the "
        f"{LABEL} label to the pull request."
    )
    return False


def main(argv: list[str] | None = None, *, repo: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when a file that may only shrink grows.")
    parser.add_argument("--base-sha", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--allow-additions", choices=("true", "false"), default="false")
    parser.add_argument("files", nargs="+", metavar="FILE")
    args = parser.parse_args(argv)
    where = repo or Path.cwd()
    allowed = args.allow_additions == "true"
    try:
        merge_base = _git(where, "merge-base", args.base_sha, args.head_sha).strip()
        passed = [
            check_file(where, merge_base, args.head_sha, path, allowed=allowed)
            for path in args.files
        ]
    except subprocess.CalledProcessError as exc:
        print(f"::error::{' '.join(exc.cmd)} failed: {exc.stderr.strip()}")
        return 2
    return 0 if all(passed) else 1


if __name__ == "__main__":
    sys.exit(main())
