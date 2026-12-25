# SPDX-License-Identifier: Apache-2.0
"""Commands that now run on the knowledge root's store (athenaeum#3919)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.cli import main

_BAD_STORAGE = "storage:\n  history: nonsense\n"


def _root(tmp_path: Path, config: str = "storage:\n  history: none\n") -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "athenaeum.yaml").write_text(config, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "argv",
    [
        ["storage", "status", "--path"],
        ["storage", "lint-pii", "--path"],
        ["decisions", "recompare", "--path"],
        ["repair", "--tag-indent", "--knowledge-root"],
    ],
    ids=["storage-status", "lint-pii", "recompare-dry-run", "repair-dry-run"],
)
def test_invalid_storage_settings_stop_the_command(argv: list[str], tmp_path: Path) -> None:
    root = _root(tmp_path, _BAD_STORAGE)
    with pytest.raises(storage.StorageConfigError):
        main([*argv, str(root)])


def test_repair_refuses_a_folder_below_the_wiki(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    below = root / "wiki" / "below"
    below.mkdir()
    page = below / "p.md"
    page.write_text("---\ntags:\n- a\n---\n", encoding="utf-8")
    argv = ["repair", "--tag-indent", "--apply", "--knowledge-root", str(root)]

    assert main([*argv, "--wiki-root", str(below)]) == 1
    assert "`repair` --wiki-root" in capsys.readouterr().err
    assert page.read_text(encoding="utf-8") == "---\ntags:\n- a\n---\n"


def test_repair_without_wiki_root_repairs_the_named_root(tmp_path: Path) -> None:
    root = _root(tmp_path)
    page = root / "wiki" / "p.md"
    page.write_text("---\ntags:\n- a\n---\nbody\n", encoding="utf-8")

    assert main(["repair", "--tag-indent", "--apply", "--knowledge-root", str(root)]) == 0
    assert "\n  - a\n" in page.read_text(encoding="utf-8")


def test_lint_pii_scans_both_wiki_and_raw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    (root / "raw" / "s").mkdir()
    (root / "raw" / "s" / "a.md").write_text("mail a@example.com\n", encoding="utf-8")
    (root / "wiki" / "p.md").write_text("mail b@example.com\n", encoding="utf-8")

    assert main(["storage", "lint-pii", "--path", str(root)]) == 2
    out = capsys.readouterr().out
    assert str(root / "wiki") in out and str(root / "raw") in out
