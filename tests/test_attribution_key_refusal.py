# SPDX-License-Identifier: Apache-2.0
"""No second key is made while there is one that cannot be read or moved.

A new key would match none of the set-aside values and logged hashes. The refusal names
the file and what to do, and a run stops with it instead of failing note by note.
Synthetic fixtures only.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum import access, cli, librarian, pii_attribution, storage
from athenaeum.storage import attribution_files as place_module
from athenaeum.storage import facade_for, load_config
from athenaeum.storage.attribution_files import AttributionKeyError
from tests.test_answers import TestFieldCorrectionApply as _Corrections
from tests.test_attribution_private_place import (
    MAPPED,
    OLD_KEY,
    VAULT,
    _committed_paths,
    _context,
    _granting,
    _key,
    _knowledge,
    _leave_old_files,
    _tree,
)

NEW_NOTE = "Dana Example likes tea. Mail dana@example.org.\n"


def _put_key(folder: Path, data: bytes = OLD_KEY.encode()) -> Path:
    key = folder / "_attribution" / "_key"
    key.parent.mkdir(parents=True)
    key.write_bytes(data)
    return key


def _unreadable(path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    path.chmod(0)


def _stuck(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Files of an earlier version in ``wiki/`` that this process cannot copy."""
    _leave_old_files(root)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise PermissionError("no")

    monkeypatch.setattr(place_module, "_copy", refuse)


BAD_KEYS = {
    "empty": b"",
    "not-hex": b"not a key\n",
    "cut-off": OLD_KEY[:20].encode(),
    "binary": b"\xff\xfe\x00",
}


@pytest.mark.parametrize("settings", ["", MAPPED])
@pytest.mark.parametrize("how", [*sorted(BAD_KEYS), "unreadable"])
def test_a_key_that_cannot_be_used_is_never_replaced(
    tmp_path: Path, settings: str, how: str
) -> None:
    root = _knowledge(tmp_path, settings)
    key = _put_key(root / "excluded", BAD_KEYS.get(how, OLD_KEY.encode()))
    before = key.read_bytes()
    if how == "unreadable":
        _unreadable(key)
    with pytest.raises(AttributionKeyError) as caught:
        _context(root)
    key.chmod(0o600)
    assert key.read_bytes() == before
    said = str(caught.value)
    assert str(key) in said and "back" in said
    assert OLD_KEY[:20] not in said


def test_no_key_is_made_beside_one_that_could_not_be_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path)
    _stuck(root, monkeypatch)
    with pytest.raises(AttributionKeyError) as caught:
        _context(root)
    assert str(root / "wiki" / "_attribution" / "_key") in str(caught.value)
    assert not (root / "excluded" / "_attribution" / "_key").exists()
    monkeypatch.undo()
    assert _context(root).value_key_secret.hex() == OLD_KEY


def test_no_key_is_made_beside_one_in_the_fallback_that_cannot_be_read(tmp_path: Path) -> None:
    root = _knowledge(tmp_path, VAULT)
    key = _put_key(root / "excluded")
    _unreadable(key)
    with pytest.raises(AttributionKeyError):
        _context(root)
    key.chmod(0o600)
    assert not (root / "vault" / "_attribution").exists()


def test_a_key_in_place_is_used_whatever_is_left_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path)
    _put_key(root / "excluded", b"cd" * 32)
    _stuck(root, monkeypatch)
    assert _context(root).value_key_secret.hex() == "cd" * 32


def test_the_first_key_is_still_made(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    assert _context(root).value_key_secret.hex() == _key(root / "excluded")


@pytest.mark.parametrize("how", ["not-hex", "unreadable", "stuck"])
def test_a_run_stops_at_once_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, how: str
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _knowledge(tmp_path)
    if how == "stuck":
        _stuck(root, monkeypatch)
    else:
        key = _put_key(root / "excluded", b"not a key\n")
        if how == "unreadable":
            _unreadable(key)
    (root / "raw" / "notes").mkdir()
    (root / "raw" / "notes" / "new.md").write_text(NEW_NOTE)

    assert librarian.run(facade_for(root)) == 1

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("_attribution/_key" in line and "No new key was made" in line for line in errors)
    assert (root / "raw" / "notes" / "new.md").read_text() == NEW_NOTE
    assert not (root / ".git" / "refs" / "heads").exists() or not [
        p for p in _committed_paths(root) if "_attribution" in p
    ]


def test_the_command_line_says_it_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _knowledge(tmp_path)
    suspect_id = _leave_old_files(root)
    (root / "wiki" / "_attribution" / "_key").write_bytes(b"not a key\n")
    argv = ["attribution", "place", suspect_id, "--as", "own", "--path", str(root)]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    assert "error: " in err and "No new key was made" in err
    assert (root / "excluded" / "_attribution" / "_key").read_bytes() == b"not a key\n"


def test_a_caller_with_no_right_to_read_the_key_makes_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _knowledge(tmp_path, MAPPED + _granting(["read", "write", "compile", "approve"]))
    _put_key(root / "excluded")
    config = load_config(root)
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(config, root)
        try:
            with pytest.raises(storage.AccessDenied):
                pii_attribution.build_attribution_context(store, config)
            with pytest.raises(AttributionKeyError, match="No new key was made"):
                librarian._move_attribution_files(store, config)
        finally:
            storage.close_facade(store)
    assert _key(root / "excluded") == OLD_KEY


def test_a_key_left_where_the_caller_has_no_rights_is_not_doubled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pii`` was mapped to a place of its own after the fallback had a key."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    rights = ["read", "write", "compile", "approve"]
    root = _knowledge(
        tmp_path,
        VAULT
        + _granting(rights)
        .replace("embedded}}", "embedded}, vault: {location: vault}}")
        .replace("on: main}]", f"on: main}}, {{to: owner, rights: {rights}, on: vault}}]"),
    )
    _put_key(root / "excluded")
    config = load_config(root)
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(config, root)
        try:
            with pytest.raises(AttributionKeyError, match="could not be moved"):
                pii_attribution.build_attribution_context(store, config)
            with pytest.raises(AttributionKeyError, match="could not be moved"):
                librarian._move_attribution_files(store, config)
        finally:
            storage.close_facade(store)
    assert not (root / "vault" / "_attribution" / "_key").exists()


def test_a_dry_run_moves_and_makes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    root = _knowledge(tmp_path, "librarian:\n  attribution:\n    escalate: true\n")
    _leave_old_files(root)
    (root / "raw" / "notes").mkdir()
    (root / "raw" / "notes" / "new.md").write_text(NEW_NOTE)
    before = _files(root)
    assert librarian.run(facade_for(root), dry_run=True) == 0
    assert _files(root) == before


def test_ingest_answers_stops_over_the_key_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _knowledge(tmp_path)
    _put_key(root / "excluded", b"not a key\n")
    (root / "wiki" / "person-a.md").write_text(
        "---\nuid: person-a\ntype: person\nname: A\ncurrent_title: CTO\n---\n\n# A\n"
    )
    block, _cid = _Corrections._correction_block(
        entity="A",
        target={"uid": "person-a"},
        op="set",
        field="current_title",
        value="CEO",
        checkbox="[x]",
        answer="ratify",
    )
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text("# Pending questions\n\n" + block)
    before = _files(root)
    assert cli.main(["ingest-answers", "--path", str(root)]) != 0
    assert "No new key was made" in capsys.readouterr().err
    assert {k: v for k, v in _files(root).items() if k.startswith("wiki/")} == {
        k: v for k, v in before.items() if k.startswith("wiki/")
    }


def test_a_merge_that_skips_the_contact_record_over_the_key_says_so(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A merge is never failed by its contact fold, so there the reason is a warning."""
    from athenaeum.contact_record_fold import fold_contact_records_after_merge

    root = _knowledge(tmp_path, MAPPED)
    _put_key(root / "excluded", b"not a key\n")
    summary = fold_contact_records_after_merge(facade_for(root), [("uid-b", "uid-a")])
    assert "AttributionKeyError" in summary.errors[0]
    assert "No new key was made" in caplog.text


def _files(root: Path) -> dict[str, bytes]:
    return {k: v for k, v in _tree(root).items() if not k.startswith(".git/")}
