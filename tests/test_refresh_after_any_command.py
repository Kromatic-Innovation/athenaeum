# SPDX-License-Identifier: Apache-2.0
"""Recall finds the new state after any command that changes pages.

``ingest`` compiled a note, deleted it and left the index as it was, so recall found
neither the note nor its page until ``run``, ``reindex`` or ``session-end``; ``dedupe``
and others had the same gap. One step after every command now refreshes the index
when the storage engines report a change. Every person here is invented and no model
is called: the vector tests embed with the suite's offline stand-in.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import (
    _cli_shared,
    _cmd_index,
    _cmd_query,
    doctor,
    index_rebuild_marker,
    index_refresh_owed,
    repair,
    search,
    storage,
)
from athenaeum.cli import main
from athenaeum.request_context import RequestContext
from athenaeum.storage import load_config, local, page_changes
from tests.environ_support import child_environ

_SRC = Path(__file__).resolve().parents[1] / "src"


def _page(root: Path, uid: str, name: str, body: str, extra: str = "") -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower())
    path = root / "wiki" / f"{uid}-{slug}.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: person\nname: {name}\n{extra}"
        "created: '2026-01-01'\nupdated: '2026-01-01'\n---\n\n"
        f"# {name}\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def _git(root: Path, *argv: str) -> None:
    subprocess.run(["git", "-C", str(root), *argv], check=True, capture_output=True)


def _configure(root: Path, backend: str) -> None:
    config = root / "athenaeum.yaml"
    text = re.sub(r"(?m)^search_backend:.*\n", "", config.read_text(encoding="utf-8"))
    config.write_text(f"search_backend: {backend}\n{text}", encoding="utf-8")


@pytest.fixture()
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "cache"
    folder.mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(folder))
    # A compile asks for a model access before it starts; no test here calls a model.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    return folder


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    assert main(["init", "--path", str(knowledge)]) == 0
    _configure(knowledge, "fts5")
    _page(knowledge, "aaaa1111", "Jane Doe", "Plays the cello.")
    _page(knowledge, "cccc3333", "Quentin Abara", "Keeps bees.")
    _commit(knowledge)
    assert main(["reindex", "--path", str(knowledge)]) == 0
    return knowledge


def _commit(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed", "--allow-empty")


def _behind(root: Path, cache: Path) -> int:
    """How many pages the index holds wrongly, measured from the pages themselves."""
    with storage.acting_as(RequestContext.system("cli")):
        found = search.reindex_would_change(
            storage.facade_for(root), cache_dir=cache, config=load_config(root), backend=None
        )
    assert found is not None
    return int(found)


def _owed(cache: Path) -> int:
    """How many marks are left, whichever folder they name."""
    return len(index_refresh_owed._read(cache)[0]["marks"])


def _mark_of_a_dead_command(cache: Path, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    with monkeypatch.context() as patched:
        patched.setattr(index_refresh_owed.os, "getpid", lambda: ended.pid)
        index_refresh_owed.record(cache, root)


def _found(root: Path, query: str, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    main(["recall", "--path", str(root), query])
    return capsys.readouterr().out


def _files(root: Path) -> Any:
    return storage.dir_view(root / "wiki").files


def _handler(monkeypatch: pytest.MonkeyPatch, body: Callable[[Path], object]) -> None:
    """Make ``athenaeum ingest`` run *body* on the knowledge folder."""

    def handler(args: Any) -> int:
        result = body(args.path)
        return result if isinstance(result, int) else 0

    monkeypatch.setattr(_cmd_index, "cmd_ingest", handler)


def _ingest(root: Path, *more: str) -> int:
    return main(["ingest", "--path", str(root), *more])


def _write_new(root: Path) -> None:
    _files(root).put("dddd4444-ingrid-solano.md", _NEW)


_NEW = (
    b"---\nuid: dddd4444\ntype: person\nname: Ingrid Solano\n---\n\n"
    b"# Ingrid Solano\n\nCollects zanzibar stamps.\n"
)


# ---------------------------------------------------------------------------
# the commands
# ---------------------------------------------------------------------------


def test_ingest_makes_the_page_it_wrote_findable(
    root: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    note = root / "raw" / "claude-session" / "20260410T120000Z-aaaaaa01.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\nuid: dddd4444\ntype: person\nname: Ingrid Solano\n---\n\nCollects zanzibar stamps.\n",
        encoding="utf-8",
    )
    assert main(["reindex", "--path", str(root)]) == 0
    assert "stamps" in _found(root, "zanzibar stamps", capsys)
    assert _ingest(root) == 0
    assert not note.exists()
    out = _found(root, "zanzibar stamps", capsys)
    assert "ingrid-solano.md" in out and note.name not in out
    assert _behind(root, cache) == 0
    assert not _owed(cache)


def test_dedupe_makes_the_merged_page_findable(
    root: Path, cache: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    same = "linkedin_url: linkedin.com/in/janedoe\n"
    _page(root, "aaaa1111", "Jane Doe", "Plays the cello.", same)
    gone = _page(root, "bbbb2222", "Jane B. Doe", "Collects zanzibar stamps.", same)
    _commit(root)
    assert main(["reindex", "--path", str(root)]) == 0
    report = str(tmp_path / "report.yaml")
    dedupe = ["dedupe", "persons", "--knowledge-root", str(root)]
    assert main([*dedupe, "--find", "--out", report]) == 0
    assert main([*dedupe, "--apply", "--from", report]) == 0
    assert not gone.exists()
    assert "jane-doe.md" in _found(root, "zanzibar stamps", capsys)
    assert _behind(root, cache) == 0


# ---------------------------------------------------------------------------
# the shared step: every way a page changes
# ---------------------------------------------------------------------------


def _append(root: Path) -> None:
    _files(root).append("aaaa1111-jane-doe.md", b"\nCollects zanzibar stamps.\n")


def _delete(root: Path) -> None:
    _files(root).delete("aaaa1111-jane-doe.md")


def _move(root: Path) -> None:
    _files(root).move("aaaa1111-jane-doe.md", "aaaa1111-jane-roe.md")


def _through_the_store(root: Path) -> None:
    storage.facade_for(root).raw.put("claude-session/20260410T120000Z-aaaaaa02.md", b"zanzibar\n")


def _git_remove(root: Path) -> None:
    storage.repository(root).remove_paths([root / "wiki" / "aaaa1111-jane-doe.md"], "remove")


def _git_restore(root: Path) -> None:
    storage.repository(root).restore("HEAD~1")


def _git_origin(root: Path) -> str:
    """Make *root* one commit behind a remote that added a page; the remote's tip."""
    origin = root.parent / "origin.git"
    _git(root, "clone", "-q", "--bare", str(root), str(origin))
    _git(root, "remote", "add", "origin", str(origin))
    other = root.parent / "other-clone"
    _git(root, "clone", "-q", str(origin), str(other))
    (other / "wiki" / "dddd4444-ingrid-solano.md").write_bytes(_NEW)
    _git(other, "add", "-A")
    _git(other, "commit", "-qm", "a page")
    _git(other, "push", "-q", "origin", "HEAD")
    _git(root, "fetch", "-q", "origin")
    tip = subprocess.run(
        ["git", "-C", str(other), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    )
    return tip.stdout.strip()


def _git_pull(root: Path) -> None:
    tip = _git_origin(root)
    assert storage.repository(root).pull(rev=tip).ok


def _git_fast_forward(root: Path) -> None:
    storage.repository(root).fast_forward(_git_origin(root))


@pytest.mark.parametrize(
    "change",
    [
        _git_pull,
        _git_fast_forward,
        _write_new,
        _append,
        _delete,
        _move,
        _through_the_store,
        _git_remove,
        _git_restore,
    ],
)
def test_every_way_a_page_changes_reaches_the_index(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> None:
    _page(root, "eeee5555", "Tomas Verga", "Repairs clocks.")
    _commit(root)
    assert main(["reindex", "--path", str(root)]) == 0
    before = search._load_manifest(cache / "fts5-manifest.json")
    _handler(monkeypatch, change)
    assert _ingest(root) == 0
    assert search._load_manifest(cache / "fts5-manifest.json") != before
    assert _behind(root, cache) == 0
    assert not _owed(cache)


@pytest.mark.parametrize("code", [0, 1, 3, 75])
def test_the_exit_code_is_the_commands_own(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _handler(monkeypatch, lambda path: (_write_new(path), code)[1])
    assert _ingest(root) == code
    assert _behind(root, cache) == 0


def test_a_command_that_fails_half_way_is_covered(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def half(path: Path) -> None:
        _write_new(path)
        raise ZeroDivisionError

    _handler(monkeypatch, half)
    with pytest.raises(ZeroDivisionError):
        _ingest(root)
    assert _behind(root, cache) == 0


def test_stdout_stays_the_commands_own(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _handler(monkeypatch, lambda path: (_write_new(path), print('{"compiled": 1}'), 0)[2])
    capsys.readouterr()
    assert _ingest(root) == 0
    assert json.loads(capsys.readouterr().out) == {"compiled": 1}


# ---------------------------------------------------------------------------
# nothing changed: no index work
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [["ingest", "--if-triggered"], ["ingest"], ["recall", "cello"], ["status"]],
    ids=lambda argv: " ".join(argv),
)
def test_a_command_that_changed_nothing_does_no_index_work(
    root: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    for name in ("reindex_would_change", "refresh_search_indexes", "build_fts5_index"):
        monkeypatch.setattr(search, name, lambda *a, **k: pytest.fail("index work"))
    assert main([argv[0], "--path", str(root), *argv[1:]]) == 0


def test_a_queue_file_is_not_a_page(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(search, "reindex_would_change", lambda *a, **k: pytest.fail("index work"))
    _handler(monkeypatch, lambda path: _files(path).put("_pending_questions.md", b"# none\n"))
    assert _ingest(root) == 0


def test_a_command_that_refreshed_by_itself_is_not_refreshed_again(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def change_and_refresh(path: Path) -> None:
        _write_new(path)
        search.refresh_search_indexes(storage.facade_for(path), cache)
        monkeypatch.setattr(
            search, "reindex_would_change", lambda *a, **k: pytest.fail("refreshed twice")
        )

    _handler(monkeypatch, change_and_refresh)
    assert _ingest(root) == 0
    assert not _owed(cache)


def test_a_server_leaves_the_refresh_to_the_next_tick(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its tools answer decisions, which can change pages, hours before it ends."""
    from athenaeum import _cmd_serve

    def serve(args: Any) -> int:
        store = storage.facade_for(root)
        search.refresh_search_indexes(store, cache)
        _write_new(root)
        first = index_refresh_owed.seen(cache, root)
        _append(root)
        # A refresh may have begun between the two: the second must outlive it.
        assert first and index_refresh_owed.seen(cache, root) - first
        return 0

    monkeypatch.setattr(_cmd_serve, "cmd_serve", serve)
    assert main(["serve", "--path", str(root)]) == 0
    assert _behind(root, cache) == 2
    assert _ingest(root, "--if-triggered") == 0
    assert _behind(root, cache) == 0


# ---------------------------------------------------------------------------
# a refresh that did not happen
# ---------------------------------------------------------------------------


def test_a_busy_index_is_reported_and_the_next_idle_tick_repairs_it(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(_cli_shared, "INDEX_LOCK_WAIT_SEC", 0.0)
    with monkeypatch.context() as patched:
        _handler(patched, _write_new)
        with search._fts5_build_lock(cache, 0):
            assert _ingest(root) == 0
    assert "was not refreshed: another process is building" in capsys.readouterr().err
    assert _owed(cache)
    assert _behind(root, cache) == 1
    assert _ingest(root, "--if-triggered") == 0
    assert "zanzibar" in _found(root, "zanzibar stamps", capsys)
    assert not _owed(cache)


def test_a_failed_refresh_is_reported_and_repaired(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        _handler(patched, _write_new)
        patched.setattr(search, "build_fts5_index", full)
        assert _ingest(root) == 0
    assert "disk full" in capsys.readouterr().err
    assert _ingest(root, "--if-triggered") == 0
    assert _behind(root, cache) == 0


@pytest.mark.parametrize("more", [["--dry-run"], ["--evaluate-only"]])
def test_a_preview_repairs_nothing(
    root: Path, cache: Path, more: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _mark_of_a_dead_command(cache, root, monkeypatch)
    _page(root, "dddd4444", "Ingrid Solano", "Collects zanzibar stamps.")
    _ingest(root, *more)
    assert _owed(cache)
    assert _behind(root, cache) == 1


def test_a_change_made_during_a_refresh_stays_owed(root: Path, cache: Path) -> None:
    index_refresh_owed.record(cache, root)
    seen = index_refresh_owed.seen(cache, root)
    index_refresh_owed.record(cache, root, every=True)  # a server
    index_refresh_owed.settle(cache, root, seen)
    assert _owed(cache) == 1
    index_refresh_owed.settle(cache, root, index_refresh_owed.seen(cache, root))
    assert not _owed(cache)


_LONG = """
import sys
from athenaeum import _cmd_index, storage
from athenaeum.cli import main

PAGE = "---\\nuid: {0}\\ntype: person\\nname: {1}\\n---\\n\\n{1} collects stamps.\\n"

def handler(args):
    storage.facade_for(args.path)
    files = storage.dir_view(args.path / "wiki").files
    files.put("dddd4444-ingrid-solano.md", PAGE.format("dddd4444", "Ingrid Solano").encode())
    print("one", flush=True)
    sys.stdin.readline()
    files.put("eeee5555-tomas-verga.md", PAGE.format("eeee5555", "Tomas Verga").encode())
    print("two", flush=True)
    sys.stdin.readline()
    return 0

_cmd_index.cmd_ingest = handler
main(["ingest", "--path", sys.argv[1]])
"""


def test_a_tick_during_a_long_command_does_not_hide_its_later_pages(
    root: Path, cache: Path
) -> None:
    """The command marks once. The tick between its two pages must leave that mark, or
    nothing says that the second page waits once the command is killed."""
    command = subprocess.Popen(
        [sys.executable, "-c", _LONG, str(root)],
        env=child_environ({**os.environ, "PYTHONPATH": str(_SRC)}),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert command.stdin is not None and command.stdout is not None
    try:
        assert command.stdout.readline() == "one\n"
        assert _ingest(root, "--if-triggered") == 0
        assert _behind(root, cache) == 0
        assert _owed(cache) == 1
        command.stdin.write("\n")
        command.stdin.flush()
        assert command.stdout.readline() == "two\n"
    finally:
        command.kill()
        command.communicate()
    assert _behind(root, cache) == 1
    assert _ingest(root, "--if-triggered") == 0
    assert _behind(root, cache) == 0
    assert not _owed(cache)


_KILLED = """
import os, signal, sys
from pathlib import Path
from athenaeum import _cmd_index, search, storage
from athenaeum.cli import main

def die(*_a, **_k):
    os.kill(os.getpid(), signal.SIGKILL)

def handler(args):
    storage.facade_for(args.path)
    files = storage.dir_view(args.path / "wiki").files
    files.put("dddd4444-ingrid-solano.md", Path(sys.argv[3]).read_bytes())
    if sys.argv[2] == "before the refresh":
        die()
    return 0

_cmd_index.cmd_ingest = handler
if sys.argv[2] == "before the manifest":
    search._write_manifest = die
if sys.argv[2] == "between the two builds":
    search.build_vector_index = die
main(["ingest", "--path", sys.argv[1]])
"""


@pytest.mark.parametrize(
    "when", ["before the refresh", "before the manifest", "between the two builds"]
)
def test_an_idle_tick_repairs_what_a_killed_command_left(
    root: Path, cache: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], when: str
) -> None:
    if when == "between the two builds":
        pytest.importorskip("chromadb")
        _configure(root, "vector")
        assert main(["reindex", "--path", str(root)]) == 0
    new = tmp_path / "new.md"
    new.write_bytes(_NEW)
    killed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_KILLED), str(root), when, str(new)],
        env=child_environ({**os.environ, "PYTHONPATH": str(_SRC)}),
        capture_output=True,
        timeout=120,
    )
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    assert _owed(cache)
    assert _behind(root, cache) == 1
    assert _ingest(root, "--if-triggered") == 0
    assert _behind(root, cache) == 0
    assert "zanzibar" in _found(root, "zanzibar stamps", capsys)
    assert not _owed(cache)


def test_a_cache_that_serves_another_folder_is_left_alone(
    root: Path,
    cache: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    other = tmp_path / "other"
    assert main(["init", "--path", str(other)]) == 0
    _configure(other, "fts5")
    before = (cache / "fts5-manifest.json").read_bytes()
    _mark_of_a_dead_command(cache, root, monkeypatch)
    _handler(monkeypatch, _write_new)
    capsys.readouterr()
    assert _ingest(other) == 0
    assert "belongs to another wiki folder" in capsys.readouterr().err
    assert [m["root"] for m in index_refresh_owed._read(cache)[0]["marks"].values()] == [
        str(root.resolve())
    ]
    assert (cache / "fts5-manifest.json").read_bytes() == before


def _by_repair(monkeypatch: pytest.MonkeyPatch, change: Callable[..., None]) -> list[str]:
    monkeypatch.setattr(
        "athenaeum.repair.repair_tag_indent", _changing(change, repair.RepairReport)
    )
    return ["repair", "--tag-indent", "--apply"]


def _by_reconcile(monkeypatch: pytest.MonkeyPatch, change: Callable[..., None]) -> list[str]:
    monkeypatch.setattr("athenaeum.reconcile.run_reconcile", _changing(change, _reconciled))
    return ["reconcile", "--source", "s", "--import-commit", "HEAD", "--apply"]


def _by_drain(monkeypatch: pytest.MonkeyPatch, change: Callable[..., None]) -> list[str]:
    monkeypatch.setattr("athenaeum.drain.check_api_key", lambda: None)
    monkeypatch.setattr("athenaeum.drain.check_batch_deadline", lambda **_k: None)
    monkeypatch.setattr("athenaeum.drain.run_drain", _changing(change, int))
    return ["drain", "--max-usd", "1", "--yes"]


def _by_run(monkeypatch: pytest.MonkeyPatch, change: Callable[..., None]) -> list[str]:
    monkeypatch.setattr("athenaeum.librarian.run", _changing(change, int))
    return ["run"]


def _by_ingest(monkeypatch: pytest.MonkeyPatch, change: Callable[..., None]) -> list[str]:
    _handler(monkeypatch, change)
    return ["ingest"]


def _changing(change: Callable[..., None], result: Callable[[], Any]) -> Callable[..., Any]:
    def run(*_a: object, **_k: object) -> Any:
        change()
        return result()

    return run


def _reconciled() -> Any:
    lists = ("removed", "retained", "genuinely_new", "errors", "dispositions")
    return SimpleNamespace(committed=True, **{name: [] for name in lists})


@pytest.fixture()
def default_root(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The store under ``~/knowledge``; the suite gives each test a home of its own."""
    home = Path.home() / "knowledge"
    assert home != Path(pwd.getpwuid(os.getuid()).pw_dir) / "knowledge"
    shutil.move(root, home)
    # Expanded when the module was imported, so with the home of that moment.
    monkeypatch.setattr("athenaeum.librarian.DEFAULT_KNOWLEDGE_ROOT", home)
    note = home / "raw" / "claude-session" / "20260410T120000Z-aaaaaa01.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("waits\n", encoding="utf-8")
    _commit(home)
    assert main(["reindex", "--full", "--path", str(home)]) == 0
    return home


@pytest.mark.parametrize("by", [_by_repair, _by_reconcile, _by_drain, _by_run, _by_ingest])
def test_a_command_on_the_default_folder_is_covered(
    default_root: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    by: Callable[[pytest.MonkeyPatch, Callable[..., None]], list[str]],
) -> None:
    """Called without a folder, as people do; each finds the default its own way."""
    marks: list[int] = []

    def change(*_a: object) -> None:
        _write_new(default_root)
        marks.append(len(index_refresh_owed.seen(cache, default_root)))

    assert main(by(monkeypatch, change)) == 0
    assert marks == [1]
    assert _behind(default_root, cache) == 0
    assert not _owed(cache)


def test_dedupe_on_the_default_folder_is_covered(
    default_root: Path, cache: Path, tmp_path: Path
) -> None:
    same = "linkedin_url: linkedin.com/in/janedoe\n"
    _page(default_root, "aaaa1111", "Jane Doe", "Plays the cello.", same)
    gone = _page(default_root, "bbbb2222", "Jane B. Doe", "Collects stamps.", same)
    _commit(default_root)
    assert main(["reindex", "--path", str(default_root)]) == 0
    report = str(tmp_path / "report.yaml")
    assert main(["dedupe", "persons", "--find", "--out", report]) == 0
    assert main(["dedupe", "persons", "--apply", "--from", report]) == 0
    assert not gone.exists()
    assert _behind(default_root, cache) == 0
    assert not _owed(cache)


def test_a_command_without_a_knowledge_folder_touches_no_index(
    root: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``test-mcp`` writes a note into a folder of its own; the default one is not its."""
    monkeypatch.setattr(_cli_shared, "DEFAULT_KNOWLEDGE_ROOT", root)
    monkeypatch.setattr(search, "reindex_would_change", lambda *a, **k: pytest.fail("index work"))

    def handler(args: Any) -> int:
        _write_new(root)
        return 0

    monkeypatch.setattr(_cmd_query, "cmd_test_mcp", handler)
    assert main(["test-mcp"]) == 0
    assert not _owed(cache)


# ---------------------------------------------------------------------------
# the vector index: updated, never rebuilt
# ---------------------------------------------------------------------------


@pytest.fixture()
def embedded(root: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The names each vector build embeds."""
    pytest.importorskip("chromadb")
    _configure(root, "vector")
    seen: list[list[str]] = []
    real = search.VectorBackend._add_records

    def add(self: Any, collection: Any, records: Any, *args: Any) -> Any:
        records = list(records)
        seen.append([record[0] for record in records])
        return real(self, collection, records, *args)

    monkeypatch.setattr(search.VectorBackend, "_add_records", add)
    return seen


def test_only_the_changed_page_is_embedded(
    root: Path, cache: Path, embedded: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["reindex", "--path", str(root)]) == 0
    embedded.clear()
    _handler(monkeypatch, _write_new)
    assert _ingest(root) == 0
    assert embedded == [["dddd4444-ingrid-solano.md"]]
    assert _behind(root, cache) == 0


def _never_built(root: Path, cache: Path) -> None:
    pass


def _built(root: Path, cache: Path) -> None:
    main(["reindex", "--path", str(root)])


def _other_model(root: Path, cache: Path) -> None:
    main(["reindex", "--path", str(root)])
    manifest = cache / "vector-manifest.json"
    held = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps({**held, "embedding_model": "older"}), encoding="utf-8")


def _unreadable(root: Path, cache: Path) -> None:
    """Nothing says so before the build opens it."""
    main(["reindex", "--path", str(root)])
    for path in (cache / "wiki-vectors").rglob("*"):
        if path.is_file() and path.suffix == ".sqlite3":
            path.write_bytes(b"")


def _unfinished(root: Path, cache: Path) -> None:
    """A full rebuild was killed: its manifest can read as complete over a partial index."""
    main(["reindex", "--path", str(root)])
    index_rebuild_marker.record_attempt_started(cache, reason="r", backend="vector")


@pytest.mark.parametrize("left", [_never_built, _other_model, _unreadable, _unfinished])
def test_an_index_that_needs_a_full_build_does_not_get_one(
    root: Path,
    cache: Path,
    embedded: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    left: Callable[[Path, Path], None],
) -> None:
    left(root, cache)
    embedded.clear()
    _handler(monkeypatch, _write_new)
    capsys.readouterr()
    assert _ingest(root) == 0
    assert embedded == []
    assert "left the vector index behind" in capsys.readouterr().err
    # Names and words are current all the same.
    assert "dddd4444-ingrid-solano.md" in (
        search._load_manifest(cache / "fts5-manifest.json") or {}
    ).get("hashes", {})
    # `reindex` owns the rest; no idle tick tries again.
    assert not _owed(cache)


def test_past_the_limit_nothing_is_embedded_and_doctor_says_so(
    root: Path,
    cache: Path,
    embedded: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A backfill over the wiki, which also removed a page."""
    for n in range(4):
        _page(root, f"ffff000{n}", f"Person {n}", "Keeps goats.")
    assert main(["reindex", "--path", str(root)]) == 0
    monkeypatch.setattr(search, "ONLY_UPDATE_PAGES", 1)
    embedded.clear()

    def backfill(path: Path) -> None:
        _append(path)
        _files(path).append("cccc3333-quentin-abara.md", b"\nAlso plays chess.\n")
        _files(path).delete("ffff0000-person-0.md")

    _handler(monkeypatch, backfill)
    assert _ingest(root) == 0
    assert embedded == []
    assert "2 pages wait to be embedded" in capsys.readouterr().err
    collection = search.VectorBackend()._open_collection(cache)
    assert collection is not None
    names = set(collection.get(include=[])["ids"])
    assert "ffff0000-person-0.md" not in names and "aaaa1111-jane-doe.md" in names

    row = doctor.check_index_rebuild(cache)
    assert row.status == "warn" and "2 pages wait" in row.detail
    # The page may come back as it was: the index must not think it still holds it.
    _page(root, "ffff0000", "Person 0", "Keeps goats.")
    assert main(["reindex", "--path", str(root)]) == 0
    assert "ffff0000-person-0.md" in embedded[-1]
    assert _behind(root, cache) == 0
    assert doctor.check_index_rebuild(cache).status == "ok"


def test_the_limit_is_two_hundred_pages() -> None:
    """Whatever the size of the wiki: about a minute at the end of a command."""
    assert search.ONLY_UPDATE_PAGES == 200


def _only_fts5_behind(root: Path, cache: Path) -> None:
    main(["reindex", "--path", str(root)])
    _page(root, "eeee5555", "Tomas Verga", "Repairs clocks.")
    main(["reindex", "--path", str(root)])
    manifest = cache / "fts5-manifest.json"
    held = json.loads(manifest.read_text(encoding="utf-8"))
    held["hashes"].pop("eeee5555-tomas-verga.md")
    held["stats"].pop("eeee5555-tomas-verga.md")
    manifest.write_text(json.dumps(held), encoding="utf-8")


@pytest.mark.parametrize("left", [_only_fts5_behind, _never_built, _built])
def test_an_fts5_refresh_waits_ten_seconds_and_its_failure_stays_owed(
    root: Path,
    cache: Path,
    embedded: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    left: Callable[[Path, Path], None],
) -> None:
    left(root, cache)
    waits: list[float | None] = []

    def fails(*_a: object, lock_wait: float | None = None, **_k: object) -> int:
        waits.append(lock_wait)
        raise OSError("disk full")

    if left is _only_fts5_behind:
        _mark_of_a_dead_command(cache, root, monkeypatch)
    else:
        _handler(monkeypatch, _write_new)
    with monkeypatch.context() as patched:
        patched.setattr(search, "build_fts5_index", fails)
        assert _ingest(root, "--if-triggered") == 0
    assert waits == [10.0]
    assert _owed(cache)


def test_the_fts5_lock_is_free_while_a_page_is_embedded(
    root: Path, cache: Path, embedded: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session start waits one second for that lock; embedding can take longer."""
    assert main(["reindex", "--path", str(root)]) == 0
    free: list[bool] = []
    real = search.VectorBackend._add_records

    def add(self: Any, collection: Any, records: Any, *args: Any) -> Any:
        with local.try_lock("fts5_build_lock", cache_dir=cache) as taken:
            free.append(taken)
        return real(self, collection, records, *args)

    monkeypatch.setattr(search.VectorBackend, "_add_records", add)
    _handler(monkeypatch, _write_new)
    assert _ingest(root) == 0
    assert free == [True]


def test_a_vector_build_elsewhere_is_not_waited_for_without_end(
    root: Path,
    cache: Path,
    embedded: list[list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["reindex", "--path", str(root)]) == 0
    embedded.clear()
    monkeypatch.setattr(_cli_shared, "INDEX_LOCK_WAIT_SEC", 0.0)
    with monkeypatch.context() as patched:
        _handler(patched, _write_new)
        with search._vector_write_lock(cache):
            assert _ingest(root) == 0
    assert "building the vector index" in capsys.readouterr().err
    assert embedded == []
    assert _ingest(root, "--if-triggered") == 0
    assert embedded == [["dddd4444-ingrid-solano.md"]]


# ---------------------------------------------------------------------------
# the signal
# ---------------------------------------------------------------------------


def test_a_note_written_where_no_store_is_open_is_signalled(tmp_path: Path) -> None:
    with page_changes.recording(lambda: None):
        storage.write_raw_intake(tmp_path / "loose", "zanzibar\n")
        assert page_changes.pending()


def test_the_signal_fires_once_until_it_is_settled() -> None:
    told: list[int] = []
    page_changes.note("page.md")  # outside a command: nobody is told
    with page_changes.recording(lambda: told.append(1)):
        for name in ("_index.md", ".page.md.tmp", "page.json", "sub/_queue.md"):
            page_changes.note(name)
        assert not page_changes.pending() and not told
        page_changes.note("sub/page.md")
        page_changes.note("page.md")
        assert page_changes.pending() and len(told) == 1
        page_changes.settled()
        page_changes.note("page.md")
        assert len(told) == 2
    assert not page_changes.pending()
