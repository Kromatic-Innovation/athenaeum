# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3861: the librarian auto-memory compile, merge and stamping writers are bound.

One scenario per entry point of group G14 (the claim-kind and decay-bucket stamping
passes, the owner-note bridge, the raw-screening phase, the auto-memory discovery's
origin-session stamp, ``_compile_auto_memory``, the merge-only phase and
``compile_as_of``). Each drives the REAL entry point inside ``record_unbound_writes``,
asserts the write happened and that none of the group's rows (the write sites the
unbound-view inventory names) took the unbound branch. ``test_negative_control_*`` hide
every owning store from the views and show the recorder then sees the same runs write
unbound, so the assertions can fail.

A row is a ``(module, function)`` write site, not a whole module: ``librarian.py`` and
``merge.py`` also hold other groups' writers, which this group does not own.

Rows already bound on develop (a store another step holds, see the PR body): the owner-note
bridge's ``_stamp_routed`` (``bridge_owner_memories`` holds the raw root's store), the
origin-session ``_stamp_in_place`` under the run's lock, and ``remember_write``'s vault
write (it holds the store's facade across its writes). Their scenarios stay as guards.
"""

from __future__ import annotations

import argparse
import dataclasses
import gc
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import storage
from athenaeum._cmd_index import cmd_compile_as_of
from athenaeum.librarian import (
    _bridge_owner_memories,
    _compile_auto_memory,
    _run_raw_screen_phase,
    _stamp_unbucketed_auto_memory,
    _stamp_unclassified_claim_kinds,
    discover_auto_memory_files,
    run,
)
from athenaeum.mcp_server import remember_write
from athenaeum.merge import compile_as_of
from athenaeum.models import TokenUsage
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import facade_for, load_config, local, wiki_dir
from athenaeum.storage.runlock import RunLock
from tests.reader_support import facade_over
from tests.store_support import scratch_store
from tests.test_3178_raw_screen_hold import (  # noqa: F401  (the autouse fixture is imported)
    DISCARDED,
    ROUTED,
    _cfg,
    _env,
    _kb,
    _put_raw,
    _vault_records,
)
from tests.test_claim_kind import _client
from tests.test_compile_as_of import temporal_root  # noqa: F401  (fixture)
from tests.test_librarian_auto_memory import (  # noqa: F401  (fixture)
    _git_init,
    mock_anthropic,
)
from tests.test_native_memory_source_recovery import (  # noqa: F401  (fixture)
    MEMORY_NAME,
    SCOPE,
    WRITER_SESSION,
    native_corpus,
)
from tests.test_owner_memory_bridge_2690 import (  # noqa: F401  (fixture)
    _write_memory,
    make_env,
)
from tests.unbound_writes import UnboundWrites, record_unbound_writes, refusal_off

#: The write sites of the group's rows: ``(module under src/athenaeum, function)``.
_ROWS = frozenset(
    {
        ("claim_kind.py", "stamp_claim_kind"),
        ("decay_bucket.py", "stamp_decay_bucket"),
        ("intake.py", "_stamp_in_place"),
        ("merge.py", "_route_merged_entry_write"),
        ("merge.py", "compile_as_of"),
        ("merge.py", "merge_clusters_to_wiki"),
        ("owner_memory_bridge.py", "_stamp_routed"),
        ("raw_screening.py", "atomic_write_text"),
        ("storage/value_routing.py", "atomic_write_text"),
    }
)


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
    """Start with no store open, and keep none a step opens: only the entry point's own counts."""
    monkeypatch.setattr(facade_mod, "_RETAINED_MAX", 0)
    _settle()
    yield
    _settle()


def _assert_bound(writes: UnboundWrites) -> None:
    unbound = [w for w in writes.writes if w.site in _ROWS]
    assert not unbound, writes.describe()


def _detach_readers(root: Path, mp: pytest.MonkeyPatch) -> None:
    """Give the run's and the merge's content readers a store that owns no directory view.

    ``content_reader_for`` opens a store and keeps it for as long as the reader lives, which
    would bind the entry point's writes whatever the entry point did. The detached reader
    reads and nothing more, so only the entry point's own store can own a view.
    """
    from athenaeum.librarian import RunContext

    store = facade_over(root)
    facade_mod._OPEN_FACADES.discard(store)
    reader = store.content_reader()
    mp.setattr(RunContext, "content_reader", lambda self: reader)
    mp.setattr("athenaeum.merge.content_reader_for", lambda *a, **k: reader)


def _released_store(root: Path) -> Any:
    """A real store over *root*, already closed: the store a caller passes as a location.

    The entry points under test open their own store over the root, and every pin below
    is about that store. A store left registered over the root would be found by the
    entry point's own lookup and hide those pins, so the one a caller hands in is closed
    before the entry point runs. Opening it also declared the root a store location and
    recorded how it was opened, and a repository gate reopens a recorded root whose store
    is gone; both are undone here, so the root is exactly as it was before the call.
    """
    with facade_mod._RETAINED_LOCK:
        described = set(facade_mod._DESCRIBED)
        locations = list(local._STORE_LOCATIONS)
    with scratch_store(root) as store:
        pass
    with facade_mod._RETAINED_LOCK:
        for key in set(facade_mod._DESCRIBED) - described:
            del facade_mod._DESCRIBED[key]
            facade_mod._DESCRIBED_PLACES.pop(key, None)
        local._STORE_LOCATIONS[:] = locations
    return store


Scenario = Callable[
    [Path, pytest.MonkeyPatch, pytest.FixtureRequest], tuple[Path, Callable[[], None]]
]


# ---------------------------------------------------------------------------
# The stamping passes
# ---------------------------------------------------------------------------


def _memory_file(root: Path, body: str = "The onboarding flow feels clunky.\n") -> Path:
    path = root / "raw" / "auto-memory" / "_unscoped" / "feedback_probe.md"
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")
    (root / "wiki").mkdir()
    return path


def _stamp_claim_kind_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = tmp_path / "knowledge"
    path = _memory_file(root)
    am = SimpleNamespace(claim_kind="", path=path)

    def run_() -> None:
        _stamp_unclassified_claim_kinds(  # claim_kind.stamp_claim_kind: put
            [am],
            _client('{"claim_kind": "opinion"}'),
            None,
            TokenUsage(),
            store=_released_store(root),
        )
        assert am.claim_kind == "opinion"
        assert "claim_kind: opinion" in path.read_text(encoding="utf-8")

    return root, run_


def _stamp_bucket_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = tmp_path / "knowledge"
    path = _memory_file(root)
    am = SimpleNamespace(bucket="", path=path)

    def run_() -> None:
        _stamp_unbucketed_auto_memory(  # decay_bucket.stamp_decay_bucket: put
            [am],
            _client('{"bucket": "weekly"}'),
            None,
            TokenUsage(),
            store=_released_store(root),
        )
        assert am.bucket == "weekly"
        assert "bucket: weekly" in path.read_text(encoding="utf-8")

    return root, run_


# ---------------------------------------------------------------------------
# Discovery's origin-session stamp, under the phase's lock
# ---------------------------------------------------------------------------


def _phase_origin_stamp_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    request.getfixturevalue("mock_anthropic")
    knowledge_root, projects_root = request.getfixturevalue("native_corpus")
    member = knowledge_root / "raw" / "auto-memory" / SCOPE / MEMORY_NAME
    mp.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    _git_init(knowledge_root)
    _detach_readers(knowledge_root, mp)

    def run_() -> None:
        with RunLock(knowledge_root) as lock:
            code = run(  # intake._stamp_in_place: put (the recovered originSessionId)
                raw_store=knowledge_root / "raw",
                wiki_store=knowledge_root / "wiki",
                store=knowledge_root,
                projects_root=projects_root,
                lock=lock,
            )
        assert code == 0
        assert f"originSessionId: {WRITER_SESSION}" in member.read_text(encoding="utf-8")

    return knowledge_root, run_


# ---------------------------------------------------------------------------
# The owner-note bridge
# ---------------------------------------------------------------------------


def _bridge_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    env = request.getfixturevalue("make_env")()
    note = _write_memory(env.knowledge, "oat-milk", "I prefer oat milk in coffee.\n")
    detached = facade_over(env.knowledge)
    facade_mod._OPEN_FACADES.discard(detached)
    reader = detached.content_reader()
    files = discover_auto_memory_files(_released_store(env.knowledge), reader=reader)
    ctx = SimpleNamespace(
        config=load_config(env.knowledge),
        raw_root=env.knowledge / "raw",
        wiki_root=env.knowledge / "wiki",
        knowledge_root=env.knowledge,
        content_reader=lambda: reader,
    )

    def run_() -> None:
        bridged = _bridge_owner_memories(ctx, files)  # owner_memory_bridge._stamp_routed: put
        assert bridged == 1
        assert "owner_routed:" in note.read_text(encoding="utf-8")
        assert len(list((env.knowledge / "raw").glob("owner-memory-bridge/*.md"))) == 1

    return env.knowledge, run_


# ---------------------------------------------------------------------------
# The merge
# ---------------------------------------------------------------------------


def _compile_auto_memory_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = request.getfixturevalue("temporal_root")
    detached = facade_over(root)
    facade_mod._OPEN_FACADES.discard(detached)
    files = discover_auto_memory_files(_released_store(root), reader=detached.content_reader())
    _detach_readers(root, mp)

    def run_() -> None:
        entries = _compile_auto_memory(  # merge._route_merged_entry_write + mkdir
            files,
            _released_store(root),
            config=None,
            dry_run=False,
            client=None,
            changed_paths=None,
        )
        assert len(entries) == 1
        assert list((root / "wiki").glob("auto-*.md"))

    return root, run_


def _merge_only_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = request.getfixturevalue("temporal_root")
    mp.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    _detach_readers(root, mp)

    def run_() -> None:
        code = run(  # merge._route_merged_entry_write + mkdir
            raw_store=root / "raw",
            wiki_store=root / "wiki",
            store=root,
            merge_only=True,
        )
        assert code == 0
        assert list((root / "wiki").glob("auto-*.md"))

    return root, run_


def _compile_as_of_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = request.getfixturevalue("temporal_root")
    out = root / "scratch" / "asof-2024"  # inside the store's locations

    def run_() -> None:
        # compile_as_of: mkdir
        entries = compile_as_of(_released_store(root), date(2024, 6, 1), storage.dir_view(out))
        assert len(entries) == 1
        assert list(out.glob("auto-*.md"))

    return root, run_


# ---------------------------------------------------------------------------
# The raw-screening phase
# ---------------------------------------------------------------------------


def _raw_screen_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)
    raw = _put_raw(kb, f"Mail {ROUTED} and keep {DISCARDED} secret.\n")
    ctx = SimpleNamespace(
        config=cfg,
        dry_run=False,
        knowledge_root=kb,
        raw_root=kb / "raw",
        wiki_root=kb / "wiki",
        raw_screen=None,
    )

    def run_() -> None:
        _run_raw_screen_phase(ctx)  # raw_screening + sensitivity_routing.atomic_write_text
        assert ctx.raw_screen is not None and len(ctx.raw_screen.rewritten) == 1
        assert ROUTED not in raw.read_text(encoding="utf-8")
        assert len(_vault_records(vault)) == 1

    return kb, run_


def _cmd_compile_as_of_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    root = request.getfixturevalue("temporal_root")
    out = root / "scratch" / "asof-2024"

    def run_() -> None:
        args = argparse.Namespace(path=root, as_of=date(2024, 6, 1), out=out)
        assert cmd_compile_as_of(args) == 0  # the CLI entry point of the compile_as_of rows
        assert list(out.glob("auto-*.md"))

    return root, run_


def _remember_write_scenario(
    tmp_path: Path, mp: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Path, Callable[[], None]]:
    vault = tmp_path / "vault"
    cfg = _cfg(vault)
    kb = _kb(tmp_path, cfg)

    def run_() -> None:
        result = remember_write(  # sensitivity_routing.atomic_write_text: put (the vault record)
            kb / "raw",
            f"Mail {ROUTED} today.",
            "sessions",
            wiki_store=kb / "wiki",
            sources="user-stated:test",
            config=cfg,
            knowledge_store=kb,
        )
        assert result.startswith("Saved to ")
        assert len(_vault_records(vault)) == 1

    return kb, run_


_SCENARIOS: dict[str, Scenario] = {
    "_stamp_unclassified_claim_kinds": _stamp_claim_kind_scenario,
    "_stamp_unbucketed_auto_memory": _stamp_bucket_scenario,
    "_run_auto_memory_phase:origin_session_stamp": _phase_origin_stamp_scenario,
    "_bridge_owner_memories": _bridge_scenario,
    "_compile_auto_memory": _compile_auto_memory_scenario,
    "_run_merge_only_phase": _merge_only_scenario,
    "compile_as_of": _compile_as_of_scenario,
    "_run_raw_screen_phase": _raw_screen_scenario,
    "cmd_compile_as_of": _cmd_compile_as_of_scenario,
    "remember_write": _remember_write_scenario,
}

#: What each scenario must show on the unbound branch once the store is hidden: the
#: control only counts when it sees the row the scenario is there to cover.
_EXPECTED_ROWS = {
    "_stamp_unclassified_claim_kinds": {("claim_kind.py", "stamp_claim_kind")},
    "_stamp_unbucketed_auto_memory": {("decay_bucket.py", "stamp_decay_bucket")},
    "_run_auto_memory_phase:origin_session_stamp": {("intake.py", "_stamp_in_place")},
    "_bridge_owner_memories": {("owner_memory_bridge.py", "_stamp_routed")},
    "_compile_auto_memory": {
        ("merge.py", "_route_merged_entry_write"),
        ("merge.py", "merge_clusters_to_wiki"),
    },
    "_run_merge_only_phase": {
        ("merge.py", "_route_merged_entry_write"),
        ("merge.py", "merge_clusters_to_wiki"),
    },
    "compile_as_of": {("merge.py", "compile_as_of"), ("merge.py", "_route_merged_entry_write")},
    "_run_raw_screen_phase": {
        ("raw_screening.py", "atomic_write_text"),
        ("storage/value_routing.py", "atomic_write_text"),
    },
    "cmd_compile_as_of": {("merge.py", "compile_as_of"), ("merge.py", "_route_merged_entry_write")},
    "remember_write": {("storage/value_routing.py", "atomic_write_text")},
}


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_entry_point_writes_are_bound(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    root, run_ = _SCENARIOS[name](tmp_path, monkeypatch, request)
    _settle(root)
    with record_unbound_writes() as writes:
        run_()
    _assert_bound(writes)


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_negative_control_unowned_views_are_seen_unbound(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """With no store owning any view, the same run writes unbound, and the recorder says so."""
    root, run_ = _SCENARIOS[name](tmp_path, monkeypatch, request)
    _settle(root)
    original = wiki_dir.DirView._access

    def _unowned(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _unowned)
    with refusal_off(), record_unbound_writes() as writes:
        run_()
    seen = {w.site for w in writes.writes}
    missing = _EXPECTED_ROWS[name] - seen
    assert not missing, f"the control did not see {sorted(missing)}; saw {sorted(seen, key=str)}"


#: Entry points whose write may also find a store another step of the run holds, so the
#: recorder alone cannot tell the entry point's own scope was taken: probe, at the call
#: that writes, that a store of the knowledge root is open. ``(scenario, patched name)``.
_WRITING_CALLS = [
    ("_compile_auto_memory", "athenaeum.librarian.merge_clusters_to_wiki"),
    ("_run_merge_only_phase", "athenaeum.librarian.merge_clusters_to_wiki"),
]


@pytest.mark.parametrize(("name", "target"), _WRITING_CALLS)
def test_a_store_of_the_knowledge_root_is_open_at_the_writing_call(
    name: str,
    target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    root, run_ = _SCENARIOS[name](tmp_path, monkeypatch, request)
    _settle(root)
    module_name, _, attr = target.rpartition(".")
    module = __import__(module_name, fromlist=[attr])
    real = getattr(module, attr)
    seen: list[bool] = []

    def _probe(*args: Any, **kwargs: Any) -> Any:
        seen.append(any(facade_mod._is_root_of(f, str(root)) for f in facade_mod._OPEN_FACADES))
        return real(*args, **kwargs)

    monkeypatch.setattr(module, attr, _probe)
    run_()
    assert seen and all(seen)


# ---------------------------------------------------------------------------
# Behaviour kept
# ---------------------------------------------------------------------------


def test_a_dry_run_compile_opens_no_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A dry-run compile writes nothing and so opens no store (the scope is skipped)."""
    from athenaeum import store_decisions

    opened: list[Path] = []
    real = store_decisions.open_store_scope

    def _spy(root: Path, config: Any = None):  # type: ignore[no-untyped-def]
        opened.append(Path(root))
        return real(root, config)

    monkeypatch.setattr(store_decisions, "open_store_scope", _spy)
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    _compile_auto_memory(
        [], _released_store(root), config=None, dry_run=True, client=None, changed_paths=None
    )
    assert opened == []


def test_stamping_without_a_wiki_root_runs_as_it_did(tmp_path: Path) -> None:
    """With no wiki root there is no store to name: the pass stamps, ungated, as before."""
    root = tmp_path / "knowledge"
    path = _memory_file(root)
    am = SimpleNamespace(claim_kind="", path=path)
    _stamp_unclassified_claim_kinds([am], _client('{"claim_kind": "fact"}'), None, TokenUsage())
    assert am.claim_kind == "fact"


def test_a_stamping_pass_that_cannot_open_its_store_stamps_nothing_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import store_decisions

    def _boom(root: Path, config: Any = None):  # type: ignore[no-untyped-def]
        raise RuntimeError("no store")

    monkeypatch.setattr(store_decisions, "open_store_scope", _boom)
    root = tmp_path / "knowledge"
    path = _memory_file(root)
    before = path.read_text(encoding="utf-8")
    am = SimpleNamespace(claim_kind="", path=path, bucket="")
    client = _client('{"claim_kind": "fact", "bucket": "daily"}')
    _stamp_unclassified_claim_kinds([am], client, None, TokenUsage(), store=_released_store(root))
    _stamp_unbucketed_auto_memory([am], client, None, TokenUsage(), store=_released_store(root))
    assert path.read_text(encoding="utf-8") == before
    assert am.claim_kind == "" and am.bucket == ""
    client.messages.create.assert_not_called()


def test_stamping_under_a_store_above_the_knowledge_root(tmp_path: Path) -> None:
    """A store open on an ancestor of the knowledge root still lets the stamp through."""
    outer = tmp_path / "outer"
    root = outer / "knowledge"
    path = _memory_file(root)
    held = facade_for(outer)
    am = SimpleNamespace(claim_kind="", path=path)
    _stamp_unclassified_claim_kinds(
        [am], _client('{"claim_kind": "fact"}'), None, TokenUsage(), store=_released_store(root)
    )
    del held
    assert am.claim_kind == "fact"


@pytest.mark.parametrize("name", ["compile_as_of", "_compile_auto_memory", "_run_merge_only_phase"])
def test_entry_point_under_a_store_open_above_the_knowledge_root(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """A store open on an ancestor of the knowledge root does not change what the entry writes.

    (The raw-screening phase is left out: an outer store refuses its raw rewrite with or
    without this change, a ``LocalRefusal`` the phase already reports as a failed phase.)
    """
    root, run_ = _SCENARIOS[name](tmp_path, monkeypatch, request)
    _settle(root)
    held = facade_for(tmp_path)
    try:
        run_()  # the scenario asserts the pages written
    finally:
        del held


def test_the_stamps_reach_a_symlinked_memory_directory(tmp_path: Path) -> None:
    """The auto-memory scope directories are symlinks into other trees: the stamps still land."""
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    path = elsewhere / "feedback_probe.md"
    path.write_text("The onboarding flow feels clunky.\n", encoding="utf-8")
    scope = root / "raw" / "auto-memory"
    scope.mkdir(parents=True)
    (scope / "linked").symlink_to(elsewhere, target_is_directory=True)
    am = SimpleNamespace(claim_kind="", bucket="", path=scope / "linked" / path.name)
    client = _client('{"claim_kind": "opinion", "bucket": "weekly"}')
    _stamp_unclassified_claim_kinds([am], client, None, TokenUsage(), store=_released_store(root))
    _stamp_unbucketed_auto_memory([am], client, None, TokenUsage(), store=_released_store(root))
    text = path.read_text(encoding="utf-8")
    assert "claim_kind: opinion" in text and "bucket: weekly" in text


def test_a_store_refusal_on_a_stamp_leaves_the_file_unstamped_and_does_not_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stamping passes never raise: a refusal on one file is logged and the pass goes on."""
    def _refuse(*_a: Any, **_k: Any) -> str:
        raise local.LocalRefusal("refused")

    monkeypatch.setattr("athenaeum.claim_kind.stamp_claim_kind", _refuse)
    monkeypatch.setattr("athenaeum.decay_bucket.stamp_decay_bucket", _refuse)
    root = tmp_path / "knowledge"
    path = _memory_file(root)
    am = SimpleNamespace(claim_kind="", bucket="", path=path)
    client = _client("{}")
    _stamp_unclassified_claim_kinds([am], client, None, TokenUsage(), store=_released_store(root))
    _stamp_unbucketed_auto_memory([am], client, None, TokenUsage(), store=_released_store(root))
    assert am.claim_kind == "" and am.bucket == ""
