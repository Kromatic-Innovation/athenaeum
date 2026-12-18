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

    The store stands for ``<root>/wiki``, so the folder that was named is handed on
    as a path, as before, and its pages are the ones read.
    """
    root = _root(tmp_path)
    other = root / "mywiki"
    other.mkdir()
    for page in ("a.md", "b.md"):
        (other / page).write_text(
            f"---\nuid: u-{page[0]}\nname: Lin\ntype: person\n"
            "emails: [lin@example.com]\n---\n"
        )
    found = _record(monkeypatch, ["athenaeum.dedupe.find_duplicate_persons"])
    out = tmp_path / "found.yaml"
    assert _persons(root, other, ["--find", "--out", str(out)]) == 0
    assert found[0][1] == other.resolve()
    assert "u-a" in out.read_text() and "u-ada" not in out.read_text()

    pairs = tmp_path / "pairs.yaml"
    pairs.write_text("[]\n")
    merged = _record_kwargs(monkeypatch, "athenaeum.dedupe.merge_duplicate_persons")
    assert _persons(root, other, ["--apply", "--from", str(pairs)]) == 0
    assert merged[0]["store"] == other.resolve()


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
        assert isinstance(handed, Path), (name, handed)
