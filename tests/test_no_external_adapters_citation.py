# SPDX-License-Identifier: Apache-2.0
"""No tracked file cites the external source-adapters tracker or package (athenaeum#3319).

Readers of this repository cannot open that tracker or import that package,
so a citation of either is a dead end. This test searches every tracked file
for the name and fails on a hit. ``CHANGELOG-archive.md`` is exempt: it is
release history and stays as written.

The pattern is built from fragments so this file does not match itself.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

#: The tracker and package name (hyphen or underscore form), assembled so the
#: literal never appears in this file.
PATTERN = re.compile("athen" + "aeum" + "[-_]" + "adap" + "ters")

#: Tracked paths the search skips, each with its reason.
EXEMPT_PATHS: dict[str, str] = {
    "CHANGELOG-archive.md": "release history is left as written",
}


def find_citations(root: Path, paths: Iterable[str]) -> list[str]:
    """Return ``path:line`` for every line under ``root`` matching :data:`PATTERN`.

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
            if PATTERN.search(line):
                hits.append(f"{rel}:{lineno}")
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


def test_no_tracked_file_cites_the_external_adapters_tracker() -> None:
    hits = find_citations(REPO_ROOT, _tracked_files())
    assert not hits, (
        "these tracked lines cite a tracker or package readers cannot open; "
        "describe the behaviour instead:\n" + "\n".join(hits)
    )


def test_search_flags_a_planted_citation(tmp_path: Path) -> None:
    name = "athen" + "aeum" + "-" + "adap" + "ters"
    (tmp_path / "clean.md").write_text("nothing to see\n", encoding="utf-8")
    (tmp_path / "planted.py").write_text(f"# tracked in {name}\n", encoding="utf-8")
    (tmp_path / "module.py").write_text(
        "x = 1\nsource = 'script:" + name.replace("-", "_") + ".mod'\n",
        encoding="utf-8",
    )
    assert find_citations(tmp_path, ["clean.md", "planted.py", "module.py"]) == [
        "module.py:2",
        "planted.py:1",
    ]


def test_search_honours_the_archive_exemption(tmp_path: Path) -> None:
    name = "athen" + "aeum" + "-" + "adap" + "ters"
    (tmp_path / "CHANGELOG-archive.md").write_text(f"- {name}#1\n", encoding="utf-8")
    assert find_citations(tmp_path, ["CHANGELOG-archive.md"]) == []


def test_search_skips_binary_files(tmp_path: Path) -> None:
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00athen")
    assert find_citations(tmp_path, ["blob.bin"]) == []
