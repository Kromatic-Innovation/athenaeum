# SPDX-License-Identifier: Apache-2.0
"""Read-only and curation commands hand their readers a store, not a path (athenaeum#3919).

``fold-lint``, ``uid-collision-lint``, ``registry``, ``claims --find``,
``audit --stale``, ``dedupe persons --find`` and ``dedupe wiki-pages`` each turned
the knowledge root they held into a folder and passed that to a converted reader.
Each now passes the root's store. These tests record the argument each command hands its reader.

With an invalid storage configuration a read-only command still hands the path, as it
did before (``_cli_shared.read_store``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.storage import StorageFacade
from tests.store_support import root_store

#: command argv -> the readers it calls, by dotted name, and the wiki-or-root it hands
_READERS: dict[str, tuple[list[str], list[str]]] = {
    "fold-lint": (["fold-lint"], ["athenaeum._cmd_fold_lint.scan_fold_graph"]),
    "uid-collision-lint": (
        ["uid-collision-lint"],
        ["athenaeum._cmd_uid_collision_lint.scan_uid_collisions"],
    ),
    "registry --stdout": (["registry", "--stdout"], ["athenaeum.registry.build_registry"]),
    "registry": (
        ["registry"],
        ["athenaeum.registry.build_registry", "athenaeum.registry.build_body_email_index"],
    ),
    "claims --find": (
        ["claims", "--find"],
        ["athenaeum.recurring_claims.extract_claim_occurrences"],
    ),
    "audit --stale": (["audit", "--stale"], ["athenaeum._cmd_audit._cmd_audit_stale"]),
    "dedupe wiki-pages --dry-run": (
        ["dedupe", "wiki-pages", "--dry-run"],
        ["athenaeum.wiki_dedupe.propose_wiki_page_merges"],
    ),
}



def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "ada.md").write_text(
        "---\nuid: u-ada\nname: Ada\ntype: person\nemails: [ada@example.com]\n---\n"
        "Ada writes compilers.\n"
    )
    (wiki / "grace.md").write_text(
        "---\nuid: u-grace\nname: Grace\ntype: person\n---\nGrace writes compilers.\n"
    )
    return root


def _record(monkeypatch: pytest.MonkeyPatch, dotted: list[str]) -> list[tuple[str, Any]]:
    """Wrap each reader so the first argument it gets (the store) is recorded."""
    import importlib

    seen: list[tuple[str, Any]] = []
    for name in dotted:
        module_name, attr = name.rsplit(".", 1)
        real = getattr(importlib.import_module(module_name), attr)

        def wrapped(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:
            handed = args[1] if _name.endswith("_cmd_audit_stale") else args[0]
            seen.append((_name, handed))
            return _real(*args, **kwargs)

        monkeypatch.setattr(name, wrapped)
    return seen


@pytest.mark.parametrize("command", sorted(_READERS))
def test_the_command_hands_its_reader_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    argv, readers = _READERS[command]
    root = _root(tmp_path)
    seen = _record(monkeypatch, readers)
    assert main([*argv, "--path", str(root)]) in (0, 2)
    assert sorted({name for name, _ in seen}) == sorted(readers)
    for name, handed in seen:
        assert isinstance(handed, StorageFacade), (name, handed)
        assert Path(handed._knowledge_root) == root.resolve(), name


def _record_kwargs(monkeypatch: pytest.MonkeyPatch, dotted: str) -> list[dict[str, Any]]:
    """Wrap *dotted* so each call's keyword arguments are recorded."""
    import importlib

    module_name, attr = dotted.rsplit(".", 1)
    real = getattr(importlib.import_module(module_name), attr)
    seen: list[dict[str, Any]] = []

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(dotted, wrapped)
    return seen


def _persons(root: Path, wiki: Path, mode: list[str]) -> int:
    return main(
        ["dedupe", "persons", *mode, "--knowledge-root", str(root), "--wiki-root", str(wiki)]
    )


def test_dedupe_persons_find_hands_its_reader_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    seen = _record(monkeypatch, ["athenaeum.dedupe.find_duplicate_persons"])
    assert _persons(root, root / "wiki", ["--find"]) == 0
    assert len(seen) == 1
    handed = seen[0][1]
    assert isinstance(handed, StorageFacade)
    assert Path(handed._knowledge_root) == root.resolve()


def _commit_store(root: Path) -> None:
    """``dedupe persons --apply`` merges only pages that git can give back (athenaeum#4427)."""
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "s"]):
        subprocess.run(["git", *who, *argv], cwd=root, check=True, capture_output=True)


def test_dedupe_persons_apply_hands_the_merge_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    pairs = tmp_path / "pairs.yaml"
    pairs.write_text("[]\n")
    _commit_store(root)
    seen = _record_kwargs(monkeypatch, "athenaeum.dedupe.merge_duplicate_persons")
    assert _persons(root, root / "wiki", ["--apply", "--from", str(pairs)]) == 0
    assert len(seen) == 1
    handed = seen[0]["store"]
    assert isinstance(handed, StorageFacade)
    assert Path(handed._knowledge_root) == root.resolve()
    assert "wiki_root" not in seen[0]


def test_a_wiki_root_that_is_not_the_stores_wiki_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--wiki-root <root>/mywiki`` is inside the store but is not its ``wiki/``.

    No store is made over a bare folder any more (athenaeum#3919), so both modes refuse
    it before any reader or merge runs, naming the folder.
    """
    root = _root(tmp_path)
    other = root / "mywiki"
    other.mkdir()
    (other / "a.md").write_text("---\nuid: u-a\nname: Lin\ntype: person\n---\n")
    found = _record(monkeypatch, ["athenaeum.dedupe.find_duplicate_persons"])
    merged = _record_kwargs(monkeypatch, "athenaeum.dedupe.merge_duplicate_persons")
    pairs = tmp_path / "pairs.yaml"
    pairs.write_text("[]\n")
    assert _persons(root, other, ["--find", "--out", str(tmp_path / "found.yaml")]) == 1
    assert _persons(root, other, ["--apply", "--from", str(pairs)]) == 1
    assert found == [] and merged == []
    err = capsys.readouterr().err
    assert err.count("is not the wiki/ folder of the store") == 2
    assert str(other.resolve()) in err


@pytest.mark.parametrize(
    "command",
    [
        "fold-lint",
        "uid-collision-lint",
        "registry --stdout",
        "claims --find",
        "audit --stale",
        "dedupe persons --find",
    ],
)
def test_an_invalid_storage_configuration_stops_the_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    """A read-only command opens its store like a writing one (athenaeum#4109): a storage
    configuration that will not open stops the command before any reader runs."""
    from athenaeum.storage import StorageConfigError

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise StorageConfigError("invalid storage configuration (test)")

    # The command modules import ``facade_for`` from the package at call time, except
    # ``_cmd_index``, which binds it at import.
    monkeypatch.setattr("athenaeum.storage.facade_for", refuse)
    monkeypatch.setattr("athenaeum._cmd_index.facade_for", refuse)
    root = _root(tmp_path)
    if command == "dedupe persons --find":
        seen = _record(monkeypatch, ["athenaeum.dedupe.find_duplicate_persons"])
        assert _persons(root, root / "wiki", ["--find"]) == 1
    else:
        argv, readers = _READERS[command]
        seen = _record(monkeypatch, readers)
        assert main([*argv, "--path", str(root)]) == 1
    assert "the storage settings cannot be used" in capsys.readouterr().err
    assert seen == []


# --- recall, resolve-handles, entity rename, test-mcp (athenaeum#3919) ------------


def _recall_out(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    capsys.readouterr()
    code = main(argv)
    return code, capsys.readouterr().out


def test_recall_hands_its_readers_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    # (dotted name, index of the store argument)
    readers = {
        "athenaeum.recall_service.drop_vanished_hits": 1,
        "athenaeum.recall_service.resolve_hit_path": 1,
        "athenaeum.search.find_personal_page_by_exact_name": 2,
        "athenaeum.identity_resolution.resolve_handle_query": 0,
    }
    seen = {name: _record_args(monkeypatch, name) for name in readers}
    argv = ["recall", "compilers", "--path", str(root), "--cache-dir", str(tmp_path / "c")]
    assert main([*argv, "--backend", "keyword"]) == 0
    for name, index in readers.items():
        assert seen[name], name
        # drop_vanished_hits itself calls resolve_hit_path with a path; only the
        # command's own calls are checked there.
        if name.endswith("resolve_hit_path"):
            assert any(isinstance(args[index], StorageFacade) for args in seen[name])
            continue
        for args in seen[name]:
            assert isinstance(args[index], StorageFacade), (name, args[index])
            assert Path(args[index]._knowledge_root) == root.resolve(), name


def _record_args(monkeypatch: pytest.MonkeyPatch, dotted: str) -> list[tuple[Any, ...]]:
    import importlib

    module_name, attr = dotted.rsplit(".", 1)
    real = getattr(importlib.import_module(module_name), attr)
    seen: list[tuple[Any, ...]] = []

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        seen.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(dotted, wrapped)
    return seen


def test_recall_output_matches_the_mcp_recall_search(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Parity: the store handoff prints what the MCP ``recall`` tool's search returns for
    the same root."""
    from athenaeum.recall_service import recall_search

    root = _root(tmp_path)
    cache = tmp_path / "cache"
    argv = [
        "recall",
        "compilers",
        "--backend",
        "keyword",
        "--path",
        str(root),
        "--cache-dir",
        str(cache),
    ]
    code_store, out_store = _recall_out(capsys, argv)
    code_json, _ = _recall_out(capsys, [*argv, "--json"])
    assert code_store == code_json == 0
    assert "ada.md" in out_store and "grace.md" in out_store
    mcp_text = recall_search(root_store(root), "compilers", top_k=5, cache_dir=cache)
    for line in out_store.splitlines():
        assert line.split("\t")[1] in mcp_text


def test_recall_on_an_invalid_storage_configuration_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``recall`` opens its store like a writing command (athenaeum#4109): a storage
    configuration that will not open stops the command before any reader runs."""
    from athenaeum.storage import StorageConfigError

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise StorageConfigError("invalid storage configuration (test)")

    monkeypatch.setattr("athenaeum._cmd_query.facade_for", refuse)
    root = _root(tmp_path)
    seen = _record_args(monkeypatch, "athenaeum.recall_service.drop_vanished_hits")
    argv = ["recall", "compilers", "--backend", "keyword", "--path", str(root)]
    assert main([*argv, "--cache-dir", str(tmp_path / "c")]) == 1
    assert "the storage settings cannot be used" in capsys.readouterr().err
    assert seen == []


def test_resolve_handles_hands_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    handles = tmp_path / "handles.txt"
    handles.write_text("ada@example.com\n")
    seen = _record_args(monkeypatch, "athenaeum.identity_resolution.resolve_handles")
    assert (
        main(
            [
                "resolve-handles",
                "--path",
                str(root),
                "--file",
                str(handles),
                "--cache-dir",
                str(tmp_path / "c"),
            ]
        )
        == 0
    )
    assert len(seen) == 1
    assert all(isinstance(a, StorageFacade) for a in seen[0][:2])


def test_entity_rename_apply_hands_the_store_and_dry_run_opens_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    opened: list[Path] = []
    real_facade = __import__("athenaeum.storage", fromlist=["facade_for"]).facade_for

    def counting(path: Any, *a: Any, **k: Any) -> Any:
        opened.append(Path(path))
        return real_facade(path, *a, **k)

    monkeypatch.setattr("athenaeum._cmd_query.facade_for", counting)
    base = [
        "entity",
        "rename",
        "--uid",
        "u-ada",
        "--name",
        "Ada L",
        "--path",
        str(root),
        "--cache-dir",
        str(tmp_path / "c"),
    ]
    assert main(base) == 2
    assert opened == []
    seen = _record_args(monkeypatch, "athenaeum.entity_rename.apply_rename")
    assert main([*base, "--apply"]) == 0
    assert len(seen) == 1 and isinstance(seen[0][0], StorageFacade)


def test_test_mcp_hands_the_scratch_store_to_remember_and_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remembered = _record_args(monkeypatch, "athenaeum.mcp_server.remember_write")
    recalled = _record_args(monkeypatch, "athenaeum.recall_service.recall_search")
    assert main(["test-mcp"]) in (0, 1)
    assert len(remembered) == 1 and isinstance(remembered[0][0], StorageFacade)
    assert len(recalled) == 1 and isinstance(recalled[0][0], StorageFacade)


def test_recall_with_a_cache_dir_inside_the_root_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``--cache-dir`` inside the knowledge root is refused with one line (athenaeum#3919).

    An opened store refuses a machine-local index inside its location, and ``recall``
    reads through the root's store, so it says so on stderr and exits 1 before any
    index is read or built, as ``run`` refuses a cache dir inside the root.
    """
    root = _root(tmp_path)
    cache = root / ".cache"
    argv = ["recall", "compilers", "--path", str(root), "--cache-dir", str(cache)]
    assert main([*argv, "--backend", "fts5"]) == 1
    err = capsys.readouterr().err
    assert "is inside the knowledge root" in err
    assert str(cache.resolve()) in err
    assert "Traceback" not in err
    assert not cache.exists()
