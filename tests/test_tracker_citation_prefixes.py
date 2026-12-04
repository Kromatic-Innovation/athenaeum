# SPDX-License-Identifier: Apache-2.0
"""Tracked text cites only trackers a reader of this repository can resolve (athenaeum#3391).

A citation of the form ``<prefix>#<number>`` names an issue in some tracker.
Readers of this repository can open only this one, so any other prefix is a
dead end. This test scans every tracked UTF-8 text file and fails on a prefix
that is not in :data:`ALLOWED_PREFIXES`. ``CHANGELOG-archive.md`` is exempt:
it is release history and stays as written.

Fixtures below assemble their unknown prefix from fragments so this file does
not match itself.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

#: A bare hash, kept out of the string literals so the public-safe lint (which flags
#: a bare hash-number reference) has nothing to match in this file.
HASH = "#"

#: Prefixes that may precede ``#<number>`` (matched case-insensitively), each
#: with the reason it is accepted.
ALLOWED_PREFIXES: dict[str, str] = {
    "athenaeum": "this repository's own tracker",
    "hestia": "the example cross-repo prefix CONTRIBUTING.md and AGENTS.md give authors",
    "pr": "written PR#N: a pull request in this repository, the same tracker as athenaeum#",
}

#: A compound modifier may precede an allowed prefix (``pre-athenaeum#12``).
ALLOWED_MODIFIERS: frozenset[str] = frozenset({"pre", "post", "non", "issue"})

#: Tracked paths the scan skips, each with its reason.
EXEMPT_PATHS: dict[str, str] = {
    "CHANGELOG-archive.md": "release history is left as written",
}

#: A prefix token (letters, digits, hyphens; starts with a letter; two or more
#: characters) not glued to a preceding word character, ``.``, ``/``, ``-`` or
#: ``#``, followed by ``#`` and digits. The look-behind keeps URL fragments
#: and ``file.md#section`` anchors out: those have a ``/`` or ``.`` before the
#: token, or no digits after the ``#``.
CITATION = re.compile(r"(?<![\w./#-])([A-Za-z][A-Za-z0-9-]*[A-Za-z0-9])#(\d+)")


def is_allowed(prefix: str) -> bool:
    """Return True when ``prefix`` is an allowed tracker prefix."""
    token = prefix.lower()
    if token in ALLOWED_PREFIXES:
        return True
    head, sep, tail = token.partition("-")
    return bool(sep) and head in ALLOWED_MODIFIERS and tail in ALLOWED_PREFIXES


def find_unknown_prefixes(root: Path, paths: Iterable[str]) -> list[str]:
    """Return ``path:line:prefix#number`` for each citation with a disallowed prefix.

    ``paths`` are relative to ``root``. Exempt paths, missing paths and files
    that are not UTF-8 text are skipped.
    """
    hits: list[str] = []
    for rel in sorted(paths):
        if rel in EXEMPT_PATHS:
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in CITATION.finditer(line):
                if not is_allowed(match.group(1)):
                    hits.append(f"{rel}:{lineno}:{match.group(1)}#{match.group(2)}")
    return hits


def _tracked_files() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"not a git checkout: {exc}")
    return [p for p in out.split("\0") if p]


def test_tracked_files_cite_only_allowed_tracker_prefixes() -> None:
    hits = find_unknown_prefixes(REPO_ROOT, _tracked_files())
    assert not hits, (
        "these citations use a tracker prefix readers of this repository cannot "
        "resolve; state the fact instead (allowed: "
        + ", ".join(sorted(ALLOWED_PREFIXES))
        + "):\n"
        + "\n".join(hits)
    )


def test_planted_unknown_prefix_is_flagged(tmp_path: Path) -> None:
    unknown = "zz" + "tracker"
    (tmp_path / "a.md").write_text(f"see ({unknown}{HASH}1) for why\n", encoding="utf-8")
    assert find_unknown_prefixes(tmp_path, ["a.md"]) == [f"a.md:1:{unknown}#1"]


def test_unknown_prefix_flagged_case_insensitively_and_with_hyphen(tmp_path: Path) -> None:
    unknown = "Zz" + "-work-space"
    (tmp_path / "a.txt").write_text(f"x\n{unknown}#7\n", encoding="utf-8")
    assert find_unknown_prefixes(tmp_path, ["a.txt"]) == [f"a.txt:2:{unknown}#7"]


def test_modifier_on_unknown_prefix_is_flagged(tmp_path: Path) -> None:
    unknown = "pre-zz" + "tracker"
    (tmp_path / "a.md").write_text(f"{unknown}#9\n", encoding="utf-8")
    assert len(find_unknown_prefixes(tmp_path, ["a.md"])) == 1


@pytest.mark.parametrize(
    "text",
    [
        "athenaeum#12",
        "Athenaeum#12 and ATHENAEUM#13",
        "hestia#5",
        "PR#99",
        "pre-athenaeum#1 post-athenaeum#2 non-athenaeum#3 issue-athenaeum#4",
        "[doc](other.md#12) and file.md#section",
        "https://example.com/page#123",
        "https://github.com/o/r/issues#1",
        "a bare " + HASH + "1 and x#1 and 12#3",
        "color #a1b2c3 and C#7",
    ],
)
def test_allowed_forms_and_anchors_pass(tmp_path: Path, text: str) -> None:
    (tmp_path / "a.md").write_text(text + "\n", encoding="utf-8")
    assert find_unknown_prefixes(tmp_path, ["a.md"]) == []


def test_archive_and_binary_files_are_skipped(tmp_path: Path) -> None:
    unknown = "zz" + "tracker"
    (tmp_path / "CHANGELOG-archive.md").write_text(f"{unknown}#1\n", encoding="utf-8")
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe" + f"{unknown}#1".encode())
    assert find_unknown_prefixes(tmp_path, ["CHANGELOG-archive.md", "blob.bin", "gone.md"]) == []
