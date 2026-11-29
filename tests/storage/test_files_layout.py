# SPDX-License-Identifier: Apache-2.0
"""The files backend writes where today's code writes (athenaeum#3234).

Each namespace's directory is pinned against what the current code does: the
real resolvers (``surface_root_for_class``, ``resolve_store_for_class``,
``EXCLUDED``), the real writers (``quarantine_file``, ``write_stuck_ledger``,
``write_pending_merge``) and the real readers (``load_config``). Nothing here
may move a file: the layout changes only with athenaeum#3227.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from athenaeum.config import resolve_quarantine_max_attempts
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.quarantine import (
    QUARANTINE_DIR_NAME,
    QUARANTINE_LEDGER_FILENAME,
    quarantine_file,
    read_quarantine_ledger,
)
from athenaeum.storage.backend import BackendKeyError, Key
from athenaeum.storage.backends.files import (
    KNOWLEDGE_ROOT_LAYOUT,
    SURFACE_LAYOUT,
    FilesBackend,
)
from athenaeum.storage.loading import load_config
from athenaeum.storage.routing import (
    DEFAULT_ADAPTER_NAME,
    EXCLUDED,
    STORE_RAW_DIRNAME,
    WIKI_MARKDOWN_EMBEDDED,
    resolve_store_for_class,
    surface_root_for_class,
)
from athenaeum.store import StoreKey
from athenaeum.stuck_ledger import STUCK_MANIFEST_NAME, write_stuck_ledger


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "knowledge"


@pytest.fixture
def backend(root: Path) -> FilesBackend:
    return FilesBackend(root, KNOWLEDGE_ROOT_LAYOUT)


def _tree(root: Path) -> set[str]:
    return {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and not p.name.endswith(".tmp")
    }


# -- the whole map, pinned --------------------------------------------------------


def test_one_object_per_namespace_lands_at_todays_path(backend: FilesBackend, root: Path) -> None:
    writes = {
        Key("pages", "people/ada.md"): "wiki/people/ada.md",
        Key("queue", "_pending_merges.md"): "wiki/_pending_merges.md",
        Key("queue", "_pending_questions.md"): "wiki/_pending_questions.md",
        Key("ledgers", "_quarantine.jsonl"): "wiki/_quarantine.jsonl",
        Key("state", "_stuck_files.json"): "wiki/_stuck_files.json",
        Key("quarantine", "src/f.md"): "wiki/_quarantine/src/f.md",
        Key("raw", "auto-memory/scope/f.md"): "raw/auto-memory/scope/f.md",
        Key("raw", f"{STORE_RAW_DIRNAME}/s1/note.md"): "raw/_stores/s1/note.md",
        Key("config", "athenaeum.yaml"): "athenaeum.yaml",
    }
    for key in writes:
        backend.put(key, b"x")
    assert _tree(root) == set(writes.values())


def test_the_directory_names_come_from_the_modules_that_own_them(root: Path) -> None:
    assert KNOWLEDGE_ROOT_LAYOUT["pages"].directory == WIKI_MARKDOWN_EMBEDDED.surface_root
    for namespace in ("queue", "ledgers", "state"):
        assert KNOWLEDGE_ROOT_LAYOUT[namespace].directory == WIKI_MARKDOWN_EMBEDDED.surface_root
    assert KNOWLEDGE_ROOT_LAYOUT["quarantine"].directory == (
        f"{WIKI_MARKDOWN_EMBEDDED.surface_root}/{QUARANTINE_DIR_NAME}"
    )
    assert KNOWLEDGE_ROOT_LAYOUT["raw"].directory == "raw"
    assert KNOWLEDGE_ROOT_LAYOUT["config"].directory == ""
    assert SURFACE_LAYOUT["pages"].directory == ""


# -- pages -------------------------------------------------------------------------


def test_pages_resolve_where_the_real_resolver_and_store_put_them(
    backend: FilesBackend, root: Path
) -> None:
    wiki = surface_root_for_class(None, {}, root)
    assert wiki == root / "wiki"
    store = resolve_store_for_class(None, {}, root)
    local_path_for = store.capabilities.local_path_for
    assert local_path_for is not None

    backend.put(Key("pages", "people/ada.md"), b"from the backend")
    old_path = local_path_for(StoreKey(DEFAULT_ADAPTER_NAME, "people/ada.md"))
    assert old_path == root / "wiki" / "people" / "ada.md"
    assert old_path.read_bytes() == b"from the backend"
    assert store.read(StoreKey(DEFAULT_ADAPTER_NAME, "people/ada.md")) == b"from the backend"

    store.put(StoreKey(DEFAULT_ADAPTER_NAME, "people/bob.md"), b"from the old store")
    assert backend.read(Key("pages", "people/bob.md")) == b"from the old store"


def test_pages_skip_what_the_wiki_scan_skips(backend: FilesBackend, root: Path) -> None:
    backend.put(Key("pages", "people/ada.md"), b"x")
    backend.put(Key("queue", "_pending_merges.md"), b"x")
    backend.put(Key("quarantine", "src/f.md"), b"x")
    backend.put(Key("ledgers", "_drops.jsonl"), b"x")
    listed = [m.key.name for m in backend.list("pages").items]
    assert listed == ["people/ada.md"]


# -- excluded surface (a location of its own) -------------------------------------------


def test_an_excluded_location_is_its_own_root_and_private(root: Path) -> None:
    excluded_root = EXCLUDED.resolve_root(root)
    assert excluded_root == root / "excluded"
    be = FilesBackend(excluded_root, SURFACE_LAYOUT, sensitive=True)
    be.put(Key("pages", "contacts/ada.md"), b"private")
    path = excluded_root / "contacts" / "ada.md"
    assert path.read_bytes() == b"private"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    from athenaeum.store import FilesystemStore

    old = FilesystemStore(root, {"excluded": excluded_root})
    assert old.read(StoreKey("excluded", "contacts/ada.md")) == b"private"


# -- raw, quarantine and ledgers: the real quarantine writer -----------------------------


def test_the_real_quarantine_writer_and_the_backend_agree(
    backend: FilesBackend, root: Path
) -> None:
    wiki, raw_root = root / "wiki", root / "raw"
    backend.put(Key("raw", "src/f.md"), b"raw intake")
    raw_file = SimpleNamespace(path=raw_root / "src" / "f.md", source="src", ref="src/f.md")

    quarantine_file(
        raw_file, wiki_root=wiki, raw_root=raw_root, bound="bytes", detail="d", violations=2
    )

    assert backend.stat(Key("raw", "src/f.md")) is None
    assert backend.read(Key("quarantine", "src/f.md")) == b"raw intake"
    ledger = backend.read(Key("ledgers", QUARANTINE_LEDGER_FILENAME))
    assert json.loads(ledger.splitlines()[0])["quarantine_path"] == "_quarantine/src/f.md"
    assert (wiki / QUARANTINE_LEDGER_FILENAME).read_bytes() == ledger
    # And the real reader sees a ledger the backend appended.
    from athenaeum.storage.backend import append

    append(
        backend,
        Key("ledgers", QUARANTINE_LEDGER_FILENAME),
        b'{"kind":"quarantine","id":"x","ref":"r"}\n',
    )
    assert read_quarantine_ledger(wiki)[-1]["id"] == "x"


# -- queue ----------------------------------------------------------------------------------


def test_the_real_pending_merge_writer_writes_a_queue_object(
    backend: FilesBackend, root: Path
) -> None:
    write_pending_merge(
        root / "wiki" / "_pending_merges.md",
        merge_target_name="Ada",
        sources=["a.md", "b.md"],
        rationale="same person",
        draft_merged_body="body",
        confidence=0.9,
    )
    text = backend.read(Key("queue", "_pending_merges.md"))
    assert text.startswith(b"# Pending Merges")
    # and the real parser reads what the backend now rewrites, unchanged
    backend.put(Key("queue", "_pending_merges.md"), text)
    assert len(parse_pending_merges(root / "wiki" / "_pending_merges.md")) == 1


# -- state ------------------------------------------------------------------------------------


def test_the_real_state_writer_and_the_backend_agree(backend: FilesBackend, root: Path) -> None:
    write_stuck_ledger(root / "wiki", {"raw/a.md": {"attempts": 1}})
    data = backend.read(Key("state", STUCK_MANIFEST_NAME))
    assert json.loads(data)["files"] == {"raw/a.md": {"attempts": 1}}


# -- config -------------------------------------------------------------------------------------


def test_the_real_config_reader_reads_what_the_backend_wrote(
    backend: FilesBackend, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ATHENAEUM_QUARANTINE_MAX_ATTEMPTS", raising=False)
    backend.put(Key("config", "athenaeum.yaml"), b"librarian:\n  quarantine_max_attempts: 7\n")
    assert resolve_quarantine_max_attempts(load_config(root)) == 7


# -- namespaces that share wiki/ ---------------------------------------------------------------


def test_namespaces_sharing_wiki_do_not_list_each_others_objects(
    backend: FilesBackend,
) -> None:
    objects = {
        "pages": "people/ada.md",
        "queue": "_pending_merges.md",
        "ledgers": "_drops.jsonl",
        "state": "_stuck_files.json",
        "quarantine": "src/f.md",
        "raw": "auto-memory/s/f.md",
        "config": "athenaeum.yaml",
    }
    for namespace, name in objects.items():
        backend.put(Key(namespace, name), b"x")
    for namespace, name in objects.items():
        assert [m.key.name for m in backend.list(namespace).items] == [name], namespace


@pytest.mark.parametrize(
    ("namespace", "name"),
    [
        ("pages", "_drops.jsonl"),
        ("pages", "people/_hidden.md"),
        ("pages", "_quarantine/x.md"),
        ("queue", "a.md"),
        ("queue", "_x.jsonl"),
        ("ledgers", "a.jsonl"),
        ("ledgers", "_x.md"),
        ("state", "a.json"),
        ("state", "_x.jsonl"),
        ("config", "other.yaml"),
        ("config", "wiki/x.md"),
        ("queue", "_quarantine/x.md"),
    ],
)
def test_a_name_that_belongs_to_another_namespace_is_refused(
    backend: FilesBackend, root: Path, namespace: str, name: str
) -> None:
    with pytest.raises(BackendKeyError):
        backend.put(Key(namespace, name), b"x")
    assert not root.exists() or _tree(root) == set()
    with pytest.raises(BackendKeyError):
        backend.read(Key(namespace, name))


def test_an_unknown_namespace_is_refused(backend: FilesBackend) -> None:
    with pytest.raises(BackendKeyError):
        backend.put(Key("nonesuch", "x"), b"x")
    with pytest.raises(BackendKeyError):
        backend.list("nonesuch")
