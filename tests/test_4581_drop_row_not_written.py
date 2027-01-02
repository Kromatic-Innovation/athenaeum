# SPDX-License-Identifier: Apache-2.0
"""A drop row that cannot be written fails its own note and not the run (athenaeum#4581),
batch and live."""

from __future__ import annotations

import errno
from pathlib import Path
from typing import Any

import pytest

from athenaeum import drops, librarian
from athenaeum.drops import iter_drops
from athenaeum.librarian import run
from athenaeum.models import RawFile
from athenaeum.storage import facade_for
from tests.test_batch_mode import (  # noqa: F401 - the fixture is used by name
    _clean_env,
    _FakeClient,
    _open_stores,
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)
from tests.test_relevance_gate import PERSONAL, WORK
from tests.test_relevance_gate import _run as run_policy
from tests.test_relevance_gate import _seed as seed_policy

pytest.importorskip("anthropic")

both = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
NOTHING = ["Rain all day.\n", "Wind all night.\n"]
SETTINGS = "librarian:\n  stuck_file_threshold: 99\n  stuck_file_backoff_base_seconds: 0\n"


def _fail_first(patch: pytest.MonkeyPatch, times: int = 1, code: int = errno.EINVAL) -> list[str]:
    """The first *times* calls of ``record_drop`` raise. Returns the notes it was asked for."""
    asked: list[str] = []
    record = drops.record_drop

    def failing(*args: Any, **kwargs: Any) -> Any:
        asked.append(kwargs["raw_ref"])
        if len(asked) <= times:
            raise OSError(code, "injected")
        return record(*args, **kwargs)

    patch.setattr(drops, "record_drop", failing)
    return asked


def _notes(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "raw").rglob("*.md"))


def _seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notes: list[str], settings: str = SETTINGS
) -> tuple[Path, _FakeClient]:
    root = _seed_root(tmp_path, "root", notes)
    (root / "athenaeum.yaml").write_text(settings, encoding="utf-8")
    _clean_env(monkeypatch)
    _patch_uids(monkeypatch)
    monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
    client = _FakeClient(_scripted_responder, allow_sync=True)
    monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    return root, client


def _mixed_note(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A note of which one part is left out and the other is written, with a scripted model."""
    root = seed_policy(tmp_path)
    (root / "athenaeum.yaml").write_text(SETTINGS, encoding="utf-8")
    mixed = root / "raw" / "sessions" / "20260101T120000Z-aabbccd0.md"
    mixed.write_text(PERSONAL + WORK, encoding="utf-8")
    _clean_env(monkeypatch)
    monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
    client = _FakeClient(_scripted_responder, allow_sync=True)
    monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    return root, mixed


def _statements(root: Path) -> int:
    """How often the one page says what the note says."""
    [page] = [p for p in (root / "wiki").glob("*.md") if not p.name.startswith("_")]
    return page.read_text(encoding="utf-8").count("Runs the platform team.")


@both
def test_the_note_after_it_is_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, _client = _seeded(tmp_path, monkeypatch, [NOTHING[0], "WidgetOne turns.\n"])
    first, _second = _notes(root)
    with monkeypatch.context() as patch:
        _fail_first(patch)
        assert run(_store_over(root), batch_mode=batch) == 1
    assert _notes(root) == [first]
    assert len(list((root / "wiki").glob("*widgetone*.md"))) == 1
    assert iter_drops(facade_for(root)) == []
    assert run(_store_over(root), batch_mode=batch) == 0
    assert _notes(root) == []
    assert [row.raw_ref for row in iter_drops(facade_for(root))] == [f"sessions/{first}"]


@both
def test_a_note_of_which_a_part_was_left_out_stays_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed_policy(tmp_path)
    mixed = root / "raw" / "sessions" / "20260101T120000Z-aabbccd0.md"
    mixed.write_text(PERSONAL + WORK, encoding="utf-8")
    other = mixed.with_name("20260102T120000Z-aabbccd1.md")
    other.write_text(PERSONAL, encoding="utf-8")
    with monkeypatch.context() as patch:
        _fail_first(patch)
        assert run_policy(root, monkeypatch, batch=batch)[0] == 1
    assert _notes(root) == [mixed.name]
    [page] = [p for p in (root / "wiki").glob("*.md") if not p.name.startswith("_")]
    assert page.read_text(encoding="utf-8").count("Runs the platform team.") == 1


@both
def test_the_next_run_adds_no_text_twice_to_the_page_of_such_a_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Its page is written before its row."""
    root, _mixed = _mixed_note(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        _fail_first(patch)
        assert run(_store_over(root), batch_mode=batch) == 1
    assert run(_store_over(root), batch_mode=batch) == 0
    assert _notes(root) == []
    assert _statements(root) == 1


@both
def test_the_row_of_a_note_that_changed_while_it_was_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """It stays in any case; the row of its left-out item is all that is missing."""
    root, mixed = _mixed_note(tmp_path, monkeypatch)
    other = mixed.with_name("20260102T120000Z-aabbccd1.md")
    other.write_text(PERSONAL, encoding="utf-8")
    changed = RawFile.changed_on_disk

    def edited(self: RawFile) -> bool:
        return self.path.name == mixed.name or changed(self)

    with monkeypatch.context() as patch:
        patch.setattr(RawFile, "changed_on_disk", edited)
        asked = _fail_first(patch)
        assert run(_store_over(root), batch_mode=batch) == 1
    assert asked == [f"sessions/{mixed.name}", f"sessions/{other.name}"]
    assert _notes(root) == [mixed.name]
    assert run(_store_over(root), batch_mode=batch) == 0
    assert _notes(root) == []
    assert _statements(root) == 1


@both
def test_the_row_about_a_request_nobody_was_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The note has written its page. It stays for the row, and the retry adds no text."""
    root, _client = _seeded(tmp_path, monkeypatch, ["WidgetOne turns.\n", "WidgetTwo turns.\n"])
    first, second = _notes(root)
    content = RawFile.content

    def asking(self: RawFile) -> str:
        if self.path.name == first:
            self.not_asked = "nobody was asked"
        return content.__get__(self)  # type: ignore[attr-defined,no-any-return]

    def pages() -> dict[str, str]:
        found = (root / "wiki").glob("*widget*.md")
        return {p.name: p.read_text(encoding="utf-8").partition("\n---\n")[2] for p in found}

    monkeypatch.setattr(RawFile, "content", property(asking))
    with monkeypatch.context() as patch:
        asked = _fail_first(patch)
        assert run(_store_over(root), batch_mode=batch) == 1
    assert asked == [f"sessions/{first}"]
    assert _notes(root) == [first]
    before = pages()
    assert len(before) == 2
    assert run(_store_over(root), batch_mode=batch) == 0
    assert _notes(root) == []
    assert pages() == before
    [row] = iter_drops(facade_for(root))
    assert (row.raw_ref, row.reason) == (f"sessions/{first}", "nobody was asked")


def test_a_note_moved_aside_before_its_row_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings = f"{SETTINGS}  drop_action: quarantine\n"
    root, _client = _seeded(tmp_path, monkeypatch, NOTHING, settings)
    first, second = _notes(root)
    with monkeypatch.context() as patch:
        asked = _fail_first(patch)
        assert run(_store_over(root), batch_mode=False) == 1
    assert asked == [f"sessions/{first}", f"sessions/{second}"]
    assert _notes(root) == []
    assert f"No drop row for sessions/{first}" in caplog.text
    assert "stays in raw/" not in caplog.text


def test_a_refused_note_that_is_kept_by_design_does_not_end_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import compile_file

    root, _client = _seeded(tmp_path, monkeypatch, [NOTHING[0], "WidgetOne turns.\n"])
    first, _second = _notes(root)
    compile_one = compile_file.process_one

    def refusing(raw: RawFile, *args: Any, **kwargs: Any) -> Any:
        result = compile_one(raw, *args, **kwargs)
        if raw.path.name == first:
            result.retain_raw = result.retain_raw_by_design = True
        return result

    monkeypatch.setattr(librarian, "process_one", refusing)
    with monkeypatch.context() as patch:
        asked = _fail_first(patch)
        assert run(_store_over(root), batch_mode=False) == 1
    assert asked == [f"sessions/{first}"]
    assert _notes(root) == [first]
    assert len(list((root / "wiki").glob("*widgetone*.md"))) == 1
    # It is not put aside as one that is done with, so the row is written later.
    [page] = (root / "wiki").glob("*widgetone*.md")
    before = page.read_text(encoding="utf-8").partition("\n---\n")[2]
    assert run(_store_over(root), batch_mode=False) == 0
    assert page.read_text(encoding="utf-8").partition("\n---\n")[2] == before
    assert [row.raw_ref for row in iter_drops(facade_for(root))] == [f"sessions/{first}"]


def test_a_disk_that_takes_no_row_and_no_page_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else the model is paid for every note left, and none can be finished."""
    root, client = _seeded(tmp_path, monkeypatch, NOTHING)
    full = OSError(errno.ENOSPC, "injected")
    with monkeypatch.context() as patch:
        asked = _fail_first(patch, times=9, code=errno.ENOSPC)
        # The disk fills up after the first note was read.
        patch.setattr(librarian, "_wiki_refuses_write", lambda _ctx: full if asked else None)
        assert run(_store_over(root), batch_mode=False) != 0
    assert len(asked) == 1
    assert len(_notes(root)) == 2


# --- auto-memory files (athenaeum#4597) ---

MILK, TEA = (f"auto-memory/_unscoped/user_{name}.md" for name in ("milk", "tea"))


def _memory(name: str, text: str, tags: str = "") -> str:
    return f"---\nname: {name}\ntype: user\n{tags}originSessionId: s1\n---\n{text}\n"


@pytest.fixture
def memories(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Two memories that the policy leaves out, and one that it does not."""
    root = seed_policy(tmp_path)
    (root / "athenaeum.yaml").write_text(
        f"{SETTINGS}recall:\n  extra_intake_roots:\n    - raw/auto-memory\n"
    )
    folder = root / "raw" / "auto-memory" / "_unscoped"
    folder.mkdir(parents=True)
    left_out = "tags: [personal]\n"
    (folder / "user_milk.md").write_text(_memory("Milk", "Likes oat milk.", left_out))
    (folder / "user_tea.md").write_text(_memory("Tea", "Likes green tea.", left_out))
    (folder / "user_garden.md").write_text(_memory("Garden", "Grows tomatoes."))
    _clean_env(monkeypatch)
    _patch_uids(monkeypatch)
    monkeypatch.setattr(librarian, "NAME_MODEL_WAITS", 0)
    client = _FakeClient(_scripted_responder, allow_sync=True)
    monkeypatch.setattr("anthropic.Anthropic", lambda **_kwargs: client)
    return root


def _rows(root: Path) -> list[str]:
    return [row.raw_ref for row in iter_drops(facade_for(root))]


def _compiled(root: Path) -> bool:
    return any("Grows tomatoes." in p.read_text() for p in (root / "wiki").glob("auto-*.md"))


@both
def test_the_other_row_and_the_other_files_are_written(
    memories: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, batch: bool
) -> None:
    root = memories
    with monkeypatch.context() as patch:
        asked = _fail_first(patch)
        assert run(_store_over(root), batch_mode=batch) == 1
    assert asked == [MILK, TEA]
    assert _rows(root) == [TEA]
    assert _compiled(root)
    assert f"No drop row for {MILK} (OSError)" in caplog.text
    assert "1 drop row(s) about auto-memory files are missing" in caplog.text
    assert (root / "raw" / MILK).exists() and (root / "raw" / TEA).exists()

    assert run(_store_over(root), batch_mode=batch) == 0
    assert MILK in _rows(root)


def test_a_cluster_only_run_says_so_too(memories: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = memories
    with monkeypatch.context() as patch:
        _fail_first(patch)
        assert run(_store_over(root), cluster_only=True) == 1
    assert _rows(root) == [TEA]
