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
    BOB,
    BOBS,
    HERS,
    HIS,
    JOE,
    PAGES,
    SHARED,
    record,
    unfold,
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


def after_heading(text: str) -> str:
    return text.split("contact files that", 1)[-1] if "contact files that" in text else ""


@pytest.mark.parametrize("who", [ADA, JOE])
@pytest.mark.parametrize("empty", [False, True], ids=["away", "empty"])
def test_a_private_folder_that_is_away_stops_the_page(
    root: Path, capsys: pytest.CaptureFixture[str], empty: bool, who: str
) -> None:
    (root / "vault").rename(root / "elsewhere")
    if empty:
        (root / "vault").mkdir()
    for apply in ([], ["--apply"]):
        capsys.readouterr()
        assert retire(root, who, *apply) == 1
        text = said(capsys)
        assert str(root / "vault") in text and "--force-retire" in text
        assert "nothing retired" in text
    assert (root / "wiki" / PAGES[who]).exists()
    for apply, code in ((["--force-retire"], 2), (["--force-retire", "--apply"], 0)):
        capsys.readouterr()
        assert retire(root, who, *apply) == code
        assert "not known: the private folder" in after_heading(said(capsys))
    assert not (root / "wiki" / PAGES[who]).exists()
    assert (root / "vault").exists() == empty
    assert not empty or not list((root / "vault").iterdir())
    if has_git(root):
        assert "folder of the contact records away" in git(root, "log", "--format=%B")


def test_a_reversible_retirement_says_that_the_folder_is_away(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "vault").rename(root / "elsewhere")
    capsys.readouterr()
    assert retire(root, ADA, "--mode", "tombstone", "--apply") == 0
    assert "not known: the private folder" in after_heading(said(capsys))


def test_a_contact_record_in_a_folder_that_is_away_is_not_unknown(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "vault").rename(root / "elsewhere")
    capsys.readouterr()
    assert retire(root, f"contact:{ADA}", "--force-retire") == 1
    assert "is not there" in said(capsys)


def test_a_folder_that_is_away_does_not_matter_to_other_pages(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (root / "vault").rename(root / "elsewhere")
    (root / "wiki" / "cccc0001-moss.md").write_text(page("cccc0001", "concept", "Moss"))
    capsys.readouterr()
    assert retire(root, "cccc0001") == 2
    assert not after_heading(said(capsys))


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (f"{BOB}.md", "---\nuid: [\n---\n"),
        (f"{BOB}.md.retired", "---\nuid: [\n---\n"),
        ("b.md.retired", "---\nuid: [\n---\n"),
        (f"{BOB}.md", f"---\npii: true\nemails:\n- {BOBS}\n---\n"),
        (f"{BOB}-bob-green.md.retired", f"---\npii: true\nemails:\n- {BOBS}\n---\n"),
    ],
    ids=["broken", "broken-retired", "broken-unnamed", "no-uid", "no-uid-retired"],
)
def test_a_file_that_does_not_say_whose_it_is_is_named(
    root: Path, capsys: pytest.CaptureFixture[str], name: str, text: str
) -> None:
    (root / "wiki" / PAGES[BOB]).write_text(page(BOB, "person", "Bob Green"))
    (root / "vault" / name).write_text(text)
    for apply, code in (([], 2), (["--apply"], 0)):
        capsys.readouterr()
        assert retire(root, BOB, *apply) == code
        assert name in after_heading(said(capsys))


def test_a_second_private_folder_is_looked_into(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = copy.deepcopy(MAPPED)
    adapters = config["storage"]["adapters"]
    adapters["people"] = {**adapters["vault"], "surface_root": "people"}
    config["storage"]["routes"][0]["to"] = ["people"]
    root = seed(tmp_path / "k", config, pages={PAGES[ADA]: page(ADA, "person", "Ada Quill")})
    for folder in ("vault", "people"):
        (root / folder).mkdir(exist_ok=True)
    record(root, "ada.md", ADA, emails=[HERS])
    (root / "vault" / "ada.md").rename(root / "people" / "ada.md")
    for apply, code in (([], 2), (["--apply"], 0)):
        (root / "people").rename(root / "elsewhere")
        assert retire(root, ADA, *apply) == 1
        (root / "elsewhere").rename(root / "people")
        capsys.readouterr()
        assert retire(root, ADA, *apply) == code
        assert "people:ada.md\n" in after_heading(said(capsys))
    assert (root / "people" / "ada.md").exists()


def test_it_says_committed_only_where_there_is_a_history(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert retire(root, ADA, "--apply") == 0
    text = said(capsys)
    assert ("committed" in text) == ("git show" in text) == has_git(root)
    assert ("has no git history" in text) != has_git(root)


def test_the_dry_run_names_what_the_run_leaves(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record(root, "ada.md", ADA, emails=[HERS])
    record(root, "ada-work.md", ADA, emails=[SHARED])
    told = []
    for apply, code in (([], 2), (["--apply"], 0)):
        capsys.readouterr()
        assert retire(root, ADA, *apply) == code
        text = after_heading(said(capsys))
        assert "at least" in text
        told.append({word for word in text.split() if ".md" in word})
    assert told[0] == told[1] == set(vault(root))


def test_the_others_are_the_same_before_and_after_a_forced_removal(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not has_git(root):
        pytest.skip("contact records are retired on git only")
    record(root, "joe-work.md", JOE, emails=[BOBS])  # nothing of hers
    for apply, code in (([], 2), (["--apply"], 0)):
        capsys.readouterr()
        assert retire(root, f"contact:{ADA}", "--force-retire", *apply) == code
        text = after_heading(said(capsys))
        assert "joe.md" in text and "joe-work.md" not in text


def test_copies_of_another_record_with_an_address_of_this_person_count(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import re

    from athenaeum.config_core import resolve_cache_dir

    assert unfold(root, ADA) == 0
    capsys.readouterr()
    assert retire(root, ADA, "--apply") == 0
    found = re.search(r"at least (\d+) undo copies", said(capsys))
    copies = [path.read_bytes() for path in (resolve_cache_dir() / "undo").glob("*.undo")]
    assert found and int(found[1]) >= sum(HERS.encode() in data for data in copies) > 0


def test_a_forced_dry_run_names_the_put_away_files_and_warns(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not has_git(root):
        pytest.skip("contact records are retired on git only")
    record(root, "ada.md", ADA, emails=[HERS])
    for more, goes in (([], False), (["--force-retire"], True)):
        (root / "wiki" / PAGES[ADA]).unlink(missing_ok=True)
        capsys.readouterr()
        assert retire(root, f"contact:{ADA}", *more) == 2
        before, _, after = said(capsys).partition("contact files that")
        assert ("ada.md.retired" in before and "unfold" in before) == goes
        assert ("ada.md.retired" in after) != goes


@pytest.mark.parametrize("live", [True, False])
def test_the_commit_says_what_was_forced(root: Path, live: bool) -> None:
    if not has_git(root):
        pytest.skip("contact records are retired on git only")
    if live:
        record(root, "ada.md", ADA, emails=[HERS])
        (root / "wiki" / PAGES[ADA]).write_text(page(ADA, "person", "Ada Quill"))
    assert retire(root, f"contact:{ADA}", "--force-retire", "--apply") == 0
    text = git(root, "log", "-1", "--format=%B")
    assert ("only contact records of a live page" in text) == live
    assert "put away before" in text and "ada.md" not in text
