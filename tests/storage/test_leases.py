# SPDX-License-Identifier: Apache-2.0
"""Leases: fences, re-entry through RunLock and sync_lease, the facade (athenaeum#3238).

The two-process cases are deterministic: a child takes the hold, prints a line when it
has it, and lets go when its stdin closes (or is killed); the parent waits for the line.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import backend as b
from athenaeum.storage import lease as lease_mod
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import Key, LeaseHeldError, LeaseLostError
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.facade import open_store
from athenaeum.storage.runlock import LockHeld, RunLock
from athenaeum.storage.sync_lease import (
    LEASE_HELD,
    LEASE_TAKEN,
    acquire_repo_lease,
    release_all_leases,
    release_repo_lease,
)
from tests.ledger_opens import join_lease_threads, lease_threads
from tests.storage.facade_support import (  # noqa: F401
    RecordingAuthorizer,
    _store_locations,
    facade,
)
from tests.storage.txn_support import (  # noqa: F401
    HOME,
    KINDS,
    Env,
    FakeClock,
    SimulatedCrash,
    _clean_lease_table,
    assert_complete,
    crash_at,
    make_env,
    seed,
    stage,
)


@pytest.fixture(autouse=True)
def _no_sync_leases_left() -> Iterator[None]:
    yield
    release_all_leases()


@pytest.fixture(params=KINDS)
def env(request: pytest.FixtureRequest, tmp_path: Path) -> Env:
    return make_env(request.param, tmp_path)


# -- fences ----------------------------------------------------------------------------


def test_the_memory_backend_declares_fenced_writes_and_refuses_a_stale_fence() -> None:
    backend = MemoryBackend()
    assert backend.capabilities.lease and backend.capabilities.fenced_writes
    key, target = Key("journal", "lease/run"), Key("pages", "p.md")
    old = b.acquire_lease(backend, key, "alice", 10, now=100.0)
    b.fenced_put(backend, old, target, b"alice-1", now=101.0)
    new = b.acquire_lease(backend, key, "bob", 10, now=200.0)
    assert new.fence == old.fence + 1
    with pytest.raises(LeaseLostError):
        b.fenced_put(backend, old, target, b"alice-2", now=201.0)
    assert backend.read(target) == b"alice-1"
    b.fenced_put(backend, new, target, b"bob-1", now=201.0)
    assert backend.read(target) == b"bob-1"


def test_a_handle_refuses_a_stale_fence_on_every_backend(env: Env) -> None:
    stale = env.take(holder="proc-A", scope="A")
    env.clock.t += 120
    fresh = env.take(holder="proc-B", scope="B")
    with pytest.raises(LeaseLostError):
        stale.fenced_put(env.home, Key("pages", "x.md"), b"x", expect=None)
    assert "x.md" not in env.pages()
    fresh.fenced_put(env.home, Key("pages", "x.md"), b"x", expect=None)
    assert env.pages() == {"x.md": b"x"}
    with pytest.raises(LeaseLostError):
        stale.renew()


def test_the_fence_never_goes_back_after_a_release(env: Env) -> None:
    fences = []
    for _ in range(3):
        handle = env.take()
        fences.append(handle.fence)
        handle.release()
    assert fences == sorted(set(fences)) and len(fences) == 3
    other = env.take(holder="someone-else", scope="elsewhere")
    assert other.fence > fences[-1]


def test_a_lease_is_held_until_it_runs_out_or_is_released(env: Env) -> None:
    env.take(holder="proc-A", scope="A", ttl=60)
    with pytest.raises(LeaseHeldError):
        env.take(holder="proc-B", scope="B")
    env.clock.t += 61
    assert env.take(holder="proc-B", scope="B").holder == "proc-B"


def test_a_lease_asked_twice_in_one_process_is_one_hold(env: Env) -> None:
    outer = env.take()
    inner = env.take()
    assert inner.fence == outer.fence
    inner.release()
    assert lease_mod.peek(env.scope, "txn") == "lease"  # still held by the outer one
    outer.release()
    assert lease_mod.peek(env.scope, "txn") is None


# -- the facade -------------------------------------------------------------------------


def test_the_facade_lease_and_the_authorizer(tmp_path: Path) -> None:
    store = facade(tmp_path)
    with store.lease("run") as handle:
        assert handle.fence == 1
        record = tmp_path / "knowledge" / ".athenaeum" / "journal" / "lease" / "run"
        assert record.is_file()
        with store.lease("run") as again:
            assert again.fence == 1
    denied = facade(tmp_path / "denied", authorizer=RecordingAuthorizer(deny_all=True))
    with pytest.raises(AccessDenied):
        denied.lease("run")
    assert not (tmp_path / "denied" / "knowledge" / ".athenaeum").exists()


def test_a_git_location_keeps_its_lease_inside_the_git_directory(tmp_path: Path) -> None:
    repo = tmp_path / "knowledge"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    store = open_store({"storage": {"history": "git"}}, repo, cache_dir=tmp_path / "cache")
    with store.lease("run"):
        assert (repo / ".git" / "athenaeum" / "journal" / "lease" / "run").is_file()
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    )
    # Only the store's marker, which opening wrote (athenaeum#3646); no lease file.
    assert status.stdout == "?? athenaeum.yaml\n"


def test_the_facade_and_a_runlock_share_one_record_whatever_the_history_setting(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "knowledge"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    store = open_store({"storage": {"history": "none"}}, repo, cache_dir=tmp_path / "cache")
    with store.lease("run") as handle:
        record = repo / ".git" / "athenaeum" / "journal" / "lease" / "run"
        assert record.is_file()  # not a second record under .athenaeum
        assert not (repo / ".athenaeum").exists()
        backend = lease_mod.backend_for_root(repo)  # what a RunLock on this root uses
        assert handle.holder.encode() in backend.read(lease_mod.lease_key("run"))


def test_a_facade_lease_acquisition_recovers_a_crashed_transaction(tmp_path: Path) -> None:
    store = facade(tmp_path)
    home = "wiki-markdown-embedded"
    with store.lease("txn") as handle:
        t = store.transaction(handle, on_step=crash_at("step:0"))
        t.put(home, Key("pages", "a.md"), b"a", expect=None)
        t.put(home, Key("pages", "b.md"), b"b", expect=None)
        with pytest.raises(SimulatedCrash):
            t.commit()
        assert [x.meta.key.name for x in store.list("pages")] == ["a.md"]
    with store.lease("txn"):
        assert sorted(x.meta.key.name for x in store.list("pages")) == ["a.md", "b.md"]


def test_a_transaction_asks_the_authorizer_before_any_backend(tmp_path: Path) -> None:
    authz = RecordingAuthorizer(deny={("put", "wiki-markdown-embedded")})
    store = facade(tmp_path, authorizer=authz)
    t = store.transaction(None)
    t.put("wiki-markdown-embedded", Key("pages", "a.md"), b"a", expect=None)
    with pytest.raises(AccessDenied):
        t.commit()
    assert ("put", "wiki-markdown-embedded") in [(op, loc) for _, op, loc in authz.asked]
    assert not (tmp_path / "knowledge" / "wiki" / "a.md").exists()
    assert not (tmp_path / "knowledge" / ".athenaeum").exists()


# -- RunLock and the run lease ------------------------------------------------------------


def test_a_runlock_inside_a_run_lease_is_re_entrant(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with store.lease("run"):
        lock = RunLock(root)
        lock.acquire()  # no LockHeld: the same process already holds the run lease
        assert lock.acquired
        lock.release()
        assert lease_mod.peek(lease_mod.scope_for_root(root), "run") == "lease"
    assert lease_mod.peek(lease_mod.scope_for_root(root), "run") is None
    with RunLock(root):  # and nothing is left held
        pass


def test_a_run_lease_inside_a_runlock_is_re_entrant(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with RunLock(root):
        with store.lease("run") as handle:
            assert handle.fence >= 1
            with pytest.raises(LockHeld):
                RunLock(root).acquire()  # still excludes another RunLock
        with pytest.raises(LockHeld):
            RunLock(root).acquire()
    with RunLock(root):
        pass


def test_the_runlock_shares_the_fence_with_the_run_lease(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with RunLock(root):
        with store.lease("run") as inside:
            first = inside.fence
    with store.lease("run") as plain:
        assert plain.fence == first + 1
    with RunLock(root):
        with store.lease("run") as inside:
            assert inside.fence == first + 2


def test_a_runlock_keeps_the_shared_record_when_a_transaction_journal_is_orphaned(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    home = "wiki-markdown-embedded"
    with store.lease("txn") as handle:
        t = store.transaction(handle, on_step=crash_at("step:0"))
        t.put(home, Key("pages", "a.md"), b"a", expect=None)
        t.put(home, Key("pages", "b.md"), b"b", expect=None)
        with pytest.raises(SimulatedCrash):
            t.commit()
    lock = RunLock(root)
    lock.acquire()
    scope = lease_mod.scope_for_root(root)
    assert lease_mod.peek(scope, "run") == "runlock"  # the record is held, not dropped
    journals = list((root / ".athenaeum" / "journal" / "txn").iterdir())
    assert len(journals) == 1  # RunLock leaves the replay to the facade
    with pytest.raises(LeaseHeldError):
        _plain_lease_elsewhere(store)
    lock.release()
    with store.lease("txn"):  # completes the orphaned transaction
        assert sorted(x.meta.key.name for x in store.list("pages")) == ["a.md", "b.md"]


def _plain_lease_elsewhere(store: Any) -> None:
    """A plain lease asked as another process would: not joined, so it meets the record."""
    lease_mod.acquire(
        store._journal_backend(),
        "run",
        scope="another-process",
        holder="lease:other-host:1:feedface",
    )


_RUNLOCK_CHILD = textwrap.dedent(
    """
    import sys
    from athenaeum.storage.runlock import RunLock
    RunLock(sys.argv[1]).acquire()
    print("held", flush=True)
    sys.stdin.read()
    """
)
_LEASE_CHILD = textwrap.dedent(
    """
    import sys
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage.facade import open_store
    store = open_store({"storage": {"history": "none"}}, sys.argv[1], cache_dir=sys.argv[2])
    with acting_as(Caller.system("cli")):
        store.lease("run")
        print("held", flush=True)
        sys.stdin.read()
    """
)


@contextmanager
def child_holding(script: str, *args: str) -> Iterator[subprocess.Popen[str]]:
    child = subprocess.Popen(
        [sys.executable, "-c", script, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "held"
        yield child
    finally:
        if child.poll() is None:
            assert child.stdin is not None
            child.stdin.close()
            child.wait(timeout=30)


def test_a_run_lease_is_refused_while_another_process_holds_the_runlock(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_RUNLOCK_CHILD, str(root)):
        with pytest.raises(LeaseHeldError):
            store.lease("run")
    with store.lease("run"):  # the child let go
        pass


def test_a_runlock_is_refused_while_another_process_holds_a_run_lease(tmp_path: Path) -> None:
    facade(tmp_path)  # creates the root
    root = tmp_path / "knowledge"
    with child_holding(_LEASE_CHILD, str(root), str(tmp_path / "cache")):
        with pytest.raises(LockHeld):
            RunLock(root).acquire()
    with RunLock(root):
        pass


def test_a_killed_runlock_holder_never_blocks_its_successor(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_RUNLOCK_CHILD, str(root)) as child:
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=30)
    # The kernel dropped the flock; the record is still unexpired and guarded.
    lock = RunLock(root)
    lock.acquire()  # takes the record over: no wait for the TTL
    lock.release()
    with store.lease("run") as handle:
        assert handle.fence >= 3


# -- sync_lease ----------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    return path


def _git_store(repo: Path, tmp_path: Path):  # type: ignore[no-untyped-def]
    return open_store({"storage": {"history": "git"}}, repo, cache_dir=tmp_path / "cache")


def test_a_sync_lease_and_the_facade_sync_lease_are_one_hold(repo: Path, tmp_path: Path) -> None:
    store = _git_store(repo, tmp_path)
    assert acquire_repo_lease(repo)[0] == LEASE_TAKEN
    with store.lease("sync"):  # joins the hold this process already has
        pass
    assert lease_mod.peek(lease_mod.scope_for_root(repo), "sync") == "sync"
    release_repo_lease(repo)
    assert lease_mod.peek(lease_mod.scope_for_root(repo), "sync") is None
    with store.lease("sync"):
        assert acquire_repo_lease(repo)[0] == LEASE_TAKEN  # joined, no second kernel lock
    release_repo_lease(repo)
    assert lease_mod.peek(lease_mod.scope_for_root(repo), "sync") is None
    assert acquire_repo_lease(repo)[0] == LEASE_TAKEN  # free again
    release_repo_lease(repo)


_SYNC_CHILD = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from athenaeum.storage.sync_lease import acquire_repo_lease
    acquire_repo_lease(Path(sys.argv[1]))
    print("held", flush=True)
    sys.stdin.read()
    """
)


def test_a_facade_sync_lease_is_refused_while_another_process_holds_the_repo_lease(
    repo: Path, tmp_path: Path
) -> None:
    store = _git_store(repo, tmp_path)
    with child_holding(_SYNC_CHILD, str(repo)):
        with pytest.raises(LeaseHeldError):
            store.lease("sync")
        assert acquire_repo_lease(repo)[0] == LEASE_HELD
    with store.lease("sync"):
        pass


# -- renewal: the lease is held for as long as its holder lives ---------------------------------


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    """Wait for *condition*; the bound only ends a hang, no assertion depends on it."""
    deadline = time.monotonic() + 60
    while not condition():
        assert time.monotonic() < deadline, f"never happened: {what}"
        time.sleep(0.02)


def _record(root: Path) -> dict[str, Any]:
    raw = lease_mod.backend_for_root(root).read(lease_mod.lease_key("run"))
    record: dict[str, Any] = json.loads(raw)
    return record


def _run_out(root: Path) -> None:
    """Move the record's expiry into the past: what a pause longer than the TTL leaves."""
    backend = lease_mod.backend_for_root(root)
    key = lease_mod.lease_key("run")
    with lease_mod._TABLE_LOCK:  # no renewal of this process in between
        meta, record = backend.stat(key), _record(root)
        assert meta is not None and record["expires"] > 0
        body = b._lease_body(record["holder"], record["fence"], time.time() - 1)
        backend.put(key, body, expect=meta.version)


def test_a_held_lease_is_renewed_and_a_live_holder_keeps_it_when_renewals_stop(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    handle = store.lease("run", ttl=0.6)
    first = _record(root)["expires"]
    _wait_for(lambda: _record(root)["expires"] > first + 0.6, "a renewal past the first TTL")
    with pytest.raises(LeaseHeldError):
        _plain_lease_elsewhere(store)
    handle._hold.stop.set()  # renewals stop, the process (this one) lives on
    _wait_for(lambda: _record(root)["expires"] <= time.time(), "the record running out")
    with pytest.raises(LeaseHeldError):
        _plain_lease_elsewhere(store)
    handle.release()
    lease_mod.acquire(  # released: free at once, though the process still lives
        store._journal_backend(), "run", scope="another-process", holder="other", renew=False
    ).release()


_JOIN_PROBE = textwrap.dedent(
    """
    import sys
    from athenaeum.storage.runlock import LockHeld, RunLock
    try:
        RunLock(sys.argv[1]).acquire()
        print("ACQUIRED")
    except LockHeld:
        print("LOCKHELD")
    """
)


def _other_process_runlock(root: Path) -> str:
    done = subprocess.run(
        [sys.executable, "-c", _JOIN_PROBE, str(root)], capture_output=True, text=True, timeout=60
    )
    return done.stdout.strip() or done.stderr[-200:]


def test_a_runlock_joined_inside_a_lease_keeps_excluding_other_processes_past_the_ttl(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    handle = store.lease("run")
    lock = RunLock(root)
    lock.acquire()  # joins the lease: it takes no kernel lock of its own
    try:
        assert _other_process_runlock(root) == "LOCKHELD"
        _run_out(root)
        assert _other_process_runlock(root) == "LOCKHELD"
        handle.renew()  # late, and nobody took it: the same hold goes on
        assert lock.acquired and not lock.lost
    finally:
        lock.release()
        handle.release()
    assert _other_process_runlock(root) == "ACQUIRED"


_NESTED_CHILD = textwrap.dedent(
    """
    import sys
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage.facade import open_store
    from athenaeum.storage.runlock import RunLock
    order, root, cache = sys.argv[1:4]
    store = open_store({"storage": {"history": "none"}}, root, cache_dir=cache)
    held = []
    with acting_as(Caller.system("cli")):
        for kind in order.split("+"):
            held.append(store.lease("run") if kind == "lease" else RunLock(root).acquire())
        print("held", flush=True)
        for _ in sys.stdin:
            for hold in held:
                hold.renew() if hasattr(hold, "renew") else hold.heartbeat()
            print("lost" if any(hold.lost for hold in held) else "kept", flush=True)
    """
)


@pytest.mark.parametrize("order", ["runlock", "lease", "lease+runlock", "runlock+lease"])
def test_a_holder_paused_past_its_ttl_keeps_its_hold_and_goes_on_when_it_resumes(
    tmp_path: Path, order: str
) -> None:
    """A laptop asleep, or a starved process: stopped for real, with its record run out."""
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_NESTED_CHILD, order, str(root), str(tmp_path / "cache")) as child:
        child.send_signal(signal.SIGSTOP)
        try:
            os.waitpid(child.pid, os.WUNTRACED)  # returns once it has really stopped
            _run_out(root)
            fence = _record(root)["fence"]
            assert _other_process_runlock(root) == "LOCKHELD"
            with pytest.raises(LeaseHeldError):
                store.lease("run")
        finally:
            child.send_signal(signal.SIGCONT)
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write("renew\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "kept"
        assert _record(root)["fence"] == fence
        assert _record(root)["expires"] > time.time()


@pytest.mark.parametrize("ran_out", [False, True])
def test_a_killed_plain_lease_holder_is_taken_over_at_once(tmp_path: Path, ran_out: bool) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_LEASE_CHILD, str(root), str(tmp_path / "cache")) as child:
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=30)
    if ran_out:
        _run_out(root)
    with store.lease("run") as handle:
        assert handle.fence == 2


def _started_elsewhen(holder: str) -> str:
    base, _, identity = holder.rpartition("@")
    return f"{base.partition(lease_mod._START_MARK)[0]}{lease_mod._START_MARK}0@{identity}"


@pytest.mark.parametrize("unproven", ["recycled-pid", "no-start-time"])
def test_a_running_pid_that_is_not_proven_to_be_the_holder_keeps_only_its_ttl(
    env: Env, unproven: str
) -> None:
    mine = lease_mod._holder_id("lease")
    assert lease_mod._holder_is_alive(mine)
    holder = _started_elsewhen(mine)
    if unproven == "no-start-time":
        holder = holder.replace(f"{lease_mod._START_MARK}0@", "@")
    env.take(holder=holder, scope="A", ttl=60)
    with pytest.raises(LeaseHeldError):
        env.take(holder="proc-B", scope="B")
    env.clock.t += 61
    assert env.take(holder="proc-B", scope="B").holder == "proc-B"


def test_a_live_holder_keeps_its_lease_when_the_hostname_changes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A laptop that wakes on another network can have another hostname."""
    env.take(scope="A", ttl=60)
    monkeypatch.setattr(lease_mod.socket, "gethostname", lambda: "renamed-host")
    env.clock.t += 120
    with pytest.raises(LeaseHeldError):
        env.take(holder="proc-B", scope="B")


def test_a_late_renewal_revives_a_record_nobody_took_and_never_a_released_one(env: Env) -> None:
    handle = env.take(ttl=60)
    env.clock.t += 120
    handle.renew()
    handle.verify()
    assert not handle.lost and handle.fence == 1
    b.release_lease(env.home, handle.lease)
    with pytest.raises(LeaseLostError):
        handle.renew()


def test_one_failed_renewal_long_after_the_start_does_not_lose_the_hold(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = env.take(ttl=60)._hold
    hold.last_renewed -= 3600  # taken an hour ago
    outcomes = iter([None, OSError(5, "EIO"), None])
    real = b.renew_lease

    def renew(*args: Any, **kwargs: Any) -> Any:
        failure = next(outcomes)
        if failure is not None:
            raise failure
        return real(*args, **kwargs)

    class Ticks:
        left = 3

        def wait(self, _seconds: float) -> bool:
            self.left -= 1
            return self.left < 0

        def is_set(self) -> bool:
            return False

        def set(self) -> None: ...

    monkeypatch.setattr(b, "renew_lease", renew)
    hold.stop = Ticks()  # type: ignore[assignment]
    lease_mod._renew_loop(hold)
    assert not hold.lost
    assert next(outcomes, "all three ran") == "all three ran"


def test_the_outer_runlock_released_first_leaves_the_inner_lease_holding_everything(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    outer = RunLock(root)
    outer.acquire()
    inner = store.lease("run")
    outer.release()  # out of order: the inner lease still holds
    with pytest.raises(LockHeld):
        RunLock(root).acquire()
    assert _other_process_runlock(root) == "LOCKHELD"
    inner.release()
    with RunLock(root):
        pass


# -- two distinct RunLocks exclude each other, in every nesting ----------------------------------


def test_two_runlocks_inside_a_run_lease_exclude_each_other(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with store.lease("run"):
        first = RunLock(root)
        first.acquire()
        with pytest.raises(LockHeld):
            RunLock(root).acquire()
        first.release()
        with RunLock(root):  # the join slot is free again
            pass


def test_two_runlocks_with_a_lease_nested_in_the_first_exclude_each_other(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with RunLock(root):
        with store.lease("run"):
            with pytest.raises(LockHeld):
                RunLock(root).acquire()


def test_a_second_runlock_is_refused_after_the_outer_lease_is_released_first(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    outer = store.lease("run")
    first = RunLock(root)
    first.acquire()
    outer.release()
    with pytest.raises(LockHeld):
        RunLock(root).acquire()
    first.release()


# -- recovery permission follows the replayed operation ---------------------------------------


def test_recovery_asks_the_authorizer_about_the_operation_it_replays(tmp_path: Path) -> None:
    from tests.storage.facade_support import VAULT_CONFIG

    authz = RecordingAuthorizer(deny={("put", "vault")})
    store = facade(tmp_path, VAULT_CONFIG, authorizer=authz)
    caller = store._caller()
    assert store._reachable(caller, "vault", "put") is None
    assert store._reachable(caller, "vault", "delete") is not None
    assert ("delete", "vault") in [(op, loc) for _, op, loc in authz.asked]


# -- commits never depend on the run lease; the txn lease is short and waits ---------------------

_TXN_CHILD = textwrap.dedent(
    """
    import sys, time
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage.facade import open_store
    store = open_store({"storage": {"history": "none"}}, sys.argv[1], cache_dir=sys.argv[2])
    with acting_as(Caller.system("cli")):
        with store.lease("txn"):
            print("held", flush=True)
            time.sleep(float(sys.argv[3]))
    """
)


def _commit(store: Any, name: str) -> None:
    t = store.transaction()
    t.put("wiki-markdown-embedded", Key("pages", name), b"x", expect=None)
    t.commit()


def test_a_commit_succeeds_while_another_process_holds_the_runlock(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_RUNLOCK_CHILD, str(root)):
        _commit(store, "during-run.md")
    assert [x.meta.key.name for x in store.list("pages")] == ["during-run.md"]


def test_a_commit_waits_for_another_process_mid_commit_holding_txn_and_then_succeeds(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with child_holding(_TXN_CHILD, str(root), str(tmp_path / "cache"), "1.5"):
        started = time.monotonic()
        _commit(store, "after-wait.md")
        assert time.monotonic() - started >= 1.0  # it waited for the other holder
    assert [x.meta.key.name for x in store.list("pages")] == ["after-wait.md"]


def test_the_txn_lease_wait_is_bounded(tmp_path: Path) -> None:
    store = facade(tmp_path)
    holder = lease_mod.acquire(
        store._journal_backend(),
        "txn",
        scope="another-process",
        holder="lease:other-host:1:feedface",
        ttl=600,
    )
    with pytest.raises(LeaseHeldError):
        store.lease("txn", wait=0.3)
    with pytest.raises(LeaseHeldError):
        store.lease("run").release() or store.lease("txn", wait=0)  # no wait by default
    holder.release()


def test_a_rapid_sequence_of_commits_does_not_leave_renewal_threads_behind(
    tmp_path: Path,
) -> None:
    before = lease_threads()  # one an earlier test left behind is not this test's
    store = facade(tmp_path)
    for i in range(40):
        _commit(store, f"p{i}.md")
    assert join_lease_threads(3.0, before=before) == []
    assert len(store.list("pages")) == 40


def test_a_hold_whose_record_was_taken_over_reports_lost(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    handle = store.lease("run", ttl=0.3)
    lock = RunLock(root)
    lock.acquire()  # joins the lease
    backend = store._journal_backend()
    with lease_mod._TABLE_LOCK:  # the renewal thread cannot write between stat and put
        meta = backend.stat(lease_mod.lease_key("run"))
        assert meta is not None
        backend.put(
            lease_mod.lease_key("run"),
            b._lease_body("lease:other-host:1:feedface", handle.fence + 1, time.time() + 600),
            expect=meta.version,
        )
    _wait_for(lambda: handle.lost, "the renewal noticing the takeover")
    assert lock.lost  # the joined RunLock surfaces it
    lock.release()
    handle.release()


def test_a_forked_child_inherits_no_holds(tmp_path: Path) -> None:
    store = facade(tmp_path)
    handle = store.lease("run")
    pid = os.fork()
    if pid == 0:  # pragma: no cover - the child
        code = 0 if not lease_mod._TABLE else 1
        os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WEXITSTATUS(status) == 0
    assert handle.held and lease_mod._TABLE  # the parent still holds
    handle.release()


def test_the_facade_refuses_a_transaction_under_any_lease_but_txn(tmp_path: Path) -> None:
    store = facade(tmp_path)
    with store.lease("run") as running:
        with pytest.raises(ValueError, match="txn"):
            store.transaction(running)


def test_acquiring_another_lease_recovers_orphaned_journals_under_txn(tmp_path: Path) -> None:
    store = facade(tmp_path)
    home = "wiki-markdown-embedded"
    with store.lease("txn") as handle:
        t = store.transaction(handle, on_step=crash_at("step:0"))
        t.put(home, Key("pages", "a.md"), b"a", expect=None)
        t.put(home, Key("pages", "b.md"), b"b", expect=None)
        with pytest.raises(SimulatedCrash):
            t.commit()
    with store.lease("run"):  # not txn: the hook takes txn itself, which replays the journal
        assert sorted(x.meta.key.name for x in store.list("pages")) == ["a.md", "b.md"]


def test_release_all_leases_from_storage(repo: Path, tmp_path: Path) -> None:
    from athenaeum import storage

    assert storage.release_all_leases is release_all_leases
    store = _git_store(repo, tmp_path)
    for release in (storage.release_all_leases, store.release_all_leases):
        assert acquire_repo_lease(repo)[0] == LEASE_TAKEN
        assert lease_mod.peek(lease_mod.scope_for_root(repo), "sync") == "sync"
        release()
        assert lease_mod.peek(lease_mod.scope_for_root(repo), "sync") is None


# -- one record per file under two spellings (athenaeum#3513) ---------------------------


class _FoldingMemory(MemoryBackend):
    """A memory backend that behaves like a case-folding volume.

    Every spelling of a name reaches the one stored object, and ``stat`` reports the
    spelling first stored, as the files backend does on such a volume.
    """

    def __init__(self) -> None:
        super().__init__()
        self._spelled: dict[tuple[str, str], str] = {}

    def _canon(self, key: Key) -> Key:
        stored = self._spelled.setdefault((key.namespace, key.name.casefold()), key.name)
        return Key(key.namespace, stored)

    def read(self, key: Key) -> bytes:
        return super().read(self._canon(key))

    def stat(self, key: Key) -> Any:
        return super().stat(self._canon(key))

    def put(self, key: Key, data: bytes, **kw: Any) -> str:
        return super().put(self._canon(key), data, **kw)

    def delete(self, key: Key, **kw: Any) -> bool:
        return super().delete(self._canon(key), **kw)


def test_two_spellings_of_one_lease_file_are_one_hold_and_one_record() -> None:
    """Kills the mutant that keys the hold table by the caller's spelling: ``run`` then
    ``Run`` was two holds over one file (the second raised or fenced the first away)."""
    backend = _FoldingMemory()
    scope = f"folding:{id(backend)}"
    first = lease_mod.acquire(backend, "Run", scope=scope, renew=False)
    try:
        second = lease_mod.acquire(backend, "run", scope=scope, renew=False)
        assert second.fence == first.fence
        assert second.name == first.name == "Run"
        second.release()
        assert lease_mod.peek(scope, "Run") == "lease"  # still the outer hold
    finally:
        first.release()
    assert lease_mod.peek(scope, "Run") is None
    assert [m.key.name for m in backend.list("journal").items] == ["lease/Run"]


def test_the_files_backend_reports_the_spelling_it_stores(tmp_path: Path) -> None:
    """On a folding volume ``stat`` through another spelling names the stored one."""
    from tests.env_contract import require

    require("case_folding_volume")
    from athenaeum.storage.backends.files import KNOWLEDGE_ROOT_LAYOUT, FilesBackend

    backend = FilesBackend(tmp_path / "kb", KNOWLEDGE_ROOT_LAYOUT)
    backend.put(Key("pages", "people/Ada.md"), b"x", expect=None)
    meta = backend.stat(Key("pages", "people/ada.md"))
    assert meta is not None and meta.key == Key("pages", "people/Ada.md")
