# SPDX-License-Identifier: Apache-2.0
"""The run's start reads unchanged pages and contact records from its caches (athenaeum#4190).

Each cached answer is compared with what a full scan gives over the same files.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import contact_index_cache, librarian, pii, storage
from athenaeum.entity_index_cache import cache_path, persisted_records
from athenaeum.models import EntityIndex, PageReadRefusedError
from athenaeum.request_context import RequestContext


@pytest.fixture(autouse=True)
def _as_the_cli() -> Iterator[None]:
    with storage.acting_as(RequestContext.system("cli")):
        yield


def _page(folder: Path, uid: str, name: str, extra: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uid}.md"
    path.write_text(f"---\nuid: {uid}\nname: {name}\ntype: person\n{extra}---\nBody.\n")
    return path


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    for i, name in enumerate(["Alex Widget", "Blair Widget", "Casey Widget"]):
        _page(root / "wiki", f"uid{i}", name, f"aliases:\n  - A{i}\n")
    _page(root / "wiki" / "nested", "ignored", "Never Indexed")
    return root


def _load(root: Path, cache: Path | None, surfaces: tuple[Any, ...] = ()) -> EntityIndex:
    store = storage.open_facade(storage.load_config(root), root)
    reader = store.content_reader()
    read_records = None if cache is None else persisted_records(cache, reader)
    return storage.load_entity_index(store, surfaces, reader=reader, read_records=read_records)


def _facts(index: EntityIndex) -> tuple[Any, ...]:
    return (index._by_name, index._entities, index._by_uid, index._entity_format_paths)


def _same_as_a_full_scan(root: Path, cache: Path, surfaces: tuple[Any, ...] = ()) -> None:
    assert _facts(_load(root, cache, surfaces)) == _facts(_load(root, None, surfaces))


def _edit(wiki: Path) -> None:
    _page(wiki, "uid1", "Blair Gadget")


def _rename(wiki: Path) -> None:
    (wiki / "uid1.md").rename(wiki / "zz-moved.md")


def _delete(wiki: Path) -> None:
    (wiki / "uid1.md").unlink()


def _restore_old_time(wiki: Path) -> None:
    path = wiki / "uid1.md"
    before = path.stat()
    path.write_text(path.read_text().replace("Blair", "Drew "))
    assert path.stat().st_size == before.st_size
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def _replace_file(wiki: Path) -> None:
    path = wiki / "uid1.md"
    before = path.stat()
    other = wiki / "new.tmp"
    other.write_text(path.read_text().replace("Blair", "Drew "))
    os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
    other.replace(path)


def _add(wiki: Path) -> None:
    _page(wiki, "uid9", "Erin Widget")


@pytest.mark.parametrize(
    "change", [_edit, _rename, _delete, _restore_old_time, _replace_file, _add]
)
def test_a_changed_wiki_is_indexed_as_a_full_scan_indexes_it(
    tmp_path: Path, change: Any
) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    _load(root, cache)

    change(root / "wiki")

    _same_as_a_full_scan(root, cache)


@pytest.mark.parametrize(
    "damage",
    [b"", b"{not json", b'{"format": 1, "pages": []}', b"\xff\xfe"],
    ids=["empty", "not-json", "wrong-shape", "not-utf8"],
)
def test_a_damaged_index_cache_is_rebuilt(tmp_path: Path, damage: bytes) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    _load(root, cache)
    cache_path(root / "wiki", cache).write_bytes(damage)

    _same_as_a_full_scan(root, cache)
    assert cache_path(root / "wiki", cache).read_bytes() != damage


def test_unchanged_pages_are_not_read_again_but_one_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    _load(root, cache)
    read: list[str] = []
    real = EntityIndex.read_page_record

    def reading(path: Path, **kwargs: Any) -> Any:
        read.append(path.name)
        return real(path, **kwargs)

    monkeypatch.setattr(EntityIndex, "read_page_record", staticmethod(reading))

    _load(root, cache)

    assert read == ["uid0.md"]


def test_a_surface_is_indexed_from_the_cache_as_a_scan_indexes_it(tmp_path: Path) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    (root / "athenaeum.yaml").write_text(
        "storage:\n  adapters:\n"
        "    shared: {backing_store: markdown, surface_root: shared}\n"
    )
    shared = root / "shared"
    _page(shared / "team", "uid7", "Fran Widget")
    surfaces = (SimpleNamespace(prefix="shared", root=shared),)
    _load(root, cache, surfaces)
    _page(shared / "team", "uid7", "Gale Widget")

    _same_as_a_full_scan(root, cache, surfaces)
    _same_as_a_full_scan(root, cache)
    _same_as_a_full_scan(root, cache, surfaces)


def test_a_read_refused_since_the_cache_was_written_stops_the_load(tmp_path: Path) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    _load(root, cache)
    store = storage.open_facade(storage.load_config(root), root)

    class Refusing:
        def read(self, path: Path) -> bytes:
            raise storage.AccessDenied("read", "wiki", "not-permitted")

    reader: Any = Refusing()

    with pytest.raises(PageReadRefusedError):
        storage.load_entity_index(
            store, reader=reader, read_records=persisted_records(cache, reader)
        )


def test_a_symlinked_page_is_always_read(tmp_path: Path) -> None:
    root, cache = _root(tmp_path), tmp_path / "cache"
    target = _page(root / "wiki" / "nested", "linked", "Hart Widget")
    (root / "wiki" / "uid8.md").symlink_to(target)
    _load(root, cache)
    before = target.stat()
    target.write_text(target.read_text().replace("Hart", "Iris"))
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))

    _same_as_a_full_scan(root, cache)


# --- contact records ---------------------------------------------------------

_ADDRESSES = [f"{n}@example.org" for n in ("alex", "blair", "casey")]


def _record(contacts: Path, stem: str, uid: str, *addresses: str) -> Path:
    contacts.mkdir(parents=True, exist_ok=True)
    path = contacts / f"{stem}.md"
    listed = "".join(f"  - {a}\n" for a in addresses)
    path.write_text(f"---\nuid: {uid}\npii: true\nemails:\n{listed}---\n\nArchival data.\n")
    return path


def _contacts(tmp_path: Path) -> Path:
    contacts = tmp_path / "contacts"
    _record(contacts, "a", "uid0", "alex@example.org")
    _record(contacts, "b", "uid1", "Blair@Example.org", "shared@example.org")
    _record(contacts, "c", "uid1", "casey@example.org", "shared@example.org")
    return contacts


def _cached(contacts: Path, cache: Path) -> pii.ExcludedRecordIndex:
    return contact_index_cache.load_with_stats(contacts, cache, check_access=True)[0]


def _answers(index: pii.ExcludedRecordIndex) -> tuple[Any, ...]:
    asked = [*_ADDRESSES, "shared@example.org", "drew@example.org"]
    uids = ["uid0", "uid1", "uid2"]
    return (
        sorted(index.uids()),
        index.uid_map(),
        [index.all_by_identifier(a) for a in asked],
        [index.by_uid(u) for u in uids],
        [index.all_by_uid(u) for u in uids],
    )


def _as_an_uncached_index(contacts: Path, cache: Path) -> None:
    assert _answers(_cached(contacts, cache)) == _answers(pii.ExcludedRecordIndex(contacts))


@pytest.mark.parametrize(
    "change",
    [
        lambda c: _record(c, "a", "uid0", "drew@example.org"),
        lambda c: (c / "a.md").rename(c / "d.md"),
        lambda c: (c / "b.md").unlink(),
        lambda c: _record(c, "d", "uid2", "drew@example.org"),
        lambda _c: None,
    ],
    ids=["edited", "renamed", "erased", "added", "unchanged"],
)
def test_changed_contact_records_answer_as_an_uncached_index(
    tmp_path: Path, change: Any
) -> None:
    contacts, cache = _contacts(tmp_path), tmp_path / "cache"
    _cached(contacts, cache)

    change(contacts)

    _as_an_uncached_index(contacts, cache)


def test_an_erased_record_leaves_the_cache_file_and_no_address_is_in_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    contacts, cache = _contacts(tmp_path), tmp_path / "cache"
    caplog.set_level(logging.DEBUG)
    _cached(contacts, cache)
    stored = contact_index_cache.cache_path(contacts, cache)
    assert "a.md" in stored.read_text()
    (contacts / "a.md").unlink()

    index = _cached(contacts, cache)

    assert index.all_by_identifier("alex@example.org") == []
    assert "a.md" not in stored.read_text()
    assert "@example.org" not in stored.read_text().lower()
    assert "@example.org" not in caplog.text.lower()


def test_a_damaged_contact_cache_is_rebuilt(tmp_path: Path) -> None:
    contacts, cache = _contacts(tmp_path), tmp_path / "cache"
    _cached(contacts, cache)
    contact_index_cache.cache_path(contacts, cache).write_text("{not json")

    _as_an_uncached_index(contacts, cache)


def test_a_contact_read_refused_since_the_cache_was_written_stops_the_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contacts, cache = _contacts(tmp_path), tmp_path / "cache"
    _cached(contacts, cache)

    def refused(*_args: Any, **_kwargs: Any) -> None:
        raise storage.AccessDenied("read", "excluded", "not-permitted")

    monkeypatch.setattr(pii, "read_bounce_record", refused)

    with pytest.raises(storage.AccessDenied):
        _cached(contacts, cache)


# --- the run -----------------------------------------------------------------


def test_a_dry_run_uses_no_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    ctx: Any = SimpleNamespace(dry_run=True)

    assert librarian._cached_page_records(ctx) is None
    index = librarian._excluded_index(ctx, _contacts(tmp_path))

    assert type(index) is pii.ExcludedRecordIndex
    assert not (tmp_path / "cache").exists()
