# SPDX-License-Identifier: Apache-2.0
"""A raw intake folder outside ``<knowledge-root>/raw`` is refused (athenaeum#3919).

A store owns its raw intake as it owns its wiki (athenaeum#3646 for ``--wiki-root``;
operator rulings of 2026-12-15 on athenaeum#3919). The raw folder must be
``<knowledge-root>/raw`` or a folder inside it: the wiki, the knowledge root itself,
anything else in the store and anything outside it are refused.

- ``run`` and ``drain`` exit 1 on such a ``--raw-root`` before any config read, lock
  or write, and write nothing.
- ``serve`` and the Claude Code ``rebuild`` worker apply the same rule, with the same
  message, to ``KNOWLEDGE_RAW_PATH``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from athenaeum import claude_code_lifecycle as lc
from athenaeum._cli_shared import RawRootOutsideStore, _refuse_external_raw_root, raw_root_refusal
from athenaeum.cli import main

_MESSAGE = "A store owns its raw intake"
_COMMANDS = ["run", "drain"]


def _cache(tmp_path: Path) -> Path:
    return tmp_path.with_name(tmp_path.name + "-cache")


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(_cache(tmp_path)))
    monkeypatch.delenv("KNOWLEDGE_RAW_PATH", raising=False)
    monkeypatch.delenv("KNOWLEDGE_WIKI_PATH", raising=False)


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A knowledge root with its own raw folder, plus a raw folder outside it."""
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "raw" / "sub").mkdir(parents=True)
    outside = tmp_path / "elsewhere" / "raw"
    outside.mkdir(parents=True)
    return root, root / "raw", outside


def _snapshot(*dirs: Path) -> list[tuple[str, ...]]:
    return [tuple(sorted(os.listdir(d))) if d.exists() else () for d in dirs]


def _argv(command: str, root: Path, raw: Path) -> list[str]:
    if command == "run":
        return ["run", "--dry-run", "--knowledge-root", str(root), "--raw-root", str(raw)]
    assert command == "drain"
    return ["drain", "--max-usd", "1", "--knowledge-root", str(root), "--raw-root", str(raw)]


def _refused_places(root: Path, outside: Path) -> dict[str, Path]:
    return {"outside": outside, "wiki": root / "wiki", "root": root}


@pytest.mark.parametrize("command", _COMMANDS)
@pytest.mark.parametrize("where", ["outside", "wiki", "root"])
def test_raw_root_not_under_raw_is_refused(
    command: str, where: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, raw, outside = _layout(tmp_path)
    given = _refused_places(root, outside)[where]
    cache = _cache(tmp_path)
    before = _snapshot(root, raw, root / "wiki", outside, tmp_path, cache)

    rc = main(_argv(command, root, given))

    err = capsys.readouterr().err
    assert rc == 1
    assert _MESSAGE in err
    assert str(given.resolve()) in err
    assert str((root / "raw").resolve()) in err
    assert _snapshot(root, raw, root / "wiki", outside, tmp_path, cache) == before


@pytest.mark.parametrize("command", _COMMANDS)
def test_raw_root_inside_knowledge_root_is_not_refused(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, raw, _outside = _layout(tmp_path)

    main(_argv(command, root, raw))

    assert _MESSAGE not in capsys.readouterr().err


def test_run_refuses_before_any_config_read_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The refusal comes first: the config reads after it would raise here.

    ``_warn_removed_config_keys`` is the first config read after the refusal, and
    ``refuse_if_undeclared`` the check that follows; both are module attributes, so
    patching them leaves the storage package's lazy names alone.
    """
    import athenaeum._cmd_run as run_mod
    import athenaeum.vault_declaration as vault_mod

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("reached past the --raw-root refusal")

    monkeypatch.setattr(run_mod, "_warn_removed_config_keys", boom)
    monkeypatch.setattr(vault_mod, "refuse_if_undeclared", boom)
    root, _raw, outside = _layout(tmp_path)

    assert main(_argv("run", root, outside)) == 1
    assert _MESSAGE in capsys.readouterr().err


def test_a_folder_below_raw_is_inside_the_store(tmp_path: Path) -> None:
    """The check itself; what ``run`` then does with ``raw/sub`` is athenaeum#3919 wave 1."""
    root, raw, _outside = _layout(tmp_path)
    assert _refuse_external_raw_root("run", raw / "sub", root) is None
    assert _refuse_external_raw_root("drain", raw / "sub", root) is None
    assert raw_root_refusal("x", raw, root) is None


def test_no_explicit_raw_root_is_never_refused(tmp_path: Path) -> None:
    assert _refuse_external_raw_root("run", None, tmp_path / "nowhere") is None


def test_a_raw_root_linked_out_of_the_store_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A link under ``raw/`` is not a raw root of the store: it resolves elsewhere.

    Such a folder is read through ``storage.intake_roots`` as declared intake instead.
    """
    root, raw, outside = _layout(tmp_path)
    link = raw / "linked"
    link.symlink_to(outside, target_is_directory=True)

    assert _refuse_external_raw_root("run", link, root) == 1
    assert _MESSAGE in capsys.readouterr().err


def test_tilde_is_expanded_on_both_sides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "knowledge" / "raw").mkdir(parents=True)
    assert _refuse_external_raw_root("run", Path("~/knowledge/raw"), Path("~/knowledge")) is None


def test_symlink_loop_raw_root_gets_a_clean_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root, raw, _outside = _layout(tmp_path)
    loop = raw / "loop"
    loop.symlink_to(loop)

    assert _refuse_external_raw_root("drain", loop, root) == 1
    assert _MESSAGE in capsys.readouterr().err


# -- KNOWLEDGE_RAW_PATH: the same rule at every reader ----------------------------------


def _fake_server(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    import athenaeum.mcp_server as mcp_mod

    captured: dict[str, object] = {}

    class _FakeServer:
        def run(self) -> None:
            raise KeyboardInterrupt

    def _fake_create_server(**kwargs: object) -> _FakeServer:
        captured.update(kwargs)
        return _FakeServer()

    monkeypatch.setattr(mcp_mod, "create_server", _fake_create_server)
    return captured


@pytest.mark.parametrize("where", ["outside", "wiki", "root"])
def test_serve_refuses_a_knowledge_raw_path_not_under_raw(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, _raw, outside = _layout(tmp_path)
    given = _refused_places(root, outside)[where]
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(given))
    captured = _fake_server(monkeypatch)

    assert main(["serve", "--path", str(root)]) == 1

    err = capsys.readouterr().err
    assert _MESSAGE in err
    assert "`serve` KNOWLEDGE_RAW_PATH" in err
    assert captured == {}


def test_serve_refuses_a_knowledge_raw_path_below_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``serve`` files into its store's ``raw/`` only (athenaeum#3919)."""
    root, raw, _outside = _layout(tmp_path)
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(raw / "sub"))
    captured = _fake_server(monkeypatch)

    assert main(["serve", "--path", str(root)]) == 1

    assert "[storage] cannot serve" in capsys.readouterr().err
    assert captured == {}


@pytest.mark.parametrize("where", ["outside", "wiki", "root"])
def test_rebuild_refuses_a_knowledge_raw_path_not_under_raw(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    open_test_store,
) -> None:
    root, _raw, outside = _layout(tmp_path)
    given = _refused_places(root, outside)[where]
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(given))
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    opts: dict[str, Any] = {"force": False, "session": "", "references_session": ""}

    with pytest.raises(RawRootOutsideStore, match=_MESSAGE):
        lc.Rebuild(store=open_test_store(root), cache_dir=_cache(tmp_path), **opts)

    assert lc.main(["rebuild"]) == 1
    err = capsys.readouterr().err
    assert _MESSAGE in err
    assert "`rebuild` KNOWLEDGE_RAW_PATH" in err
    # The worker runs detached with its output discarded: the log carries the refusal.
    log = (lc._cache_path("rebuild_log", _cache(tmp_path))).read_text(encoding="utf-8")
    assert "rebuild: REFUSED:" in log
    assert _MESSAGE in log


@pytest.mark.parametrize("where", ["outside", "wiki", "root"])
def test_session_start_surfaces_the_rebuild_refusal_and_starts_no_build(
    where: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SessionStart's stderr reaches the user; the detached rebuild's does not."""
    root, _raw, outside = _layout(tmp_path)
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(_refused_places(root, outside)[where]))
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    spawned: list[tuple[str, ...]] = []
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: spawned.append(a))

    assert lc.main(["index-check"]) == 0

    err = capsys.readouterr().err
    assert "[Knowledge] error:" in err
    assert _MESSAGE in err
    assert "building in background" not in err
    assert spawned == []


def test_session_start_without_the_variable_says_nothing_about_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, raw, _outside = _layout(tmp_path)
    monkeypatch.setenv("KNOWLEDGE_ROOT", str(root))
    monkeypatch.setattr(lc, "spawn_rebuild", lambda *a: None)
    assert lc.raw_path_refusal() is None
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(raw / "sub"))
    assert lc.raw_path_refusal() is None

    assert lc.main(["index-check"]) == 0
    assert _MESSAGE not in capsys.readouterr().err


def test_rebuild_accepts_a_knowledge_raw_path_inside_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
) -> None:
    root, raw, _outside = _layout(tmp_path)
    monkeypatch.setenv("KNOWLEDGE_RAW_PATH", str(raw / "sub"))
    opts: dict[str, Any] = {"force": False, "session": "", "references_session": ""}

    run = lc.Rebuild(store=open_test_store(root), cache_dir=_cache(tmp_path), **opts)

    assert run.raw_root == raw / "sub"
