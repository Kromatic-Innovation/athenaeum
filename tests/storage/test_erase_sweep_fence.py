# SPDX-License-Identifier: Apache-2.0
"""Erase reaches vault versions and journals; the sweep does not starve writers; every
transaction step is fenced (athenaeum#3453)."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import backend as b
from athenaeum.storage import lease as lease_mod
from athenaeum.storage import local, txn
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.backend import Key, LeaseHeldError, LeaseLostError, list_all
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.routing import Ref
from tests.storage.facade_support import (  # noqa: F401
    VAULT_CONFIG,
    RecordingAuthorizer,
    _store_locations,
    facade,
)
from tests.storage.txn_support import (  # noqa: F401
    HOME,
    VAULT,
    Env,
    SimulatedCrash,
    _clean_lease_table,
    crash_at,
    extract_hash,
    make_env,
    ref_body,
    vault_key,
)


@pytest.fixture
def as_owner() -> Any:
    """Run the test as the install's owner (``system:cli``)."""
    with acting_as(Caller.system("cli")):
        yield


SECRET = b"s3cr3t-sensitive-value-0042"
SECRET_2 = b"another-sensitive-value-0043"
HOME_LOC = "wiki-markdown-embedded"


# -- erase --------------------------------------------------------------------------------


def _needles(value: bytes) -> list[bytes]:
    """*value* raw and as it appears inside base64 at each of the three byte alignments."""
    found = [value]
    for lead in range(3):
        encoded = base64.b64encode(b"A" * lead + value)
        found.append(encoded[(lead * 8) // 6 + 2 : -4])
    return found


def _traces(store: Any, root: Path, value: bytes) -> list[str]:
    """Where *value* (raw, base64, or inside a decoded journal) still is: files on disk
    (the journal namespace included) and every backend."""
    needles = _needles(value)
    where: list[str] = []
    for path in root.rglob("*"):
        if path.is_file():
            blob = path.read_bytes()
            if any(n in blob for n in needles):
                where.append(f"file:{path.relative_to(root)}")
            for found in _embedded_journals(blob):
                if value in found:
                    where.append(f"decoded:{path.relative_to(root)}")
    for name, loc in store._locations.items():
        for ns in ("pages",):
            for meta in list_all(loc.backend, ns, ""):
                if value in loc.backend.read(meta.key):
                    where.append(f"backend:{name}:{meta.key.name}")
    return where


def _embedded_journals(blob: bytes) -> list[bytes]:
    """Every base64 payload of a journal or quarantine note, decoded (nested one level)."""
    out: list[bytes] = []
    try:
        doc = json.loads(blob)
    except ValueError:
        return out
    if isinstance(doc, dict) and "journal" in doc:
        inner = base64.b64decode(doc["journal"])
        out.append(inner)
        out.extend(_embedded_journals(inner))
    if isinstance(doc, dict):
        for step in doc.get("steps", []):
            if step.get("data"):
                out.append(base64.b64decode(step["data"]))
    return out


def _vault_store(tmp_path: Path, **kw: Any) -> Any:
    return facade(tmp_path, VAULT_CONFIG, **kw)


def _file_entity(store: Any, uid: str, value: bytes) -> str:
    """One transaction: a vault version of *value* for ``secret/<uid>`` and its page."""
    t = store.transaction()
    h = t.put_vault("vault", "secret", uid, value)
    t.put("vault", Key("pages", f"{uid}.md"), ref_body(h), expect=None)
    t.commit()
    return h


def _journal_doc(steps: list[dict[str, Any]], txn_id: str = "dead") -> bytes:
    return json.dumps(
        {
            "id": txn_id,
            "owner": {"lease": "txn", "holder": "lease:gone:1:x", "fence": 1},
            "steps": steps,
        },
        sort_keys=True,
    ).encode()


def _step(location: str, name: str, data: bytes, *, phase: int = 1) -> dict[str, Any]:
    return {
        "kind": "put",
        "location": location,
        "namespace": "pages",
        "name": name,
        "expect": None,
        "data": base64.b64encode(data).decode(),
        "phase": phase,
    }


def test_erase_deletes_every_vault_version_and_leaves_no_byte_in_any_journal(
    tmp_path: Path, as_owner: None
) -> None:
    store = _vault_store(tmp_path)
    root = tmp_path / "knowledge"
    _file_entity(store, "u1", SECRET)
    t = store.transaction()  # a second, newer version of the same uid
    h2 = t.put_vault("vault", "secret", "u1", SECRET_2)
    t.put(
        "vault",
        Key("pages", "u1.md"),
        ref_body(h2),
        expect=store._locations["vault"].backend.stat(Key("pages", "u1.md")).version,
    )
    t.commit()
    _file_entity(store, "keep", b"unrelated-kept-value")
    journals = lease_mod.backend_for_root(root)
    # 1. a journal left by a crashed owner, naming the uid, its page and a bystander
    crash = b"crash-" + SECRET
    journals.put(
        Key("journal", "txn/crashed"),
        _journal_doc(
            [
                _step("vault", f"records/secret/u1/{txn.content_hash(crash)}", crash, phase=0),
                _step("vault", "u1.md", ref_body(txn.content_hash(crash))),
                _step("vault", "bystander.md", b"bystander"),
            ],
            "crashed",
        ),
        expect=None,
    )
    # 2. a journal deferred because it names a location nobody reaches, plus the uid
    journals.put(
        Key("journal", "txn/deferred"),
        _journal_doc(
            [
                _step("elsewhere", "u1.md", b"elsewhere-data"),
                _step("vault", "records/secret/u1/ff", SECRET),
            ],
            "deferred",
        ),
        expect=None,
    )
    # 3. a quarantined journal holding the value, decodable
    inner = _journal_doc([_step("vault", "records/secret/u1/ee", SECRET)], "q1")
    journals.put(
        Key("journal", "quarantine/q1"),
        json.dumps({"reason": "test", "journal": base64.b64encode(inner).decode()}).encode(),
        expect=None,
    )
    # 4. an undecodable one that names the uid
    journals.put(
        Key("journal", "txn/garbage"), b'{"steps": [ "records/secret/u1/dd" ' + SECRET, expect=None
    )
    assert _traces(store, root, SECRET), "positive control: the secret is in the store"

    assert store.erase(Ref("pages", "u1.md", "secret")) >= 3  # the page and both versions at least

    assert _traces(store, root, SECRET) == []
    assert _traces(store, root, SECRET_2) == []
    assert _traces(store, root, b"crash-" + SECRET) == []
    names = {m.key.name for m in list_all(store._locations["vault"].backend, "pages", "")}
    assert not any(n.startswith("records/secret/u1/") for n in names)
    assert "u1.md" not in names
    assert any(n.startswith("records/secret/keep/") for n in names)  # another uid untouched

    # Recovery afterwards resurrects nothing: the next acquisitions replay what is left.
    for _ in range(2):
        store.lease("txn").release()
    assert _traces(store, root, SECRET) == []
    assert _traces(store, root, b"crash-" + SECRET) == []
    names = {m.key.name for m in list_all(store._locations["vault"].backend, "pages", "")}
    assert "u1.md" not in names
    assert not any(n.startswith("records/secret/u1/") for n in names)
    assert "bystander.md" in names  # the rest of a rewritten journal still replays
    assert list_all(journals, "journal", "txn/garbage") == []
    # The step for a location erase may not touch stays, for someone who can.
    kept = json.loads(journals.read(Key("journal", "txn/deferred")))
    assert [(x["location"], x["name"]) for x in kept["steps"]] == [("elsewhere", "u1.md")]


def test_erase_ignores_the_sweep_grace_and_other_types_keep_their_versions(
    tmp_path: Path, as_owner: None
) -> None:
    store = _vault_store(tmp_path)
    backend = store._locations["vault"].backend
    _file_entity(store, "u1", SECRET)  # brand new: far inside the one-hour grace
    backend.put(Key("pages", "records/other/u1/aa"), b"other-type", expect=None)
    store.erase(Ref("pages", "u1.md", "secret"))
    names = {m.key.name for m in list_all(backend, "pages", "")}
    assert names == {"records/other/u1/aa"}


def test_erase_with_an_explicit_uid_reaches_every_type(tmp_path: Path, as_owner: None) -> None:
    store = _vault_store(tmp_path)
    backend = store._locations["vault"].backend
    backend.put(Key("pages", "records/a/u9/aa"), SECRET, expect=None)
    backend.put(Key("pages", "records/b/u9/bb"), SECRET, expect=None)
    backend.put(Key("pages", "records/b/u8/bb"), b"keep", expect=None)
    store.erase(Ref("pages", "whatever.md"), uid="u9")
    assert {m.key.name for m in list_all(backend, "pages", "")} == {"records/b/u8/bb"}


def test_erase_is_refused_before_anything_is_deleted_when_a_version_cannot_be(
    tmp_path: Path,
) -> None:
    authz = RecordingAuthorizer(deny={("delete", "vault")})
    store = _vault_store(tmp_path, authorizer=authz)
    with acting_as(Caller.system("cli")):
        _file_entity(store, "u1", SECRET)
        with pytest.raises(AccessDenied):
            store.erase(Ref("pages", "u1.md", "secret"))
    names = {m.key.name for m in list_all(store._locations["vault"].backend, "pages", "")}
    assert "u1.md" in names and any(n.startswith("records/secret/u1/") for n in names)
    assert ("erase", "vault") in [(op, loc) for _, op, loc in authz.asked]


def test_erase_of_a_vault_version_is_audited(tmp_path: Path, as_owner: None) -> None:
    store = _vault_store(tmp_path)
    _file_entity(store, "u1", SECRET)
    store.erase(Ref("pages", "u1.md", "secret"))
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    ops = [(r["op"], r["location"], r["outcome"]) for r in rows]
    assert ("erase", "vault", "granted") in ops
    assert ("delete", "vault", "granted") in ops


def test_erase_refuses_a_non_purgeable_vault_location_and_deletes_nothing(
    tmp_path: Path, as_owner: None
) -> None:
    config = json.loads(json.dumps(VAULT_CONFIG))
    config["storage"]["adapters"]["keep"] = {
        "backend": "memory",
        "surface_root": "k",
        "purgeable": False,
        "corpus_policy": {},
    }
    store = facade(tmp_path, config)
    keep = store._locations["keep"].backend
    keep.put(Key("pages", "records/secret/u1/aa"), SECRET, expect=None)
    store.pages.put("u1.md", b"page", page_type="secret")
    with pytest.raises(ValueError, match="non-purgeable"):
        store.erase(Ref("pages", "u1.md", "secret"))
    assert keep.stat(Key("pages", "records/secret/u1/aa")) is not None
    assert store._locations["vault"].backend.stat(Key("pages", "u1.md")) is not None


def test_erase_does_not_scrub_a_pending_write_to_a_location_the_caller_cannot_touch(
    tmp_path: Path, as_owner: None
) -> None:
    config = json.loads(json.dumps(VAULT_CONFIG))
    config["storage"]["adapters"]["other"] = {
        "backend": "memory",
        "surface_root": "o",
        "corpus_policy": {},
    }
    deny = {("put", "other"), ("delete", "other"), ("erase", "other")}
    store = facade(tmp_path, config, authorizer=RecordingAuthorizer(deny=deny))
    _file_entity(store, "u4", b"x")
    journals = lease_mod.backend_for_root(tmp_path / "knowledge")
    journals.put(
        Key("journal", "txn/d"),
        _journal_doc(
            [
                _step("other", "u4.md", b"OTHER-LOCATION-DATA"),  # same name, another location
                _step("other", "records/secret/u4/aa", b"OTHER-VERSION"),  # not deletable there
                _step("vault", "records/secret/u4/bb", b"mine"),
            ],
            "d",
        ),
        expect=None,
    )
    store.erase(Ref("pages", "u4.md", "secret"))
    kept = json.loads(journals.read(Key("journal", "txn/d")))
    assert sorted((x["location"], x["name"]) for x in kept["steps"]) == [
        ("other", "records/secret/u4/aa"),
        ("other", "u4.md"),
    ]
    rows = local.ledger("access_audit", cache_dir=tmp_path / "cache").read()
    assert ("erase", HOME_LOC, "granted") in [(r["op"], r["location"], r["outcome"]) for r in rows]


def test_a_transaction_staged_before_an_erase_cannot_commit_the_erased_bytes(
    tmp_path: Path, as_owner: None
) -> None:
    store = _vault_store(tmp_path)
    root = tmp_path / "knowledge"
    _file_entity(store, "u1", b"v1")
    t = store.transaction()  # staged: a new version of u1 under an alias page
    h = t.put_vault("vault", "secret", "u1", SECRET)
    t.put("vault", Key("pages", "u1-alias.md"), ref_body(h), expect=None)
    store.erase(Ref("pages", "u1.md", "secret"))
    with pytest.raises(txn.TransactionConflict):
        t.commit()
    assert _traces(store, root, SECRET) == []
    fresh = store.transaction()  # staged after the erase: unaffected
    fresh.put("vault", Key("pages", "after.md"), b"after", expect=None)
    fresh.commit()
    assert store.pages.read("after.md", page_type="secret") == b"after"


def test_erase_does_not_need_put_on_the_default_location(tmp_path: Path, as_owner: None) -> None:
    authz = RecordingAuthorizer(deny={("put", HOME_LOC)})
    store = _vault_store(tmp_path, authorizer=authz)
    backend = store._locations["vault"].backend
    backend.put(Key("pages", f"records/secret/u3/{txn.content_hash(SECRET)}"), SECRET, expect=None)
    backend.put(Key("pages", "u3.md"), b"page", expect=None)
    assert store.erase(Ref("pages", "u3.md", "secret")) == 2
    assert list_all(backend, "pages", "") == []
    with pytest.raises(AccessDenied):
        store.lease("txn")  # a public lease still asks for a put there


def test_erase_of_a_page_ref_with_no_type_and_no_uid_refuses_instead_of_doing_nothing(
    tmp_path: Path, as_owner: None
) -> None:
    store = _vault_store(tmp_path)
    root = tmp_path / "knowledge"
    _file_entity(store, "u2", SECRET)
    with pytest.raises(ValueError, match="page_type"):
        store.erase(Ref("pages", "u2.md"))
    assert _traces(store, root, SECRET) != []  # nothing was deleted, nothing was claimed


def test_a_requeued_journal_is_replayed_through_the_facade(tmp_path: Path, as_owner: None) -> None:
    store = _vault_store(tmp_path)
    journals = lease_mod.backend_for_root(tmp_path / "knowledge")
    inner = _journal_doc([_step("vault", "back.md", b"requeued")], "r1")
    journals.put(
        Key("journal", "quarantine/r1"),
        json.dumps({"reason": "x", "journal": base64.b64encode(inner).decode()}).encode(),
        expect=None,
    )
    store.requeue_journal("r1")
    store.lease("txn").release()  # the next acquisition replays it
    assert store._locations["vault"].backend.read(Key("pages", "back.md")) == b"requeued"


# -- the sweep: scan without txn, bounded batches, a barrier that times out ---------------------


def _orphans(env: Env, count: int) -> list[str]:
    names = []
    for i in range(count):
        data = f"orphan-{i}".encode()
        env.vault.put(vault_key("note", f"o{i}", data), data, expect=None)
        names.append(txn.vault_name("note", f"o{i}", data))
    return names


def test_the_scan_holds_no_txn_lease_and_deletes_run_in_released_batches(
    tmp_path: Path,
) -> None:
    env = make_env("memory", tmp_path)
    names = _orphans(env, 5)
    env.home.put(Key("pages", "p.md"), b"not a ref", expect=None)
    holds: list[str | None] = []
    acquired: list[lease_mod.LeaseHandle] = []

    def factory() -> lease_mod.LeaseHandle:
        handle = env.take()
        acquired.append(handle)
        return handle

    def extract(body: bytes) -> list[str]:
        holds.append(lease_mod.peek(env.scope, "txn"))  # during the scan
        return extract_hash(body)

    removed = txn.sweep(
        env.vault,
        VAULT,
        factory,
        page_sources={HOME: env.home, VAULT: env.vault},
        extract=extract,
        home=env.home,
        now=time.time() + txn.GRACE_SECONDS + 10,
        batch=2,
        pause=0,
    )
    assert sorted(removed) == sorted(names)
    assert holds and all(h is None for h in holds)  # no txn hold while scanning
    assert len(acquired) == 3  # ceil(5 / 2) batches, one hold each
    assert all(not h.held for h in acquired)  # each let go before the next
    assert lease_mod.peek(env.scope, "txn") is None


def test_a_batch_pauses_between_holds_so_a_waiting_writer_gets_in(tmp_path: Path) -> None:
    env = make_env("memory", tmp_path)
    _orphans(env, 3)
    pauses: list[float] = []
    txn.sweep(
        env.vault,
        VAULT,
        env.take,
        page_sources={VAULT: env.vault},
        extract=extract_hash,
        home=env.home,
        now=time.time() + txn.GRACE_SECONDS + 10,
        batch=1,
        sleep=pauses.append,
    )
    assert pauses == [txn.SWEEP_PAUSE_SECONDS] * 2
    assert txn.SWEEP_PAUSE_SECONDS > 1.0  # longer than the waiter's backoff cap


def test_a_page_written_between_batches_keeps_its_version(tmp_path: Path) -> None:
    env = make_env("memory", tmp_path)
    names = _orphans(env, 2)
    first, second = sorted(names)
    taken = {"n": 0}

    def factory() -> lease_mod.LeaseHandle:
        taken["n"] += 1
        if taken["n"] == 2:  # between the batches a commit re-references the second one
            env.home.put(Key("pages", "late.md"), ref_body(second.rsplit("/", 1)[1]), expect=None)
        return env.take()

    removed = txn.sweep(
        env.vault,
        VAULT,
        factory,
        page_sources={HOME: env.home, VAULT: env.vault},
        extract=extract_hash,
        home=env.home,
        now=time.time() + txn.GRACE_SECONDS + 10,
        batch=1,
        pause=0,
    )
    assert removed == [first]
    assert second in env.vault_names()


def test_a_sweep_given_a_handle_still_raises_when_the_hold_was_lost(tmp_path: Path) -> None:
    env = make_env("memory", tmp_path)
    _orphans(env, 1)
    stale = env.take("txn", holder="proc-A", scope="A")
    env.clock.t += 120
    env.take("txn", holder="proc-B", scope="B")
    with pytest.raises(LeaseLostError):
        txn.sweep(
            env.vault,
            VAULT,
            stale,
            page_sources={VAULT: env.vault},
            extract=extract_hash,
            home=env.home,
            now=time.time() + 1e6,
        )
    assert len(env.vault_names()) == 1


def test_the_in_process_barrier_wait_times_out_and_nothing_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = make_env("memory", tmp_path)
    monkeypatch.setattr(txn, "BARRIER_WAIT_SECONDS", 0.3)
    release, held = threading.Event(), threading.Event()

    def hog() -> None:
        with txn.write_barrier():
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hog)
    thread.start()
    held.wait(5)
    try:
        t = env.transaction(None)
        t.put(HOME, Key("pages", "x.md"), b"x", expect=None)
        started = time.monotonic()
        with pytest.raises(txn.WriteBarrierTimeout) as caught:
            t.commit()
        assert isinstance(caught.value, LeaseHeldError)  # callers' busy handling catches it
        assert time.monotonic() - started < 3
        assert env.pages() == {} and env.journals() == []
    finally:
        release.set()
        thread.join()


_SWEEP_CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from athenaeum.request_context import Caller, acting_as
    from athenaeum.storage.facade import open_store
    store = open_store({"storage": {"history": "none"}}, Path(sys.argv[1]), cache_dir=sys.argv[2])
    pause = float(sys.argv[3]) / 3
    def slow(body):
        time.sleep(pause)
        return []
    with acting_as(Caller.system("cli")):
        print("sweeping", flush=True)
        started = time.time()
        store.sweep_vault("wiki-markdown-embedded", slow)
        print(f"done {time.time() - started:.1f}", flush=True)
    """
)


def test_a_commit_in_another_process_succeeds_within_the_bound_during_a_long_sweep(
    tmp_path: Path, as_owner: None
) -> None:
    """The review probe (s5): a sweep whose scan takes ~9 s made another process's commit
    wait ~6.6 s (36 s: fail after 30 s). The scan no longer holds txn, so the commit does
    not wait for it at all."""
    store = facade(tmp_path)
    for i in range(3):
        t = store.transaction()
        t.put(HOME_LOC, Key("pages", f"p{i}.md"), b"x", expect=None)
        t.commit()
    root = tmp_path / "knowledge"
    child = subprocess.Popen(
        [sys.executable, "-c", _SWEEP_CHILD, str(root), str(tmp_path / "c2"), "9"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "sweeping"
        time.sleep(1.0)
        started = time.monotonic()
        t = store.transaction()
        t.put(HOME_LOC, Key("pages", "during.md"), b"y", expect=None)
        t.commit()
        waited = time.monotonic() - started
        assert waited < 3.0, f"the commit waited {waited:.1f}s for the sweep"
        assert child.poll() is None, "the commit finished while the sweep was still scanning"
    finally:
        child.communicate(timeout=60)
    assert store.pages.read("during.md") == b"y"


# -- every step on every location is fenced --------------------------------------------------


def _takeover_after_step_zero(home: MemoryBackend) -> Any:
    def hook(label: str) -> None:
        if label == "step:0":
            found = b._read_lease(home, lease_mod.lease_key("txn"))
            assert found is not None
            home.put(
                lease_mod.lease_key("txn"),
                b._lease_body("lease:otherhost:9:z", 99, time.time() + 60),
                expect=found[0],
            )

    return hook


def test_a_put_on_a_non_home_location_is_refused_after_a_takeover() -> None:
    home, other = MemoryBackend(), MemoryBackend()
    held = lease_mod.acquire(home, "txn", scope="fence-put", renew=False)
    t = txn.Transaction(
        home="home",
        backends={"home": home, "other": other},
        acquire_lease=lambda: held,
        lease=held,
        on_step=_takeover_after_step_zero(home),
    )
    t.put("home", Key("pages", "a.md"), b"a", expect=None)
    t.put("other", Key("pages", "b.md"), b"b", expect=None)
    with pytest.raises(LeaseLostError):
        t.commit()
    assert other.stat(Key("pages", "b.md")) is None


def test_a_delete_on_a_non_home_location_is_refused_after_a_takeover() -> None:
    home, other = MemoryBackend(), MemoryBackend()
    victim = Key("pages", "gone.md")
    version = other.put(victim, b"v", expect=None)
    held = lease_mod.acquire(home, "txn", scope="fence-delete", renew=False)
    t = txn.Transaction(
        home="home",
        backends={"home": home, "other": other},
        acquire_lease=lambda: held,
        lease=held,
        on_step=_takeover_after_step_zero(home),
    )
    t.put("home", Key("pages", "a.md"), b"a", expect=None)
    t.delete("other", victim, expect=version)
    with pytest.raises(LeaseLostError):
        t.commit()
    assert other.stat(victim) is not None


def test_a_stale_holders_recovery_writes_nothing_on_a_non_home_location() -> None:
    """Recovery replays through the same fenced steps."""
    home, other = MemoryBackend(), MemoryBackend()
    home.put(
        Key("journal", "txn/p"), _journal_doc([_step("other", "r.md", b"r")], "p"), expect=None
    )
    stale = lease_mod.acquire(home, "txn", scope="fence-rec", renew=False)
    found = b._read_lease(home, lease_mod.lease_key("txn"))
    assert found is not None
    home.put(
        lease_mod.lease_key("txn"),
        b._lease_body("lease:otherhost:9:z", 99, time.time() + 60),
        expect=found[0],
    )
    with pytest.raises(LeaseLostError):
        txn.recover(home, lambda loc, op: {"home": home, "other": other}.get(loc), stale)
    assert other.stat(Key("pages", "r.md")) is None
