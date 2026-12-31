# SPDX-License-Identifier: Apache-2.0
"""The facade's one authorization point (athenaeum#3237)."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from athenaeum import request_context
from athenaeum.request_context import Caller, RequestContext, acting_as
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import local
from athenaeum.storage.authz import (
    AccessDenied,
    Decision,
    DefaultAuthorizer,
    NoStamper,
)
from athenaeum.storage.backend import Key
from tests.storage.facade_support import (  # noqa: F401
    VAULT_CONFIG,
    RecordingAuthorizer,
    _store_locations,
    facade,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"


class SpyBackend:
    """Wraps a backend and records every call."""

    def __init__(self, inner: Any, calls: list[str]) -> None:
        self._inner = inner
        self._calls = calls
        self.capabilities = inner.capabilities

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._inner, name)
        if not callable(target):
            return target

        def call(*a: Any, **k: Any) -> Any:
            self._calls.append(name)
            return target(*a, **k)

        return call


def _spy(store: Any, calls: list[str]) -> None:
    for loc in store._locations.values():
        loc.backend = SpyBackend(loc.backend, calls)


def test_a_denying_authorizer_blocks_before_any_backend_call(tmp_path: Path) -> None:
    store = facade(tmp_path, authorizer=RecordingAuthorizer(deny_all=True))
    calls: list[str] = []
    _spy(store, calls)
    ref = store.pages.ref("a.md")
    for action in (
        lambda: store.pages.read("a.md"),
        lambda: store.pages.put("a.md", b"x"),
        lambda: store.pages.delete("a.md"),
        lambda: store.queue.answer("_pending_questions.md", b"x"),
        lambda: store.ledgers.append("_audit.jsonl", b"x"),
        lambda: store.discard_created_root(),
        lambda: store.erase(ref),
    ):
        with pytest.raises(AccessDenied):
            action()
    assert store.pages.list() == []  # list drops what it may not read
    assert calls == []


def test_every_location_of_a_call_is_checked_before_the_first_write(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "vault": {
                    "backend": "memory",
                    "surface_root": "v",
                    "sensitive": True,
                    "corpus_policy": {},
                },
            },
            "routes": [{"page_type": "person", "fields": ["email"], "to": ["vault"]}],
        }
    }
    authz = RecordingAuthorizer(deny={("put", "vault")})
    store = facade(tmp_path, config, authorizer=authz)
    calls: list[str] = []
    _spy(store, calls)
    with pytest.raises(AccessDenied):
        store.pages.put("p.md", b"x", page_type="person", field="email")
    assert calls == []


def test_no_ambient_caller_is_a_refusal(tmp_path: Path) -> None:
    """athenaeum#3225: a facade call with no ``acting_as`` refuses; nothing is reached."""
    store = facade(tmp_path)
    assert not hasattr(facade_mod, "REQUIRE_CALLER")
    calls: list[str] = []
    _spy(store, calls)
    with acting_as(None):
        with pytest.raises(facade_mod.NoCallerError):
            store.pages.read("a.md")
        with pytest.raises(facade_mod.NoCallerError):
            store.pages.put("a.md", b"x")
        with pytest.raises(facade_mod.NoCallerError):
            store.pages.list()
    assert calls == []
    with acting_as(Caller.system("cli")):
        store.pages.put("a.md", b"x")


def test_an_injected_authorizer_replaces_the_default(tmp_path: Path) -> None:
    authz = RecordingAuthorizer()
    store = facade(tmp_path, authorizer=authz)
    store.pages.put("a.md", b"x")
    assert authz.asked and authz.asked[0][1:] == ("put", "wiki-markdown-embedded")
    assert isinstance(authz.asked[0][0], RequestContext)


def test_answering_a_decision_reaches_the_authorizer_as_its_own_operation(tmp_path: Path) -> None:
    authz = RecordingAuthorizer()
    store = facade(tmp_path, authorizer=authz)
    store.queue.put("_pending_questions.md", b"q")
    store.queue.answer("_pending_questions.md", b"a")
    assert [op for _, op, _ in authz.asked] == ["put", "answer"]


def test_the_default_stamper_is_a_no_op_and_an_injected_one_is_called(tmp_path: Path) -> None:
    assert NoStamper().stamp(Caller(), object(), b"abc") == b"abc"
    store = facade(tmp_path)
    store.raw.put("a.md", b"abc")
    assert store.raw.read("a.md") == b"abc"

    seen: list[tuple[Any, bytes]] = []

    class Stamper:
        def stamp(self, context: Any, ref: Any, data: bytes) -> bytes:
            seen.append((ref, data))
            return b"stamped:" + data

    stamped = facade(tmp_path / "other", stamper=Stamper())
    stamped.raw.put("a.md", b"abc")
    assert stamped.raw.read("a.md") == b"stamped:abc"
    assert seen and seen[0][1] == b"abc"
    stamped.pages.put("p.md", b"abc")
    assert len(seen) == 1  # only raw items are stamped


def test_audit_is_written_before_a_sensitive_read_and_its_failure_fails_the_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # athenaeum#4171: this asserts a row per read, so ask for rows, not per-run counts.
    store = facade(tmp_path, {**VAULT_CONFIG, "access_ledgers": {"own_reads": "rows"}})
    store.pages.put("s.md", b"secret", page_type="secret")
    events: list[str] = []
    owner = acting_as(Caller.system("cli"))
    owner.__enter__()
    inner = store._locations["vault"].backend
    original_read = inner.read

    def spy_read(key: Key) -> bytes:
        events.append("read")
        return original_read(key)

    monkeypatch.setattr(inner, "read", spy_read)
    original_ledger = local.ledger

    class Ledger:
        def __init__(self, real: Any) -> None:
            self._real = real

        def append(self, record: Any) -> None:
            events.append("audit")
            self._real.append(record)

    monkeypatch.setattr(local, "ledger", lambda *a, **k: Ledger(original_ledger(*a, **k)))
    assert store.pages.read("s.md", page_type="secret") == b"secret"
    assert events == ["audit", "read"]
    rows = original_ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert rows[-1]["op"] == "read" and rows[-1]["location"] == "vault"
    assert rows[-1]["outcome"] == "granted"
    assert "secret" not in str(rows)

    events.clear()

    class Failing:
        def append(self, record: Any) -> None:
            raise OSError("disk full")

    monkeypatch.setattr(local, "ledger", lambda *a, **k: Failing())
    with pytest.raises(OSError):
        store.pages.read("s.md", page_type="secret")
    assert events == []  # no backend read happened
    owner.__exit__(None, None, None)


def test_a_denied_sensitive_read_is_audited_too(tmp_path: Path) -> None:
    store = facade(tmp_path, VAULT_CONFIG, authorizer=RecordingAuthorizer(deny_all=True))
    with pytest.raises(AccessDenied):
        store.pages.read("s.md", page_type="secret")
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert [r["outcome"] for r in rows] == ["denied"]


def test_the_default_authorizer_uses_the_vault_read_predicate(tmp_path: Path) -> None:
    asked: list[tuple[Any, str]] = []

    def gate(caller: RequestContext, vault: str) -> bool:
        asked.append((caller, vault))
        return False

    store = facade(tmp_path, VAULT_CONFIG, vault_read_allowed=gate)
    request = RequestContext(principal=("iss", "sub"), transport="mcp")
    with acting_as(request), pytest.raises(AccessDenied):
        store.pages.read("s.md", page_type="secret")
    assert asked == [(request, "vault")]
    store.pages.put("p.md", b"x")  # the wiki location asks nothing


def test_the_default_authorizer_refuses_a_write_to_a_read_only_location(tmp_path: Path) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "mount": {
                    "backend": "memory",
                    "surface_root": "m",
                    "read_only": True,
                    "corpus_policy": {},
                }
            },
            "mapping": {"shared": "mount"},
        }
    }
    store = facade(tmp_path, config)
    with pytest.raises(AccessDenied, match="read_only"):
        store.pages.put("p.md", b"x", page_type="shared")
    assert store.pages.list(location="mount") == []


def test_the_default_authorizer_maps_system_callers_and_refuses_unknown_ones(
    tmp_path: Path,
) -> None:
    authz = DefaultAuthorizer({"storage": {"history": "none"}}, tmp_path)
    loc = "wiki-markdown-embedded"
    for name in ("cli", "hook", "scheduled", "unattributed"):
        assert authz.check(Caller.system(name), "read", loc).allowed
    assert not authz.check(Caller.system("mystery"), "read", loc).allowed
    assert not authz.check(Caller(), "frobnicate", loc).allowed
    assert not authz.check(Caller(), "read", "nowhere").allowed


def test_the_default_authorizer_applies_the_declared_compile_gate(tmp_path: Path) -> None:
    from unittest import mock

    config = {"storage": {"history": "none"}}
    authz = DefaultAuthorizer(config, tmp_path)
    with mock.patch("athenaeum.storage.authz.declared_compile_refusal", return_value="no compile"):
        decision = authz.check(Caller(), "put", "wiki-markdown-embedded")
        assert decision == Decision.deny("no compile")
        assert authz.check(Caller(), "read", "wiki-markdown-embedded").allowed


def test_history_and_sync_methods_pass_the_check(tmp_path: Path) -> None:
    authz = RecordingAuthorizer()
    git = {"storage": {"history": "git"}}
    store = facade(tmp_path, git, authorizer=authz)
    loc = "wiki-markdown-embedded"
    store.pages.put("a.md", b"x")
    history = store.history(loc)
    history.commit([Key("pages", "a.md")], "m")
    history.head()
    assert [op for _, op, _ in authz.asked[1:]] == ["history.commit", "history.read"]
    denied = facade(tmp_path / "d", git, authorizer=RecordingAuthorizer(deny_all=True))
    with pytest.raises(AccessDenied):
        denied.history(loc).head()
    with pytest.raises(AccessDenied):
        denied.sync(loc).push()
    with pytest.raises(AccessDenied):
        denied.sync(loc).fetch()
    with pytest.raises(AccessDenied):
        denied.history(loc).commit([], "m")


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{a.name}" for a in node.names)
    return found


def test_storage_imports_request_context_and_no_access_module() -> None:
    access_modules = {
        "athenaeum.access",
        "athenaeum.store_rights",
        "athenaeum.store_access",
        "athenaeum.access.providers.request",
    }
    for relative in ("storage/authz.py", "storage/facade.py", "request_context.py"):
        imports = _imports(SRC / relative)
        assert not {
            i for i in imports if any(i == m or i.startswith(m + ".") for m in access_modules)
        }, relative
    assert "athenaeum.request_context" in _imports(SRC / "storage/authz.py")
    assert "athenaeum.request_context" in _imports(SRC / "storage/facade.py")
    stdlib_only = _imports(SRC / "request_context.py")
    assert not {i for i in stdlib_only if i.startswith("athenaeum")}
    assert request_context.Caller is RequestContext


def test_a_history_wrapper_checks_the_live_caller_not_the_one_at_attribute_access(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path, {"storage": {"history": "git"}})
    loc = "wiki-markdown-embedded"
    with acting_as(Caller.system("cli")):
        head = store.history(loc).head
        push = store.sync(loc).push
    with acting_as(None):
        with pytest.raises(facade_mod.NoCallerError):
            head()
        with pytest.raises(facade_mod.NoCallerError):
            push()
    authz = RecordingAuthorizer()
    seen = facade(tmp_path / "o", {"storage": {"history": "git"}}, authorizer=authz)
    with acting_as(Caller(principal="first")):
        wrapped = seen.history(loc).head
    with acting_as(Caller(principal="second")):
        wrapped()
    assert authz.asked[-1][0].principal == "second"


def _commit_one_step(store: Any) -> None:
    txn = store.transaction()
    txn.put("wiki-markdown-embedded", Key("pages", "a.md"), b"x", expect=None)
    txn.commit()


def _as_named(call: Any) -> Any:
    """Run *call* as a named caller, as the facade attempts beside it are run."""
    with acting_as(Caller.system("cli")):
        return call()


def test_the_facade_has_no_ungated_data_path(tmp_path: Path) -> None:
    """Every public attribute is gated (a deny-all authorizer reaches no backend) or listed."""
    no_data = {
        "locations",
        "capabilities",
        "location_for",
        "init_result",
        "created_root_dirs",
        "policy",
        "ref_for_path",
        "content_reader",
        "register_index",
        "register_cache_invalidator",
        "sync_locations",
        "has_history",
        "release_all_leases",
        "legacy",
        # Returns a folder path and reads nothing; its callers are held to the folder
        # census (tests/storage_wave/path_params.py, athenaeum#3919).
        "directory",
        "pages",
        "raw",
        "queue",
        "ledgers",
        "state",
        "config",
        "quarantine",
        "vault",
        "rewrites",  # classifies the caller's own bytes; reads and stores nothing
    }
    gated = {
        "read",
        "stat",
        "size",
        "meta",
        "put",
        "append",
        "delete",
        "list",
        "move",
        "ensure_dir",
        "remove_empty_dir",
        "discard_created_root",
        "erase",
        "forget_undo",
        "read_many",
        "recall",
        "history",
        "sync",
        "repository",
        "lease",
        "transaction",
        "sweep_vault",
        "requeue_journal",
        # Asks the authorizer whether the caller may read a location; returns the reason.
        "read_refusal",
        "would_refuse_read",  # the same question, without an audit row: reads nothing
        "undecided_values",
        "would_hold",
        # Moves one file through a directory view, which asks the authorizer (below).
        "migrate_legacy_ledger",
    }
    authorizer = RecordingAuthorizer(deny_all=True)
    store = facade(tmp_path, VAULT_CONFIG, authorizer=authorizer)
    public = {n for n in dir(store) if not n.startswith("_")}
    assert public == no_data | gated, public ^ (no_data | gated)
    calls: list[str] = []
    _spy(store, calls)
    ref = store.pages.ref("s.md", page_type="secret")
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path / "knowledge")], check=True)
    found = store.repository("wiki-markdown-embedded")
    assert found is not None and store.repository("vault") is None
    store.register_index(type("E", (), {"query": lambda *a, **k: calls.append("q") or []})())
    attempts = [
        lambda: store.read(ref),
        lambda: store.stat(ref),
        lambda: store.size(ref),
        lambda: store.put(ref, b"x"),
        lambda: store.append(store.ledgers.ref("_e.jsonl"), b"x"),
        lambda: store.delete(ref),
        lambda: store.move(store.pages.ref("a.md"), store.pages.ref("b.md")),
        lambda: store.undecided_values("a.md", b"x"),
        lambda: store.would_hold(ref, b"x"),
        lambda: store.ensure_dir(store.pages.ref("d", page_type="secret")),
        lambda: store.remove_empty_dir(store.pages.ref("d", page_type="secret")),
        lambda: store.erase(ref),
        lambda: store.forget_undo(ref),
        lambda: store.read_many([ref]),
        lambda: store.pages.read_many(["s.md"], page_type="secret"),
        lambda: store.history("vault").head(),
        lambda: store.sync("vault").fetch(),
        lambda: _as_named(found.head),
        lambda: _as_named(lambda: found.snapshot("x")),
        lambda: _as_named(found.pull),
        lambda: _as_named(found.push),
        lambda: store.repository("no-such-location"),
        lambda: store.lease("run"),
        lambda: store.requeue_journal("x"),
        lambda: store.sweep_vault("vault", lambda body: []),
        lambda: _commit_one_step(store),
    ]
    for attempt in attempts:
        with pytest.raises((AccessDenied, facade_mod.CapabilityError)):
            attempt()
    assert store.list("pages") == []
    assert store.recall("q") == []
    assert store.read_refusal() is not None and store.read_refusal("vault") is not None
    assert store.would_refuse_read("vault")
    # Refused by this store's own authorizer, it moves nothing (athenaeum#3353). The cache
    # dir is outside the knowledge root, the case in which the move runs under a store.
    leftover = store.directory("wiki") / "batch_reservations.jsonl"
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text("{}\n", encoding="utf-8")
    moved = tmp_path / "cache" / leftover.name
    assert not moved.is_relative_to(store.directory())
    authorizer.asked.clear()
    _as_named(lambda: store.migrate_legacy_ledger(leftover.name, moved))
    assert [question[1:] for question in authorizer.asked] == [("read", "wiki-markdown-embedded")]
    assert leftover.read_text(encoding="utf-8") == "{}\n" and not moved.exists()
    assert calls == []
    # an unknown name is not forwarded to the legacy store
    with pytest.raises(AttributeError):
        store.iter_records
    with pytest.raises(AttributeError):
        store.read_only_surfaces


def test_the_legacy_ledger_move_asks_the_stores_own_authorizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allowed, the move happens, each step asks this store, and no other store is opened."""
    authorizer = RecordingAuthorizer()
    store = facade(tmp_path, VAULT_CONFIG, authorizer=authorizer)
    leftover = store.directory("wiki") / "batch_reservations.jsonl"
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_text("{}\n", encoding="utf-8")
    moved = tmp_path / "cache" / leftover.name

    def other_store(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a live store opened another one for its own ledger")

    monkeypatch.setattr(facade_mod, "facade_for", other_store)
    authorizer.asked.clear()
    _as_named(lambda: store.migrate_legacy_ledger(leftover.name, moved))
    assert moved.read_text(encoding="utf-8") == "{}\n" and not leftover.exists()
    assert {question[1] for question in authorizer.asked} == {"read", "put", "delete"}


def test_read_many_leaves_out_missing_objects(tmp_path: Path) -> None:
    store = facade(tmp_path)
    store.pages.put("a.md", b"1")
    assert store.pages.read_many(["a.md", "missing.md"]) == {"a.md": b"1"}
