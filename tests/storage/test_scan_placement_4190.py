# SPDX-License-Identifier: Apache-2.0
"""Inside a scan a directory is placed once, with the answer unchanged (athenaeum#4190).

Each placement of a file under the roots is compared with ``names_within``, which
resolves everything for every file, after every kind of change a scan can meet.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import RequestContext
from athenaeum.storage import paths


def _tree(tmp_path: Path) -> tuple[Path, list[Path], list[Path]]:
    base = tmp_path / "base"
    for folder in ("wiki", "wiki/private", "wiki/a/b", "elsewhere/deep", "other"):
        (base / folder).mkdir(parents=True, exist_ok=True)
    for name in ("wiki/one.md", "wiki/two.md", "wiki/private/p.md", "wiki/a/b/c.md",
                 "elsewhere/deep/d.md"):
        (base / name).write_text("x")
    (base / "wiki" / "mid").symlink_to(base / "elsewhere")
    (base / "wiki" / "link.md").symlink_to(base / "wiki" / "private" / "p.md")
    (base / "alias").symlink_to(base / "wiki" / "a")
    roots = [
        base / "wiki",
        base / "wiki" / "private",
        base / "alias",
        base / "elsewhere",
        base / "wiki" / "not-made-yet",
        base / "other",
    ]
    files = [
        base / name
        for name in (
            "wiki/one.md", "wiki/two.md", "wiki/private/p.md", "wiki/a/b/c.md",
            "wiki/mid/deep/d.md", "wiki/link.md", "wiki/private", "wiki/absent.md",
            "elsewhere/deep/d.md", "alias/b/c.md", "wiki/a/b/../b/c.md",
        )
    ]
    return base, roots, files


def _agree(files: list[Path], roots: list[Path], memo: dict[Any, Any]) -> None:
    for path in files:
        try:
            expected: Any = paths.names_within(path, roots)
        except paths.PathRefused:
            with pytest.raises(paths.PathRefused):
                paths.names_within_scanned(path, roots, memo)
            continue
        assert paths.names_within_scanned(path, roots, memo) == expected, path


def test_a_scan_places_every_file_as_a_single_look_does(tmp_path: Path) -> None:
    _base, roots, files = _tree(tmp_path)
    memo: dict[Any, Any] = {}

    _agree(files, roots, memo)
    _agree(files, roots, memo)

    assert memo


def _swap_folders(base: Path) -> None:
    (base / "wiki" / "a").rename(base / "wiki" / "hold")
    (base / "wiki" / "private").rename(base / "wiki" / "a")
    (base / "wiki" / "hold").rename(base / "wiki" / "private")


def _move_under_the_excluded_folder(base: Path) -> None:
    (base / "wiki" / "a").rename(base / "wiki" / "private" / "a")
    (base / "wiki" / "a").symlink_to(base / "wiki" / "private" / "a")


def _repoint_a_link_in_the_middle(base: Path) -> None:
    (base / "wiki" / "mid").unlink()
    (base / "wiki" / "mid").symlink_to(base / "wiki" / "private")
    (base / "wiki" / "private" / "deep").mkdir()
    (base / "wiki" / "private" / "deep" / "d.md").write_text("x")


def _repoint_a_root_link(base: Path) -> None:
    (base / "alias").unlink()
    (base / "alias").symlink_to(base / "wiki" / "private")


def _move_the_whole_tree(base: Path) -> None:
    (base / "wiki").rename(base / "other" / "wiki")
    (base / "wiki").symlink_to(base / "other" / "wiki")


def _make_the_planned_root(base: Path) -> None:
    (base / "wiki" / "not-made-yet").mkdir()
    (base / "wiki" / "not-made-yet" / "n.md").write_text("x")


def _make_a_page_a_link(base: Path) -> None:
    (base / "wiki" / "one.md").unlink()
    (base / "wiki" / "one.md").symlink_to(base / "wiki" / "private" / "p.md")


@pytest.mark.parametrize(
    "change",
    [
        _swap_folders,
        _move_under_the_excluded_folder,
        _repoint_a_link_in_the_middle,
        _repoint_a_root_link,
        _move_the_whole_tree,
        _make_the_planned_root,
        _make_a_page_a_link,
    ],
)
def test_a_folder_changed_during_a_scan_is_placed_again(tmp_path: Path, change: Any) -> None:
    base, roots, files = _tree(tmp_path)
    memo: dict[Any, Any] = {}
    _agree(files, roots, memo)

    change(base)

    _agree(files, roots, memo)


def test_an_unchanged_folder_is_placed_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base, roots, _files = _tree(tmp_path)
    placed: list[str] = []
    real = paths.names_within

    def placing(path: Any, asked: Any) -> Any:
        placed.append(os.fspath(path))
        return real(path, asked)

    monkeypatch.setattr(paths, "names_within", placing)
    memo: dict[Any, Any] = {}

    for name in ("one.md", "two.md", "one.md"):
        paths.names_within_scanned(base / "wiki" / name, roots, memo)

    assert placed == [os.fspath(base / "wiki")]


# --- through the store -------------------------------------------------------


@pytest.fixture
def as_cli() -> Iterator[None]:
    with storage.acting_as(RequestContext.system("cli")):
        yield


def test_a_page_refused_alone_is_refused_in_a_scan(tmp_path: Path, as_cli: None) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "ok.md").write_text("ok")
    (root / "wiki" / "also.md").write_text("also")
    store = storage.open_facade(storage.load_config(root), root)
    view = storage.dir_view(store.directory("wiki"))
    (root / "wiki" / "out.md").symlink_to(tmp_path / "outside.md")
    (tmp_path / "outside.md").write_text("no")
    ledger = [name for name in ("ok.md", "also.md", "out.md")]

    def answers() -> list[Any]:
        found: list[Any] = []
        for name in ledger:
            try:
                found.append(view.files.read(name))
            except Exception as exc:  # noqa: BLE001 - the kind of refusal is the answer
                found.append(type(exc).__name__)
        return found

    alone = answers()
    memo: dict[Any, Any] = {}
    with storage.scan_checks(memo):
        scanned = answers() + answers()

    assert scanned == alone + alone


def test_the_related_page_index_takes_shared_reads_and_rereads_a_changed_page(
    tmp_path: Path, as_cli: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import relatedness
    from athenaeum.models import parse_frontmatter

    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    for uid in ("u1", "u2", "u3"):
        (root / "wiki" / f"{uid}.md").write_text(
            f"---\nuid: {uid}\nname: {uid} name\n---\nshared words about {uid}\n"
        )
    store = storage.open_facade(storage.load_config(root), root)
    read: list[str] = []
    real = storage.read_file

    def reading(path: Path, *args: Any) -> Any:
        read.append(Path(path).name)
        return real(path, *args)

    monkeypatch.setattr(storage, "read_file", reading)
    with relatedness.sharing_page_reads():
        for page in sorted((root / "wiki").glob("*.md")):
            stamp = relatedness.page_stamp(page)
            relatedness.note_page_read(page, stamp, *parse_frontmatter(page.read_text()))
        (root / "wiki" / "u2.md").write_text("---\nuid: u2\nname: other\n---\nnew words\n")
        shared = relatedness.build_index_from_wiki(store)

    assert read == ["u2.md"]
    plain = relatedness.build_index_from_wiki(store)
    assert plain is not None and shared is not None
    assert (shared._tf, shared._df, shared._postings) == (plain._tf, plain._df, plain._postings)
