# SPDX-License-Identifier: Apache-2.0
"""Transactions over compare-and-swap: journal, order, crash recovery, sweep (athenaeum#3238)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from athenaeum.storage import lease as lease_mod
from athenaeum.storage import txn
from athenaeum.storage.backend import (
    ANY,
    ConflictError,
    Key,
    LeaseLostError,
    Meta,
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
    assert at("delete", "home", "c.md") < at("delete", "vault", "/note/c/")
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


def test_a_commit_without_a_lease_takes_the_run_lease_and_gives_it_back(env: Env) -> None:
    t = env.transaction(None)
    t.put(HOME, Key("pages", "x.md"), b"x", expect=None)
    t.commit()
    assert env.pages() == {"x.md": b"x"}
    assert lease_mod.peek(env.scope, "run") is None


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
    else:  # the process died holding it; the record runs out
        lease_mod._TABLE.clear()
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
    assert lease_mod.peek(env.scope, "run") is None  # the failed acquisition let go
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
    versions = seed(env)
    owner = env.take(holder="proc-A", scope="A")
    t = env.transaction(owner, crash_at("journaled"))
    stage(t, versions)
    with pytest.raises(SimulatedCrash):
        t.commit()
    (journal,) = env.journals()
    # Another process takes a different lease while A still holds "run".
    other = env.take("other", holder="proc-B", scope="B")
    report = txn.recover(env.home, env.resolve, other)
    assert report.held == (journal.removeprefix(txn.JOURNAL_PREFIX),)
    assert report.replayed == ()
    assert env.journals() == [journal]  # untouched
    assert "b.md" not in env.pages()
    # A's lease runs out; B takes "run" and now the journal is orphaned.
    env.clock.t += 120
    taken = env.take("run", holder="proc-B", scope="B")
    assert_complete(env)
    assert taken.fence == owner.fence + 1
    taken.release()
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
    other = lease_mod.acquire(env.home, "other", scope=env.scope, clock=env.clock)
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


def test_a_commit_waits_for_a_running_sweep_and_never_leaves_a_dangling_reference(
    env: Env,
) -> None:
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

    def extract_then_race(body: bytes) -> list[str]:
        return extract_hash(body)

    started: list[bool] = []
    original = txn._references

    def spying(*a: object, **kw: object) -> set[str]:
        found = original(*a, **kw)  # type: ignore[arg-type]
        thread.start()  # the scan is done, the sweep has not deleted yet
        started.append(True)
        assert not finished.wait(0.3), "the commit ran in the middle of the sweep"
        return found

    txn._references = spying  # type: ignore[assignment]
    try:
        removed = _sweep(env, handle, now=time.time() + 2 * txn.GRACE_SECONDS)
    finally:
        txn._references = original  # type: ignore[assignment]
    thread.join(timeout=10)
    assert finished.is_set() and started
    assert removed == [txn.vault_name("person", "u1", data)]  # swept before the commit ran
    assert_consistent(env)  # and the commit re-created it: p.md does not dangle
    assert txn.vault_name("person", "u1", data) in env.vault_names()
    handle.release()


def test_a_transaction_commits_only_under_the_run_lease(env: Env) -> None:
    other = env.take("other")
    t = env.transaction(other)
    t.put(HOME, Key("pages", "x.md"), b"x", expect=None)
    with pytest.raises(ValueError):
        t.commit()
    assert env.pages() == {}
    other.release()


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


def test_the_sweep_runs_only_under_the_run_lease_and_only_while_it_is_held(env: Env) -> None:
    env.vault.put(vault_key("note", "s", b"o"), b"o", expect=None)
    other = env.take("other")
    with pytest.raises(ValueError):
        _sweep(env, other, now=time.time() + 1e6)
    other.release()
    stale = env.take("run", holder="proc-A", scope="A")
    env.clock.t += 120
    env.take("run", holder="proc-B", scope="B")
    with pytest.raises(LeaseLostError):
        _sweep(env, stale, now=time.time() + 1e6)
    assert len(env.vault_names()) == 1  # nothing deleted


# -- recovery never deletes a vault version it did not itself free ------------------------


def test_a_deferred_journal_replayed_later_does_not_delete_a_version_a_newer_page_uses(
    env: Env,
) -> None:
    d = b"body"
    t = env.transaction(None)
    h = t.put_vault(VAULT, "person", "u2", d)
    t.put(HOME, Key("pages", "a.md"), ref_body(h), expect=None)
    t.commit()
    v2 = vault_key("person", "u2", d)
    a_version = env.home.stat(Key("pages", "a.md")).version  # type: ignore[union-attr]
    owner = env.take(holder="lease:otherhost:1:x", scope="A")
    t1 = env.transaction(owner, crash_at("step:0"))  # the page delete went through
    t1.delete(HOME, Key("pages", "a.md"), expect=a_version, vault_versions=[(VAULT, v2)])
    with pytest.raises(SimulatedCrash):
        t1.commit()
    env.clock.t += 1000
    lease_mod._TABLE.clear()
    # A restricted caller cannot reach the vault: the journal is deferred.
    restricted = lease_mod.acquire(
        env.home,
        "run",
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
    assert env.vault.stat(v2) is not None  # not deleted: b.md references it
    assert_consistent(env)
    assert env.journals() == []


# -- a journal that cannot be applied is set aside -------------------------------------------


class _Refusing(MemoryBackend):
    def put(self, key: Key, data: bytes, *, expect: object = ANY) -> str:
        raise PermissionError("not writable")


@pytest.mark.parametrize("error", ["permission", "bad-namespace"])
def test_an_unappliable_journal_is_quarantined_and_never_wedges_the_lease(
    env: Env, error: str
) -> None:
    import base64
    import json

    doc = {
        "id": "p",
        "owner": {"lease": "run", "holder": "lease:h:1:t", "fence": 1},
        "steps": [
            {
                "kind": "put",
                "location": VAULT,
                "namespace": "pages" if error == "permission" else "gone",
                "name": "a.md",
                "expect": None,
                "data": base64.b64encode(b"x").decode(),
                "phase": 1,
                "after": None,
            }
        ],
    }
    env.home.put(Key("journal", "txn/p"), json.dumps(doc).encode(), expect=None)
    backends = dict(env.backends)
    if error == "permission":
        backends[VAULT] = _Refusing()
    elif env.kind == "memory":
        pytest.skip("the memory backend accepts any namespace")

    def acquire() -> lease_mod.LeaseHandle:
        return lease_mod.acquire(
            env.home,
            "run",
            scope=env.scope,
            clock=env.clock,
            renew=False,
            recover=lambda h: txn.recover(env.home, lambda loc, op: backends.get(loc), h),
        )

    for _ in range(2):  # the lease is acquired both times
        acquire().release()
    assert env.journals() == []
    quarantined = [m.key.name for m in list_all(env.home, "journal", txn.QUARANTINE_PREFIX)]
    assert quarantined == ["quarantine/p"]
    note = json.loads(env.home.read(Key("journal", "quarantine/p")))
    assert note["reason"].startswith("cannot be applied")
