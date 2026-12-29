# SPDX-License-Identifier: Apache-2.0
"""No index build keeps a raw note that the relevance policy marks ``never`` (athenaeum#4492).

A build with no caller, with a policy file it cannot read, or over an index made
under another policy. The vector backend runs against a stand-in for chromadb that
keeps ids and texts and embeds nothing.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, mcp_server, relevance_policy_file, search
from athenaeum.cli import main
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.enumeration import enumerate_entities
from athenaeum.init import init_knowledge_dir
from athenaeum.request_context import RequestContext, acting_as, current_caller
from athenaeum.storage import (
    AccessDenied,
    NoCallerError,
    StorageFacade,
    facade_for,
    load_config,
)

HEADER = "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
NEVER_PERSON = HEADER + "| never | person | | |\n"
NEVER_TOOL = HEADER + "| never | tool | | |\n"
BROKEN = HEADER + "| bogus | person | | |\n"

PAGE = "compiled.md"
PERSON = "20260101T000000Z-aaaaaaaa.md"
CONCEPT = "20260101T000000Z-bbbbbbbb.md"


class Collection:
    def __init__(self) -> None:
        self.ids: set[str] = set()
        self.added: list[str] = []

    def add(self, ids: list[str], **_kwargs: Any) -> None:
        self.ids.update(ids)
        self.added.extend(ids)

    def get(self, ids: list[str], **_kwargs: Any) -> dict[str, list[str]]:
        return {"ids": [i for i in ids if i in self.ids]}

    def delete(self, ids: list[str]) -> None:
        self.ids.difference_update(ids)

    def count(self) -> int:
        return len(self.ids)


@pytest.fixture()
def collection(monkeypatch: pytest.MonkeyPatch) -> Collection:
    held = Collection()

    def create(*_a: Any, **_k: Any) -> Collection:
        held.ids.clear()
        return held

    client = types.SimpleNamespace(create_collection=create, get_collection=lambda *a, **k: held)

    def persistent(path: str, **_kwargs: Any) -> Any:
        os.makedirs(path, exist_ok=True)
        Path(path, "chroma.sqlite3").touch()
        return client

    chromadb = types.ModuleType("chromadb")
    chromadb.PersistentClient = persistent  # type: ignore[attr-defined]
    client_module = types.ModuleType("chromadb.api.client")
    client_module.SharedSystemClient = types.SimpleNamespace(  # type: ignore[attr-defined]
        clear_system_cache=lambda: None
    )
    for name, module in (
        ("chromadb", chromadb),
        ("chromadb.api", types.ModuleType("chromadb.api")),
        ("chromadb.api.client", client_module),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(search.VectorBackend, "_get_chromadb", lambda _self: chromadb)
    monkeypatch.setattr(search.VectorBackend, "_embedding_function", lambda _self: None)
    find = search.importlib.util.find_spec
    monkeypatch.setattr(
        search.importlib.util,
        "find_spec",
        lambda name, *a: object() if name == "chromadb" else find(name, *a),
    )
    return held


@pytest.fixture(params=["fts5", "vector"])
def backend(request: pytest.FixtureRequest, collection: Collection) -> str:
    return str(request.param)


@pytest.fixture()
def kb(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    init_knowledge_dir(root)
    (root / "wiki" / PAGE).write_text(
        "---\nuid: page0001\ntype: person\nname: Grace Example\n---\n\nquokkapage\n",
        encoding="utf-8",
    )
    notes = root / "raw" / "claude-session"
    notes.mkdir(parents=True, exist_ok=True)
    for filename, kind, word in (
        (PERSON, "person", "quokkaperson"),
        (CONCEPT, "concept", "quokkaconcept"),
    ):
        (notes / filename).write_text(
            f"---\nuid: {word}\ntype: {kind}\nname: {word}\n---\n{word}\n", encoding="utf-8"
        )
    return root


@pytest.fixture()
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


def _policy(kb: Path) -> Path:
    return kb / "wiki" / "_schema" / "relevance-policy.md"


def _set(kb: Path, text: str | None) -> None:
    if text is None:
        _policy(kb).unlink(missing_ok=True)
    else:
        _policy(kb).write_text(text, encoding="utf-8")


def _refresh(kb: Path, cache: Path, backend: str, **kwargs: Any) -> None:
    search.refresh_search_indexes(facade_for(kb), cache, backend=backend, **kwargs)


def _fts5_names(cache: Path) -> set[str]:
    conn = sqlite3.connect(cache / "wiki-index.db")
    try:
        return {str(row[0]).rsplit("/", 1)[-1] for row in conn.execute("SELECT filename FROM wiki")}
    finally:
        conn.close()


def _indexed(cache: Path, backend: str, collection: Collection) -> set[str]:
    """The notes and pages the backend's indexes hold, by file name."""
    names = _fts5_names(cache)
    if backend == "vector":
        vectors = {i.rsplit("/", 1)[-1] for i in collection.ids}
        assert vectors == names, "the two indexes hold different pages"
    return names & {PAGE, PERSON, CONCEPT}


# -- no caller --------------------------------------------------------------


def _build_fts5(kb: Path, cache: Path) -> None:
    search.build_fts5_index(facade_for(kb), cache, indexed_roots=resolve_extra_intake_roots(kb))


def _build_vector(kb: Path, cache: Path) -> None:
    search.build_vector_index(facade_for(kb), cache, indexed_roots=resolve_extra_intake_roots(kb))


@pytest.mark.parametrize(
    "build",
    [
        _build_fts5,
        _build_vector,
        lambda kb, cache: _refresh(kb, cache, "fts5"),
        lambda kb, cache: _refresh(kb, cache, "vector"),
    ],
    ids=["build_fts5_index", "build_vector_index", "refresh_fts5", "refresh_vector"],
)
def test_a_build_with_no_caller_fails_and_says_how_to_set_one(
    kb: Path, cache: Path, collection: Collection, build: Callable[[Path, Path], None]
) -> None:
    _set(kb, NEVER_PERSON)
    with acting_as(None), pytest.raises(NoCallerError, match=r"acting_as\(RequestContext"):
        build(kb, cache)
    assert not (cache / "wiki-index.db").exists()
    assert not collection.ids
    from athenaeum.hook_status import unresolved_vector_failures

    assert not unresolved_vector_failures(cache)


def test_a_refused_build_leaves_an_existing_index_alone(
    kb: Path, cache: Path, backend: str, collection: Collection
) -> None:
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    before = sorted(p.name for p in cache.iterdir())
    with acting_as(None), pytest.raises(NoCallerError):
        _refresh(kb, cache, backend)
    assert sorted(p.name for p in cache.iterdir()) == before


def test_a_build_without_intake_notes_needs_no_caller(kb: Path, cache: Path) -> None:
    store = facade_for(kb)
    with acting_as(None):
        assert search.build_fts5_index(store, cache) >= 1


def test_a_request_caller_who_reads_the_wiki_builds_under_the_policy(
    kb: Path, cache: Path
) -> None:
    _set(kb, NEVER_PERSON)
    store = facade_for(kb)
    roots = resolve_extra_intake_roots(kb)
    with acting_as(RequestContext(principal="someone", transport="mcp")):
        search.build_fts5_index(store, cache, indexed_roots=roots)
    assert PERSON not in _fts5_names(cache) and CONCEPT in _fts5_names(cache)


def _refuse_the_policy_to_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """A policy read is refused to a caller who is not the engine."""
    real = relevance_policy_file.load_relevance_policy

    def load(store: Any, *args: Any, **kwargs: Any) -> Any:
        caller = current_caller()
        if caller is not None and caller.system_name is None:
            raise AccessDenied("read", "wiki", "not yours")
        return real(store, *args, **kwargs)

    monkeypatch.setattr(relevance_policy_file, "load_relevance_policy", load)


def test_a_refused_policy_read_is_not_taken_for_a_broken_file(
    kb: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index is every caller's: one caller's refusal must not strip it."""
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, "fts5")
    _refuse_the_policy_to_requests(monkeypatch)
    with acting_as(RequestContext(principal="someone", transport="mcp")):
        with pytest.raises(AccessDenied):
            search.build_fts5_index(
                facade_for(kb), cache, indexed_roots=resolve_extra_intake_roots(kb)
            )
    assert CONCEPT in _fts5_names(cache)


def test_enumeration_still_answers_a_caller_refused_the_wiki(
    kb: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(kb, NEVER_PERSON)
    _refuse_the_policy_to_requests(monkeypatch)
    real = StorageFacade.read_refusal

    def refusal(self: StorageFacade, location: str, *args: Any) -> str | None:
        caller = current_caller()
        if caller is not None and caller.system_name is None:
            return "not yours"
        return real(self, location, *args)

    monkeypatch.setattr(StorageFacade, "read_refusal", refusal)
    with acting_as(RequestContext(principal="someone", transport="mcp")):
        enumerate_entities(
            facade_for(kb),
            cache,
            entity_type="person",
            indexed_roots=resolve_extra_intake_roots(kb),
            config=load_config(kb),
        )
    assert PERSON not in _fts5_names(cache) and CONCEPT in _fts5_names(cache)


def _refuse_the_wiki_to_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    _refuse_the_policy_to_requests(monkeypatch)
    real = StorageFacade.read_refusal

    def refusal(self: StorageFacade, location: str | None = None) -> str | None:
        caller = current_caller()
        if caller is not None and caller.system_name is None:
            return "not yours"
        return real(self, location)

    monkeypatch.setattr(StorageFacade, "read_refusal", refusal)


def test_remember_by_a_caller_refused_the_wiki_still_indexes_its_note(
    kb: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And applies the policy to it: the refresh reads the rules as the operator."""
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, "fts5")
    notes = kb / "raw" / "claude-session"
    written = [notes / "20260102T000000Z-cccccccc.md", notes / "20260102T000000Z-dddddddd.md"]
    for path, kind in zip(written, ("concept", "person")):
        path.write_text(f"---\nuid: {kind}2\ntype: {kind}\nname: {kind}2\n---\nnew\n")
    _refuse_the_wiki_to_requests(monkeypatch)
    with acting_as(RequestContext(principal="someone", transport="mcp")):
        for path in written:
            mcp_server._refresh_extra_root_index(
                "fts5",
                store=facade_for(kb),
                location=None,
                cache_dir=cache,
                config=load_config(kb),
                written=path,
            )
    names = _fts5_names(cache)
    assert written[0].name in names and written[1].name not in names
    assert {PAGE, CONCEPT} <= names


def test_a_refused_refresh_keeps_the_shared_index(
    kb: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, "fts5")
    _refuse_the_policy_to_requests(monkeypatch)
    with acting_as(RequestContext(principal="someone", transport="mcp")):
        with pytest.raises(AccessDenied):
            search.refresh_exact_name_index(facade_for(kb), cache, config=load_config(kb))
    assert (cache / "fts5-manifest.json").exists()
    assert CONCEPT in _fts5_names(cache)


# -- a policy that cannot be read -------------------------------------------


def _broken(kb: Path) -> None:
    _set(kb, BROKEN)


def _a_link(kb: Path) -> None:
    target = kb.parent / "policy-elsewhere.md"
    target.write_text(NEVER_PERSON, encoding="utf-8")
    _set(kb, None)
    _policy(kb).symlink_to(target)


def _closed(kb: Path) -> None:
    _set(kb, NEVER_PERSON)
    _policy(kb).chmod(0)
    if os.access(_policy(kb), os.R_OK):
        pytest.skip("this user reads a closed file")


def _not_text(kb: Path) -> None:
    _policy(kb).write_bytes(b"\xff\xfe\x00never")


def _a_folder(kb: Path) -> None:
    _set(kb, None)
    _policy(kb).mkdir()


def _a_dangling_link(kb: Path) -> None:
    _set(kb, None)
    _policy(kb).symlink_to(kb.parent / "no-such-file.md")


@pytest.mark.parametrize(
    "damage", [_broken, _not_text, _closed, _a_link, _a_folder, _a_dangling_link]
)
def test_an_unreadable_policy_leaves_raw_notes_out(
    kb: Path,
    cache: Path,
    backend: str,
    collection: Collection,
    damage: Callable[[Path], None],
) -> None:
    damage(kb)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE}


def test_a_policy_that_breaks_removes_raw_notes_and_a_fix_brings_them_back(
    kb: Path, cache: Path, backend: str, collection: Collection
) -> None:
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}
    _set(kb, BROKEN)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE}
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}


def test_reindex_and_doctor_say_the_policy_cannot_be_read(
    kb: Path, cache: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _set(kb, BROKEN)
    (kb / "athenaeum.yaml").write_text("search_backend: fts5\n", encoding="utf-8")
    assert main(["reindex", "--path", str(kb), "--cache-dir", str(cache)]) == 0
    said = capsys.readouterr().err
    assert "relevance-policy.md" in said and "left out of the search index" in said
    assert "unknown verdict 'bogus'" in said

    def row() -> doctor.CheckResult:
        results = doctor.run_checks(facade_for(kb), cache_dir=cache, fetch=lambda *a, **k: None)
        return next(r for r in results if r.name == "relevance_policy")

    assert row().status == "fail"
    assert "unknown verdict 'bogus'" in row().detail
    _set(kb, NEVER_PERSON)
    assert main(["reindex", "--path", str(kb), "--cache-dir", str(cache)]) == 0
    assert "relevance-policy.md" not in capsys.readouterr().err
    assert row().status == "ok"
    _set(kb, None)
    assert row().status == "skip"


def test_enumeration_does_not_list_raw_notes_under_an_unreadable_policy(
    kb: Path, cache: Path
) -> None:
    def listed() -> set[str]:
        found = enumerate_entities(
            facade_for(kb),
            cache,
            entity_type="person",
            indexed_roots=resolve_extra_intake_roots(kb),
            config=load_config(kb),
        )
        return {hit["name"] for hit in found.hits}

    _set(kb, None)
    assert listed() == {"Grace Example", "quokkaperson"}
    _set(kb, BROKEN)
    assert listed() == {"Grace Example"}


# -- a policy that changed --------------------------------------------------


@pytest.mark.parametrize("earlier", [None, NEVER_TOOL, BROKEN])
def test_an_incremental_rebuild_drops_what_is_now_never(
    kb: Path, cache: Path, backend: str, collection: Collection, earlier: str | None
) -> None:
    _set(kb, earlier)
    _refresh(kb, cache, backend)
    collection.added.clear()
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}
    if backend == "vector" and earlier != BROKEN:
        assert not collection.added, "an unchanged page was embedded again"


def test_an_index_from_before_the_policy_was_recorded_is_checked(
    kb: Path, cache: Path, backend: str, collection: Collection
) -> None:
    """An earlier release kept no policy with the index, and could index without one."""
    _set(kb, None)
    _refresh(kb, cache, backend)
    for name in ("fts5-manifest.json", "vector-manifest.json"):
        path = cache / name
        if path.exists():
            manifest = search._load_manifest(path)
            assert manifest is not None
            manifest.pop("relevance_policy", None)
            search._manifest_state(path).put(manifest, expect=search.ANY, sort_keys=False)
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}


@pytest.mark.parametrize("looser", [None, NEVER_TOOL])
def test_a_looser_policy_brings_notes_back(
    kb: Path, cache: Path, backend: str, collection: Collection, looser: str | None
) -> None:
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    _set(kb, looser)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, PERSON, CONCEPT}


def test_a_one_file_build_does_not_vouch_for_the_other_notes(
    kb: Path, cache: Path, backend: str, collection: Collection
) -> None:
    """``remember``'s refresh reads one file, so the next full listing still checks the rest."""
    _set(kb, None)
    _refresh(kb, cache, backend)
    _set(kb, NEVER_PERSON)
    search.get_backend(backend).build_index(
        facade_for(kb),
        cache,
        indexed_roots=search.storage.resolve_indexed_surfaces(kb, load_config(kb)),
        full_rehash_max_age_days=float("inf"),
        only_files=[kb / "raw" / "claude-session" / CONCEPT],
        config=load_config(kb),
    )
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}


def test_a_one_file_build_under_a_reverted_policy_is_checked_again(
    kb: Path, cache: Path, backend: str, collection: Collection
) -> None:
    """A note one file's build let in under another policy does not outlast a revert."""
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    _set(kb, NEVER_TOOL)
    search.get_backend(backend).build_index(
        facade_for(kb),
        cache,
        indexed_roots=search.storage.resolve_indexed_surfaces(kb, load_config(kb)),
        full_rehash_max_age_days=float("inf"),
        only_files=[kb / "raw" / "claude-session" / PERSON],
        config=load_config(kb),
    )
    built = (
        {i.rsplit("/", 1)[-1] for i in collection.ids}
        if backend == "vector"
        else _fts5_names(cache)
    )
    assert PERSON in built
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    assert _indexed(cache, backend, collection) == {PAGE, CONCEPT}


@pytest.mark.parametrize("damage", [_a_folder, _a_dangling_link])
def test_doctor_fails_on_something_at_the_path_that_is_not_a_file(
    kb: Path, damage: Callable[[Path], None]
) -> None:
    damage(kb)
    found = doctor.check_relevance_policy(facade_for(kb))
    assert found.status == "fail"


def test_doctor_skips_when_there_is_no_policy_file(kb: Path) -> None:
    _set(kb, None)
    assert doctor.check_relevance_policy(facade_for(kb)).status == "skip"


def test_a_never_note_leaves_a_real_vector_index(kb: Path, cache: Path) -> None:
    """The one test here on chromadb itself (with the suite's offline embeddings)."""
    pytest.importorskip("chromadb")
    _set(kb, None)
    _refresh(kb, cache, "vector")

    def held() -> set[str]:
        found = search.VectorBackend().list_surface(cache, "claude-session")
        return {name.rsplit("/", 1)[-1] for name in found}

    assert held() == {PERSON, CONCEPT}
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, "vector")
    assert held() == {CONCEPT}


def _pending(kb: Path, cache: Path, backend: str) -> int:
    found = search.reindex_would_change(
        facade_for(kb), cache_dir=cache, config=load_config(kb), backend=backend
    )
    assert found is not None
    return int(found)


@pytest.mark.parametrize("change", [NEVER_PERSON, BROKEN, NEVER_TOOL])
def test_the_preview_sees_a_changed_policy_once(
    kb: Path, cache: Path, backend: str, collection: Collection, change: str
) -> None:
    """A session end reindexes only when the preview finds work."""
    _set(kb, None)
    _refresh(kb, cache, backend)
    assert _pending(kb, cache, backend) == 0
    _set(kb, change)
    assert _pending(kb, cache, backend) > 0
    _refresh(kb, cache, backend)
    assert _pending(kb, cache, backend) == 0


# -- reads ------------------------------------------------------------------


def _reads(monkeypatch: pytest.MonkeyPatch, run: Callable[[], None]) -> list[str]:
    seen: list[str] = []
    real = search.ScanStore.read_many

    def spy(self: Any, keys: Any) -> Any:
        keys = list(keys)
        seen.extend(key.key.rsplit("/", 1)[-1] for key in keys)
        return real(self, keys)

    with monkeypatch.context() as patch:
        patch.setattr(search.ScanStore, "read_many", spy)
        run()
    return sorted(seen)


def test_an_unchanged_policy_reads_no_more_than_before(
    kb: Path,
    cache: Path,
    backend: str,
    collection: Collection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the note the policy keeps out, which no manifest names, is read again."""
    _set(kb, NEVER_PERSON)
    _refresh(kb, cache, backend)
    once = [PERSON] * (2 if backend == "vector" else 1)
    for _ in range(2):
        assert _reads(monkeypatch, lambda: _refresh(kb, cache, backend)) == once
    assert _reads(monkeypatch, lambda: _pending(kb, cache, backend)) == [PERSON]


def test_with_no_policy_an_unchanged_corpus_is_not_read(
    kb: Path,
    cache: Path,
    backend: str,
    collection: Collection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(kb, None)
    _refresh(kb, cache, backend)
    assert _reads(monkeypatch, lambda: _refresh(kb, cache, backend)) == []
