# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3919: the per-file compile takes a store and a location, never a folder."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import access, storage
from athenaeum.cli import main
from athenaeum.compile_file import _apply_tier3_results, process_one
from athenaeum.librarian import RawFileOverBudgetError, _compile_store, run
from athenaeum.models import EscalationItem, ProcessingResult, RawFile, TokenUsage
from athenaeum.spend_settings import DEFAULT_CLASSIFY_MODEL
from athenaeum.storage import AccessDenied, StorageFacade, facade_for, location_of
from tests.store_support import wiki_index
from tests.test_batch_mode import _FakeClient, _scripted_responder
from tests.test_structured_upsert import CONFIG as UPSERT_CONFIG
from tests.test_structured_upsert import FULL_RAW, LINK_ONLY_PAGE, TYPES, UID


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    return root


def _raw(root: Path) -> RawFile:
    return RawFile(
        path=root / "raw.md", source="sessions", timestamp="", uuid8="", reader=MagicMock()
    )


def test_process_one_refuses_a_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = _raw(root)
    with pytest.raises(TypeError, match=r"store must be an open StorageFacade"):
        process_one(
            raw,
            object(),  # type: ignore[arg-type]  # never reached
            root / "wiki",  # type: ignore[arg-type]
            None,
            [],
            [],
            [],
        )


def test_tier3_results_refuse_a_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = _raw(root)
    with pytest.raises(TypeError, match=r"store must be an open StorageFacade"):
        _apply_tier3_results(
            ProcessingResult(raw_file=raw),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[],
            store=root / "wiki",  # type: ignore[arg-type]
            index=object(),  # type: ignore[arg-type]  # never reached
            config=None,
        )


def test_entity_loop_compiles_the_default_wiki_of_the_run_folder(tmp_path: Path) -> None:
    root = _root(tmp_path)
    ctx = SimpleNamespace(wiki_root=root / "wiki", knowledge_root=root, config=None)
    with _compile_store(ctx) as (store, location):
        assert isinstance(store, StorageFacade)
        assert store.directory().resolve() == root.resolve()
        assert location == location_of(store, root / "wiki", "wiki")


def test_entity_loop_refuses_a_wiki_that_is_no_location(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "other").mkdir()
    ctx = SimpleNamespace(wiki_root=root / "other", knowledge_root=root, config=None)
    with pytest.raises(TypeError, match=r"is not the wiki/ folder"):
        with _compile_store(ctx):
            pass


def test_tier3_escalations_go_to_the_named_surface_only(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config: dict[str, Any] = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "shared"}},
        }
    }
    from athenaeum import storage
    from athenaeum.request_context import RequestContext

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(config, root, create=True)
    try:
        surface = root / "shared"
        surface.mkdir(exist_ok=True)
        raw = _raw(root)
        item = EscalationItem("sessions/a.md", "Acme", "ambiguous", "Which one?")
        index = wiki_index(root / "wiki", reader=store.content_reader())
        _apply_tier3_results(
            ProcessingResult(raw_file=raw),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[item],
            store=store,
            wiki_location=location_of(store, surface, "wiki"),
            index=index,
            config=config,
        )
        assert "Which one?" in (surface / "_pending_questions.md").read_text("utf-8")
        assert not (root / "wiki" / "_pending_questions.md").exists()
    finally:
        storage.close_facade(store)


def test_run_fails_once_for_a_wiki_that_is_no_location(tmp_path: Path) -> None:
    root = _root(tmp_path)
    raw = root / "raw" / "sessions" / "20260101T000000Z-aaaaaaaa.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("A note.\n", encoding="utf-8")
    (root / "other").mkdir()
    code = main(
        ["run", "--knowledge-root", str(root), "--wiki-root", str(root / "other"), "--dry-run"]
    )
    assert code == 1
    assert not list(root.rglob("*stuck*"))


def test_tier3_results_read_config_at_the_knowledge_root_for_a_nested_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    surface = root / "kb" / "shared"
    surface.mkdir(parents=True)
    config: dict[str, Any] = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "kb/shared"}},
        }
    }
    from athenaeum import compile_file, storage
    from athenaeum.request_context import RequestContext

    loaded: list[Path] = []
    original = compile_file.load_config

    def _load(folder: Path) -> dict[str, Any]:
        loaded.append(Path(folder))
        return original(folder)

    monkeypatch.setattr(compile_file, "load_config", _load)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(config, root, create=True)
    try:
        _apply_tier3_results(
            ProcessingResult(raw_file=_raw(root)),
            new_entities=[],
            pending_updates=[],
            updated_uids=[],
            escalations=[EscalationItem("sessions/a.md", "Acme", "ambiguous", "Which one?")],
            store=store,
            wiki_location=location_of(store, surface, "wiki"),
            index=wiki_index(root / "wiki", reader=store.content_reader()),
            config=None,
        )
        assert loaded and set(loaded) == {store.directory()}
        assert "Which one?" in (surface / "_pending_questions.md").read_text("utf-8")
    finally:
        storage.close_facade(store)


def _config_granting(rights: list[str] | None) -> dict[str, Any]:
    """No ``access:`` block for ``None``, else the owner is granted *rights* on the store."""
    config: dict[str, Any] = {"storage": {"history": "none"}}
    if rights is not None:
        config["access"] = {
            "version": 2,
            "operator": "person:ada",
            "stores": {"main": {"location": storage.DEFAULT_ADAPTER_NAME}},
            "grants": [{"to": "owner", "rights": rights, "on": "main"}],
        }
    return config


_WRITER = ["read", "write", "compile", "approve"]


@contextlib.contextmanager
def _held(root: Path, rights: list[str] | None) -> Any:
    """A command-line caller holding a store opened with *rights*."""
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(_config_granting(rights), root)
        try:
            yield store
        finally:
            storage.close_facade(store)


def _compile_note(root: Path, store: StorageFacade, rights: list[str] | None) -> None:
    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("Standalone fact about WidgetA gadget.\n", encoding="utf-8")
    reader = store.content_reader()
    raw = RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader)
    process_one(
        raw,
        wiki_index(root / "wiki", reader=reader),
        store,
        _FakeClient(_scripted_responder),
        ["concept"],
        [],
        ["internal"],
        usage=TokenUsage(),
        config=_config_granting(rights),
    )


def _pages(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "wiki").glob("*.md") if not p.name.startswith("_"))


@pytest.fixture
def _no_embedder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("athenaeum.entity_resolution.embed_texts", lambda texts: None)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))


@pytest.mark.usefixtures("_no_embedder")
@pytest.mark.parametrize("minted", [False, True], ids=["first-compile", "key-exists"])
@pytest.mark.parametrize("held", [None, _WRITER], ids=["held-no-policy", "held-permissive"])
def test_a_write_the_call_config_denies_is_refused(
    tmp_path: Path, held: list[str] | None, minted: bool
) -> None:
    root = _root(tmp_path)
    with _held(root, held) as store:
        if minted:
            _compile_note(root, store, held)
            # The same note again is done already (athenaeum#4562): forget that it is.
            (root / "wiki" / "_note_progress.json").unlink()
        before = _pages(root)
        with pytest.raises(AccessDenied):
            _compile_note(root, store, ["read"])
    assert _pages(root) == before


@pytest.mark.usefixtures("_no_embedder")
def test_a_write_the_store_denies_is_refused_under_a_permissive_call_config(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    with _held(root, ["read"]) as store, pytest.raises(AccessDenied):
        _compile_note(root, store, None)
    assert _pages(root) == []


@pytest.mark.usefixtures("_no_embedder")
def test_a_write_both_allow_is_made(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with _held(root, _WRITER) as store:
        _compile_note(root, store, _WRITER)
    assert len(_pages(root)) == 1


@pytest.mark.usefixtures("_no_embedder")
def test_tier3_results_refuse_what_the_call_config_denies(tmp_path: Path) -> None:
    root = _root(tmp_path)
    with _held(root, None) as store:
        with pytest.raises(AccessDenied):
            _apply_tier3_results(
                ProcessingResult(raw_file=_raw(root)),
                new_entities=[],
                pending_updates=[],
                updated_uids=[],
                escalations=[
                    EscalationItem(
                        raw_ref="sessions/a.md",
                        entity_name="Acme",
                        conflict_type="ambiguous",
                        description="Which one?",
                    )
                ],
                store=store,
                index=wiki_index(root / "wiki", reader=store.content_reader()),
                config=_config_granting(["read"]),
            )
    assert not (root / "wiki" / "_pending_questions.md").exists()


@pytest.mark.parametrize("surface_root", ["kb/shared", "../elsewhere"])
def test_run_refuses_a_surface_not_directly_under_the_root_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface_root: str
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = _root(tmp_path)
    surface = root / surface_root
    surface.mkdir(parents=True)
    note = root / "raw" / "sessions" / "20261201T000000Z-aaaa1111.md"
    note.parent.mkdir(parents=True)
    note.write_text("Met with Alice.\n", encoding="utf-8")
    (root / "athenaeum.yaml").write_text(
        "storage:\n  history: none\n  adapters:\n    shared:\n"
        f"      backing_store: markdown\n      surface_root: {surface_root}\n",
        encoding="utf-8",
    )
    compiled: list[str] = []
    monkeypatch.setattr(
        "athenaeum.librarian.process_one", lambda raw, *a, **k: compiled.append(raw.ref)
    )
    stats: dict = {}
    store = facade_for(root)
    code = run(store, wiki_location="shared", out_run_stats=stats)
    assert code == 1
    assert compiled == []
    assert stats.get("stuck_files", []) == []
    assert not list(root.rglob("*stuck*"))


_SURFACE_CONFIG = (
    "storage:\n  history: none\n  mapping:\n    pii: excluded\n  routes:\n"
    "    - page_type: person\n      fields: [emails, phones, former_emails, alt_emails]\n"
    "      to: [excluded]\n  adapters:\n"
    "    shared:\n      backing_store: markdown\n      surface_root: shared\n"
)
_CONTACT_RECORD = (
    "---\nuid: '19052'\nname: Alex Example\npii: true\nemails:\n  - alex@example.org\n---\n\nx\n"
)
_BOUNCE_NOTE = (
    "---\nobserved_at: 2026-08-05\nsource: script:bounce-relay\n---\n\n"
    "alex@example.org hard-bounced. Diagnostic: 550 5.1.1 user unknown.\n"
)


def _responder(params: dict[str, Any]) -> str:
    """The scripted responses, plus one declined address-named entity."""
    text = params["messages"][0]["content"]
    if "ADDRESSED" in text and params["model"] == DEFAULT_CLASSIFY_MODEL:
        return json.dumps(
            [
                {
                    "name": "someone@example.org",
                    "entity_type": "concept",
                    "tags": [],
                    "access": "internal",
                    "observations": "ADDRESSED",
                }
            ]
        )
    return _scripted_responder(params)


@pytest.mark.usefixtures("_no_embedder")
@pytest.mark.parametrize("batch_mode", [False, True], ids=["live", "batch"])
def test_run_into_a_surface_puts_each_kind_of_write_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_mode: bool
) -> None:
    """With a surface directly under the root, an update and the questions land in the
    surface, a new page where its type is routed (the default wiki), and a bounce note
    creates no second contact record beside the one that lists the address."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    # A run defers name-gated files without an embedder; no other page is near any name.
    monkeypatch.setattr(
        "athenaeum.entity_resolution.embed_texts", lambda texts: [[1.0, 0.0] for _ in texts]
    )
    client = _FakeClient(_responder)
    monkeypatch.setattr("anthropic.Anthropic", lambda *a, **k: client)
    root = _root(tmp_path)
    surface = root / "shared"
    surface.mkdir()
    (root / "athenaeum.yaml").write_text(_SURFACE_CONFIG, encoding="utf-8")
    existing = surface / "u1-gizmo.md"
    existing.write_text(
        "---\nuid: u1\nname: Gizmo Project\ntype: concept\naccess: internal\n---\n\nOld.\n",
        encoding="utf-8",
    )
    record = root / "excluded" / "alex-example.md"
    record.parent.mkdir()
    record.write_text(_CONTACT_RECORD, encoding="utf-8")
    sessions = root / "raw" / "sessions"
    sessions.mkdir(parents=True)
    for stamp, body in (
        ("20261201T000000Z-aaaa0001", _BOUNCE_NOTE),
        ("20261201T000000Z-aaaa0002", "Standalone fact about WidgetA gadget.\n"),
        ("20261201T000000Z-aaaa0003", "ADDRESSED fact.\n"),
        ("20261201T000000Z-aaaa0004", "Standalone news about Gizmo Project.\n"),
    ):
        (sessions / f"{stamp}.md").write_text(body, encoding="utf-8")

    store = facade_for(root)
    code = run(
        store,
        wiki_location=location_of(store, surface, "wiki"),
        batch_mode=batch_mode,
    )

    assert code == 0
    assert bool(client.batches.submitted) is batch_mode
    assert [p.name for p in record.parent.glob("*.md")] == [record.name]
    if not batch_mode:  # the batch transport has no Tier 0 bounce mark
        assert "550 5.1.1" in record.read_text(encoding="utf-8")
    assert "Merged note from" in existing.read_text(encoding="utf-8")
    assert list((root / "wiki").glob("*widgeta*.md"))
    assert not list(surface.glob("*widgeta*.md"))
    queue = (surface / "_pending_questions.md").read_text("utf-8")
    assert 'Entity: "[sensitive:contact-details:' in queue
    assert not (root / "wiki" / "_pending_questions.md").exists()
    assert not (root / "wiki" / "u1-gizmo.md").exists()


_PATHS = {
    "no-actions": ["someone@example.org"],
    "over-budget": ["someone@example.org", "WidgetA", "WidgetB"],
    "complete": ["someone@example.org", "WidgetA"],
}


@pytest.mark.usefixtures("_no_embedder")
@pytest.mark.parametrize("path", list(_PATHS))
def test_each_tier3_write_of_process_one_goes_to_the_named_surface(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Every way out of ``process_one`` that writes passes its ``wiki_location`` on."""
    monkeypatch.setattr(
        "athenaeum.entity_resolution.embed_texts", lambda texts: [[1.0, 0.0] for _ in texts]
    )
    root = _root(tmp_path)
    surface = root / "shared"
    surface.mkdir()
    config = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "shared"}},
        }
    }

    def _names(params: dict[str, Any]) -> str:
        if params["model"] != DEFAULT_CLASSIFY_MODEL:
            return _scripted_responder(params)
        return json.dumps(
            [
                {
                    "name": name,
                    "entity_type": "concept",
                    "tags": [],
                    "access": "internal",
                    "observations": f"Facts about {name}.",
                }
                for name in _PATHS[path]
            ]
        )

    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True)
    note.write_text("A note.\n", encoding="utf-8")
    store = storage.open_facade(config, root)
    try:
        reader = store.content_reader()
        raw = RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader)
        outcome = (
            pytest.raises(RawFileOverBudgetError)
            if path == "over-budget"
            else contextlib.nullcontext()
        )
        with outcome:
            process_one(
                raw,
                storage.load_entity_index(store, reader=reader, location="shared"),
                store,
                _FakeClient(_names),
                ["concept"],
                [],
                ["internal"],
                usage=TokenUsage(),
                config=config,
                wiki_location="shared",
                max_api_calls_for_file=1 if path == "over-budget" else None,
            )
    finally:
        storage.close_facade(store)

    queue = (surface / "_pending_questions.md").read_text("utf-8")
    assert 'Entity: "[sensitive:contact-details:' in queue
    assert not (root / "wiki" / "_pending_questions.md").exists()


_TIER0_NOTES = {
    "passthrough": "---\nuid: pt1\ntype: concept\nname: Passthrough Page\n---\nBody.\n",
    "upsert": FULL_RAW,
    "bounce": _BOUNCE_NOTE,
}


@pytest.mark.usefixtures("_no_embedder")
@pytest.mark.parametrize("exit_", list(_TIER0_NOTES))
def test_a_tier0_write_the_call_config_denies_is_refused(tmp_path: Path, exit_: str) -> None:
    """The exits that write before any model call are refused the same way."""
    root = _root(tmp_path)
    if exit_ == "upsert":
        (root / "wiki" / f"{UID}.md").write_text(LINK_ONLY_PAGE, encoding="utf-8")
    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True)
    note.write_text(_TIER0_NOTES[exit_], encoding="utf-8")
    pages = {p.name: p.read_bytes() for p in (root / "wiki").glob("*.md")}
    call = dict(UPSERT_CONFIG) if exit_ == "upsert" else {}
    call["storage"] = {"history": "none", **call.get("storage", {})}
    call["access"] = _config_granting(["read"])["access"]
    with _held(root, _WRITER) as store, pytest.raises(AccessDenied):
        reader = store.content_reader()
        process_one(
            RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader),
            wiki_index(root / "wiki", reader=reader),
            store,
            MagicMock(),
            TYPES if exit_ == "upsert" else ["concept", "person"],
            [],
            ["internal"],
            usage=TokenUsage(),
            config=call,
        )
    assert {p.name: p.read_bytes() for p in (root / "wiki").glob("*.md")} == pages


@pytest.mark.usefixtures("_no_embedder")
def test_a_call_config_that_does_not_declare_the_surface_still_compiles_into_it(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    surface = root / "shared"
    surface.mkdir()
    held = {
        "storage": {
            "history": "none",
            "adapters": {"shared": {"backing_store": "markdown", "surface_root": "shared"}},
        }
    }
    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        "---\nuid: pt1\ntype: concept\nname: Passthrough Page\n---\nBody.\n", encoding="utf-8"
    )
    store = storage.open_facade(held, root)
    try:
        reader = store.content_reader()
        result = process_one(
            RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader),
            storage.load_entity_index(store, reader=reader, location="shared"),
            store,
            MagicMock(),
            ["concept"],
            [],
            ["internal"],
            usage=TokenUsage(),
            config={"storage": {"history": "none"}},
            wiki_location="shared",
        )
    finally:
        storage.close_facade(store)
    assert [e.name for e in result.created] == ["Passthrough Page"]


@pytest.mark.usefixtures("_no_embedder")
def test_no_call_config_reads_the_denial_in_athenaeum_yaml(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "athenaeum.yaml").write_text(
        json.dumps(_config_granting(["read"])), encoding="utf-8"
    )
    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True)
    note.write_text(
        "---\nuid: pt1\ntype: concept\nname: Passthrough Page\n---\nBody.\n", encoding="utf-8"
    )
    with _held(root, None) as store, pytest.raises(AccessDenied):
        reader = store.content_reader()
        process_one(
            RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader),
            wiki_index(root / "wiki", reader=reader),
            store,
            MagicMock(),
            ["concept"],
            [],
            ["internal"],
            usage=TokenUsage(),
            config=None,
        )
    assert _pages(root) == []


_SHARED = {"backing_store": "markdown", "surface_root": "shared"}


def _surface_config(**adapter: Any) -> dict[str, Any]:
    return {"storage": {"history": "none", "adapters": {"shared": {**_SHARED, **adapter}}}}


def _compile_into_surface(root: Path, store: StorageFacade, body: str, config: Any) -> Any:
    note = root / "raw" / "s" / "a.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(body, encoding="utf-8")
    reader = store.content_reader()
    return process_one(
        RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader),
        storage.load_entity_index(store, reader=reader, location="shared"),
        store,
        _FakeClient(_scripted_responder),
        ["concept"],
        [],
        ["internal"],
        usage=TokenUsage(),
        config=config,
        wiki_location="shared",
    )


@pytest.mark.usefixtures("_no_embedder")
def test_a_new_page_compiles_when_the_call_config_does_not_declare_the_surface(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    (root / "shared").mkdir()
    store = storage.open_facade(_surface_config(), root)
    try:
        result = _compile_into_surface(
            root,
            store,
            "Standalone fact about WidgetA gadget.\n",
            {"storage": {"history": "none"}},
        )
    finally:
        storage.close_facade(store)
    assert [e.name for e in result.created] == ["WidgetA"]


@pytest.mark.usefixtures("_no_embedder")
def test_read_only_in_the_call_config_holds_for_a_surface_the_store_may_write(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    surface = root / "shared"
    surface.mkdir()
    store = storage.open_facade(_surface_config(), root)
    try:
        with pytest.raises(AccessDenied, match="read_only"):
            _compile_into_surface(
                root,
                store,
                "---\nuid: pt1\ntype: concept\nname: Passthrough Page\n---\nBody.\n",
                _surface_config(read_only=True),
            )
    finally:
        storage.close_facade(store)
    assert not list(surface.glob("*.md"))


@pytest.mark.usefixtures("_no_embedder")
def test_a_store_opened_outside_authorizing_does_not_stand_in_for_the_policy(
    tmp_path: Path,
) -> None:
    """The same settings, but the held store enforces no policy (athenaeum#3919)."""
    root = _root(tmp_path)
    config = _config_granting(["read"])
    store = storage.open_facade(config, root)
    try:
        with storage.acting_as(access.context.cli()), access.authorizing():
            with pytest.raises(AccessDenied):
                _compile_note(root, store, ["read"])
    finally:
        storage.close_facade(store)
    assert _pages(root) == []


@pytest.mark.usefixtures("_no_embedder")
def test_settings_changed_after_the_store_opened_are_enforced(tmp_path: Path) -> None:
    root = _root(tmp_path)
    config = _config_granting(None)
    with storage.acting_as(access.context.cli()), access.authorizing():
        store = storage.open_facade(config, root)
        try:
            config["access"] = _config_granting(["read"])["access"]
            reader = store.content_reader()
            note = root / "raw" / "s" / "a.md"
            note.parent.mkdir(parents=True)
            note.write_text("Standalone fact about WidgetA gadget.\n", encoding="utf-8")
            with pytest.raises(AccessDenied):
                process_one(
                    RawFile(path=note, source="s", timestamp="", uuid8="", reader=reader),
                    wiki_index(root / "wiki", reader=reader),
                    store,
                    _FakeClient(_scripted_responder),
                    ["concept"],
                    [],
                    ["internal"],
                    usage=TokenUsage(),
                    config=config,
                )
        finally:
            storage.close_facade(store)
    assert _pages(root) == []
