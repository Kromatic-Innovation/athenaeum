# SPDX-License-Identifier: Apache-2.0
"""A removed person leaves both body-address index files at once (athenaeum#4241)."""

from __future__ import annotations

import argparse
import contextlib
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum import decay_sweep, erasure, merge_resolution, page_recompile_undo, registry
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
from athenaeum.tombstone_repair import repair_tombstone_pairs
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
    before = {p.name for p in (root / "wiki").glob("*.md")}
    # It is the same page, so the address in its text is nothing new (athenaeum#4000).
    assert main(args) == 0
    assert NAME not in index.read_text(encoding="utf-8")
    (new,) = {p.name for p in (root / "wiki").glob("*.md")} - before
    assert not (root / "wiki" / NAME).exists()
    assert ADDRESS in (root / "wiki" / new).read_text(encoding="utf-8")
    assert ADDRESS.partition("@")[0] not in new and new.endswith("new-name.md")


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


def test_a_failed_erasure_names_only_the_pages_that_are_gone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = erasure.erase_file

    def removed_then_fails(path: Path) -> bool:
        real(path)
        raise OSError("no")

    named: list[str] = []
    monkeypatch.setattr(erasure, "erase_file", removed_then_fails)
    monkeypatch.setattr(
        "athenaeum.registry.prune_body_email_index", lambda wiki, removed: named.extend(removed)
    )
    pages = [(root / "wiki" / NAME, GONE), (root / "wiki" / f"{KEPT}-other.md", KEPT)]
    with pytest.raises(OSError):
        erase_pages_and_commit(root, pages)
    assert named == [NAME]  # its file is gone; the page still there is not named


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


@pytest.mark.parametrize("name", ["a\x00b.md", "n" * 5000 + ".md"], ids=["nul", "too-long"])
def test_a_file_name_that_cannot_be_checked_is_dropped(root: Path, name: str) -> None:
    index = _planted(root, name, f"{KEPT}-other.md")
    assert prune_body_email_index(root / "wiki") == 1
    assert f"{KEPT}-other.md" in index.read_text(encoding="utf-8")


def test_the_error_line_names_the_type_and_never_the_text(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(state: object) -> None:
        raise RuntimeError(f"could not rewrite {NAME}")

    monkeypatch.setattr(registry, "_stored_addresses", broken)
    prune_body_email_index(root / "wiki")
    (said,) = [m for m in caplog.messages if "body-address index" in m]
    assert "RuntimeError" in said and NAME not in said


def test_a_failing_old_shared_file_does_not_stop_a_removal(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = local.State.put
    old = local.state("body_email_index_unkeyed").path

    def refusing(self: local.State, value: object, **kwargs: object) -> object:
        if self.path == old:
            raise RuntimeError("no")
        return real(self, value, **kwargs)

    monkeypatch.setattr(local.State, "put", refusing)
    erase_pages_and_commit(root, [(root / "wiki" / NAME, GONE)])
    assert not (root / "wiki" / NAME).exists()


def test_emptying_a_damaged_index_clears_the_retry_wait(root: Path) -> None:
    retry = registry.body_email_retry_state(root / "wiki")
    retry.put({"at": registry.now_epoch()}, expect=local.ANY)
    body_email_index_state(root / "wiki").path.write_text("not json", encoding="utf-8")
    prune_body_email_index(root / "wiki")
    assert not retry.path.exists()


def test_a_failed_archive_still_prunes_what_it_removed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = decay_sweep.dir_view

    def second_delete_fails(path: Path) -> SimpleNamespace:
        door = real(path).files

        def delete(name: str, **kwargs: object) -> object:
            if name.endswith("other.md"):
                raise OSError("no")
            return door.delete(name, **kwargs)

        return SimpleNamespace(files=SimpleNamespace(delete=delete))

    monkeypatch.setattr(decay_sweep, "dir_view", second_delete_fails)
    result = archive_via_two_commit_git_rm(
        facade_for(root),
        [f"wiki/{NAME}", f"wiki/{KEPT}-other.md"],
        snapshot_message="s",
        archive_message="a",
    )
    assert result.errors
    text = body_email_index_state(root / "wiki").path.read_text(encoding="utf-8")
    assert NAME not in text


def _count_prunes(monkeypatch: pytest.MonkeyPatch, calls: list[Path]) -> None:
    def counted(wiki: Path, removed: object = ()) -> None:
        calls.append(wiki)

    monkeypatch.setattr(registry, "prune_body_email_index", counted)


@pytest.mark.parametrize("apply", [True, False], ids=["apply", "dry-run"])
def test_the_tombstone_pair_repair_prunes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apply: bool
) -> None:
    calls: list[Path] = []
    _count_prunes(monkeypatch, calls)
    wiki = tmp_path / "kb" / "wiki"
    wiki.mkdir(parents=True)
    for uid in ("aaaa0001", "cccc0003"):
        for name in (f"{uid}-x.md", f"x-{uid}.md"):
            (wiki / name).write_text(
                f"---\nuid: {uid}\nname: x\ntype: person\nstatus: tombstoned\n"
                "folded_into: elsewhere\n---\n\nbody\n",
                encoding="utf-8",
            )
    report = repair_tombstone_pairs(facade_for(tmp_path / "kb"), apply=apply)
    assert len(calls) == (1 if apply and report.removed else 0)


def test_a_batch_rename_prunes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  mapping:\n    pii: excluded\n" + _DECLARED_YAML, encoding="utf-8"
    )
    for name, uid in (("jane.doe", "c1"), ("john.roe", "c2")):
        _write_name_email_page(
            root / "wiki", f"{name}-at-acme.md", uid=uid, email=f"{name}@acme.example"
        )
    calls: list[Path] = []
    _count_prunes(monkeypatch, calls)
    args = ["storage", "migrate-pii", "--path", str(root), "--all", "--apply"]
    assert main([*args, "--rename-name-email"]) == 0
    assert len(calls) == 1


def _away(wiki: Path, how: str) -> Callable[[], None]:
    """Make *wiki* briefly unusable; returns what brings it back."""
    aside = wiki.with_name("wiki-aside")
    if how in ("missing", "empty"):
        wiki.rename(aside)
        if how == "empty":
            wiki.mkdir()

        def back() -> None:
            if how == "empty":
                wiki.rmdir()
            aside.rename(wiki)

        return back
    pages = [wiki] if how != "one-unreadable" else [wiki / NAME]
    mode = {"mode-000": 0, "mode-400": 0o400, "one-unreadable": 0}[how]
    before = [p.stat().st_mode for p in pages]
    for p in pages:
        p.chmod(mode)

    def restore() -> None:
        for p, was in zip(pages, before):
            p.chmod(was)

    return restore


@pytest.mark.parametrize("how", ["missing", "empty", "mode-000", "mode-400", "one-unreadable"])
def test_a_wiki_that_is_briefly_away_loses_nobody(root: Path, how: str) -> None:
    index = body_email_index_state(root / "wiki").path
    back = _away(root / "wiki", how)
    try:
        prune_body_email_index(root / "wiki")
        kept = index.read_text(encoding="utf-8")
    finally:
        back()
    assert NAME in kept and f"{KEPT}-other.md" in kept
    assert lookup_body_email(facade_for(root), ADDRESS) == [GONE, KEPT]
    assert "addresses" in local.state("body_email_index_unkeyed").get().value


@pytest.mark.parametrize("how", ["missing", "empty", "mode-000", "mode-400"])
def test_a_named_removal_is_dropped_even_when_the_wiki_is_away(root: Path, how: str) -> None:
    index = body_email_index_state(root / "wiki").path
    back = _away(root / "wiki", how)
    try:
        prune_body_email_index(root / "wiki", [NAME])
        kept = index.read_text(encoding="utf-8")
    finally:
        back()
    assert NAME not in kept and f"{KEPT}-other.md" in kept


def test_removing_the_last_page_takes_its_entry(root: Path) -> None:
    (root / "wiki" / f"{KEPT}-other.md").unlink()
    erase_pages_and_commit(root, [(root / "wiki" / NAME, GONE)])
    assert NAME not in body_email_index_state(root / "wiki").path.read_text(encoding="utf-8")


@pytest.mark.parametrize("how", ["missing", "empty", "mode-000", "mode-400"])
def test_no_index_is_saved_from_a_wiki_that_shows_no_page(root: Path, how: str) -> None:
    state = body_email_index_state(root / "wiki")
    state.path.unlink()
    store = facade_for(root)
    back = _away(root / "wiki", how)
    try:
        upgrade_body_email_index(store, root / "wiki")
        lookup_body_email(store, ADDRESS)
        cmd_registry(argparse.Namespace(path=root, out=None, stdout=False))
        saved = state.path.exists()
    except OSError:
        saved = state.path.exists()
    finally:
        back()
    assert not saved
    assert lookup_body_email(facade_for(root), ADDRESS) == [GONE, KEPT]


def test_named_removals_drop_only_those_names(root: Path) -> None:
    index = _planted(root, NAME, "not-synced-yet.md")
    assert prune_body_email_index(root / "wiki", [NAME]) == 1
    assert "not-synced-yet.md" in index.read_text(encoding="utf-8")
    assert prune_body_email_index(root / "wiki", []) == 1
    assert "not-synced-yet.md" in index.read_text(encoding="utf-8")


def test_a_batch_rename_that_fails_part_way_still_drops_the_erased_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  mapping:\n    pii: excluded\n" + _DECLARED_YAML, encoding="utf-8"
    )
    old = "jane.doe-at-acme.md"
    _write_name_email_page(root / "wiki", old, uid="c1", email="jane.doe@acme.example")
    index = _planted(root, old)

    def broken(*args: object, **kwargs: object) -> int:
        raise RuntimeError("the link rewrite failed")

    monkeypatch.setattr(merge_resolution, "rewrite_inbound_wikilinks", broken)
    args = ["storage", "migrate-pii", "--path", str(root), "--all", "--apply"]
    with contextlib.suppress(RuntimeError):
        main([*args, "--rename-name-email"])
    assert not (root / "wiki" / old).exists()
    assert old not in index.read_text(encoding="utf-8")


def test_an_undo_delete_that_fails_keeps_the_entry(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _planted(root, NAME)

    def refuse(path: Path, *, expect: str) -> bool:
        raise OSError("no")

    monkeypatch.setattr(page_recompile_undo, "_delete_page", refuse)
    computed = page_recompile_undo.ComputedUndo(
        deletions=(page_recompile_undo.PageDeletion(uid=GONE, path=root / "wiki" / NAME),)
    )
    page_recompile_undo._write_undo_pages(computed, {})
    assert NAME in index.read_text(encoding="utf-8")


def test_registry_over_an_unreadable_wiki_says_earlier_entries_remain(
    root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for page in (root / "wiki").glob("*.md"):
        page.unlink()
    capsys.readouterr()
    assert cmd_registry(argparse.Namespace(path=root, out=None, stdout=False)) == 0
    assert "entries from the earlier index remain" in capsys.readouterr().err
