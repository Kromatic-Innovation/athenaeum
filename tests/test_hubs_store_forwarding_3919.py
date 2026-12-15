# SPDX-License-Identifier: Apache-2.0
"""The source originators of the hub refusals pass a store, not a path (athenaeum#3919).

``classify_write_kind``, ``build_index`` and the librarian entry points already take a
store. What refused under the strict switch was a *caller in the package* turning a
folder it held back into the argument: ``write_pending_merge`` handed
``merges_path.parent`` to ``classify_write_kind``, and ``session_end`` handed
``raw_root=`` / ``wiki_root=`` / ``knowledge_root=`` to ``ingest`` and ``reindex``.

The strict switch is a monkeypatch of the one place a path becomes a store.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import athenaeum.storage.transition as transition
from athenaeum import librarian
from athenaeum.pending_merges import (
    _MISSING,
    classify_write_kind,
    parse_pending_merges,
    write_pending_merge,
)
from athenaeum.storage import StorageFacade, facade_for


@pytest.fixture
def strict(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Refuse any path where a store is expected; record each refusal."""
    refused: list[Any] = []
    real = transition.resolve_store_arg

    def resolve(arg: Any, kind: Any, *args: Any, **kwargs: Any) -> Any:
        if not isinstance(arg, StorageFacade):
            refused.append((kind, arg))
            raise TypeError("strict: a path where a store is expected")
        return real(arg, kind, *args, **kwargs)

    monkeypatch.setattr(transition, "resolve_store_arg", resolve)
    return refused


def _page(wiki: Path, slug: str) -> None:
    wiki.mkdir(parents=True, exist_ok=True)
    (wiki / f"{slug}.md").write_text(f"---\nname: {slug}\ntype: concept\n---\nbody\n")


def _propose(merges: Path, name: str, **extra: Any) -> str:
    return write_pending_merge(
        merges,
        merge_target_name=name,
        sources=["a.md", "b.md"],
        rationale="r",
        draft_merged_body="d\n",
        confidence=0.9,
        created_at="2026-01-01T00:00:00Z",
        **extra,
    )


def test_write_pending_merge_with_a_store_classifies_without_a_path_seam(
    tmp_path: Path, strict: list[Any]
) -> None:
    store = facade_for(tmp_path)
    wiki = tmp_path / "wiki"
    _page(wiki, "taken")
    _propose(wiki / "_pending_merges.md", "taken", store=store)
    _propose(wiki / "_pending_merges.md", "free-slug", store=store)
    blocks = parse_pending_merges(wiki / "_pending_merges.md")
    kinds = {b.merge_target_name: b.write_kind for b in blocks}
    assert kinds == {"taken": "fold-into-existing", "free-slug": "create-merged"}
    assert classify_write_kind("taken", store) == "fold-into-existing"
    assert strict == []


def test_write_pending_merge_without_a_store_classifies_as_it_always_did(
    tmp_path: Path,
) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "taken")
    _propose(wiki / "_pending_merges.md", "taken")
    _propose(wiki / "_pending_merges.md", "free-slug")
    blocks = parse_pending_merges(wiki / "_pending_merges.md")
    kinds = {b.merge_target_name: b.write_kind for b in blocks}
    assert kinds == {"taken": "fold-into-existing", "free-slug": "create-merged"}


def test_a_path_caller_is_refused_by_the_strict_switch(tmp_path: Path, strict: list[Any]) -> None:
    """Control: with no store the classification crosses the seam, so the switch bites."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with pytest.raises(TypeError):
        _propose(wiki / "_pending_merges.md", "free-slug")
    assert strict


def test_the_store_parameter_is_optional_and_private_sentinel_is_the_default() -> None:
    import inspect

    default = inspect.signature(write_pending_merge).parameters["store"].default
    assert default is _MISSING


def test_session_end_forwards_the_stores_it_was_given(
    tmp_path: Path, strict: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = facade_for(tmp_path)
    seen: dict[str, dict[str, Any]] = {}

    class _Ingested:
        exit_code = 0
        noop = False
        new_or_changed = 1
        compiled = 1

    def fake_ingest(*args: Any, **kwargs: Any) -> Any:
        seen["ingest"] = kwargs
        return _Ingested()

    def fake_reindex(*args: Any, **kwargs: Any) -> tuple[str, int]:
        seen["reindex"] = kwargs
        return ("fts5", 0)

    monkeypatch.setattr(librarian, "ingest", fake_ingest)
    monkeypatch.setattr(librarian, "reindex", fake_reindex)
    librarian.session_end(raw_store=store, wiki_store=store, store=store, config={})
    assert seen["ingest"]["store"] is store
    assert seen["ingest"]["raw_store"] is store
    assert seen["ingest"]["wiki_store"] is store
    assert seen["reindex"]["store"] is store
    assert seen["reindex"]["wiki_store"] is store
    assert not {"raw_root", "wiki_root", "knowledge_root"} & set(seen["ingest"])
    assert not {"wiki_root", "knowledge_root"} & set(seen["reindex"])
    assert strict == []


def test_session_end_still_forwards_paths_for_a_path_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, dict[str, Any]] = {}

    class _Ingested:
        exit_code = 0
        noop = False
        new_or_changed = 1
        compiled = 1

    monkeypatch.setattr(
        librarian, "ingest", lambda *a, **k: seen.setdefault("ingest", k) and _Ingested()
    )
    monkeypatch.setattr(
        librarian, "reindex", lambda *a, **k: seen.setdefault("reindex", k) and ("fts5", 0)
    )
    librarian.session_end(
        raw_root=tmp_path / "raw",
        wiki_root=tmp_path / "wiki",
        knowledge_root=tmp_path,
        config={},
    )
    assert set(seen["ingest"]) >= {"raw_root", "wiki_root", "knowledge_root"}
    assert set(seen["reindex"]) >= {"wiki_root", "knowledge_root"}


class _Idle:
    exit_code = 0
    noop = True
    new_or_changed = 0
    compiled = 0


@pytest.mark.parametrize("dry_run", [True, False])
def test_session_end_hands_the_staleness_preview_the_stores(
    tmp_path: Path, strict: list[Any], monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    store = facade_for(tmp_path)
    previews: list[tuple[Any, ...]] = []
    monkeypatch.setattr(librarian, "ingest", lambda *a, **k: _Idle())
    monkeypatch.setattr(librarian, "reindex", lambda *a, **k: ("fts5", 0))

    def preview(*args: Any, **kwargs: Any) -> int:
        previews.append(args)
        return 0

    monkeypatch.setattr(librarian, "_reindex_would_change", preview)
    librarian.session_end(
        raw_store=store, wiki_store=store, store=store, config={}, dry_run=dry_run
    )
    assert previews == [(store, store)]
    assert strict == []


def test_session_end_hands_the_staleness_preview_paths_to_a_path_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previews: list[tuple[Any, ...]] = []
    monkeypatch.setattr(librarian, "ingest", lambda *a, **k: _Idle())

    def preview(*args: Any, **kwargs: Any) -> int:
        previews.append(args)
        return 0

    monkeypatch.setattr(librarian, "_reindex_would_change", preview)
    librarian.session_end(
        raw_root=tmp_path / "raw",
        wiki_root=tmp_path / "wiki",
        knowledge_root=tmp_path,
        config={},
        dry_run=True,
    )
    assert [tuple(Path(each) for each in args) for args in previews] == [
        (tmp_path, tmp_path / "wiki")
    ]


def test_write_pending_merge_treats_store_none_as_not_given(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "taken")
    _propose(wiki / "_pending_merges.md", "taken", store=None)
    blocks = parse_pending_merges(wiki / "_pending_merges.md")
    assert [b.write_kind for b in blocks] == ["fold-into-existing"]


def _reindex_fixture(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    _page(root / "wiki", "one-page")
    return root, tmp_path / "cache"


def test_rebuild_index_indexes_the_last_good_copy_when_the_store_will_not_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from athenaeum import _cmd_index
    from athenaeum.cli import main

    root, cache = _reindex_fixture(tmp_path)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("store cannot be opened")

    monkeypatch.setattr(_cmd_index, "facade_for", refuse)
    rc = main(["reindex", "--path", str(root), "--cache-dir", str(cache), "--backend", "fts5"])
    err = capsys.readouterr().err
    assert rc == 0
    assert "could not open the store" in err
    assert (cache / "wiki-index.db").exists()


def test_rebuild_index_builds_through_the_store_it_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import athenaeum.search as search
    from athenaeum.cli import main

    root, cache = _reindex_fixture(tmp_path)
    seen: list[Any] = []
    real = search.build_fts5_index

    def spy(store: Any, *args: Any, **kwargs: Any) -> int:
        seen.append(store)
        return real(store, *args, **kwargs)

    monkeypatch.setattr(search, "build_fts5_index", spy)
    argv = ["reindex", "--path", str(root), "--cache-dir", str(cache), "--backend", "fts5"]
    assert main(argv) == 0
    assert len(seen) == 1 and isinstance(seen[0], StorageFacade)


def test_rebuild_index_as_of_opens_no_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import _cmd_index
    from athenaeum.cli import main

    root, cache = _reindex_fixture(tmp_path)

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("an as-of rewind must not open a store")

    monkeypatch.setattr(_cmd_index, "facade_for", refuse)
    rc = main(
        [
            "reindex", "--path", str(root), "--cache-dir", str(cache),
            "--backend", "fts5", "--as-of", "2026-01-01",
        ]
    )
    assert rc == 0


def test_propose_fold_opens_no_store_before_its_argument_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import _cmd_merges
    from athenaeum.cli import main

    _page(tmp_path / "wiki", "a-page")

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no store before the page references resolve")

    monkeypatch.setattr(_cmd_merges, "facade_for", refuse)
    argv = ["decisions", "propose-fold", "--path", str(tmp_path), "--into", "missing-page"]
    assert main([*argv, "--source", "a-page"]) == 2
