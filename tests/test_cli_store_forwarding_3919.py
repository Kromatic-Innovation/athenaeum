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

from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.storage import StorageFacade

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


#: readers that take a store only: an invalid storage configuration hands them a detached store
_DETACHED_ON_INVALID_CONFIG = {
    "athenaeum._cmd_audit._cmd_audit_stale",
    "athenaeum.dedupe.find_duplicate_persons",
    "athenaeum._cmd_fold_lint.scan_fold_graph",
    "athenaeum._cmd_uid_collision_lint.scan_uid_collisions",
    "athenaeum.recurring_claims.extract_claim_occurrences",
    "athenaeum.registry.build_registry",
    "athenaeum.registry.build_body_email_index",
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


def test_dedupe_persons_apply_hands_the_merge_the_roots_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    pairs = tmp_path / "pairs.yaml"
    pairs.write_text("[]\n")
    seen = _record_kwargs(monkeypatch, "athenaeum.dedupe.merge_duplicate_persons")
    assert _persons(root, root / "wiki", ["--apply", "--from", str(pairs)]) == 0
    assert len(seen) == 1
    handed = seen[0]["store"]
    assert isinstance(handed, StorageFacade)
    assert Path(handed._knowledge_root) == root.resolve()
    assert "wiki_root" not in seen[0]


def test_a_wiki_root_that_is_not_the_stores_wiki_is_still_read_as_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--wiki-root <root>/mywiki`` is inside the store but is not its ``wiki/``.

    The store stands for ``<root>/wiki``, so the store handed on is the one resolved from
    the folder that was named, and its pages are the ones read.
    """
    root = _root(tmp_path)
    other = root / "mywiki"
    other.mkdir()
    for page in ("a.md", "b.md"):
        (other / page).write_text(
            f"---\nuid: u-{page[0]}\nname: Lin\ntype: person\nemails: [lin@example.com]\n---\n"
        )
    found = _record(monkeypatch, ["athenaeum.dedupe.find_duplicate_persons"])
    out = tmp_path / "found.yaml"
    assert _persons(root, other, ["--find", "--out", str(out)]) == 0
    assert isinstance(found[0][1], StorageFacade)
    assert found[0][1].directory("wiki") == other.resolve()
    assert "u-a" in out.read_text() and "u-ada" not in out.read_text()

    pairs = tmp_path / "pairs.yaml"
    pairs.write_text("[]\n")
    merged = _record_kwargs(monkeypatch, "athenaeum.dedupe.merge_duplicate_persons")
    assert _persons(root, other, ["--apply", "--from", str(pairs)]) == 0
    assert isinstance(merged[0]["store"], StorageFacade)
    assert merged[0]["store"].directory("wiki") == other.resolve()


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
def test_an_invalid_storage_configuration_still_reads_on_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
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
        assert _persons(root, root / "wiki", ["--find"]) == 0
    else:
        argv, readers = _READERS[command]
        seen = _record(monkeypatch, readers)
        assert main([*argv, "--path", str(root)]) in (0, 2)
    assert seen
    for name, handed in seen:
        if name in _DETACHED_ON_INVALID_CONFIG:
            # a converted reader takes a store: a detached one over the root comes back
            assert isinstance(handed, StorageFacade), (name, handed)
            assert handed.directory() == root.resolve()
        else:
            assert isinstance(handed, Path), (name, handed)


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
        "athenaeum.mcp_server._drop_vanished_hits": 1,
        "athenaeum.mcp_server._resolve_hit_path": 1,
        "athenaeum.search.find_personal_page_by_exact_name": 2,
        "athenaeum.identity_resolution.resolve_handle_query": 0,
    }
    seen = {name: _record_args(monkeypatch, name) for name in readers}
    argv = ["recall", "compilers", "--path", str(root), "--cache-dir", str(tmp_path / "c")]
    assert main([*argv, "--backend", "keyword"]) == 0
    for name, index in readers.items():
        assert seen[name], name
        # _drop_vanished_hits itself calls _resolve_hit_path with a path; only the
        # command's own calls are checked there.
        if name.endswith("_resolve_hit_path"):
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


def test_recall_output_is_the_same_with_the_store_and_on_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Parity: the store handoff prints what the invalid-config path fallback prints,
    and what the MCP ``recall`` tool's search returns for the same root."""
    from athenaeum.mcp_server import recall_search
    from athenaeum.storage import StorageConfigError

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
    code_json, json_store = _recall_out(capsys, [*argv, "--json"])

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise StorageConfigError("invalid storage configuration (test)")

    monkeypatch.setattr("athenaeum.storage.facade_for", refuse)
    monkeypatch.setattr("athenaeum._cmd_query.facade_for", refuse)
    code_path, out_path = _recall_out(capsys, argv)
    _, json_path = _recall_out(capsys, [*argv, "--json"])
    assert code_store == code_path == code_json == 0
    assert out_store == out_path
    assert json_store == json_path
    assert "ada.md" in out_store and "grace.md" in out_store
    monkeypatch.undo()
    mcp_text = recall_search(root, "compilers", top_k=5, cache_dir=cache)
    for line in out_store.splitlines():
        assert line.split("\t")[1] in mcp_text


def test_recall_on_an_invalid_storage_configuration_reads_on_the_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.storage import StorageConfigError

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise StorageConfigError("invalid storage configuration (test)")

    monkeypatch.setattr("athenaeum._cmd_query.facade_for", refuse)
    root = _root(tmp_path)
    seen = _record_args(monkeypatch, "athenaeum.mcp_server._drop_vanished_hits")
    assert (
        main(
            [
                "recall",
                "compilers",
                "--backend",
                "keyword",
                "--path",
                str(root),
                "--cache-dir",
                str(tmp_path / "c"),
            ]
        )
        == 0
    )
    # The reader takes a store, so the command hands one detached over the root
    # (its wiki is the root's own), not the opened store (athenaeum#3919).
    assert seen and all(
        isinstance(a[1], StorageFacade) and a[1].directory("wiki") == root.resolve() / "wiki"
        for a in seen
    )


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
    recalled = _record_args(monkeypatch, "athenaeum.mcp_server.recall_search")
    assert main(["test-mcp"]) in (0, 1)
    assert len(remembered) == 1 and isinstance(remembered[0][0], StorageFacade)
    assert len(recalled) == 1 and isinstance(recalled[0][0], StorageFacade)


def test_recall_with_a_cache_dir_inside_the_root_keeps_the_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ``--cache-dir`` inside the knowledge root still works (athenaeum#3919).

    An opened store refuses a machine-local index inside its location, so ``recall``
    keeps handing the paths, as before, when the cache is there.
    """
    from athenaeum.search import get_backend
    from athenaeum.storage import load_config, resolve_indexed_surfaces

    root = _root(tmp_path)
    cache = root / ".cache"
    cfg = load_config(root)
    get_backend("fts5").build_index(
        root / "wiki", cache, indexed_roots=resolve_indexed_surfaces(root, cfg), config=cfg
    )
    seen = _record_args(monkeypatch, "athenaeum.mcp_server._drop_vanished_hits")
    argv = ["recall", "compilers", "--path", str(root), "--cache-dir", str(cache)]
    assert main([*argv, "--backend", "fts5"]) == 0
    assert "ada" in capsys.readouterr().out.lower()
    # The reader takes a store, so the command hands one detached over the root
    # (its wiki is the root's own), not the opened store (athenaeum#3919).
    assert seen and all(
        isinstance(a[1], StorageFacade) and a[1].directory("wiki") == root.resolve() / "wiki"
        for a in seen
    )
