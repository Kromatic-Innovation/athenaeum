# SPDX-License-Identifier: Apache-2.0
"""`athenaeum retire` says which contact files of a person stay (athenaeum#4570).

Every person, organisation and address here is invented."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from tests.privacy_support import MAPPED, page, seed
from tests.test_suspect_records_4517 import merge
from tests.test_unfold_contact_records_4558 import (
    ADA,
    HERS,
    HIS,
    JOE,
    PAGES,
    SHARED,
    record,
    vault,
)

UNDO = "undo copies"


def git(root: Path, *command: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    done = subprocess.run(
        ["git", *who, *command], cwd=root, check=True, capture_output=True, text=True
    )
    return done.stdout


@pytest.fixture(params=["git", "no-history"])
def root(tmp_path: Path, request: pytest.FixtureRequest) -> Path:
    """Ada's record was merged into Joe's."""
    config = copy.deepcopy(MAPPED)
    if request.param == "git":
        del config["storage"]["history"]
    pages = {PAGES[ADA]: page(ADA, "person", "Ada Quill"), PAGES[JOE]: page(JOE, "person", "Joe")}
    path = seed(tmp_path / "k", config, pages=pages)
    (path / "vault").mkdir(exist_ok=True)
    if request.param == "git":
        git(path, "init", "-q")
        git(path, "config", "user.name", "t")
        git(path, "config", "user.email", "t@example.com")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "start")
    record(path, "ada.md", ADA, "Hers.\n", emails=[HERS, SHARED])
    record(path, "joe.md", JOE, emails=[HIS])
    merge(path, PAGES[ADA], PAGES[JOE])
    return path


def has_git(root: Path) -> bool:
    return (root / ".git").exists()


def retire(root: Path, *command: str) -> int:
    return main(["retire", "--uids", *command, "--reason", "asked to go", "--path", str(root)])


def said(capsys: pytest.CaptureFixture[str]) -> str:
    read = capsys.readouterr()
    text = read.out + read.err
    assert not any(value in text for value in (HERS, HIS, SHARED))
    return text


@pytest.mark.parametrize("more", [[], ["--mode", "tombstone"]], ids=["archive", "tombstone"])
def test_the_person_who_was_merged_away(
    root: Path, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    for apply, code in (([], 2), (["--apply"], 0)):
        capsys.readouterr()
        assert retire(root, ADA, *more, *apply) == code
        text = said(capsys)
        assert "ada.md.retired" in text and "joe.md" in text and UNDO in text
    assert "ada.md.retired" in vault(root)


def test_the_person_who_stayed(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for apply, code in (([], 2), (["--apply"], 0)):
        capsys.readouterr()
        assert retire(root, JOE, *apply) == code
        text = said(capsys)
        assert "joe.md.retired" in text and UNDO in text
        assert "ada.md" not in text  # that is somebody else's
    assert "joe.md.retired" in vault(root)


def test_a_person_with_no_contact_file_gets_no_such_line(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "wiki" / "bbbb0001-moss.md").write_text(page("bbbb0001", "person", "Moss"))
    capsys.readouterr()
    assert retire(root, "bbbb0001") == 2
    assert "contact files" not in said(capsys)


def test_the_folded_record_is_removed_when_it_is_named(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert retire(root, f"contact:{ADA}", "--apply") == 1  # it was "unknown"
    text = said(capsys)
    assert "--force-retire" in text and "unfold" in text and "unknown" not in text
    before = vault(root)
    code = retire(root, f"contact:{ADA}", "--force-retire", "--apply")
    text = said(capsys)
    if not has_git(root):
        assert code == 1 and "not a git repository" in text and vault(root) == before
        return
    assert code == 0 and "ada.md.retired" not in vault(root)
    assert "joe.md" in text and "ada.md.retired" not in text.split("contact files")[1]
    assert HERS in git(root, "show", "HEAD~1:vault/ada.md.retired")
    assert main(["decisions", "unfold", PAGES[ADA][:-3], "--apply", "--path", str(root)]) == 1


def test_without_force_only_the_live_record_goes(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """As before. The page is gone, and a record was made since."""
    if not has_git(root):
        pytest.skip("contact records are retired on git only")
    record(root, "ada.md", ADA, emails=[HERS])
    (root / "wiki" / PAGES[ADA]).unlink()
    for token in (ADA, f"contact:{ADA}"):
        capsys.readouterr()
        assert retire(root, token) == 2
        assert "1 record(s)" in said(capsys)
    assert retire(root, f"contact:{ADA}", "--apply") == 0
    assert "ada.md.retired" in said(capsys)
    assert "ada.md" not in vault(root) and "ada.md.retired" in vault(root)


def test_the_end_of_the_undo_copies_is_told(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta

    monkeypatch.setenv("ATHENAEUM_UNDO_WINDOW_DAYS", "3")
    capsys.readouterr()
    assert retire(root, ADA, "--apply") == 0
    days = {(datetime.now() + timedelta(days=3, minutes=m)).date().isoformat() for m in (-9, 0)}
    text = said(capsys)
    assert any(day in text for day in days)


def test_a_private_place_the_caller_may_not_read_is_not_told(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import retire_targets

    real = retire_targets.target_access

    def access(path: Path, *rest: Any) -> tuple[str, str | None]:
        hidden = (retire_targets.ACCESS_HIDDEN, None)
        return hidden if "vault" in Path(path).parts else real(path, *rest)

    monkeypatch.setattr(retire_targets, "target_access", access)
    capsys.readouterr()
    assert retire(root, ADA) == 2
    assert "contact files" not in said(capsys)
    assert retire(root, f"contact:{ADA}", "--force-retire") == 1
    assert "unknown" in said(capsys)


def test_a_list_that_fails_does_not_change_how_the_command_ends(
    root: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "vault" / "x.md.retired").write_bytes(b"\xff\xfe")
    capsys.readouterr()
    assert retire(root, ADA) == 2
    assert "x.md.retired (cannot be read" in said(capsys)

    def fails(*_: Any, **__: Any) -> None:
        raise PermissionError("x")

    monkeypatch.setattr("athenaeum.retire_targets.what_stays", fails)
    assert retire(root, ADA, "--apply") == 0
    assert "could not be listed" in said(capsys)
