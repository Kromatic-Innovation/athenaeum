# SPDX-License-Identifier: Apache-2.0
"""``storage.dir_view``: the directory view for path-only callers (athenaeum#3517)."""

from __future__ import annotations

import inspect
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import local, wiki_dir
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import ANY, BackendKeyError, ConflictError, NotFoundError
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    facade,
)
from tests.storage.test_screening import NOTE, SentinelClassifier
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
    assert stamp == storage.Stamp(2, on_disk.st_mtime_ns, on_disk.st_ctime_ns, on_disk.st_ino)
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
    store = facade(tmp_path, SENSITIVE_FILES, authorizer=authorizer)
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
        vault.append("old.jsonl", b"x")  # an existing file keeps its mode
        vault.put("old.jsonl", b"y")
        assert mode(root / "vault" / "old.jsonl") == 0o644
        # Counter-example: the location beside it is not sensitive and is unchanged.
        wiki = storage.dir_view(root / "wiki").files
        wiki.append("_log.jsonl", b"x")
        wiki.put("b.json", b"x", mode=0o644)
        assert mode(root / "wiki" / "_log.jsonl") == 0o644
        assert mode(root / "wiki" / "b.json") == 0o644
    del store


def test_a_view_stops_being_bound_when_its_facade_is_gone(tmp_path: Path) -> None:
    store = facade(tmp_path, authorizer=RecordingAuthorizer(deny_all=True))
    view = storage.dir_view(tmp_path / "knowledge" / "wiki")
    with acting_as(Caller.system("cli")), pytest.raises(AccessDenied):
        view.files.put("x.md", b"x")
    del store
    import gc

    gc.collect()
    with acting_as(Caller.system("cli")):
        view.files.put("x.md", b"x")  # decided again on each call
    assert (tmp_path / "knowledge" / "wiki" / "x.md").read_bytes() == b"x"


def test_bound_view_passes_with_no_ambient_caller(tmp_path: Path) -> None:
    """Transitional (athenaeum#3225 makes the missing caller a refusal)."""
    authorizer = RecordingAuthorizer(deny_all=True)
    store = facade(tmp_path, SENSITIVE_FILES, authorizer=authorizer)
    root = tmp_path / "knowledge"
    (root / "vault" / "s.md").write_bytes(b"secret")
    wiki = storage.dir_view(root / "wiki")
    with acting_as(None):
        wiki.files.put("_pending_merges.md", b"x")
        assert wiki.files.read("_pending_merges.md") == b"x"
        assert wiki.files.delete("_pending_merges.md") is True
        # ... and is audited where the facade audits: a sensitive location.
        assert storage.dir_view(root / "vault").files.read("s.md") == b"secret"
    (row,) = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert row["principal"] == "system:unattributed" and row["op"] == "read"
    assert (row["location"], row["outcome"]) == ("vault", "granted")
    # A caller that is named and denied is refused.
    with acting_as(Caller.system("cli")), pytest.raises(AccessDenied):
        wiki.files.read("_pending_merges.md")
    del store


def test_a_facade_that_requires_a_caller_refuses_an_unattributed_view_call(tmp_path: Path) -> None:
    store = facade(tmp_path, require_caller=True)
    view = storage.dir_view(tmp_path / "knowledge" / "wiki")
    with acting_as(None):
        with pytest.raises(storage.NoCallerError):
            view.files.put("x.md", b"x")
        with pytest.raises(storage.NoCallerError):
            view.files.read("x.md")
    assert view.files.read("x.md") is None  # the suite's ambient test caller is named
    del store


def test_view_write_is_byte_exact_during_the_wave(tmp_path: Path) -> None:
    """TRANSITIONAL: athenaeum#3225 inverts this test.

    A view write stores exactly the bytes it is given, as the direct file write it
    replaces did. Once athenaeum#3225 switches screening on inside ``_privacy_step``
    the stored bytes of a ``route`` object are the screened ones and this test asserts
    the opposite.
    """
    classifier = SentinelClassifier()
    store = facade(tmp_path, screening_config(), classifier=classifier)
    root = tmp_path / "knowledge"
    note = NOTE.encode()
    with acting_as(Caller.system("cli")):
        store.pages.put("screened.md", note)
        assert store.pages.read("screened.md") != note  # the classifier rewrites a facade put
        calls = len(classifier.calls)
        assert storage.dir_view(root / "wiki").pages.put("exact.md", note)
        storage.dir_view(root / "raw").files.put("sessions/n.md", note)
        storage.dir_view(root / "raw").files.append("sessions/log.md", note)
        storage.write_file(root / "wiki" / "_pending_questions.md", note)
        assert len(classifier.calls) == calls  # nothing was screened
        assert (root / "wiki" / "exact.md").read_bytes() == note
        assert (root / "raw" / "sessions" / "n.md").read_bytes() == note
        assert (root / "raw" / "sessions" / "log.md").read_bytes() == note
        assert (root / "wiki" / "_pending_questions.md").read_bytes() == note
        # the raw file is not stamped and not marked adopted
        assert store._screening.is_unadopted("sessions/n.md", note)


# -- the privacy choke point ------------------------------------------------------------


def test_every_view_write_passes_the_privacy_step(tmp_path: Path, monkeypatch: Any) -> None:
    seen: list[tuple[str, str, bytes]] = []

    def recorder(treatment: str, name: str, data: bytes, caller: Any) -> bytes:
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


def test_the_bytes_the_privacy_step_returns_are_the_bytes_stored(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(wiki_dir, "_privacy_step", lambda t, n, data, c: data.upper())
    root = tmp_path / "s"
    view = storage.dir_view(root)
    view.files.put("a.md", b"abc")
    view.files.append("b.md", b"abc")
    view.files.move("a.md", "c.md")
    assert (root / "b.md").read_bytes() == b"ABC"
    assert (root / "c.md").read_bytes() == b"ABC" and not (root / "a.md").exists()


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
    assert params(wiki_dir._Files.append) == ["name", "data", "mode"]
    assert params(wiki_dir._Files.move) == ["src", "dst", "overwrite"]
    assert params(storage.write_file) == ["path", "data", "expect", "mode"]
    assert params(storage.append_file) == ["path", "data", "mode"]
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
