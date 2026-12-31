# SPDX-License-Identifier: Apache-2.0
"""Moving old attribution files: an odd ignore file, two movers at once, and the order.

Synthetic fixtures only.
"""

from __future__ import annotations

import threading
from contextvars import copy_context
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.storage import attribution_files as place_module
from athenaeum.storage import facade_for, keep_local, load_config
from athenaeum.storage.attribution_files import ATTRIBUTION_LEDGERS
from tests.test_attribution_private_place import (
    LEDGER_ROW,
    OLD_KEY,
    _committed_paths,
    _context,
    _Crash,
    _git,
    _key,
    _knowledge,
    _leave_old_files,
    _park,
    _snapshot,
    _tree,
)

LATIN = b"*.tmp\n# caf\xe9\n"


def _move(root: Path) -> None:
    storage.move_old_attribution_files(facade_for(root), load_config(root), "pii")


def test_an_ignore_file_that_is_not_utf_8_keeps_its_bytes(tmp_path: Path) -> None:
    root = _knowledge(tmp_path)
    (root / "excluded").mkdir()
    ignore = root / "excluded" / ".gitignore"
    ignore.write_bytes(LATIN)
    _park(_context(root))
    assert ignore.read_bytes().startswith(LATIN)
    assert keep_local.is_marked(root / "excluded")
    assert "excluded/_attribution" not in _git(root, "status", "--porcelain", "-uall")
    _snapshot(root)
    assert not [p for p in _committed_paths(root) if "_attribution" in p]
    place_module.unmark(root / "excluded")
    # The lines for the records of values have a block of their own.
    own, _, block = ignore.read_bytes().partition(b"# athenaeum")
    assert own == LATIN and b"/sensitivity/" in block and b"_attribution" not in block


def test_an_ignore_file_that_cannot_be_used_stops_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """It protects commits made by hand only; athenaeum's own hold does not need it."""
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    (root / "excluded" / ".gitignore").mkdir(parents=True)
    context = _context(root)
    assert context.value_key_secret.hex() == OLD_KEY
    _move(root)
    assert "commit made by hand" in caplog.text
    _snapshot(root)
    assert not [p for p in _committed_paths(root) if "_attribution" in p]


def test_two_movers_at_once_add_each_row_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    rows = LEDGER_ROW + '{"v":1,"value_key":"k-second"}\n'
    for name in ATTRIBUTION_LEDGERS:
        (root / "wiki" / name).write_text(rows)
    real = place_module.append_file
    others: list[threading.Thread] = []

    def while_another_moves(*args: Any, **kwargs: Any) -> None:
        if not others:
            others.append(threading.Thread(target=copy_context().run, args=(_move, root)))
            others[0].start()
            others[0].join(timeout=1.5)  # it has read what this one is about to add
        real(*args, **kwargs)

    monkeypatch.setattr(place_module, "append_file", while_another_moves)
    _move(root)
    others[0].join(timeout=60)
    assert not others[0].is_alive()
    for name in ATTRIBUTION_LEDGERS:
        assert (root / "excluded" / name).read_text() == rows
        assert not (root / "wiki" / name).exists()


def test_a_file_another_process_moved_is_not_an_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    names = place_module._names(root / "wiki")
    _move(root)
    before = _tree(root / "excluded")
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(place_module, "_names", lambda _folder: names)
        place_module._move(root / "wiki", root / "excluded")
    assert _tree(root / "excluded") == before
    assert "could not be moved" not in caplog.text


def test_the_key_is_the_first_file_to_arrive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process killed after its first file must leave the key where the next one looks
    first: a key minted there would be a second one."""
    root = _knowledge(tmp_path)
    _leave_old_files(root)
    moved: list[str] = []

    def one_only(real: Any) -> Any:
        def call(source: Path, target: Path, name: str) -> str:
            if moved:
                raise _Crash
            moved.append(name)
            return str(real(source, target, name))

        return call

    with monkeypatch.context() as patched:
        for each in ("_copy", "_add_rows"):
            patched.setattr(place_module, each, one_only(getattr(place_module, each)))
        with pytest.raises(_Crash):
            _move(root)
    assert moved == ["_attribution/_key"]
    assert _key(root / "excluded") == OLD_KEY


def test_what_a_killed_write_leaves_is_held(tmp_path: Path) -> None:
    """The storage layer writes to ``.<name>.<random>.tmp`` beside the file it replaces."""
    root = _knowledge(tmp_path)
    _park(_context(root))
    for name in (f".{ATTRIBUTION_LEDGERS[0]}.a1b2c3d4.tmp", "_attribution/._key.a1b2c3d4.tmp"):
        (root / "excluded" / name).write_text("x\n")
    assert "excluded" not in _git(root, "status", "--porcelain", "-uall")
    (root / "excluded" / ".gitignore").unlink()
    _snapshot(root)
    assert not [p for p in _committed_paths(root) if "_attribution" in p]
