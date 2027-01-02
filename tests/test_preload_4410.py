# SPDX-License-Identifier: Apache-2.0
"""A long-lived process loads its whole package early, out of an update's reach (athenaeum#4410)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum import _cmd_index, _cmd_run, librarian, preload
from athenaeum.cli import main
from tests.environ_support import child_environ
from tests.test_4242_answers_get_applied import _root
from tests.test_ingest_answers_pass_4184 import _block, _pending
from tests.test_uid_lookup_reparse import _command_root

SRC = Path(__file__).resolve().parent.parent / "src"


def _python(
    script: str, src: Path, tmp_path: Path, *args: str, bytecode: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run *script* in a new process that takes athenaeum from *src*."""
    env = child_environ({
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("ATHENAEUM_", "PYTHON", "HF_", "TRANSFORMERS_"))
    })
    env |= {"PYTHONPATH": str(src), "HOME": str(tmp_path / "home")}
    env["ATHENAEUM_CACHE_DIR"] = str(tmp_path / "cache")
    if not bytecode:
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    (tmp_path / "home").mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script), *args],
        capture_output=True,
        text=True,
        check=False,
        env=child_environ(env),
        cwd=tmp_path,
        timeout=300,
    )


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    """A folder that holds a copy of the package, without compiled files."""
    folder = tmp_path / "installed"
    shutil.copytree(
        SRC / "athenaeum",
        folder / "athenaeum",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return folder


# ``athenaeum.init_knowledge_dir`` is imported from ``athenaeum.init`` when first
# asked for, as the package root does for every public name.
_UPDATED_UNDER_IT = """
    import importlib.util, sys
    from pathlib import Path

    import athenaeum
    import athenaeum.librarian

    victim = Path(athenaeum.__file__).with_name("init.py")
    assert victim.is_relative_to(Path(sys.argv[1]).resolve()), victim
    assert "athenaeum.init" not in sys.modules
    if sys.argv[2] == "preload":
        from athenaeum.preload import load_own_modules
        load_own_modules()
    victim.write_text("raise RuntimeError('the new version was loaded')\\n")
    # The .pyc of the old source, if there is one, no longer matches: Python compares
    # the size and time of the source, and the size differs.
    print("compiled:", Path(importlib.util.cache_from_source(str(victim))).exists())
    print("got", athenaeum.init_knowledge_dir.__name__)
"""


@pytest.mark.parametrize("bytecode", [False, True], ids=["no-pyc", "pyc"])
def test_a_module_replaced_after_the_load_is_not_read(
    copy: Path, tmp_path: Path, bytecode: bool
) -> None:
    done = _python(_UPDATED_UNDER_IT, copy, tmp_path, str(copy), "preload", bytecode=bytecode)

    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [f"compiled: {bytecode}", "got init_knowledge_dir"]


@pytest.mark.parametrize("compiled", [False, True], ids=["no-pyc", "pyc"])
def test_without_the_load_the_replaced_module_is_read(
    copy: Path, tmp_path: Path, compiled: bool
) -> None:
    """The control: the same script fails, also with a compiled copy of the old module."""
    if compiled:
        warm = _python("import athenaeum.init", copy, tmp_path, bytecode=True)
        assert warm.returncode == 0, warm.stderr

    done = _python(_UPDATED_UNDER_IT, copy, tmp_path, str(copy), "late", bytecode=compiled)

    assert done.returncode == 1
    assert done.stdout.splitlines() == [f"compiled: {compiled}"]
    assert done.stderr.rstrip().endswith("RuntimeError: the new version was loaded")


# -- what loading everything does to the process -----------------------------------------


def test_the_load_leaves_the_process_as_it_was(tmp_path: Path) -> None:
    """No module may change the environment, signals, logging, threads or files when imported."""
    script = """
        import json, logging, os, signal, sys, threading
        import athenaeum._cmd_run, athenaeum.librarian
        from athenaeum.preload import load_own_modules

        def state():
            root = logging.getLogger()
            return {
                "env": dict(os.environ),
                "cwd": os.getcwd(),
                "path": list(sys.path),
                "signals": {int(s): repr(signal.getsignal(s)) for s in signal.valid_signals()},
                "logging": [root.level, root.manager.disable, [repr(h) for h in root.handlers]],
                "own loggers": sorted(
                    name for name, log in logging.root.manager.loggerDict.items()
                    if name.startswith("athenaeum") and isinstance(log, logging.Logger)
                    and (log.handlers or log.level or not log.propagate)
                ),
                "threads": [t.name for t in threading.enumerate()],
                "hooks": [repr(sys.excepthook), repr(threading.excepthook)],
            }

        acts, armed = [], True
        def watch(event, args):
            if not armed:
                return
            if event == "open" and isinstance(args[1], str) and set(args[1]) & set("wax+"):
                acts.append([event, str(args[0])])
            elif event in ("os.mkdir", "os.rename", "os.remove", "subprocess.Popen",
                           "os.posix_spawn", "socket.connect", "socket.bind"):
                acts.append([event, str(args)])

        before = state()
        sys.addaudithook(watch)
        load_own_modules()
        armed = False
        after = state()
        print(json.dumps({
            "changed": {k: [before[k], after[k]] for k in before if before[k] != after[k]},
            "acts": acts,
            "heavy": sorted({"chromadb", "onnxruntime", "torch"} & set(sys.modules)),
        }))
    """
    done = _python(script, SRC, tmp_path)

    assert done.returncode == 0, done.stderr
    # The one line of output is the script's own: the load, and the exit after it, print
    # nothing. On stdio a server's stdout belongs to the protocol.
    assert done.stderr == ""
    (line,) = done.stdout.splitlines()
    assert json.loads(line) == {"changed": {}, "acts": [], "heavy": []}
    assert list((tmp_path / "home").iterdir()) == []
    assert not (tmp_path / "cache").exists()


# -- the commands ------------------------------------------------------------------------

_COMMAND = """
    import pkgutil, sys

    import athenaeum
    from athenaeum import librarian
    from athenaeum.cli import main

    def first_phase(*_args, **_kwargs):
        names = {m.name for m in pkgutil.walk_packages(athenaeum.__path__, "athenaeum.")}
        print("not loaded:", sorted(names - set(sys.modules)))
        return 0

    librarian.run = first_phase
    raise SystemExit(main(sys.argv[1:]))
"""


@pytest.mark.parametrize("command", ["run", "ingest"])
def test_a_module_that_cannot_be_imported_is_logged_and_the_command_goes_on(
    copy: Path, tmp_path: Path, command: str
) -> None:
    root, _wiki = _root(tmp_path)
    (root / "raw" / "sessions").mkdir(parents=True, exist_ok=True)
    (root / "raw" / "sessions" / "new.md").write_text("a note\n", encoding="utf-8")
    (copy / "athenaeum" / "init.py").write_text("raise RuntimeError('broken')\n", "utf-8")
    where = "--knowledge-root" if command == "run" else "--path"

    done = _python(_COMMAND, copy, tmp_path, command, where, str(root), "--verbose")

    assert done.returncode == 0, done.stderr
    # Everything else was there when the first phase began. The two scripts are no modules.
    scripts = ["athenaeum.__main__", "athenaeum._yesno_worker"]
    assert f"not loaded: {[*scripts, 'athenaeum.init']}" in done.stdout.splitlines()
    (logged,) = [x for x in done.stderr.splitlines() if "could not load athenaeum." in x]
    assert "DEBUG" in logged
    assert "athenaeum.init" in logged
    assert "RuntimeError: broken" in done.stderr


@pytest.fixture
def steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What a command did, in order. Nothing is loaded and nothing compiled."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    done: list[str] = []

    def _run(*_args: Any, **_kwargs: Any) -> int:
        done.append("compile")
        return 0

    monkeypatch.setattr(preload, "load_own_modules", lambda: done.append("load"))
    monkeypatch.setattr(librarian, "run", _run)
    for module in (_cmd_run, _cmd_index):
        real = module._acquire_or_exit

        def _acquire(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
            done.append("lock")
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, "_acquire_or_exit", _acquire)
    return done


def _note(root: Path, text: str = "a note\n") -> Path:
    path = root / "raw" / "sessions" / "new.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_run_loads_before_it_waits_for_the_lock(tmp_path: Path, steps: list[str]) -> None:
    root, _wiki = _root(tmp_path)

    assert main(["run", "--knowledge-root", str(root)]) == 0
    assert steps == ["load", "lock", "compile"]

    steps.clear()
    assert main(["run", "--knowledge-root", str(root), "--dry-run"]) == 0
    assert steps == ["load", "compile"]


def test_ingest_loads_only_when_it_compiles(tmp_path: Path, steps: list[str]) -> None:
    root, _wiki = _root(tmp_path)
    note = _note(root)
    ingest = ["ingest", "--path", str(root)]

    assert main([*ingest, "--dry-run"]) == 0
    assert steps == []
    assert main(ingest) == 0
    assert steps == ["lock", "load", "compile"]

    # The compile takes the notes away, as a real one does; then there is nothing to do.
    for path in note.parent.glob("*.md"):
        path.unlink()
    steps.clear()
    assert main(ingest) == 0
    assert steps == ["lock"]
    steps.clear()
    assert main([*ingest, "--if-triggered"]) == 0
    assert "load" not in steps

    note = _note(root, "another note\n")
    steps.clear()
    assert main([*ingest, "--raw", str(note)]) == 0
    assert steps == ["lock", "load", "compile"]


def test_ingest_loads_before_it_applies_answers(
    tmp_path: Path, steps: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import _cmd_pending

    root, wiki = _root(tmp_path)
    assert main(["ingest", "--path", str(root), "--full"]) == 0
    _pending(wiki, [_block(1, {"uid": "p1"}, answer="reject")])
    real = _cmd_pending.run_answer_pass

    def _pass(*args: Any, **kwargs: Any) -> Any:
        steps.append("answers")
        return real(*args, **kwargs)

    monkeypatch.setattr(_cmd_pending, "run_answer_pass", _pass)
    steps.clear()

    assert main(["ingest", "--path", str(root), "--if-triggered"]) == 0
    assert steps[:3] == ["lock", "load", "answers"]


def test_serve_answers_while_the_load_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fastmcp

    release = threading.Event()
    answered: list[tuple[Any, bool]] = []
    monkeypatch.setattr(preload, "load_own_modules", lambda: release.wait(60))

    async def _ask(server: Any) -> Any:
        async with fastmcp.Client(server) as client:
            return await client.call_tool("list_pending_questions", {})

    def _run(self: Any, *_args: Any, **_kwargs: Any) -> None:
        (loading,) = [t for t in threading.enumerate() if t.name == preload.LOAD_THREAD_NAME]
        assert loading.daemon
        try:
            answered.append((asyncio.run(_ask(self)), loading.is_alive()))
        finally:
            release.set()
            loading.join(30)

    monkeypatch.setattr(fastmcp.FastMCP, "run", _run)

    root = _command_root(tmp_path)
    serve = ["serve", "--path", str(root), "--cache-dir", str(tmp_path / "cache")]
    assert main([*serve, "--transport", "http"]) == 0

    ((answer, still_loading),) = answered
    assert not answer.is_error
    assert still_loading


def test_a_stdio_server_does_not_load_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client starts one per session, so the memory would be paid many times."""
    import fastmcp

    served: list[bool] = []
    monkeypatch.setattr(preload, "start_loading", lambda: pytest.fail("loaded on stdio"))
    monkeypatch.setattr(fastmcp.FastMCP, "run", lambda *_a, **_k: served.append(True))

    root = _command_root(tmp_path)
    assert main(["serve", "--path", str(root), "--cache-dir", str(tmp_path / "cache")]) == 0
    assert served == [True]


@pytest.mark.parametrize("command", [["recall", "anything"], ["status"]], ids=["recall", "status"])
def test_a_command_that_only_reads_loads_nothing_extra(tmp_path: Path, command: list[str]) -> None:
    script = """
        import sys
        from athenaeum.cli import main
        try:
            code = main(sys.argv[1:])
        except SystemExit as exc:
            code = exc.code
        print("exit", code)
        print("loaded", sorted({"athenaeum.preload", "athenaeum.batch"} & set(sys.modules)))
    """
    root = _command_root(tmp_path)

    done = _python(script, SRC, tmp_path, *command, "--path", str(root))

    assert done.stdout.splitlines()[-2:] == ["exit 0", "loaded []"], done.stderr
