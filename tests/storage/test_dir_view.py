# SPDX-License-Identifier: Apache-2.0
"""``storage.dir_view``: the directory view for path-only callers (athenaeum#3517)."""

from __future__ import annotations

import inspect
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local, wiki_dir
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import ANY, BackendKeyError, ConflictError, NotFoundError
from athenaeum.storage.screen import ScreeningError
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    facade,
)
from tests.storage.test_screening import NOTE, PRIVATE, ROUTED, SentinelClassifier
from tests.storage.test_screening import config as screening_config

DEFAULT = "wiki-markdown-embedded"

#: A files-backed sensitive location beside the default one.
SENSITIVE_FILES: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backing_store": "markdown",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
            }
        },
    }
}


def names(metas: list[Any]) -> list[str]:
    return [m.key.name for m in metas]


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def _plain_umask() -> Any:
    old = os.umask(0o022)
    yield
    os.umask(old)


# -- the files space ----------------------------------------------------------------


def test_files_space_round_trips_underscore_and_non_md_names(tmp_path: Path) -> None:
    root = tmp_path / "elsewhere"
    files = storage.dir_view(root).files
    wanted = {
        "_pending_questions.md": b"q\n",
        "_verdicts/2026-11.jsonl": b'{"a": 1}\n',
        "registry-body-emails.json": b"{}",
    }
    for name, data in wanted.items():
        assert files.read(name) is None and files.meta(name) is None
        version = files.put(name, data)
        assert files.read(name) == data
        meta = files.meta(name)
        assert meta is not None and meta.version == version and meta.size == len(data)
        assert (root / name).read_bytes() == data
    assert names(files.list()) == sorted(wanted)
    assert names(files.list("_verdicts/")) == ["_verdicts/2026-11.jsonl"]
    assert names(files.list(recursive=False)) == [
        "_pending_questions.md",
        "registry-body-emails.json",
    ]
    assert names(files.list(pattern="*.json")) == ["registry-body-emails.json"]
    assert names(files.list("_verdicts/", pattern="2026-*.jsonl")) == ["_verdicts/2026-11.jsonl"]
    assert files.dirs() == ["_verdicts"]
    assert files.read("_pending_questions.md", 1) == b"q"
    stamp = files.stamp("registry-body-emails.json")
    on_disk = (root / "registry-body-emails.json").stat()
    assert stamp == storage.Stamp(
        2, on_disk.st_mtime_ns, on_disk.st_ctime_ns, on_disk.st_ino, stat.S_IMODE(on_disk.st_mode)
    )
    assert files.stamp("absent") is None and files.stamp("_verdicts") is None
    for name in wanted:
        assert files.delete(name) is True
        assert files.delete(name) is False
        assert not (root / name).exists()
    assert files.list() == []


def test_files_list_leaves_out_git_and_temporary_files(tmp_path: Path) -> None:
    root = tmp_path / "s"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_bytes(b"x")
    (root / ".a.md.abcdefgh.tmp").write_bytes(b"x")
    (root / "a.md").write_bytes(b"x")
    assert names(storage.dir_view(root).files.list()) == ["a.md"]


def test_a_missing_directory_reads_as_empty_and_is_not_created(tmp_path: Path) -> None:
    root = tmp_path / "absent"
    view = storage.dir_view(root)
    assert view.present() is False and view.exists() is False
    assert view.files.read("a") is None and view.files.meta("a") is None
    assert view.files.stamp("a") is None
    assert view.files.list() == [] and view.files.dirs() == []
    assert view.pages.list(hidden=True) == [] and view.schema.list() == []
    assert view.files.delete("a") is False and view.remove_empty_dir("d") is False
    assert not root.exists()
    assert view.ensure_dir() is True and view.present() and view.ensure_dir() is False
    assert view.ensure_dir("d/e") is True and (root / "d" / "e").is_dir()
    assert view.remove_empty_dir("d/e") is True and not (root / "d" / "e").exists()


def test_append_is_byte_exact_durable_and_0644(tmp_path: Path, monkeypatch: Any) -> None:
    root = tmp_path / "dir-a"
    files = storage.dir_view(root).files
    synced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    files.append("_log/x.jsonl", b"one\r\n")
    assert synced
    files.append("_log/x.jsonl", b"\xfftwo")
    assert (root / "_log" / "x.jsonl").read_bytes() == b"one\r\n\xfftwo"
    assert mode(root / "_log" / "x.jsonl") == 0o644
    (root / "private").write_bytes(b"")
    (root / "private").chmod(0o600)
    files.append("private", b"x")
    assert mode(root / "private") == 0o600
    files.append("tight", b"x", mode=0o600)
    assert mode(root / "tight") == 0o600


def test_put_new_file_is_0600_and_keeps_existing_mode(tmp_path: Path) -> None:
    root = tmp_path / "s"
    files = storage.dir_view(root).files
    files.put("a.json", b"1")
    assert mode(root / "a.json") == 0o600
    files.put("b.json", b"1", mode=0o644)
    assert mode(root / "b.json") == 0o644
    files.put("b.json", b"2")
    assert mode(root / "b.json") == 0o644 and (root / "b.json").read_bytes() == b"2"
    files.put("c.json", b"1", modified=1_700_000_000.0)
    assert (root / "c.json").stat().st_mtime == 1_700_000_000.0


def test_read_versioned_pairs_the_bytes_with_a_version_put_accepts(tmp_path: Path) -> None:
    view = storage.dir_view(tmp_path)
    assert view.files.read_versioned("a.txt") is None
    assert view.pages.read_versioned("p.md") is None
    view.files.put("a.txt", b"one")
    view.pages.put("p.md", b"page")
    data, version = view.files.read_versioned("a.txt")  # type: ignore[misc]
    assert data == b"one" and version == view.files.meta("a.txt").version  # type: ignore[union-attr]
    # A write after the read is a conflict at the versioned put, never a lost update.
    view.files.put("a.txt", b"two")
    with pytest.raises(ConflictError):
        view.files.put("a.txt", b"mine", expect=version)
    assert view.files.read("a.txt") == b"two"
    page, page_version = view.pages.read_versioned("p.md")  # type: ignore[misc]
    assert page == b"page"
    view.pages.put("p.md", b"next", expect=page_version)


def test_stamp_carries_the_mode_and_put_can_restore_it_with_the_time(tmp_path: Path) -> None:
    view = storage.dir_view(tmp_path)
    view.files.put("a.txt", b"x", mode=0o640, modified=1_600_000_000.0)
    stamp = view.files.stamp("a.txt")
    assert stamp is not None and stamp.mode == 0o640
    assert stamp.mtime_ns == 1_600_000_000 * 1_000_000_000
    view.files.put("b.txt", b"x", mode=stamp.mode, modified=stamp.mtime_ns / 1e9)
    copy = view.files.stamp("b.txt")
    assert copy is not None and (copy.mode, copy.mtime_ns) == (stamp.mode, stamp.mtime_ns)


def test_put_create_only_conflicts(tmp_path: Path) -> None:
    files = storage.dir_view(tmp_path / "s").files
    v1 = files.put("a", b"1", expect=None)
    with pytest.raises(ConflictError):
        files.put("a", b"2", expect=None)
    assert files.read("a") == b"1"
    v2 = files.put("a", b"2", expect=v1)
    with pytest.raises(ConflictError):
        files.put("a", b"3", expect=v1)
    with pytest.raises(ConflictError):
        files.delete("a", expect=v1)
    assert files.delete("a", expect=v2) is True


# -- pages ------------------------------------------------------------------------------


@pytest.mark.parametrize("dirname", ["s", "dir-a", "elsewhere"])
def test_pages_list_hidden_matches_rglob_name_filter(tmp_path: Path, dirname: str) -> None:
    root = tmp_path / dirname
    for rel in ("a.md", "_quarantine/q.md", ".x/y.md", "_index.md", "notes.txt"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(rel.encode())
    pages = storage.dir_view(root).pages
    rglob = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*.md")
        if p.is_file() and not p.name.startswith("_")
    )
    assert names(pages.list(hidden=True)) == rglob == [".x/y.md", "_quarantine/q.md", "a.md"]
    assert names(pages.list()) == ["a.md"]
    assert names(pages.list("_quarantine/", hidden=True)) == ["_quarantine/q.md"]
    for name in rglob:  # every listed name is readable, writable and deletable as a page
        assert pages.read(name) == name.encode()
        assert pages.meta(name) is not None
        pages.put(name, b"new")
        assert (root / name).read_bytes() == b"new"
    with pytest.raises(BackendKeyError):
        pages.read("_index.md")
    with pytest.raises(BackendKeyError):
        pages.put("notes.txt", b"x")
    # a hidden listing returns _schema/*.md too; those are not read as pages
    (root / "_schema").mkdir()
    (root / "_schema" / "types.md").write_bytes(b"t")
    assert "_schema/types.md" in names(pages.list(hidden=True))
    with pytest.raises(BackendKeyError, match="schema.read or files.read"):
        pages.read("_schema/types.md")
    view = storage.dir_view(root)
    assert view.schema.read("types.md") == view.files.read("_schema/types.md") == b"t"


def test_pages_delete_and_files_move(tmp_path: Path) -> None:
    root = tmp_path / "s"
    view = storage.dir_view(root)
    view.pages.put("people/ada.md", b"ada")
    assert view.pages.delete("people/ada.md") is True
    assert view.pages.delete("people/ada.md") is False
    assert view.pages.delete("_quarantine/gone.md") is False
    with pytest.raises(BackendKeyError):
        view.pages.delete("_index.md")

    view.files.put("a.json", b"a")
    view.files.put("b.json", b"b")
    view.files.move("a.json", "sub/c.json")
    assert not (root / "a.json").exists() and (root / "sub" / "c.json").read_bytes() == b"a"
    with pytest.raises(ConflictError):
        view.files.move("b.json", "sub/c.json")
    assert (root / "b.json").read_bytes() == b"b"
    view.files.move("b.json", "sub/c.json", overwrite=True)
    assert not (root / "b.json").exists() and (root / "sub" / "c.json").read_bytes() == b"b"
    with pytest.raises(NotFoundError):
        view.files.move("absent", "x")
    (root / "d").mkdir()
    assert view.files.delete("d") is False and (root / "d").is_dir()  # never a directory


def test_schema_list(tmp_path: Path) -> None:
    root = tmp_path / "s"
    (root / "_schema" / "sub").mkdir(parents=True)
    (root / "_schema" / "types.md").write_bytes(b"t")
    (root / "_schema" / "sub" / "x.yaml").write_bytes(b"x")
    schema = storage.dir_view(root).schema
    assert names(schema.list()) == ["sub/x.yaml", "types.md"]
    assert names(schema.list("sub/")) == ["sub/x.yaml"]
    assert schema.read("types.md") == b"t"


# -- containment ------------------------------------------------------------------------


def test_escape_names_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "s"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_bytes(b"secret")
    (tmp_path / "out").write_bytes(b"out")
    view = storage.dir_view(root)
    for bad in ("/etc/passwd", str(tmp_path / "out"), "../out", "a/../../out", ".git/config", ""):
        for call in (
            lambda n: view.files.read(n),
            lambda n: view.files.meta(n),
            lambda n: view.files.stamp(n),
            lambda n: view.files.put(n, b"x"),
            lambda n: view.files.append(n, b"x"),
            lambda n: view.files.delete(n),
            lambda n: view.files.move("a", n),
            lambda n: view.files.move(n, "a"),
        ):
            with pytest.raises(BackendKeyError):
                call(bad)
    with pytest.raises(BackendKeyError):
        view.ensure_dir("../d")
    with pytest.raises(BackendKeyError):
        view.remove_empty_dir(".git")
    assert (tmp_path / "out").read_bytes() == b"out"
    assert (root / ".git" / "config").read_bytes() == b"secret"


def _linked(tmp_path: Path) -> tuple[Path, Path]:
    root, ext = tmp_path / "raw", tmp_path / "projects"
    (ext / "scope" / "memory").mkdir(parents=True)
    (ext / "scope" / "memory" / "m.md").write_bytes(b"memory")
    (root / "auto-memory").mkdir(parents=True)
    (root / "auto-memory" / "scope").symlink_to(ext / "scope" / "memory", target_is_directory=True)
    return root, ext


def test_symlinked_directory_is_refused_without_external_root(tmp_path: Path) -> None:
    root, ext = _linked(tmp_path)
    (root / "auto-memory" / "x").write_bytes(b"x")
    view = storage.dir_view(root)
    assert view.files.read("auto-memory/scope/m.md") is None
    assert view.files.meta("auto-memory/scope/m.md") is None
    assert names(view.files.list()) == ["auto-memory/x"] and view.pages.list(hidden=True) == []
    with pytest.raises(BackendKeyError):
        view.files.put("auto-memory/scope/new.md", b"x")
    with pytest.raises(BackendKeyError):
        view.files.append("auto-memory/scope/m.md", b"x")
    with pytest.raises(BackendKeyError):
        view.files.delete("auto-memory/scope/m.md")
    with pytest.raises(NotFoundError):  # the source reads as absent: nothing is moved
        view.files.move("auto-memory/scope/m.md", "m.md")
    with pytest.raises(BackendKeyError):
        view.files.move("auto-memory/x", "auto-memory/scope/y")
    assert sorted(p.name for p in (ext / "scope" / "memory").iterdir()) == ["m.md"]
    assert (ext / "scope" / "memory" / "m.md").read_bytes() == b"memory"
    # an external root that is some other directory changes nothing
    other = tmp_path / "other"
    other.mkdir()
    assert names(storage.dir_view(root, external_roots=[other]).files.list()) == ["auto-memory/x"]


def test_symlinked_directory_is_followed_into_declared_external_root(tmp_path: Path) -> None:
    root, ext = _linked(tmp_path)
    for declared in (ext, ext / "scope" / "memory"):  # the root, or exactly the target
        view = storage.dir_view(root, external_roots=[declared])
        assert view.files.read("auto-memory/scope/m.md") == b"memory"
        assert names(view.files.list()) == ["auto-memory/scope/m.md"]
        assert names(view.pages.list()) == ["auto-memory/scope/m.md"]
        assert view.files.dirs("auto-memory") == ["auto-memory/scope"]
        view.files.put("auto-memory/scope/new.md", b"new")
        assert (ext / "scope" / "memory" / "new.md").read_bytes() == b"new"
        assert view.files.delete("auto-memory/scope/new.md") is True
        with pytest.raises(BackendKeyError):  # never above the directory the link names
            view.files.read("auto-memory/scope/../../x")


def test_symlinked_leaf_is_never_followed_out(tmp_path: Path) -> None:
    root = tmp_path / "s"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    (root / "leak").symlink_to(outside)
    view = storage.dir_view(root)
    with pytest.raises(BackendKeyError):
        view.files.read("leak")
    with pytest.raises(BackendKeyError):
        view.files.put("leak", b"x")
    with pytest.raises(BackendKeyError):
        view.files.append("leak", b"x")
    assert view.files.stamp("leak") is None
    assert view.files.list() == []
    assert outside.read_bytes() == b"outside"
    assert view.files.delete("leak") is True  # the link itself, never its target
    assert outside.read_bytes() == b"outside" and not (root / "leak").is_symlink()


def test_home_filesystem_root_and_cache_root_are_refused(tmp_path: Path, monkeypatch: Any) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    for refused in ("/", Path.home(), cache, cache / "inner" / "deeper"):
        with pytest.raises(local.LocalRefusal):
            storage.dir_view(refused)
    with pytest.raises(local.LocalRefusal):
        storage.read_file(cache / "state.json")
    storage.dir_view(tmp_path / "beside")  # a sibling of the cache root is fine


# -- binding to the owning facade -------------------------------------------------------


def test_bound_view_asks_the_owning_authorizer_and_audits(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer(deny={("put", DEFAULT), ("delete", DEFAULT)})
    # athenaeum#4171: this asserts a row per read, so ask for rows, not per-run counts.
    config = {**SENSITIVE_FILES, "access_ledgers": {"own_reads": "rows"}}
    store = facade(tmp_path, config, authorizer=authorizer)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(exist_ok=True)
    (root / "wiki" / "a.md").write_bytes(b"a")
    (root / "vault" / "s.md").write_bytes(b"secret")
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache")
    with acting_as(Caller.system("cli")):
        wiki = storage.dir_view(root / "wiki")
        with pytest.raises(AccessDenied):
            wiki.files.put("_pending_merges.md", b"x")
        with pytest.raises(AccessDenied):
            wiki.pages.put("b.md", b"x")
        with pytest.raises(AccessDenied):
            wiki.files.append("_log.jsonl", b"x")
        with pytest.raises(AccessDenied):
            wiki.files.move("a.md", "c.md")
        with pytest.raises(AccessDenied):
            wiki.pages.delete("a.md")
        with pytest.raises(AccessDenied):
            storage.write_file(root / "wiki" / "d.md", b"x")
        assert sorted(p.name for p in (root / "wiki").iterdir()) == ["a.md"]
        assert wiki.pages.read("a.md") == b"a"  # reading is allowed
        assert {(op, loc) for _c, op, loc in authorizer.asked} >= {
            ("put", DEFAULT),
            ("read", DEFAULT),
        }
        assert all(c.label() == "system:cli" for c, _op, _loc in authorizer.asked)

        assert audit.read() == []  # the default location is not sensitive
        assert storage.dir_view(root / "vault").files.read("s.md") == b"secret"
        (row,) = audit.read()
        assert (row["op"], row["location"], row["outcome"]) == ("read", "vault", "granted")
        assert row["principal"] == "system:cli" and "secret" not in str(row)

        # Counter-example: no facade owns this directory, so nobody is asked.
        asked = len(authorizer.asked)
        other = storage.dir_view(tmp_path / "unrelated")
        other.files.put("x.md", b"x")
        assert other.files.read("x.md") == b"x" and other.files.delete("x.md")
        assert len(authorizer.asked) == asked and len(audit.read()) == 1
    del store


def test_a_new_file_in_a_sensitive_location_is_0600(tmp_path: Path) -> None:
    """Fail closed: the caller's mode never loosens a new file in a sensitive location."""
    store = facade(tmp_path, SENSITIVE_FILES)
    root = tmp_path / "knowledge"
    (root / "vault" / "old.jsonl").write_bytes(b"")
    (root / "vault" / "old.jsonl").chmod(0o644)
    with acting_as(Caller.system("cli")):
        vault = storage.dir_view(root / "vault").files
        vault.append("_log.jsonl", b"x")
        vault.append("_asked.jsonl", b"x", mode=0o644)
        vault.put("a.json", b"x")
        vault.put("b.json", b"x", mode=0o644)
        storage.append_file(root / "vault" / "c.jsonl", b"x")
        storage.write_file(root / "vault" / "d.json", b"x", mode=0o644)
        for name in ("_log.jsonl", "_asked.jsonl", "a.json", "b.json", "c.jsonl", "d.json"):
            assert mode(root / "vault" / name) == 0o600, name
        vault.append("old.jsonl", b"x")  # an append leaves an existing file's mode alone
        assert mode(root / "vault" / "old.jsonl") == 0o644
        vault.put("old.jsonl", b"y")  # a rewrite is a new file: 0600, as the facade's put
        assert mode(root / "vault" / "old.jsonl") == 0o600
        # Counter-example: the location beside it is not sensitive and is unchanged.
        wiki = storage.dir_view(root / "wiki").files
        wiki.append("_log.jsonl", b"x")
        wiki.put("b.json", b"x", mode=0o644)
        assert mode(root / "wiki" / "_log.jsonl") == 0o644
        assert mode(root / "wiki" / "b.json") == 0o644
    del store


def test_a_bound_view_call_with_no_caller_is_refused(tmp_path: Path) -> None:
    """athenaeum#3225: a view call with no ambient caller refuses, as a facade call does;
    the authorizer is never asked and nothing is audited."""
    authorizer = RecordingAuthorizer()
    store = facade(tmp_path, SENSITIVE_FILES, authorizer=authorizer)
    root = tmp_path / "knowledge"
    (root / "vault" / "s.md").write_bytes(b"secret")
    with acting_as(None), pytest.raises(storage.NoCallerError):
        storage.dir_view(root / "vault").files.read("s.md")
    assert authorizer.asked == []
    assert local.ledger("access_audit", cache_dir=tmp_path / "cache").read() == []
    view = storage.dir_view(root / "wiki")
    with acting_as(None):
        with pytest.raises(storage.NoCallerError):
            view.files.put("x.md", b"x")
        with pytest.raises(storage.NoCallerError):
            view.files.read("x.md")
    assert view.files.read("x.md") is None  # the suite's ambient test caller is named
    del store


def _vault_record_names(store: Any) -> list[str]:
    page = store._locations["vault"].backend.list("pages", "sensitivity/")
    return sorted(meta.key.name for meta in page.items)


def test_route_write_through_a_view_is_screened_like_the_facade(tmp_path: Path) -> None:
    """athenaeum#3225: a ``route`` object written through a view gets the facade's screen."""
    store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
    root = tmp_path / "knowledge"
    note = NOTE.encode()
    with acting_as(Caller.system("cli")):
        store.pages.put("screened.md", note)
        by_facade = (root / "wiki" / "screened.md").read_bytes()
        (record,) = _vault_record_names(store)
        assert by_facade != note and ROUTED.encode() not in by_facade
        assert PRIVATE.encode() not in by_facade  # a class with no vault is discarded

        assert storage.dir_view(root / "wiki").pages.put("screened.md", note)
        assert (root / "wiki" / "screened.md").read_bytes() == by_facade  # identical bytes
        assert _vault_record_names(store) == [record]  # one record: the same one, not another

        # A view rooted elsewhere, and a ledger row, reach the same screen.
        storage.dir_view(root).pages.put("wiki/screened.md", note)
        assert (root / "wiki" / "screened.md").read_bytes() == by_facade
        assert _vault_record_names(store) == [record]
        storage.dir_view(root / "wiki").files.append(
            "_drops.jsonl", (json.dumps({"excerpt": ROUTED}) + "\n").encode()
        )
        assert ROUTED.encode() not in (root / "wiki" / "_drops.jsonl").read_bytes()
        assert len(_vault_record_names(store)) == 2  # the ledger row's own record

        # Counter-example: bytes that hold nothing private are stored byte for byte.
        clean = b"- met on Tuesday\r\n- caf\xc3\xa9\n"
        storage.dir_view(root / "wiki").pages.put("clean.md", clean)
        assert (root / "wiki" / "clean.md").read_bytes() == clean
    # the audit recorded what was then applied
    outcomes = {
        r["artifact"]: r["outcome"] for r in wiki_dir.privacy_audit_rows(tmp_path / "cache")
    }
    assert outcomes["screened.md"] == "would_rewrite" and outcomes["clean.md"] == "unchanged"


def test_a_vault_record_outside_a_declared_vault_is_stored_untouched(tmp_path: Path) -> None:
    """athenaeum#3225 (athenaeum#3522 audit group ``vault/sensitivity/<class>/<id>.md``): a
    vault record that no namespace owns is a private value by design, so screening
    leaves it as written instead of refusing it as an undeclared ``verify`` object."""
    store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
    root = tmp_path / "knowledge"
    record = f"elsewhere/sensitivity/pii/{'a1' * 16}.md"
    body = NOTE.encode()
    view = storage.dir_view(root)
    with acting_as(Caller.system("cli")):
        view.files.put(record, body)
        assert (root / record).read_bytes() == body
        # Counter-example: the same bytes under a name that is not a record are refused.
        for not_a_record in (f"elsewhere/notes/{'a1' * 16}.md", "elsewhere/sensitivity/pii/x.md"):
            with pytest.raises(ScreeningError):
                view.files.put(not_a_record, body)
            assert not (root / not_a_record).exists()
    assert _vault_record_names(store) == []
    del store


def _unbound_knowledge_root(tmp_path: Path) -> Path:
    """A knowledge root no store has been opened on in this process: its ``athenaeum.yaml``,
    ``wiki/`` and ``raw/``."""
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "athenaeum.yaml").write_text("storage: {history: none}\n")
    return root


def test_an_unbound_move_out_of_a_store_is_refused(tmp_path: Path) -> None:
    """athenaeum#3646: a move removes its source, so moving a file out of a store's root
    through a view no store owns is refused even though the destination is outside it."""
    root = _unbound_knowledge_root(tmp_path)
    (root / "wiki" / "a.md").write_bytes(b"a")
    above = storage.dir_view(tmp_path)
    with pytest.raises(local.UnboundStoreWrite, match="no open store owns it"):
        above.files.move("knowledge/wiki/a.md", "outside/a.md")
    assert (root / "wiki" / "a.md").read_bytes() == b"a"
    assert not (tmp_path / "outside" / "a.md").exists()


def test_a_dotdot_after_a_symlink_is_judged_where_the_kernel_goes(tmp_path: Path) -> None:
    """athenaeum#3646: ``link/..`` is the parent of where the link leads, not the directory
    the link sits in; a lexical collapse would put the write outside the store."""
    root = _unbound_knowledge_root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "to-wiki").symlink_to(root / "wiki")
    spelled = os.path.join(str(outside / "to-wiki"), "..")  # the kernel: root, not outside
    assert wiki_dir._store_root_of(os.path.join(spelled, "x.md")) is not None
    with pytest.raises(local.UnboundStoreWrite):
        storage.dir_view(spelled).files.put("x.md", b"x")
    assert not (root / "x.md").exists()
    assert not (outside / "x.md").exists()


def test_a_store_rooted_at_the_home_directory_is_detected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "wiki").mkdir(parents=True)
    (home / "athenaeum.yaml").write_text("storage: {history: none}\n")
    monkeypatch.setenv("HOME", str(home))
    assert wiki_dir._store_root_of(str(home / "wiki" / "a.md")) is not None
    with pytest.raises(local.UnboundStoreWrite):
        storage.dir_view(home / "wiki").pages.put("a.md", b"x")


def test_store_root_detection_resolves_symlinks_and_fails_closed(tmp_path: Path) -> None:
    """athenaeum#3646: a store's root is found by the store's own ``athenaeum.yaml`` (or a
    location a store was opened on), judged where symlinks lead; a path the kernel cannot
    resolve counts as store content; a directory with only ``wiki/`` or ``raw/`` does not."""
    root = _unbound_knowledge_root(tmp_path)
    assert wiki_dir._store_root_of(str(root / "wiki" / "deep" / "a.md")) == str(
        Path(os.path.realpath(root))
    )
    (tmp_path / "to-wiki").symlink_to(root / "wiki")
    # Judged where the link leads (the decision is by identity; the returned name is
    # only for the refusal's message).
    assert wiki_dir._store_root_of(str(tmp_path / "to-wiki" / "a.md")) is not None
    bare = tmp_path / "bare"
    (bare / "wiki").mkdir(parents=True)
    (bare / "raw").mkdir()
    assert wiki_dir._store_root_of(str(bare / "wiki" / "a.md")) is None
    (tmp_path / "loop-a").symlink_to(tmp_path / "loop-b")
    (tmp_path / "loop-b").symlink_to(tmp_path / "loop-a")
    assert wiki_dir._store_root_of(str(tmp_path / "loop-a" / "x" / "a.md")) is not None


def test_unbound_view_cannot_write_store_content(tmp_path: Path) -> None:
    """athenaeum#3646: a view no open store owns refuses a write of store content (anything
    under a store's root, whatever its name) and writes nothing."""
    root = _unbound_knowledge_root(tmp_path)
    view = storage.dir_view(root / "wiki")
    assert view._access("put", "a.md").facade is None  # no store owns it
    with pytest.raises(local.LocalRefusal, match="no open store owns it"):
        view.pages.put("a.md", b"x")
    assert not (root / "wiki" / "a.md").exists()
    with pytest.raises(local.LocalRefusal, match="no open store owns it"):
        storage.write_file(root / "wiki" / "_attribution" / "_key", b"k")
    assert not (root / "wiki" / "_attribution" / "_key").exists()


def test_the_unbound_store_write_refusal_covers_every_write_under_a_store_root(
    tmp_path: Path,
) -> None:
    """athenaeum#3646: a write, append, move, delete or erase
    under a store's root that no open store owns is refused and changes nothing, a name
    with no namespace included; a write outside every store's root, or one an open store
    owns, lands."""
    root = _unbound_knowledge_root(tmp_path)
    wiki = storage.dir_view(root / "wiki")
    (root / "wiki" / "old.md").write_bytes(b"old")
    refusals = [
        lambda: wiki.pages.put("a.md", b"x"),
        lambda: wiki.files.put("_attribution/_key", b"k"),  # no namespace: still store content
        lambda: wiki.files.append("_log.jsonl", b"{}\n"),
        lambda: wiki.files.move("old.md", "new.md"),
        lambda: wiki.pages.delete("old.md"),
        lambda: storage.dir_view(root).files.put(".dot", b"d"),  # the root itself
        lambda: storage.dir_view(root / "raw" / "deep").files.put("n.md", b"n"),
        lambda: storage.erase_file(root / "wiki" / "old.md"),
        lambda: storage.redact_file(root / "wiki" / "old.md", b"r"),
    ]
    for refused in refusals:
        with pytest.raises(local.LocalRefusal, match="no open store owns it"):
            refused()
    assert sorted(p.name for p in (root / "wiki").rglob("*")) == ["old.md"]
    assert (root / "wiki" / "old.md").read_bytes() == b"old"
    assert not (root / ".dot").exists()
    assert not (root / "raw" / "deep").exists()

    loose = tmp_path / "loose"  # no athenaeum.yaml above it: no store's content
    storage.dir_view(loose).pages.put("fresh.md", b"x")
    assert (loose / "fresh.md").read_bytes() == b"x"
    photos = tmp_path / "photos"  # a camera raw/ folder is not a store
    (photos / "raw").mkdir(parents=True)
    storage.dir_view(photos / "raw").files.put("a.cr2", b"x")
    assert (photos / "raw" / "a.cr2").read_bytes() == b"x"
    linked = tmp_path / "linked"  # a symlinked view is judged where it leads
    linked.symlink_to(root / "wiki")
    with pytest.raises(local.LocalRefusal, match="no open store owns it"):
        storage.dir_view(linked).pages.put("via-link.md", b"x")
    assert not (root / "wiki" / "via-link.md").exists()

    store = storage.open_facade(
        {"storage": {"history": "none"}}, root, cache_dir=tmp_path / "cache"
    )
    with acting_as(Caller.system("cli")):
        wiki.pages.put("a.md", b"x")
        wiki.files.put("_attribution/_key", b"k")
    assert (root / "wiki" / "a.md").read_bytes() == b"x"
    assert (root / "wiki" / "_attribution" / "_key").read_bytes() == b"k"
    del store


def test_a_note_under_an_extra_intake_root_gets_the_raw_treatment(tmp_path: Path) -> None:
    """athenaeum#3225 (athenaeum#3522 audit group ``intake/<source>/*.md``): a note below a
    relative ``recall.extra_intake_roots`` entry is a raw note, so a private value in it
    is routed as raw would route it, not refused."""
    config = screening_config()
    config["recall"] = {"extra_intake_roots": ["intake/source"]}
    store = facade(tmp_path, config, classifier=SentinelClassifier())
    root = tmp_path / "knowledge"
    note = NOTE.encode()
    view = storage.dir_view(root)
    with acting_as(Caller.system("cli")):
        view.files.put("intake/source/n.md", note)
        stored = (root / "intake" / "source" / "n.md").read_bytes()
        assert stored != note and ROUTED.encode() not in stored
        assert len(_vault_record_names(store)) == 1
        # Outside the declared intake root the same note is still an undeclared object.
        with pytest.raises(ScreeningError):
            view.files.put("intake/other/n.md", note)
        assert not (root / "intake" / "other" / "n.md").exists()
    del store


def test_a_route_class_no_rule_places_refuses_the_view_write(tmp_path: Path) -> None:
    store = facade(tmp_path, screening_config(), classifier=SentinelClassifier(extra=("mystery",)))
    root = tmp_path / "knowledge"
    with acting_as(Caller.system("cli")), pytest.raises(ScreeningError, match="no storage.routes"):
        storage.dir_view(root / "wiki").pages.put("n.md", NOTE.encode())
    assert not (root / "wiki" / "n.md").exists() and _vault_record_names(store) == []


def test_verify_write_with_a_private_value_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
    root = tmp_path / "knowledge"
    wiki = storage.dir_view(root / "wiki")
    with acting_as(Caller.system("cli")):
        for call in (
            lambda: wiki.files.put("_index.md", NOTE.encode()),  # state: verify
            lambda: wiki.files.append(
                "_raise_acceptance.jsonl", b'{"id": "' + NOTE.encode() + b'"}\n'
            ),
        ):
            with pytest.raises(ScreeningError):
                call()
        assert not (root / "wiki" / "_index.md").exists()
        assert not (root / "wiki" / "_raise_acceptance.jsonl").exists()
        assert _vault_record_names(store) == []  # a verify write never reaches a vault

        # A refused overwrite leaves the stored bytes as they were.
        wiki.files.put("_index.md", b"clean\n")
        with pytest.raises(ScreeningError):
            wiki.files.put("_index.md", NOTE.encode())
        assert (root / "wiki" / "_index.md").read_bytes() == b"clean\n"

        # Counter-example: a clean verify write is stored byte for byte.
        clean = b"# index\r\n- a\n"
        wiki.files.put("_index.md", clean)
        assert (root / "wiki" / "_index.md").read_bytes() == clean
        wiki.files.append("_raise_acceptance.jsonl", b'{"id": "r1"}\n')
        assert (root / "wiki" / "_raise_acceptance.jsonl").read_bytes() == b'{"id": "r1"}\n'


# -- the privacy choke point ------------------------------------------------------------


def test_every_view_write_passes_the_privacy_step(tmp_path: Path, monkeypatch: Any) -> None:
    seen: list[tuple[str, str, bytes]] = []

    def recorder(
        access: Any, treatment: str, name: str, data: bytes, *, chunk: Any = None
    ) -> bytes:
        seen.append((treatment, name, data))
        return data

    monkeypatch.setattr(wiki_dir, "_privacy_step", recorder)
    root = tmp_path / "s"
    view = storage.dir_view(root)

    def one(call: Any) -> tuple[str, str, bytes]:
        seen.clear()
        call()
        (only,) = seen
        return only

    assert one(lambda: view.pages.put("a.md", b"page")) == ("route", "a.md", b"page")
    assert one(lambda: view.files.put("_index.md", b"idx")) == ("verify", "_index.md", b"idx")
    assert one(lambda: view.files.append("_verdicts/2026-11.jsonl", b"row\n")) == (
        "route",
        "_verdicts/2026-11.jsonl",
        b"row\n",
    )
    assert one(lambda: view.files.move("a.md", "_pending_merges.md")) == (
        "route",
        "_pending_merges.md",
        b"page",
    )
    assert one(lambda: storage.write_file(root / "w.md", b"w")) == ("route", "w.md", b"w")
    assert one(lambda: storage.append_file(root / "_x.jsonl", b"x")) == ("verify", "_x.jsonl", b"x")

    # Counter-example: nothing that only reads or removes reaches the step.
    seen.clear()
    view.files.read("w.md")
    view.files.meta("w.md")
    view.files.stamp("w.md")
    view.files.list()
    view.files.dirs()
    view.pages.read("w.md")
    view.pages.meta("w.md")
    view.pages.list(hidden=True)
    view.schema.read("types.md")
    view.schema.list()
    storage.read_file(root / "w.md")
    view.pages.delete("w.md")
    view.files.delete("_index.md")
    storage.remove_file(root / "_x.jsonl")
    view.ensure_dir("d")
    view.remove_empty_dir("d")
    assert seen == []


def test_privacy_treatment_is_decided_by_name() -> None:
    treatment = wiki_dir._privacy_treatment
    assert treatment("people/ada.md") == "route"
    assert treatment("_pending_merges.md") == "route"
    assert treatment("_quarantine/q.md") == "route"
    assert treatment("_verdicts/2026-11.jsonl") == "route"
    assert treatment("_merge_provenance.jsonl") == "route"
    assert treatment("_index.md") == "verify"
    assert treatment("_x.jsonl") == "verify"
    assert treatment("_witness_anchors/2026-11.jsonl") == "verify"
    assert treatment("registry-body-emails.json") == "verify"
    assert treatment(".x/y.md") == "verify"


def test_no_public_write_signature_takes_a_privacy_parameter() -> None:
    def params(fn: Any) -> list[str]:
        return [p for p in inspect.signature(fn).parameters if p != "self"]

    assert params(wiki_dir._Pages.put) == ["name", "data", "expect"]
    assert params(wiki_dir._Files.put) == ["name", "data", "expect", "mode", "modified"]
    # ``whole_lines`` (athenaeum#4219) says where the bytes start, not what is screened
    assert params(wiki_dir._Files.append) == ["name", "data", "mode", "whole_lines"]
    assert params(wiki_dir._Files.move) == ["src", "dst", "overwrite"]
    assert params(storage.write_file) == ["path", "data", "expect", "mode"]
    assert params(storage.append_file) == ["path", "data", "mode", "whole_lines"]
    assert params(storage.dir_view) == ["root", "external_roots"]
    # and no other public callable of the view writes
    writers = {"put", "append", "move"}
    for space in (wiki_dir._Pages, wiki_dir._Schema, wiki_dir._Files):
        public = {n for n in vars(space) if not n.startswith("_") and callable(vars(space)[n])}
        assert (
            public & writers
            == {
                wiki_dir._Pages: {"put"},
                wiki_dir._Schema: set(),
                wiki_dir._Files: writers,
            }[space]
        )


# -- memory -----------------------------------------------------------------------------


def test_bound_view_on_memory_creates_nothing_on_disk(tmp_path: Path) -> None:
    token = tmp_path / "token"
    store = storage.open_facade(
        {"storage": {"backend": "memory", "history": "none"}}, token, create=True
    )
    wiki = storage.dir_view(token / "wiki")
    assert wiki.present() and wiki.files.read("_pending_merges.md") is None
    version = wiki.files.put("_pending_merges.md", b"merges")
    assert wiki.files.read("_pending_merges.md") == b"merges"
    meta = wiki.files.meta("_pending_merges.md")
    assert meta is not None and meta.version == version and meta.key.name == "_pending_merges.md"
    # the name went through the location's layout: the facade sees the same object
    ref = store.ref_for_path(token / "wiki" / "_pending_merges.md")
    assert ref.namespace == "queue"
    with acting_as(Caller.system("cli")):
        assert store.read(ref) == b"merges"

    wiki.pages.put("people/ada.md", b"ada")
    wiki.pages.put("_quarantine/q.md", b"q")
    wiki.files.append("_verdicts/2026-11.jsonl", b"a\n")
    wiki.files.append("_verdicts/2026-11.jsonl", b"b\n")
    wiki.files.put("_schema/types.md", b"t")
    assert wiki.files.read("_verdicts/2026-11.jsonl") == b"a\nb\n"
    assert names(wiki.pages.list()) == ["people/ada.md"]
    assert names(wiki.pages.list(hidden=True)) == [
        "_quarantine/q.md",
        "_schema/types.md",
        "people/ada.md",
    ]
    assert wiki.schema.read("types.md") == b"t" and names(wiki.schema.list()) == ["types.md"]
    assert names(wiki.files.list(recursive=False)) == ["_pending_merges.md"]
    assert wiki.files.dirs() == ["_quarantine", "_schema", "_verdicts", "people"]
    assert wiki.files.stamp("_pending_merges.md").size == 6
    wiki.files.move("_pending_merges.md", "_pending_merges_archive.md")
    assert wiki.files.read("_pending_merges.md") is None
    assert wiki.files.read("_pending_merges_archive.md") == b"merges"
    assert wiki.pages.delete("people/ada.md") is True

    # a name no namespace owns is kept, loose, in the same backend
    odd = storage.dir_view(token / "odd")
    odd.files.put("x.bin", b"\x00\x01")
    assert odd.files.read("x.bin") == b"\x00\x01" and names(odd.files.list()) == ["x.bin"]
    assert storage.read_file(token / "odd" / "x.bin") == b"\x00\x01"
    whole = storage.dir_view(token)
    assert "odd/x.bin" in names(whole.files.list())
    with pytest.raises(BackendKeyError):
        odd.files.read("../../escape")

    assert not token.exists()
    del store


def test_the_legacy_store_still_refuses_a_memory_main_store(tmp_path: Path) -> None:
    from athenaeum.storage import routing

    with pytest.raises(storage.StorageConfigError, match="memory"):
        routing.open_store({"storage": {"backend": "memory", "history": "none"}}, tmp_path / "k")
    with pytest.raises(storage.StorageConfigError):
        storage.open_facade({"storage": {"backend": "tape"}}, tmp_path / "k")


# -- aliases and exports ----------------------------------------------------------------


def test_lint_safe_aliases(tmp_path: Path) -> None:
    store = facade(tmp_path)
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"a")
        ref = store.pages.ref("a.md")
        assert store.pages.meta("a.md") == store.pages.stat("a.md")
        assert store.meta(ref) == store.stat(ref) and store.meta(ref) is not None
        assert store.pages.meta("absent.md") is None


def test_exports_and_wiki_view_names() -> None:
    assert storage.WikiView is storage.DirView is wiki_dir.DirView
    assert isinstance(storage.wiki_view("x"), storage.DirView)
    for name in (
        "dir_view",
        "DirView",
        "Stamp",
        "read_file",
        "write_file",
        "append_file",
        "remove_file",
        "facade_for",
        "wiki_view",
        "WikiView",
    ):
        assert name in storage.__all__ and getattr(storage, name) is not None
    assert storage.write_file.__kwdefaults__ == {"expect": ANY, "mode": None}


# -- review of PR 3529: ownership is per name, by identity, across every live facade ------


def _vault_store(tmp_path: Path, **kw: Any) -> tuple[Any, Path]:
    store = facade(tmp_path, **kw)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(exist_ok=True)
    (root / "wiki" / "a.md").write_bytes(b"a")
    (root / "excluded" / "contacts").mkdir(parents=True, exist_ok=True)
    (root / "excluded" / "contacts" / "ada.md").write_bytes(b"secret")
    return store, root


_VAULT_OPS = {(op, "excluded") for op in ("read", "list", "put", "delete")}


def test_a_view_above_a_nested_location_asks_that_locations_authorizer(tmp_path: Path) -> None:
    """A knowledge-root view reaches the built-in ``excluded`` vault only through the vault's
    own authorizer and audit (the default location's say-so is not enough)."""
    authorizer = RecordingAuthorizer(deny=_VAULT_OPS)
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    audit = local.ledger("access_audit", cache_dir=tmp_path / "cache")
    view = storage.dir_view(root)
    secret = "excluded/contacts/ada.md"
    with acting_as(Caller.system("cli")):
        for refused in (
            lambda: view.files.read(secret),
            lambda: view.files.meta(secret),
            lambda: view.files.stamp(secret),
            lambda: view.pages.read(secret),
            lambda: view.files.list("excluded/"),
            lambda: view.pages.list("excluded/contacts/", hidden=True),
            lambda: view.files.dirs("excluded"),
            lambda: view.files.put("excluded/new.md", b"x"),
            lambda: view.files.append("excluded/log.jsonl", b"x"),
            lambda: view.pages.put("excluded/contacts/new.md", b"x"),
            lambda: view.files.delete(secret),
            lambda: view.files.move(secret, "wiki/leak.md"),
            lambda: view.files.move("wiki/a.md", "excluded/a.md"),
            lambda: view.ensure_dir("excluded/sub"),
            lambda: view.remove_empty_dir("excluded/contacts"),
            lambda: storage.read_file(root / "excluded" / "contacts" / "ada.md"),
            lambda: storage.write_file(root / "excluded" / "x.md", b"x"),
        ):
            with pytest.raises(AccessDenied):
                refused()
        assert sorted(p.name for p in (root / "excluded").iterdir()) == ["contacts"]
        assert sorted(p.name for p in (root / "wiki").iterdir()) == ["a.md"]
        rows = audit.read()
        assert rows and {r["location"] for r in rows} == {"excluded"}
        assert {r["outcome"] for r in rows} == {"denied"} and "secret" not in str(rows)
        # a listing from above leaves the vault out and still lists the rest
        assert names(view.files.list()) == ["athenaeum.yaml", "wiki/a.md"]  # + marker
        assert names(view.pages.list(hidden=True)) == ["wiki/a.md"]
        assert view.files.read("wiki/a.md") == b"a"
        # a symlinked file is gated where it leads
        (root / "wiki" / "link.md").symlink_to(root / "excluded" / "contacts" / "ada.md")
        with pytest.raises(AccessDenied):
            view.files.read("wiki/link.md")
        assert names(view.files.list()) == ["athenaeum.yaml", "wiki/a.md"]  # nor is it listed

    authorizer.deny = set()
    with acting_as(Caller.system("cli")):
        assert view.files.read(secret) == b"secret"
        assert names(view.files.list()) == ["athenaeum.yaml", secret, "wiki/a.md", "wiki/link.md"]
        with pytest.raises(ValueError, match="one location"):
            view.files.move(secret, "wiki/leak.md")  # never across locations
        view.files.put("excluded/made/new.md", b"x", mode=0o644)
        assert mode(root / "excluded" / "made" / "new.md") == 0o600
        assert mode(root / "excluded" / "made") == 0o700
    before = len(audit.read())
    with acting_as(None), pytest.raises(storage.NoCallerError):  # athenaeum#3225
        view.files.read(secret)
    assert audit.read()[before:] == []
    del store


def _aliases(tmp_path: Path, root: Path) -> list[Path]:
    """Other spellings of *root*: a symlink, another case, ``/var`` for ``/private/var``."""
    out = []
    link = tmp_path / "alias"
    link.symlink_to(root, target_is_directory=True)
    out.append(link)
    upper = root.parent / root.name.upper()
    if upper.exists():  # a case-folding volume
        out.append(upper)
    if str(root).startswith("/private/var/"):
        out.append(Path(str(root)[len("/private") :]))
    return out


def test_no_spelling_of_a_bound_root_unbinds_it(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer(deny_all=True)
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    spellings = _aliases(tmp_path, root)
    assert spellings
    for spelt in (*spellings, root.resolve(), root / "wiki" / ".." / "."):
        with acting_as(Caller.system("cli")):
            for refused in (
                lambda s=spelt: storage.dir_view(s / "excluded").files.read("contacts/ada.md"),
                lambda s=spelt: storage.dir_view(s).files.read("excluded/contacts/ada.md"),
                lambda s=spelt: storage.dir_view(s / "excluded").files.put("x.md", b"x"),
                lambda s=spelt: storage.dir_view(s / "wiki").pages.put("x.md", b"x"),
                lambda s=spelt: storage.read_file(s / "excluded" / "contacts" / "ada.md"),
            ):
                with pytest.raises(AccessDenied):
                    refused()
    upper = root / "EXCLUDED"
    if upper.exists():
        with acting_as(Caller.system("cli")), pytest.raises(AccessDenied):
            storage.dir_view(root).files.read("EXCLUDED/contacts/ada.md")
    authorizer.deny_all = False
    with acting_as(Caller.system("cli")):
        for spelt in spellings:  # bound all the way: the vault's modes apply too
            storage.dir_view(spelt / "excluded").files.append(f"{spelt.name}.jsonl", b"x")
            assert mode(root / "excluded" / f"{spelt.name}.jsonl") == 0o600
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert len([r for r in rows if r["outcome"] == "denied"]) >= 3 * len(spellings)
    del store


@pytest.mark.parametrize("strict_first", [True, False])
def test_two_facades_on_one_root_are_both_asked(tmp_path: Path, strict_first: bool) -> None:
    root = tmp_path / "knowledge"
    plain = {"storage": {"history": "none"}}
    order = [RecordingAuthorizer(deny_all=True), RecordingAuthorizer()]
    if not strict_first:
        order.reverse()
    stores = [
        storage.open_facade(plain, root, create=True, authorizer=a, cache_dir=tmp_path / "cache")
        for a in order
    ]
    view = storage.dir_view(root / "wiki")
    with acting_as(Caller.system("cli")):
        for _ in range(12):
            with pytest.raises(AccessDenied):
                view.files.put("x.md", b"x")
            with pytest.raises(AccessDenied):
                view.files.read("x.md")
        assert not (root / "wiki" / "x.md").exists()
        next(a for a in order if a.deny_all).deny_all = False
        view.files.put("x.md", b"x")
        assert all(("put", DEFAULT) in {(op, loc) for _c, op, loc in a.asked} for a in order)
    del stores


def test_dropping_a_facade_never_drops_its_checks(tmp_path: Path) -> None:
    """A view over store content whose facade is gone is never plain file access.

    The store is reopened as it was opened (the same authorizer), so what was denied
    stays denied. When nothing describes the store any more, the view refuses.
    """
    import gc

    from athenaeum.storage import facade as facade_mod

    authorizer = RecordingAuthorizer(deny_all=True)
    store = facade(tmp_path, authorizer=authorizer)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(exist_ok=True)
    (root / "wiki" / "p.md").write_bytes(b"p")
    view = storage.dir_view(root / "wiki")
    calls = (
        lambda: view.files.put("x.md", b"x"),
        lambda: view.files.read("p.md"),
        lambda: view.files.list(),
        lambda: view.present(),
        lambda: storage.dir_view(root).files.read("wiki/p.md"),
        lambda: storage.read_file(root / "excluded" / "x.md"),
    )
    with acting_as(Caller.system("cli")):
        with pytest.raises(AccessDenied):
            view.files.put("x.md", b"x")
        del store
        gc.collect()
        assert not [f for f in facade_mod._OPEN_FACADES if f._authorizer is authorizer]
        asked = len(authorizer.asked)
        for call in calls:
            with pytest.raises(AccessDenied):  # the same authorizer answers again
                call()
        assert len(authorizer.asked) >= asked + len(calls)
        authorizer.deny_all = False
        assert view.files.read("p.md") == b"p"

        # Nothing describes the store any more: refused, never used lexically.
        facade_mod._RETAINED.clear()
        facade_mod._DESCRIBED.clear()
        gc.collect()
        for call in calls:
            with pytest.raises(local.LocalRefusal, match="no open store"):
                call()
        (tmp_path / "beside.md").write_bytes(b"b")
        assert names(storage.dir_view(tmp_path).files.list(pattern="*.md")) == ["beside.md"]
        assert not (root / "wiki" / "x.md").exists()

        reopened = storage.facade_for(root, {"storage": {"history": "none"}})
        assert view.files.read("p.md") == b"p"  # with its store open it is usable again
        del reopened
    facade_mod._RETAINED.clear()


def test_directories_made_in_a_sensitive_location_are_0700(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    store = storage.open_facade(SENSITIVE_FILES, root, cache_dir=tmp_path / "cache")  # no create
    with acting_as(Caller.system("cli")):
        vault = storage.dir_view(root / "vault")
        vault.files.put("d/e/a.json", b"x")
        vault.files.append("f/log.jsonl", b"x")
        assert vault.ensure_dir("g/h") is True
        for made in ("vault", "vault/d", "vault/d/e", "vault/f", "vault/g", "vault/g/h"):
            assert mode(root / made) == 0o700, made
        fresh = tmp_path / "k2"
        other = storage.open_facade(SENSITIVE_FILES, fresh, cache_dir=tmp_path / "cache")
        assert storage.dir_view(fresh / "vault").ensure_dir() is True
        assert mode(fresh / "vault") == 0o700
        # Counter-example: a location that is not sensitive keeps ordinary directories.
        storage.dir_view(root / "wiki").files.put("d/a.json", b"x")
        assert mode(root / "wiki" / "d") == 0o755
    del store, other


def test_move_needs_the_delete_gate_and_each_call_asks_its_operation(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer(deny={("delete", DEFAULT)})
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    wiki = storage.dir_view(root / "wiki")
    with acting_as(Caller.system("cli")):
        wiki.files.put("b.md", b"b")  # put is allowed
        with pytest.raises(AccessDenied):
            wiki.files.move("b.md", "c.md")
        assert (root / "wiki" / "b.md").read_bytes() == b"b"
        assert not (root / "wiki" / "c.md").exists()
        with pytest.raises(AccessDenied):
            wiki.remove_empty_dir("d")
        authorizer.deny = set()

        def asked_by(call: Any) -> set[str]:
            authorizer.asked.clear()
            call()
            return {op for _c, op, loc in authorizer.asked if loc == DEFAULT}

        assert asked_by(lambda: wiki.pages.list()) == {"list"}
        assert asked_by(lambda: wiki.pages.list(hidden=True)) == {"list"}
        assert asked_by(lambda: wiki.files.list("sub/", recursive=False)) == {"list"}
        assert asked_by(lambda: wiki.files.dirs()) == {"list"}
        assert asked_by(lambda: wiki.schema.list()) == {"list"}
        assert asked_by(lambda: wiki.present()) == {"list"}
        assert asked_by(lambda: wiki.files.read("b.md")) == {"read"}
        assert asked_by(lambda: wiki.files.meta("b.md")) == {"read"}
        assert asked_by(lambda: wiki.files.stamp("b.md")) == {"read"}
        assert asked_by(lambda: wiki.schema.read("types.md")) == {"read"}
        assert asked_by(lambda: wiki.ensure_dir("d")) == {"put"}
        assert asked_by(lambda: wiki.files.append("d/x", b"x")) == {"put"}
        assert asked_by(lambda: wiki.files.delete("d/x")) == {"delete"}
        assert asked_by(lambda: wiki.remove_empty_dir("d")) == {"delete"}
        assert asked_by(lambda: wiki.files.move("b.md", "c.md")) == {"put", "delete"}
    del store


def test_a_memory_surface_is_reached_through_its_own_location(tmp_path: Path) -> None:
    from tests.storage.facade_support import VAULT_CONFIG

    authorizer = RecordingAuthorizer(deny={("put", "vault")})
    store = facade(tmp_path, VAULT_CONFIG, authorizer=authorizer)
    root = tmp_path / "knowledge"
    vault = storage.dir_view(root / "vault")
    with acting_as(Caller.system("cli")):
        with pytest.raises(AccessDenied):
            vault.files.put("s.md", b"secret")
        with pytest.raises(AccessDenied):
            storage.dir_view(root).files.put("vault/s.md", b"secret")
        authorizer.deny = set()
        vault.files.put("s.md", b"secret")
        assert vault.files.read("s.md") == b"secret"
        assert storage.dir_view(root).files.read("vault/s.md") == b"secret"
        assert names(vault.files.list()) == ["s.md"]
        assert store.pages.read("s.md", location="vault") == b"secret"  # the vault's own backend
    assert not (root / "vault").exists()  # nothing of it is on disk
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert rows and {r["location"] for r in rows} == {"vault"}
    del store


def test_a_git_segment_is_refused_in_any_case(tmp_path: Path) -> None:
    root = tmp_path / "s"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_bytes(b"secret")
    view = storage.dir_view(root)
    for bad in (".GIT/config", ".Git/config", "sub/.GIT/x"):
        with pytest.raises(BackendKeyError):
            view.files.read(bad)
        with pytest.raises(BackendKeyError):
            view.files.put(bad, b"x")
        with pytest.raises(BackendKeyError):
            view.files.list(bad)
    assert view.files.dirs() == []


def test_the_treatment_is_the_same_however_the_view_is_rooted(
    tmp_path: Path, monkeypatch: Any
) -> None:
    seen: list[tuple[str, str]] = []

    def recorder(
        access: Any, treatment: str, name: str, data: bytes, *, chunk: Any = None
    ) -> bytes:
        seen.append((treatment, name))
        return data

    monkeypatch.setattr(wiki_dir, "_privacy_step", recorder)
    store, root = _vault_store(tmp_path)
    shard = "_verdicts/2026-11.jsonl"
    with acting_as(Caller.system("cli")):
        storage.dir_view(root / "wiki").files.append(shard, b"a\n")
        storage.append_file(root / "wiki" / "_verdicts" / "2026-11.jsonl", b"b\n")
        storage.dir_view(root / "wiki" / "_verdicts").files.append("2026-11.jsonl", b"c\n")
        storage.dir_view(root).files.append(f"wiki/{shard}", b"d\n")
        assert seen == [("route", f"wiki/{shard}")] * 4
        seen.clear()
        storage.write_file(root / "wiki" / "_index.md", b"i")
        storage.dir_view(root / "wiki" / "people").pages.put("ada.md", b"p")
        storage.dir_view(root).files.put("excluded/contacts/bo.md", b"p")
        storage.dir_view(root / "raw").files.put("sessions/n.md", b"n")
        assert seen == [
            ("verify", "wiki/_index.md"),
            ("route", "wiki/people/ada.md"),
            ("route", "contacts/bo.md"),
            ("route", "raw/sessions/n.md"),
        ]
    assert (root / "wiki" / shard).read_bytes() == b"a\nb\nc\nd\n"
    del store


def test_the_schema_refusal_ignores_case(tmp_path: Path) -> None:
    root = tmp_path / "s"
    (root / "_schema").mkdir(parents=True)
    (root / "_schema" / "types.md").write_bytes(b"t")
    pages = storage.dir_view(root).pages
    for name in ("_SCHEMA/types.md", "_Schema/types.md", "_schema/types.md"):
        with pytest.raises(BackendKeyError, match="schema.read or files.read"):
            pages.read(name)
        with pytest.raises(BackendKeyError, match="schema.read or files.read"):
            pages.put(name, b"x")
        with pytest.raises(BackendKeyError):
            pages.delete(name)
    assert (root / "_schema" / "types.md").read_bytes() == b"t"


def test_names_that_reach_the_cache_root_are_refused(tmp_path: Path, monkeypatch: Any) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "state.json").write_bytes(b"{}")
    (tmp_path / "a.md").write_bytes(b"a")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    view = storage.dir_view(tmp_path)
    for refused in (
        lambda: view.files.read("cache/state.json"),
        lambda: view.files.put("cache/new.json", b"x"),
        lambda: view.files.append("cache/access_audit.jsonl", b"x"),
        lambda: view.files.delete("cache/state.json"),
        lambda: view.files.move("a.md", "cache/a.md"),
        lambda: view.files.list("cache/"),
        lambda: view.files.dirs("cache"),
        lambda: view.ensure_dir("cache/sub"),
        lambda: view.remove_empty_dir("cache"),
    ):
        with pytest.raises(local.LocalRefusal):
            refused()
    (tmp_path / "link.json").symlink_to(cache / "state.json")
    with pytest.raises(local.LocalRefusal):
        view.files.read("link.json")
    assert names(view.files.list()) == ["a.md"]  # and a listing from above leaves it out
    assert (cache / "state.json").read_bytes() == b"{}"


def test_an_unresolvable_root_says_so(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    with pytest.raises(local.LocalRefusal, match="cannot be resolved"):
        storage.dir_view(loop / "x")


def test_the_bytes_the_privacy_step_returns_are_the_bytes_stored(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Each write stores what the step returned, never what it was given."""
    monkeypatch.setattr(wiki_dir, "_privacy_step", lambda access, t, n, data, **_: data.upper())
    root = tmp_path / "s"
    view = storage.dir_view(root)
    view.files.put("a.md", b"abc")
    assert (root / "a.md").read_bytes() == b"ABC"
    view.pages.put("p.md", b"abc")
    assert (root / "p.md").read_bytes() == b"ABC"
    view.files.append("b.md", b"abc")
    assert (root / "b.md").read_bytes() == b"ABC"
    storage.write_file(root / "w.md", b"abc")
    storage.append_file(root / "w.md", b"def")
    assert (root / "w.md").read_bytes() == b"ABCDEF"
    (root / "outside.md").write_bytes(b"abc")  # written behind the view: never screened
    view.files.move("outside.md", "c.md")
    assert (root / "c.md").read_bytes() == b"ABC" and not (root / "outside.md").exists()
    (root / "outside.md").write_bytes(b"xyz")
    view.files.move("outside.md", "c.md", overwrite=True)
    assert (root / "c.md").read_bytes() == b"XYZ" and not (root / "outside.md").exists()


def test_only_the_choke_point_calls_an_engine_write() -> None:
    """Structural: outside the engines, ``put`` / ``append`` / ``move`` are called on an
    engine only inside ``_view_write``, and on the public spaces only by the file sugar."""
    import ast

    tree = ast.parse(Path(wiki_dir.__file__).read_text(encoding="utf-8"))
    engines = {"_Disk", "_Memory", "_Engine"}
    sugar = {"write_file", "append_file"}
    calls: list[tuple[str, str]] = []

    def visit(node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.ClassDef)) and scope == "":
                inner = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in {"put", "append", "move", "put_fenced"}
            ):
                calls.append((scope, ast.unparse(child.func)))
            visit(child, inner)

    visit(tree, "")
    outside = sorted({c for c in calls if c[0] not in engines and "names.append" not in c[1]})
    list_appends = {c for c in outside if c[1].split(".")[0] in {"out", "targets", "holders"}}
    writes = sorted(set(outside) - list_appends)
    # The audit's own row (athenaeum#3522) goes to a machine-local ledger, not to a view.
    ledger = "local.ledger(PRIVACY_AUDIT_KIND, cache_dir=store._cache_dir).append"
    audit = ("_privacy_audit", ledger)
    assert audit in writes
    writes.remove(audit)
    assert writes == [
        ("_view_write", "engine.append"),
        ("_view_write", "engine.move"),
        ("_view_write", "engine.put"),
        ("append_file", "files.append"),
        ("write_file", "files.put"),
    ], writes
    assert sugar == {scope for scope, _ in writes} - {"_view_write"}
    # and the spaces reach the choke point, not an engine
    source = Path(wiki_dir.__file__).read_text(encoding="utf-8")
    # the definition, four public writers and redact_file (athenaeum#3790)
    assert source.count("_view_write(") == 6


def test_a_refused_symlinked_directory_is_reported_as_skipped(tmp_path: Path) -> None:
    from athenaeum.storage.backends.files import FilesBackend, NamespaceLayout

    root, allowed, other = tmp_path / "root", tmp_path / "allowed", tmp_path / "other"
    for d in (root, allowed, other):
        d.mkdir()
    (allowed / "in.md").write_bytes(b"x")
    (other / "out.md").write_bytes(b"x")
    (root / "good").symlink_to(allowed, target_is_directory=True)
    (root / "bad").symlink_to(other, target_is_directory=True)
    backend = FilesBackend(root, {"files": NamespaceLayout("")}, external_roots=[allowed])
    page = backend.list("files")
    assert [m.key.name for m in page.items] == ["good/in.md"]
    assert page.skipped == ("bad",)


# -- re-review of PR 3529: a dropped store is reopened every way it was opened -----------


@pytest.fixture
def tables(tmp_path: Path, monkeypatch: Any) -> Any:
    """Empty reopen tables, and the default cache root inside the test directory."""
    import gc

    from athenaeum.storage import facade as facade_mod

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))

    def clear(everything: bool = True) -> None:
        facade_mod._RETAINED.clear()
        if everything:
            facade_mod._DESCRIBED.clear()
            facade_mod._DESCRIBED_PLACES.clear()
            facade_mod._FORGOTTEN.clear()
            facade_mod._FORGOTTEN_TOKENS.clear()
            facade_mod._FORGOTTEN_PLACES.clear()
            facade_mod._FORGOTTEN_DESCRIPTIONS.clear()
        gc.collect()

    clear()
    yield lambda: clear(everything=False)  # drop every retained facade, keep descriptions
    clear()


def _prepared_root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "vault").mkdir(parents=True)
    (root / "wiki").mkdir()
    (root / "vault" / "s.md").write_bytes(b"secret")
    return root


def _assert_vault_is_still_a_vault(root: Path, cache: Path | None = None) -> None:
    vault = storage.dir_view(root / "vault")
    with acting_as(Caller.system("serve")):  # named, with no grant on a vault
        with pytest.raises(AccessDenied):
            vault.files.read("s.md")
        with pytest.raises(AccessDenied):
            storage.dir_view(root).files.read("vault/s.md")
    audit = local.ledger("access_audit", cache_dir=cache)
    before = len(audit.read())
    with acting_as(Caller.system("cli")):
        vault.files.append("made.jsonl", b"x", mode=0o644)
    with acting_as(None), pytest.raises(storage.NoCallerError):  # athenaeum#3225
        vault.files.put("unattributed.json", b"x", mode=0o644)
    assert mode(root / "vault" / "made.jsonl") == 0o600
    assert not (root / "vault" / "unattributed.json").exists()
    rows = audit.read()[before:]
    assert [(r["op"], r["location"]) for r in rows] == [("put", "vault")]
    (root / "vault" / "made.jsonl").unlink()


@pytest.mark.parametrize("sensitive_first", [True, False])
@pytest.mark.parametrize("alias", [False, True])
def test_a_root_opened_two_ways_is_reopened_both_ways(
    tmp_path: Path, tables: Any, sensitive_first: bool, alias: bool
) -> None:
    """The looser description never speaks for the stricter one, whichever came last and
    however the root was spelt."""
    root = _prepared_root(tmp_path)
    other = root
    if alias:
        other = tmp_path / "alias"
        other.symlink_to(root, target_is_directory=True)
    plain: dict[str, Any] = {"storage": {"history": "none"}}
    order = [(SENSITIVE_FILES, root), (plain, other)]
    if not sensitive_first:
        order = [(plain, root), (SENSITIVE_FILES, other)]
    for config, spelt in order:
        storage.facade_for(spelt, config)
    _assert_vault_is_still_a_vault(root)  # both retained
    tables()  # both dropped
    _assert_vault_is_still_a_vault(root)
    _assert_vault_is_still_a_vault(other)
    for index in range(8):  # and after eviction
        storage.facade_for(tmp_path / f"k{index}", plain)
    _assert_vault_is_still_a_vault(root)


@pytest.mark.parametrize("strict_first", [True, False])
def test_a_strict_and_a_default_facade_both_dropped_are_both_reopened(
    tmp_path: Path, tables: Any, strict_first: bool
) -> None:
    import gc

    root = _prepared_root(tmp_path)
    plain: dict[str, Any] = {"storage": {"history": "none"}}
    strict = RecordingAuthorizer(deny_all=True)
    kinds = [strict, None] if strict_first else [None, strict]
    stores = [
        storage.open_facade(plain, root, authorizer=a, cache_dir=tmp_path / "cache") for a in kinds
    ]
    del stores
    gc.collect()
    wiki = storage.dir_view(root / "wiki")
    with acting_as(Caller.system("cli")):
        for _ in range(3):
            with pytest.raises(AccessDenied):
                wiki.files.put("x.md", b"x")
            with pytest.raises(AccessDenied):
                wiki.files.read("x.md")
    assert not (root / "wiki" / "x.md").exists()
    with acting_as(None), pytest.raises(storage.NoCallerError):
        # a third opening that requires a caller is honoured too
        third = storage.open_facade(plain, root, cache_dir=tmp_path / "cache")
        del third
        gc.collect()
        wiki.files.put("x.md", b"x")


def test_cap_pressure_refuses_rather_than_fall_back_to_a_looser_description(
    tmp_path: Path, tables: Any, monkeypatch: Any
) -> None:
    from athenaeum.storage import facade as facade_mod

    root = _prepared_root(tmp_path)
    plain: dict[str, Any] = {"storage": {"history": "none"}}
    # SENSITIVE_FILES describes three roots (excluded, vault, the knowledge root), plain two.
    monkeypatch.setattr(facade_mod, "_DESCRIBED_MAX", 4)
    storage.facade_for(root, SENSITIVE_FILES)
    storage.facade_for(root, plain)
    assert len(facade_mod._DESCRIBED) == 4  # the cap holds: one entry was forgotten
    tables()
    _assert_vault_is_still_a_vault(root)  # the sensitive description still covers the root

    monkeypatch.setattr(facade_mod, "_DESCRIBED_MAX", 2)
    storage.facade_for(root, plain)  # re-described last: only the plain entries survive
    assert len(facade_mod._DESCRIBED) == 2
    assert {d.fingerprint for _t, d in facade_mod._described()} == {
        facade_mod._config_fingerprint(plain)
    }
    tables()
    with acting_as(Caller.system("cli")):
        for refused in (
            lambda: storage.dir_view(root / "vault").files.read("s.md"),
            lambda: storage.dir_view(root / "vault").files.put("x.md", b"x"),
            lambda: storage.dir_view(root).files.read("vault/s.md"),
            lambda: storage.dir_view(root / "wiki").files.read("a.md"),
            lambda: storage.read_file(root / "vault" / "s.md"),
        ):
            with pytest.raises(local.LocalRefusal, match="no longer reopen"):
                refused()
        assert sorted(p.name for p in (root / "vault").iterdir()) == ["s.md"]
        # A looser opening (no vault, an authorizer that allows everything) does not
        # answer for the lost description ...
        monkeypatch.setattr(facade_mod, "_DESCRIBED_MAX", 64)
        looser = storage.open_facade(plain, root, authorizer=RecordingAuthorizer())
        with pytest.raises(local.LocalRefusal, match="no longer reopen"):
            storage.dir_view(root / "vault").files.read("s.md")
        del looser
    tables()
    # ... and opening the store the very same way again is the lost description
    # (athenaeum#3554): it answers again, held or dropped.
    again = storage.facade_for(root, SENSITIVE_FILES)
    assert not facade_mod._FORGOTTEN and not facade_mod._FORGOTTEN_DESCRIPTIONS
    _assert_vault_is_still_a_vault(root)
    del again
    tables()
    _assert_vault_is_still_a_vault(root)


class _EqualToAll(RecordingAuthorizer):
    """An authorizer that claims to equal every other one."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = RecordingAuthorizer.__hash__


def _forget_all(tmp_path: Path, monkeypatch: Any, tables: Any) -> None:
    """Push every description out of the table, as enough later openings would."""
    from athenaeum.storage import facade as facade_mod

    tables()
    monkeypatch.setattr(facade_mod, "_DESCRIBED_MAX", 1)
    (tmp_path / "pressure").mkdir(exist_ok=True)
    storage.open_facade({"storage": {"history": "none"}}, tmp_path / "pressure")
    monkeypatch.setattr(facade_mod, "_DESCRIBED_MAX", 64)
    tables()


def _refused_as_forgotten(root: Path) -> None:
    with acting_as(Caller.system("cli")):
        for refused in (
            lambda: storage.dir_view(root / "wiki").files.read("a.md"),
            lambda: storage.dir_view(root / "vault").files.read("s.md"),
            lambda: storage.read_file(root / "vault" / "s.md"),
        ):
            with pytest.raises(local.LocalRefusal, match="no longer reopen"):
                refused()


def test_only_an_identical_reopening_reconnects_a_forgotten_root(
    tmp_path: Path, tables: Any, monkeypatch: Any
) -> None:
    """Identical is the same configuration, root and option objects (athenaeum#3554).
    An equal authorizer that is another object is another opening: equality is the
    object's own claim, and a looser authorizer can make it."""
    root = _prepared_root(tmp_path)
    (root / "wiki" / "a.md").write_bytes(b"a")
    cache = tmp_path / "cache"
    first = _EqualToAll(deny={("read", "vault")})
    twin = _EqualToAll()
    assert first == twin and first is not twin
    plain: dict[str, Any] = {"storage": {"history": "none"}}
    storage.open_facade(SENSITIVE_FILES, root, authorizer=first, cache_dir=cache)
    _forget_all(tmp_path, monkeypatch, tables)
    _refused_as_forgotten(root)

    for config, options in (
        (SENSITIVE_FILES, {"authorizer": twin}),  # equal, not identical
        (SENSITIVE_FILES, {}),  # the default authorizer
        # one more option
        (SENSITIVE_FILES, {"authorizer": first, "namespace_modes": {"pages": 0o640}}),
        (plain, {"authorizer": first}),  # another configuration
    ):
        held = storage.open_facade(config, root, cache_dir=cache, **options)
        _refused_as_forgotten(root)
        del held
    assert twin.asked == []

    held = storage.open_facade(SENSITIVE_FILES, root, authorizer=first, cache_dir=cache)
    del held
    tables()  # dropped: the description itself is back, and is reopened
    first.asked.clear()
    with acting_as(Caller.system("cli")):
        assert storage.dir_view(root / "wiki").files.read("a.md") == b"a"
        with pytest.raises(AccessDenied):
            storage.dir_view(root / "vault").files.read("s.md")
    assert {(op, location) for _c, op, location in first.asked} >= {("read", "vault")}


def test_an_identical_reopening_somewhere_else_does_not_reconnect(
    tmp_path: Path, tables: Any, monkeypatch: Any
) -> None:
    """The same spelling over another directory is another place: the description that
    was forgotten there is not this one, so the root stays refused."""
    root = _prepared_root(tmp_path)
    (root / "wiki" / "a.md").write_bytes(b"a")
    cache = tmp_path / "cache"
    first = RecordingAuthorizer(deny_all=True)
    storage.open_facade(SENSITIVE_FILES, root, authorizer=first, cache_dir=cache)
    _forget_all(tmp_path, monkeypatch, tables)
    root.rename(tmp_path / "moved")
    replacement = _prepared_root(tmp_path)
    (replacement / "wiki" / "a.md").write_bytes(b"a")
    held = storage.open_facade(SENSITIVE_FILES, root, authorizer=first, cache_dir=cache)
    _refused_as_forgotten(root)
    del held
    tables()
    _refused_as_forgotten(root)


def test_changing_the_config_dictionary_after_the_open_does_not_loosen_the_reopen(
    tmp_path: Path, tables: Any
) -> None:
    import copy

    root = _prepared_root(tmp_path)
    config = copy.deepcopy(SENSITIVE_FILES)
    storage.facade_for(root, config)
    config["storage"]["adapters"]["vault"]["sensitive"] = False
    config["storage"]["adapters"]["vault"]["corpus_policy"] = {
        "embedded": True,
        "recallable": True,
        "merge_eligible": True,
    }
    tables()
    _assert_vault_is_still_a_vault(root)


def test_a_listing_through_an_external_root_does_not_leak_a_vault(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer(deny=_VAULT_OPS)
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    (root / "wiki" / "link").symlink_to(root / "excluded" / "contacts", target_is_directory=True)
    view = storage.dir_view(root / "wiki", external_roots=[root / "excluded"])
    with acting_as(Caller.system("cli")):
        assert names(view.files.list()) == ["a.md"]
        assert names(view.pages.list(hidden=True)) == ["a.md"]
        with pytest.raises(AccessDenied):  # a listing that starts inside the vault is refused
            view.files.list("link/")
        with pytest.raises(AccessDenied):
            view.files.read("link/ada.md")
        authorizer.deny = set()
        assert names(view.files.list()) == ["a.md", "link/ada.md"]
        assert view.files.read("link/ada.md") == b"secret"
    del store


def test_a_view_with_external_roots_still_gates_its_own_directory(tmp_path: Path) -> None:
    """A followed link can lead out of every store; the view's directory is asked anyway."""
    authorizer = RecordingAuthorizer(deny={("read", DEFAULT), ("put", DEFAULT)})
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    projects = tmp_path / "projects"
    (projects / "scope").mkdir(parents=True)
    (projects / "scope" / "m.md").write_bytes(b"memory")
    (root / "raw" / "auto").mkdir(parents=True)
    (root / "raw" / "auto" / "scope").symlink_to(projects / "scope", target_is_directory=True)
    view = storage.dir_view(root / "raw", external_roots=[projects])
    with acting_as(Caller.system("cli")):
        with pytest.raises(AccessDenied):
            view.files.read("auto/scope/m.md")
        with pytest.raises(AccessDenied):
            view.files.put("auto/scope/new.md", b"x")
        assert sorted(p.name for p in (projects / "scope").iterdir()) == ["m.md"]
        authorizer.deny = set()
        assert view.files.read("auto/scope/m.md") == b"memory"
    del store


def test_a_nested_memory_location_is_listed_only_when_it_allows_list(tmp_path: Path) -> None:
    authorizer = RecordingAuthorizer()
    token = tmp_path / "token"
    store = storage.open_facade(
        {"storage": {"backend": "memory", "history": "none"}},
        token,
        authorizer=authorizer,
        cache_dir=tmp_path / "cache",
    )
    whole = storage.dir_view(token)
    with acting_as(Caller.system("cli")):
        whole.files.put("wiki/a.md", b"a")
        whole.files.put("excluded/contacts/ada.md", b"secret")
        assert names(whole.files.list()) == ["excluded/contacts/ada.md", "wiki/a.md"]
        assert names(whole.files.list(recursive=False)) == []
        authorizer.deny = {("list", "excluded")}
        assert names(whole.files.list()) == ["wiki/a.md"]
        assert names(whole.pages.list(hidden=True)) == ["wiki/a.md"]
        with pytest.raises(AccessDenied):
            whole.files.list("excluded/")
    assert not token.exists()
    del store


def test_a_case_alias_gets_the_same_treatment_and_name(tmp_path: Path, monkeypatch: Any) -> None:
    from tests.env_contract import require

    require("case_folding_volume")
    store, root = _vault_store(tmp_path)
    seen: list[tuple[str, str]] = []

    def recorder(
        access: Any, treatment: str, name: str, data: bytes, *, chunk: Any = None
    ) -> bytes:
        seen.append((treatment, name))
        return data

    monkeypatch.setattr(wiki_dir, "_privacy_step", recorder)
    (root / "wiki" / "_verdicts").mkdir()
    (root / "wiki" / "_verdicts" / "2026-11.jsonl").write_bytes(b"")
    with acting_as(Caller.system("cli")):
        storage.dir_view(root).files.append("wiki/_verdicts/2026-11.jsonl", b"a")
        storage.dir_view(root).files.append("WIKI/_Verdicts/2026-11.JSONL", b"b")
        storage.dir_view(root / "WIKI").files.append("_VERDICTS/2026-11.jsonl", b"c")
        storage.append_file(tmp_path / "KNOWLEDGE" / "Wiki" / "_Verdicts" / "2026-11.jsonl", b"d")
        assert seen == [("route", "wiki/_verdicts/2026-11.jsonl")] * 4
        seen.clear()
        # not on disk yet: the name is as given, the treatment is the folded name's
        storage.dir_view(root).files.append("WIKI/_Pending_Merges.md", b"x")
        assert seen == [("route", "wiki/_Pending_Merges.md")]
    del store


def test_an_open_stores_audit_ledger_is_never_reached_through_a_view(tmp_path: Path) -> None:
    store, root = _vault_store(tmp_path)  # its cache directory is not the default one
    ledger = tmp_path / "cache" / "access-audit.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.touch()
    with acting_as(Caller.system("cli")):
        storage.dir_view(root).files.read("excluded/contacts/ada.md")  # an audit row, or a count
    assert ledger.is_file()
    before = ledger.read_bytes()
    view = storage.dir_view(tmp_path)
    for refused in (
        lambda: view.files.read("cache/access-audit.jsonl"),
        lambda: view.files.put("cache/access-audit.jsonl", b""),
        lambda: view.files.append("cache/ACCESS-AUDIT.jsonl", b"x"),
        lambda: view.files.delete("cache/access-audit.jsonl"),
        lambda: view.files.move("cache/access-audit.jsonl", "gone.jsonl"),
        lambda: storage.remove_file(ledger),
        lambda: storage.dir_view(tmp_path / "cache").files.read("access-audit.jsonl"),
    ):
        with pytest.raises(local.LocalRefusal, match="audit ledger"):
            refused()
    assert "cache/access-audit.jsonl" not in names(view.files.list("cache/"))
    assert ledger.read_bytes() == before
    del store


# -- review of PR 3529 (athenaeum#3513): follow-ups ----------------------------------------


def test_a_symlinked_file_is_also_gated_in_the_directory_that_holds_it(tmp_path: Path) -> None:
    """The entry lives where it sits, not only where it leads: a link in the default
    location that leads into the vault is refused by the default location's authorizer
    too. Kills the mutant that gates only the link's target."""
    authorizer = RecordingAuthorizer(deny={("read", "wiki-markdown-embedded")})
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    view = storage.dir_view(root)
    (root / "wiki" / "link.md").symlink_to(root / "excluded" / "contacts" / "ada.md")
    with acting_as(Caller.system("cli")):
        assert view.files.read("excluded/contacts/ada.md") == b"secret"  # the vault allows it
        with pytest.raises(AccessDenied):
            view.files.read("wiki/link.md")
    del store


def test_a_listing_walk_asks_every_facade_reopened_for_its_start_gate(
    tmp_path: Path, tables: Any, monkeypatch: Any
) -> None:
    """Nine descriptions of one root; the facades the start gate reopened are dropped
    between the gate and the walk. The one that refuses ``list`` on the nested vault
    must still be asked, or the vault is listed (names only). Kills the mutant that does
    not keep the reopened facades alive for the walk (athenaeum#3513)."""
    import gc

    from athenaeum.storage import facade as facade_mod

    root = _prepared_root(tmp_path)
    (root / "wiki" / "a.md").write_bytes(b"a")
    refusing = RecordingAuthorizer(deny={("list", "vault")})
    authorizers = [RecordingAuthorizer() for _ in range(8)]
    authorizers.insert(4, refusing)
    stores = [
        storage.open_facade(SENSITIVE_FILES, root, authorizer=a, cache_dir=tmp_path / "cache")
        for a in authorizers
    ]
    del stores
    tables()  # every facade dropped; the nine descriptions stay
    # one permissive opening the caller still holds: it alone is "live" at the walk unless
    # the reopened ones are kept
    held = storage.open_facade(
        SENSITIVE_FILES, root, authorizer=RecordingAuthorizer(), cache_dir=tmp_path / "cache"
    )
    real = wiki_dir.DirView._access

    def gc_after_the_gate(self: Any, *args: Any, **kw: Any) -> Any:
        found = real(self, *args, **kw)
        facade_mod._RETAINED.clear()  # the reopened facades are held only a few at a time
        gc.collect()
        return found

    monkeypatch.setattr(wiki_dir.DirView, "_access", gc_after_the_gate)
    with acting_as(Caller.system("cli")):
        listed = names(storage.dir_view(root).files.list())
    assert listed == ["wiki/a.md"]
    del held


def test_the_forgotten_root_refusal_says_a_restart_is_needed_not_just_a_reopen(
    tmp_path: Path, tables: Any, monkeypatch: Any
) -> None:
    """Reopening with other option objects never lifts the mark (athenaeum#3554 allows
    only an identical reopening), so the message names a restart and the identity rule."""
    root = _prepared_root(tmp_path)
    storage.open_facade(SENSITIVE_FILES, root, authorizer=RecordingAuthorizer())
    _forget_all(tmp_path, monkeypatch, tables)
    with acting_as(Caller.system("cli")):
        with pytest.raises(local.LocalRefusal) as raised:
            storage.dir_view(root / "vault").files.read("s.md")
    text = str(raised.value)
    assert "restarted" in text and "very same option objects" in text


def test_the_stamp_walk_stops_at_a_nested_location_that_refuses_list(tmp_path: Path) -> None:
    """athenaeum#4229: the walk that only stats is gated as the listing is."""
    authorizer = RecordingAuthorizer()
    store, root = _vault_store(tmp_path, authorizer=authorizer)
    view = storage.dir_view(root)
    with acting_as(Caller.system("cli")):
        allowed = view.pages.stamps()
        authorizer.deny = {("list", "excluded")}
        refused = view.pages.stamps()

    assert allowed is not None and refused is not None
    assert [n for n in allowed if n.startswith("excluded/")]
    assert [n for n in refused if n.startswith("excluded/")] == []
    del store


def test_a_stamp_changes_when_only_the_change_time_does(tmp_path: Path) -> None:
    """A file rewritten in place with its old length and modification time."""
    root = tmp_path / "s"
    root.mkdir()
    page = root / "a.md"
    page.write_bytes(b"before")
    before = page.stat()
    view = storage.dir_view(root)
    with acting_as(Caller.system("cli")):
        first = view.pages.stamps()
        time.sleep(0.05)  # a change time of its own on a coarse clock
        page.write_bytes(b"after!")
        os.utime(page, ns=(before.st_atime_ns, before.st_mtime_ns))
        second = view.pages.stamps()

    assert first is not None and second is not None
    assert first["a.md"] != second["a.md"]
