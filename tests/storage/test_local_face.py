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


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture(autouse=True)
def _umask_022():
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture(autouse=True)
def _no_store_locations():
    local.reset_store_locations()
    yield
    local.reset_store_locations()


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture
def kinds(cache: Path):
    """A private and a non-private kind of each shape, on a fresh cache root."""
    local.register_kind("t_priv_file", private=True, relpath="priv/file.json")
    local.register_kind("t_pub_file", private=False, relpath="pub/file.json")
    local.register_kind("t_priv_dir", private=True, relpath="privdir", shape="dir")
    local.register_kind("t_pub_dir", private=False, relpath="pubdir", shape="dir")
    yield
    for name in ("t_priv_file", "t_pub_file", "t_priv_dir", "t_pub_dir"):
        local._KINDS.pop(name, None)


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
    local.register_kind("t_priv_log", private=True, relpath="logs/run.log")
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
        local._KINDS.pop("t_priv_log", None)


def test_log_lines_are_stamped_and_private(kinds, cache):
    local.register_kind("t_priv_log2", private=True, relpath="run.log")
    try:
        lg = local.log("t_priv_log2", cache_dir=cache)
        lg.append("one\ntwo")
        rows = lg.read_text().splitlines()
        assert [r.split(" ", 1)[1] for r in rows] == ["one", "two"]
        assert mode(cache / "run.log") == 0o600
    finally:
        local._KINDS.pop("t_priv_log2", None)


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
    local.register_kind("t_priv_db", private=True, relpath="db/x.sqlite")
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
        local._KINDS.pop("t_priv_db", None)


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
    with pytest.raises(local.KindError, match="needs a file kind"):
        local.state("wiki_vectors", cache_dir=cache)
    with pytest.raises(local.KindError, match="not a cache kind"):
        local.state("config", cache_dir=cache)


@pytest.mark.parametrize("rel", ["", "/abs", "../up", "a/../../up"])
def test_register_kind_refuses_paths_that_leave_the_anchor(rel):
    with pytest.raises(local.KindError):
        local.register_kind("t_bad", private=False, relpath=rel)


def test_register_kind_is_idempotent_but_not_redefinable():
    k = local.register_kind("t_once", private=False, relpath="once")
    try:
        assert local.register_kind("t_once", private=False, relpath="once") == k
        with pytest.raises(local.KindError, match="already registered"):
            local.register_kind("t_once", private=True, relpath="once")
    finally:
        local._KINDS.pop("t_once", None)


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
    with pytest.raises(local.KindError, match="needs a dir kind"):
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
    assert non_stdlib == {"athenaeum.clock"}


def test_importing_local_does_not_load_config_or_other_athenaeum_modules():
    code = (
        "import sys; import athenaeum.storage.local;"
        "print(sorted(m for m in sys.modules if m.startswith('athenaeum.') and m not in "
        "('athenaeum.clock','athenaeum.storage','athenaeum.storage.local')))"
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
