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
        ["decisions", "revalidate", "--path"],
        ["repair", "--tag-indent", "--knowledge-root"],
    ],
    ids=["storage-status", "lint-pii", "recompare-dry-run", "revalidate-dry-run", "repair-dry-run"],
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


def test_lint_pii_does_not_pass_over_a_refused_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read the store refuses is not a clean file (athenaeum#3919)."""
    from athenaeum import pii

    root = _root(tmp_path)
    (root / "wiki" / "p.md").write_text("mail b@example.com\n", encoding="utf-8")

    def refused(path: Path) -> str:
        raise storage.AccessDenied("read", "wiki", "not-permitted")

    monkeypatch.setattr(pii, "_read_file_text", refused)
    assert main(["storage", "lint-pii", "--path", str(root)]) == 1
    captured = capsys.readouterr()
    assert "could not read the corpus" in captured.err
    assert "0 inline PII findings" not in captured.out


def test_a_surface_queue_is_classified_against_the_surface(tmp_path: Path) -> None:
    """``location=`` names the surface whose wiki holds the queue, not the default one."""
    from athenaeum.pending_merges import parse_pending_merges, write_pending_merge

    root = _root(
        tmp_path,
        "storage:\n  history: none\n  adapters:\n"
        "    team: {backing_store: markdown, surface_root: team}\n",
    )
    (root / "team").mkdir()
    (root / "team" / "taken.md").write_text(
        "---\nname: taken\ntype: concept\n---\nbody\n", encoding="utf-8"
    )
    queue = root / "team" / "_pending_merges.md"
    write_pending_merge(
        queue,
        store=storage.facade_for(root),
        location="team",
        merge_target_name="taken",
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="d\n",
        confidence=0.9,
    )
    assert [b.write_kind for b in parse_pending_merges(queue)] == ["fold-into-existing"]
