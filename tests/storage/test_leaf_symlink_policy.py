# SPDX-License-Identifier: Apache-2.0
"""The leaf symlink policy of the files backend (athenaeum#3513, item 1).

A symlinked *file* is followed only to a file of the key's own mount and namespace,
and nothing is ever written through one. Before this, ``append`` wrote through any
link that stayed inside the location: a ``raw`` key linked to ``athenaeum.yaml``
appended into the operator's configuration.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from athenaeum.storage import local, paths
from athenaeum.storage.backend import BackendKeyError, Key
from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend


@pytest.fixture(autouse=True)
def _no_store_locations():
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    for directory in ("raw/in", "raw/other", "wiki/people", "wiki/_schema", "rules"):
        (root / directory).mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("owner: me\n")
    return root


@pytest.fixture
def backend(root: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)


RAW = Key("raw", "in/note.md")


# -- reads: followed inside the key's own namespace, refused across ---------------------------


def test_a_link_to_a_file_of_the_same_namespace_is_read_stat_ed_and_listed(
    backend: FilesBackend, root: Path
) -> None:
    (root / "raw/other/real.md").write_bytes(b"real")
    (root / "raw/in/note.md").symlink_to("../other/real.md")
    assert backend.read(RAW) == b"real"
    assert b"".join(backend.read_stream(RAW)) == b"real"
    meta = backend.stat(RAW)
    assert meta is not None and meta.size == 4
    page = backend.list("raw")
    assert sorted(m.key.name for m in page.items) == ["in/note.md", "other/real.md"]
    assert page.skipped == ()


def test_a_page_linked_to_another_page_is_read(backend: FilesBackend, root: Path) -> None:
    (root / "wiki/people/ada.md").write_bytes(b"ada")
    (root / "wiki/alias.md").symlink_to("people/ada.md")
    assert backend.read(Key("pages", "alias.md")) == b"ada"


@pytest.mark.parametrize(
    ("key", "link", "target"),
    [
        # the probe of athenaeum#3513: a raw name that is really the configuration file
        (RAW, "raw/in/note.md", "../../athenaeum.yaml"),
        # the same mount directory (wiki/), another namespace (config)
        (Key("pages", "people/ada.md"), "wiki/people/ada.md", "../_schema/person.md"),
        # the same namespace (config), another mount (wiki/_schema is not the root mount)
        (Key("config", "rules/a.yaml"), "rules/a.yaml", "../wiki/_schema/person.md"),
    ],
)
def test_a_link_that_leaves_the_key_s_own_mount_or_namespace_is_never_read(
    backend: FilesBackend, root: Path, key: Key, link: str, target: str
) -> None:
    (root / "wiki/_schema/person.md").write_bytes(b"schema")
    (root / link).symlink_to(target)
    assert (root / link).read_bytes()  # the link itself is sound: the kernel follows it
    for call in (backend.read, backend.stat, lambda k: b"".join(backend.read_stream(k))):
        with pytest.raises(BackendKeyError, match="outside the location"):
            call(key)
    page = backend.list(key.namespace)
    assert key.name not in [m.key.name for m in page.items]
    assert key.name in page.skipped


def test_a_link_to_a_file_outside_the_location_is_still_refused(
    backend: FilesBackend, root: Path, tmp_path: Path
) -> None:
    (tmp_path / "secret").write_text("keep")
    (root / "raw/in/note.md").symlink_to(tmp_path / "secret")
    with pytest.raises(BackendKeyError, match="outside the location"):
        backend.read(RAW)


# -- writes: never through a link -----------------------------------------------------------


def test_append_never_writes_through_a_link_into_another_namespace(
    backend: FilesBackend, root: Path
) -> None:
    """The probe: ``append`` to a raw key added a line to ``athenaeum.yaml``."""
    (root / "raw/in/note.md").symlink_to("../../athenaeum.yaml")
    with pytest.raises(BackendKeyError):
        backend.append(RAW, b"injected: true\n")
    assert (root / "athenaeum.yaml").read_text() == "owner: me\n"
    assert (root / "raw/in/note.md").is_symlink()


def test_append_never_writes_through_a_link_inside_its_own_namespace(
    backend: FilesBackend, root: Path
) -> None:
    """Readable through the link, and still not written through it."""
    (root / "raw/other/real.md").write_bytes(b"real")
    (root / "raw/in/note.md").symlink_to("../other/real.md")
    assert backend.read(RAW) == b"real"
    with pytest.raises(BackendKeyError, match="never writes through"):
        backend.append(RAW, b"+more")
    assert (root / "raw/other/real.md").read_bytes() == b"real"


def test_put_over_a_link_in_its_own_namespace_replaces_the_link_not_its_target(
    backend: FilesBackend, root: Path
) -> None:
    (root / "raw/other/real.md").write_bytes(b"real")
    (root / "raw/in/note.md").symlink_to("../other/real.md")
    backend.put(RAW, b"new")
    assert not (root / "raw/in/note.md").is_symlink()
    assert (root / "raw/in/note.md").read_bytes() == b"new"
    assert (root / "raw/other/real.md").read_bytes() == b"real"


def test_put_and_delete_over_a_link_into_another_namespace_are_refused(
    backend: FilesBackend, root: Path
) -> None:
    (root / "raw/in/note.md").symlink_to("../../athenaeum.yaml")
    with pytest.raises(BackendKeyError):
        backend.put(RAW, b"new")
    with pytest.raises(BackendKeyError):
        backend.delete(RAW)
    with pytest.raises(BackendKeyError):
        backend.move(RAW, Key("raw", "in/moved.md"))
    assert (root / "raw/in/note.md").is_symlink()
    assert (root / "athenaeum.yaml").read_text() == "owner: me\n"


# -- the primitive: names by identity ---------------------------------------------------------


def test_names_beneath_gives_the_stored_names_from_a_root_down_to_a_directory(
    tmp_path: Path,
) -> None:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "link").symlink_to("a/b")
    root_fd = os.open(tmp_path / "a", os.O_RDONLY)
    try:
        for path, expected in (
            (tmp_path / "a", []),
            (tmp_path / "a" / "b" / "c", ["b", "c"]),
            (tmp_path / "link" / "c", ["b", "c"]),  # the names on disk, not the link's text
            (tmp_path / "elsewhere", None),
            (tmp_path, None),
        ):
            fd = os.open(path, os.O_RDONLY)
            try:
                assert paths.names_beneath(fd, root_fd) == expected, path
            finally:
                os.close(fd)
    finally:
        os.close(root_fd)
