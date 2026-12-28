# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3860: the librarian per-file compile and entity-tier writers are bound.

One test per entry point of group G13 (``process_one``, ``_apply_tier3_results``,
``_run_entity_tier_phase`` and ``_run_pending_batch_collect_phase``). Each drives the REAL
function inside ``record_unbound_writes``, asserts the write happened and that none of
the group's rows (the write sites the unbound-view inventory names) took the unbound
branch. ``test_negative_control_*`` hide every owning store from the views and show the
recorder then sees the same runs write unbound, so the assertions can fail.

A row is a ``(module, function)`` write site, not a whole module: ``librarian.py`` and
``rules.py`` also hold other groups' writers, which this group does not own.
"""

from __future__ import annotations

import contextlib
import dataclasses
import gc
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import batch_state, compile_file, storage
from athenaeum import librarian as librarian_mod
from athenaeum.compile_file import _apply_tier3_results, process_one
from athenaeum.librarian import RunContext, run
from athenaeum.models import (
    ClassifiedEntity,
    ProcessingResult,
    RawFile,
    TokenUsage,
    WikiEntity,
)
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import facade_for, wiki_dir
from tests.reader_support import facade_over
from tests.store_support import unopened_store, wiki_index, wiki_store
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse: _spill_a_classify_batch opens stores under it)
    _patch_uids,
    _release_store_over,
    _scripted_responder,
    _seed_root,
    _spill_a_classify_batch,
)
from tests.test_structured_upsert import (
    CONFIG as UPSERT_CONFIG,
)
from tests.test_structured_upsert import (
    FULL_RAW as UPSERT_RAW,
)
from tests.test_structured_upsert import (
    LINK_ONLY_PAGE as UPSERT_PAGE,
)
from tests.test_structured_upsert import (
    TYPES as UPSERT_TYPES,
)
from tests.test_structured_upsert import (
    UID as UPSERT_UID,
)
from tests.unbound_writes import UnboundWrites, record_unbound_writes, refusal_off

#: The write sites of the group's rows: ``(module under src/athenaeum, function)``.
_ROWS = frozenset(
    {
        ("batch.py", "process_batch_run"),
        ("field_constraints.py", "guard_entity_field_constraints"),
        ("intake.py", "tier0_passthrough"),
        ("compile_io.py", "write_page_text"),
        ("rules.py", "preserve_raw_file"),
        ("schema_amendment_proposals.py", "_append_jsonl_line"),
        ("structured_upsert.py", "tier0_structured_upsert"),
        ("wiki_write_guard.py", "guard_entity_write_type"),
    }
)

_VALID_ACCESS = ["open", "internal", "confidential", "personal"]


def _settle(root: Path | None = None) -> None:
    """Drop every store set-up opened, so only the entry point can open one."""
    with facade_mod._RETAINED_LOCK:
        facade_mod._RETAINED.clear()
    gc.collect()
    if root is not None:
        live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
        assert not live, f"set-up left {len(live)} live store(s) on {root}"


@pytest.fixture(autouse=True)
def _fresh_stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start with no store open, and keep none a step opens: only the entry point's own counts.

    A step inside an entry point can open a store and keep it for later steps (a content
    reader does), which would bind the writes after it by luck: the kept store is the
    oldest the registry drops. Keeping none makes the entry point's own store the only
    owner.
    """
    monkeypatch.setattr(facade_mod, "_RETAINED_MAX", 0)
    _settle()
    yield
    _settle()


@pytest.fixture
def reader(tmp_path: Path) -> Iterator[Any]:
    """A content reader over *tmp_path* whose store owns no directory view.

    The shared ``content_reader`` fixture keeps a registered store open on the scratch
    directory, and a registered store owns every view below it: the run would then
    look bound whatever the entry point did. This reader's store is dropped from the
    registry, so it reads and nothing more.
    """
    store = facade_over(tmp_path)
    facade_mod._OPEN_FACADES.discard(store)
    yield store.content_reader()
    del store


def _assert_bound(writes: UnboundWrites) -> None:
    unbound = [w for w in writes.writes if w.site in _ROWS]
    assert not unbound, writes.describe()


def _raw_at(path: Path, reader: Any, source: str = "sessions") -> RawFile:
    return RawFile(path=path, source=source, timestamp="", uuid8="", reader=reader)


def _knowledge(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    wiki = root / "wiki"
    wiki.mkdir(parents=True)
    return root, wiki


def _stub_tier2(monkeypatch: pytest.MonkeyPatch, *entities: ClassifiedEntity) -> None:
    monkeypatch.setattr("athenaeum.compile_file.tier2_classify", lambda *_a, **_k: list(entities))


def _write_client(text: str) -> MagicMock:
    client = MagicMock()
    client.messages.create.return_value = MagicMock(content=[MagicMock(text=text)])
    return client


def _process(raw: RawFile, wiki: Path, reader: Any, **kw: Any) -> ProcessingResult:
    kw.setdefault("config", None)
    kw.setdefault("usage", TokenUsage())
    return process_one(
        raw,
        wiki_index(wiki, reader=reader),
        wiki_store(wiki),
        kw.pop("client", MagicMock()),
        valid_types=kw.pop("valid_types", ["person", "company", "concept", "session"]),
        valid_tags=[],
        valid_access=_VALID_ACCESS,
        **kw,
    )


# ---------------------------------------------------------------------------
# process_one
# ---------------------------------------------------------------------------


def _passthrough(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    path = root / "raw" / "sessions" / "note.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        "---\nuid: pt1\ntype: concept\nname: Passthrough Page\n---\nBody.\n", encoding="utf-8"
    )

    def run_() -> None:
        result = _process(_raw_at(path, reader), wiki, reader)  # intake.tier0_passthrough: put
        assert [e.name for e in result.created] == ["Passthrough Page"]
        assert list(wiki.glob("*passthrough-page.md"))

    return root, run_


def _structured_upsert(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    (wiki / f"{UPSERT_UID}.md").write_text(UPSERT_PAGE, encoding="utf-8")
    path = root / "raw" / "recipes" / "r1.md"
    path.parent.mkdir(parents=True)
    path.write_text(UPSERT_RAW, encoding="utf-8")

    def run_() -> None:
        result = _process(  # structured_upsert.tier0_structured_upsert: put
            _raw_at(path, reader, "recipes"),
            wiki,
            reader,
            valid_types=UPSERT_TYPES,
            config=UPSERT_CONFIG,
        )
        assert result.updated == [UPSERT_UID]

    return root, run_


def _schema_misfit(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    from tests.test_structured_upsert import (
        FIELD_GROUP_CONFIG,
        PERSON_PAGE,
        PERSON_TYPES,
        PERSON_UID,
        _second_deal_raw,
    )

    root, wiki = _knowledge(tmp_path)
    (wiki / f"{PERSON_UID}.md").write_text(PERSON_PAGE, encoding="utf-8")
    path = root / "raw" / "crm" / "deal2.md"
    path.parent.mkdir(parents=True)
    path.write_text(_second_deal_raw(), encoding="utf-8")

    def run_() -> None:
        result = _process(  # schema_amendment_proposals._append_jsonl_line: append
            _raw_at(path, reader, "crm"),
            wiki,
            reader,
            valid_types=PERSON_TYPES,
            config=FIELD_GROUP_CONFIG,
        )
        assert result.skipped == ["structured-upsert-field-group-misfit"]
        assert list(wiki.glob("_schema_amendment*"))

    return root, run_


def _tier3_create(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    path = root / "raw" / "sessions" / "note.md"
    path.parent.mkdir(parents=True)
    path.write_text("Widget Inc shipped a release today.\n", encoding="utf-8")
    _stub_tier2(
        mp,
        ClassifiedEntity(
            name="Widget Inc",
            entity_type="company",
            tags=[],
            access="internal",
            is_new=True,
            existing_uid=None,
            observations="Widget Inc shipped a release today.",
        ),
    )
    write = _write_client("# Widget Inc\n\nShipped a release today.[^1]\n\n[^1]: sessions/note.md")

    def run_() -> None:
        result = _process(  # compile_io.write_page_text: put
            _raw_at(path, reader), wiki, reader, write_client=write
        )
        assert [e.name for e in result.created] == ["Widget Inc"]
        assert list(wiki.glob("*widget-inc.md"))

    return root, run_


def _oversize_log_demote(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    page = wiki / "cccc3333-huge-log.md"
    page.write_text(
        "---\nuid: cccc3333\ntype: session\nname: Huge Log\n---\n\n"
        + "Detailed log content, one long undifferentiated stream. " * 300,
        encoding="utf-8",
    )
    path = root / "raw" / "sessions" / "note.md"
    path.parent.mkdir(parents=True)
    path.write_text("More about Huge Log today.\n", encoding="utf-8")
    _stub_tier2(
        mp,
        ClassifiedEntity(
            name="Huge Log",
            entity_type="session",
            tags=[],
            access="internal",
            is_new=False,
            existing_uid="cccc3333",
            observations="More about Huge Log today.",
        ),
    )
    config = {"librarian": {"oversize_page_action": "log_demote", "preserved_log_dir": "logs"}}

    def run_() -> None:
        result = _process(  # rules.preserve_raw_file: move
            _raw_at(path, reader), wiki, reader, write_client=MagicMock(), config=config
        )
        assert result.escalated  # the demote is surfaced
        assert not page.exists()
        assert list((root / "logs").rglob("*huge-log.md"))

    return root, run_


# ---------------------------------------------------------------------------
# _apply_tier3_results
# ---------------------------------------------------------------------------


def _apply(wiki: Path, reader: Any, **kw: Any) -> ProcessingResult:
    result = ProcessingResult(raw_file=_raw_at(wiki.parent / "raw.md", reader))
    _apply_tier3_results(
        result,
        new_entities=kw.pop("new_entities", []),
        pending_updates=kw.pop("pending_updates", []),
        updated_uids=kw.pop("updated_uids", []),
        escalations=[],
        store=wiki_store(wiki),
        index=wiki_index(wiki, reader=reader),
        config=None,
    )
    return result


def _field_constraint_refusal(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    (wiki / "_schema").mkdir()
    (wiki / "_schema" / "field-constraints.md").write_text(
        "# Field Constraints\n\n"
        "| Type | Field | Rule | Pattern |\n|------|-------|------|---------|\n"
        "| company | body | deny-pattern | [\\w.+-]+@[\\w-]+\\.[\\w.-]+ |\n",
        encoding="utf-8",
    )
    entity = WikiEntity(
        uid="abc12345", type="company", name="Acme Corp", body="Mail bob@example.com."
    )

    def run_() -> None:
        result = _apply(wiki, reader, new_entities=[entity])  # put (parked copy) + append
        assert result.field_constraint_rejected == 1
        assert (wiki / "_field_constraint_rejected" / entity.filename).exists()

    return root, run_


def _type_guard_refusal(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    rogue = WikiEntity(uid="dead1234", type="issue", name="Some Issue", body="body")

    def run_() -> None:
        result = _apply(wiki, reader, new_entities=[rogue])  # put (parked copy) + append
        assert result.type_rejected == 1
        assert (wiki / "_type_rejected" / rogue.filename).exists()

    return root, run_


def _merge_write(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    root, wiki = _knowledge(tmp_path)
    page = wiki / "abc12345-acme-corp.md"
    page.write_text("---\nuid: abc12345\ntype: company\nname: Acme Corp\n---\n\nOld.\n", "utf-8")
    new = "---\nuid: abc12345\ntype: company\nname: Acme Corp\n---\n\nNew.\n"

    def run_() -> None:
        result = _apply(  # compile_io.write_page_text: put
            wiki, reader, pending_updates=[(page, new)], updated_uids=["abc12345"]
        )
        assert result.updated == ["abc12345"]
        assert page.read_text("utf-8") == new

    return root, run_


# ---------------------------------------------------------------------------
# batch transport: _run_entity_tier_phase, _run_pending_batch_collect_phase
# ---------------------------------------------------------------------------

_BATCH_RAW = ["Standalone fact about WidgetAlpha gadget.\n"]


def _entity_phase_batch(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    import anthropic as anthropic_mod

    root = _seed_root(tmp_path, "batch", _BATCH_RAW)
    _clean_env(mp)
    _patch_uids(mp)
    mp.setattr(RunContext, "content_reader", lambda self: reader)
    client = _FakeClient(_scripted_responder, allow_sync=False)
    mp.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

    def run_() -> None:
        code = run(  # batch.process_batch_run: put (page) + delete (raw)
            facade_for(root),
            batch_mode=True,
        )
        assert code == 0
        assert list((root / "wiki").glob("*widgetalpha*.md"))
        assert not list((root / "raw" / "sessions").glob("2024*.md"))

    return root, run_


def _collect_phase(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    import anthropic as anthropic_mod

    _patch_uids(mp)
    root, cache_dir, client, _usage, _raws = _spill_a_classify_batch(
        tmp_path, "collect", _BATCH_RAW, content_reader=reader
    )
    _release_store_over(root)  # set-up keeps no store: only the entry point's own counts
    mp.setattr(batch_state, "resolve_cache_dir", lambda: cache_dir)
    mp.setattr(RunContext, "content_reader", lambda self: reader)
    _clean_env(mp)
    mp.setattr(anthropic_mod, "Anthropic", lambda **kw: client)

    def run_() -> None:
        code = run(  # collected batch: process_batch_run-style put + raw delete
            facade_for(root),
            batch_mode=True,
        )
        assert code == 0
        assert list((root / "wiki").glob("*widgetalpha*.md"))
        assert not list((root / "raw" / "sessions").glob("2024*.md"))

    return root, run_


Scenario = Callable[[Path, Any, pytest.MonkeyPatch], tuple[Path, Callable[[], None]]]

_SCENARIOS: dict[str, Scenario] = {
    "process_one:tier0_passthrough": _passthrough,
    "process_one:tier0_structured_upsert": _structured_upsert,
    "process_one:schema_amendment_append": _schema_misfit,
    "process_one:tier3_create": _tier3_create,
    "process_one:oversize_log_demote": _oversize_log_demote,
    "_apply_tier3_results:field_constraint_refusal": _field_constraint_refusal,
    "_apply_tier3_results:type_guard_refusal": _type_guard_refusal,
    "_apply_tier3_results:merge_write": _merge_write,
    "_run_entity_tier_phase:batch_run": _entity_phase_batch,
    "_run_pending_batch_collect_phase:collect": _collect_phase,
}

#: What each scenario must show on the unbound branch once the store is hidden: the
#: control only counts when it sees the row the scenario is there to cover.
_EXPECTED_ROWS = {
    "process_one:tier0_passthrough": {("intake.py", "tier0_passthrough")},
    "process_one:tier0_structured_upsert": {("structured_upsert.py", "tier0_structured_upsert")},
    "process_one:schema_amendment_append": {
        ("schema_amendment_proposals.py", "_append_jsonl_line")
    },
    "process_one:tier3_create": {("compile_io.py", "write_page_text")},
    "process_one:oversize_log_demote": {("rules.py", "preserve_raw_file")},
    "_apply_tier3_results:field_constraint_refusal": {
        ("field_constraints.py", "guard_entity_field_constraints")
    },
    "_apply_tier3_results:type_guard_refusal": {("wiki_write_guard.py", "guard_entity_write_type")},
    "_apply_tier3_results:merge_write": {("compile_io.py", "write_page_text")},
    "_run_entity_tier_phase:batch_run": {("batch.py", "process_batch_run")},
    "_run_pending_batch_collect_phase:collect": {("batch.py", "process_batch_run")},
}


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_entry_point_writes_are_bound(
    name: str, tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, run_ = _SCENARIOS[name](tmp_path, reader, monkeypatch)
    _settle(root)
    with record_unbound_writes() as writes:
        run_()
    _assert_bound(writes)


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_negative_control_unowned_views_are_seen_unbound(
    name: str, tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no store owning any view, the same run writes unbound, and the recorder says so."""
    root, run_ = _SCENARIOS[name](tmp_path, reader, monkeypatch)
    _settle(root)
    original = wiki_dir.DirView._access

    def _unowned(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _unowned)
    with refusal_off(), record_unbound_writes() as writes:
        run_()
    seen = {w.site for w in writes.writes}
    missing = _EXPECTED_ROWS[name] - seen
    assert not missing, (
        f"the control did not see {sorted(missing)}: it cannot fail\n{writes.describe()}"
    )


# ---------------------------------------------------------------------------
# athenaeum#3919: the knowledge root is read through the store the call runs under
# ---------------------------------------------------------------------------

_KNOWLEDGE_READERS = {"process_one", "_apply_tier3_results", "record_correspondent_contact"}


def _record_scopes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Wrap ``open_store_scope``; the list collects every store a block held, in order."""
    from athenaeum import store_decisions

    held: list[Any] = []
    original = store_decisions.open_store_scope

    @contextlib.contextmanager
    def _scope(root: Path, config: Any = None) -> Iterator[Any]:
        with original(root, config) as store:
            held.append(store)
            yield store

    monkeypatch.setattr(store_decisions, "open_store_scope", _scope)
    return held


def _record_as_store_from_readers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the knowledge-root readers that turned a folder back into a store."""
    from athenaeum import storage

    seen: list[str] = []
    original = storage.as_store

    def _as_store(*args: Any, **kwargs: Any) -> Any:
        frame = sys._getframe(1)
        while frame is not None:
            if frame.f_code.co_name in _KNOWLEDGE_READERS:
                seen.append(frame.f_code.co_name)
                break
            frame = frame.f_back
        return original(*args, **kwargs)

    monkeypatch.setattr(storage, "as_store", _as_store)
    return seen


def test_open_store_scope_gives_the_block_its_store(tmp_path: Path) -> None:
    from athenaeum.storage import StorageFacade
    from athenaeum.store_decisions import open_store_scope

    root, _wiki = _knowledge(tmp_path)
    with open_store_scope(root) as store:
        assert isinstance(store, StorageFacade)
        assert Path(store.directory()).resolve() == root.resolve()


def test_tier3_destination_reads_through_the_store_it_is_given(
    tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new page's destination is resolved through the given store, not ``as_store``."""
    root, wiki = _knowledge(tmp_path)
    named = wiki_store(wiki)
    held = _record_scopes(monkeypatch)
    rebuilt = _record_as_store_from_readers(monkeypatch)
    given: list[Any] = []
    original = compile_file.destination_for_new_entity

    def _destination(entity: Any, config: Any, store: Any) -> Any:
        given.append(store)
        return original(entity, config, store)

    monkeypatch.setattr(compile_file, "destination_for_new_entity", _destination)
    entity = WikiEntity(uid="abc12345", type="company", name="Acme Corp", body="Ships.")
    result = _apply(wiki, reader, new_entities=[entity])
    assert [e.name for e in result.created] == ["Acme Corp"]
    assert given and all(store is named for store in given)
    # The store held for the call's own policy is never the one read through.
    assert held and all(store is not named for store in held)
    assert rebuilt == []


def test_process_one_attribution_reads_through_the_store_it_is_given(
    tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-file attribution context is built over the store process_one is given."""
    root, run_ = _tier3_create(tmp_path, reader, monkeypatch)
    named = wiki_store(root / "wiki")
    held = _record_scopes(monkeypatch)
    rebuilt = _record_as_store_from_readers(monkeypatch)
    built: list[Any] = []
    original = compile_file.pii_attribution.build_attribution_context

    def _build(store: Any, *args: Any, **kwargs: Any) -> Any:
        built.append(store)
        return original(store, *args, **kwargs)

    monkeypatch.setattr(compile_file.pii_attribution, "build_attribution_context", _build)
    run_()
    assert built and built[0] is named
    assert held and all(store is not named for store in held)
    assert rebuilt == []


class TestBatchKnowledgeScope3919:
    """athenaeum#3919: the librarian run hands the batch transport the store over the
    parent folder of its wiki: the batch block's own store when the wiki sits in the
    knowledge root, else one opened on the wiki's parent for the block only."""

    def test_a_wiki_in_the_knowledge_root_gets_the_block_store(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        from athenaeum import storage

        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        scope = storage.facade_for(knowledge)
        ctx = SimpleNamespace(knowledge_root=knowledge, config=None)
        wiki = storage.Resolved(scope, storage.DEFAULT_ADAPTER_NAME)
        with librarian_mod._batch_knowledge_scope(ctx, scope, wiki) as got:
            assert got is scope

    def test_a_wiki_elsewhere_gets_a_store_on_its_parent_for_the_block(
        self, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from athenaeum import storage

        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)
        elsewhere = tmp_path / "elsewhere"
        (elsewhere / "wiki").mkdir(parents=True)
        scope = storage.facade_for(knowledge)
        ctx = SimpleNamespace(knowledge_root=knowledge, config=None)
        wiki = storage.Resolved(unopened_store(elsewhere), storage.DEFAULT_ADAPTER_NAME)
        with librarian_mod._batch_knowledge_scope(ctx, scope, wiki) as got:
            assert got is not scope
            assert got.directory().resolve() == elsewhere.resolve()
            assert got in facade_mod._OPEN_FACADES
        assert got not in facade_mod._OPEN_FACADES


# --- athenaeum#3919: the run's helpers read the context's stores ------------------------


_RUN_HELPERS = (
    librarian_mod._wiki_res,
    librarian_mod._raw_res,
    librarian_mod._knowledge_store,
)


@pytest.mark.parametrize("helper", _RUN_HELPERS, ids=lambda h: h.__name__)
def test_a_context_without_the_run_stores_is_refused(
    tmp_path: Path, helper: Callable[[Any], Any]
) -> None:
    """No folder fallback: a context with only its root folders raises, it is not
    turned into a store over the folder."""
    knowledge = tmp_path / "knowledge"
    ctx = librarian_mod.RunContext.__new__(librarian_mod.RunContext)
    ctx.knowledge_root = knowledge
    ctx.wiki_root = knowledge / "wiki"
    ctx.raw_root = knowledge / "raw"
    ctx.knowledge_res = ctx.wiki_res = ctx.raw_res = None
    with pytest.raises(TypeError, match="the run context has no"):
        helper(ctx)


def test_the_run_helpers_return_the_context_stores(tmp_path: Path) -> None:
    """With the fields run() sets, each helper hands back that store and location."""
    store = facade_over(tmp_path / "knowledge")
    ctx = librarian_mod.RunContext.__new__(librarian_mod.RunContext)
    ctx.knowledge_res = storage.Resolved(store, None)
    ctx.wiki_res = storage.Resolved(store, "surface-a")
    ctx.raw_res = storage.Resolved(store, storage.DEFAULT_ADAPTER_NAME)
    assert librarian_mod._knowledge_store(ctx) is store
    assert librarian_mod._wiki_res(ctx) is ctx.wiki_res
    assert librarian_mod._raw_res(ctx) is ctx.raw_res
