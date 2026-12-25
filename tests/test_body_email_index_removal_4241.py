# SPDX-License-Identifier: Apache-2.0
"""A removed person leaves both body-address index files at once (athenaeum#4241)."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from athenaeum._cmd_index import cmd_registry
from athenaeum.cli import main
from athenaeum.decay_sweep import archive_via_two_commit_git_rm
from athenaeum.erasure import erase_pages_and_commit
from athenaeum.registry import body_email_index_state, lookup_body_email, prune_body_email_index
from athenaeum.retire_targets import RetirePlan, apply_plan
from athenaeum.storage import facade_for, local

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


def test_an_unreadable_index_file_is_dropped(root: Path) -> None:
    state = body_email_index_state(root / "wiki")
    state.path.write_text(f"not json {GONE}", encoding="utf-8")
    prune_body_email_index(root / "wiki")
    assert not state.path.exists()


def test_a_record_only_retirement_prunes_a_page_deleted_by_hand(root: Path) -> None:
    (root / "wiki" / NAME).unlink()
    apply_plan(facade_for(root), RetirePlan(), reason="asked", cache_dir=root / "cache")
    _assert_gone(root)
