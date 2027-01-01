# SPDX-License-Identifier: Apache-2.0
"""`athenaeum retire` says which contact files of a person stay (athenaeum#4570).

Every person, organisation and address here is invented."""

from __future__ import annotations

import copy
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from tests.privacy_support import MAPPED, UNMAPPED, page, seed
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
NO_FOLDER = "If you had one, for example on another disk, bring it back first"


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
    assert [path.name for path in root.glob("vault/*")] == []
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
    (root / "people").rename(root / "elsewhere")
    capsys.readouterr()
    assert retire(root, ADA) == 2
    assert NO_FOLDER in (text := said(capsys)) and str(root / "people") in text
    (root / "elsewhere").rename(root / "people")
    for apply, code in (([], 2), (["--apply"], 0)):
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


MOSS = "cccc0001"


def small_store(tmp_path: Path, config: dict[str, Any], *, history: bool) -> Path:
    """Two plain pages, and never a contact detail."""
    config = copy.deepcopy(config)
    if history:
        del config["storage"]["history"]
    pages = {PAGES[ADA]: page(ADA, "person", "Ada"), "cccc0001-moss.md": page(MOSS, "concept", "M")}
    root = seed(tmp_path / "small", config, pages=pages)
    if history:
        git(root, "init", "-q")
        git(root, "config", "user.name", "t")
        git(root, "config", "user.email", "t@example.com")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "start")
    return root


@pytest.mark.parametrize("history", [True, False], ids=["git", "no-history"])
@pytest.mark.parametrize("empty", [False, True], ids=["no-folder", "empty-folder"])
@pytest.mark.parametrize("config", [UNMAPPED, MAPPED], ids=["default", "mapped"])
def test_a_store_that_never_had_a_contact_detail_retires_as_before(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    config: dict[str, Any],
    history: bool,
    empty: bool,
) -> None:
    root = small_store(tmp_path, config, history=history)
    if empty:
        (root / "vault").mkdir()
    for who in (ADA, MOSS):
        for apply, code in (([], 2), (["--apply"], 0)):
            capsys.readouterr()
            assert retire(root, who, *apply) == code
            text = said(capsys)
            assert text.count(NO_FOLDER) == (config is MAPPED and who == ADA)
            assert "contact files" not in text and "ERR" not in text
    assert [p.name for p in (root / "wiki").glob("[ac]*.md")] == []
    assert (root / "vault").exists() == empty


def test_a_contact_record_of_a_store_that_never_had_one_is_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = small_store(tmp_path, MAPPED, history=False)
    assert retire(root, f"contact:{ADA}") == 1
    text = said(capsys)
    assert "unknown" in text and "is not there" not in text


def _outside(root: Path) -> None:
    config = (root / "athenaeum.yaml").read_text()
    away = root.parent / "drive"
    (root / "athenaeum.yaml").write_text(config.replace("root: vault", f"root: {away}"))


def _link(root: Path) -> None:
    (root / "vault").symlink_to(root.parent / "drive")


def _in_git(root: Path) -> None:
    (root / "vault").mkdir()
    record(root, "bob.md", BOB, emails=[BOBS])
    git(root, "add", "-A")
    git(root, "commit", "-qm", "a record")
    git(root, "rm", "-rqf", "--cached", "vault")
    git(root, "commit", "-qm", "not any more")
    (root / "vault").rename(root.parent / "drive")


def _in_the_index(root: Path) -> None:
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.contact_index_cache import load_contact_index

    (root / "vault").mkdir()
    record(root, "bob.md", BOB, emails=[BOBS])
    load_contact_index(root / "vault", resolve_cache_dir())
    (root / "vault").rename(root.parent / "drive")


def _in_the_undo_area(root: Path) -> None:
    from athenaeum.config_core import resolve_cache_dir
    from athenaeum.storage import undo_copies_below

    (root / "vault").mkdir()
    record(root, "bob.md", BOB, emails=[BOBS])
    (root / "wiki" / PAGES[BOB]).write_text(page(BOB, "person", "Bob Green"))
    assert retire(root, BOB, "--apply") == 0
    assert list(undo_copies_below(root / "vault", cache_dir=resolve_cache_dir()))
    (root / "vault").rename(root.parent / "drive")


def _on_the_page(root: Path) -> None:
    from athenaeum.storage_migrate import INLINE_REDACTION_MARKER

    with (root / "wiki" / PAGES[ADA]).open("a") as text:
        text.write(f"Write to {INLINE_REDACTION_MARKER}.\n")


@pytest.mark.parametrize(
    ("trace", "why"),
    [
        (_outside, "settings name"),
        (_link, "a link leads"),
        (_in_git, "git history"),
        (_in_the_index, "contact index"),
        (_in_the_undo_area, "undo copies"),
        (_on_the_page, "the page says"),
    ],
)
@pytest.mark.parametrize("empty", [False, True], ids=["away", "empty"])
def test_a_trace_of_the_folder_stops_the_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], trace: Any, why: str, empty: bool
) -> None:
    root = small_store(tmp_path, MAPPED, history=trace is _in_git)

    trace(root)
    if empty:  # a disk that is not mounted often leaves an empty folder
        folder = tmp_path / "drive" if trace in (_outside, _link) else root / "vault"
        folder.mkdir()
    capsys.readouterr()
    assert retire(root, ADA, "--apply") == 1
    text = capsys.readouterr().err
    assert ("is empty" if empty else "is not there") in text
    assert why in text and "--force-retire" in text
    assert (root / "wiki" / PAGES[ADA]).exists()


def test_a_pointer_to_another_private_place_is_no_trace(tmp_path: Path) -> None:
    from athenaeum.storage.markers import discard_marker, pointer_text

    root = small_store(tmp_path, MAPPED, history=False)
    with (root / "wiki" / PAGES[ADA]).open("a") as text:
        text.write(f"{pointer_text('health', 'a' * 32)} {discard_marker('health')}\n")
    assert retire(root, ADA) == 2


def test_it_warns_when_the_record_that_others_were_folded_into_goes(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not has_git(root):
        pytest.skip("contact records are retired on git only")
    capsys.readouterr()
    assert retire(root, f"contact:{JOE}", "--force-retire") == 2
    assert "folded into one that goes" in said(capsys)
    record(root, "bob.md", BOB, emails=[BOBS])
    (root / "wiki" / PAGES[BOB]).write_text(page(BOB, "person", "Bob Green"))
    assert retire(root, f"contact:{BOB}", "--force-retire") == 2
    assert "folded into one that goes" not in said(capsys)


def test_a_history_that_is_cut_off_is_a_sign(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    whole = small_store(tmp_path, MAPPED, history=True)
    (whole / "raw" / "x").write_text("x")
    git(whole, "add", "-A")
    git(whole, "commit", "-qm", "more")
    root = tmp_path / "cut"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{whole}", str(root))
    capsys.readouterr()
    assert retire(root, ADA) == 1
    refusal = said(capsys)
    assert "history here is cut off" in refusal
    assert "you removed them yourself, --force-retire is right" in " ".join(refusal.split())


def test_the_history_is_asked_last_and_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import contact_records_left

    real, asked = contact_records_left.history_sign, []

    def counted(*where: Path) -> str:
        asked.append(where)
        return real(*where)

    monkeypatch.setattr(contact_records_left, "history_sign", counted)
    root = small_store(tmp_path, MAPPED, history=True)
    assert retire(root, MOSS) == 2
    assert asked == []  # not about a page of this kind
    assert retire(root, ADA, MOSS) == 2
    assert len(asked) == 1
    _on_the_page(root)
    assert retire(root, ADA) == 1
    assert len(asked) == 1


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads all")
@pytest.mark.parametrize("name", ["vault", "vault/joe.md"])
def test_a_private_folder_that_is_closed_is_told_in_one_line(
    root: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    closed = root / name
    mode = closed.stat().st_mode
    capsys.readouterr()
    closed.chmod(0)
    try:
        code = retire(root, ADA, "--apply")
    finally:
        closed.chmod(mode)
    text = said(capsys)
    assert code == 1 and "ermission denied" in text and "nothing retired" in text
    assert text.count("ERR") == 1
    assert (root / "wiki" / PAGES[ADA]).exists()
