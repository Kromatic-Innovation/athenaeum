# SPDX-License-Identifier: Apache-2.0
"""The attribution files stay private: where they are kept, moved from and committed.

The attribution files (the hash key, the parked values, the log, the memo, the observe
reports and their acknowledgements) belong in a private location. These tests run the
real ``park_suspect`` and the real run snapshot against real git repositories.

Synthetic fixtures only: every address uses ``example.org``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, doctor, pii, pii_attribution, storage
from athenaeum.models import render_frontmatter
from athenaeum.storage import attribution_files as place_module
from athenaeum.storage import facade_for, keep_local, load_config, open_history_store
from athenaeum.storage.attribution_files import ATTRIBUTION_LEDGERS
from athenaeum.storage.backends import git as git_backend
from tests.privacy_support import suspect_value

VALUE = "unusual.parked.value@example.org"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def _committed_paths(repo: Path) -> set[str]:
    """Every path any commit on any ref ever held."""
    out = _git(repo, "log", "--all", "-m", "--name-only", "--format=")
    return {line for line in out.splitlines() if line}


def _in_history(repo: Path, needle: str) -> bool:
    """Whether some commit on some ref added or removed *needle*."""
    return bool(_git(repo, "log", "--all", "--format=%H", f"-S{needle}").strip())


def _knowledge(tmp_path: Path, config: str = "") -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "wiki" / "uid-dana-dana-example.md").write_text(
        render_frontmatter({"uid": "uid-dana", "name": "Dana Example", "type": "person"}) + "\n",
        encoding="utf-8",
    )
    (root / "athenaeum.yaml").write_text(config, encoding="utf-8")
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.org")
    return root


def _context(root: Path, config: Any = "loaded") -> pii_attribution.AttributionContext:
    cfg = load_config(root) if config == "loaded" else config
    return pii_attribution.build_attribution_context(facade_for(root), cfg)


def _park(context: pii_attribution.AttributionContext, value: str = VALUE) -> Path:
    verdict = pii_attribution.AttributionVerdict(
        disposition=pii_attribution.DISPOSITION_SUSPECT,
        checks=(pii_attribution.CheckEvidence(check_id=pii_attribution.CHECK_D3_NOT_A_PERSON),),
        candidates=(),
        value_key=pii_attribution.value_key_for(context, value),
    )
    return pii_attribution.park_suspect(
        context,
        value,
        verdict,
        target_uid="uid-dana",
        target_name="Dana Example",
        writer=pii_attribution.WRITER_OBSERVED_CONTACT,
        source_ref="raw/note.md",
        shadow=True,
    )


def _cards(root: Path) -> list[Path]:
    return [p for p in (root / "excluded" / "sensitivity").rglob("*") if p.is_file()]


def _settings_changed(root: Path) -> None:
    """What a run does before it commits, after the settings chose another place."""
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")


def _snapshot(root: Path, label: str = "athenaeum run") -> str | None:
    """The commit a run makes: the same call ``athenaeum.librarian`` makes."""
    return open_history_store(load_config(root), root).snapshot(label)


def _key(folder: Path) -> str:
    return (folder / "_attribution" / "_key").read_text(encoding="utf-8").strip()


MAPPED = "storage:\n  mapping:\n    pii: excluded\n"
VAULT = """\
storage:
  adapters:
    vault:
      backing_store: markdown
      surface_root: vault
      corpus_policy: {embedded: false, recallable: false, merge_eligible: false}
  mapping:
    pii: vault
"""
OLD_KEY = "ab" * 32
#: Every file the attribution code writes, as an earlier version left it in ``wiki/``.
LEDGER_ROW = '{"v":1,"value_key":"k-old"}\n'


def _leave_old_files(root: Path, *, key: str = OLD_KEY) -> str:
    """Attribution files in ``wiki/`` as an earlier version wrote them; the suspect id."""
    value_key = pii_attribution._hmac_value_key(bytes.fromhex(key), VALUE)
    suspect_id = pii_attribution.suspect_id_for(value_key, "uid-dana")
    folder = root / "wiki" / "_attribution"
    (folder / "suspects").mkdir(parents=True)
    (folder / "_key").write_text(key + "\n", encoding="utf-8")
    meta = {
        "value": VALUE,
        "value_key": value_key,
        "target_uid": "uid-dana",
        "disposition": "suspect",
        "checks": [pii_attribution.CHECK_D3_NOT_A_PERSON],
        "shadow": True,
    }
    (folder / "suspects" / f"{suspect_id}.md").write_text(
        render_frontmatter(meta) + "\nbody\n", encoding="utf-8"
    )
    for name in ATTRIBUTION_LEDGERS:
        (root / "wiki" / name).write_text(LEDGER_ROW, encoding="utf-8")
    return suspect_id


def _tree(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }


def _attribution_in_wiki(root: Path) -> list[str]:
    return [name for name in _tree(root / "wiki") if name.startswith("_attribution")]


def test_an_unmapped_store_never_commits_a_parked_value_or_the_key(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    context = _context(root)
    parked = _park(context)

    assert _snapshot(root) is not None

    committed = _committed_paths(root)
    assert "wiki/uid-dana-dana-example.md" in committed
    assert not [p for p in committed if "_attribution" in p]
    assert not _in_history(root, VALUE)
    assert not _in_history(root, context.value_key_secret.hex())
    assert parked.is_file()



# -- which store, which place --------------------------------------------------


@pytest.mark.parametrize("config", [None, {}])
def test_a_mapped_store_keeps_one_key_when_the_caller_has_no_mapping(
    tmp_path: Path, config: Any
) -> None:
    root = _knowledge(tmp_path, VAULT)
    first = _context(root)
    second = _context(root, config)

    assert second.value_key_secret == first.value_key_secret
    assert _key(root / "vault") == first.value_key_secret.hex()
    assert _park(second).is_relative_to(root / "vault")
    assert not _attribution_in_wiki(root)
    assert not (root / "excluded" / "_attribution").exists()


def test_a_config_file_that_does_not_parse_makes_no_second_key(tmp_path: Path) -> None:
    """A broken file is not "no settings": nothing is written until it parses again."""
    root = _knowledge(tmp_path, VAULT)
    context = _context(root)
    in_use = context.value_key_secret
    store = facade_for(root)
    (root / "athenaeum.yaml").write_text("storage: [", encoding="utf-8")
    with pytest.raises(storage.StorageConfigError, match="line 1"):
        _context(root)
    with pytest.raises(storage.StorageConfigError, match="line 1"):
        pii_attribution.build_attribution_context(store, None)
    assert not _attribution_in_wiki(root)
    assert not (root / "excluded").exists()

    (root / "athenaeum.yaml").write_text(VAULT, encoding="utf-8")
    assert _context(root).value_key_secret == in_use


@pytest.mark.parametrize("mapping", ["", "storage:\n  mapping:\n    pii: wiki-markdown-embedded\n"])
def test_the_ledgers_are_private_too(tmp_path: Path, mapping: str) -> None:
    root = _knowledge(tmp_path, mapping)
    context = _context(root)
    pii_attribution.check_contact_attribution(
        VALUE,
        target_uid="uid-dana",
        target_name="Dana Example",
        target_type="person",
        source_ref=None,
        writer=pii_attribution.WRITER_LINT,
        context=context,
    )
    pii_attribution.append_attribution_observe_report(
        context.private_root,
        per_class_shadow_counts={},
        model_by_class={},
        prompt_sha256_by_class={},
    )
    assert not _attribution_in_wiki(root)
    assert (root / "excluded" / "_attribution_log.jsonl").is_file()


def test_the_unmapped_pii_class_itself_is_not_moved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Guards that refuse until ``pii`` is mapped must keep refusing."""
    root = _knowledge(tmp_path)
    store, config = facade_for(root), load_config(root)
    _context(root)
    assert not pii.is_pii_class_excluded(config)
    assert pii.contacts_surface_root(store, config) == root / "wiki"
    page = root / "wiki" / "uid-dana-dana-example.md"
    page.write_text(page.read_text() + "\nReach her at dana@example.org.\n", encoding="utf-8")
    argv = ["storage", "migrate-pii", "--page", str(page), "--path", str(root), "--apply"]
    assert cli.main(argv) == 1
    assert "not mapped to an excluded surface" in capsys.readouterr().err
    assert "dana@example.org" in page.read_text()


def test_a_folder_an_operator_names_is_left_alone(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    other = tmp_path / "other-surface"
    other.mkdir()
    place = storage.attribution_place(
        facade_for(root), load_config(root), surface_class="pii", given=other
    )
    assert place == other
    assert _tree(other) == {}
    assert _attribution_in_wiki(root)


# -- the move ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "home"), [("", "excluded"), (MAPPED, "excluded"), (VAULT, "vault")]
)
def test_old_files_move_and_the_old_key_stays_in_use(
    tmp_path: Path, config: str, home: str
) -> None:
    root = _knowledge(tmp_path, config)
    suspect_id = _leave_old_files(root)

    context = _context(root)

    assert context.value_key_secret.hex() == OLD_KEY
    assert not _attribution_in_wiki(root)
    assert not (root / "wiki" / "_attribution").exists()
    found = pii_attribution.read_suspect(root / home, suspect_id)
    assert found is not None and found.value == VALUE
    assert _park(context) == found.path
    for name in ATTRIBUTION_LEDGERS:
        assert (root / home / name).read_text() == LEDGER_ROW
    for name in _tree(root / home):
        if name.startswith("_attribution"):
            assert (root / home / name).stat().st_mode & 0o077 == 0


def test_two_keys_the_private_one_stays_and_the_other_is_kept_and_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _knowledge(tmp_path, MAPPED)
    private = _context(root)
    named_with_private = _park(private)
    suspect_id = _leave_old_files(root)

    with caplog.at_level("INFO"):
        context = _context(root)

    assert context.value_key_secret == private.value_key_secret
    kept = root / "excluded" / "_attribution" / "_key.from-wiki"
    assert kept.read_text().strip() == OLD_KEY
    for stem in (named_with_private.stem, suspect_id):
        found = pii_attribution.read_suspect(
            root / "excluded", stem, read=pii_attribution.suspect_value_reader(context)
        )
        assert found is not None and found.value == VALUE
    assert len(pii_attribution.iter_parked_suspects(root / "excluded")) == 2
    assert "_key.from-wiki" in caplog.text
    assert OLD_KEY not in caplog.text
    assert VALUE not in caplog.text and suspect_id not in caplog.text

    # A third key does not replace the second.
    _leave_old_files(root, key="cd" * 32)
    _context(root)
    assert kept.read_text().strip() == OLD_KEY
    third = root / "excluded" / "_attribution" / "_key.from-wiki-2"
    assert third.read_text().strip() == "cd" * 32


def test_a_parked_file_that_differs_is_kept_beside_the_other(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    suspect_id = _leave_old_files(root)
    _context(root)
    there = root / "excluded" / "_attribution" / "suspects" / f"{suspect_id}.md"
    there.write_text(there.read_text() + "edited\n", encoding="utf-8")
    edited = there.read_bytes()
    _leave_old_files(root)
    _context(root)
    assert there.read_bytes() == edited
    kept = pii_attribution.read_suspect(root / "excluded", f"{suspect_id}.from-wiki")
    assert kept is not None and kept.value == VALUE


def test_moving_twice_changes_nothing(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    _context(root)
    once = _tree(root / "excluded")
    _context(root)
    assert _tree(root / "excluded") == once

    # Restored from git, the same files are dropped rather than kept as differing ones.
    _leave_old_files(root)
    _context(root)
    assert _tree(root / "excluded") == once
    assert not _attribution_in_wiki(root)


class _Crash(BaseException):
    """Not an ``Exception``: nothing on the way may handle it, as for a killed process."""


@pytest.mark.parametrize("operation", ["copy", "erase"])
@pytest.mark.parametrize("nth", range(1, 7))
def test_a_crash_part_way_leaves_every_file_in_one_of_the_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, nth: int
) -> None:
    root = _knowledge(tmp_path)
    suspect_id = _leave_old_files(root)
    before = _tree(root / "wiki")
    calls = 0

    def crash_before(real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == nth:
                raise _Crash
            return real(*args, **kwargs)

        return call

    with monkeypatch.context() as patched:
        if operation == "erase":
            patched.setattr(place_module, "erase_file", crash_before(place_module.erase_file))
        else:
            patched.setattr(place_module, "_copy", crash_before(place_module._copy))
            patched.setattr(place_module, "_add_rows", crash_before(place_module._add_rows))
        with pytest.raises(_Crash):
            _context(root)

    left = {**_tree(root / "excluded"), **_tree(root / "wiki")}
    for name, data in before.items():
        assert left[name] == data
    roots = storage.attribution_roots_for_read(
        facade_for(root), load_config(root), surface_class="pii"
    )
    found = [pii_attribution.read_suspect(folder, suspect_id) for folder in roots]
    assert any(s is not None and s.value == VALUE for s in found)

    context = _context(root)
    assert context.value_key_secret.hex() == OLD_KEY
    assert not _attribution_in_wiki(root)
    for name in ATTRIBUTION_LEDGERS:
        assert (root / "excluded" / name).read_text() == LEDGER_ROW


def test_a_file_that_cannot_be_moved_stays_out_of_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise PermissionError("no")

    monkeypatch.setattr(place_module, "_copy", refuse)
    with pytest.raises(place_module.AttributionKeyError):
        _context(root)
    assert _snapshot(root) is not None
    assert not [p for p in _committed_paths(root) if "_attribution/" in p]
    assert "could not be moved" in caplog.text


def test_mapping_pii_later_takes_the_files_along(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    context = _context(root)
    parked = _park(context)
    (root / "athenaeum.yaml").write_text(VAULT, encoding="utf-8")
    moved = _context(root)
    assert moved.value_key_secret == context.value_key_secret
    assert pii_attribution.read_suspect(root / "vault", parked.stem) is not None
    assert not (root / "excluded" / "_attribution").exists()


def test_show_and_place_find_a_value_parked_by_an_earlier_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _knowledge(tmp_path)
    suspect_id = _leave_old_files(root)
    before = _tree(root)
    assert cli.main(["attribution", "show", suspect_id, "--path", str(root)]) == 0
    assert VALUE in capsys.readouterr().out
    after = {k: v for k, v in _tree(root).items() if not k.startswith(".git/")}
    assert after == {k: v for k, v in before.items() if not k.startswith(".git/")}

    argv = ["attribution", "place", suspect_id, "--as", "own", "--path", str(root)]
    assert cli.main(argv) == 0
    assert not _attribution_in_wiki(root)


# -- commits -------------------------------------------------------------------


def test_the_commit_after_the_move_records_the_deletion(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "an earlier version")
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")
    _snapshot(root)
    tracked = _git(root, "ls-files").splitlines()
    assert not [p for p in tracked if "_attribution" in p]
    assert "wiki/uid-dana-dana-example.md" in tracked


def test_old_files_not_moved_yet_are_not_committed(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    _git(root, "add", "-A")  # staged by an earlier process, too
    assert _snapshot(root) is not None
    assert not [p for p in _committed_paths(root) if "_attribution" in p]


def _by_snapshot(root: Path) -> None:
    _snapshot(root)


def _by_surface_snapshot(root: Path) -> None:
    open_history_store(load_config(root), root).snapshot_surfaces("run")


def _by_store_opened_without_config(root: Path) -> None:
    open_history_store(None, root).snapshot("run")


def _by_repository(root: Path) -> None:
    storage.repository(root).snapshot("run")


def _by_commit_repo(root: Path) -> None:
    git_backend.commit_repo(root, "run")


def _by_backend_history(root: Path) -> None:
    git_backend.GitBackend.open(root).history.snapshot("run")


def _by_named_folders(root: Path) -> None:
    storage.repository(root).commit_paths([root / "wiki", root / "excluded"], "run")


def _by_named_files(root: Path) -> None:
    storage.repository(root).commit_paths([p for p in root.rglob("*.md") if p.is_file()], "run")


def _by_hand(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "by hand")


COMMITS = [
    _by_snapshot,
    _by_surface_snapshot,
    _by_store_opened_without_config,
    _by_repository,
    _by_commit_repo,
    _by_backend_history,
    _by_named_folders,
    _by_named_files,
    _by_hand,
]


@pytest.mark.parametrize("commit", COMMITS)
def test_every_way_to_commit_leaves_the_fallback_out(tmp_path: Path, commit: Any) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    commit(root)
    committed = _committed_paths(root)
    assert "wiki/uid-dana-dana-example.md" in committed
    assert not [p for p in committed if p.startswith("excluded/")]


@pytest.mark.parametrize("commit", COMMITS[:-1])
def test_a_file_git_already_tracks_keeps_its_committed_version(
    tmp_path: Path, commit: Any
) -> None:
    """Git does not ignore a tracked file: its changes and its deletion are held instead."""
    root = _knowledge(tmp_path)
    context = _context(root)
    parked = _park(context)
    deleted = _park(context, "another.parked@example.org")
    _git(root, "add", "-f", "excluded")
    _git(root, "commit", "-qm", "tracked before")
    was = _git(root, "show", f"HEAD:{parked.relative_to(root)}")
    parked.write_text(parked.read_text() + "changed since\n", encoding="utf-8")
    deleted.unlink()
    page = root / "wiki" / "uid-dana-dana-example.md"
    page.write_text(page.read_text() + "\nMore.\n", encoding="utf-8")

    commit(root)

    assert "More." in _git(root, "show", "HEAD:wiki/uid-dana-dana-example.md")
    assert _git(root, "show", f"HEAD:{parked.relative_to(root)}") == was
    assert str(deleted.relative_to(root)) in _git(root, "ls-files")
    assert "changed since" in parked.read_text()
    assert not deleted.exists()


def test_a_first_commit_leaves_the_files_out(tmp_path: Path) -> None:
    for name, old in (("fresh", False), ("old", True)):
        root = _knowledge(tmp_path / name)
        if old:
            _leave_old_files(root)
        else:
            _park(_context(root))
        history = git_backend.GitBackend.open(root).history
        assert history.seed("first") is not None
        assert "wiki/uid-dana-dana-example.md" in _committed_paths(root)
        assert not [p for p in _committed_paths(root) if "_attribution" in p]


def test_a_restore_keeps_the_files(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    sha = _snapshot(root)
    assert sha is not None
    context = _context(root)
    parked = _park(context)
    (root / "wiki" / "uid-new.md").write_text("new\n", encoding="utf-8")
    storage.repository(root).restore(sha)
    assert not (root / "wiki" / "uid-new.md").exists()
    assert suspect_value(root, parked) == VALUE
    assert _key(root / "excluded") == context.value_key_secret.hex()
    assert storage.repository(root).is_clean()


def test_a_restore_keeps_the_files_beside_a_tracked_ignore_file(tmp_path: Path) -> None:
    """The restore puts the tracked ignore file back as it was committed; the files, and
    the rule that keeps them out of commits, must survive it."""
    root = _knowledge(tmp_path)
    (root / "excluded").mkdir()
    (root / "excluded" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
    sha = _snapshot(root)
    assert sha is not None
    context = _context(root)
    parked = _park(context)
    storage.repository(root).restore(sha)
    assert suspect_value(root, parked) == VALUE
    assert _key(root / "excluded") == context.value_key_secret.hex()
    _snapshot(root)
    assert not [p for p in _committed_paths(root) if "_attribution" in p]


def test_a_move_in_git_does_not_commit_a_private_file(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    parked = _park(_context(root))
    with pytest.raises(storage.HistoryError, match="stay on this machine"):
        storage.repository(root).move_path(parked, root / "wiki" / "moved.md", "move")
    assert parked.is_file()


def test_a_mapped_store_commits_what_it_did(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    context = _context(root)
    parked = _park(context)
    (root / "excluded" / "contact-dana.md").write_text("---\npii: true\n---\n", encoding="utf-8")
    _snapshot(root)
    assert {p for p in _committed_paths(root) if p.startswith("excluded/")} == {
        "excluded/_attribution/_key",
        "excluded/contact-dana.md",
        str(parked.relative_to(root)),
        *(str(p.relative_to(root)) for p in _cards(root)),
    }
    assert len(_cards(root)) == 2  # the record of the value, and the index
    assert not (root / "excluded" / ".gitignore").exists()


def test_choosing_excluded_later_commits_it_again(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    ignore = root / "excluded" / ".gitignore"
    assert keep_local.is_marked(root / "excluded")
    (root / "athenaeum.yaml").write_text(MAPPED, encoding="utf-8")
    _context(root)
    _settings_changed(root)
    assert not ignore.exists()
    _snapshot(root)
    assert "excluded/_attribution/_key" in _committed_paths(root)


def test_other_files_in_the_excluded_location_are_still_committed(tmp_path: Path) -> None:
    """Another class may be mapped there, and the folder may have its own ignore rules."""
    root = _knowledge(tmp_path, "storage:\n  mapping:\n    archive: excluded\n")
    (root / "excluded").mkdir()
    ignore = root / "excluded" / ".gitignore"
    ignore.write_text("*.tmp", encoding="utf-8")
    (root / "excluded" / "archived.md").write_text("page\n", encoding="utf-8")
    _park(_context(root))
    _snapshot(root)
    assert {p for p in _committed_paths(root) if p.startswith("excluded/")} == {
        "excluded/.gitignore",
        "excluded/archived.md",
    }
    place_module.unmark(root / "excluded")
    # The lines for the records of values have a block of their own.
    own, _, block = ignore.read_text().partition("# athenaeum")
    assert own == "*.tmp\n" and "/sensitivity/" in block and "_attribution" not in block


def _granting(rights: list[str]) -> str:
    return (
        "access:\n  version: 2\n  operator: person:ada\n"
        "  stores: {main: {location: wiki-markdown-embedded}}\n"
        f"  grants: [{{to: owner, rights: [{', '.join(rights)}], on: main}}]\n"
    )


def test_a_writer_of_the_store_needs_no_new_grant(tmp_path: Path) -> None:
    """A policy written before the fallback existed grants nothing on ``excluded``."""
    from athenaeum import access

    config = _granting(["read", "write", "compile", "approve"])
    root = _knowledge(tmp_path, config)
    suspect_id = _leave_old_files(root)
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(load_config(root), root)
        try:
            context = pii_attribution.build_attribution_context(store, load_config(root))
            parked = _park(context)
        finally:
            storage.close_facade(store)
    assert context.value_key_secret.hex() == OLD_KEY
    assert parked.stem == suspect_id and parked.is_relative_to(root / "excluded")
    assert not _attribution_in_wiki(root)


@pytest.mark.parametrize(("rights", "may_read"), [(["write"], False), (["read"], True)])
def test_the_rights_on_the_store_still_decide(
    tmp_path: Path, rights: list[str], may_read: bool
) -> None:
    """No right on the store is no right on the fallback, and nothing else in the
    ``excluded`` location is opened by it."""
    from athenaeum import access

    root = _knowledge(tmp_path, _granting(rights))
    place_module.mark(root / "excluded")
    key = root / "excluded" / "_attribution" / "_key"
    key.parent.mkdir()
    key.write_text(OLD_KEY, encoding="utf-8")
    other = root / "excluded" / "other.md"
    other.write_text("private", encoding="utf-8")
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(load_config(root), root)
        try:
            if may_read:
                assert storage.read_file(key) == OLD_KEY.encode()
            else:
                with pytest.raises(storage.AccessDenied):
                    storage.read_file(key)
            with pytest.raises(storage.AccessDenied):
                storage.read_file(other)
        finally:
            storage.close_facade(store)


def test_a_caller_with_its_own_contacts_location_keeps_the_built_in_settings(
    tmp_path: Path,
) -> None:
    """``dedupe persons`` hands in the location and no configuration: only the place is
    looked up, the attribution mode is not."""
    root = _knowledge(tmp_path, MAPPED + "librarian:\n  attribution:\n    mode: enforce\n")
    first = _context(root)
    given = pii_attribution.build_attribution_context(
        facade_for(root), None, contacts_root=root / "excluded"
    )
    assert given.value_key_secret == first.value_key_secret
    assert first.enforced_classes and not given.enforced_classes


# -- doctor --------------------------------------------------------------------


def test_doctor_is_quiet_when_there_is_nothing_to_say(tmp_path: Path) -> None:
    for name, config in (("unmapped", ""), ("mapped", MAPPED)):
        root = _knowledge(tmp_path / name, config)
        if config:
            _park(_context(root))
        _snapshot(root)
        assert doctor.check_attribution_files(load_config(root), facade_for(root)).status == "ok"


def test_doctor_reports_the_fallback_and_old_commits_without_a_value(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    suspect_id = _leave_old_files(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "an earlier version")

    before = _tree(root / "wiki")
    first = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert first.status == "warn"
    assert "still in wiki/" in first.detail
    assert _tree(root / "wiki") == before

    context = _context(root)
    _snapshot(root)
    result = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert result.status == "warn"
    assert "this machine only" in result.detail
    assert "earlier commits hold 6 private attribution file(s)" in result.detail
    assert "still in wiki/" not in result.detail
    assert "storage.mapping.pii" in result.fix
    for private in (VALUE, OLD_KEY, context.value_key_secret.hex(), suspect_id):
        assert private not in result.detail + result.fix


def test_doctor_counts_kept_keys_and_tracked_files(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    _leave_old_files(root)
    _context(root)
    _git(root, "add", "-f", "excluded/_attribution/_key")
    detail = doctor.check_attribution_files(load_config(root), facade_for(root)).detail
    assert "1 other key(s) are kept" in detail
    assert "git already tracks 1 of those in excluded/" in detail
    assert OLD_KEY not in detail


def test_doctor_before_the_first_run_says_the_files_leave_git(tmp_path: Path) -> None:
    """An earlier version committed them in ``wiki/``; nothing has been moved yet."""
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "an earlier version")
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert "stay as they are" not in row.detail
    assert "takes them out of what git tracks from then on" in row.fix
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")
    _snapshot(root)
    assert "_attribution" not in _git(root, "ls-files")


@pytest.mark.parametrize("one_page", [True, False])
def test_the_migrate_refusal_says_that_excluded_is_committed(
    tmp_path: Path, one_page: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _knowledge(tmp_path)
    page = root / "wiki" / "uid-dana-dana-example.md"
    scope = ["--page", str(page)] if one_page else ["--all"]
    assert cli.main(["storage", "migrate-pii", *scope, "--apply", "--path", str(root)]) == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "pii: excluded" in err
    assert "the files there become part of the store's commits" in err


def test_doctor_on_a_broken_config_file_does_not_guess(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    (root / "athenaeum.yaml").write_text("storage: [")
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert "athenaeum.yaml cannot be used" in row.detail
    assert "no private location is configured" not in row.detail


def test_doctor_says_when_only_athenaeum_keeps_the_files_out(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert "never committed" not in row.detail
    assert "athenaeum leaves them out of every commit it makes" in row.detail
    assert "by hand" not in row.detail

    (root / "excluded" / ".gitignore").unlink()
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert row.status == "warn"
    assert "a commit you make by hand would include them" in row.detail
    assert "the next `athenaeum run` puts the rules back" in row.fix


def test_doctor_reports_fallback_files_in_old_commits(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    _git(root, "add", "-f", "excluded/_attribution")
    _git(root, "commit", "-qm", "by hand")
    _git(root, "rm", "-rq", "--cached", "excluded")
    _git(root, "commit", "-qm", "taken out again")
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert "earlier commits hold 2 private attribution file(s) under excluded/" in row.detail
    assert "treat the key and those values as disclosed" in row.fix


def test_doctor_says_that_choosing_excluded_commits_the_files(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    fix = doctor.check_attribution_files(load_config(root), facade_for(root)).fix
    assert "back it up outside this repository" in fix
    assert "`pii: excluded` names this same folder and makes athenaeum commit the files" in fix

    (root / "athenaeum.yaml").write_text(MAPPED, encoding="utf-8")
    _context(root)
    _settings_changed(root)
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert row.status == "ok"
    assert "inside this repository, so every commit and push includes them" in row.detail

    (root / "athenaeum.yaml").write_text(
        VAULT.replace("surface_root: vault", f"surface_root: {tmp_path / 'vault'}")
    )
    _context(root)
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert "values taken off a page are in" in row.detail  # their records do not move
    shutil.rmtree(root / "excluded" / "sensitivity")
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert row.status == "ok" and "every commit" not in row.detail


def test_doctor_fails_on_a_key_that_cannot_be_used(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _context(root)
    key = root / "excluded" / "_attribution" / "_key"
    key.write_text("not a key\n")
    row = doctor.check_attribution_files(load_config(root), facade_for(root))
    assert row.status == "fail"
    assert str(key) in row.detail and "what it holds is not a key" in row.detail


def test_doctor_says_so_when_a_folder_cannot_be_looked_at(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    (root / "wiki").chmod(0)
    try:
        row = doctor.check_attribution_files(load_config(root), facade_for(root))
    finally:
        (root / "wiki").chmod(0o755)
    assert row.status == "warn"
    assert "could not be looked for (PermissionError)" in row.detail and row.fix


def test_the_config_template_says_that_excluded_is_committed() -> None:
    from athenaeum import init

    text = Path(init.__file__).read_text(encoding="utf-8")
    parts = text.split("#     pii: excluded")
    assert len(parts) == 3
    for part in parts[1:]:
        assert "committed and pushed" in " ".join(part[:400].replace("#", " ").split())


def test_the_ledger_names_are_the_registered_ones() -> None:
    assert keep_local.DEFAULT_LOCATION == storage.DEFAULT_ADAPTER_NAME
    registered = {
        artifact.path
        for artifact in storage.ARTIFACT_REGISTRY
        if artifact.path.startswith("_attribution") and artifact.path.endswith(".jsonl")
    }
    assert set(ATTRIBUTION_LEDGERS) == registered


def test_a_whole_run_moves_the_old_files_before_its_first_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _knowledge(tmp_path)
    suspect_id = _leave_old_files(root)
    assert librarian.run(facade_for(root)) == 0
    _snapshot(root)
    assert not _attribution_in_wiki(root)
    assert pii_attribution.read_suspect(root / "excluded", suspect_id) is not None
    assert not [p for p in _committed_paths(root) if "_attribution" in p]


# -- git could not be read (athenaeum#4508) ----------------------------------


def _row(root: Path) -> doctor.CheckResult:
    return doctor.check_attribution_files(load_config(root), facade_for(root))


def _head_object(root: Path) -> Path:
    oid = _git(root, "rev-parse", "HEAD").strip()
    return root / ".git" / "objects" / oid[:2] / oid[2:]


@pytest.mark.parametrize("damage", ["missing-commit", "garbage-index", "no-git"])
def test_doctor_is_not_ok_when_git_cannot_say_what_it_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    _snapshot(root)
    store = facade_for(root)
    config = load_config(root)
    if damage == "missing-commit":
        _head_object(root).unlink()
    elif damage == "garbage-index":
        (root / ".git" / "index").write_text("nonsense", encoding="utf-8")
    else:
        monkeypatch.setenv("PATH", str(tmp_path / "no-such-folder"))
    row = doctor.check_attribution_files(config, store)
    assert row.status == "warn"
    assert "git could not" in row.detail
    assert VALUE not in row.detail + row.fix

def test_doctor_says_that_a_shallow_clone_hides_older_commits(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "one")
    _git(root, "commit", "-qm", "two", "--allow-empty")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--depth", "1", root.as_uri(), str(clone))
    row = _row(clone)
    assert row.status == "warn"
    assert "shallow clone" in row.detail and "git could not" not in row.detail


# -- git skips a file in the place the owner chose (athenaeum#4507) ----------


def _chosen(tmp_path: Path) -> Path:
    """A store that chose ``excluded``, with an attribution file there."""
    root = _knowledge(tmp_path, MAPPED)
    _park(_context(root))
    _snapshot(root)
    assert _row(root).status == "ok"
    return root


def _edit_block(root: Path, edit: str) -> Path:
    """The ignore file as an unconfigured store wrote it, then edited by the owner."""
    ignore = root / "excluded" / ".gitignore"
    place_module.mark(root / "excluded")
    text = ignore.read_text(encoding="utf-8")
    if edit == "comment-inside":
        text = text.replace("/_attribution/\n", "# mine\n/_attribution/\n")
    else:
        text = text.replace(keep_local.MARK + "\n", "")
    ignore.write_bytes(text.encode("utf-8"))
    return ignore


@pytest.mark.parametrize("edit", ["comment-inside", "marker-deleted"])
def test_doctor_warns_about_an_edited_ignore_file(tmp_path: Path, edit: str) -> None:
    root = _chosen(tmp_path)
    ignore = _edit_block(root, edit)
    context = _context(root)  # takes out the lines that are still athenaeum's
    _park(context, "another.parked.value@example.org")
    assert "_attribution" in ignore.read_text(encoding="utf-8")  # lines left behind
    before = ignore.read_bytes()
    row = _row(root)
    assert row.status == "warn"
    assert "git ignores" in row.detail and str(ignore.name) in row.detail
    assert "another.parked" not in row.detail + row.fix
    assert ignore.read_bytes() == before


def test_doctor_counts_what_an_owners_own_line_skips_and_keeps_the_line(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, MAPPED)
    mine = root / ".gitignore"
    mine.write_text("excluded/_attribution/_key\n", encoding="utf-8")
    _park(_context(root))
    _snapshot(root)
    row = _row(root)
    assert row.status == "warn"
    assert "git ignores 1 private file(s)" in row.detail
    assert str(mine.resolve()) in row.detail
    assert OLD_KEY not in row.detail and _key(root / "excluded") not in row.detail + row.fix
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")
    assert mine.read_text(encoding="utf-8") == "excluded/_attribution/_key\n"


def test_doctor_takes_an_exception_in_an_ignore_file_as_not_ignored(tmp_path: Path) -> None:
    root = _chosen(tmp_path)
    (root / ".gitignore").write_text("_key\n!_key\n", encoding="utf-8")
    assert _row(root).status == "ok"


def test_the_start_of_a_run_takes_the_lines_out_once_a_place_is_chosen(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    _park(_context(root))
    ignore = root / "excluded" / ".gitignore"
    assert keep_local.MARK in ignore.read_text(encoding="utf-8")
    (root / "athenaeum.yaml").write_text(MAPPED, encoding="utf-8")
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")
    assert not ignore.exists()
    _snapshot(root)
    assert "excluded/_attribution/_key" in _committed_paths(root)


def test_doctor_counts_an_ignored_contact_record_in_a_chosen_place(tmp_path: Path) -> None:
    """athenaeum#4507: the records are private files athenaeum writes there too."""
    root = _knowledge(tmp_path, MAPPED)
    (root / "excluded").mkdir(exist_ok=True)
    (root / "excluded" / "u1.md").write_text("---\nuid: u1\ntype: person\n---\n")
    (root / ".gitignore").write_text("excluded/*.md\n", encoding="utf-8")
    row = _row(root)
    assert row.status == "warn" and "git ignores 1 private file(s)" in row.detail
    assert "u1.md" not in row.detail + row.fix
    assert "outside any git repository" in row.fix


@pytest.mark.parametrize("own", [False, True], ids=["inside-another", "its-own"])
def test_doctor_asks_only_a_repository_athenaeum_commits_to(tmp_path: Path, own: bool) -> None:
    dotfiles = tmp_path / "dotfiles"
    vault = dotfiles if own else dotfiles / "private"
    vault.mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(dotfiles))
    (dotfiles / ".gitignore").write_text("*\n", encoding="utf-8")
    (vault / "u1.md").write_text("---\nuid: u1\ntype: person\n---\n")
    (vault / "_attribution").mkdir()
    (vault / "_attribution" / "_key").write_text("ab" * 32 + "\n")
    config = (
        "storage:\n  adapters:\n    vault:\n      backing_store: markdown\n"
        f"      surface_root: {vault}\n      sensitive: true\n      corpus_policy: "
        "{embedded: false, recallable: false, merge_eligible: false}\n"
        "  mapping:\n    pii: vault\n"
    )
    row = _row(_knowledge(tmp_path / "kb", config))
    assert ("git ignores" in row.detail) is own


def test_doctor_says_nothing_of_a_git_it_cannot_use_that_is_not_athenaeums(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "other" / "private"
    (vault / "_attribution").mkdir(parents=True)
    (vault / "_attribution" / "_key").write_text("ab" * 32 + "\n")
    (tmp_path / "other" / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    config = (
        "storage:\n  adapters:\n    vault:\n      backing_store: markdown\n"
        f"      surface_root: {vault}\n      sensitive: true\n      corpus_policy: "
        "{embedded: false, recallable: false, merge_eligible: false}\n"
        "  mapping:\n    pii: vault\n"
    )
    row = _row(_knowledge(tmp_path / "kb", config))
    assert "git could not read" not in row.detail


def test_the_index_of_a_folder_of_cards_is_not_counted_as_a_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage.attribution_files import _cards

    monkeypatch.setattr(keep_local, "held_paths", lambda _repo, listed: list(listed))
    card = f"excluded/sensitivity/pii/{'a' * 32}.md"

    assert _cards(tmp_path, [card, "excluded/sensitivity/pii/_index.jsonl"]) == [card]
