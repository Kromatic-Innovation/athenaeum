# SPDX-License-Identifier: Apache-2.0
"""The off-store writer on ``local.export(...)``: create-only, swap, delete (athenaeum#3922).

These are the writes to an operator-named path no store owns. Each keeps the guarantee the
directory-view write it replaces had: a create never replaces, a swap never overwrites a
change it did not read, a delete of nothing is not an error.
"""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

import pytest

from athenaeum.storage import local


@pytest.fixture(autouse=True)
def _no_store_locations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local, "_STORE_LOCATIONS", [])


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _litter(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


class TestCreateOnly:
    def test_creates_the_file_and_its_parents(self, tmp_path: Path) -> None:
        target = tmp_path / "a" / "b" / "report.md"
        local.export(target).create_only("hello")
        assert target.read_text(encoding="utf-8") == "hello"
        assert _litter(target.parent) == ["report.md"]

    def test_an_existing_file_is_never_replaced(self, tmp_path: Path) -> None:
        target = tmp_path / "report.md"
        target.write_text("theirs", encoding="utf-8")
        with pytest.raises(local.VersionConflict):
            local.export(target).create_only(b"mine")
        assert target.read_text(encoding="utf-8") == "theirs"
        assert _litter(tmp_path) == ["report.md"]

    def test_a_file_created_at_the_last_moment_is_never_replaced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No check precedes the write that a creator could slip in behind: the link step
        itself refuses a taken name."""
        target = tmp_path / "report.md"
        real_link = os.link

        def link_after_a_rival(src: str, dst: str, **kwargs: object) -> None:
            target.write_text("rival", encoding="utf-8")
            real_link(src, dst, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(os, "link", link_after_a_rival)
        with pytest.raises(local.VersionConflict):
            local.export(target).create_only("mine")
        assert target.read_text(encoding="utf-8") == "rival"
        assert _litter(tmp_path) == ["report.md"]

    def test_racing_creators_have_exactly_one_winner(self, tmp_path: Path) -> None:
        target = tmp_path / "report.md"
        outcomes: list[str] = []

        def create(i: int) -> None:
            try:
                local.export(target).create_only(f"writer {i}")
                outcomes.append("won")
            except local.VersionConflict:
                outcomes.append("lost")

        threads = [threading.Thread(target=create, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count("won") == 1 and outcomes.count("lost") == 7
        assert _litter(tmp_path) == ["report.md"]

    def test_private_makes_a_new_file_0600(self, tmp_path: Path) -> None:
        target = tmp_path / "x.md"
        local.export(target).create_only("a", private=True)
        assert _mode(target) == 0o600

    def test_refuses_a_path_inside_a_store_location(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = tmp_path / "store"
        store.mkdir()
        local.register_store_location(store)
        with pytest.raises(local.LocalRefusal):
            local.export(store / "x.md").create_only("a")
        assert not (store / "x.md").exists()


class TestSwap:
    def test_replaces_the_file_at_the_version_read(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_text("one", encoding="utf-8")
        data, version = local.export(target).read_versioned() or (b"", "")
        assert data == b"one"
        local.export(target).swap("two", expect=version)
        assert target.read_text(encoding="utf-8") == "two"
        assert _litter(tmp_path) == ["docs.md"]

    def test_version_of_matches_read_versioned(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_bytes(b"abc")
        _, version = local.export(target).read_versioned() or (b"", "")
        assert version == local.Export.version_of(b"abc")

    def test_a_change_since_the_read_is_a_conflict_and_is_kept(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_text("one", encoding="utf-8")
        _, version = local.export(target).read_versioned() or (b"", "")
        target.write_text("changed by someone else", encoding="utf-8")
        with pytest.raises(local.VersionConflict):
            local.export(target).swap("mine", expect=version)
        assert target.read_text(encoding="utf-8") == "changed by someone else"
        assert _litter(tmp_path) == ["docs.md"]

    def test_a_file_that_is_gone_is_a_conflict(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_text("one", encoding="utf-8")
        _, version = local.export(target).read_versioned() or (b"", "")
        target.unlink()
        with pytest.raises(local.VersionConflict):
            local.export(target).swap("mine", expect=version)
        assert not target.exists()

    def test_a_missing_directory_is_a_conflict(self, tmp_path: Path) -> None:
        with pytest.raises(local.VersionConflict):
            local.export(tmp_path / "nope" / "docs.md").swap("x", expect="v")

    def test_expect_none_is_create_only(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        local.export(target).swap("new", expect=None)
        assert target.read_text(encoding="utf-8") == "new"
        with pytest.raises(local.VersionConflict):
            local.export(target).swap("again", expect=None)

    def test_the_file_keeps_its_mode(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_text("one", encoding="utf-8")
        target.chmod(0o640)
        _, version = local.export(target).read_versioned() or (b"", "")
        local.export(target).swap("two", expect=version)
        assert _mode(target) == 0o640

    def test_racing_swaps_at_one_version_have_exactly_one_winner(self, tmp_path: Path) -> None:
        target = tmp_path / "docs.md"
        target.write_text("start", encoding="utf-8")
        _, version = local.export(target).read_versioned() or (b"", "")
        outcomes: list[str] = []

        def swap(i: int) -> None:
            try:
                local.export(target).swap(f"writer {i}", expect=version)
                outcomes.append("won")
            except local.VersionConflict:
                outcomes.append("lost")

        threads = [threading.Thread(target=swap, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count("won") == 1 and outcomes.count("lost") == 7
        assert _litter(tmp_path) == ["docs.md"]

    def test_refuses_a_path_inside_a_store_location(self, tmp_path: Path) -> None:
        store = tmp_path / "store"
        store.mkdir()
        (store / "x.md").write_text("a", encoding="utf-8")
        local.register_store_location(store)
        with pytest.raises(local.LocalRefusal):
            local.export(store / "x.md").swap("b", expect="v")
        assert (store / "x.md").read_text(encoding="utf-8") == "a"


class TestDelete:
    def test_removes_a_present_file(self, tmp_path: Path) -> None:
        target = tmp_path / "stale.json"
        target.write_text("{}", encoding="utf-8")
        assert local.export(target).delete() is True
        assert not target.exists()

    def test_an_absent_file_is_not_an_error(self, tmp_path: Path) -> None:
        assert local.export(tmp_path / "stale.json").delete() is False

    def test_an_absent_directory_is_not_an_error(self, tmp_path: Path) -> None:
        assert local.export(tmp_path / "nope" / "stale.json").delete() is False

    def test_removes_a_symlink_not_its_target(self, tmp_path: Path) -> None:
        real = tmp_path / "real.json"
        real.write_text("{}", encoding="utf-8")
        link = tmp_path / "stale.json"
        link.symlink_to(real)
        assert local.export(link).delete() is True
        assert not link.is_symlink() and real.exists()

    def test_a_directory_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "d").mkdir()
        with pytest.raises(local.LocalRefusal):
            local.export(tmp_path / "d").delete()
        assert (tmp_path / "d").is_dir()

    def test_refuses_a_path_inside_a_store_location(self, tmp_path: Path) -> None:
        store = tmp_path / "store"
        store.mkdir()
        (store / "x.md").write_text("a", encoding="utf-8")
        local.register_store_location(store)
        with pytest.raises(local.LocalRefusal):
            local.export(store / "x.md").delete()
        assert (store / "x.md").exists()
