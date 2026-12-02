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

from athenaeum.storage import lease as lease_mod
from athenaeum.storage import txn
from athenaeum.storage.backend import ANY, Key, LeaseHeldError, LeaseLostError
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.runlock import LockHeld, RunLock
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
    assert "pid:" not in lockfile.read_text()  # the waiter's own metadata was put back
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


# -- review follow-ups: fail-closed migration, erase, fence, run lock ----------------------


def _journal_names(directory: Path) -> set[str]:
    return (
        {p.name for p in (directory / "txn").iterdir()} if (directory / "txn").is_dir() else set()
    )


def _orphan_two_journals(root: Path, secret: bytes) -> object:
    """Two orphaned journals under the pre-git location; one writes *secret*. Returns the
    pages backend the steps target."""
    backend = lease_mod.backend_for_root(root)
    handle = lease_mod.acquire(backend, "txn", scope=f"pre-{root}", renew=False)
    for name, data in (("a-ok", b"harmless"), ("b-secret", secret)):
        step = txn.Step(
            kind="put", location="pages", key=Key("wiki", f"{name}.md"), expect=None, data=data
        )
        handle.fenced_put(
            backend,
            Key(lease_mod.JOURNAL, f"{txn.JOURNAL_PREFIX}{name}"),
            txn._encode(name, handle, [step]),
            expect=None,
        )
    handle.release()
    return MemoryBackend()


def test_a_partial_move_fails_closed_and_an_erase_cannot_be_undone_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    pages = _orphan_two_journals(root, b"SECRET-PII")
    resolver = lambda location, op="put": pages  # noqa: E731
    _git_init(root)
    real = lease_mod.shutil.copy2

    def flaky(src, dst, *a, **k):  # type: ignore[no-untyped-def]
        if "b-secret" in str(src):
            raise FileNotFoundError(src)  # what a racing process used to see
        return real(src, dst, *a, **k)

    monkeypatch.setattr(lease_mod.shutil, "copy2", flaky)
    with pytest.raises(lease_mod.JournalTransitionRefused):  # no half-moved backend is returned
        lease_mod.backend_for_root(root)
    monkeypatch.setattr(lease_mod.shutil, "copy2", real)
    # Belt and braces: an erase that can only see the git directory still scrubs what is left.
    git_view = lease_mod.backend_for_git_dir(root / ".git")
    handle = lease_mod.acquire(git_view, "txn", scope="erase", renew=False)
    with txn.write_barrier():
        scrubbed = txn.scrub_journals(
            git_view,
            handle,
            match=lambda step: step.key.name == "b-secret.md",
            markers=[b"SECRET"],
        )
    handle.release()
    assert scrubbed == ("b-secret",)
    backend = lease_mod.backend_for_root(root)  # the move completes
    after = lease_mod.acquire(backend, "txn", scope="after", renew=False)
    txn.recover(backend, resolver, after)
    after.release()
    with pytest.raises(Exception):  # NotFoundError: the erased page never came back
        pages.read(Key("wiki", "b-secret.md"))
    assert pages.read(Key("wiki", "a-ok.md")) == b"harmless"


def test_a_scrub_also_deletes_migration_staging_copies(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    _git_init(root)
    staging = root / ".git" / "athenaeum" / "migrating"
    staging.mkdir(parents=True)
    (staging / "123-abc").write_bytes(b"SECRET copy of a journal")
    backend = lease_mod.backend_for_root(root)
    handle = lease_mod.acquire(backend, "txn", scope="erase", renew=False)
    with txn.write_barrier():
        txn.scrub_journals(backend, handle, match=lambda step: False, markers=[b"SECRET"])
    handle.release()
    assert list(staging.iterdir()) == []


def test_the_next_move_clears_staging_leftovers(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    _orphan_two_journals(root, b"x")
    _git_init(root)
    staging = root / ".git" / "athenaeum" / "migrating"
    staging.mkdir(parents=True)
    (staging / "999-dead").write_bytes(b"left by a killed mover")
    lease_mod.backend_for_root(root)
    assert list(staging.iterdir()) == []
    assert _journal_names(root / ".git" / "athenaeum" / "journal") == {"a-ok", "b-secret"}


def test_the_move_fsyncs_the_copy_and_the_directory_before_the_source_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    _orphan_two_journals(root, b"x")
    _git_init(root)
    synced: list[Path] = []
    real = lease_mod._fsync_path
    monkeypatch.setattr(lease_mod, "_fsync_path", lambda p: (synced.append(Path(p)), real(p))[1])
    lease_mod.backend_for_root(root)
    kinds = {p.is_dir() for p in synced}
    assert kinds == {True, False}  # a file (the staged copy) and a directory


_MIGRATE_CHILD = """
import sys
from athenaeum.storage import lease
try:
    lease.backend_for_root(sys.argv[1])
except Exception as exc:
    print("error", type(exc).__name__, exc)
    sys.exit(1)
"""


def test_concurrent_processes_move_the_journal_once_and_lose_nothing(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    backend = lease_mod.backend_for_root(root)
    handle = lease_mod.acquire(backend, "txn", scope="pre", renew=False)
    for i in range(40):
        handle.fenced_put(
            backend,
            Key(lease_mod.JOURNAL, f"{txn.JOURNAL_PREFIX}t{i:03d}"),
            os.urandom(2000),
            expect=None,
        )
    handle.release()
    before = {p.name: p.read_bytes() for p in (_legacy_dir(root) / "txn").iterdir()}
    _git_init(root)
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _MIGRATE_CHILD, str(root)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(6)
    ]
    outputs = [(c.communicate(timeout=120)[0], c.returncode) for c in children]
    assert all(code == 0 for _, code in outputs), outputs
    target = root / ".git" / "athenaeum" / "journal" / "txn"
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before
    assert not _legacy_dir(root).exists()


def test_the_fence_never_decreases_across_the_move(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    backend = lease_mod.backend_for_root(root)
    for _ in range(5):
        lease_mod.acquire(backend, "run", scope="runs", renew=False).release()
    legacy_fence = lease_mod.acquire(backend, "run", scope="runs", renew=False)
    fence = legacy_fence.fence
    legacy_fence.release()
    _git_init(root)
    # A lower fence already at the new location that is still held blocks the move.
    git_side = lease_mod.backend_for_git_dir(root / ".git")
    live = lease_mod.acquire(git_side, "run", scope="other", renew=False)
    assert live.fence < fence
    with pytest.raises(lease_mod.JournalTransitionRefused):
        lease_mod.backend_for_root(root)
    live.release()  # now it is expired, and the higher legacy fence replaces it
    moved = lease_mod.backend_for_root(root)
    after = lease_mod.acquire(moved, "run", scope="after", renew=False)
    assert after.fence > fence
    after.release()


def test_a_run_lock_refused_by_an_unfinished_move_says_so_instead_of_a_traceback(
    tmp_path: Path,
) -> None:
    store = facade(tmp_path)
    root = tmp_path / "knowledge"
    held = store.lease("run")  # still held under the old location
    _git_init(root)
    with pytest.raises(LockHeld, match="became a git repository"):
        RunLock(root).acquire()
    held.release()


class _JournalAlreadyGone(MemoryBackend):
    def delete(self, key: Key, *, expect: object = ANY) -> bool:
        if key.namespace == "journal" and key.name.startswith(txn.JOURNAL_PREFIX):
            from athenaeum.storage.backend import NotFoundError

            raise NotFoundError(str(key))
        return super().delete(key, expect=expect)


def test_a_journal_already_gone_when_the_commit_drops_it_is_a_success() -> None:
    env = Env("memory", _JournalAlreadyGone(), MemoryBackend(), scope="gone")
    versions = seed(env)
    t = env.transaction(env.take())
    stage(t, versions)
    assert t.commit().skipped == 0


_STALE_HOLDER_CHILD = """
import sys, time
from pathlib import Path
from athenaeum.storage import lease as L
original = L.backend_for_root
def slow(root):
    Path(sys.argv[2]).write_text("in the slow part")
    time.sleep(2.5)
    return original(root)
L.backend_for_root = slow
from athenaeum.storage.runlock import RunLock
lock = RunLock(Path(sys.argv[1]))
lock.acquire()
print("held", flush=True)
sys.stdin.read()
lock.release()
"""


def test_a_claim_in_progress_is_never_broken_on_the_previous_holders_stale_heartbeat(
    tmp_path: Path,
) -> None:
    import time

    root = tmp_path / "knowledge"
    root.mkdir()
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    old = "2026-01-01T00:00:00+00:00"
    (root / ".athenaeum.lock").write_text(
        f"pid: {sleeper.pid}\ntimestamp: {old}\nhost: {socket.gethostname()}\nheartbeat: {old}\n"
    )
    marker = tmp_path / "marker"
    child = subprocess.Popen(
        [sys.executable, "-c", _STALE_HOLDER_CHILD, str(root), str(marker)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists()  # the child holds the kernel lock and is taking the record
        contender = RunLock(root, break_stale_after=21600)
        with pytest.raises(LockHeld):  # no auto-break on the stale metadata of the last run
            contender.acquire()
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=30)
        sleeper.kill()
