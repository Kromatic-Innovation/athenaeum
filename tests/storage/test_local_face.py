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
import stat
import sys
from pathlib import Path

import pytest

from athenaeum import config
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
    assert local.cache_root(arg) == config.resolve_cache_dir(arg)


def test_kinds_resolve_to_todays_cache_paths(cache):
    from athenaeum import (
        audit_log,
        contact_index_cache,
        erasure,
        librarian,
        push_metrics,
        search,
        wiki_dedupe,
    )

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


@pytest.mark.parametrize("bad", ["", ".", "..", ".hidden", "a/b", "../x", "a\\b"])
def test_area_refuses_names_with_path_parts(cache, bad):
    area = local.area("contact_index", cache_dir=cache)
    with pytest.raises(local.KindError):
        area.put(bad, b"x")


def test_area_requires_a_private_directory_kind(kinds, cache):
    with pytest.raises(local.KindError, match="not private"):
        local.area("t_pub_dir", cache_dir=cache)
    with pytest.raises(local.KindError, match="needs a dir kind"):
        local.area("t_priv_file", cache_dir=cache)


def test_temp_is_private_put_read_by_name_and_removed(tmp_path):
    with local.temp() as scratch:
        scratch.put("x", b"abc")
        assert scratch.read("x") == b"abc"
        root = Path(scratch._dir.name)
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
    assert non_stdlib == {"athenaeum.clock", "athenaeum.storage.backend"}


def test_importing_local_does_not_load_config_or_other_athenaeum_modules():
    code = (
        "import sys; import athenaeum.storage.local;"
        "print(sorted(m for m in sys.modules if m.startswith('athenaeum.') and m not in "
        "('athenaeum.clock','athenaeum.storage','athenaeum.storage.local','athenaeum.storage.backend')))"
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
    seen = [(k.name, Path(k.relpath).parts) for k in local.kinds().values() if k.anchor == "cache"]
    for i, (a, pa) in enumerate(seen):
        for b, pb in seen[i + 1 :]:
            n = min(len(pa), len(pb))
            assert pa[:n] != pb[:n], (a, b)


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


def test_private_flags_match_the_modes_the_writing_code_uses_today():
    private_writers = {
        "audit_log": "audit_log",
        "erasure_key": "erasure",
        "contact_index": "contact_index_cache",
        "entity_index": "entity_index_cache",
        "vector_write_lock": "search",
    }
    for kind_name, module in private_writers.items():
        assert local.kind(kind_name).private is True, kind_name
        source = (SRC / f"{module}.py").read_text(encoding="utf-8")
        assert "0o600" in source, f"{module} no longer writes {kind_name} 0600"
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
    for launcher in ("sh", "bash", "zsh", "env", "/bin/sh", "/usr/bin/env"):
        with pytest.raises(local.LocalRefusal, match="any command"):
            local.run([launcher, "-c", "git status"])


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
