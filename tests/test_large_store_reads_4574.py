# SPDX-License-Identifier: Apache-2.0
"""On a large store the settings are parsed once per text, and a page is read again only
when it changed (athenaeum#4574). Counts, never times. Everything here is invented.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import config_core, raw_screening, storage
from athenaeum.config_core import UnusableConfig
from athenaeum.pending_merges import resolve_source_path, source_content_digest
from athenaeum.prior_rulings import load_prior_rulings
from athenaeum.storage import place
from athenaeum.storage.wiki_dir import DirView
from tests.privacy_support import compile_store, opened, page
from tests.test_page_rules_notes import Counting
from tests.test_routed_type_pages import FIELDS, WHOLE, both, cache, config, store_with

__all__ = ["cache"]

MANY = 300


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    made = store_with(tmp_path, WHOLE)
    for n in range(MANY):
        text = page(f"c{n:03}", "concept", f"Kettle {n}", "Water boils.")
        _put(made / "wiki" / f"c{n:03}-kettle-{n}.md", text)
    for path in (made / "wiki").glob("*.md"):
        _put(path, path.read_text(encoding="utf-8"))
    return made


def _put(path: Path, text: str) -> None:
    """As athenaeum writes a page: under another name first, so that the change time is not
    the modified time."""
    new = path.with_name(f".{path.name}.new")
    new.write_text(text, encoding="utf-8")
    was = new.stat().st_mtime_ns
    os.utime(new, ns=(was - 10**9, was - 10**9))
    new.replace(path)


@pytest.fixture()
def parses(monkeypatch: pytest.MonkeyPatch) -> Iterator[Counter[str]]:
    """How often each text was parsed as YAML."""
    config_core._settings_of.cache_clear()
    found: Counter[str] = Counter()
    parse = yaml.safe_load

    def counted(text: Any) -> Any:
        found[str(text)] += 1
        return parse(text)

    monkeypatch.setattr(yaml, "safe_load", counted)
    yield found
    config_core._settings_of.cache_clear()


@pytest.fixture()
def reads(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """How often each file directly in ``wiki/`` was read."""
    found: Counter[str] = Counter()
    gate = DirView._access

    def counted(self: Any, op: str, name: str = "", **more: Any) -> Any:
        if op == "read" and Path(self._root).name == "wiki":
            found[name] += 1
        return gate(self, op, name, **more)

    monkeypatch.setattr(DirView, "_access", counted)
    return found


@pytest.fixture()
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file written a moment ago counts as one that was left alone for a while."""
    monkeypatch.setattr(place, "_SETTLED_NS", -(10**18))


# -- the settings ------------------------------------------------------------------------------


def test_one_text_is_parsed_once_however_often_it_is_loaded(
    root: Path, parses: Counter[str]
) -> None:
    text = (root / "athenaeum.yaml").read_text(encoding="utf-8")
    for _ in range(5):
        storage.load_config(root)
    assert parses[text] == 1


def test_what_one_caller_changes_no_other_sees(root: Path, parses: Counter[str]) -> None:
    first = storage.load_config(root)
    first["storage"]["routes"].clear()
    first["storage"]["adapters"]["vault"]["surface_root"] = "elsewhere"
    text = (root / "athenaeum.yaml").read_text(encoding="utf-8")
    bare, _why = config_core.settings_in_text(text)
    bare["storage"].clear()
    merged, _why = config_core.parse_config_checked(text, root)
    merged["storage"].clear()
    again = storage.load_config(root)
    assert again["storage"]["routes"] == [WHOLE]
    assert again["storage"]["adapters"]["vault"]["surface_root"] != "elsewhere"
    assert parses[text] == 1


@pytest.mark.parametrize("left", [None, "", "storage:\n"], ids=["gone", "empty", "cut"])
def test_a_file_lost_after_it_was_read_still_stops(root: Path, left: str | None) -> None:
    """The text is looked at every time; only its parsing is saved (athenaeum#4552)."""
    path = root / "athenaeum.yaml"
    before = path.read_text(encoding="utf-8")
    storage.load_config(root)
    if left is None:
        path.unlink()
    else:
        path.write_text(left, encoding="utf-8")
    lost = storage.load_config(root)
    assert isinstance(lost, UnusableConfig)
    assert "checkout" in lost.reason
    path.write_text(before, encoding="utf-8")
    assert storage.load_config(root)["storage"]["routes"] == [WHOLE]


def test_a_changed_text_counts_at_once_with_the_same_size_and_time(root: Path) -> None:
    path = root / "athenaeum.yaml"
    was = path.stat()
    text = path.read_text(encoding="utf-8")
    storage.load_config(root)
    assert "page_type: person" in text
    path.write_text(text.replace("page_type: person", "page_type: recipe"), encoding="utf-8")
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert storage.load_config(root)["storage"]["routes"][0]["page_type"] == "recipe"


def test_a_text_that_cannot_be_used_is_refused_every_time(root: Path) -> None:
    for text in ("a: [1\n", "- a\n", "storage: 3\n", "when: 2026-13-45\n"):
        first = config_core.settings_in_text(text)
        assert first[0] == {}
        assert first[1]
        assert config_core.settings_in_text(text) == first


# -- a loop over stored sources ----------------------------------------------------------------


def _archive(root: Path, count: int) -> None:
    blocks = []
    for n in range(count):
        blocks.append(
            f'## [2026-05-0{n % 9 + 1}] Merge: "Kettle {n}"\n'
            "- [ ] Merge these?\n\n"
            f"**Sources**:\n- /gone/c{n}-a.md\n- /gone/c{n}-b.md\n"
            f"**Source digest**: {'0' * 64}\n"
            "**Archived**: 2026-06-01T00:00:00Z — gate: too far apart\n"
        )
    (root / "wiki" / "_pending_merges_archive.md").write_text(
        "# Archive\n\n" + "\n".join(blocks), encoding="utf-8"
    )


@pytest.fixture()
def loads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every time :mod:`athenaeum.store_boundary` loads the settings."""
    from athenaeum import store_boundary

    found: list[Any] = []
    load = store_boundary.load_config

    def counted(*args: Any, **more: Any) -> Any:
        found.append(args)
        return load(*args, **more)

    monkeypatch.setattr(store_boundary, "load_config", counted)
    return found


def test_sources_that_are_gone_load_the_settings_once_for_all(
    root: Path, loads: list[Any]
) -> None:
    with opened(root) as store:
        source_content_digest([f"/gone/{n}.md" for n in range(20)], store=store)
        assert len(loads) == 1


def test_the_rulings_load_the_settings_once_for_all(
    root: Path, loads: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import pending_merges

    asked = []
    find = pending_merges.resolve_source_path

    def counted(source: str, **more: Any) -> Any:
        asked.append(source)
        return find(source, **more)

    monkeypatch.setattr(pending_merges, "resolve_source_path", counted)
    _archive(root, 20)
    with opened(root) as store:
        load_prior_rulings(store)
    assert len(asked) >= 20
    assert len(loads) == 1


def test_a_source_that_is_there_loads_nothing(root: Path, loads: list[Any]) -> None:
    with opened(root) as store:
        assert resolve_source_path("c001-kettle-1.md", store=store) is not None
    assert loads == []


# -- the search for a page of a private type ---------------------------------------------------


def _first(root: Path, *, remember: bool = True) -> str | None:
    """As a new process does it: nothing is kept in memory between two calls."""
    with opened(root) as store:
        found: str | None = place.private_type_in_wiki(
            store, storage.load_config(root), remember=remember
        )
    return found


@pytest.mark.usefixtures("settled")
def test_a_page_is_read_again_only_when_it_changed(root: Path, reads: Counter[str]) -> None:
    assert _first(root) is None
    assert sum(reads.values()) >= MANY
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) == 0
    changed = root / "wiki" / "c007-kettle-7.md"
    _put(changed, changed.read_text("utf-8").replace("concept", "person"))
    assert _first(root) == changed.name
    assert set(reads) == {changed.name}
    # What comes after it in the folder is not forgotten.
    _put(changed, changed.read_text("utf-8").replace("person", "concept"))
    reads.clear()
    assert _first(root) is None
    assert set(reads) == {changed.name}


@pytest.mark.usefixtures("settled")
def test_a_change_that_keeps_size_and_time_is_seen(root: Path) -> None:
    path = root / "wiki" / "c007-kettle-7.md"
    _put(path, page("c007", "recipe", "Kettle", "Water."))
    was = path.stat()
    assert _first(root) is None
    path.write_text(page("c007", "person", "Kettle", "Water."), encoding="utf-8")
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (was.st_size, was.st_mtime_ns)
    assert _first(root) == path.name


@pytest.mark.usefixtures("settled")
def test_a_page_of_the_type_is_never_remembered_as_harmless(
    root: Path, reads: Counter[str]
) -> None:
    bad = root / "wiki" / "c007-kettle-7.md"
    bad.write_text("---\ntype: [person\n---\n\nText.\n", encoding="utf-8")
    for _ in range(3):
        assert _first(root) == bad.name
    assert reads[bad.name] == 3


@pytest.mark.usefixtures("settled")
def test_another_private_type_has_every_page_read_again(
    root: Path, reads: Counter[str], tmp_path: Path
) -> None:
    assert _first(root) is None
    other = {"page_type": "concept", "to": ["vault"]}
    (root / "athenaeum.yaml").write_text(
        yaml.safe_dump(config(routes=[WHOLE, other], history="git")), encoding="utf-8"
    )
    assert _first(root) == "c000-kettle-0.md"


def test_a_page_written_a_moment_ago_is_not_remembered(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a disk whose clock is coarse a second change could leave the same stamp."""
    monkeypatch.setattr(place, "_SETTLED_NS", 10**18)
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) >= MANY


@pytest.mark.usefixtures("settled")
@pytest.mark.parametrize("how", ["no stamps", "no list", "broken list", "odd list"])
def test_what_cannot_be_told_is_looked_at_again(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    from athenaeum.storage.wiki_dir import _Pages

    assert _first(root) is None
    with opened(root) as store:
        area, name = place._plain_list(store)
        kept = area.locate(name)
    if how == "no stamps":
        monkeypatch.setattr(_Pages, "stamps", lambda self, **how: None)
    elif how == "no list":
        kept.unlink()
    elif how == "broken list":
        kept.write_text("{", encoding="utf-8")
    else:
        said = json.loads(kept.read_text(encoding="utf-8"))
        said["pages"] = list(said["pages"])
        kept.write_text(json.dumps(said), encoding="utf-8")
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) >= MANY


@pytest.mark.usefixtures("settled")
def test_a_link_in_the_folder_has_no_other_page_read_again(
    root: Path, reads: Counter[str], tmp_path: Path
) -> None:
    """A linked page is not listed, so it is not looked at with or without the list."""
    there = tmp_path / "elsewhere.md"
    there.write_text(page("x", "person", "Pot", "Text."), encoding="utf-8")
    (root / "wiki" / "link.md").symlink_to(there)
    (root / "wiki" / "folder").symlink_to(tmp_path)
    assert _first(root, remember=False) is None
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) == 0
    changed = root / "wiki" / "c007-kettle-7.md"
    _put(changed, changed.read_text("utf-8").replace("concept", "person"))
    assert _first(root) == changed.name


@pytest.mark.usefixtures("settled")
def test_a_disk_without_a_change_time_has_every_page_read(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ExFAT and FAT give the modified time for it: a page rewritten in place, with its old
    size and time, keeps its whole stamp."""
    from athenaeum.storage.wiki_dir import _Pages

    stamps = _Pages.stamps

    def without(self: Any, **how: Any) -> Any:
        found = stamps(self, **how)
        return {name: (s[0], s[0], s[2], s[3]) for name, s in found.items()}

    monkeypatch.setattr(_Pages, "stamps", without)
    assert _first(root) is None
    path = root / "wiki" / "c007-kettle-7.md"
    was = path.stat()
    text = path.read_text(encoding="utf-8").replace("type: concept", "type: person ")
    with path.open("r+", encoding="utf-8") as file:
        file.write(text)
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_ino) == (was.st_size, was.st_ino)
    reads.clear()
    assert _first(root) == path.name


def _times(
    monkeypatch: pytest.MonkeyPatch, tells: Any, *, other_disk: frozenset[str] = frozenset()
) -> None:
    """Every page has its change time as its modified time, as on Linux, where one tick of the
    clock covers the write and the rename. *tells* gives ``(modified, changed)`` of the first
    page instead; *other_disk* are pages on another disk than that one."""
    from athenaeum.storage.wiki_dir import _Pages

    stamps = _Pages.stamps

    def same(self: Any, *args: Any, devices: Any = None, **how: Any) -> Any:
        found = {n: (s[1] | 1, s[1] | 1, *s[2:]) for n, s in stamps(self, *args, **how).items()}
        first = min(found)
        found[first] = (*tells(found[first][1]), *found[first][2:])
        if devices is not None:
            devices.update({name: 2 if name in other_disk else 1 for name in found})
        return found

    monkeypatch.setattr(_Pages, "stamps", same)


@pytest.mark.usefixtures("settled")
def test_equal_times_are_trusted_on_a_disk_that_keeps_change_times(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _times(monkeypatch, lambda changed: (changed - 10**9, changed))
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) == 0
    path = root / "wiki" / "c007-kettle-7.md"
    was = path.stat()
    text = path.read_text(encoding="utf-8").replace("type: concept", "type: person ")
    with path.open("r+", encoding="utf-8") as file:
        file.write(text)
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert _first(root) == path.name


def test_equal_times_of_a_moment_ago_are_not_trusted(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second write in the same tick leaves the same stamp, so the wait holds here too."""
    monkeypatch.setattr(place, "_SETTLED_NS", 10**18)
    _times(monkeypatch, lambda changed: (changed - 10**9, changed))
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) >= MANY


@pytest.mark.usefixtures("settled")
def test_a_change_time_in_whole_hundredths_proves_nothing(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """ExFAT and FAT store no finer one. A system may show another than the modified time there
    until it reads the disk again."""
    _times(monkeypatch, lambda changed: (changed - 10**9, changed // 10**7 * 10**7))
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert sum(reads.values()) >= MANY - 1


@pytest.mark.usefixtures("settled")
def test_one_disk_proves_nothing_for_another(
    root: Path, reads: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "c007-kettle-7.md"
    _times(monkeypatch, lambda changed: (changed - 10**9, changed), other_disk=frozenset({name}))
    assert _first(root) is None
    reads.clear()
    assert _first(root) is None
    assert set(reads) == {name}


def test_each_page_is_given_with_its_disk(root: Path) -> None:
    devices: dict[str, int] = {}
    found = storage.dir_view(root / "wiki").pages.stamps(devices=devices)
    assert found
    assert devices == {name: (root / "wiki" / name).stat().st_dev for name in found}


@both
@pytest.mark.usefixtures("settled")
def test_the_list_goes_when_no_type_is_private_any_more(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    assert _first(root) is None
    with opened(root) as store:
        area, name = place._plain_list(store)
    assert area.present(name)
    (root / "athenaeum.yaml").write_text("storage:\n  history: git\n", encoding="utf-8")
    assert _first(root, remember=False) is None
    assert area.present(name)
    assert compile_store(root, Counting({}), monkeypatch, batch=batch) == 0
    assert not area.present(name)


@pytest.mark.usefixtures("settled")
def test_a_list_that_cannot_be_written_stops_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import local

    def full(*args: Any, **more: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(local.Area, "put", full)
    assert _first(root) is None


@pytest.mark.usefixtures("settled")
def test_only_a_run_writes_the_list(root: Path) -> None:
    from athenaeum.doctor import check_held_notes

    with opened(root) as store:
        check_held_notes(store, storage.load_config(root), root / "wiki")
        area, name = place._plain_list(store)
        assert not area.present(name)
        raw_screening.screen_raw_intake(store, storage.load_config(root))
        assert area.present(name)


@pytest.mark.usefixtures("settled")
def test_a_second_screening_reads_no_page_and_still_holds(root: Path, reads: Counter[str]) -> None:
    """What the run uses it for: a page of the type makes new notes wait (athenaeum#3174)."""

    def waits() -> bool:
        with opened(root) as store:
            return raw_screening._private_types_in_wiki(store, storage.load_config(root))

    assert waits() is False
    reads.clear()
    assert waits() is False
    assert sum(reads.values()) == 0
    (root / "wiki" / "zz.md").write_text(page("zz", "person", "Kit", "Text."), encoding="utf-8")
    assert waits() is True


@pytest.mark.usefixtures("settled")
def test_a_run_over_many_pages_parses_once_and_looks_at_a_page_once(
    root: Path, parses: Counter[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    text = (root / "athenaeum.yaml").read_text(encoding="utf-8")
    judged: list[str] = []
    judge = place.raw_file_types

    def counted(name: str, said: str) -> Any:
        judged.append(name)
        return judge(name, said)

    monkeypatch.setattr(place, "raw_file_types", counted)
    assert compile_store(root, Counting({}), monkeypatch, batch=False) == 0
    assert parses[text] == 1
    assert len([name for name in judged if name.endswith(".md")]) >= MANY
    assert len(judged) == len(set(judged))
    judged.clear()
    assert compile_store(root, Counting({}), monkeypatch, batch=False) == 0
    assert parses[text] == 1
    assert judged == []


def test_without_a_private_type_no_page_is_read(
    tmp_path: Path, cache: Path, reads: Counter[str]
) -> None:
    made = store_with(tmp_path, FIELDS)
    assert _first(made) is None
    assert sum(reads.values()) == 0
