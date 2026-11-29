# SPDX-License-Identifier: Apache-2.0
"""Edge semantics of leases and transactions (athenaeum#3452)."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from athenaeum.runlock import LockHeld, RunLock
from athenaeum.storage import lease as lease_mod
from athenaeum.storage import txn
from athenaeum.storage.backend import ANY, Key, LeaseHeldError, LeaseLostError
from athenaeum.storage.backends.memory import MemoryBackend
from tests.storage.facade_support import facade
from tests.storage.txn_support import (  # noqa: F401
    HOME,
    VAULT,
    Env,
    SimulatedCrash,
    _clean_lease_table,
    assert_complete,
    crash_at,
    make_env,
    seed,
    stage,
)

PAGES_HOME = "wiki-markdown-embedded"


# -- 1. holder identity ----------------------------------------------------------------------


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _holder(pid: int, identity: str | None) -> str:
    base = f"lease:{socket.gethostname()}:{pid}:feedface"
    return base if identity is None else f"{base}@{identity}"


def test_this_host_names_an_identity_and_a_holder_carries_it() -> None:
    identity = lease_mod.local_identity()
    assert identity  # Linux boot id or macOS boot session; a CI platform has one
    assert lease_mod._holder_id("lease").endswith(f"@{identity}")
    assert lease_mod._holder_is_dead(_holder(_dead_pid(), identity))
    assert not lease_mod._holder_is_dead(_holder(os.getpid(), identity))


def test_a_dead_pid_of_a_foreign_identity_is_never_proven_gone() -> None:
    pid = _dead_pid()
    assert not lease_mod._holder_is_dead(_holder(pid, "another-boot.pid-4026531836"))
    assert not lease_mod._holder_is_dead(_holder(pid, None))  # written without an identity


def test_two_containers_sharing_a_hostname_do_not_take_each_others_live_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = MemoryBackend()
    pid = _dead_pid()  # in *this* namespace the pid is gone; in the other it is not ours to judge
    other = lease_mod.acquire(
        backend,
        "run",
        scope="container-b",
        holder=_holder(pid, "boot-1.pid-4026532001"),
        renew=False,
    )
    monkeypatch.setattr(lease_mod, "local_identity", lambda: "boot-1.pid-4026532999")
    with pytest.raises(LeaseHeldError):
        lease_mod.acquire(backend, "run", scope="container-a", renew=False)
    other.release()


def test_a_dead_holder_of_the_same_identity_is_taken_over_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = MemoryBackend()
    monkeypatch.setattr(lease_mod, "local_identity", lambda: "boot-1.pid-1")
    dead = lease_mod.acquire(
        backend, "run", scope="gone", holder=_holder(_dead_pid(), "boot-1.pid-1"), renew=False
    )
    taken = lease_mod.acquire(backend, "run", scope="successor", renew=False)
    assert taken.fence == dead.fence + 1
    taken.release()


def test_a_platform_that_cannot_name_an_identity_never_proves_a_holder_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lease_mod, "local_identity", lambda: None)
    assert "@" not in lease_mod._holder_id("lease")
    assert not lease_mod._holder_is_dead(_holder(_dead_pid(), "boot-1.pid-1"))


# -- 2. threads share a hold -----------------------------------------------------------------


def test_threads_of_one_process_share_one_hold_and_the_last_to_leave_releases_it() -> None:
    backend = MemoryBackend()
    handles: list[lease_mod.LeaseHandle] = []
    ready = threading.Barrier(2)
    leave = threading.Event()

    def worker() -> None:
        handle = lease_mod.acquire(backend, "x", scope="threads", renew=False)
        handles.append(handle)
        ready.wait(timeout=10)
        leave.wait(timeout=10)
        handle.release()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    deadline = 0
    while len(handles) < 2 and deadline < 200:
        threading.Event().wait(0.05)
        deadline += 1
    try:
        assert len(handles) == 2
        assert handles[0].holder == handles[1].holder
        assert handles[0].fence == handles[1].fence == 1  # one record, taken once
        assert handles[0]._hold is handles[1]._hold
    finally:
        leave.set()
        for t in threads:
            t.join(timeout=10)
    assert not lease_mod.peek("threads", "x")
    again = lease_mod.acquire(backend, "x", scope="threads", renew=False)
    assert again.fence == 2  # the record was released, once, by the last thread
    again.release()


def test_a_thread_joining_during_recovery_does_not_wait_but_cannot_write_until_it_ends() -> None:
    backend = MemoryBackend()
    inside = threading.Event()
    finish = threading.Event()

    def slow_recovery(handle: lease_mod.LeaseHandle) -> None:
        with txn.write_barrier():  # what txn.recover holds while it replays
            inside.set()
            finish.wait(timeout=10)

    first: list[lease_mod.LeaseHandle] = []
    t = threading.Thread(
        target=lambda: first.append(
            lease_mod.acquire(backend, "txn", scope="rec", renew=False, recover=slow_recovery)
        )
    )
    t.start()
    assert inside.wait(timeout=10)
    joined = lease_mod.acquire(backend, "txn", scope="rec", renew=False)  # no wait: it joins
    assert joined.holder
    with pytest.raises(txn.WriteBarrierTimeout):  # but a write has to wait for the replay
        with txn.write_barrier(timeout=0.1):
            pass
    finish.set()
    t.join(timeout=10)
    with txn.write_barrier(timeout=5):
        pass
    joined.release()
    first[0].release()


# -- 3. the journal delete -------------------------------------------------------------------


class _JournalDeleteFails(MemoryBackend):
    failing = True

    def delete(self, key: Key, *, expect: object = ANY) -> bool:
        if self.failing and key.namespace == "journal" and key.name.startswith(txn.JOURNAL_PREFIX):
            raise OSError(5, "journal delete failed")
        return super().delete(key, expect=expect)


def test_a_failed_journal_delete_after_a_successful_commit_does_not_raise() -> None:
    flaky = _JournalDeleteFails()
    env = Env("memory", flaky, MemoryBackend(), scope="jd")
    versions = seed(env)
    handle = env.take()
    t = env.transaction(handle)
    stage(t, versions)
    result = t.commit()  # does not raise
    assert result.skipped == 0
    assert len(env.journals()) == 1  # left for recovery
    handle.release()
    flaky.failing = False  # the backend heals
    with env.take():  # recovery sees every step already applied and drops it
        pass
    assert_complete(env)


def test_the_journal_delete_is_a_compare_and_swap_on_what_the_commit_wrote(
    tmp_path: Path,
) -> None:
    env = make_env("memory", tmp_path)
    versions = seed(env)
    rewritten = b'{"rewritten": "by an erase"}'

    def hook(label: str) -> None:
        if label == "step:4":  # every step has run; the journal is rewritten before the delete
            (key,) = [m.key for m in _journal_metas(env)]
            env.home.put(key, rewritten)

    t = env.transaction(env.take(), hook)
    stage(t, versions)
    t.commit()
    (key,) = [m.key for m in _journal_metas(env)]
    assert env.home.read(key) == rewritten  # not deleted: it is no longer the journal we wrote


def _journal_metas(env: Env):  # type: ignore[no-untyped-def]
    from athenaeum.storage.backend import list_all

    return list_all(env.home, "journal", txn.JOURNAL_PREFIX)


# -- 4. LeaseLostError mid-commit ------------------------------------------------------------


@pytest.fixture(params=("memory", "files"))
def kind_env(request: pytest.FixtureRequest, tmp_path: Path) -> Env:
    return make_env(request.param, tmp_path)


def test_a_lease_lost_mid_commit_is_unknown_not_rolled_back_and_recovery_rolls_it_forward(
    kind_env: Env,
) -> None:
    env = kind_env
    versions = seed(env)
    stale = env.take(holder="proc-A", scope="A")

    def run_out(label: str) -> None:
        if label == "step:1":
            env.clock.t += 120  # A's hold runs out with two of five steps applied

    t = env.transaction(stale, run_out)
    stage(t, versions)
    with pytest.raises(LeaseLostError):
        t.commit()
    assert len(env.journals()) == 1  # the journal stays: recovery owns the rest
    assert sorted(env.pages()) != ["a.md", "b.md"]  # partly applied, not complete, not undone
    with env.take(holder="proc-B", scope="B"):  # the next holder rolls it forward
        pass
    assert_complete(env)


def test_a_lease_lost_only_after_the_last_step_is_a_success(kind_env: Env) -> None:
    env = kind_env
    versions = seed(env)
    stale = env.take(holder="proc-A", scope="A")

    def run_out(label: str) -> None:
        if label == "step:4":
            env.clock.t += 120

    t = env.transaction(stale, run_out)
    stage(t, versions)
    result = t.commit()  # every step ran: the commit succeeded, no error
    assert result.skipped == 0
    assert len(env.journals()) == 1  # its delete was skipped
    with env.take(holder="proc-B", scope="B"):  # recovery counts every step as applied
        pass
    assert_complete(env)


# -- 5. LockHeld names the real holder -------------------------------------------------------


def test_a_waiting_runlock_names_the_plain_lease_holder_and_leaves_the_lockfile_alone(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    holder = lease_mod.acquire(
        store._journal_backend(),
        "run",
        scope="another-process",
        holder="lease:other-host:4242:feedface",
        ttl=600,
        renew=False,
    )
    ticks = [0.0]

    def monotonic() -> float:
        return ticks[0]

    def sleep(seconds: float) -> None:
        ticks[0] += seconds

    lock = RunLock(root, wait=3, sleep=sleep, monotonic=monotonic)
    with pytest.raises(LockHeld) as caught:
        lock.acquire()
    assert caught.value.holder.get("pid") == "4242"
    assert caught.value.holder.get("host") == "other-host"
    assert str(os.getpid()) not in str(caught.value)  # not the waiter itself
    lockfile = root / ".athenaeum.lock"
    assert not lockfile.exists() or lockfile.read_text() == ""  # the waiter wrote nothing
    holder.release()
    with RunLock(root):  # and a real acquisition still publishes its metadata
        assert f"pid: {os.getpid()}" in lockfile.read_text()


# -- 6. a root that gains a git repository ---------------------------------------------------


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)


def _legacy_dir(root: Path) -> Path:
    return root / ".athenaeum" / "journal"


def test_journals_and_the_fence_carry_over_when_a_root_gains_a_git_repository(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with store.lease("txn") as handle:  # a crash leaves a journal behind
        t = store.transaction(handle, on_step=crash_at("step:0"))
        t.put(PAGES_HOME, Key("pages", "a.md"), b"a", expect=None)
        t.put(PAGES_HOME, Key("pages", "b.md"), b"b", expect=None)
        with pytest.raises(SimulatedCrash):
            t.commit()
    backend = lease_mod.backend_for_root(root)
    for _ in range(3):  # a few runs have come and gone: the fence is well above 1
        lease_mod.acquire(backend, "run", scope="runs", renew=False).release()
    prior = lease_mod.acquire(backend, "run", scope="runs", renew=False)
    prior_fence = prior.fence
    prior.release()
    assert prior_fence >= 4
    assert any((_legacy_dir(root) / "txn").iterdir())

    _git_init(root)  # the transition

    again = lease_mod.acquire(lease_mod.backend_for_root(root), "run", scope="runs", renew=False)
    assert again.fence == prior_fence + 1  # the fence did not restart at 1
    again.release()
    with store.lease("txn"):  # recovery reads the carried journal
        assert sorted(x.meta.key.name for x in store.list("pages")) == ["a.md", "b.md"]
    assert not _legacy_dir(root).exists()
    assert (root / ".git" / "athenaeum" / "journal" / "lease" / "run").is_file()


def test_the_transition_refuses_with_a_message_while_a_lease_is_still_held_there(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    held = store.lease("run")
    _git_init(root)
    with pytest.raises(lease_mod.JournalTransitionRefused, match="became a git repository"):
        lease_mod.backend_for_root(root)
    assert _legacy_dir(root).exists()  # nothing moved
    fence = held.fence
    held.release()
    backend = lease_mod.backend_for_root(root)  # released: it moves now
    again = lease_mod.acquire(backend, "run", scope="after", renew=False)
    assert again.fence == fence + 1
    again.release()


def test_an_object_already_at_the_new_location_is_never_overwritten(tmp_path: Path) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    with store.lease("txn") as handle:
        t = store.transaction(handle, on_step=crash_at("step:0"))
        t.put(PAGES_HOME, Key("pages", "a.md"), b"a", expect=None)
        with pytest.raises(SimulatedCrash):
            t.commit()
    (legacy_txn,) = (_legacy_dir(root) / "txn").iterdir()
    _git_init(root)
    target = root / ".git" / "athenaeum" / "journal" / "txn"
    target.mkdir(parents=True)
    (target / legacy_txn.name).write_bytes(b"newer")
    lease_mod.backend_for_root(root)
    assert (target / legacy_txn.name).read_bytes() == b"newer"
    assert not legacy_txn.exists()
