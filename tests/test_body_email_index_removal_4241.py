# SPDX-License-Identifier: Apache-2.0
"""A removed person leaves both body-address index files at once (athenaeum#4241)."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from athenaeum import erasure, registry
from athenaeum._cmd_index import cmd_registry
from athenaeum.cli import main
from athenaeum.decay_sweep import archive_via_two_commit_git_rm
from athenaeum.erasure import erase_pages_and_commit
from athenaeum.registry import (
    body_email_index_needs_build,
    body_email_index_state,
    lookup_body_email,
    prune_body_email_index,
    upgrade_body_email_index,
)
from athenaeum.retire_targets import RetirePlan, apply_plan
from athenaeum.storage import facade_for, local
from tests import test_storage_move_type as move_type
from tests.test_storage_migrate_pii import _DECLARED_YAML, _write_name_email_page

kb = move_type.kb  # the fixture of the move-type tests
ADDRESS = "shared@example.org"
GONE, KEPT = "aaaa0001", "bbbb0002"
NAME = f"{GONE}-jane-roe.md"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    wiki = tmp_path / "kb" / "wiki"
    wiki.mkdir(parents=True)
    for uid, name in ((GONE, NAME), (KEPT, f"{KEPT}-other.md")):
        (wiki / name).write_text(
            f"---\nuid: {uid}\nname: {uid}\ntype: person\n---\n\nWrite to {ADDRESS}.\n",
            encoding="utf-8",
        )
    root = tmp_path / "kb"
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "seed"]):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
            cwd=root,
            check=True,
        )
    assert cmd_registry(argparse.Namespace(path=root, out=None, stdout=False)) == 0
    old = local.state("body_email_index_unkeyed").path
    old.write_text(
        f'{{"version": 1, "addresses": {{"h": [["{GONE}", "{NAME}"]]}}}}', encoding="utf-8"
    )
    return root


def _assert_gone(root: Path) -> None:
    for path in (
        body_email_index_state(root / "wiki").path,
        local.state("body_email_index_unkeyed").path,
    ):
        text = path.read_text(encoding="utf-8")
        assert GONE not in text and NAME not in text
    assert lookup_body_email(facade_for(root), ADDRESS) == [KEPT]


def test_page_erasure(root: Path) -> None:
    erase_pages_and_commit(root, [(root / "wiki" / NAME, GONE)])
    _assert_gone(root)


def test_the_archive_the_retire_and_decay_passes_share(root: Path) -> None:
    result = archive_via_two_commit_git_rm(
        facade_for(root), [f"wiki/{NAME}"], snapshot_message="s", archive_message="a"
    )
    assert not result.errors
    _assert_gone(root)


def test_the_retire_command(root: Path) -> None:
    code = main(["retire", "--uids", GONE, "--path", str(root), "--reason", "asked", "--apply"])
    assert code == 0
    _assert_gone(root)


def test_a_page_already_gone_is_pruned(root: Path) -> None:
    (root / "wiki" / NAME).unlink()
    prune_body_email_index(root / "wiki")
    _assert_gone(root)


def test_an_unreadable_index_file_is_emptied(root: Path) -> None:
    state = body_email_index_state(root / "wiki")
    state.path.write_text(f"not json {GONE}", encoding="utf-8")
    prune_body_email_index(root / "wiki")
    assert GONE not in state.path.read_text(encoding="utf-8")


def test_a_record_only_retirement_prunes_a_page_deleted_by_hand(root: Path) -> None:
    (root / "wiki" / NAME).unlink()
    apply_plan(facade_for(root), RetirePlan(), reason="asked", cache_dir=root / "cache")
    _assert_gone(root)


def _planted(root: Path, *names: str) -> Path:
    """An index file of *root* naming each of *names*."""
    state = body_email_index_state(root / "wiki")
    entries = [["u", name] for name in names]
    state.put({"version": 1, "addresses": {"h": entries}}, expect=local.ANY)
    return state.path


def test_migrate_pii_renaming_a_name_that_is_an_address(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  mapping:\n    pii: excluded\n" + _DECLARED_YAML, encoding="utf-8"
    )
    _write_name_email_page(
        root / "wiki", "jane.doe-at-acme.md", uid="c1", email="jane.doe@acme.example"
    )
    index = _planted(root, "jane.doe-at-acme.md")
    args = ["storage", "migrate-pii", "--path", str(root), "--all", "--apply"]
    assert main([*args, "--rename-name-email"]) == 0
    assert "jane.doe-at-acme" not in index.read_text(encoding="utf-8")


def test_entity_rename_with_a_new_file_name(root: Path) -> None:
    index = _planted(root, NAME)
    named = ["--uid", GONE, "--name", "New Name"]
    args = ["entity", "--path", str(root), "rename", *named, "--reslug", "--apply"]
    assert main(args) == 0
    assert NAME not in index.read_text(encoding="utf-8")


def test_moving_a_type_to_another_store(kb: Path) -> None:
    index = _planted(kb, "loaf.md")
    assert move_type._run(kb, "recipe", "--to", "recipes", "--apply") == 0
    assert "loaf.md" not in index.read_text(encoding="utf-8")


def test_an_erasure_that_stops_part_way_prunes_what_it_erased(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = erasure.erase_file

    def second_fails(path: Path) -> bool:
        if path.name != NAME:
            raise OSError("no")
        return real(path)

    monkeypatch.setattr(erasure, "erase_file", second_fails)
    pages = [(root / "wiki" / NAME, GONE), (root / "wiki" / f"{KEPT}-other.md", KEPT)]
    with pytest.raises(OSError):
        erase_pages_and_commit(root, pages)
    assert GONE not in body_email_index_state(root / "wiki").path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "damaged",
    [
        '{"version": 1, "addresses": {"h": [["u", {"a": 1}]]}}',
        '{"version": 1, "addresses": {"h": 7}}',
        '{"version": 1, "addresses": {"h": [{}]}}',
        "[" * 100_000,
        "not json",
    ],
    ids=["entry-object", "not-a-list", "empty-object", "deep", "not-json"],
)
def test_a_damaged_index_stops_no_removal_and_is_rebuilt(root: Path, damaged: str) -> None:
    state = body_email_index_state(root / "wiki")
    state.path.write_text(damaged, encoding="utf-8")
    local.state("body_email_index_unkeyed").path.unlink()
    erase_pages_and_commit(root, [(root / "wiki" / NAME, GONE)])
    assert not (root / "wiki" / NAME).exists()
    assert NAME not in state.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("damaged", ["[" * 100_000, "not json"], ids=["deep", "not-json"])
def test_an_emptied_index_is_rebuilt_without_an_old_shared_file(root: Path, damaged: str) -> None:
    state = body_email_index_state(root / "wiki")
    state.path.write_text(damaged, encoding="utf-8")
    local.state("body_email_index_unkeyed").path.unlink()
    erase_pages_and_commit(root, [(root / "wiki" / NAME, GONE)])
    assert body_email_index_needs_build(root / "wiki")
    upgrade_body_email_index(facade_for(root), root / "wiki")
    assert lookup_body_email(facade_for(root), ADDRESS) == [KEPT]


def test_the_old_shared_file_is_emptied_even_if_this_roots_index_fails(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(state: object) -> None:
        raise RuntimeError("injected")

    monkeypatch.setattr(registry, "_stored_addresses", broken)
    prune_body_email_index(root / "wiki")
    old = local.state("body_email_index_unkeyed").path.read_text(encoding="utf-8")
    assert NAME not in old


@pytest.mark.parametrize(
    ("damaged", "said"),
    [
        ('{"version": 1, "addresses": {"h": 5}}', "0 address(es) remain"),
        ("not json", "could not be read and was emptied"),
    ],
    ids=["malformed-entries", "not-json"],
)
def test_registry_with_a_refused_page_over_a_damaged_index(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damaged: str,
    said: str,
) -> None:
    body_email_index_state(root / "wiki").path.write_text(damaged, encoding="utf-8")
    real = registry._top_level_pages

    def refusing(store: object, refused: list[str] | None = None) -> list[tuple[str, str]]:
        if refused is None:
            return real(store)
        refused.append(NAME)
        return []

    monkeypatch.setattr(registry, "_top_level_pages", refusing)
    capsys.readouterr()
    assert cmd_registry(argparse.Namespace(path=root, out=None, stdout=False)) == 0
    assert said in capsys.readouterr().err
    old = local.state("body_email_index_unkeyed").path.read_text(encoding="utf-8")
    assert NAME not in old
