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
def test_invalid_storage_settings_stop_the_command(
    argv: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, _BAD_STORAGE)
    assert main([*argv, str(root)]) == 1
    assert "the storage settings cannot be used" in capsys.readouterr().err


@pytest.mark.parametrize(
    "settings, reason",
    [
        ("storage:\n  backend: nonesuch\n", "storage.backend must be one of"),
        (
            "storage:\n  adapters:\n    odd:\n      policy: {}\n",
            "storage.adapters.odd.backing_store must be a non-empty string",
        ),
    ],
    ids=["unknown-backend", "adapter-without-backing-store"],
)
@pytest.mark.parametrize(
    "argv",
    [
        ["status"],
        ["spend"],
        ["recall", "compilers"],
        ["run", "--dry-run"],
        ["decisions", "count"],
        ["writers", "list"],
    ],
    ids=" ".join,
)
def test_storage_settings_the_store_cannot_open_with_are_one_error_line(
    argv: list[str],
    settings: str,
    reason: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """athenaeum#4340: no traceback, the reason, and where to look next."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _root(tmp_path, settings)

    assert main([*argv, "--path", str(root)]) == 1

    err = capsys.readouterr().err
    (line,) = [text for text in err.splitlines() if text.startswith("error:")]
    assert reason in line
    assert "`athenaeum doctor`" in line
    assert "Traceback" not in err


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


@pytest.mark.parametrize("present", [True, False], ids=["queue-present", "queue-absent"])
def test_revalidate_refuses_a_queue_of_another_store(present: bool, tmp_path: Path) -> None:
    """Read through another store, every source looks deleted and would be retired."""
    from athenaeum.pending_merges import revalidate_pending_merges

    queue = _root(tmp_path / "a") / "wiki" / "_pending_merges.md"
    if present:
        queue.write_text("# Pending merges\n", encoding="utf-8")
    other = storage.facade_for(_root(tmp_path / "b"))
    with pytest.raises(ValueError, match="does not belong to the store"):
        revalidate_pending_merges(queue, store=other, apply=True)
    assert queue.exists() is present


def test_revalidate_refuses_the_wrong_location_of_its_store(tmp_path: Path) -> None:
    from athenaeum.pending_merges import revalidate_pending_merges

    root = _root(
        tmp_path,
        "storage:\n  history: none\n  adapters:\n"
        "    team: {backing_store: markdown, surface_root: team}\n",
    )
    (root / "team").mkdir()
    queue = root / "wiki" / "_pending_merges.md"
    with pytest.raises(ValueError, match="not in 'team'"):
        revalidate_pending_merges(queue, store=storage.facade_for(root), location="team")
