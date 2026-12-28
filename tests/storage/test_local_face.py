# SPDX-License-Identifier: Apache-2.0
"""The local face of the storage package (athenaeum#3236).

Typed machine-local kinds, the process runner and the path handoff, in
``athenaeum.storage.local``.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from athenaeum import config_core, serve_settings, spend_settings
from athenaeum.storage import local

SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"


ALL_APIS = tuple(sorted(local.APIS - {"config"}))


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def _umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture(autouse=True)
def _no_store_locations():
    local._reset_store_locations()
    yield
    local._reset_store_locations()


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture
def kinds(cache: Path):
    """A private and a non-private kind of each shape, on a fresh cache root."""
    local.register_kind("t_priv_file", private=True, relpath="priv/file.json", apis=ALL_APIS)
    local.register_kind("t_pub_file", private=False, relpath="pub/file.json", apis=ALL_APIS)
    local.register_kind("t_priv_dir", private=True, relpath="privdir", shape="dir", apis=ALL_APIS)
    local.register_kind("t_pub_dir", private=False, relpath="pubdir", shape="dir", apis=ALL_APIS)
    yield
    for name in ("t_priv_file", "t_pub_file", "t_priv_dir", "t_pub_dir"):
        local._unregister_kind(name)


# --- the cache root is today's ------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    [
        "argument",
        "env",
        "env_tilde",
        "env_empty",
        "default",
        "argument_beats_env",
        "tilde_argument",
    ],
)
def test_cache_root_matches_config_resolve_cache_dir(scenario, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ATHENAEUM_CACHE_DIR", raising=False)
    arg = None
    if scenario == "argument":
        arg = tmp_path / "arg"
    elif scenario == "env":
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "env"))
    elif scenario == "env_tilde":
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", "~/from-env")
    elif scenario == "env_empty":
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", "")
    elif scenario == "argument_beats_env":
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "env"))
        arg = tmp_path / "arg"
    elif scenario == "tilde_argument":
        arg = Path("~/from-arg")
    assert local.cache_root(arg) == config_core.resolve_cache_dir(arg)


def test_kinds_resolve_to_todays_cache_paths(cache):
    from athenaeum import (
        contact_index_cache,
        erasure,
        librarian,
        push_metrics,
        raw_screening,
        search,
        wiki_dedupe,
    )
    from athenaeum.access import audit_log

    expected = {
        "audit_log": audit_log.default_audit_log_path(cache),
        "push_records": cache / push_metrics.PUSH_RECORDS_FILENAME,
        "push_references": cache / push_metrics.REFERENCE_RECORDS_FILENAME,
        "erasure_key": erasure.resolve_erasure_key_path(cache),
        "auto_memory_manifest": cache / librarian.AUTO_MEMORY_MANIFEST_NAME,
        "wiki_index": cache / search._DB_NAME,
        "wiki_dedupe_embeddings": cache / wiki_dedupe.WIKI_EMBED_CACHE_NAME,
        "wiki_vectors": cache / search._VECTOR_DIR,
        "contact_index": cache / contact_index_cache.CACHE_SUBDIR,
        "raw_screened": cache / raw_screening.LEDGER_DIRNAME,
    }
    for name, path in expected.items():
        assert local._locate(local.kind(name), cache) == path, name
    assert local._locate(local.kind("config"), root=cache) == cache / "athenaeum.yaml"


# --- modes --------------------------------------------------------------------


def test_private_state_file_is_0600_and_its_directory_0700(kinds, cache):
    local.state("t_priv_file", cache_dir=cache).put({"a": 1}, expect=None)
    assert mode(cache / "priv" / "file.json") == 0o600
    assert mode(cache / "priv") == 0o700


def test_non_private_state_file_follows_the_umask(kinds, cache):
    local.state("t_pub_file", cache_dir=cache).put({"a": 1}, expect=None)
    assert mode(cache / "pub" / "file.json") == 0o644
    assert mode(cache / "pub") == 0o755


def test_cache_root_that_already_exists_is_not_tightened(kinds, cache):
    cache.mkdir(mode=0o755)
    os.chmod(cache, 0o755)
    local.state("t_priv_file", cache_dir=cache).put(1, expect=None)
    assert mode(cache) == 0o755


def test_private_ledger_tightens_a_loose_file_on_next_append(cache):
    path = cache / "remote-audit.jsonl"
    cache.mkdir()
    path.write_text("")
    os.chmod(path, 0o644)
    local.ledger("audit_log", cache_dir=cache).append({"n": 1})
    assert mode(path) == 0o600


def test_non_private_ledger_is_not_forced_private(cache):
    local.ledger("push_records", cache_dir=cache).append({"n": 1})
    assert mode(cache / "_push_records.jsonl") == 0o644


def test_private_log_handler_file_is_0600(kinds, cache):
    local.register_kind("t_priv_log", private=True, relpath="logs/run.log", apis=ALL_APIS)
    try:
        handler = local.log_handler("t_priv_log", cache_dir=cache)
        try:
            lg = logging.getLogger("test_local_face.priv")
            lg.propagate = False
            lg.addHandler(handler)
            lg.warning("hello")
            handler.flush()
        finally:
            lg.removeHandler(handler)
            handler.close()
        assert mode(cache / "logs" / "run.log") == 0o600
        assert mode(cache / "logs") == 0o700
        assert "hello" in (cache / "logs" / "run.log").read_text()
    finally:
        local._unregister_kind("t_priv_log")


def test_log_lines_are_stamped_and_private(kinds, cache):
    local.register_kind("t_priv_log2", private=True, relpath="run.log", apis=ALL_APIS)
    try:
        lg = local.log("t_priv_log2", cache_dir=cache)
        lg.append("one\ntwo")
        rows = lg.read_text().splitlines()
        assert [r.split(" ", 1)[1] for r in rows] == ["one", "two"]
        assert mode(cache / "run.log") == 0o600
    finally:
        local._unregister_kind("t_priv_log2")


def test_secret_is_0600_and_requires_a_private_kind(kinds, cache):
    sec = local.secret("erasure_key", cache_dir=cache)
    assert sec.read() is None
    sec.write(b"k" * 32)
    assert sec.read() == b"k" * 32
    assert mode(cache / "_erasure_hmac_key") == 0o600
    sec.delete()
    assert sec.read() is None
    with pytest.raises(local.KindError, match="not private"):
        local.secret("t_pub_file", cache_dir=cache)


def test_secret_create_exclusive_makes_one_private_file(kinds, cache):
    sec = local.secret("erasure_key", cache_dir=cache)
    assert sec.create_exclusive(b"a" * 32) is True
    assert sec.create_exclusive(b"b" * 32) is False
    assert sec.read() == b"a" * 32
    assert mode(cache / "_erasure_hmac_key") == 0o600
    assert not [p for p in cache.iterdir() if p.name.startswith(".")]


def test_secret_create_exclusive_honours_the_store_location_guard(kinds, cache, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal):
        local.secret("erasure_key", cache_dir=cache, override=store / "k").create_exclusive(b"x")
    assert not (store / "k").exists()


def test_sqlite_file_modes_follow_the_kind(kinds, cache):
    local.register_kind("t_priv_db", private=True, relpath="db/x.sqlite", apis=ALL_APIS)
    try:
        conn = local.sqlite("t_priv_db", cache_dir=cache)
        conn.execute("create table t(a)")
        conn.execute("insert into t values (1)")
        conn.commit()
        conn.close()
        assert mode(cache / "db" / "x.sqlite") == 0o600
        assert mode(cache / "db") == 0o700
        pub = local.sqlite("wiki_index", cache_dir=cache)
        pub.close()
        assert mode(cache / "wiki-index.db") == 0o644
    finally:
        local._unregister_kind("t_priv_db")


def test_area_is_a_private_directory_of_named_objects(cache):
    area = local.area("contact_index", cache_dir=cache)
    assert area.list() == []
    area.put("b.bin", b"2")
    area.put("a.bin", b"1")
    assert area.list() == ["a.bin", "b.bin"]
    assert area.read("a.bin") == b"1"
    assert mode(cache / "contact-index") == 0o700
    assert mode(cache / "contact-index" / "a.bin") == 0o600
    area.delete("a.bin")
    area.delete("a.bin")
    assert area.list() == ["b.bin"]
    with pytest.raises(FileNotFoundError):
        area.read("a.bin")


@pytest.mark.parametrize("bad", ["", ".", "..", ".hidden", "a/b/c", "../x", "a\\b"])
def test_area_refuses_names_with_path_parts(cache, bad):
    area = local.area("contact_index", cache_dir=cache)
    with pytest.raises(local.KindError):
        area.put(bad, b"x")


def test_area_accepts_a_directory_kind_of_either_privacy_but_not_a_file_kind(kinds, cache):
    # athenaeum#3518 flips this: a non-private directory kind is an area too (its files
    # take the umask). A file kind is still refused.
    assert local.area("t_pub_dir", cache_dir=cache) is not None
    assert local.area("t_priv_dir", cache_dir=cache) is not None
    with pytest.raises(local.KindError, match="needs a dir kind"):
        local.area("t_priv_file", cache_dir=cache)


def test_temp_is_private_put_read_by_name_and_removed(tmp_path):
    with local.temp() as scratch:
        scratch.put("x", b"abc")
        assert scratch.read("x") == b"abc"
        root = scratch.path
        assert mode(root) == 0o700
        assert mode(root / "x") == 0o600
        with pytest.raises(local.KindError):
            scratch.put("../x", b"")
    assert not root.exists()


def test_export_writes_the_file_the_user_named(tmp_path):
    target = tmp_path / "out" / "dump.json"
    local.export(target).write('{"a": 1}')
    assert local.export(target).read() == b'{"a": 1}'
    assert mode(target) == 0o644


def test_config_round_trip_and_missing(tmp_path):
    root = tmp_path / "kb"
    assert local.read_config(root) is None
    local.write_config(root, "search_backend: fts5\n")
    assert local.read_config(root) == "search_backend: fts5\n"
    assert (root / "athenaeum.yaml").read_text() == "search_backend: fts5\n"


def test_resource_reads_package_data_and_refuses_escapes():
    assert b"athenaeum" in local.resource("athenaeum", "clock.py")
    with pytest.raises(local.KindError):
        local.resource("athenaeum", "../config.py")


# --- state compare-and-swap ---------------------------------------------------


def test_state_compare_and_swap(kinds, cache):
    st = local.state("t_pub_file", cache_dir=cache)
    assert st.get() is None
    v1 = st.put({"n": 1}, expect=None)
    got = st.get()
    assert got is not None and got.value == {"n": 1} and got.version == v1
    with pytest.raises(local.VersionConflict):
        st.put({"n": 2}, expect=None)
    v2 = st.put({"n": 2}, expect=v1)
    assert v2 != v1
    with pytest.raises(local.VersionConflict):
        st.put({"n": 3}, expect=v1)
    st.put({"n": 4}, expect=local.ANY)
    assert st.get().value == {"n": 4}
    st.delete()
    st.delete()
    assert st.get() is None
    with pytest.raises(local.VersionConflict):
        st.put({"n": 5}, expect="stale")


def test_ledger_appends_one_line_per_record(cache):
    led = local.ledger("push_records", cache_dir=cache)
    assert led.read() == []
    led.append({"a": 1})
    led.append({"b": "é"})
    assert led.read() == [{"a": 1}, {"b": "é"}]
    assert len((cache / "_push_records.jsonl").read_text().splitlines()) == 2


# --- kind registry ------------------------------------------------------------


def test_unknown_kind_and_wrong_shape_are_refused(cache):
    with pytest.raises(local.UnknownKindError):
        local.state("no_such_kind", cache_dir=cache)
    with pytest.raises(local.KindError, match="not registered for state"):
        local.state("wiki_vectors", cache_dir=cache)
    with pytest.raises(local.KindError, match="not registered for state"):
        local.state("config", cache_dir=cache)


@pytest.mark.parametrize("rel", ["", "/abs", "../up", "a/../../up"])
def test_register_kind_refuses_paths_that_leave_the_anchor(rel):
    with pytest.raises(local.KindError):
        local.register_kind("t_bad", private=False, relpath=rel, apis=("state",))


def test_register_kind_is_idempotent_but_not_redefinable():
    k = local.register_kind("t_once", private=False, relpath="once", apis=("state",))
    try:
        assert local.register_kind("t_once", private=False, relpath="once", apis=("state",)) == k
        with pytest.raises(local.KindError, match="already registered"):
            local.register_kind("t_once", private=True, relpath="once", apis=("state",))
    finally:
        local._unregister_kind("t_once")


# --- store locations ----------------------------------------------------------


def test_kind_inside_a_store_location_is_refused(kinds, cache):
    local.register_store_location(cache / "pub")
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.state("t_pub_file", cache_dir=cache)
    # A kind outside the store location is unaffected.
    local.state("t_priv_file", cache_dir=cache).put(1, expect=None)


def test_cache_root_that_is_a_store_location_refuses_every_kind(cache):
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("push_records", cache_dir=cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.handoff("wiki_vectors", cache_dir=cache)


def test_config_kind_may_live_in_a_store_location(tmp_path):
    root = tmp_path / "kb"
    local.register_store_location(root)
    local.write_config(root, "a: 1\n")
    assert local.read_config(root) == "a: 1\n"


def test_store_location_check_follows_symlinks(kinds, cache, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    cache.mkdir()
    (cache / "pub").symlink_to(store, target_is_directory=True)
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.state("t_pub_file", cache_dir=cache)


# --- run ----------------------------------------------------------------------


def test_run_executes_an_argument_list():
    done = local.run([sys.executable, "-c", "print('hi')"], capture_output=True, text=True)
    assert done.returncode == 0 and done.stdout.strip() == "hi"


def test_run_refuses_shell_true():
    with pytest.raises(local.LocalRefusal, match="shell=True"):
        local.run([sys.executable, "-c", "pass"], shell=True)
    with pytest.raises(local.LocalRefusal, match="argument list"):
        local.run("echo hi")


@pytest.mark.parametrize("tool", ["git", "cp", "mv", "rm", "tar"])
def test_run_refuses_file_tools(tool, tmp_path):
    marker = tmp_path / "marker"
    marker.write_text("x")
    with pytest.raises(local.LocalRefusal, match=tool):
        local.run([tool, "--version"])
    with pytest.raises(local.LocalRefusal, match=tool):
        local.run([f"/usr/bin/{tool}", str(marker)])
    with pytest.raises(local.LocalRefusal, match=tool):
        local.run([sys.executable, "-c", "pass"], executable=tool)
    assert marker.exists()


def test_run_allows_other_tools_with_file_tool_names_in_arguments():
    done = local.run(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", "git"],
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == "git"


# --- handoff ------------------------------------------------------------------


def test_handoff_substitutes_the_sentinel_with_the_kind_directory(cache):
    seen = {}

    def target(first, second, *, path, nested):
        seen.update(first=first, second=second, path=path, nested=nested)
        return "ok"

    result = local.handoff("wiki_vectors", cache_dir=cache).call(
        target,
        local.HANDOFF_PATH,
        "plain",
        path=local.HANDOFF_PATH,
        nested=[local.HANDOFF_PATH, {"k": local.HANDOFF_PATH}, (local.HANDOFF_PATH,)],
    )
    directory = cache / "wiki-vectors"
    assert result == "ok"
    assert seen["first"] == directory and seen["path"] == directory
    assert seen["second"] == "plain"
    assert seen["nested"] == [directory, {"k": directory}, (directory,)]
    assert directory.is_dir()


def test_handoff_directory_of_a_private_kind_is_0700(cache):
    local.handoff("contact_index", cache_dir=cache).call(lambda p: None, local.HANDOFF_PATH)
    assert mode(cache / "contact-index") == 0o700


def test_handoff_refuses_a_file_kind(cache):
    with pytest.raises(local.KindError, match="not registered for handoff"):
        local.handoff("wiki_index", cache_dir=cache)


# --- layering -----------------------------------------------------------------


def test_local_imports_only_the_standard_library_and_clock():
    tree = ast.parse((SRC / "storage" / "local.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported.add(node.module)
    non_stdlib = {m for m in imported if m.split(".")[0] not in sys.stdlib_module_names}
    assert non_stdlib == {"athenaeum.clock", "athenaeum.storage", "athenaeum.storage.backend"}


def test_importing_local_does_not_load_config_or_other_athenaeum_modules():
    code = (
        "import sys; import athenaeum.storage.local;"
        "print(sorted(m for m in sys.modules if m.startswith('athenaeum.') and m not in "
        "('athenaeum._rights_port','athenaeum.clock','athenaeum.storage','athenaeum.storage.local','athenaeum.storage.backend','athenaeum.storage.paths')))"
    )
    done = local.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = json.loads(done.stdout.replace("'", '"'))
    assert loaded == []


def test_storage_package_serves_local_lazily():
    from athenaeum import storage

    assert storage.local is local
    assert "local" in storage.__all__


def test_state_delete_waits_for_a_held_compare_and_swap_lock(kinds, cache):
    import fcntl
    import threading

    st = local.state("t_pub_file", cache_dir=cache)
    st.put({"n": 1}, expect=None)
    lock_path = cache / "pub" / "file.json.lock"
    fd = os.open(lock_path, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    done = threading.Event()
    worker = threading.Thread(target=lambda: (st.delete(), done.set()))
    worker.start()
    assert not done.wait(0.3)
    assert (cache / "pub" / "file.json").exists()
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
    worker.join(5)
    assert done.is_set() and st.get() is None


def test_area_list_ignores_in_flight_temporary_files(cache):
    area = local.area("contact_index", cache_dir=cache)
    area.put("a.bin", b"1")
    (cache / "contact-index" / ".a.bin.123.deadbeef").write_bytes(b"partial")
    assert area.list() == ["a.bin"]


# --- review follow-ups: contract hardening ------------------------------------


def test_any_is_the_backend_any(kinds, cache):
    import athenaeum.storage

    assert local.ANY is athenaeum.storage.ANY
    st = local.state("t_pub_file", cache_dir=cache)
    st.put({"n": 1}, expect=None)
    st.put({"n": 2}, expect=athenaeum.storage.ANY)
    assert st.get().value == {"n": 2}


@pytest.mark.parametrize("bad", [42, 1.5, b"v", True, object()])
def test_state_put_type_checks_expect(kinds, cache, bad):
    st = local.state("t_pub_file", cache_dir=cache)
    with pytest.raises(TypeError, match="expect"):
        st.put({"n": 1}, expect=bad)
    assert st.get() is None


def test_non_private_rewrite_keeps_an_existing_files_mode(tmp_path):
    root = tmp_path / "kb"
    local.write_config(root, "a: 1\n")
    assert mode(root / "athenaeum.yaml") == 0o644
    os.chmod(root / "athenaeum.yaml", 0o600)
    local.write_config(root, "a: 2\n")
    assert mode(root / "athenaeum.yaml") == 0o600
    assert local.read_config(root) == "a: 2\n"


def test_export_and_state_rewrites_keep_existing_modes(kinds, cache, tmp_path):
    target = tmp_path / "dump.txt"
    local.export(target).write("one")
    os.chmod(target, 0o640)
    local.export(target).write("two")
    assert mode(target) == 0o640
    st = local.state("t_pub_file", cache_dir=cache)
    st.put(1, expect=None)
    os.chmod(cache / "pub" / "file.json", 0o664)
    st.put(2, expect=local.ANY)
    assert mode(cache / "pub" / "file.json") == 0o664


@pytest.mark.parametrize("rel", ["privdir", "privdir/inner", "priv", ".", "./"])
def test_register_kind_refuses_overlapping_or_empty_relpaths(kinds, rel):
    with pytest.raises(local.KindError):
        local.register_kind("t_overlap", private=False, relpath=rel, apis=("state",))


def test_register_kind_allows_siblings_with_a_shared_prefix(kinds):
    local.register_kind("t_sibling", private=False, relpath="privdir2", apis=("state",))
    local._unregister_kind("t_sibling")


def test_register_kind_requires_known_apis():
    for apis in ((), ("nope",)):
        with pytest.raises(local.KindError, match="apis"):
            local.register_kind("t_noapi", private=False, relpath="noapi", apis=apis)


@pytest.mark.parametrize(
    ("call", "name"),
    [
        (local.state, "erasure_key"),
        (local.sqlite, "audit_log"),
        (local.ledger, "auto_memory_manifest"),
        (local.secret, "audit_log"),
        (local.area, "wiki_vectors"),
        (local.handoff, "audit_log"),
        (local.lock, "wiki_index"),
        (local.log, "push_records"),
        (local.log_handler, "push_records"),
    ],
)
def test_every_accessor_refuses_a_kind_not_registered_for_it(call, name, cache):
    with pytest.raises(local.KindError, match="not registered for"):
        call(name, cache_dir=cache)


def test_read_config_refuses_when_config_is_not_registered_for_it(tmp_path):
    old = local.kind("config")
    local._unregister_kind("config")
    try:
        local.register_kind(
            "config", private=False, relpath="athenaeum.yaml", anchor="root", apis=("state",)
        )
        with pytest.raises(local.KindError, match="not registered for config"):
            local.read_config(tmp_path)
    finally:
        local._unregister_kind("config")
        local.register_kind(
            "config",
            private=old.private,
            relpath=old.relpath,
            anchor=old.anchor,
            apis=tuple(old.apis),
        )


def test_registered_kinds_never_overlap():
    seen = [k for k in local.kinds().values() if k.anchor == "cache"]
    for i, ka in enumerate(seen):
        for kb in seen[i + 1 :]:
            pa, pb = Path(ka.relpath).parts, Path(kb.relpath).parts
            n = min(len(pa), len(pb))
            if pa[:n] != pb[:n]:
                continue
            # The one allowance (athenaeum#3518): a file kind inside a handoff-only directory.
            outer, inner = (ka, kb) if len(pa) < len(pb) else (kb, ka)
            assert len(pa) != len(pb) and local._may_nest(outer, inner), (ka.name, kb.name)


def test_new_private_kinds_resolve_to_todays_paths_and_modes(cache):
    from athenaeum import entity_index_cache, search

    assert local._locate(local.kind("config_env"), cache) == cache / "config.env"
    assert (
        local._locate(local.kind("entity_index"), cache) == cache / entity_index_cache.CACHE_SUBDIR
    )
    assert (
        local._locate(local.kind("vector_write_lock"), cache) == cache / search._VECTOR_WRITE_LOCK
    )
    local.secret("config_env", cache_dir=cache).write(b"K=V\n")
    assert mode(cache / "config.env") == 0o600
    local.area("entity_index", cache_dir=cache).put("x", b"1")
    assert mode(cache / "entity-index") == 0o700
    assert mode(cache / "entity-index" / "x") == 0o600
    with local.lock("vector_write_lock", cache_dir=cache):
        assert mode(cache / ".vector-write.lock") == 0o600


def test_audit_log_is_private_through_its_ledger_kind(tmp_path: Path) -> None:
    from athenaeum.access import audit_log

    assert local.kind("audit_log").private is True
    fresh = tmp_path / "fresh.jsonl"
    audit_log.append_audit_record(fresh, {"n": 1})
    assert mode(fresh) == 0o600
    loose = tmp_path / "loose.jsonl"
    loose.write_text("", encoding="utf-8")
    loose.chmod(0o644)
    audit_log.append_audit_record(loose, {"n": 2})
    assert mode(loose) == 0o600


def test_vector_write_lock_is_private_through_its_lock_kind(tmp_path):
    with local.lock("vector_write_lock", cache_dir=tmp_path):
        pass
    created = tmp_path / ".vector-write.lock"
    assert created.stat().st_mode & 0o777 == 0o600


def test_private_flags_match_the_modes_the_writing_code_uses_today():
    # The migrated cache modules (``contact_index_cache``, ``entity_index_cache``), like
    # ``audit_log`` (athenaeum#3257), ``erasure_key`` (athenaeum#3477) and ``vector_write_lock``
    # (athenaeum#3262), write through the local face, which makes the file 0600 itself: their
    # modules no longer name a mode, so a source scan for ``0o600`` says nothing about them
    # (athenaeum#3249). The kind's private flag is the contract; the 0600 modes are pinned by
    # the tests above.
    for kind_name in ("contact_index", "entity_index"):
        assert local.kind(kind_name).private is True, kind_name
    for kind_name, module in {
        "push_records": "push_metrics",
        "wiki_dedupe_embeddings": "wiki_dedupe",
    }.items():
        assert local.kind(kind_name).private is False, kind_name
        source = (SRC / f"{module}.py").read_text(encoding="utf-8")
        assert "0o600" not in source, f"{module} now narrows {kind_name}; register it private"


def test_run_refuses_bytes_and_non_path_argv0_and_launchers():
    with pytest.raises(local.LocalRefusal, match="string or path"):
        local.run([b"git", "--version"])
    with pytest.raises(local.LocalRefusal, match="string or path"):
        local.run([None])
    with pytest.raises(local.LocalRefusal, match="rm"):
        local.run([sys.executable, "-c", "pass"], executable=b"/bin/rm")
    for launcher in (
        "sh",
        "bash",
        "zsh",
        "env",
        "xcrun",
        "/bin/sh",
        "/usr/bin/env",
        "/usr/bin/xcrun",
    ):
        with pytest.raises(local.LocalRefusal, match="any command"):
            local.run([launcher, "-c", "git status"])
    with pytest.raises(local.LocalRefusal, match="any command"):
        local.spawn(["xcrun", "git", "status"])


def test_run_refuses_git_under_another_name():
    for tool in (
        "git-fetch",
        "/usr/lib/git-core/git-fetch",
        "/Library/Developer/CommandLineTools/usr/libexec/git-core/git-upload-pack",
        "GIT-push.exe",
    ):
        with pytest.raises(local.LocalRefusal, match="git-"):
            local.run([tool, "--version"])
        with pytest.raises(local.LocalRefusal, match="git-"):
            local.spawn([tool, "--version"])
    with pytest.raises(local.LocalRefusal, match="git-"):
        local.run([sys.executable, "-c", "pass"], executable="/x/libexec/git-core/git-fetch")


def test_handoff_sentinel_cannot_be_stringified():
    for convert in (str, lambda v: f"{v}", format, os.fspath, os.fsencode):
        with pytest.raises(TypeError, match="sentinel"):
            convert(local.HANDOFF_PATH)
    assert repr(local.HANDOFF_PATH) == "HANDOFF_PATH"


def test_handoff_refuses_when_no_sentinel_was_substituted(cache):
    called = []
    with pytest.raises(local.LocalRefusal, match="HANDOFF_PATH"):
        local.handoff("wiki_vectors", cache_dir=cache).call(called.append, "plain", k=[1, {"a": 2}])
    assert called == []
    assert not (cache / "wiki-vectors").exists()


def test_handoff_substitution_preserves_container_types(cache):
    import collections

    Pair = collections.namedtuple("Pair", "left right")
    seen = {}
    dd = collections.defaultdict(list, {"p": local.HANDOFF_PATH})
    od = collections.OrderedDict([("p", local.HANDOFF_PATH), ("q", 1)])
    local.handoff("wiki_vectors", cache_dir=cache).call(
        lambda *a, **k: seen.update(a=a, k=k),
        Pair(local.HANDOFF_PATH, 2),
        dd,
        od=od,
    )
    directory = cache / "wiki-vectors"
    pair, new_dd = seen["a"]
    assert isinstance(pair, Pair) and pair == Pair(directory, 2)
    assert isinstance(new_dd, collections.defaultdict) and new_dd.default_factory is list
    assert new_dd["p"] == directory
    assert isinstance(seen["k"]["od"], collections.OrderedDict)
    assert list(seen["k"]["od"].items()) == [("p", directory), ("q", 1)]


def test_lock_serialises_holders(cache):
    import threading

    order = []
    with local.lock("vector_write_lock", cache_dir=cache):

        def other():
            with local.lock("vector_write_lock", cache_dir=cache):
                order.append("other")

        t = threading.Thread(target=other)
        t.start()
        t.join(0.3)
        assert order == [] and t.is_alive()
        order.append("first")
    t.join(5)
    assert order == ["first", "other"]


# --- operator override paths (athenaeum#3445) -----------------------------------


def test_override_replaces_the_cache_location_and_keeps_the_private_mode(cache, tmp_path):
    target = tmp_path / "elsewhere" / "audit.jsonl"
    local.ledger("audit_log", cache_dir=cache, override=target).append({"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    assert mode(target) == 0o600
    assert not (cache / "remote-audit.jsonl").exists()
    # the operator's directory is only created, 0700, when it was absent
    assert mode(target.parent) == 0o700


def test_override_never_tightens_an_existing_parent(cache, tmp_path):
    parent = tmp_path / "shared"
    parent.mkdir(mode=0o755)
    os.chmod(parent, 0o755)
    local.ledger("audit_log", cache_dir=cache, override=parent / "a.jsonl").append({"a": 1})
    assert mode(parent) == 0o755
    assert mode(parent / "a.jsonl") == 0o600


def test_override_climbing_out_of_the_cache_root_never_tightens_the_outside(cache, tmp_path):
    outside = tmp_path / "shared"
    outside.mkdir()
    os.chmod(outside, 0o755)
    cache.mkdir()
    os.chmod(cache, 0o755)
    before = mode(tmp_path)
    local.ledger("audit_log", cache_dir=cache, override=cache / ".." / "shared" / "a.jsonl").append(
        {"a": 1}
    )
    assert mode(outside) == 0o755
    assert mode(tmp_path) == before and mode(cache) == 0o755
    assert mode(outside / "a.jsonl") == 0o600


def test_override_keeps_the_api_binding(cache, tmp_path):
    with pytest.raises(local.KindError, match="not registered for state"):
        local.state("audit_log", cache_dir=cache, override=tmp_path / "x")


def test_override_is_refused_for_a_kind_that_is_not_overridable(cache, tmp_path):
    with pytest.raises(local.KindError, match="not overridable"):
        local.ledger("push_records", cache_dir=cache, override=tmp_path / "x")


@pytest.mark.parametrize("shape,anchor", [("dir", "cache"), ("file", "root")])
def test_only_cache_file_kinds_can_be_overridable(shape, anchor):
    with pytest.raises(local.KindError, match="only cache file kinds"):
        local.register_kind(
            "t_bad_override",
            private=False,
            relpath="bad",
            shape=shape,
            anchor=anchor,
            apis=("ledger",),
            overridable=True,
        )


def test_override_env_is_read_by_the_kind_and_the_argument_beats_it(cache, tmp_path, monkeypatch):
    env_path = tmp_path / "env.jsonl"
    arg_path = tmp_path / "arg.jsonl"
    monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", str(env_path))
    local.ledger("audit_log", cache_dir=cache).append({"v": "env"})
    assert env_path.exists() and mode(env_path) == 0o600
    local.ledger("audit_log", cache_dir=cache, override=arg_path).append({"v": "arg"})
    assert arg_path.exists()
    assert local.ledger("audit_log", cache_dir=cache).read() == [{"v": "env"}]


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_override_means_unset(cache, blank, monkeypatch):
    monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", blank)
    local.ledger("audit_log", cache_dir=cache, override=blank).append({"a": 1})
    assert (cache / "remote-audit.jsonl").exists()


def test_override_expands_tilde(cache, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    local.ledger("audit_log", cache_dir=cache, override="~/a.jsonl").append({"a": 1})
    assert (tmp_path / "home" / "a.jsonl").exists()


def test_override_inside_a_store_location_is_refused(cache, tmp_path):
    store = tmp_path / "wiki"
    store.mkdir()
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.ledger("audit_log", cache_dir=cache, override=store / "a.jsonl")


def test_override_env_must_be_a_variable_name():
    with pytest.raises(local.KindError, match="override_env"):
        local.register_kind(
            "t_bad_env", private=False, relpath="bad2", apis=("ledger",), override_env="NOT OK"
        )


# Parity with the real resolvers. config and spend may be imported here; local cannot.


@pytest.mark.parametrize("level", ["default", "env", "env_tilde", "env_blank", "yaml", "cli"])
def test_audit_log_override_matches_config_resolve_serve_audit_log(
    level, cache, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ATHENAEUM_SERVE_AUDIT_LOG", raising=False)
    cfg: dict = {}
    cli = None
    if level == "env":
        monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", str(tmp_path / "e.jsonl"))
    elif level == "env_tilde":
        monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", "~/e.jsonl")
    elif level == "env_blank":
        monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", " ")
        cfg = {"serve": {"audit_log": str(tmp_path / "y.jsonl")}}
    elif level == "yaml":
        cfg = {"serve": {"audit_log": str(tmp_path / "y.jsonl")}}
    elif level == "cli":
        monkeypatch.setenv("ATHENAEUM_SERVE_AUDIT_LOG", str(tmp_path / "e.jsonl"))
        cfg = {"serve": {"audit_log": str(tmp_path / "y.jsonl")}}
        cli = str(tmp_path / "c.jsonl")
    resolved = serve_settings.resolve_serve_audit_log(cfg, cli)
    # A caller with config passes the resolver's answer; an env-only caller passes nothing.
    via_resolver = local._locate(local.kind("audit_log"), cache, override=resolved)
    assert via_resolver == (resolved if resolved is not None else cache / "remote-audit.jsonl")
    if level in ("default", "env", "env_tilde", "env_blank"):
        # blank env with a yaml value is the one tier local cannot see: yaml is the caller's
        expect = resolved if level != "env_blank" else None
        assert local._locate(local.kind("audit_log"), cache) == (
            expect if expect is not None else cache / "remote-audit.jsonl"
        )


@pytest.mark.parametrize("level", ["default", "env", "env_tilde", "env_blank", "yaml"])
def test_spend_ledger_override_matches_spend_resolve_ledger_path(
    level, cache, tmp_path, monkeypatch
):
    from athenaeum import spend

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER", raising=False)
    cfg: dict = {}
    if level == "env":
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", str(tmp_path / "e.jsonl"))
    elif level == "env_tilde":
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", "~/e.jsonl")
    elif level == "env_blank":
        monkeypatch.setenv("ATHENAEUM_SPEND_LEDGER", "  ")
        cfg = {"spend": {"ledger_path": str(tmp_path / "y.jsonl")}}
    elif level == "yaml":
        cfg = {"spend": {"ledger_path": str(tmp_path / "y.jsonl")}}
    expected = spend.resolve_ledger_path(cfg, cache_dir=cache)
    override = spend_settings.resolve_spend_ledger_path(cfg)
    assert local._locate(local.kind("spend_ledger"), cache, override=override) == expected
    if level != "yaml":
        # env tier and default need no help from the caller
        assert local._locate(local.kind("spend_ledger"), cache) == (
            expected if level != "env_blank" else cache / "spend.jsonl"
        )
    assert expected == local._locate(local.kind("spend_ledger"), cache, override=override)


def test_default_spend_and_audit_locations_are_todays(cache, monkeypatch):
    from athenaeum import spend
    from athenaeum.access import audit_log

    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER", raising=False)
    monkeypatch.delenv("ATHENAEUM_SERVE_AUDIT_LOG", raising=False)

    assert local._locate(local.kind("spend_ledger"), cache) == spend.default_ledger_path(cache)
    assert local._locate(local.kind("audit_log"), cache) == audit_log.default_audit_log_path(cache)


# --- store-location refusal on every write (athenaeum#3445) ----------------------


def _store(tmp_path: Path) -> Path:
    store = tmp_path / "wiki"
    store.mkdir()
    return store


ANY = local.ANY


@pytest.mark.parametrize("which", ["state.put", "ledger", "log", "secret", "area", "handoff"])
def test_a_store_registered_after_the_accessor_was_built_is_still_enforced(
    which, kinds, cache, tmp_path
):
    accessors = {
        "state.put": (local.state("t_pub_file", cache_dir=cache), lambda a: a.put({}, expect=ANY)),
        "ledger": (local.ledger("t_pub_file", cache_dir=cache), lambda a: a.append({"a": 1})),
        "log": (local.log("t_pub_file", cache_dir=cache), lambda a: a.append("x")),
        "secret": (local.secret("t_priv_file", cache_dir=cache), lambda a: a.write(b"x")),
        "area": (local.area("t_priv_dir", cache_dir=cache), lambda a: a.put("x", b"1")),
        "handoff": (
            local.handoff("t_pub_dir", cache_dir=cache),
            lambda a: a.call(lambda p: None, local.HANDOFF_PATH),
        ),
    }
    accessor, write = accessors[which]
    write(accessor)  # fine before the store is declared
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        write(accessor)


def test_state_delete_and_secret_delete_and_area_delete_refuse(kinds, cache):
    st = local.state("t_pub_file", cache_dir=cache)
    sec = local.secret("t_priv_file", cache_dir=cache)
    ar = local.area("t_priv_dir", cache_dir=cache)
    st.put({}, expect=ANY)
    sec.write(b"x")
    ar.put("x", b"1")
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal):
        st.delete()
    with pytest.raises(local.LocalRefusal):
        sec.delete()
    with pytest.raises(local.LocalRefusal):
        ar.delete("x")
    assert (cache / "priv" / "file.json").exists() and (cache / "privdir" / "x").exists()


def test_held_lock_refuses_when_a_store_is_registered_before_entry(kinds, cache):
    held = local.lock("t_priv_file", cache_dir=cache)
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal), held:
        pass


def test_temp_area_put_checks_the_store_locations(tmp_path):
    with local.temp() as scratch:
        scratch.put("ok", b"1")
        import tempfile

        local.register_store_location(tempfile.gettempdir())
        with pytest.raises(local.LocalRefusal, match="temp area"):
            scratch.put("blocked", b"2")


def test_export_refuses_a_target_inside_a_store_location(tmp_path):
    store = _store(tmp_path)
    exp = local.export(store / "out" / "dump.json")
    exp.write(b"fine")
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal, match="export target"):
        exp.write(b"blocked")
    local.export(tmp_path / "outside.json").write(b"ok")


def test_export_read_is_bounded_by_max_bytes(tmp_path):
    target = tmp_path / "f.bin"
    target.write_bytes(b"0123456789")
    assert local.export(target).read(max_bytes=4) == b"0123"
    assert local.export(target).read() == b"0123456789"
    assert local.export(target).size() == 10


def test_log_handler_refuses_emits_once_a_store_is_registered(kinds, cache):
    handler = local.log_handler("t_pub_file", cache_dir=cache)
    logger = logging.getLogger("t3445-handler")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.error("before")
        local.register_store_location(cache)
        handler.handleError = lambda record: None  # type: ignore[method-assign]
        logger.error("after")
    finally:
        logger.removeHandler(handler)
        handler.close()
    text = (cache / "pub" / "file.json").read_text()
    assert "before" in text and "after" not in text


def test_a_root_anchored_non_config_kind_is_checked(tmp_path):
    local.register_kind("t_root", private=False, relpath="r.json", anchor="root", apis=("config",))
    try:
        store = _store(tmp_path)
        local.register_store_location(store)
        k = local.kind("t_root")
        with pytest.raises(local.LocalRefusal, match="store location"):
            local._locate(k, root=store)
        assert local._locate(k, root=tmp_path / "other") == tmp_path / "other" / "r.json"
    finally:
        local._unregister_kind("t_root")


def test_write_config_still_lives_in_the_store(tmp_path):
    store = _store(tmp_path)
    local.register_store_location(store)
    local.write_config(store, "a: 1\n")
    assert local.read_config(store) == "a: 1\n"


# --- the machine-local catalog (athenaeum#3445) -----------------------------------

#: kind name -> (relpath, private, api). Every cache-side file today's code writes.
CATALOG = {
    "spend_ledger": ("spend.jsonl", False, "ledger"),
    "batch_reservations": ("batch_reservations.jsonl", False, "ledger"),
    "batch_reconcile": ("batch_reconcile.jsonl", False, "ledger"),
    "run_summary": ("run_summary.jsonl", False, "ledger"),
    "hook_degradation": ("hook_degradation.jsonl", True, "ledger"),
    "witness_hook_errors": ("witness_hook_errors.jsonl", True, "ledger"),
    "pending_batches": ("pending_batches.json", False, "state"),
    "decision_notify_state": ("decision-notify-state.json", False, "state"),
    "push_failure_state": ("push_failure_state.json", True, "state"),
    "zero_yield_state": ("zero_yield_state.json", False, "state"),
    "recovery_yield_state": ("recovery_yield_state.json", False, "state"),
    "import_memory_state": ("import_memory_state.json", True, "state"),
    "full_rebuild_marker": ("full-rebuild-required.json", True, "state"),
    "index_refresh_owed": ("index-refresh-owed.json", True, "state"),
    "full_compile_stamp": ("full-compile-stamp.json", False, "state"),
    "ingest_manifest": ("ingest-manifest.json", False, "state"),
    "reasoning_trigger_stamp": ("reasoning-trigger-stamp.json", False, "state"),
    "fts5_manifest": ("fts5-manifest.json", False, "state"),
    "vector_manifest": ("vector-manifest.json", False, "state"),
    "spend_limit_notice": ("spend-limit-notice.json", False, "state"),
    "signal_mining_progress": ("signal-mining-progress.json", False, "state"),
    "repair_debt_counters": ("repair_debt_counters.json", True, "state"),
    "store_access_evidence": ("store_access_evidence.json", False, "state"),
    "body_email_index_unkeyed": ("registry-body-emails.json", True, "state"),
}

#: (module, constant) that names each catalog file in the writing code today.
SOURCE_CONSTANTS = {
    "spend_ledger": ("spend", "LEDGER_FILENAME"),
    "batch_reservations": ("spend", "RESERVATION_LEDGER_FILENAME"),
    "batch_reconcile": ("batch_state", "RECONCILE_LEDGER_FILENAME"),
    "run_summary": ("run_summary_log", "RUN_SUMMARY_LEDGER_FILENAME"),
    "hook_degradation": ("hook_status", "_DEGRADATION_FILENAME"),
    "witness_hook_errors": ("witness_readout", "HOOK_ERROR_FILENAME"),
    "pending_batches": ("batch_state", "_STORE_NAME"),
    "decision_notify_state": ("decision_notify", "STATE_FILENAME"),
    "push_failure_state": ("push_state", "STATE_NAME"),
    "zero_yield_state": ("zero_yield", "STATE_NAME"),
    "recovery_yield_state": ("recovery_yield", "STATE_NAME"),
    "import_memory_state": ("_cmd_import_memory", "STATE_FILENAME"),
    "full_rebuild_marker": ("index_rebuild_marker", "MARKER_NAME"),
    "index_refresh_owed": ("index_refresh_owed", "MARK_NAME"),
    "full_compile_stamp": ("librarian", "FULL_COMPILE_STAMP_NAME"),
    "ingest_manifest": ("librarian", "INGEST_MANIFEST_NAME"),
    "reasoning_trigger_stamp": ("librarian", "REASONING_TRIGGER_STAMP_NAME"),
    "fts5_manifest": ("search", "_FTS5_MANIFEST"),
    "vector_manifest": ("search", "_VECTOR_MANIFEST"),
    "spend_limit_notice": ("_cmd_index", "SPEND_LIMIT_NOTICE_STAMP_NAME"),
    "signal_mining_progress": ("signal_mining", "PROGRESS_STATE_NAME"),
    "repair_debt_counters": ("unfold", "REPAIR_DEBT_COUNTERS_NAME"),
    "store_access_evidence": ("store_access_evidence", "STATE_NAME"),
    "body_email_index_unkeyed": ("registry", "BODY_EMAIL_INDEX_NAME"),
}

#: Files that look machine-local but are deliberately not kinds, and why.
OUT_OF_SCOPE = {
    "bridge.sock": "AF_UNIX socket in a private mkdtemp dir; never under the cache root",
    "replay.jsonl": "spend backtest scratch file in a tempfile directory",
    "tools.json": "provider scratch file in a tempfile directory",
    "mcp.json": "provider scratch file in a tempfile directory",
    "schedule-run.log": "under the home directory, outside the cache root",
    "athenaeum-run.log": "under the home directory, outside the cache root",
    "registry.json": "store-side",
    "compiled-exempt.json": "store-side",
    "athenaeum-sync.lock": "store-side lease",
    "recovery-state.json": "operator-named path beside the manifest",
    "coverage-audit-worksheet.json": "operator output in the working directory",
    "score-report.json": "derived push_used_scoring report",
    "sample-for-labelling.jsonl": "derived push_used_scoring report",
    "config.json": "model directory file, not athenaeum state",
    "maya_config.json": "model directory file, not athenaeum state",
    "settings.json": "Claude Code settings read by doctor",
    "settings.local.json": "Claude Code local project settings read by doctor",
    "installed_plugins.json": "Claude Code's record of installed plugins, read by doctor",
    "settings-snippet.json": "shipped example named in a doctor fix hint; never read or written",
    # conformance-suite fixture names
    "ledger.jsonl": "conformance fixture",
    "log.jsonl": "conformance fixture",
    "ledger.log": "conformance fixture",
    "busy.log": "conformance fixture",
    "many.log": "conformance fixture",
    "raw.log": "conformance fixture",
}


def test_catalog_kinds_are_registered_with_the_right_path_private_flag_and_api():
    for name, (relpath, private, api) in CATALOG.items():
        k = local.kind(name)
        assert (k.relpath, k.private, k.apis) == (relpath, private, frozenset({api})), name
        assert k.shape == "file" and k.anchor == "cache", name


def test_catalog_paths_match_the_constants_the_writing_code_uses():
    import importlib

    for name, (module, attr) in SOURCE_CONSTANTS.items():
        value = getattr(importlib.import_module(f"athenaeum.{module}"), attr)
        assert value == CATALOG[name][0], (name, module, attr)


def test_witness_hook_errors_is_written_private(cache):
    local.ledger("witness_hook_errors", cache_dir=cache).append({"e": "prompt fragment"})
    assert mode(cache / "witness_hook_errors.jsonl") == 0o600


def test_repair_debt_counters_is_0600_after_write_overwrite_and_from_a_loose_file(cache):
    # Its pre-storage writer (atomic_write_text via mkstemp) created the file 0600;
    # routing it through local.state must not loosen that (Kromatic-Innovation/athenaeum#3579).
    name = "repair_debt_counters"
    path = cache / "repair_debt_counters.json"
    local.state(name, cache_dir=cache).put({"v": 1}, expect=None)
    assert mode(path) == 0o600
    local.state(name, cache_dir=cache).put({"v": 2}, expect=local.ANY)
    assert mode(path) == 0o600
    path.unlink()
    path.write_text("{}")
    os.chmod(path, 0o644)
    local.state(name, cache_dir=cache).put({"v": 3}, expect=local.ANY)
    assert mode(path) == 0o600


def test_push_failure_state_is_0600_after_write_overwrite_and_from_a_loose_file(cache):
    # Its pre-storage writer (push_state via atomic_write_text/mkstemp) created the file
    # 0600 (Kromatic-Innovation/athenaeum#3264).
    name = "push_failure_state"
    path = cache / "push_failure_state.json"
    local.state(name, cache_dir=cache).put({"v": 1}, expect=None)
    assert mode(path) == 0o600
    local.state(name, cache_dir=cache).put({"v": 2}, expect=local.ANY)
    assert mode(path) == 0o600
    path.unlink()
    path.write_text("{}")
    os.chmod(path, 0o644)
    local.state(name, cache_dir=cache).put({"v": 3}, expect=local.ANY)
    assert mode(path) == 0o600


def test_spend_ledger_accepts_an_override_path(cache, tmp_path, monkeypatch):
    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER", raising=False)
    target = tmp_path / "elsewhere" / "spend.jsonl"
    local.ledger("spend_ledger", cache_dir=cache, override=target).append({"n": 1})
    assert target.read_text().strip() == '{"n": 1}'
    assert not (cache / "spend.jsonl").exists()


@pytest.mark.parametrize("name", ["push_records", "push_references", "spend_ledger"])
@pytest.mark.parametrize("umask", [0o002, 0o077, 0o022])
def test_ledger_new_file_is_0644_whatever_the_umask(name, umask, cache, monkeypatch):
    # The old appenders created these 0644; create_mode pins it independent of the umask.
    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER", raising=False)
    path = local.ledger(name, cache_dir=cache)._path
    old = os.umask(umask)
    try:
        local.ledger(name, cache_dir=cache).append({"n": 1})
        assert mode(path) == 0o644
        assert local.ledger(name, cache_dir=cache).ensure_writable()
    finally:
        os.umask(old)


def test_ledger_create_mode_leaves_an_existing_file_alone(cache, monkeypatch):
    path = cache / "_push_records.jsonl"
    cache.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    os.chmod(path, 0o600)
    local.ledger("push_records", cache_dir=cache).append({"n": 1})
    assert mode(path) == 0o600


def test_ledger_ensure_writable_creates_0644_under_a_loose_umask(cache):
    old = os.umask(0o002)
    try:
        assert local.ledger("push_references", cache_dir=cache).ensure_writable()
    finally:
        os.umask(old)
    assert mode(cache / "_push_references.jsonl") == 0o644


def test_other_ledger_kinds_keep_the_default_creation_mode(cache):
    old = os.umask(0o002)
    try:
        local.ledger("batch_reservations", cache_dir=cache).append({"n": 1})
    finally:
        os.umask(old)
    assert mode(cache / "batch_reservations.jsonl") == 0o664


def test_import_memory_state_is_0600_after_write_overwrite_and_from_a_loose_file(cache):
    # Its pre-storage writer (atomic_write_text) created the file 0600 (athenaeum#3253).
    name = "import_memory_state"
    path = cache / "import_memory_state.json"
    local.state(name, cache_dir=cache).put({"v": 1}, expect=None)
    assert mode(path) == 0o600
    local.state(name, cache_dir=cache).put({"v": 2}, expect=local.ANY)
    assert mode(path) == 0o600
    path.unlink()
    path.write_text("{}")
    os.chmod(path, 0o644)
    local.state(name, cache_dir=cache).put({"v": 3}, expect=local.ANY)
    assert mode(path) == 0o600


def test_full_rebuild_marker_is_0600_after_write_overwrite_and_from_a_loose_file(cache):
    # Its pre-storage writer (atomic_write_text via mkstemp) created the file 0600
    # (Kromatic-Innovation/athenaeum#3262).
    name = "full_rebuild_marker"
    path = cache / "full-rebuild-required.json"
    local.state(name, cache_dir=cache).put({"v": 1}, expect=None)
    assert mode(path) == 0o600
    local.state(name, cache_dir=cache).put({"v": 2}, expect=local.ANY)
    assert mode(path) == 0o600
    path.unlink()
    path.write_text("{}")
    os.chmod(path, 0o644)
    local.state(name, cache_dir=cache).put({"v": 3}, expect=local.ANY)
    assert mode(path) == 0o600


def test_non_private_catalog_kinds_are_not_narrowed_by_their_writing_code():
    # search.py also writes the private vector lock, so its manifests are pinned above instead.
    for name, (module, _attr) in SOURCE_CONSTANTS.items():
        if local.kind(name).private or module == "search":
            continue
        source = (SRC / f"{module}.py").read_text(encoding="utf-8")
        assert "0o600" not in source, f"{module} now narrows {name}; register it private"


def test_catalog_kinds_resolve_under_the_cache_root_and_write_with_their_mode(cache, monkeypatch):
    monkeypatch.delenv("ATHENAEUM_SPEND_LEDGER", raising=False)
    for name, (relpath, private, api) in CATALOG.items():
        if api == "ledger":
            local.ledger(name, cache_dir=cache).append({"k": name})
        else:
            local.state(name, cache_dir=cache).put({"k": name}, expect=ANY)
        path = cache / relpath
        assert path.exists(), name
        if private:
            assert mode(path) == 0o600, name


def _cache_side_filename_literals() -> dict[str, set[str]]:
    """String literals in the source that name a machine-local-looking file.

    Underscore-prefixed names are the store's own ledgers by convention, and
    ``storage/local.py`` is the catalog itself, so both are left out.
    """
    suffixes = (".json", ".jsonl", ".log", ".sock", ".lock", ".db", ".sqlite")
    found: dict[str, set[str]] = {}
    for path in SRC.rglob("*.py"):
        if path == SRC / "storage" / "local.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.endswith(suffixes)
                and "/" not in node.value
                and not node.value.startswith(("_", "."))
                and " " not in node.value
                and not any(ch in node.value for ch in "*{}")
            ):
                found.setdefault(node.value, set()).add(path.name)
    return found


def test_every_cache_side_filename_in_the_source_is_a_kind_or_listed_out_of_scope():
    registered = {Path(k.relpath).name for k in local.kinds().values() if k.anchor == "cache"}
    unaccounted = {
        name: sorted(files)
        for name, files in _cache_side_filename_literals().items()
        if name not in registered and name not in OUT_OF_SCOPE
    }
    assert not unaccounted, (
        "a machine-local file has no storage.local kind: register one, or add it to "
        f"OUT_OF_SCOPE with the reason: {unaccounted}"
    )


def test_out_of_scope_entries_are_not_also_kinds_and_still_exist_in_the_source():
    registered = {Path(k.relpath).name for k in local.kinds().values() if k.anchor == "cache"}
    literals = _cache_side_filename_literals()
    for name in OUT_OF_SCOPE:
        assert name not in registered, name
        assert name in literals, f"{name} is no longer in the source; drop it from OUT_OF_SCOPE"


def test_socket_is_exempt_not_a_kind():
    assert "socket" not in local.APIS
    assert "bridge.sock" in OUT_OF_SCOPE


# ---------------------------------------------------------------------------
# system lookups (athenaeum#3467): system_file_target, which, probe
# ---------------------------------------------------------------------------


def test_system_file_target_resolves_the_registered_localtime():
    assert local.system_file_target("localtime") == os.path.realpath("/etc/localtime")


def test_system_file_target_refuses_an_unregistered_name():
    with pytest.raises(local.UnknownKindError):
        local.system_file_target("passwd")


def test_system_file_target_follows_the_registered_path(monkeypatch, tmp_path):
    real = tmp_path / "zoneinfo" / "Europe" / "Paris"
    real.parent.mkdir(parents=True)
    real.write_text("x")
    link = tmp_path / "localtime"
    link.symlink_to(real)
    monkeypatch.setattr(local, "_SYSTEM_FILES", {"localtime": str(link)})
    assert local.system_file_target("localtime") == str(real.resolve())


def test_which_finds_a_bare_name_on_path(monkeypatch, tmp_path):
    exe = tmp_path / "mytool"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert local.which("mytool") == str(exe)
    assert local.which("no-such-tool") is None


def test_which_accepts_an_explicit_path_that_exists_even_if_not_executable(tmp_path):
    plain = tmp_path / "claude-wrapper"
    plain.write_text("not executable")
    assert local.which(str(plain)) == str(plain)
    assert local.which(str(tmp_path / "missing")) is None


def test_probe_reports_a_directory_inside_a_store_location(tmp_path):
    store = tmp_path / "kb"
    (store / "raw" / "auto-memory").mkdir(parents=True)
    local.register_store_location(store)
    found = local.probe(store / "raw" / "auto-memory")
    assert (found.exists, found.is_dir, found.is_symlink, found.resolved) == (
        True,
        True,
        False,
        (store / "raw" / "auto-memory").resolve(),
    )


def test_probe_follows_symlinks_for_exists_and_is_dir_but_reports_the_link(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    found = local.probe(link)
    assert (found.exists, found.is_dir, found.is_symlink) == (True, True, True)
    assert found.resolved == target.resolve()


def test_probe_of_a_missing_path_and_a_dangling_link(tmp_path):
    missing = local.probe(tmp_path / "nope")
    assert (missing.exists, missing.is_dir, missing.is_symlink) == (False, False, False)
    assert missing.resolved == (tmp_path / "nope").resolve()
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "nope")
    found = local.probe(dangling)
    assert (found.exists, found.is_dir, found.is_symlink) == (False, False, True)


def test_probe_of_a_file_is_not_a_dir_and_never_reads_it(tmp_path):
    f = tmp_path / "f"
    f.write_text("secret")
    found = local.probe(str(f))
    assert (found.exists, found.is_dir) == (True, False)


# =============================================================================
# athenaeum#3518: local face additions (processes, probes, scratch, host files,
# kinds, ledgers, text, sqlite, directory kinds)
# =============================================================================

# --- processes ----------------------------------------------------------------


def test_subprocess_error_names_are_reexported():
    assert local.TimeoutExpired is subprocess.TimeoutExpired
    assert local.SubprocessError is subprocess.SubprocessError
    assert local.CalledProcessError is subprocess.CalledProcessError
    with pytest.raises(local.TimeoutExpired):
        local.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)


def test_spawn_does_not_wait_and_detaches(tmp_path):
    out = tmp_path / "child.json"
    code = (
        "import os, sys, time, json; time.sleep(1.0);"
        f"open({str(out)!r}, 'w').write(json.dumps("
        "{'sid': os.getsid(0), 'pid': os.getpid(), 'stdin': os.isatty(0)}))"
    )
    started = time.monotonic()
    result = local.spawn([sys.executable, "-c", code])
    assert result is None
    assert time.monotonic() - started < 0.9  # did not wait for the child
    deadline = time.monotonic() + 15
    while not out.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    info = json.loads(out.read_text())
    assert info["sid"] == info["pid"]  # its own session: start_new_session=True
    assert info["sid"] != os.getsid(0)
    assert info["stdin"] is False


def test_spawn_can_stay_in_the_callers_session(tmp_path):
    out = tmp_path / "sid.txt"
    code = f"import os; open({str(out)!r}, 'w').write(str(os.getsid(0)))"
    local.spawn([sys.executable, "-c", code], detach=False, cwd=tmp_path)
    deadline = time.monotonic() + 15
    while not out.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    assert out.read_text() == str(os.getsid(0))


@pytest.mark.parametrize("tool", ["git", "cp", "mv", "rm", "tar", "sh", "bash", "zsh", "env"])
def test_spawn_refuses_file_tools_and_launchers(tool, tmp_path):
    with pytest.raises(local.LocalRefusal, match=tool):
        local.spawn([tool, "x"])
    with pytest.raises(local.LocalRefusal, match=tool):
        local.spawn([f"/usr/bin/{tool}", str(tmp_path)])
    with pytest.raises(local.LocalRefusal):
        local.spawn("echo hi")  # type: ignore[arg-type]
    with pytest.raises(local.LocalRefusal):
        local.spawn([])
    with pytest.raises(TypeError):
        local.spawn([sys.executable, "-c", "pass"], operator_command=True)  # type: ignore[call-arg]


def test_spawn_raises_oserror_as_popen_does(tmp_path):
    with pytest.raises(OSError):
        local.spawn([str(tmp_path / "no-such-binary")])


def test_run_operator_command_allows_a_shell_but_not_file_tools(tmp_path):
    with pytest.raises(local.LocalRefusal, match="sh"):
        local.run(["sh", "-c", "echo hi"], capture_output=True)
    done = local.run(["sh", "-c", "echo hi"], operator_command=True, capture_output=True, text=True)
    assert done.stdout.strip() == "hi"
    done = local.run(["env", "echo", "x"], operator_command=True, capture_output=True, text=True)
    assert done.stdout.strip() == "x"
    for tool in ("git", "cp", "mv", "rm", "tar"):
        with pytest.raises(local.LocalRefusal, match=tool):
            local.run([tool, "--version"], operator_command=True)
    with pytest.raises(local.LocalRefusal, match="rm"):
        local.run([sys.executable, "-c", "pass"], operator_command=True, executable="rm")
    with pytest.raises(local.LocalRefusal, match="shell"):
        local.run(["echo", "x"], operator_command=True, shell=True)
    with pytest.raises(local.LocalRefusal):
        local.run("echo hi", operator_command=True)  # type: ignore[arg-type]


def test_run_accepts_a_temp_area_as_cwd():
    with local.temp() as area:
        done = local.run(
            [sys.executable, "-c", "import os; print(os.getcwd())"],
            cwd=area,
            capture_output=True,
            text=True,
        )
        assert os.path.realpath(done.stdout.strip()) == os.path.realpath(area.path)


def _operator_command_sites(root: Path) -> set[str]:
    """Files under *root* (as paths relative to it, other than ``storage/local.py``) that pass
    ``operator_command`` as anything but a literal ``False``: ``True``, ``1``, a variable, or a
    ``**{...}`` that names it."""
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        if relative == "storage/local.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                literal_false = isinstance(kw.value, ast.Constant) and kw.value.value is False
                if kw.arg == "operator_command" and not literal_false:
                    found.add(relative)
                elif kw.arg is None and isinstance(kw.value, ast.Dict):
                    keys = {k.value for k in kw.value.keys if isinstance(k, ast.Constant)}
                    if "operator_command" in keys:
                        found.add(relative)
    return found


def test_operator_command_call_sites_are_pinned(tmp_path):
    # Only decision_notify may pass it (it runs an argv the operator configured). It does
    # not pass it yet (its lane adds the call), so the set is a subset of the allowance.
    assert _operator_command_sites(SRC) <= {"decision_notify.py"}
    # The scan finds a stray caller in every shape, and ignores a docstring and a literal False.
    (tmp_path / "storage").mkdir()
    (tmp_path / "sub").mkdir()
    (tmp_path / "good.py").write_text(
        '"""run(x, operator_command=True)"""\nrun(x, operator_command=False)\n'
    )
    assert _operator_command_sites(tmp_path) == set()
    shapes = {
        "true.py": "run(argv, operator_command=True)\n",
        "one.py": "run(argv, operator_command=1)\n",
        "var.py": "flag = f()\nrun(argv, operator_command=flag)\n",
        "star.py": 'run(argv, **{"operator_command": True})\n',
        "sub/decision_notify.py": "run(argv, operator_command=True)\n",  # same stem, other path
    }
    for name, source in shapes.items():
        (tmp_path / name).write_text(source)
    (tmp_path / "decision_notify.py").write_text("run(argv, operator_command=True)\n")
    assert _operator_command_sites(tmp_path) == {*shapes, "decision_notify.py"}


def test_which_executable_ignores_a_non_executable_path_in_cwd(tmp_path, monkeypatch):
    plain = tmp_path / "tool"
    plain.write_text("x")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "")
    assert local.which("./tool") == "./tool"  # the legacy lookup still accepts it
    assert local.which("./tool", executable=True) is None
    assert local.which("tool", executable=True) is None
    plain.chmod(0o755)
    assert local.which("./tool", executable=True) == "./tool"
    directory = tmp_path / "adir"
    directory.mkdir()
    assert local.which("./adir", executable=True) is None


def test_which_honours_path_argument(tmp_path, monkeypatch):
    exe = tmp_path / "sealer"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", "")
    assert local.which("sealer") is None
    assert local.which("sealer", path=str(tmp_path)) == str(exe)
    assert local.which("sealer", path=str(tmp_path), executable=True) == str(exe)
    assert local.which("nothing", path=str(tmp_path), executable=True) is None


def test_package_mtime_reports_an_installed_distribution_or_none():
    assert local.package_mtime("pytest") is None or isinstance(local.package_mtime("pytest"), float)
    assert local.package_mtime("athenaeum-no-such-distribution") is None


# --- probes -------------------------------------------------------------------


def test_probe_reports_is_file_size_and_times(tmp_path):
    f = tmp_path / "f.txt"
    f.write_bytes(b"12345")
    found = local.probe(f)
    st = f.stat()
    assert (found.exists, found.is_file, found.is_dir) == (True, True, False)
    assert found.size == 5
    assert found.mtime_ns == st.st_mtime_ns and found.ctime_ns == st.st_ctime_ns
    assert found.ino == st.st_ino
    assert found.mtime == pytest.approx(st.st_mtime)
    assert found.listable is None
    d = local.probe(tmp_path)
    assert (d.is_dir, d.is_file) == (True, False)
    missing = local.probe(tmp_path / "nope")
    assert (missing.size, missing.mtime_ns, missing.ctime_ns, missing.ino, missing.mtime) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert missing.is_file is False


def test_probe_reports_a_fifo_as_existing_but_not_a_file(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    found = local.probe(fifo)
    assert found.exists is True
    assert found.is_file is False
    assert found.is_dir is False


def test_probe_listable_is_false_for_an_unreadable_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can list any directory")
    locked = tmp_path / "locked"
    locked.mkdir()
    (tmp_path / "open").mkdir()
    locked.chmod(0)
    try:
        assert local.probe(locked, listable=True).listable is False
        assert local.probe(tmp_path / "open", listable=True).listable is True
        assert local.probe(tmp_path / "missing", listable=True).listable is False
        assert local.probe(locked).listable is None
    finally:
        locked.chmod(0o700)


# --- export -------------------------------------------------------------------


def test_export_read_tail_reports_mid_file_start(tmp_path):
    ex = local.export(tmp_path / "log.txt")
    ex.write(b"0123456789")
    assert ex.read_tail(4) == (b"6789", True)
    assert ex.read_tail(10) == (b"0123456789", False)
    assert ex.read_tail(99) == (b"0123456789", False)
    with pytest.raises(FileNotFoundError):
        local.export(tmp_path / "missing").read_tail(4)


def test_export_append_is_durable_and_refused_in_a_store(tmp_path):
    ex = local.export(tmp_path / "deep" / "er" / "out.log")
    ex.append("a\n")
    ex.append(b"b\n")
    assert (tmp_path / "deep" / "er" / "out.log").read_bytes() == b"a\nb\n"
    store = tmp_path / "kb"
    store.mkdir()
    local.register_store_location(store)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.export(store / "x.log").append("x")
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.export(store / "x.log").write("x")
    assert not (store / "x.log").exists()


def test_export_write_private_creates_0600(tmp_path):
    target = tmp_path / "secret.txt"
    local.export(target).write("s", private=True)
    assert mode(target) == 0o600
    other = tmp_path / "plain.txt"
    local.export(other).write("s")
    assert mode(other) == 0o644
    os.chmod(other, 0o664)
    local.export(other).write("t", private=True)  # an existing file keeps its mode
    assert mode(other) == 0o664


def test_export_iter_lines_streams_and_replaces_bad_bytes(tmp_path):
    p = tmp_path / "lines.txt"
    p.write_bytes(b"one\ntwo\xff\r\nthree")
    ex = local.export(p)
    assert list(ex.iter_lines()) == ["one", "two�", "three"]
    with pytest.raises(UnicodeDecodeError):
        list(ex.iter_lines(errors="strict"))


# --- scratch directory --------------------------------------------------------


def test_temp_path_is_0700_outside_stores_and_removed(tmp_path):
    with local.temp() as area:
        path = area.path
        assert isinstance(path, Path) and path.is_dir()
        assert mode(path) == 0o700
        assert path.name.startswith("athenaeum-")
        area.put("a.txt", b"1")
        assert area.list() == ["a.txt"]
        written = area.put_json("tools.json", {"b": 1, "a": [1, 2]})
        assert written == path / "tools.json"
        assert json.loads(written.read_text()) == {"a": [1, 2], "b": 1}
        assert mode(written) == 0o600
    assert not path.exists()
    kept = local.temp(keep=True)
    try:
        kept.close()
        assert kept.path.is_dir()
    finally:
        import shutil as _sh

        _sh.rmtree(kept.path)
    with local.temp(prefix="zz-") as named:
        assert named.path.name.startswith("zz-")


def test_temp_refuses_a_directory_inside_a_store_location(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", None)  # gettempdir() caches its answer
    local.register_store_location(tmp_path)
    before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.temp()
    assert sorted(p.name for p in tmp_path.iterdir()) == before  # nothing left behind


def test_temp_falls_back_to_tmp_when_path_is_too_long(tmp_path, monkeypatch):
    long_base = tmp_path / ("d" * 90)
    long_base.mkdir()
    monkeypatch.setenv("TMPDIR", str(long_base))
    monkeypatch.setattr(tempfile, "tempdir", None)  # gettempdir() caches its answer
    with local.temp() as roomy:
        assert str(roomy.path).startswith(str(long_base))
    with local.temp(max_path_bytes=100) as area:
        assert not str(area.path).startswith(str(long_base))
        assert len(os.fsencode(area.path)) + 16 <= 100
        assert os.path.realpath(area.path).startswith(os.path.realpath("/tmp"))
        assert mode(area.path) == 0o700


def test_listen_unix_is_0600_and_connectable():
    with local.temp(max_path_bytes=100) as area:
        server = area.listen_unix("s.sock")
        try:
            assert mode(area.path / "s.sock") == 0o600
            assert stat.S_ISSOCK((area.path / "s.sock").stat().st_mode)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect(str(area.path / "s.sock"))
                conn, _ = server.accept()
                conn.close()
            finally:
                client.close()
        finally:
            server.close()
        # a stale socket at the name is replaced
        again = area.listen_unix("s.sock", mode=0o660)
        try:
            assert mode(area.path / "s.sock") == 0o660
        finally:
            again.close()


def test_listen_unix_refuses_an_overlong_or_nested_name():
    with local.temp(max_path_bytes=100) as area:
        for bad in ("a/b.sock", "../x", ".hidden", "", "a\\b"):
            with pytest.raises(local.LocalRefusal):
                area.listen_unix(bad)
        too_long = "s" * (104 - len(os.fsencode(area.path)))  # path + "/" + name >= 104
        with pytest.raises(local.LocalRefusal, match="104"):
            area.listen_unix(too_long)
        assert area.list() == []  # nothing was created


def test_listen_unix_does_not_replace_a_regular_file():
    with local.temp(max_path_bytes=100) as area:
        area.put("s.sock", b"precious")
        with pytest.raises(local.LocalRefusal, match="not a socket"):
            area.listen_unix("s.sock")
        assert area.read("s.sock") == b"precious"
        os.symlink(str(area.path / "elsewhere"), area.path / "link.sock")
        with pytest.raises(local.LocalRefusal, match="not a socket"):
            area.listen_unix("link.sock")


# --- host files ---------------------------------------------------------------


def test_host_file_write_is_private_and_atomic(tmp_path):
    home = tmp_path / "home"
    hf = local.host_file("schedule_launchd_plist", home=home)
    assert hf.read() is None
    assert hf.probe().exists is False
    hf.write("<plist/>")
    target = home / "Library" / "LaunchAgents" / "com.athenaeum.run.plist"
    assert target.read_text() == "<plist/>"
    assert mode(target) == 0o600
    assert mode(home / "Library") == 0o755  # intermediate directories are not tightened
    hf.write(b"v2")
    assert hf.read() == b"v2" and hf.read(1) == b"v"
    assert hf.probe().is_file is True
    assert sorted(p.name for p in target.parent.iterdir()) == [target.name]  # no temp left
    plain = local.host_file("schedule_launchd_log", home=home)
    plain.write("log")
    assert mode(home / "Library" / "Logs" / "athenaeum-run.log") == 0o644


def test_host_file_remove_never_follows_a_symlink(tmp_path):
    home = tmp_path / "home"
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    target = home / "Library" / "LaunchAgents" / "com.athenaeum.run.plist"
    target.parent.mkdir(parents=True)
    target.symlink_to(victim)
    hf = local.host_file("schedule_launchd_plist", home=home)
    assert hf.remove() is True
    assert not target.is_symlink() and not target.exists()
    assert victim.read_text() == "keep me"
    assert hf.remove() is False  # already gone


def test_host_file_remove_refuses_a_directory(tmp_path):
    home = tmp_path / "home"
    target = home / "Library" / "LaunchAgents" / "com.athenaeum.run.plist"
    (target / "inner").mkdir(parents=True)
    with pytest.raises(local.LocalRefusal, match="directory"):
        local.host_file("schedule_launchd_plist", home=home).remove()
    assert (target / "inner").is_dir()


def test_host_file_write_refused_in_a_store_location_and_for_read_only_kinds(tmp_path):
    home = tmp_path / "home"
    local.register_store_location(home / "Library")
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.host_file("schedule_launchd_plist", home=home)
    local._reset_store_locations()
    with pytest.raises(local.KindError):
        local.host_file("notify_config", home=home).write("x")
    with pytest.raises(local.KindError):
        local.host_file("notify_config", home=home).remove()
    assert local.host_file("notify_config", home=home).read() is None


def test_host_file_through_a_symlinked_config_directory(tmp_path):
    """A dotfile manager links ``~/.config`` elsewhere; that must keep working."""
    home = tmp_path / "home"
    real = tmp_path / "dotfiles" / "config"
    real.mkdir(parents=True)
    home.mkdir()
    (home / ".config").symlink_to(real)
    hf = local.host_file("schedule_systemd_service", home=home)
    hf.write("[Service]\n")
    assert (real / "systemd" / "user" / "athenaeum-run.service").read_text() == "[Service]\n"
    assert hf.remove() is True
    # ...but a link into a store is still a store location
    store = tmp_path / "kb"
    store.mkdir()
    local.register_store_location(store)
    (home / ".local").symlink_to(store)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.host_file("schedule_run_log", home=home).write("x")
    assert list(store.iterdir()) == []


def test_host_dir_remove_if_empty_keeps_a_non_empty_directory(tmp_path):
    home = tmp_path / "home"
    hd = local.host_dir("schedule_state_dir", home=home)
    assert hd.probe().exists is False
    assert hd.remove_if_empty() is False  # absent
    assert hd.ensure() is True
    assert hd.ensure() is False  # already there
    state = home / ".local" / "state" / "athenaeum"
    assert state.is_dir()
    local.host_file("schedule_run_log", home=home).write("x")
    assert hd.remove_if_empty() is False
    assert state.is_dir()
    assert local.host_file("schedule_run_log", home=home).remove() is True
    assert hd.remove_if_empty() is True
    assert not state.exists()
    assert (home / ".local" / "state").is_dir()  # only the kind's own directory goes


def test_host_dir_remove_if_empty_refuses_a_symlink(tmp_path):
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    state = home / ".local" / "state" / "athenaeum"
    state.parent.mkdir(parents=True)
    state.symlink_to(elsewhere)
    with pytest.raises(local.LocalRefusal, match="symlink"):
        local.host_dir("schedule_state_dir", home=home).remove_if_empty()
    assert elsewhere.is_dir()


def test_host_dir_lists_one_level_and_finds_two(tmp_path):
    root = tmp_path / "projects"
    (root / "scope-a").mkdir(parents=True)
    (root / "scope-b").mkdir()
    (root / "scope-a" / "s1.jsonl").write_text("{}\n")
    (root / "scope-b" / "s2.jsonl").write_text("{}\n")
    (root / "scope-b" / "other.txt").write_text("x")
    (root / "top.jsonl").write_text("{}\n")
    (root / "scope-a" / "deep").mkdir()
    (root / "scope-a" / "deep" / "s3.jsonl").write_text("{}\n")
    hd = local.host_dir("claude_projects", root=root)
    assert hd.list() == ["top.jsonl"]
    assert hd.list(dirs=True) == ["scope-a", "scope-b"]
    assert hd.list("*.jsonl") == ["top.jsonl"]
    assert hd.find("*/*.jsonl") == ["scope-a/s1.jsonl", "scope-b/s2.jsonl"]
    assert hd.find("*.jsonl") == ["top.jsonl"]
    for bad in ("*/*/*.jsonl", "../*", "/etc/*", ""):
        with pytest.raises(local.KindError):
            hd.find(bad)
    ex = hd.file("scope-a/s1.jsonl")
    assert ex.read() == b"{}\n"
    with pytest.raises(local.KindError):
        ex.write("x")
    with pytest.raises(local.KindError):
        ex.append("x")
    for bad in ("../x", "/etc/passwd", "a/b/c"):
        with pytest.raises(local.KindError):
            hd.file(bad)
    assert local.host_dir("claude_projects", root=tmp_path / "missing").list() == []
    assert local.host_dir("claude_projects", root=tmp_path / "missing").find("*/*") == []


def test_home_override_ignores_xdg_and_claude_environment(tmp_path, monkeypatch):
    real = tmp_path / "real"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(real / "xc"))
    monkeypatch.setenv("XDG_DATA_HOME", str(real / "xd"))
    monkeypatch.setenv("XDG_STATE_HOME", str(real / "xs"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(real / "claude"))
    home = tmp_path / "fake-home"
    assert local._host_location(local.kind("notify_config"), home=home) == (
        home / ".config" / "athenaeum" / "notify.yaml"
    )
    assert local._host_location(local.kind("schedule_systemd_stamp"), home=home) == (
        home / ".local" / "share" / "systemd" / "timers" / "stamp-athenaeum-run.timer"
    )
    assert local._host_location(local.kind("claude_projects"), home=home) == (
        home / ".claude" / "projects"
    )
    local.host_file("schedule_systemd_stamp", home=home).write("t")
    assert not real.exists()
    # ...without home= they are honoured when absolute, ignored when relative or empty
    assert (
        local._host_location(local.kind("notify_config"))
        == real / "xc" / "athenaeum" / "notify.yaml"
    )
    assert local._host_location(local.kind("claude_projects")) == real / "claude" / "projects"
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    assert local._host_location(local.kind("notify_config")) == (
        tmp_path / "h" / ".config" / "athenaeum" / "notify.yaml"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert local._host_location(local.kind("claude_settings")) == tmp_path / "h" / ".claude"


def test_root_override_is_refused_for_a_writable_kind(tmp_path):
    with pytest.raises(local.KindError, match="root"):
        local.host_dir("schedule_state_dir", home=tmp_path, root=tmp_path / "x")
    assert local.host_dir("claude_projects", root=tmp_path / "x").probe().exists is False
    with pytest.raises(local.KindError):
        local.host_dir("claude_projects").remove_if_empty()
    with pytest.raises(local.KindError):
        local.host_dir("claude_projects").ensure()


def test_host_accessors_refuse_the_wrong_kind(tmp_path):
    with pytest.raises(local.KindError, match="not registered for"):
        local.host_file("audit_log", home=tmp_path)
    with pytest.raises(local.KindError):
        local.host_file("schedule_state_dir", home=tmp_path)
    with pytest.raises(local.KindError):
        local.host_dir("schedule_run_log", home=tmp_path)
    with pytest.raises(local.KindError, match="not a cache kind|host"):
        local.ledger("schedule_run_log", cache_dir=tmp_path)


# --- keyed kinds --------------------------------------------------------------


def test_keyed_kind_rejects_an_unsafe_key(cache):
    for bad in ("../x", ".hidden", "", "a/b", "x" * 129, "a b", "café"):
        with pytest.raises(local.KindError, match="key"):
            local.text("context_seen", cache_dir=cache, key=bad)
        with pytest.raises(local.KindError, match="key"):
            local.ledger("pii_hazard_shadow", cache_dir=cache, key=bad)
    with pytest.raises(local.KindError, match="key"):
        local.text("context_seen", cache_dir=cache)  # a keyed kind needs its key
    with pytest.raises(local.KindError, match="key"):
        local.text("kill_switch", cache_dir=cache, key="x")  # an unkeyed kind refuses one
    local.text("context_seen", cache_dir=cache, key="sess-1.A_b").write("x\n")
    assert (cache / "context-seen-sess-1.A_b.txt").read_text() == "x\n"
    local.ledger("pii_hazard_shadow", cache_dir=cache, key="2026-11").append({"a": 1})
    assert (cache / "pii_hazard_shadow" / "2026-11.jsonl").read_text() == '{"a": 1}\n'
    local.ledger("subject_population_reports", cache_dir=cache, key="20260101T000000Z").append({})
    assert (cache / "1944" / "subject-population-20260101T000000Z.jsonl").exists()
    local.text("context_seen", cache_dir=cache, key="x" * 128)  # the longest allowed key


# --- text ---------------------------------------------------------------------


def test_text_kind_distinguishes_empty_from_missing_and_leaves_no_sidecar(cache):
    t = local.text("kill_switch", cache_dir=cache)
    assert t.read() is None
    t.write("")
    assert t.read() == ""
    assert sorted(p.name for p in cache.iterdir()) == ["disabled"]  # no sidecar, no temp
    t.write("héllo\r\n")
    assert (cache / "disabled").read_bytes() == "héllo\r\n".encode()
    assert t.read() == "héllo\r\n"
    t.append_line("more")
    assert t.read() == "héllo\r\nmore\n"
    t.append_line("done\n")
    assert t.read().endswith("more\ndone\n")
    assert t.delete() is True
    assert t.delete() is False
    assert t.read() is None
    assert sorted(p.name for p in cache.iterdir()) == []


def test_text_kind_modes_and_store_guard(cache, tmp_path):
    local.text("kill_switch", cache_dir=cache).write("x")
    assert mode(cache / "disabled") == 0o644
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.text("kill_switch", cache_dir=cache)


def test_text_kind_at_the_store_root_is_the_quiesce_marker_only(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    local.register_store_location(root)
    t = local.text("quiesce_marker", root=root)
    t.write("until: later\n")
    assert (root / ".athenaeum-quiesce").read_text() == "until: later\n"
    assert t.read() == "until: later\n"
    assert t.delete() is True
    with pytest.raises(local.KindError, match="root"):
        local.text("quiesce_marker")  # addressed through its store root
    # no other kind may live in a store: the resident set is pinned
    assert {k.name for k in local.kinds().values() if k.anchor == "root"} == {
        "config",
        "quiesce_marker",
        "authority_manifest",
    }
    assert local._STORE_RESIDENT == frozenset({"config", "quiesce_marker", "authority_manifest"})


# --- ledgers ------------------------------------------------------------------


def test_ledger_append_line_writes_exact_bytes(cache):
    led = local.ledger("push_records", cache_dir=cache)
    led.append_line('{"b": 1,   "a": 2}\n')
    led.append_line(b'{"z":1}\n{"y":2}\n')
    path = cache / "_push_records.jsonl"
    assert path.read_bytes() == b'{"b": 1,   "a": 2}\n{"z":1}\n{"y":2}\n'
    assert led.read_all() == path.read_text()
    for bad in ("", b"", "no newline", b"no newline"):
        with pytest.raises(local.LocalRefusal, match="newline|empty"):
            led.append_line(bad)
    assert path.read_bytes().endswith(b'{"y":2}\n')
    priv = local.ledger("access_audit", cache_dir=cache)
    priv.append_line("x\n")
    assert mode(cache / "access-audit.jsonl") == 0o600
    assert local.ledger("push_references", cache_dir=cache).read_all() == ""


def test_ledger_read_tolerant_skips_torn_and_non_object_lines(cache):
    path = cache / "_push_records.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"a": 1}\n\n[1, 2]\n"s"\n{"b": 2\n{"c": 3}\n\xff\xfe\n{"d": 4}')
    led = local.ledger("push_records", cache_dir=cache)
    assert led.read(tolerant=True) == [{"a": 1}, {"c": 3}, {"d": 4}]
    with pytest.raises(ValueError):
        led.read()
    assert local.ledger("push_references", cache_dir=cache).read(tolerant=True) == []


def test_ledger_ensure_writable_creates_and_reports_failure(cache, tmp_path):
    led = local.ledger("access_audit", cache_dir=cache)
    assert led.ensure_writable() is True
    assert mode(cache / "access-audit.jsonl") == 0o600
    assert (cache / "access-audit.jsonl").read_bytes() == b""
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the cache directory should be")
    assert local.ledger("push_records", cache_dir=blocked).ensure_writable() is False


def test_ledger_override_works_for_audit_spend_and_run_summary(cache, tmp_path):
    for name in ("audit_log", "spend_ledger", "run_summary"):
        assert local.kind(name).overridable is True, name
        target = tmp_path / f"{name}-override" / "x.jsonl"
        local.ledger(name, cache_dir=cache, override=target).append({"k": name})
        assert json.loads(target.read_text()) == {"k": name}
    assert mode(tmp_path / "audit_log-override" / "x.jsonl") == 0o600
    assert not cache.exists()


def test_hook_degradation_is_private_like_its_writer():
    assert local.kind("hook_degradation").private is True


# --- state --------------------------------------------------------------------


def test_state_put_indent_matches_json_dumps_indent_2_plus_newline(cache):
    value = {"b": [1, 2], "a": {"y": "é", "x": None}}
    st = local.state("pending_batches", cache_dir=cache)
    st.put(value, expect=None, indent=2, trailing_newline=True)
    assert (cache / "pending_batches.json").read_text() == (
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    st.put(value, expect=local.ANY, indent=2, sort_keys=False, trailing_newline=True)
    assert (cache / "pending_batches.json").read_text() == json.dumps(
        value, indent=2, ensure_ascii=False
    ) + "\n"
    st.put(value, expect=local.ANY)  # the default bytes are unchanged
    assert (cache / "pending_batches.json").read_text() == json.dumps(
        value, sort_keys=True, ensure_ascii=False
    )


def test_state_delete_removes_the_lock_sidecar(cache):
    st = local.state("pending_batches", cache_dir=cache)
    st.put({"a": 1}, expect=None)
    assert (cache / "pending_batches.json.lock").exists()
    st.delete()
    assert sorted(p.name for p in cache.iterdir()) == []
    st.delete()  # idempotent
    st.put({"a": 1}, expect=None)  # still usable afterwards


# --- sqlite -------------------------------------------------------------------


def test_sqlite_read_only_never_creates(cache):
    with pytest.raises(FileNotFoundError):
        local.sqlite("wiki_index", cache_dir=cache, read_only=True)
    assert not cache.exists()  # neither the file nor its directory
    con = local.sqlite("wiki_index", cache_dir=cache)
    con.execute("create table t(x)")
    con.execute("insert into t values (1)")
    con.commit()
    con.close()
    ro = local.sqlite("wiki_index", cache_dir=cache, read_only=True, busy_timeout_ms=250)
    try:
        assert ro.execute("select x from t").fetchall() == [(1,)]
        assert ro.execute("pragma busy_timeout").fetchone() == (250,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro.execute("insert into t values (2)")
    finally:
        ro.close()
    with pytest.raises(local.KindError):
        local.sqlite("wiki_index", cache_dir=cache, read_only=True, fresh=True)


def test_sqlite_read_only_handles_a_path_that_needs_quoting(tmp_path):
    odd = tmp_path / "we ird#dir?x" / "c"
    con = local.sqlite("wiki_index", cache_dir=odd)
    con.execute("create table t(x)")
    con.commit()
    con.close()
    ro = local.sqlite("wiki_index", cache_dir=odd, read_only=True)
    assert ro.execute("select count(*) from t").fetchone() == (0,)
    ro.close()


def test_sqlite_read_only_refused_in_a_store_location(cache):
    local.sqlite("wiki_index", cache_dir=cache).close()
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.sqlite("wiki_index", cache_dir=cache, read_only=True)


def test_sqlite_fresh_removes_the_old_database(cache):
    con = local.sqlite("wiki_index", cache_dir=cache)
    con.execute("create table t(x)")
    con.commit()
    con.close()
    (cache / "wiki-index.db-wal").write_bytes(b"stale")
    (cache / "wiki-index.db-shm").write_bytes(b"stale")
    fresh = local.sqlite("wiki_index", cache_dir=cache, fresh=True)
    try:
        assert fresh.execute("select count(*) from sqlite_master").fetchone() == (0,)
    finally:
        fresh.close()
    assert not (cache / "wiki-index.db-wal").exists()
    other = local.sqlite("wiki_index", cache_dir=cache.parent / "other-cache", fresh=True)
    other.close()  # fresh on a database that does not exist is fine


def test_sqlite_set_aside_renames_then_removes(cache):
    assert local.sqlite_set_aside("wiki_index", cache_dir=cache) == "absent"
    local.sqlite("wiki_index", cache_dir=cache).close()
    (cache / "wiki-index.db-wal").write_bytes(b"w")
    assert local.sqlite_set_aside("wiki_index", cache_dir=cache) == "renamed"
    assert (cache / "wiki-index.db.corrupt").exists()
    assert not (cache / "wiki-index.db").exists()
    assert not (cache / "wiki-index.db-wal").exists()
    # a rename that cannot happen (a non-empty directory sits at the aside name) falls back
    local.sqlite("wiki_index", cache_dir=cache).close()
    (cache / "wiki-index.db.corrupt").unlink()
    (cache / "wiki-index.db.corrupt").mkdir()
    (cache / "wiki-index.db.corrupt" / "keep").write_text("x")
    assert local.sqlite_set_aside("wiki_index", cache_dir=cache) == "removed"
    assert not (cache / "wiki-index.db").exists()
    assert (cache / "wiki-index.db.corrupt" / "keep").exists()
    assert local.sqlite_set_aside("wiki_index", cache_dir=cache, suffix=".bad") == "absent"
    for bad in ("", "/x", "../x", ".a/b"):
        with pytest.raises(local.KindError):
            local.sqlite_set_aside("wiki_index", cache_dir=cache, suffix=bad)


# --- directory kinds ----------------------------------------------------------


def test_area_accepts_a_non_private_directory_and_flips_the_old_private_requirement(cache):
    local.register_kind("t_pub_area", private=False, relpath="pubarea", shape="dir", apis=("area",))
    try:
        a = local.area("t_pub_area", cache_dir=cache)
        a.put("one", b"1")
        assert mode(cache / "pubarea") == 0o755 and mode(cache / "pubarea" / "one") == 0o644
    finally:
        local._unregister_kind("t_pub_area")


def test_area_create_only_present_append_nested_names_and_locate(cache):
    a = local.area("live_session_markers", cache_dir=cache)
    assert a.present("m.json") is False
    a.put("m.json", b"1", create_only=True)
    assert a.present("m.json") is True
    with pytest.raises(local.VersionConflict):
        a.put("m.json", b"2", create_only=True)
    assert a.read("m.json") == b"1"
    a.put("m.json", b"3")
    assert a.read("m.json") == b"3"
    a.append("log.txt", b"a\n")
    a.append("log.txt", b"b\n")
    assert a.read("log.txt") == b"a\nb\n"
    assert mode(cache / "live-session-markers" / "log.txt") == 0o600
    a.put("scope/inner.json", b"{}")
    assert a.read("scope/inner.json") == b"{}"
    assert mode(cache / "live-session-markers" / "scope") == 0o700
    assert a.locate("scope/inner.json") == cache / "live-session-markers" / "scope" / "inner.json"
    assert a.list() == ["log.txt", "m.json", "scope/inner.json"]  # nested objects too
    a.delete("scope/inner.json")
    assert a.present("scope/inner.json") is False
    for bad in ("a/b/c", "../x", "/abs", "a//b", ".hid/x", "x/.hid", "a/"):
        with pytest.raises(local.KindError):
            a.put(bad, b"x")
    assert (
        sorted(p.name for p in (cache / "live-session-markers").iterdir() if p.name.startswith("."))
        == []
    )


def test_area_create_only_leaves_no_temp_file_behind(cache):
    a = local.area("hook_notice_shown", cache_dir=cache)
    a.put("s1", b"", create_only=True)
    with pytest.raises(local.VersionConflict):
        a.put("s1", b"", create_only=True)
    assert sorted(p.name for p in (cache / "hook_notice_shown").iterdir()) == ["s1"]
    assert mode(cache / "hook_notice_shown" / "s1") == 0o644
    assert mode(cache / "hook_notice_shown") == 0o755


def test_dir_info_creates_nothing(cache):
    info = local.dir_info("wiki_vectors", cache_dir=cache)
    assert (info.exists, info.empty, info.children) == (False, True, ())
    assert not cache.exists()
    vec = cache / "wiki-vectors"
    (vec / "sub").mkdir(parents=True)
    (vec / "sub" / "blob").write_bytes(b"x" * 5000)
    (vec / "f.bin").write_bytes(b"y" * 10)
    info = local.dir_info("wiki_vectors", cache_dir=cache)
    assert (info.exists, info.empty) == (True, False)
    assert [(c.name, c.is_dir) for c in info.children] == [("f.bin", False), ("sub", True)]
    by_name = {c.name: c for c in info.children}
    assert by_name["sub"].allocated_bytes >= 5000
    assert by_name["f.bin"].allocated_bytes >= 0
    (vec / "sub" / "blob").unlink()
    (vec / "sub").rmdir()
    (vec / "f.bin").unlink()
    assert local.dir_info("wiki_vectors", cache_dir=cache).empty is True
    with pytest.raises(local.KindError):
        local.dir_info("wiki_index", cache_dir=cache)


def test_dir_info_child_lists_one_level_down_with_allocated_bytes(cache):
    seg = cache / "wiki-vectors" / "seg1"
    seg.mkdir(parents=True)
    (seg / "data_level0.bin").write_bytes(b"x" * 8192)
    (seg / "link_lists.bin").write_bytes(b"y" * 10)
    (cache / "wiki-vectors" / "top.bin").write_bytes(b"z" * 4096)
    info = local.dir_info("wiki_vectors", cache_dir=cache, child="seg1")
    assert (info.exists, info.empty) == (True, False)
    assert [(c.name, c.is_dir) for c in info.children] == [
        ("data_level0.bin", False),
        ("link_lists.bin", False),
    ]
    by_name = {c.name: c.allocated_bytes for c in info.children}
    assert by_name["data_level0.bin"] >= 8192
    assert by_name["link_lists.bin"] == (seg / "link_lists.bin").stat().st_blocks * 512
    # the unscoped listing is unchanged
    assert [c.name for c in local.dir_info("wiki_vectors", cache_dir=cache).children] == [
        "seg1",
        "top.bin",
    ]


def test_dir_info_child_missing_or_not_a_directory_reads_as_absent(cache):
    (cache / "wiki-vectors").mkdir(parents=True)
    (cache / "wiki-vectors" / "f.bin").write_bytes(b"x")
    for child in ("nope", "f.bin"):
        info = local.dir_info("wiki_vectors", cache_dir=cache, child=child)
        assert (info.exists, info.empty, info.children) == (False, True, ())


@pytest.mark.parametrize("bad", ["..", "../x", "/etc", "a/b", ".hidden", "", "a\\b", "a\x00b"])
def test_dir_info_child_refuses_a_name_that_is_not_plain(cache, bad):
    (cache / "wiki-vectors").mkdir(parents=True)
    with pytest.raises(local.KindError):
        local.dir_info("wiki_vectors", cache_dir=cache, child=bad)


def test_dir_info_child_refuses_a_link_out_of_the_kind_dir(cache, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.bin").write_bytes(b"s" * 100)
    (cache / "wiki-vectors").mkdir(parents=True)
    (cache / "wiki-vectors" / "esc").symlink_to(outside, target_is_directory=True)
    with pytest.raises(local.KindError):
        local.dir_info("wiki_vectors", cache_dir=cache, child="esc")


def test_handoff_rebuild_swaps_on_success_and_cleans_up_on_error(cache):
    h = local.handoff("wiki_vectors", cache_dir=cache)
    live = cache / "wiki-vectors"
    live.mkdir(parents=True)
    (live / "old.bin").write_text("old")

    def build(directory: Path, name: str) -> None:
        (directory / name).write_text("new")

    with h.rebuild() as scratch:
        assert isinstance(scratch, local.Handoff)
        scratch.call(build, local.HANDOFF_PATH, "new.bin")
        assert (live / "old.bin").exists()  # the live directory is untouched until the end
        siblings = sorted(p.name for p in cache.iterdir())
        assert any(n.startswith("wiki-vectors.tmp-") for n in siblings)
    assert sorted(p.name for p in live.iterdir()) == ["new.bin"]
    assert sorted(p.name for p in cache.iterdir()) == ["wiki-vectors"]

    with pytest.raises(RuntimeError, match="boom"):
        with h.rebuild() as scratch:
            scratch.call(build, local.HANDOFF_PATH, "half.bin")
            raise RuntimeError("boom")
    assert sorted(p.name for p in live.iterdir()) == ["new.bin"]
    assert sorted(p.name for p in cache.iterdir()) == ["wiki-vectors"]

    # no live directory yet: the scratch one simply becomes it
    import shutil as _sh

    _sh.rmtree(live)
    with h.rebuild() as scratch:
        scratch.call(build, local.HANDOFF_PATH, "first.bin")
    assert sorted(p.name for p in live.iterdir()) == ["first.bin"]


def test_handoff_accessor_is_refused_in_a_store_location(cache):
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        local.handoff("wiki_vectors", cache_dir=cache)


def test_rebuild_and_sweep_stale_refuse_a_store_registered_after_the_handoff_was_built(cache):
    h = local.handoff("wiki_vectors", cache_dir=cache)  # built while no store covers the cache
    local.register_store_location(cache)
    with pytest.raises(local.LocalRefusal, match="store location"):
        with h.rebuild():
            pytest.fail("rebuild() entered inside a store location")
    with pytest.raises(local.LocalRefusal, match="store location"):
        h.sweep_stale(0)
    assert not cache.exists()  # nothing was created in the store


def test_handoff_sweep_stale_removes_only_old_leftovers(cache):
    h = local.handoff("wiki_vectors", cache_dir=cache)
    assert h.sweep_stale(0) == 0  # nothing there, nothing created
    assert not cache.exists()
    cache.mkdir()
    (cache / "wiki-vectors").mkdir()
    old_tmp = cache / "wiki-vectors.tmp-aaa"
    old_old = cache / "wiki-vectors.old-bbb"
    fresh = cache / "wiki-vectors.tmp-ccc"
    other = cache / "wiki-vectors-other"
    for d in (old_tmp, old_old, fresh, other):
        d.mkdir()
        (d / "f").write_text("x")
    past = time.time() - 7200
    for d in (old_tmp, old_old, other):
        os.utime(d, (past, past))
    assert h.sweep_stale(3600) == 2
    assert sorted(p.name for p in cache.iterdir()) == [
        "wiki-vectors",
        "wiki-vectors-other",
        "wiki-vectors.tmp-ccc",
    ]


def test_ensure_cache_root_creates_it_private_once_and_never_tightens(tmp_path):
    root = tmp_path / "c"
    assert local.ensure_cache_root(root) == root
    assert mode(root) == 0o700
    os.chmod(root, 0o755)
    assert local.ensure_cache_root(root) == root
    assert mode(root) == 0o755


# --- the kind table -----------------------------------------------------------

#: name -> (anchor, relpath, shape, private) as the issue's table, corrected where the
#: writing code differs (the code wins; see the PR description).
_TABLE = {
    "kill_switch": ("cache", "disabled", "file", False),
    "stopwords_cache": ("cache", "stopwords.txt", "file", False),
    "topics_trace": ("cache", "_last_turn_topics.jsonl", "file", True),
    "context_seen": ("cache", "context-seen-{key}.txt", "file", False),
    "store_intake_dispatch": ("cache", "_store_intake_dispatch.jsonl", "file", False),
    # The cache files the raise ledgers (athenaeum#3660) and the drop ledger and quarantine
    # (athenaeum#3661) sat in before they moved into the store; only `athenaeum storage
    # migrate` reaches them.
    "legacy_drop_ledger": ("cache", "_drops.jsonl", "file", False),
    "legacy_drop_quarantine": ("cache", "drop-quarantine", "dir", True),
    "legacy_raise_ledger": ("cache", "_raise_ledger.jsonl", "file", False),
    "legacy_raise_acceptance_ledger": ("cache", "_raise_acceptance.jsonl", "file", False),
    # The same for the three ledgers athenaeum#3662 moved into the store.
    "legacy_adapter_provenance": ("cache", "_adapter_provenance_records.jsonl", "file", False),
    "legacy_decay_sweep_records": ("cache", "_decay_sweep_records.jsonl", "file", False),
    "legacy_redaction_ledger": ("cache", "_redaction_ledger.jsonl", "file", False),
    "pii_hazard_shadow": ("cache", "pii_hazard_shadow/{key}.jsonl", "file", True),
    "subject_population_reports": ("cache", "1944/subject-population-{key}.jsonl", "file", False),
    "hook_notice_shown": ("cache", "hook_notice_shown", "dir", False),
    "live_session_markers": ("cache", "live-session-markers", "dir", True),
    "storage_moves": ("cache", "storage_moves", "dir", True),
    "undo_area": ("cache", "undo", "dir", True),
    "wiki_vectors_generation": ("cache", "wiki-vectors/.generation", "file", False),
    "quiesce_marker": ("root", ".athenaeum-quiesce", "file", False),
    "authority_manifest": ("root", "authority-manifest.yaml", "file", False),
    "schedule_launchd_plist": (
        "home",
        "Library/LaunchAgents/com.athenaeum.run.plist",
        "file",
        True,
    ),
    "schedule_launchd_log": ("home", "Library/Logs/athenaeum-run.log", "file", False),
    # corrected: the writer hard-codes ~/.config and ignores XDG_CONFIG_HOME
    "schedule_systemd_service": (
        "home",
        ".config/systemd/user/athenaeum-run.service",
        "file",
        True,
    ),
    "schedule_systemd_timer": ("home", ".config/systemd/user/athenaeum-run.timer", "file", False),
    "schedule_systemd_stamp": (
        "xdg_data",
        "systemd/timers/stamp-athenaeum-run.timer",
        "file",
        False,
    ),
    # corrected: the writer hard-codes ~/.local/state and ignores XDG_STATE_HOME
    "schedule_state_dir": ("home", ".local/state/athenaeum", "dir", False),
    "schedule_run_log": ("home", ".local/state/athenaeum/schedule-run.log", "file", False),
    "schedule_no_prior_crontab": (
        "home",
        ".local/state/athenaeum/schedule-no-prior-crontab",
        "file",
        False,
    ),
    "notify_config": ("xdg_config", "athenaeum/notify.yaml", "file", False),
    "claude_projects": ("claude_config", "projects", "dir", False),
    "claude_settings": ("claude_config", "", "dir", False),
}


@pytest.mark.parametrize("name", sorted(_TABLE))
def test_every_table_kind_is_registered_at_its_writers_path(name):
    anchor, relpath, shape, private = _TABLE[name]
    k = local.kind(name)
    assert (k.anchor, k.relpath, k.shape, k.private) == (anchor, relpath, shape, private)


def test_the_writers_paths_agree_with_the_table():
    """Each row is read off the code that writes the file, not copied from the issue."""
    from athenaeum import (
        adapter_provenance,
        decay_sweep,
        drops,
        erasure,
        hook_status,
        killswitch,
        live_session_guard,
        pii_hazard_classifier,
        quiesce,
        raise_acceptance_ledger,
        raise_ledger,
        schedule,
        storage_move,
        store_intake_dispatch,
    )

    home = Path("/h")
    assert killswitch.state_path(Path("/c")) == Path("/c") / _TABLE["kill_switch"][1]
    assert (
        adapter_provenance.PROVENANCE_LEDGER_FILENAME == _TABLE["legacy_adapter_provenance"][1]
    )
    assert decay_sweep.SWEEP_LEDGER_FILENAME == _TABLE["legacy_decay_sweep_records"][1]
    assert erasure.REDACTION_LEDGER_FILENAME == _TABLE["legacy_redaction_ledger"][1]
    assert drops.DROP_LEDGER_FILENAME == _TABLE["legacy_drop_ledger"][1]
    assert drops.DROP_QUARANTINE_DIRNAME == _TABLE["legacy_drop_quarantine"][1]
    assert store_intake_dispatch.DISPATCH_LEDGER_FILENAME == _TABLE["store_intake_dispatch"][1]
    assert raise_ledger.RAISE_LEDGER_FILENAME == _TABLE["legacy_raise_ledger"][1]
    assert (
        raise_acceptance_ledger.ACCEPTANCE_LEDGER_FILENAME
        == _TABLE["legacy_raise_acceptance_ledger"][1]
    )
    assert hook_status._NOTICE_SHOWN_DIRNAME == _TABLE["hook_notice_shown"][1]
    assert live_session_guard.MARKER_DIRNAME == _TABLE["live_session_markers"][1]
    assert storage_move.MOVE_RECORD_DIR_NAME == _TABLE["storage_moves"][1]
    assert pii_hazard_classifier.LEDGER_DIRNAME == _TABLE["pii_hazard_shadow"][1].split("/")[0]
    assert quiesce.QUIESCE_FILENAME == _TABLE["quiesce_marker"][1]

    def rel(kind_name: str, p: Path) -> str:
        return p.relative_to(home).as_posix()

    assert rel("", schedule._launchd_plist_path(home)) == _TABLE["schedule_launchd_plist"][1]
    assert rel("", schedule._launchd_log_path(home)) == _TABLE["schedule_launchd_log"][1]
    assert rel("", schedule._systemd_service_path(home)) == _TABLE["schedule_systemd_service"][1]
    assert rel("", schedule._systemd_timer_path(home)) == _TABLE["schedule_systemd_timer"][1]
    assert rel("", schedule._state_log_path(home)) == _TABLE["schedule_run_log"][1]
    assert rel("", schedule._state_log_path(home).parent) == _TABLE["schedule_state_dir"][1]
    assert (
        rel("", schedule._no_prior_crontab_marker_path(home))
        == _TABLE["schedule_no_prior_crontab"][1]
    )
    stamp = schedule._systemd_timer_stamp_path(home, honour_xdg=False)
    assert (
        stamp.relative_to(home / ".local" / "share").as_posix()
        == _TABLE["schedule_systemd_stamp"][1]
    )


def test_decision_notify_config_and_claude_config_follow_their_readers(tmp_path, monkeypatch):
    from athenaeum import decision_notify, transcript_verify

    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xc"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cc"))
    assert local._host_location(local.kind("notify_config")) == decision_notify.user_config_path()
    assert local._host_location(local.kind("claude_projects")) == (
        transcript_verify.default_projects_root()
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", "rel")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert local._host_location(local.kind("notify_config")) == decision_notify.user_config_path()
    assert local._host_location(local.kind("claude_projects")) == (
        transcript_verify.default_projects_root()
    )


def test_a_file_kind_may_sit_inside_a_handoff_only_directory_kind_and_nothing_else(cache):
    local.register_kind("t_dir", private=False, relpath="td", shape="dir", apis=("handoff",))
    local.register_kind("t_dir_area", private=False, relpath="ta", shape="dir", apis=("area",))
    try:
        local.register_kind("t_inner", private=False, relpath="td/inner.txt", apis=("text",))
        with pytest.raises(local.KindError, match="overlaps"):
            local.register_kind("t_inner2", private=False, relpath="ta/inner.txt", apis=("text",))
        with pytest.raises(local.KindError, match="overlaps"):
            local.register_kind(
                "t_dir2", private=False, relpath="td/sub", shape="dir", apis=("area",)
            )
        with pytest.raises(local.KindError, match="already registered"):
            local.register_kind("t_inner", private=True, relpath="td/inner.txt", apis=("text",))
    finally:
        for n in ("t_inner", "t_inner2", "t_dir", "t_dir2", "t_dir_area"):
            local._unregister_kind(n)


def test_host_kinds_allow_nesting_but_not_equal_paths():
    with pytest.raises(local.KindError, match="overlaps"):
        local.register_kind(
            "t_dup",
            private=False,
            relpath="projects",
            shape="dir",
            anchor="claude_config",
            apis=("host_dir_read",),
        )
    assert "t_dup" not in local.kinds()
    with pytest.raises(local.KindError, match="empty|relative"):
        local.register_kind("t_empty", private=False, relpath="", apis=("state",))
    with pytest.raises(local.KindError, match="empty|relative"):
        local.register_kind(
            "t_empty",
            private=False,
            relpath="",
            shape="file",
            anchor="claude_config",
            apis=("host_file",),
        )


def test_only_host_and_cache_file_anchors_are_known():
    with pytest.raises(local.KindError, match="anchor"):
        local.register_kind(
            "t_bad_anchor", private=False, relpath="x", anchor="etc", apis=("state",)
        )  # type: ignore[arg-type]
    for anchor in ("home", "xdg_config", "xdg_data", "xdg_state", "claude_config"):
        assert anchor in local.HOST_ANCHORS


def test_xdg_state_anchor_honours_its_variable_only_without_a_home(tmp_path, monkeypatch):
    local.register_kind(
        "t_xs", private=False, relpath="athenaeum/x.log", anchor="xdg_state", apis=("host_file",)
    )
    try:
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xs"))
        assert local._host_location(local.kind("t_xs")) == tmp_path / "xs" / "athenaeum" / "x.log"
        assert local._host_location(local.kind("t_xs"), home=tmp_path / "h") == (
            tmp_path / "h" / ".local" / "state" / "athenaeum" / "x.log"
        )
    finally:
        local._unregister_kind("t_xs")


# --- review of athenaeum#3530 ---------------------------------------------------


def _far_side(path: Path) -> tuple[dict[str, bytes], int]:
    return {p.name: p.read_bytes() for p in path.iterdir()}, mode(path)


@pytest.mark.parametrize("far", ["store", "outside"])
@pytest.mark.parametrize(
    "operation",
    ["put", "put_create_only", "append", "read", "present", "delete", "locate"],
)
@pytest.mark.parametrize("kind_name", ["live_session_markers", "hook_notice_shown"])
def test_area_refuses_a_symlink_at_the_subdirectory_level(
    operation, far, kind_name, cache, tmp_path
):
    store = tmp_path / "kb"
    (store / "wiki").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.chmod(outside, 0o755)
    for directory in (store / "wiki", outside):
        (directory / "page.md").write_text("keep")
    local.register_store_location(store)
    target = store / "wiki" if far == "store" else outside
    area_dir = cache / local.kind(kind_name).relpath
    area_dir.mkdir(parents=True)
    (area_dir / "lnk").symlink_to(target, target_is_directory=True)
    a = local.area(kind_name, cache_dir=cache)
    before = _far_side(target)
    calls = {
        "put": lambda: a.put("lnk/page.md", b"x"),
        "put_create_only": lambda: a.put("lnk/new.md", b"x", create_only=True),
        "append": lambda: a.append("lnk/page.md", b"x"),
        "read": lambda: a.read("lnk/page.md"),
        "present": lambda: a.present("lnk/page.md"),
        "delete": lambda: a.delete("lnk/page.md"),
        "locate": lambda: a.locate("lnk/page.md"),
    }
    with pytest.raises(local.LocalRefusal, match="symlink"):
        calls[operation]()
    assert _far_side(target) == before
    assert [p.name for p in target.iterdir()] == ["page.md"]


def test_ensure_dir_never_chmods_through_a_link(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.chmod(outside, 0o755)
    (root / "lnk").symlink_to(outside, target_is_directory=True)
    local._ensure_dir(root / "lnk", private=True, root=root)
    assert mode(outside) == 0o755


def test_area_lists_nested_objects_for_the_restore_path(cache):
    a = local.area("legacy_drop_quarantine", cache_dir=cache)
    a.put("src/raw.md", b"verbatim")
    a.put("top.md", b"x")
    assert a.list() == ["src/raw.md", "top.md"]
    assert a.read("src/raw.md") == b"verbatim"


def test_drop_quarantine_is_private_and_existing_files_are_not_swept(cache):
    assert local.kind("legacy_drop_quarantine").private is True
    a = local.area("legacy_drop_quarantine", cache_dir=cache)
    loose = cache / "drop-quarantine" / "old.md"
    loose.parent.mkdir(parents=True)
    loose.write_text("older")
    os.chmod(loose, 0o644)
    a.put("src/raw.md", b"verbatim")
    assert mode(cache / "drop-quarantine") == 0o700
    assert mode(cache / "drop-quarantine" / "src") == 0o700
    assert mode(cache / "drop-quarantine" / "src" / "raw.md") == 0o600
    assert mode(loose) == 0o644  # nothing sweeps an existing file; it is tightened when touched
    a.put("old.md", b"newer")
    assert mode(loose) == 0o600


def test_claude_and_notify_kinds_are_read_only(tmp_path):
    for name in ("claude_projects", "claude_settings"):
        assert local.kind(name).apis == frozenset({"host_dir_read"})
        hd = local.host_dir(name, root=tmp_path / "x")
        for call in (hd.ensure, hd.remove_if_empty):
            with pytest.raises(local.KindError, match="read-only"):
                call()
        with pytest.raises(local.KindError):
            local.host_file(name, home=tmp_path)
    assert local.kind("notify_config").apis == frozenset({"host_file_read"})


@pytest.mark.parametrize(
    ("relpath", "shape"),
    [
        ("a/{key}/x.jsonl", "file"),
        ("{key}/x.jsonl", "file"),
        ("a/{key}", "dir"),
        ("x-{key}-{key}.jsonl", "file"),
        ("x-{other}.jsonl", "file"),
    ],
)
def test_a_key_placeholder_belongs_only_in_one_file_name(relpath, shape):
    with pytest.raises(local.KindError, match="key"):
        local.register_kind("t_badkey", private=False, relpath=relpath, shape=shape, apis=("text",))
    assert "t_badkey" not in local.kinds()


def test_listen_unix_boundary_is_103_allowed_and_104_refused():
    with local.temp(max_path_bytes=100) as area:
        base = len(os.fsencode(area.path)) + 1  # the path and its "/"
        server = area.listen_unix("s" * (103 - base))
        server.close()
        with pytest.raises(local.LocalRefusal, match="104"):
            area.listen_unix("s" * (104 - base))


def test_sqlite_read_only_on_a_wal_database_never_writes_it_or_creates_a_missing_one(cache):
    writer = local.sqlite("wiki_index", cache_dir=cache)
    assert writer.execute("pragma journal_mode=wal").fetchone() == ("wal",)
    writer.execute("create table t(x)")
    writer.execute("insert into t values (1)")
    writer.commit()
    db = cache / "wiki-index.db"
    reader = local.sqlite("wiki_index", cache_dir=cache, read_only=True)
    try:
        assert reader.execute("select x from t").fetchall() == [(1,)]
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("insert into t values (2)")
    finally:
        reader.close()
        writer.close()
    # only SQLite's own WAL sidecars may appear beside the database
    assert {p.name for p in cache.iterdir()} <= {db.name, db.name + "-wal", db.name + "-shm"}
    db.unlink()
    for sidecar in cache.iterdir():
        sidecar.unlink()
    with pytest.raises(FileNotFoundError):
        local.sqlite("wiki_index", cache_dir=cache, read_only=True)
    assert list(cache.iterdir()) == []
