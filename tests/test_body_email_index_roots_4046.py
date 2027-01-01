# SPDX-License-Identifier: Apache-2.0
"""The body-address index is one file per knowledge root (athenaeum#4046)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import _cmd_index, librarian, registry
from athenaeum._cmd_index import cmd_registry
from athenaeum.cli import main
from athenaeum.registry import body_email_index_state, lookup_body_email
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import AccessDenied, facade_for, local

ADDRESS = "shared@example.org"


def _root(tmp_path: Path, name: str, uid: str) -> Path:
    wiki = tmp_path / name / "wiki"
    wiki.mkdir(parents=True)
    (wiki / f"{uid}-page.md").write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: person\n---\n\nWrite to {ADDRESS}.\n",
        encoding="utf-8",
    )
    return tmp_path / name


def _build(root: Path) -> None:
    assert cmd_registry(argparse.Namespace(path=root, out=None, stdout=False)) == 0


def _lookup(root: Path, **kwargs: Any) -> list[str]:
    return lookup_body_email(facade_for(root), ADDRESS, **kwargs)


def _old_file(body: str = '{"version": 1, "addresses": {}}') -> Path:
    path = local.state("body_email_index_unkeyed").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize("order", [("one", "two"), ("two", "one")])
def test_each_root_finds_its_own_page_whatever_the_build_order(
    tmp_path: Path, order: tuple[str, str]
) -> None:
    roots = {"one": _root(tmp_path, "one", "aaaa0001"), "two": _root(tmp_path, "two", "bbbb0002")}
    for name in order:
        _build(roots[name])
    assert _lookup(roots["one"]) == ["aaaa0001"]
    assert _lookup(roots["two"]) == ["bbbb0002"]


def test_a_symlinked_spelling_of_the_root_reads_the_same_index(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _build(root)
    link = tmp_path / "linked"
    link.symlink_to(root)
    assert _lookup(link) == ["aaaa0001"]


def test_an_upgraded_machine_rebuilds_and_leaves_the_old_file(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    other = json.dumps({"version": 1, "addresses": {"not": [["cccc0003", "x.md"]]}})
    old = _old_file(other)
    assert _lookup(root) == ["aaaa0001"]
    assert body_email_index_state(root / "wiki").get() is not None
    assert old.read_text(encoding="utf-8") == other


def test_without_any_index_file_nothing_is_built(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    assert _lookup(root) == []
    assert body_email_index_state(root / "wiki").get() is None


def test_a_caller_other_than_the_owner_does_not_save_the_rebuild(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    with acting_as(RequestContext.system("serve")):
        assert _lookup(root) == ["aaaa0001"]
    assert body_email_index_state(root / "wiki").get() is None


def test_a_rebuild_that_cannot_be_saved_still_answers_once_for_a_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()

    def refuse(*args: object, **kwargs: object) -> None:
        raise OSError("read-only cache")

    monkeypatch.setattr(local.State, "put", refuse)
    window: dict[str, Any] = {}
    assert _lookup(root, sidecar_cache=window) == ["aaaa0001"]
    assert window["addresses"]


def test_two_roots_with_the_same_folder_name_keep_their_own_index(tmp_path: Path) -> None:
    one = _root(tmp_path / "a", "kb", "aaaa0001")
    two = _root(tmp_path / "b", "kb", "bbbb0002")
    _build(one)
    _build(two)
    assert (_lookup(one), _lookup(two)) == (["aaaa0001"], ["bbbb0002"])


def test_registry_empties_the_old_file_and_it_still_marks_the_upgrade(tmp_path: Path) -> None:
    one = _root(tmp_path, "one", "aaaa0001")
    two = _root(tmp_path, "two", "bbbb0002")
    old = _old_file('{"version": 1, "addresses": {"h": [["cccc0003", "gone.md"]]}}')
    _build(one)
    assert json.loads(old.read_text(encoding="utf-8"))["addresses"] == {}
    assert _lookup(two) == ["bbbb0002"]


def test_registry_makes_no_old_file_where_there_was_none(tmp_path: Path) -> None:
    _build(_root(tmp_path, "one", "aaaa0001"))
    assert not local.state("body_email_index_unkeyed").path.exists()


@pytest.mark.parametrize("name", ["hook", "librarian", "scheduled"])
def test_the_routines_that_see_the_whole_wiki_save_the_rebuild(tmp_path: Path, name: str) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    with acting_as(RequestContext.system(name)):
        assert _lookup(root) == ["aaaa0001"]
    assert body_email_index_state(root / "wiki").get() is not None


def test_a_refusal_during_a_rebuild_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()

    def refuse(*args: object) -> dict[str, Any]:
        raise AccessDenied("list", "wiki", "no listing")

    monkeypatch.setattr(registry, "build_body_email_index", refuse)
    with pytest.raises(AccessDenied):
        _lookup(root)


def _upgraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An upgraded machine's root, with the compile itself stubbed out."""
    root = _root(tmp_path, "one", "aaaa0001")
    (root / "raw").mkdir()
    _old_file()
    monkeypatch.setattr(librarian, "run", lambda *a, **k: 0)
    done = SimpleNamespace(
        exit_code=0,
        file_outcomes=[],
        poll_only=False,
        did_work=False,
        takeable=False,
        without_queue=None,
        summary=lambda: {"command": "ingest"},
    )
    monkeypatch.setattr(librarian, "ingest", lambda *a, **k: done)
    return root


def _command(root: Path, *command: str) -> int:
    flag = "--knowledge-root" if command[0] == "run" else "--path"
    return main([*command, flag, str(root)])


@pytest.mark.parametrize("command", ["run", "ingest"])
def test_a_run_builds_the_index_of_an_upgraded_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    assert _command(root, command) == 0
    assert body_email_index_state(root / "wiki").get() is not None
    assert not registry.body_email_retry_state(root / "wiki").path.exists()


@pytest.mark.parametrize(
    "command",
    [
        ["run", "--dry-run"],
        ["ingest", "--dry-run"],
        ["ingest", "--evaluate-only"],
        ["ingest", "--if-triggered"],  # no trigger fired
    ],
    ids=" ".join,
)
def test_nothing_is_built_unless_a_run_compiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    if "--if-triggered" in command:
        quiet = SimpleNamespace(fired=False, reason="none")
        monkeypatch.setattr(_cmd_index, "_evaluate_ingest_trigger", lambda *a: (quiet, None, None))
    _command(root, *command)  # --evaluate-only exits by what it found
    assert not body_email_index_state(root / "wiki").path.exists()


#: Page text that must cost one page, not the build.
_UNUSABLE = {
    "list": b"---\n- a\n- b\n---\n\nbody\n",
    "scalar": b"---\njust words\n---\n\nbody\n",
    "null": b"---\nnull\n---\n\nbody\n",
    "bad-date": b"---\nwhen: 2020-13-45\n---\n\nbody\n",
    "deep": b"---\nx: " + b"[" * 5000 + b"]" * 5000 + b"\n---\n\nbody\n",
    "not-utf8": b"---\nuid: \xff\n---\n",
}


@pytest.mark.parametrize("shape", _UNUSABLE)
def test_a_page_of_the_wrong_shape_is_left_out(tmp_path: Path, shape: str) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    (root / "wiki" / "odd.md").write_bytes(_UNUSABLE[shape])
    _old_file()
    assert _lookup(root) == ["aaaa0001"]
    _build(root)
    assert _lookup(root) == ["aaaa0001"]


@pytest.mark.parametrize("command", ["run", "ingest"])
def test_a_failing_build_does_not_fail_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    command: str,
) -> None:
    root = _upgraded(tmp_path, monkeypatch)

    def broken(*args: object) -> dict[str, Any]:
        raise RuntimeError("injected")

    monkeypatch.setattr(registry, "build_body_email_index", broken)
    assert _command(root, command) == 0
    assert [m for m in caplog.messages if "was not built" in m]


def test_an_invalid_storage_config_is_still_reported_as_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    (root / "athenaeum.yaml").write_text(
        "storage:\n  backend: no-such-backend\n", encoding="utf-8"
    )
    assert _command(root, "ingest", "--if-triggered") == 1
    assert '"exit_code": 1' in capsys.readouterr().out


def test_an_index_that_cannot_be_saved_is_tried_again_after_a_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    builds: list[int] = []
    real_build, real_put = registry.build_body_email_index, local.State.put

    def counted(*args: Any) -> dict[str, Any]:
        builds.append(1)
        return real_build(*args)

    def refuse_the_index(self: local.State, value: Any, **kwargs: Any) -> Any:
        if self.path == body_email_index_state(root / "wiki").path:
            raise OSError("no room")
        return real_put(self, value, **kwargs)

    monkeypatch.setattr(registry, "build_body_email_index", counted)
    monkeypatch.setattr(local.State, "put", refuse_the_index)
    for _ in range(3):
        _command(root, "run")
    assert len(builds) == 1
    day = registry._RETRY_AFTER_SECONDS
    later = registry.now_epoch() + day + 1
    monkeypatch.setattr(registry, "now_epoch", lambda: later)
    _command(root, "run")
    assert len(builds) == 2
    monkeypatch.setattr(local.State, "put", real_put)
    _build(root)
    assert not registry.body_email_retry_state(root / "wiki").path.exists()


def test_a_build_with_a_refused_page_is_not_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    real = registry._top_level_pages

    def refusing(store: Any, refused: list[str] | None = None) -> list[tuple[str, str]]:
        assert refused is not None
        refused.append("aaaa0001-page.md")
        return []

    monkeypatch.setattr(registry, "_top_level_pages", refusing)
    with acting_as(RequestContext.system("librarian")):
        assert _lookup(root) == []
    assert not body_email_index_state(root / "wiki").path.exists()
    monkeypatch.setattr(registry, "_top_level_pages", real)


@pytest.mark.parametrize("refusal", [AccessDenied("read", "wiki", "no"), local.LocalRefusal])
def test_a_refused_read_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refusal) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    error = refusal if isinstance(refusal, Exception) else refusal("no")
    view = registry.dir_view(facade_for(root).directory("wiki"))

    def refuse(name: str) -> bytes:
        raise error

    monkeypatch.setattr(type(view.files), "read", lambda self, name: refuse(name))
    refused: list[str] = []
    assert registry._top_level_pages(facade_for(root), refused) == []
    assert refused == ["aaaa0001-page.md"]


@pytest.mark.parametrize("damaged", ["not json", "[]", '{"addresses": []}'])
def test_a_damaged_index_of_this_root_is_rebuilt(tmp_path: Path, damaged: str) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _build(root)
    body_email_index_state(root / "wiki").path.write_text(damaged, encoding="utf-8")
    assert _lookup(root) == ["aaaa0001"]
    assert json.loads(body_email_index_state(root / "wiki").path.read_text())["addresses"]


@pytest.mark.parametrize("what", ["mode-000", "directory"])
def test_an_unreadable_file_of_the_index_fails_no_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    for state in (body_email_index_state, registry.body_email_retry_state):
        path = state(root / "wiki").path
        path.parent.mkdir(parents=True, exist_ok=True)
        if what == "directory":
            path.mkdir()
        else:
            path.write_text("{}", encoding="utf-8")
            path.chmod(0)
    assert _command(root, "ingest") == 0
    assert _command(root, "run") == 0


def test_a_failing_look_at_the_index_fails_no_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _upgraded(tmp_path, monkeypatch)

    def broken(wiki: Path) -> bool:
        raise RuntimeError("injected")

    monkeypatch.setattr(registry, "body_email_index_needs_build", broken)
    assert _command(root, "ingest") == 0
    assert [m for m in caplog.messages if "was not built" in m]


@pytest.mark.parametrize("at", ["1e400", "NaN", "99999999999", '"soon"', "-1e400"])
def test_a_retry_time_that_cannot_be_right_holds_nothing_back(tmp_path: Path, at: str) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    path = registry.body_email_retry_state(root / "wiki").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'{{"at": {at}}}', encoding="utf-8")
    assert registry.body_email_index_needs_build(root / "wiki")


def test_a_damaged_retry_file_holds_nothing_back(tmp_path: Path) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    _old_file()
    path = registry.body_email_retry_state(root / "wiki").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json", encoding="utf-8")
    assert registry.body_email_index_needs_build(root / "wiki")


def test_a_tick_rebuilds_a_damaged_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _upgraded(tmp_path, monkeypatch)
    path = body_email_index_state(root / "wiki").path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json", encoding="utf-8")
    assert _command(root, "run") == 0
    assert json.loads(path.read_text(encoding="utf-8"))["addresses"]


def test_a_failed_save_holds_back_only_its_own_root(tmp_path: Path) -> None:
    one = _root(tmp_path, "one", "aaaa0001")
    two = _root(tmp_path, "two", "bbbb0002")
    _old_file()
    retry = registry.body_email_retry_state(one / "wiki")
    retry.put({"at": registry.now_epoch()}, expect=local.ANY)
    assert not registry.body_email_index_needs_build(one / "wiki")
    assert registry.body_email_index_needs_build(two / "wiki")


def test_registry_with_a_refused_page_keeps_the_index_but_not_the_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, "one", "aaaa0001")
    other = root / "wiki" / "bbbb0002-page.md"
    other.write_text(
        "---\nuid: bbbb0002\ntype: person\n---\n\nsecond@example.org\n", encoding="utf-8"
    )
    _build(root)
    other.unlink()
    real = registry._top_level_pages

    def refusing(store: Any, refused: list[str] | None = None) -> list[tuple[str, str]]:
        if refused is None:
            return real(store)
        refused.append("aaaa0001-page.md")
        return []

    monkeypatch.setattr(registry, "_top_level_pages", refusing)
    capsys.readouterr()
    _build(root)
    err = capsys.readouterr().err
    assert "aaaa0001-page.md" in err and "1 address(es) remain" in err
    text = body_email_index_state(root / "wiki").path.read_text(encoding="utf-8")
    assert "aaaa0001" in text and "bbbb0002" not in text
