# SPDX-License-Identifier: Apache-2.0
"""``write_raw_intake`` goes through the store that holds the directory (athenaeum#3247)."""

from __future__ import annotations

import gc
import re
import stat
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import routing
from athenaeum.storage.filestore import atomic_write_text
from tests.storage.facade_support import _store_locations  # noqa: F401

PLAIN: dict[str, Any] = {"storage": {"history": "none"}}
MEMORY: dict[str, Any] = {"storage": {"history": "none", "backend": "memory"}}
NAME = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}\.md$")
BODY = "---\nsource: t\n---\nRiley prefers terse status updates.\n"


@pytest.fixture(autouse=True)
def _forget_facades() -> Any:
    """Drop the process-level record of the stores these tests open.

    A dropped memory store stays recorded as "forgotten" under its token path; on a
    case-folding volume a later test's path can match it and be refused.
    """

    def clear() -> None:
        facade_mod._RETAINED.clear()
        facade_mod._DESCRIBED.clear()
        facade_mod._FORGOTTEN.clear()
        facade_mod._FORGOTTEN_TOKENS.clear()
        gc.collect()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def _caller() -> Any:
    with storage.acting_as(storage.Caller.system("cli")):
        yield


def test_memory_store_intake_never_touches_the_disk(tmp_path: Path) -> None:
    root = tmp_path / "token"
    store = storage.open_facade(MEMORY, root)
    written = routing.write_raw_intake(root / "raw" / "sess", BODY)
    assert not root.exists()
    assert written.parent == root / "raw" / "sess" and NAME.match(written.name)
    assert store.raw.read(f"sess/{written.name}") == BODY.encode()


def test_memory_store_intake_found_under_another_spelling(tmp_path: Path) -> None:
    root = tmp_path / "token"
    store = storage.open_facade(MEMORY, root)
    spelled = tmp_path / "x" / ".." / "token" / "raw" / "sess"
    written = routing.write_raw_intake(spelled, BODY)
    assert not root.exists() and not (tmp_path / "x").exists()
    assert store.raw.read(f"sess/{written.name}") == BODY.encode()


def test_files_store_writes_the_same_bytes_name_and_mode(tmp_path: Path) -> None:
    via = tmp_path / "via"
    storage.open_facade(PLAIN, via, create=True)
    held = routing.write_raw_intake(via / "raw" / "sess", BODY)
    plain = routing.write_raw_intake(tmp_path / "plain" / "raw" / "sess", BODY)  # no store holds it
    assert held.read_bytes() == plain.read_bytes() == BODY.encode()
    assert NAME.match(held.name) and NAME.match(plain.name)
    assert stat.S_IMODE(held.stat().st_mode) == stat.S_IMODE(plain.stat().st_mode) == 0o600
    assert held.parent == via / "raw" / "sess"


def test_a_name_collision_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "token"
    store = storage.open_facade(MEMORY, root)
    names = iter(["a.md", "a.md", "b.md"])
    monkeypatch.setattr(routing, "_intake_filename", lambda: next(names))
    first = routing.write_raw_intake(root / "raw" / "s", "one")
    second = routing.write_raw_intake(root / "raw" / "s", "two")
    assert (first.name, second.name) == ("a.md", "b.md")
    assert store.raw.read("s/a.md") == b"one" and store.raw.read("s/b.md") == b"two"


def test_collisions_exhaust_to_file_exists_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "token"
    storage.open_facade(MEMORY, root)
    monkeypatch.setattr(routing, "_intake_filename", lambda: "same.md")
    routing.write_raw_intake(root / "raw" / "s", "one")
    with pytest.raises(FileExistsError):
        routing.write_raw_intake(root / "raw" / "s", "two")


def test_a_directory_outside_the_raw_namespace_uses_the_plain_write(tmp_path: Path) -> None:
    root = tmp_path / "token"
    store = storage.open_facade(MEMORY, root)
    elsewhere = tmp_path / "elsewhere" / "raw"
    written = routing.write_raw_intake(elsewhere, BODY)
    assert written.read_text() == BODY
    assert store.raw.list() == []


def test_a_wiki_directory_is_never_written_as_raw(tmp_path: Path) -> None:
    root = tmp_path / "token"
    store = storage.open_facade(MEMORY, root)
    written = routing.write_raw_intake(root / "wiki", BODY)
    assert written.read_text() == BODY  # not a raw directory: the plain write, as before
    assert store.raw.list() == []


def test_the_plain_write_is_still_atomic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[Path] = []

    def spy(path: Path, text: str, **kw: Any) -> None:
        calls.append(path)
        atomic_write_text(path, text, **kw)

    monkeypatch.setattr(routing, "atomic_write_text", spy)
    out = routing.write_raw_intake(tmp_path / "d", "x")
    assert calls == [out]
