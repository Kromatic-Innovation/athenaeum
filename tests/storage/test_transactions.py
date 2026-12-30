# SPDX-License-Identifier: Apache-2.0
"""Transactions over compare-and-swap: journal, order, crash recovery, sweep (athenaeum#3238)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from athenaeum.storage import lease as lease_mod
from athenaeum.storage import txn
from athenaeum.storage.backend import (
    ANY,
    BackendKeyError,
    ConflictError,
    Key,
    LeaseLostError,
    Meta,
    NotFoundError,
    list_all,
)
from athenaeum.storage.backends.memory import MemoryBackend
from tests.storage.txn_support import (  # noqa: F401
    HOME,
    KINDS,
    LABELS,
    STEP_COUNT,
    VAULT,
    Env,
    SimulatedCrash,
    _clean_lease_table,
    assert_complete,
    assert_consistent,
    crash_at,
    extract_hash,
    make_env,
    ref_body,
    referenced,
    seed,
    settle,
    stage,
    sweep_orphans,
    vault_key,
)


@pytest.fixture(params=KINDS)
def env(request: pytest.FixtureRequest, tmp_path: Path) -> Env:
    return make_env(request.param, tmp_path)


def _commit(env: Env, on_step: txn.StepHook | None = None) -> lease_mod.LeaseHandle:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, on_step)
    stage(t, versions)
    t.commit()
    return handle


# -- the happy path and the order ---------------------------------------------------


def test_a_commit_applies_every_step_and_drops_its_journal(env: Env) -> None:
    handle = _commit(env)
    assert_complete(env)
    handle.release()


class _Logging(MemoryBackend):
    """A memory backend that records the order of every put and delete outside the journal."""

    def __init__(self, log: list[tuple[str, str]], tag: str) -> None:
        super().__init__()
        self._ops = log
        self._tag = tag

    def put(self, key: Key, data: bytes, *, expect: object = ANY) -> str:
        if key.namespace != "journal":
            self._ops.append(("put", f"{self._tag}:{key.name}"))
        return super().put(key, data, expect=expect)

    def delete(self, key: Key, *, expect: object = ANY) -> bool:
        if key.namespace != "journal":
            self._ops.append(("delete", f"{self._tag}:{key.name}"))
        return super().delete(key, expect=expect)


def test_create_order_is_vault_then_page_and_delete_order_is_page_then_vault(
    tmp_path: Path,
) -> None:
    log: list[tuple[str, str]] = []
    env = make_env("memory", tmp_path)
    env.home, env.vault = _Logging(log, "home"), _Logging(log, "vault")
    versions = seed(env)
    log.clear()
    handle = env.take()
    t = env.transaction(handle)
    stage(t, versions)  # added in the worst order: the page delete first
    t.commit()
    where = {entry: i for i, entry in enumerate(log)}

    def at(op: str, tag: str, fragment: str) -> int:
        (index,) = [
            i
            for (o, n), i in where.items()
            if o == op and n.startswith(tag + ":") and fragment in n
        ]
        return index

    assert at("put", "vault", "/note/a/") < at("put", "home", "a.md")
    assert at("put", "vault", "/note/b/") < at("put", "home", "b.md")
    assert at("put", "home", "a.md") < at("delete", "home", "c.md")
    # a transaction never deletes a vault version: that is the sweep's job
    assert not [n for (o, n) in where if o == "delete" and n.startswith("vault:")]
    handle.release()


def test_a_move_creates_the_destination_before_it_deletes_the_source(env: Env) -> None:
    env.home.put(Key("pages", "old.md"), b"body", expect=None)
    meta = env.home.stat(Key("pages", "old.md"))
    assert meta is not None
    handle = env.take()
    t = env.transaction(handle, crash_at("step:0"))
    t.move(HOME, Key("pages", "old.md"), Key("pages", "new.md"), expect=meta.version)
    with pytest.raises(SimulatedCrash):
        t.commit()
    assert sorted(env.pages()) == ["new.md", "old.md"]  # under both names, never neither
    handle.release()
    env.take().release()
    assert env.pages() == {"new.md": b"body"}
    assert env.journals() == []


def test_a_transaction_never_overwrites_blind(env: Env) -> None:
    t = env.transaction(None)
    with pytest.raises(ValueError):
        t.put(HOME, Key("pages", "x.md"), b"x", expect=ANY)
    with pytest.raises(ValueError):
        t.delete(HOME, Key("pages", "x.md"), expect=ANY)  # type: ignore[arg-type]


def test_a_commit_without_a_lease_takes_the_txn_lease_and_gives_it_back(env: Env) -> None:
    t = env.transaction(None)
    t.put(HOME, Key("pages", "x.md"), b"x", expect=None)
    t.commit()
    assert env.pages() == {"x.md": b"x"}
    assert lease_mod.peek(env.scope, "txn") is None


# -- crash at every step -----------------------------------------------------------


@pytest.mark.parametrize("how", ["released", "expired"])
@pytest.mark.parametrize("label", LABELS)
def test_a_crash_at_any_step_is_completed_by_the_next_lease_acquisition(
    env: Env, label: str, how: str
) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at(label))
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    assert_consistent(env)  # no page references a missing record, even before recovery
    if "c.md" in env.pages():  # a live page keeps its vault version
        assert txn.vault_name("note", "c", b"secret-c0") in env.vault_names()
    assert len(env.journals()) == 1
    if how == "released":
        handle.release()
    else:  # the process died holding it (the kernel drops its lock); the record runs out
        lease_mod._forget_holds_after_fork()
        env.clock.t += 120
    fresh = env.take()  # recovery runs on acquisition
    settle(env)
    assert fresh.fence > handle.fence
    fresh.release()


@pytest.mark.parametrize("recovery_label", [f"step:{i}" for i in range(STEP_COUNT)])
def test_a_crash_during_recovery_is_finished_by_the_next_recovery(
    env: Env, recovery_label: str
) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at("step:1"))
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    handle.release()
    with pytest.raises(SimulatedCrash):
        env.take(hook=crash_at(recovery_label))
    assert_consistent(env)
    assert lease_mod.peek(env.scope, "txn") is None  # the failed acquisition let go
    assert len(env.journals()) == 1
    env.take().release()
    settle(env)


def test_recovery_skips_a_step_whose_object_changed_after_journaling(env: Env) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at("journaled"))
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    handle.release()
    # Others write before recovery: page a is rewritten, page c is rewritten too.
    env.home.put(Key("pages", "a.md"), b"ref:someone-else\n", expect=versions["a"])
    env.home.put(Key("pages", "c.md"), b"ref:also-someone-else\n", expect=versions["c"])
    env.take().release()
    pages = env.pages()
    assert pages["a.md"] == b"ref:someone-else\n"  # never overwritten
    assert pages["c.md"] == b"ref:also-someone-else\n"  # its delete was skipped ...
    assert txn.vault_name("note", "c", b"secret-c0") in env.vault_names()  # ... so was its vault
    assert referenced(pages["b.md"]) == txn.content_hash(b"secret-b")  # the rest completed
    assert env.journals() == []


def test_recovery_counts_a_step_that_already_wrote_its_bytes_as_done(env: Env) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at("step:3"))  # a and b written, c not yet deleted
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    handle.release()
    seen: list[str] = []
    fresh = env.take(hook=seen.append)
    assert seen == [f"step:{i}" for i in range(STEP_COUNT)]
    assert_complete(env)
    fresh.release()


def test_recovery_runs_only_for_journals_whose_owner_lease_is_not_held(env: Env) -> None:
    import base64
    import json

    owner = env.take("other", holder="proc-A", scope="A")  # a journal owned by another lease
    doc = {
        "id": "j",
        "owner": {"lease": "other", "holder": owner.holder, "fence": owner.fence},
        "steps": [
            {
                "kind": "put",
                "location": HOME,
                "namespace": "pages",
                "name": "b.md",
                "expect": None,
                "data": base64.b64encode(b"b").decode(),
                "phase": 1,
            }
        ],
    }
    env.home.put(Key("journal", "txn/j"), json.dumps(doc).encode(), expect=None)
    taker = env.take("txn", holder="proc-B", scope="B")  # recovery runs on this acquisition
    assert env.journals() == ["txn/j"]  # untouched: its owner still holds "other"
    assert "b.md" not in env.pages()
    report = txn.recover(env.home, env.resolve, taker)
    assert report.held == ("j",) and report.replayed == ()
    # The owner's lease runs out; the next recovery replays it.
    env.clock.t += 120
    taker.release()
    env.take("txn", holder="proc-C", scope="C").release()
    assert env.pages() == {"b.md": b"b"}
    assert env.journals() == []


def test_recovery_and_commits_refuse_a_lease_that_is_not_txn(env: Env) -> None:
    other = env.take("other")
    with pytest.raises(ValueError, match="txn"):
        txn.recover(env.home, env.resolve, other)
    with pytest.raises(ValueError, match="txn"):
        env.transaction(other)
    running = env.take("run", holder="a-run", scope="R")
    with pytest.raises(ValueError, match="txn"):
        env.transaction(running)  # a commit under the run lease is refused outright
    running.release()
    other.release()


def test_a_journal_that_touches_an_unreachable_location_is_deferred_not_dropped(
    env: Env,
) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at("journaled"))
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    handle.release()
    other = lease_mod.acquire(env.home, "txn", scope=env.scope, clock=env.clock, renew=False)
    home_only = txn.recover(env.home, lambda loc, op: env.home if loc == HOME else None, other)
    assert len(home_only.deferred) == 1
    assert len(env.journals()) == 1  # kept for a caller that can reach the vault
    assert "b.md" not in env.pages()  # and nothing was half-applied
    other.release()
    env.take().release()
    assert_complete(env)


# -- interleaved writers and create-only vault versions ----------------------------


def test_two_interleaved_writers_never_mix_their_vault_values(env: Env) -> None:
    versions = seed(env)
    page = Key("pages", "a.md")
    handle = env.take()

    def writer_a() -> None:
        t = env.transaction(handle)
        h = t.put_vault(VAULT, "note", "a", b"value-from-A")
        t.put(HOME, page, ref_body(h), expect=versions["a"])
        t.commit()

    fired: list[str] = []

    def while_b_is_journaled(label: str) -> None:
        if label == "journaled" and not fired:
            fired.append(label)
            writer_a()  # A commits entirely in the middle of B's commit

    t_b = env.transaction(handle, while_b_is_journaled)
    hb = t_b.put_vault(VAULT, "note", "a", b"value-from-B")
    t_b.put(HOME, page, ref_body(hb), expect=versions["a"])
    with pytest.raises(txn.TransactionConflict) as caught:
        t_b.commit()
    assert caught.value.skipped == (f"{HOME}:pages:a.md",)
    body = env.pages()["a.md"]
    assert referenced(body) == txn.content_hash(b"value-from-A")
    assert env.vault.read(vault_key("note", "a", b"value-from-A")) == b"value-from-A"
    assert_consistent(env)
    # B's version is an orphan of the lost race; the sweep removes it, not A's.
    orphan = txn.vault_name("note", "a", b"value-from-B")
    assert orphan in env.vault_names()
    removed = txn.sweep(
        env.vault,
        VAULT,
        handle,
        page_sources={HOME: env.home, VAULT: env.vault},
        extract=extract_hash,
        now=time.time() + txn.GRACE_SECONDS + 10,
    )
    assert orphan in removed  # (as is the superseded original a0: unreferenced too)
    assert txn.vault_name("note", "a", b"value-from-A") in env.vault_names()
    handle.release()


def test_a_stale_expectation_fails_before_anything_is_written(env: Env) -> None:
    versions = seed(env)
    env.home.put(Key("pages", "a.md"), b"ref:newer\n", expect=versions["a"])
    handle = env.take()
    t = env.transaction(handle)
    stage(t, versions)
    with pytest.raises(txn.TransactionConflict):
        t.commit()
    assert env.journals() == []
    assert "b.md" not in env.pages()
    assert txn.vault_name("note", "b", b"secret-b") not in env.vault_names()
    handle.release()


def test_a_vault_version_is_create_only_and_never_overwritten(env: Env) -> None:
    key = vault_key("note", "a", b"v1")
    env.vault.put(key, b"v1", expect=None)
    handle = env.take()
    # The same bytes address the same object: staging them again is harmless.
    t = env.transaction(handle)
    t.put_vault(VAULT, "note", "a", b"v1")
    t.commit()
    assert env.vault.read(key) == b"v1"
    # Different bytes at an existing version are refused, never written.
    t2 = env.transaction(handle)
    t2.put(VAULT, key, b"tampered", expect=None, vault=True)
    with pytest.raises(txn.TransactionConflict):
        t2.commit()
    assert env.vault.read(key) == b"v1"
    # A version is named by its content.
    assert txn.vault_name("note", "a", b"v1").endswith("/" + txn.content_hash(b"v1"))
    assert txn.vault_name("note", "a", b"v2") != txn.vault_name("note", "a", b"v1")
    handle.release()


# -- fences ------------------------------------------------------------------------


def test_a_stale_holders_commit_is_refused_and_writes_nothing(env: Env) -> None:
    versions = seed(env)
    stale = env.take(holder="proc-A", scope="A")
    env.clock.t += 120
    fresh = env.take(holder="proc-B", scope="B")  # takes over: a higher fence
    assert fresh.fence == stale.fence + 1
    t = env.transaction(stale)
    stage(t, versions)
    with pytest.raises(LeaseLostError):
        t.commit()
    assert env.journals() == []
    assert sorted(env.pages()) == ["a.md", "c.md"]
    fresh.release()


def test_a_holder_that_loses_its_lease_mid_commit_stops_and_the_new_holder_finishes(
    tmp_path: Path,
) -> None:
    env = make_env("memory", tmp_path)  # declares fenced_writes: refused atomically
    assert env.home.capabilities.fenced_writes
    versions = seed(env)
    stale = env.take(holder="proc-A", scope="A")
    taken: list[lease_mod.LeaseHandle] = []

    def takeover(label: str) -> None:
        if label == "journaled" and not taken:
            env.clock.t += 120
            taken.append(env.take(holder="proc-B", scope="B"))  # recovers A's journal

    t = env.transaction(stale, takeover)
    stage(t, versions)
    with pytest.raises(LeaseLostError):
        t.commit()
    assert_complete(env)
    taken[0].release()


class _PausedHolder(MemoryBackend):
    """A compare-and-swap-only backend: a hook runs between a check and the write."""

    def __init__(self) -> None:
        super().__init__()
        self.capabilities = type(self.capabilities)(
            read_many=True, read_stream=True, append=True, move=True, changes=True
        )
        self.before_put: object = None

    def put(self, key: Key, data: bytes, *, expect: object = ANY) -> str:
        hook, self.before_put = self.before_put, None
        if callable(hook) and key.namespace == "pages":
            hook()
        return super().put(key, data, expect=expect)


def test_on_a_cas_only_backend_a_paused_holder_never_overwrites_a_newer_version(
    tmp_path: Path,
) -> None:
    backend = _PausedHolder()
    assert not backend.capabilities.fenced_writes
    clock_env = make_env("memory", tmp_path)
    page = Key("pages", "p.md")
    v1 = backend.put(page, b"v1", expect=None)
    holder = lease_mod.acquire(
        backend, "run", scope="paused", clock=clock_env.clock, ttl=60.0, holder="A"
    )

    def newer_holder_writes() -> None:
        meta = backend.stat(page)
        assert isinstance(meta, Meta)
        backend.put(page, b"from-B", expect=meta.version)

    backend.before_put = newer_holder_writes
    with pytest.raises(ConflictError) as caught:
        holder.fenced_put(backend, page, b"from-A", expect=v1)
    assert not isinstance(caught.value, LeaseLostError)
    assert backend.read(page) == b"from-B"
    holder.release()


# -- sweep -------------------------------------------------------------------------


def _sweep(env: Env, handle: lease_mod.LeaseHandle, *, now: float, **kw: object) -> list[str]:
    return txn.sweep(
        env.vault,
        VAULT,
        handle,
        page_sources=kw.pop("page_sources", {HOME: env.home, VAULT: env.vault}),  # type: ignore[arg-type]
        extract=extract_hash,
        now=now,
        **kw,  # type: ignore[arg-type]
    )


def test_the_sweep_deletes_only_unreferenced_versions_past_the_grace_period(env: Env) -> None:
    keep, orphan = b"kept", b"orphan"
    for data in (keep, orphan):
        env.vault.put(vault_key("note", "s", data), data, expect=None)
    env.home.put(Key("pages", "s.md"), ref_body(txn.content_hash(keep)), expect=None)
    handle = env.take()
    kept_name = txn.vault_name("note", "s", keep)
    assert _sweep(env, handle, now=time.time() + 5) == []  # younger than the grace period
    past = _sweep(env, handle, now=time.time() + txn.GRACE_SECONDS + 10)
    assert past == [txn.vault_name("note", "s", orphan)]
    assert env.vault_names() == {kept_name}
    handle.release()


def test_the_sweep_keeps_an_old_version_a_page_references_again(env: Env) -> None:
    """A re-reference of an existing version never touches its mtime, so the grace period
    cannot protect it: the pages the sweep reads itself do."""
    data = b"entity-v1"
    t = env.transaction(None)
    h = t.put_vault(VAULT, "person", "u1", data)
    t.commit()
    far = time.time() + 2 * txn.GRACE_SECONDS  # the version is now far older than the grace
    t2 = env.transaction(None)
    t2.put_vault(VAULT, "person", "u1", data)  # same bytes: already there, mtime untouched
    t2.put(HOME, Key("pages", "p.md"), ref_body(h), expect=None)
    t2.commit()
    handle = env.take()
    assert _sweep(env, handle, now=far) == []
    assert txn.vault_name("person", "u1", data) in env.vault_names()
    handle.release()


def test_the_sweep_refuses_and_deletes_nothing_when_a_page_cannot_be_read(env: Env) -> None:
    env.vault.put(vault_key("note", "s", b"o"), b"o", expect=None)

    class Unreadable(MemoryBackend):
        def list(self, namespace: str, prefix: str = "", **kw: object):  # type: ignore[no-untyped-def]
            raise PermissionError("no read grant")

    handle = env.take()
    with pytest.raises(txn.SweepRefused):
        _sweep(
            env,
            handle,
            now=time.time() + txn.GRACE_SECONDS + 10,
            page_sources={HOME: Unreadable(), VAULT: env.vault},
        )
    assert len(env.vault_names()) == 1
    handle.release()


def test_a_commit_during_the_scan_is_not_blocked_and_its_version_is_kept(env: Env) -> None:
    """The scan holds neither the barrier nor (in the facade) txn, so a commit runs while it
    scans; the delete phase re-reads what changed since and keeps the version it now uses."""
    import threading

    data = b"entity-v1"
    t = env.transaction(None)
    h = t.put_vault(VAULT, "person", "u1", data)
    t.commit()
    handle = env.take()
    finished = threading.Event()

    def writer() -> None:
        # Re-files the entity against the same (old) version, in another thread of
        # this process, while the sweep is scanning.
        t2 = env.transaction(handle)
        t2.put_vault(VAULT, "person", "u1", data)
        t2.put(HOME, Key("pages", "p.md"), ref_body(h), expect=None)
        t2.commit()
        finished.set()

    thread = threading.Thread(target=writer)
    started: list[bool] = []
    original = txn._references

    def spying(*a: object, **kw: object) -> set[str]:
        found = original(*a, **kw)  # type: ignore[arg-type]
        thread.start()  # the scan is done, the sweep has not deleted yet
        started.append(True)
        assert finished.wait(10), "the commit was blocked by the scan"
        return found

    txn._references = spying  # type: ignore[assignment]
    try:
        removed = _sweep(env, handle, now=time.time() + 2 * txn.GRACE_SECONDS)
    finally:
        txn._references = original  # type: ignore[assignment]
    thread.join(timeout=10)
    assert finished.is_set() and started
    assert removed == []  # the page written during the scan references it
    assert_consistent(env)
    assert txn.vault_name("person", "u1", data) in env.vault_names()
    handle.release()


def test_a_commit_never_needs_the_run_lease_and_ignores_a_run_in_progress(env: Env) -> None:
    running = env.take("run", holder="another-run", scope="R")  # a run is in progress
    t = env.transaction(None)
    t.put(HOME, Key("pages", "x.md"), b"x", expect=None)
    t.commit()
    assert env.pages() == {"x.md": b"x"}
    running.release()


def test_the_sweep_keeps_a_version_a_pending_journal_will_still_use(env: Env) -> None:
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle, crash_at("step:1"))  # vault versions written, pages not yet
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    removed = _sweep(env, handle, home=env.home, now=time.time() + txn.GRACE_SECONDS + 10)
    new_a = txn.vault_name("note", "a", b"secret-a1")
    assert new_a not in removed
    assert new_a in env.vault_names()
    handle.release()


# -- a step that needs another one ------------------------------------------------------------


def _strip_needs(env: Env) -> None:
    """Make the journal one from before a step said what it needs."""
    (key,) = [Key("journal", name) for name in env.journals()]
    journal = json.loads(env.home.read(key))
    for step in journal["steps"]:
        del step["id"], step["needs"]
    env.home.put(key, json.dumps(journal).encode())


@pytest.mark.parametrize("old_journal", [False, True])
def test_a_replayed_move_keeps_the_source_when_the_destination_is_another_page(
    env: Env, old_journal: bool
) -> None:
    env.home.put(Key("pages", "old.md"), b"body", expect=None)
    meta = env.home.stat(Key("pages", "old.md"))
    assert meta is not None
    handle = env.take()
    t = env.transaction(handle, crash_at("journaled"))
    t.move(HOME, Key("pages", "old.md"), Key("pages", "new.md"), expect=meta.version)
    with pytest.raises(SimulatedCrash):
        t.commit()
    if old_journal:
        _strip_needs(env)
    env.home.put(Key("pages", "new.md"), b"somebody else's", expect=None)
    handle.release()
    env.take().release()
    assert env.pages() == {"new.md": b"somebody else's", "old.md": b"body"}
    assert env.journals() == []


def test_a_step_runs_only_after_the_ones_it_needs(env: Env) -> None:
    """Two pairs: one put loses a race, and only what needs it is left alone."""
    for name in ("a", "b", "c", "d"):
        env.home.put(Key("pages", f"{name}.md"), name.encode(), expect=None)

    def version(name: str) -> str:
        meta = env.home.stat(Key("pages", f"{name}.md"))
        assert meta is not None
        return meta.version

    def raced(label: str) -> None:
        if label == "journaled":
            env.home.put(Key("pages", "a.md"), b"raced")

    handle = env.take()
    t = env.transaction(handle, raced)
    a = t.put(HOME, Key("pages", "a.md"), b"A", expect=version("a"))
    b = t.put(HOME, Key("pages", "b.md"), b"B", expect=version("b"))
    t.put(HOME, Key("pages", "e.md"), b"E", expect=None, needs=[a])
    t.delete(HOME, Key("pages", "c.md"), expect=version("c"), needs=[a])
    t.delete(HOME, Key("pages", "d.md"), expect=version("d"), needs=[b])
    with pytest.raises(ValueError):
        t.put(HOME, Key("pages", "f.md"), b"F", expect=None, needs=[5])
    with pytest.raises(txn.TransactionConflict) as raised:
        t.commit()
    assert raised.value.applied == 2 and len(raised.value.skipped) == 3
    assert env.pages() == {"a.md": b"raced", "b.md": b"B", "c.md": b"c"}
    handle.release()


@pytest.mark.parametrize("old_journal", [False, True])
def test_what_needs_an_erased_step_is_not_replayed(env: Env, old_journal: bool) -> None:
    env.home.put(Key("pages", "c.md"), b"c", expect=None)
    meta = env.home.stat(Key("pages", "c.md"))
    assert meta is not None
    handle = env.take()
    t = env.transaction(handle, crash_at("journaled"))
    t.put(HOME, Key("pages", "a.md"), b"A", expect=None)
    t.delete(HOME, Key("pages", "c.md"), expect=meta.version)
    with pytest.raises(SimulatedCrash):
        t.commit()
    if old_journal:
        _strip_needs(env)
    txn.scrub_journals(env.home, handle, match=lambda step: step.key.name == "a.md")
    handle.release()
    env.take().release()
    assert env.pages() == {"c.md": b"c"} and env.journals() == []


def test_the_sweep_runs_only_under_the_txn_lease_and_only_while_it_is_held(env: Env) -> None:
    env.vault.put(vault_key("note", "s", b"o"), b"o", expect=None)
    other = env.take("other")
    with pytest.raises(ValueError):
        _sweep(env, other, now=time.time() + 1e6)
    other.release()
    stale = env.take("txn", holder="proc-A", scope="A")
    env.clock.t += 120
    env.take("txn", holder="proc-B", scope="B")
    with pytest.raises(LeaseLostError):
        _sweep(env, stale, now=time.time() + 1e6)
    assert len(env.vault_names()) == 1  # nothing deleted


# -- a transaction never deletes a vault version ----------------------------------------------


@pytest.mark.parametrize("crash", ["journaled", "step:0"])
def test_a_deferred_page_delete_replayed_later_never_orphans_a_newer_reference(
    env: Env, crash: str
) -> None:
    """The scenario of the review probes: a delete is journaled, a newer page re-files the
    entity against the same content-addressed version, and the old journal is replayed
    later. The vault version is never touched, so nothing dangles."""
    d = b"body"
    t = env.transaction(None)
    h = t.put_vault(VAULT, "person", "u2", d)
    t.put(HOME, Key("pages", "a.md"), ref_body(h), expect=None)
    t.commit()
    v2 = vault_key("person", "u2", d)
    a_version = env.home.stat(Key("pages", "a.md")).version  # type: ignore[union-attr]
    owner = env.take(holder="lease:otherhost:1:x", scope="A")
    t1 = env.transaction(owner, crash_at(crash))
    t1.delete(HOME, Key("pages", "a.md"), expect=a_version)
    with pytest.raises(SimulatedCrash):
        t1.commit()
    env.clock.t += 1000
    lease_mod._TABLE.clear()
    # A restricted caller cannot reach the vault: the journal is deferred.
    restricted = lease_mod.acquire(
        env.home,
        "txn",
        scope=env.scope,
        clock=env.clock,
        holder="lease:h:2:y",
        renew=False,
        recover=lambda h: txn.recover(
            env.home, lambda loc, op: env.home if loc == HOME else None, h
        ),
    )
    t2 = env.transaction(restricted)  # the entity is re-filed, referencing the same version
    t2.put(HOME, Key("pages", "b.md"), ref_body(h), expect=None)
    t2.commit()
    restricted.release()
    env.clock.t += 1000
    env.take().release()  # a privileged caller replays the old journal
    assert env.vault.stat(v2) is not None  # b.md references it
    assert_consistent(env)
    assert env.journals() == []


# -- a journal that cannot be applied --------------------------------------------------------------


class _Refusing(MemoryBackend):
    """A location that fails with *error* on every write."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def put(self, key: Key, data: bytes, *, expect: object = ANY) -> str:
        raise self._error


def _journal_doc(location: str) -> bytes:
    import base64
    import json

    return json.dumps(
        {
            "id": "p",
            "owner": {"lease": "txn", "holder": "lease:h:1:t", "fence": 1},
            "steps": [
                {
                    "kind": "put",
                    "location": location,
                    "namespace": "pages",
                    "name": "records/note/q/abc",
                    "expect": None,
                    "data": base64.b64encode(b"x").decode(),
                    "phase": 1,
                }
            ],
        }
    ).encode()


def _acquire_with(env: Env, backends: dict) -> lease_mod.LeaseHandle:  # type: ignore[type-arg]
    return lease_mod.acquire(
        env.home,
        "txn",
        scope=env.scope,
        clock=env.clock,
        renew=False,
        recover=lambda h: txn.recover(env.home, lambda loc, op: backends.get(loc), h),
    )


def test_a_journal_a_location_refuses_for_good_is_quarantined_and_never_wedges_the_lease(
    env: Env,
) -> None:
    import json

    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(BackendKeyError("unknown namespace 'gone'"))
    for _ in range(2):  # the lease is acquired both times
        _acquire_with(env, backends).release()
    assert env.journals() == []
    assert [m.key.name for m in list_all(env.home, "journal", txn.QUARANTINE_PREFIX)] == [
        "quarantine/p"
    ]
    note = json.loads(env.home.read(Key("journal", "quarantine/p")))
    assert note["reason"].startswith("cannot be applied")


@pytest.mark.parametrize("error", [PermissionError("EACCES"), OSError(28, "ENOSPC")])
def test_a_transient_failure_leaves_the_journal_in_place_and_retries_next_time(
    env: Env, error: Exception
) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(error)
    for _ in range(2):  # never wedges, never moves the journal aside
        _acquire_with(env, backends).release()
    assert env.journals() == ["txn/p"]
    assert list_all(env.home, "journal", txn.QUARANTINE_PREFIX) == []
    _acquire_with(env, dict(env.backends)).release()  # the location works again
    assert env.journals() == []


def test_a_quarantined_journals_targets_stay_protected_from_the_sweep(env: Env) -> None:
    target = vault_key("note", "q", b"x")
    env.vault.put(target, b"x", expect=None)
    import json

    doc = json.loads(_journal_doc(VAULT))
    doc["steps"][0]["name"] = target.name
    env.home.delete(Key("journal", "txn/p"))
    env.home.put(Key("journal", "txn/p"), json.dumps(doc).encode(), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(BackendKeyError("unknown namespace 'gone'"))
    _acquire_with(env, backends).release()  # quarantined
    assert env.journals() == []
    handle = env.take()
    removed = _sweep(env, handle, home=env.home, now=time.time() + txn.GRACE_SECONDS + 10)
    assert target.name not in removed
    assert target.name in env.vault_names()
    handle.release()


class _NoQuarantine:
    """The journal backend, except that setting a journal aside fails."""

    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)

    def put(self, key: Key, data: bytes, *, expect: object = ANY) -> str:
        if key.name.startswith(txn.QUARANTINE_PREFIX):
            raise OSError(28, "ENOSPC")
        return self._inner.put(key, data, expect=expect)  # type: ignore[attr-defined,no-any-return]


def test_a_failed_quarantine_never_wedges_the_lease(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), b"not json", expect=None)  # cannot be decoded
    for _ in range(2):
        handle = lease_mod.acquire(
            env.home, "txn", scope=env.scope, clock=env.clock, renew=False
        )  # no recovery of its own
        report = txn.recover(_NoQuarantine(env.home), env.resolve, handle)  # type: ignore[arg-type]
        assert report.quarantined == ("p",)  # reported, though it could not be moved
        handle.release()
    assert env.journals() == ["txn/p"]  # still there to try again, nothing wedged


def test_doctor_lists_quarantined_journals(tmp_path: Path, open_test_store) -> None:
    from athenaeum import doctor

    root = tmp_path / "knowledge"
    root.mkdir()
    assert doctor.check_quarantined_journals(open_test_store(root)).status == "ok"
    backend = lease_mod.backend_for_root(root)
    backend.put(Key("journal", "quarantine/p1"), b"{}", expect=None)
    backend.put(Key("journal", "quarantine/p2"), b"{}", expect=None)
    result = doctor.check_quarantined_journals(open_test_store(root))
    assert result.status == "warn"
    assert "2 transaction journal(s)" in result.detail and "p1" in result.detail


# -- the sweep re-checks pending journals and its own hold ------------------------------------


def test_the_sweep_reads_pending_journals_again_before_it_deletes(env: Env) -> None:
    import base64
    import json

    orphan = b"orphan"
    key = vault_key("note", "s", orphan)
    env.vault.put(key, orphan, expect=None)
    handle = env.take()

    def extract_then_journal(body: bytes) -> list[str]:
        # A journal naming the orphan appears while the sweep is scanning pages.
        doc = {
            "id": "late",
            "owner": {"lease": "txn", "holder": "lease:h:1:t", "fence": 1},
            "steps": [
                {
                    "kind": "put",
                    "location": VAULT,
                    "namespace": "pages",
                    "name": key.name,
                    "expect": None,
                    "data": base64.b64encode(orphan).decode(),
                    "phase": 0,
                }
            ],
        }
        if not env.journals():
            env.home.put(Key("journal", "txn/late"), json.dumps(doc).encode(), expect=None)
        return extract_hash(body)

    env.home.put(Key("pages", "p.md"), b"not a reference", expect=None)
    removed = txn.sweep(
        env.vault,
        VAULT,
        handle,
        page_sources={HOME: env.home, VAULT: env.vault},
        extract=extract_then_journal,
        home=env.home,
        now=time.time() + txn.GRACE_SECONDS + 10,
    )
    assert removed == []
    assert key.name in env.vault_names()
    handle.release()


def test_a_sweep_whose_txn_hold_ran_out_deletes_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The review probe: renewal fails with EIO, the TTL passes, another holder takes txn
    and commits, and the sweep must abort rather than delete a now-referenced version."""
    import threading

    from athenaeum.storage import backend as b

    home = MemoryBackend()
    orphan = b"old"
    key = vault_key("person", "u", orphan)
    home.put(key, orphan, expect=None)
    home.put(Key("pages", "p.md"), b"x", expect=None)
    real_renew = b.renew_lease

    def flaky_renew(backend, lease, ttl, now=None):  # type: ignore[no-untyped-def]
        if threading.current_thread().name.startswith("athenaeum-lease"):
            raise OSError(5, "EIO")
        return real_renew(backend, lease, ttl, now=now)

    monkeypatch.setattr(b, "renew_lease", flaky_renew)
    mine = lease_mod.acquire(
        home, "txn", scope="A", ttl=0.5, holder="lease:otherhost:1:a"
    )  # its renewal thread fails every time
    taken: list[lease_mod.LeaseHandle] = []

    def slow_extract(body: bytes) -> list[str]:
        time.sleep(1.2)  # the TTL passes while the sweep scans
        if not taken:
            taken.append(
                lease_mod.acquire(home, "txn", scope="B", holder="lease:otherhost:9:o", renew=False)
            )  # another process commits now: it may reference the old version
        return []

    with pytest.raises(LeaseLostError):
        txn.sweep(
            home,
            "home",
            mine,
            page_sources={"home": home},
            extract=slow_extract,
            home=home,
            now=time.time() + txn.GRACE_SECONDS + 10,
        )
    assert home.stat(key) is not None  # kept
    assert mine.lost
    taken[0].release()


# -- deferred journals: counted, quarantined on a permanent error, reported by the doctor ----------


def _deferral(env: Env, txn_id: str = "p") -> dict:  # type: ignore[type-arg]
    import json

    return json.loads(env.home.read(Key("journal", f"{txn.DEFERRED_PREFIX}{txn_id}")))


def test_a_permanent_permission_error_quarantines_only_after_the_count_and_the_time(
    env: Env,
) -> None:
    import json

    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(PermissionError(13, "EACCES"))
    # A flap: many failures in a moment never set a recoverable journal aside.
    for attempt in range(1, txn.MAX_DEFERRALS + 3):
        _acquire_with(env, backends).release()
        assert env.journals() == ["txn/p"]
        assert _deferral(env)["count"] == attempt
    env.clock.t += txn.DEFERRED_REPORT_SECONDS  # the failure has persisted for the window
    _acquire_with(env, backends).release()
    assert env.journals() == []
    note = json.loads(env.home.read(Key("journal", "quarantine/p")))
    assert note["reason"].startswith(f"deferred {txn.MAX_DEFERRALS + 3} times over 1.0h")
    assert note["reason"].endswith("on a permanent error: EACCES")
    assert env.home.stat(Key("journal", f"{txn.DEFERRED_PREFIX}p")) is None  # record cleared


@pytest.mark.parametrize(
    "error", [PermissionError("EACCES"), OSError(30, "EROFS"), OSError(1, "EPERM")]
)
def test_every_permanent_permission_flavour_counts(env: Env, error: Exception) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(error)
    for _ in range(txn.MAX_DEFERRALS):
        _acquire_with(env, backends).release()
    assert _deferral(env)["count"] == txn.MAX_DEFERRALS
    env.clock.t += txn.DEFERRED_REPORT_SECONDS
    _acquire_with(env, backends).release()
    assert [m.key.name for m in list_all(env.home, "journal", txn.QUARANTINE_PREFIX)] == [
        "quarantine/p"
    ]


def test_a_transient_error_is_recorded_but_never_counted_or_quarantined(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(OSError(28, "ENOSPC"))
    for _ in range(txn.MAX_DEFERRALS + 2):
        _acquire_with(env, backends).release()
    env.clock.t += 10 * txn.DEFERRED_REPORT_SECONDS
    _acquire_with(env, backends).release()
    assert env.journals() == ["txn/p"]
    assert _deferral(env)["count"] == 0  # only a permission error counts
    _acquire_with(env, dict(env.backends)).release()  # the disk has room again
    assert env.journals() == []
    assert env.home.stat(Key("journal", f"{txn.DEFERRED_PREFIX}p")) is None


def test_an_authorizer_refusal_is_not_a_permanent_error(env: Env) -> None:
    """``AccessDenied`` is a ``PermissionError`` but means "this caller cannot"."""
    from athenaeum.storage.authz import AccessDenied

    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(AccessDenied("put", VAULT, "no"))
    for _ in range(txn.MAX_DEFERRALS + 1):
        _acquire_with(env, backends).release()
    env.clock.t += 10 * txn.DEFERRED_REPORT_SECONDS
    _acquire_with(env, backends).release()
    assert env.journals() == ["txn/p"]
    assert _deferral(env)["count"] == 0


def test_a_quarantined_journal_can_be_requeued_and_replays(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(BackendKeyError("unknown namespace 'gone'"))
    _acquire_with(env, backends).release()  # quarantined
    assert env.journals() == []
    handle = env.take()
    txn.requeue_journal(env.home, handle, "p")
    assert env.journals() == ["txn/p"]
    assert list_all(env.home, "journal", txn.QUARANTINE_PREFIX) == []
    with pytest.raises(NotFoundError):
        txn.requeue_journal(env.home, handle, "p")
    handle.release()
    env.take().release()  # the location works again: replayed
    assert env.journals() == []
    assert "records/note/q/abc" in env.vault_names()


def test_requeue_refuses_an_undecodable_journal_and_a_taken_id(env: Env) -> None:
    import json

    handle = env.take()
    env.home.put(
        Key("journal", "quarantine/bad"), json.dumps({"reason": "x"}).encode(), expect=None
    )
    with pytest.raises(ValueError, match="no original journal"):
        txn.requeue_journal(env.home, handle, "bad")
    inner = _journal_doc(VAULT)
    import base64

    env.home.put(
        Key("journal", "quarantine/dup"),
        json.dumps({"reason": "x", "journal": base64.b64encode(inner).decode()}).encode(),
        expect=None,
    )
    env.home.put(Key("journal", "txn/dup"), inner, expect=None)
    with pytest.raises(ValueError, match="already exists"):
        txn.requeue_journal(env.home, handle, "dup")
    handle.release()


def test_a_stale_recoverer_writes_nothing_into_quarantine(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), b"not json", expect=None)
    stale = lease_mod.acquire(
        env.home, "txn", scope=env.scope, clock=env.clock, renew=False, ttl=60.0
    )
    env.clock.t += 120
    env.take("txn", holder="proc-B", scope="B")  # a takeover (its own recovery quarantines p)
    # Put an undecodable journal back, as the new holder could not have seen it yet.
    env.home.put(Key("journal", "txn/q"), b"also not json", expect=None)
    with pytest.raises(LeaseLostError):
        txn.recover(env.home, env.resolve, stale)
    assert [m.key.name for m in list_all(env.home, "journal", txn.QUARANTINE_PREFIX)] == [
        "quarantine/p"
    ]  # only the new holder's own


def test_a_journal_a_restricted_caller_cannot_reach_is_never_counted(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    only_home = {HOME: env.home}
    for _ in range(txn.MAX_DEFERRALS + 2):
        _acquire_with(env, only_home).release()  # the vault is out of reach: not an error
    assert env.journals() == ["txn/p"]
    assert env.home.stat(Key("journal", f"{txn.DEFERRED_PREFIX}p")) is None
    _acquire_with(env, dict(env.backends)).release()  # a privileged caller replays it
    assert env.journals() == []


def test_the_deferral_record_holds_no_page_bytes_and_is_not_a_journal(env: Env) -> None:
    env.home.put(Key("journal", "txn/p"), _journal_doc(VAULT), expect=None)
    backends = dict(env.backends)
    backends[VAULT] = _Refusing(PermissionError(13, "EACCES"))
    _acquire_with(env, backends).release()
    raw = env.home.read(Key("journal", f"{txn.DEFERRED_PREFIX}p"))
    assert set(__import__("json").loads(raw)) == {"count", "first", "last", "error"}
    assert txn.pending_targets(env.home) == {(VAULT, Key("pages", "records/note/q/abc"))}


def test_the_doctor_reports_journals_pending_longer_than_the_threshold(
    tmp_path: Path, open_test_store
) -> None:
    from athenaeum import doctor

    root = tmp_path / "knowledge"
    root.mkdir()
    assert doctor.check_deferred_journals(open_test_store(root)).status == "ok"
    backend = lease_mod.backend_for_root(root)
    backend.put(Key("journal", "txn/old1"), _journal_doc(VAULT), expect=None)
    # A commit in flight is young.
    assert doctor.check_deferred_journals(open_test_store(root)).status == "ok"
    later = time.time() + 2 * txn.DEFERRED_REPORT_SECONDS
    result = doctor.check_deferred_journals(open_test_store(root), now=later)
    assert result.status == "warn"
    assert "1 transaction journal(s)" in result.detail and "old1" in result.detail
    assert "2.0h" in result.detail
    # The first recorded deferral dates the journal when it is older than the file.
    backend.put(
        Key("journal", f"{txn.DEFERRED_PREFIX}old1"),
        b'{"count": 4, "first": 1.0, "last": 2.0, "error": "EACCES"}',
        expect=None,
    )
    detail = doctor.check_deferred_journals(open_test_store(root)).detail
    assert "old1" in detail and "4 deferral(s)" in detail
