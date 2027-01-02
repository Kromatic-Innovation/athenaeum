# SPDX-License-Identifier: Apache-2.0
"""Per-run read counts and bounded, segmented access ledgers (athenaeum#4171).

Every ledger here is built with the real writers in a temporary directory. The
upgrade case builds the layout the previous writer left: an active file and a head
record, no manifest and no segments.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import access, doctor
from athenaeum.access import (
    Reason,
    Right,
    append_decision,
    export_head,
    reseal_chain,
    verify_archives,
    verify_chain,
)
from athenaeum.access import audit as audit_mod
from athenaeum.cli import main
from athenaeum.request_context import RequestContext, acting_as, internal_listing
from athenaeum.storage import DEFAULT_ADAPTER_NAME, facade_for, ledger_bounds, local
from athenaeum.storage.authz import AccessDenied
from athenaeum.storage.facade import open_store
from tests.environ_support import child_environ
from tests.store_support import unopened_store

MAIN = DEFAULT_ADAPTER_NAME
OFF = {"embedded": False, "recallable": False, "merge_eligible": False}
VAULT: dict[str, Any] = {
    "backend": "memory",
    "surface_root": "vault",
    "sensitive": True,
    "corpus_policy": OFF,
}
CLI = RequestContext.system("cli")
LIBRARIAN = RequestContext.system("librarian")


def _config(ledgers: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    config: dict[str, Any] = {
        "storage": {"history": "none", "adapters": {"vault": dict(VAULT)}},
        **extra,
    }
    if ledgers is not None:
        config["access_ledgers"] = ledgers
    return config


@pytest.fixture
def cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("bounds-cache")


def _decisions(cache: Path) -> list[dict[str, Any]]:
    log = ledger_bounds.Segments(cache, "main")
    return [json.loads(line) for line in log.iter_lines() if line]


def _audit_rows(cache: Path) -> list[dict[str, Any]]:
    log = ledger_bounds.Segments(cache)
    return [json.loads(line) for line in log.iter_lines() if line]


def _gate(tmp_path: Path, cache: Path, config: dict[str, Any]) -> access.AccessAuthorizer:
    root = tmp_path / "knowledge"
    root.mkdir(exist_ok=True)
    return access.authorizer(config, root, cache_dir=cache)


def _store(tmp_path: Path, cache: Path, config: dict[str, Any]) -> Any:
    root = tmp_path / "knowledge"
    return open_store(
        config,
        root,
        create=True,
        cache_dir=cache,
        authorizer=access.authorizer(config, root, cache_dir=cache),
    )


def _row(cache: Path, bounds: ledger_bounds.Bounds | None = None, **over: Any) -> Any:
    fields: dict[str, Any] = {
        "right": Right.WRITE,
        "outcome": "granted",
        "reason": Reason.GRANTED,
        "principal": "person:alice",
        "kind": "person",
        "resource": "loc:vault",
        "channel": "cli",
    }
    fields.update(over)
    return append_decision(cache_dir=cache, bounds=bounds, **fields)


#: Rotates after a few rows (a row is about 500 bytes) and archives nothing.
ROTATE = ledger_bounds.Bounds(max_bytes=10**9, max_age_days=0)
SMALL = ledger_bounds.Bounds(max_bytes=16_000, max_age_days=0)


def _segmented(cache: Path, rows: int, bounds: ledger_bounds.Bounds) -> None:
    for _ in range(rows):
        _row(cache, bounds)


def _tiny_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every configured install archives at once (the settings have floors)."""
    tiny = ledger_bounds.Bounds(max_bytes=1, max_age_days=0)
    monkeypatch.setattr(ledger_bounds.Bounds, "from_config", classmethod(lambda cls, c: tiny))


def _closed(cache: Path) -> list[dict[str, Any]]:
    return [entry for entry, _ in ledger_bounds.Segments(cache, "main").closed()]


def _rotating(monkeypatch: pytest.MonkeyPatch, size: int = 1500) -> None:
    monkeypatch.setattr(ledger_bounds.Bounds, "segment_bytes", property(lambda self: size))


# -- counts -----------------------------------------------------------------


def test_own_granted_reads_are_one_summary_row_per_location_and_operation(
    tmp_path: Path, cache: Path
) -> None:
    store = _store(tmp_path, cache, _config())
    with acting_as(CLI):
        for _ in range(7):
            store._gate(CLI, "read", ["vault"])
        for _ in range(3):
            store._gate(CLI, "list", ["vault"])
    assert _decisions(cache) == [] and _audit_rows(cache) == []
    assert ledger_bounds.pending() == 20  # 10 reads, each counted in both ledgers
    ledger_bounds.flush()

    audit = {r["op"]: r for r in _audit_rows(cache)}
    assert {op: (r["count"], r["location"], r["principal"]) for op, r in audit.items()} == {
        "read": (7, "vault", "system:cli"),
        "list": (3, "vault", "system:cli"),
    }
    decisions = _decisions(cache)
    assert sorted(r["reason_ref"].split("/since:")[0] for r in decisions) == [
        "own-reads/op:list/count:3",
        "own-reads/op:read/count:7",
    ]
    assert {(r["outcome"], r["right"], r["resource"]) for r in decisions} == {
        ("granted", "read", "loc:vault")
    }
    assert verify_chain(cache_dir=cache).ok


def test_a_denial_and_another_principals_read_still_have_their_own_rows(
    tmp_path: Path, cache: Path
) -> None:
    store = _store(tmp_path, cache, _config())
    hook = RequestContext.system("hook")
    stranger = RequestContext(principal=("iss", "bob"), kind="agent", channel="http")
    store._gate(CLI, "read", ["vault"])
    for _ in range(2):
        store._gate(hook, "read", ["vault"])
    for _ in range(2):
        with pytest.raises(AccessDenied):
            store._gate(stranger, "read", ["vault"])

    audit = _audit_rows(cache)
    assert [(r["principal"], r["outcome"]) for r in audit] == [
        ("system:hook", "granted"),
        ("system:hook", "granted"),
        ("iss/bob", "denied"),
        ("iss/bob", "denied"),
    ]
    assert [r["outcome"] for r in _decisions(cache)] == ["granted", "granted", "denied", "denied"]
    assert all("count" not in r for r in audit)


def test_writes_are_rows(tmp_path: Path, cache: Path) -> None:
    store = _store(tmp_path, cache, _config())
    store._gate(CLI, "put", ["vault"])
    assert [r["op"] for r in _audit_rows(cache)] == ["put"]
    assert [r["right"] for r in _decisions(cache)] == ["compile"]


@pytest.mark.parametrize(
    "caller",
    [
        RequestContext.system("hook"),
        RequestContext.system("hand-edit"),
        RequestContext.system("serve"),
        RequestContext(principal="system:cli", transport="mcp"),
        RequestContext(principal="system:cli", transport="system", on_behalf_of="p"),
        RequestContext(principal="system:cli", transport="system", request_id="r1"),
        access.context.stdio("client"),
    ],
)
def test_who_is_not_the_engine(caller: RequestContext) -> None:
    assert not ledger_bounds.is_own_read(caller, "read")


def test_who_is_the_engine() -> None:
    for name in ("cli", "librarian", "scheduled"):
        assert ledger_bounds.is_own_read(RequestContext.system(name), "read")
        assert not ledger_bounds.is_own_read(RequestContext.system(name), "put")
    with internal_listing() as caller:
        assert ledger_bounds.is_own_read(caller, "list")


def test_a_multi_user_install_counts_only_the_local_owners_own_reads(
    tmp_path: Path, cache: Path
) -> None:
    block = {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": MAIN}},
        "grants": [{"to": "owner", "rights": ["read"], "on": "main"}],
    }
    config = _config({"own_reads": "counts"}, access=block)
    store = _store(tmp_path, cache, config)
    for _ in range(3):
        store._gate(CLI, "read", [MAIN])
        with pytest.raises(AccessDenied):
            store._gate(RequestContext.system("serve"), "read", [MAIN])
    assert [r["outcome"] for r in _decisions(cache)] == ["denied"] * 3
    assert ledger_bounds.pending() == 3


def test_rows_can_be_asked_for_on_a_single_user_install(tmp_path: Path, cache: Path) -> None:
    store = _store(tmp_path, cache, _config({"own_reads": "rows"}))
    for _ in range(3):
        store._gate(CLI, "read", ["vault"])
    assert len(_audit_rows(cache)) == 3 and len(_decisions(cache)) == 3


def test_counting_a_read_opens_no_file_and_takes_no_ledger_lock(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path, cache, _config())
    store._gate(CLI, "read", ["vault"])  # the window's writability probe
    touched: list[str] = []

    def spy(name: str, real: Any) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            touched.append(name)
            return real(*a, **k)

        return call

    for name in ("_open_checked", "_append_bytes", "lock", "try_lock", "_write_atomic"):
        monkeypatch.setattr(local, name, spy(name, getattr(local, name)))
    monkeypatch.setattr(os, "fsync", spy("fsync", os.fsync))
    for _ in range(50):
        store._gate(CLI, "read", ["vault"])
    assert touched == []
    assert ledger_bounds.pending() == 102


def test_an_unwritable_audit_ledger_does_not_fail_the_owners_read(
    tmp_path: Path, cache: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path, cache, _config())
    (cache / "access-audit.jsonl").mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        store._gate(CLI, "read", ["vault"])  # the owner at the command line goes on
    assert "access audit ledger not written" in caplog.text


def test_a_failed_flush_keeps_the_count_and_goes_back_to_rows(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path, cache, _config())
    store._gate(CLI, "read", ["vault"])

    def full(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(local, "_append_bytes", full)
        with caplog.at_level(logging.WARNING):
            assert ledger_bounds.flush() == 0
    assert ledger_bounds.pending() == 2
    store._gate(CLI, "read", ["vault"])  # written as a row again
    assert [r.get("count") for r in _audit_rows(cache)] == [None]
    ledger_bounds.flush()
    assert [r.get("count") for r in _audit_rows(cache)] == [None, 1]


def test_a_long_lived_process_flushes_on_a_budget_and_on_a_timer(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ledger_bounds, "FLUSH_BUDGET", 10)
    store = _store(tmp_path, cache, _config())
    for _ in range(5):
        store._gate(CLI, "read", ["vault"])
    assert [r["count"] for r in _audit_rows(cache)] == [5]

    ledger_bounds._reset()
    monkeypatch.setattr(ledger_bounds, "FLUSH_SECONDS", 0.05)
    store._gate(CLI, "read", ["vault"])  # no further call: the timer writes it
    deadline = time.monotonic() + 10
    while len(_audit_rows(cache)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [r["count"] for r in _audit_rows(cache)] == [5, 1]


def test_flush_does_nothing_while_this_thread_holds_a_ledger_lock(cache: Path) -> None:
    wrote: list[int] = []
    ledger_bounds.count(("x",), lambda n, since: wrote.append(n))
    with ledger_bounds.busy():
        assert ledger_bounds.flush() == 0
    assert ledger_bounds.flush() == 1 and wrote == [1]


def test_the_run_report_writes_the_counts(tmp_path: Path, cache: Path) -> None:
    store = _store(tmp_path, cache, _config())
    store._gate(LIBRARIAN, "read", ["vault"])
    access.run_log_report(cache_dir=cache)
    assert [(r["principal"], r["count"]) for r in _audit_rows(cache)] == [
        ("system:librarian", 1)
    ]


_CHILD = """
import os, signal, sys, time
from athenaeum.request_context import RequestContext
from tests.test_access_ledger_bounds_4171 import _config, _store
from pathlib import Path

tmp, cache, how = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
store = _store(tmp, cache, _config())
if how == "interrupt":
    def handler(signum, frame):
        sys.exit(124)
    signal.signal(signal.SIGTERM, handler)
for _ in range(4):
    store._gate(RequestContext.system("cli"), "read", ["vault"])
if how == "interrupt":
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
"""


@pytest.mark.parametrize(("how", "code"), [("exit", 0), ("interrupt", 124)])
def test_counts_are_written_at_exit_and_after_an_interrupt(
    tmp_path: Path, cache: Path, how: str, code: int
) -> None:
    repo = Path(__file__).resolve().parents[1]
    env = child_environ(
        {**os.environ, "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(repo)])}
    )
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, str(tmp_path), str(cache), how],
        cwd=repo,
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == code, done.stderr
    assert [r["count"] for r in _audit_rows(cache)] == [4]
    assert [r["reason_ref"].split("/since:")[0] for r in _decisions(cache)] == [
        "own-reads/op:read/count:4"
    ]


# -- allow and deny are the same with counting on and off ----------------------


def _break(cache: Path, state: str) -> None:
    for _ in range(3):
        _row(cache)
    path = cache / "access-decisions" / "main.jsonl"
    head = cache / "access-decisions" / "main.head.json"
    if state == "unsealed":
        value = json.loads(head.read_text())
        first = json.loads(path.read_text().splitlines()[0])
        value.update(seq=1, hash=audit_mod._hash(first))
        head.write_text(json.dumps(value))
    elif state == "broken":
        path.write_text(path.read_text().replace("person:alice", "person:mallory", 1) + "junk\n")
    elif state == "unwritable":
        path.unlink()
        path.mkdir()


@pytest.mark.parametrize("multi", [False, True])
@pytest.mark.parametrize("state", ["sealed", "unsealed", "broken", "unwritable"])
def test_counting_changes_no_decision(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, state: str, multi: bool
) -> None:
    block = {
        "version": 2,
        "operator": "person:ada",
        "stores": {"main": {"location": MAIN}, "v": {"location": "vault"}},
        "grants": [{"to": "owner", "rights": ["read", "compile"], "on": "v"}],
    }
    answers = []
    for own_reads in ("rows", "counts"):
        cache = tmp_path_factory.mktemp("decide")
        _break(cache, state)
        config = _config({"own_reads": own_reads}, **({"access": block} if multi else {}))
        gate = _gate(tmp_path, cache, config)
        callers = [CLI, LIBRARIAN, RequestContext.system("hook"), RequestContext.system("serve")]
        answers.append(
            [
                (d.allowed, d.reason)
                for caller in callers
                for op in ("read", "list", "put")
                for location in (MAIN, "vault")
                for d in [gate.check(caller, op, location)]
            ]
        )
        ledger_bounds._reset()
    assert answers[0] == answers[1]


# -- segments ---------------------------------------------------------------


def test_rotation_keeps_verify_reseal_and_export_head_working(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    assert len(_closed(cache)) >= 3
    result = verify_chain(cache_dir=cache)
    assert result.ok and (result.rows, result.start_seq) == (16, 0)
    assert export_head(cache_dir=cache) == result.head
    assert reseal_chain(cache_dir=cache).rows == 0
    assert [r["seq"] for r in _decisions(cache)] == list(range(1, 17))


def test_rotation_never_splits_an_unsealed_stretch(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 3, ledger_bounds.Bounds(max_bytes=10**9, max_age_days=0))
    closed = len(_closed(cache))

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        for _ in range(2):
            with pytest.raises(access.AuditUnwritable):
                _row(cache, ROTATE, stands_unsealed=True)
    for _ in range(8):
        with pytest.raises(access.AuditUnsealed):
            _row(cache, ROTATE, stands_unsealed=True)
    assert len(_closed(cache)) == closed
    found = verify_chain(cache_dir=cache)
    assert found.ok and found.unsealed == 10
    assert reseal_chain(cache_dir=cache, apply=True).applied
    _row(cache, ROTATE)
    assert len(_closed(cache)) == closed + 1 and verify_chain(cache_dir=cache).ok


def test_right_after_a_rotation_the_active_file_is_empty_and_the_log_works(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch, 1)  # every append closes the file before it
    _segmented(cache, 3, ROTATE)
    (cache / "access-decisions" / "main.jsonl").unlink()  # an append that never landed
    path = cache / "access-decisions" / "main.head.json"
    last = _decisions(cache)[-1]
    path.write_text(json.dumps({"seq": 2, "hash": audit_mod._hash(last)}))
    assert ledger_bounds.Segments(cache, "main").active().size() == 0
    assert verify_chain(cache_dir=cache).rows == 2
    assert _row(cache)["seq"] == 3
    assert access.log_status(cache_dir=cache, use_cursor=False).state == "sealed"


@pytest.mark.parametrize("which", [1, -1])
def test_a_deleted_segment_fails_verify(
    cache: Path, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    assert len(_closed(cache)) >= 3
    entry = _closed(cache)[which]
    ledger_bounds.Segments(cache, "main").segment(entry["name"]).path.unlink()
    assert not verify_chain(cache_dir=cache).ok
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1


def test_an_edited_row_in_a_closed_segment_fails_verify(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    assert len(_closed(cache)) >= 3
    entry = _closed(cache)[0]
    path = ledger_bounds.Segments(cache, "main").segment(entry["name"]).path
    path.write_text(path.read_text().replace("person:alice", "person:malry", 1))
    assert not verify_chain(cache_dir=cache).ok


def test_deleting_the_oldest_segment_and_editing_the_manifest_fails_verify(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    assert len(_closed(cache)) >= 3
    log = ledger_bounds.Segments(cache, "main")
    manifest = log.manifest()
    gone = manifest["segments"].pop(0)
    manifest["start"] = [gone["last_seq"], gone["last_hash"]]
    log.save(manifest)
    log.segment(gone["name"]).path.unlink()
    result = verify_chain(cache_dir=cache)
    assert not result.ok and "no row records removing" in result.problem


@pytest.mark.parametrize("mode", ["archive", "drop"])
def test_at_the_bound_the_oldest_segment_leaves_and_verify_reports_the_beginning(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    _rotating(monkeypatch)
    bounds = ledger_bounds.Bounds(max_bytes=5000, max_age_days=0, at_limit=mode)
    _segmented(cache, 30, bounds)
    log = ledger_bounds.Segments(cache, "main")
    assert log.live_bytes() <= 5000 + 2000
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.start_seq > 0
    assert main(["access", "log", "verify", "--cache-dir", str(cache), "--archived"]) == 0
    out = capsys.readouterr().out
    assert f"retained chain begins at seq {result.start_seq + 1}" in out
    packed = sorted((cache / "access-decision-archive").glob("*.gz"))
    archived = verify_archives(cache_dir=cache)
    assert archived.ok
    if mode == "drop":
        assert not packed and archived.dropped and not archived.segments
    else:
        assert packed and archived.segments == len(packed)
        assert archived.rows == result.start_seq
        with gzip.open(packed[0], "rt") as fh:
            assert json.loads(fh.readline())["seq"] == 1


def test_an_altered_or_missing_archive_fails_its_own_check(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 30, ledger_bounds.Bounds(max_bytes=5000, max_age_days=0))
    packed = sorted((cache / "access-decision-archive").glob("*.gz"))[0]
    original = packed.read_bytes()
    text = gzip.decompress(original)
    packed.write_bytes(gzip.compress(text.replace(b"person:alice", b"person:malry", 1)))
    assert not verify_archives(cache_dir=cache).ok
    lines = text.splitlines(keepends=True)
    packed.write_bytes(gzip.compress(b"".join(lines[:-1])))
    assert not verify_archives(cache_dir=cache).ok
    packed.unlink()
    assert "is not there" in verify_archives(cache_dir=cache).problem
    assert "is not there" in verify_chain(cache_dir=cache).problem


@pytest.mark.parametrize("step", ["compress_to", "append_line", "put", "remove"])
def test_an_archive_interrupted_at_any_step_leaves_a_log_that_verifies(
    cache: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 12, ROTATE)
    bounds = ledger_bounds.Bounds(max_bytes=2000, max_age_days=0)
    owner = local.State if step == "put" else local.Ledger

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(owner, step, boom)
        with pytest.raises(OSError):
            access.archive_due(cache_dir=cache, bounds=bounds)
    assert verify_chain(cache_dir=cache).ok
    access.archive_due(cache_dir=cache, bounds=bounds)
    _row(cache)
    assert verify_chain(cache_dir=cache).ok and verify_archives(cache_dir=cache).ok


def test_a_failing_rotation_or_archive_changes_no_append(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch, 1)

    def boom(*a: Any, **k: Any) -> None:
        raise OSError("crash")

    monkeypatch.setattr(local.Ledger, "move_to", boom)
    for _ in range(3):
        _row(cache, SMALL)
    assert verify_chain(cache_dir=cache).rows == 3


def test_a_segment_past_its_age_is_archived(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bounds = ledger_bounds.Bounds(max_bytes=10**9, max_age_days=8)
    _segmented(cache, 2, bounds)
    assert not _closed(cache)
    real = ledger_bounds._now
    monkeypatch.setattr(ledger_bounds, "_now", lambda: real() + timedelta(days=3))
    _row(cache, bounds)  # the first row is older than a quarter of the age: close
    assert len(_closed(cache)) == 1
    monkeypatch.setattr(ledger_bounds, "_now", lambda: real() + timedelta(days=20))
    ledger_bounds._CHECKED.clear()
    _row(cache, bounds)
    assert verify_chain(cache_dir=cache).start_seq >= 3
    assert verify_archives(cache_dir=cache).ok


def test_the_audit_ledger_is_bounded_too(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rotating(monkeypatch, 300)
    bounds = ledger_bounds.Bounds(max_bytes=1000, max_age_days=0)
    for n in range(40):
        ledger_bounds.append_audit(
            {"at": "2026-01-01T00:00:00+00:00", "n": n}, cache_dir=cache, bounds=bounds
        )
    log = ledger_bounds.Segments(cache)
    assert log.live_bytes() <= 1000 + 400
    packed = sorted((cache / "access-audit-archive").glob("*.gz"))
    archived = [
        json.loads(line)["n"]
        for path in packed
        for line in gzip.decompress(path.read_bytes()).splitlines()
    ]
    assert archived + [r["n"] for r in _audit_rows(cache)] == list(range(40))


def test_an_existing_unsegmented_ledger_becomes_the_first_segment_unchanged(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(5):
        _row(cache)  # no bounds: exactly what the previous writer left
    active = cache / "access-decisions" / "main.jsonl"
    assert not (cache / "access-decisions" / "main.manifest.json").exists()
    before = active.read_bytes()
    assert verify_chain(cache_dir=cache).rows == 5
    _rotating(monkeypatch)
    _row(cache, ROTATE)
    entry = _closed(cache)[0]
    segment = ledger_bounds.Segments(cache, "main").segment(entry["name"]).path
    assert segment.read_bytes().startswith(before)
    result = verify_chain(cache_dir=cache)
    assert result.ok and (result.rows, result.start_seq) == (6, 0)


def test_doctor_reports_each_ledgers_size_and_bound(tmp_path: Path, cache: Path) -> None:
    store = _store(tmp_path, cache, _config({"own_reads": "rows"}))
    store._gate(CLI, "read", ["vault"])
    result = doctor.check_access_ledgers(cache, _config())
    live = (cache / "access-decisions" / "main.jsonl").stat().st_size
    assert result.status == "ok"
    assert f"decision log {live} bytes live" in result.detail
    assert "audit ledger" in result.detail and "268435456 bytes and 90 days" in result.detail
    assert "archives the oldest segment" in result.detail
    with (cache / "access-audit.jsonl").open("a") as fh:
        fh.write(" " * 1024 * 1024)
    over = doctor.check_access_ledgers(cache, _config({"max_bytes": 1024 * 1024}))
    assert over.status == "warn"


def test_bound_settings() -> None:
    read = ledger_bounds.Bounds.from_config
    assert read(None) == ledger_bounds.Bounds()
    assert read(
        {"access_ledgers": {"max_bytes": 0, "max_age_days": "x", "at_limit": "drop"}}
    ) == ledger_bounds.Bounds(max_bytes=0, max_age_days=90, at_limit="drop")


@pytest.mark.parametrize("mode", ["archive", "drop"])
@pytest.mark.parametrize("damage", ["delete-oldest", "delete-middle", "edit-oldest"])
def test_archiving_never_turns_a_damaged_chain_green(
    cache: Path, monkeypatch: pytest.MonkeyPatch, damage: str, mode: str
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    assert len(_closed(cache)) >= 3
    log = ledger_bounds.Segments(cache, "main")
    entry = _closed(cache)[1 if damage == "delete-middle" else 0]
    path = log.segment(entry["name"]).path
    if damage == "edit-oldest":
        path.write_text(path.read_text().replace("person:alice", "person:malry", 1))
    else:
        path.unlink()
    assert not verify_chain(cache_dir=cache).ok
    access.archive_due(
        cache_dir=cache, bounds=ledger_bounds.Bounds(max_bytes=1, max_age_days=0, at_limit=mode)
    )
    assert not verify_chain(cache_dir=cache).ok
    if damage != "delete-middle":
        assert log.manifest()["start"] == [0, "0" * 64]


def test_writing_counts_never_compresses(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch, 1)
    _tiny_bounds(monkeypatch)
    store = _store(tmp_path, cache, _config())
    for _ in range(3):
        store._gate(RequestContext.system("hook"), "read", ["vault"])
    packed: list[int] = []
    monkeypatch.setattr(local.Ledger, "compress_to", lambda *a, **k: packed.append(1))
    ledger_bounds._CHECKED.clear()
    store._gate(CLI, "read", ["vault"])
    access.run_log_report(cache_dir=cache)
    assert ledger_bounds.pending() == 0 and packed == []
    assert ledger_bounds._DEFERRED  # left for the timer


def test_the_timer_archives_what_writing_counts_left(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch, 1)
    monkeypatch.setattr(ledger_bounds, "FLUSH_SECONDS", 0.05)
    _tiny_bounds(monkeypatch)
    store = _store(tmp_path, cache, _config())
    for _ in range(2):
        store._gate(CLI, "read", ["vault"])
        ledger_bounds.flush()
    deadline = time.monotonic() + 10
    archive = cache / "access-decision-archive"
    while not list(archive.glob("*.gz")) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert list(archive.glob("*.gz"))
    assert verify_chain(cache_dir=cache).ok


def test_an_unwritable_decision_log_goes_back_to_one_attempt_per_read(
    tmp_path: Path, cache: Path
) -> None:
    store = _store(tmp_path, cache, _config())
    (cache / "access-decisions" / "main.jsonl").mkdir(parents=True)
    for _ in range(5):
        store._gate(CLI, "read", ["vault"])  # a single-user install keeps its answer
    for _ in range(2):
        ledger_bounds.flush()  # a retry does not tally the same reads again
    assert access.run_log_report(cache_dir=cache)["unlogged"] == 5
    store._gate(CLI, "read", ["vault"])
    assert access.run_log_report(cache_dir=cache)["unlogged"] == 1


def test_a_flush_that_fails_at_exit_does_not_raise(tmp_path: Path, cache: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    env = child_environ(
        {**os.environ, "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(repo)])}
    )
    child = _CHILD + (
        "from athenaeum.storage import local\n"
        "def full(*a, **k):\n    raise OSError('disk full')\n"
        "local._append_bytes = full\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(tmp_path), str(cache), "exit"],
        cwd=repo,
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert "not yet recorded" in done.stderr
    assert "Traceback" not in done.stderr


def test_a_forged_archive_row_does_not_hide_a_removed_segment(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    log = ledger_bounds.Segments(cache, "main")
    manifest = log.manifest()
    gone = manifest["segments"].pop(0)
    manifest["start"] = [gone["last_seq"], gone["last_hash"]]
    log.save(manifest)
    log.segment(gone["name"]).path.unlink()
    last = _decisions(cache)[-1]
    forged = dict.fromkeys(audit_mod.FIELDS)
    forged.update(
        seq=last["seq"] + 1,
        prev=audit_mod._hash(last),
        ts=last["ts"],
        channel="cli",
        resource=f"access-log:archive/drop/{gone['name']}/-",
        reason_ref=f"through:{gone['last_seq']}/hash:{gone['last_hash']}",
        store_id=audit_mod._list_digest(manifest["archives"]),
    )
    log.active().append_line(audit_mod._canonical(forged) + "\n")  # head untouched
    found = verify_chain(cache_dir=cache)
    assert not found.ok and "without being archived" in found.problem
    _row(cache)  # an ordinary append seals the forged row and changes nothing
    assert not verify_chain(cache_dir=cache).ok


def test_the_head_records_start_survives_appends_and_a_reseal(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 30, ledger_bounds.Bounds(max_bytes=5000, max_age_days=0))
    head = cache / "access-decisions" / "main.head.json"
    start = json.loads(head.read_text())["start"]
    assert start[0] > 0
    _row(cache)
    assert json.loads(head.read_text())["start"] == start

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        for _ in range(2):
            with pytest.raises(access.AuditUnwritable):
                _row(cache, stands_unsealed=True)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert json.loads(head.read_text())["start"] == start
    assert verify_chain(cache_dir=cache).ok


# -- review of be151c57 -----------------------------------------------------


def _head_path(cache: Path) -> Path:
    return cache / "access-decisions" / "main.head.json"


def _manifest_path(cache: Path) -> Path:
    return cache / "access-decisions" / "main.manifest.json"


def _archiving(mode: str = "archive") -> ledger_bounds.Bounds:
    return ledger_bounds.Bounds(max_bytes=6000, max_age_days=0, at_limit=mode)


def _archived_chain(
    cache: Path, monkeypatch: pytest.MonkeyPatch, mode: str = "archive"
) -> ledger_bounds.Segments:
    _rotating(monkeypatch)
    _segmented(cache, 40, _archiving(mode))
    log = ledger_bounds.Segments(cache, "main")
    assert log.manifest()["archives"] and verify_chain(cache_dir=cache).ok
    return log


@pytest.mark.parametrize("forge", ["start", "start+drop-entry", "start+drop-entry+head"])
@pytest.mark.parametrize("mode", ["archive", "drop"])
def test_appends_never_launder_a_forged_manifest_start(
    cache: Path, monkeypatch: pytest.MonkeyPatch, mode: str, forge: str
) -> None:
    log = _archived_chain(cache, monkeypatch, mode)
    manifest = log.manifest()
    victim = manifest["segments"].pop(0)
    manifest["start"] = [victim["last_seq"], victim["last_hash"]]
    if "drop-entry" in forge:
        manifest["archives"].append({**victim, "mode": "drop"})
    log.save(manifest)
    log.segment(victim["name"]).path.unlink()
    if forge.endswith("head"):
        head = json.loads(_head_path(cache).read_text())
        head["start"] = manifest["start"]
        _head_path(cache).write_text(json.dumps(head))
    assert not verify_chain(cache_dir=cache).ok
    for _ in range(40):
        _row(cache, _archiving(mode))
    assert not verify_chain(cache_dir=cache).ok
    assert log.manifest()["start"] == manifest["start"]  # nothing further was removed


def test_an_append_that_loses_the_head_start_leaves_verify_failing(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _archived_chain(cache, monkeypatch)
    head = json.loads(_head_path(cache).read_text())
    del head["start"]  # what a release without segments writes on its next append
    _head_path(cache).write_text(json.dumps(head))
    for _ in range(30):
        _row(cache, _archiving())
    assert not verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("edit", ["flip", "flip-all", "collapse", "empty"])
def test_an_archive_cannot_be_disowned_by_editing_the_manifest(
    cache: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    log = _archived_chain(cache, monkeypatch)
    manifest = log.manifest()
    if edit == "flip":
        manifest["archives"][0]["mode"] = "drop"
        log.archive(manifest["archives"][0]["name"]).path.unlink()
    else:
        for entry in manifest["archives"]:
            log.archive(entry["name"]).path.unlink()
        if edit == "flip-all":
            for entry in manifest["archives"]:
                entry["mode"] = "drop"
        elif edit == "empty":
            manifest["archives"] = []
        else:
            seq, digest = manifest["start"]
            manifest["archives"] = [
                {
                    "name": "main.000000000001",
                    "first_seq": 1,
                    "start_hash": "0" * 64,
                    "last_seq": seq,
                    "last_hash": digest,
                    "mode": "drop",
                }
            ]
    log.save(manifest)
    result = verify_chain(cache_dir=cache)
    assert not result.ok and "archive list" in result.problem


@pytest.mark.parametrize("damage", ["missing", "altered"])
def test_plain_verify_fails_for_an_archive_the_chain_records(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    log = _archived_chain(cache, monkeypatch)
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 0
    count = len(log.manifest()["archives"])
    assert f"{count} archived segment(s) present" in capsys.readouterr().out
    packed = log.archive(log.manifest()["archives"][0]["name"]).path
    if damage == "missing":
        packed.unlink()
    else:
        packed.write_bytes(gzip.compress(b"{}\n"))
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1


def _rewrite_archives(cache: Path, log: ledger_bounds.Segments, change: Any) -> None:
    manifest = log.manifest()
    change(manifest["archives"])
    log.save(manifest)


def test_the_archives_must_reach_the_start_of_the_live_chain(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _archived_chain(cache, monkeypatch)
    _rewrite_archives(cache, log, lambda archives: archives.pop())
    assert "do not reach" in verify_archives(cache_dir=cache).problem


def test_each_archive_must_follow_the_one_before(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _archived_chain(cache, monkeypatch)
    assert len(log.manifest()["archives"]) >= 3
    _rewrite_archives(cache, log, lambda archives: archives.pop(1))
    assert "does not follow" in verify_archives(cache_dir=cache).problem


def test_a_failed_archive_check_is_the_cli_exit_code(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _archived_chain(cache, monkeypatch)
    failed = audit_mod.ArchiveVerification("main", False, problem="x")
    monkeypatch.setattr(access, "verify_archives", lambda *a, **k: failed)
    assert main(["access", "log", "verify", "--cache-dir", str(cache), "--archived"]) == 1


def test_an_unsealed_chain_is_not_archived(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        for _ in range(2):
            with pytest.raises(access.AuditUnwritable):
                _row(cache, stands_unsealed=True)
    closed = len(_closed(cache))
    access.archive_due(cache_dir=cache, bounds=ledger_bounds.Bounds(max_bytes=1, max_age_days=0))
    assert len(_closed(cache)) == closed
    # refused before compressing: the archive directory is never made
    assert not (cache / "access-decision-archive").exists()


def test_a_chain_unsealed_while_a_segment_was_compressed_is_not_archived(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    real = audit_mod._prepare_retire

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    def then_unseal(*a: Any, **k: Any) -> Any:
        made = real(*a, **k)
        with monkeypatch.context() as m:
            m.setattr(local.State, "put", boom)
            for _ in range(2):
                with pytest.raises(access.AuditUnwritable):
                    _row(cache, stands_unsealed=True)
        return made

    monkeypatch.setattr(audit_mod, "_prepare_retire", then_unseal)
    closed = len(_closed(cache))
    access.archive_due(cache_dir=cache, bounds=ledger_bounds.Bounds(max_bytes=1, max_age_days=0))
    assert len(_closed(cache)) == closed


def test_an_own_read_that_is_not_sensitive_writes_nothing(tmp_path: Path, cache: Path) -> None:
    store = _store(tmp_path, cache, _config())
    for _ in range(3):
        store._gate(CLI, "read", [MAIN])
    assert ledger_bounds.pending() == 0
    ledger_bounds.flush()
    assert _decisions(cache) == [] and _audit_rows(cache) == []


def test_a_summary_written_late_leaves_nothing_unlogged(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path, cache, _config())
    for _ in range(6):
        store._gate(CLI, "read", ["vault"])

    def full(*a: Any, **k: Any) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(local, "_append_bytes", full)
        ledger_bounds.flush()
    ledger_bounds.flush()
    assert ledger_bounds.pending() == 0
    assert access.run_log_report(cache_dir=cache) is None


def test_a_listing_made_for_a_request_is_not_an_own_read() -> None:
    for outer in (
        access.context.stdio("client"),
        access.context.http(("iss", "bob"), "app"),
        access.context.hook(),
        access.context.serve(),
    ):
        with acting_as(outer), internal_listing() as caller:
            assert not ledger_bounds.is_own_read(caller, "list")
    with acting_as(access.context.cli()), internal_listing() as caller:
        assert ledger_bounds.is_own_read(caller, "list")


def test_reads_made_by_an_mcp_tool_call_are_rows(tmp_path: Path, cache: Path) -> None:
    from fastmcp import Client

    from athenaeum import pii
    from athenaeum.mcp_server import create_server

    config = {
        "storage": {
            "history": "none",
            "adapters": {
                "contacts": {
                    "backend": "files",
                    "surface_root": "excluded",
                    "sensitive": True,
                    "corpus_policy": dict(OFF),
                }
            },
            "mapping": {"pii": "contacts"},
        }
    }
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "raw").mkdir()
    (knowledge / "wiki" / "alex.md").write_text(
        "---\nuid: alex\nname: Alex Widget\ntype: person\n---\n\nNotes.\n"
    )
    records = pii.contacts_surface_root(unopened_store(knowledge), config)
    records.mkdir(parents=True)
    (records / "alex-contact.md").write_text(
        "---\nuid: alex\npii: true\nemails:\n  - alex@example.org\n---\n\nData.\n"
    )
    with access.authorizing():
        server = create_server(
            facade_for(knowledge, config),
            cache_dir=cache,
            config=config,
        )

    async def go() -> None:
        async with Client(server) as client:
            await client.call_tool("recall", {"query": "alex@example.org"})
            seen.append(len(_audit_rows(cache)))
            await client.call_tool("read_entity", {"entity_class": "pii", "uid": "alex"})

    seen: list[int] = []
    with acting_as(access.context.serve()):
        asyncio.run(go())
    assert ledger_bounds.pending() == 0
    assert seen[0], "recall read the sensitive surface"
    assert len(_audit_rows(cache)) > seen[0], "read_entity read it too, as rows"


_HANG = """
import os, signal, sys
from pathlib import Path
from athenaeum import access
from athenaeum.request_context import RequestContext, acting_as
from athenaeum.storage import local
from tests.test_access_ledger_bounds_4171 import _config, _row, _store

tmp, cache, where = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
store = _store(tmp, cache, _config())
librarian = RequestContext.system("librarian")

def handler(signum, frame):
    if where == "decision":
        access.run_log_report(cache_dir=cache)
    else:
        store._gate(librarian, "put", ["vault"])
    print("handled")
    sys.exit(124)

signal.signal(signal.SIGTERM, handler)
target = "access-decisions" if where == "decision" else "access-audit"
real = local.Ledger.append_line if where == "decision" else local.Ledger.append
fired = []

def interrupted(self, *a, **k):
    if target in str(self.path) and not fired:
        fired.append(1)
        os.kill(os.getpid(), signal.SIGTERM)
    return real(self, *a, **k)

setattr(local.Ledger, "append_line" if where == "decision" else "append", interrupted)
store._gate(librarian, "put", ["vault"])
"""


def _child(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    repo = Path(__file__).resolve().parents[1]
    env = child_environ(
        {**os.environ, "PYTHONPATH": os.pathsep.join([str(repo / "src"), str(repo)])}
    )
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=repo,
        env=child_environ(env),
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("where", ["decision", "audit"])
def test_a_signal_inside_an_append_does_not_deadlock_the_handler(
    tmp_path: Path, cache: Path, where: str
) -> None:
    done = _child(_HANG, str(tmp_path), str(cache), where)  # a hang trips the timeout
    assert done.returncode == 124, done.stderr
    assert "handled" in done.stdout
    assert verify_chain(cache_dir=cache).ok


_TERM = """
import os, signal, sys, time
from pathlib import Path
from athenaeum.request_context import RequestContext
from athenaeum.storage import flush_on_sigterm
from tests.test_access_ledger_bounds_4171 import _config, _store

store = _store(Path(sys.argv[1]), Path(sys.argv[2]), _config())
with flush_on_sigterm():
    for _ in range(4):
        store._gate(RequestContext.system("cli"), "read", ["vault"])
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(5)
"""


def test_a_plain_sigterm_writes_the_counts_and_still_kills(tmp_path: Path, cache: Path) -> None:
    done = _child(_TERM, str(tmp_path), str(cache))
    assert done.returncode == -signal.SIGTERM, done.stderr
    assert [r["count"] for r in _audit_rows(cache)] == [4]


def test_the_command_line_runs_with_counts_written_on_sigterm(
    monkeypatch: pytest.MonkeyPatch, cache: Path
) -> None:
    seen: list[Any] = []

    def look(*a: Any, **k: Any) -> int:
        seen.append(signal.getsignal(signal.SIGTERM))
        return 0

    from athenaeum import _cmd_access

    monkeypatch.setattr(_cmd_access, "cmd_access_log_verify", look)
    previous = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 0
        assert callable(seen[0])
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_a_half_written_archive_is_cleaned_up(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    stale = cache / "access-decision-archive" / ".main.000000000001.jsonl.gz.99.dead"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"partial")
    access.archive_due(cache_dir=cache, bounds=_archiving())
    assert not stale.exists() and list(stale.parent.glob("*.gz"))


def test_age_comes_from_the_rows_not_the_manifest(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 16, ROTATE)
    log = ledger_bounds.Segments(cache, "main")
    manifest = log.manifest()
    for entry in manifest["segments"]:
        entry["newest"] = "2000-01-01T00:00:00+00:00"
    log.save(manifest)
    bounds = ledger_bounds.Bounds(max_bytes=10**9, max_age_days=30, at_limit="drop")
    access.archive_due(cache_dir=cache, bounds=bounds)
    assert verify_chain(cache_dir=cache).start_seq == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"segments": [{"name": "../../x"}]},
        {"segments": [{}]},
        {"segments": "no"},
        {"archives": [{"name": "main.000000000001"}]},
        {"start": "no"},
    ],
)
def test_a_malformed_manifest_is_a_clean_failure(
    cache: Path, capsys: pytest.CaptureFixture[str], bad: dict[str, Any]
) -> None:
    _row(cache)
    _manifest_path(cache).write_text(json.dumps(bad))
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1
    assert "BROKEN" in capsys.readouterr().err


def test_absurd_bounds_keep_the_defaults() -> None:
    read = ledger_bounds.Bounds.from_config
    assert read({"access_ledgers": {"max_bytes": 1, "max_age_days": 1e-9}}) == (
        ledger_bounds.Bounds()
    )


# -- large ledgers are not archived inside a short call -------------------------


def _legacy(cache: Path) -> None:
    """A ledger as the previous writer left it, over the bounds of :func:`_tiny`."""
    for _ in range(20):
        _row(cache)
        ledger_bounds.append_audit(
            {"at": "2026-01-01T00:00:00+00:00", "n": 1, "pad": "x" * 400}, cache_dir=cache
        )


def _tiny() -> ledger_bounds.Bounds:
    return ledger_bounds.Bounds(max_bytes=4000, max_age_days=0)


def _no_compression(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    packed: list[int] = []
    monkeypatch.setattr(local.Ledger, "compress_to", lambda *a, **k: packed.append(1))
    return packed


def _gz(cache: Path) -> list[Path]:
    return sorted(cache.glob("access-*-archive/*.gz"))


def _append_both(cache: Path, bounds: ledger_bounds.Bounds) -> None:
    _row(cache, bounds)
    ledger_bounds.append_audit(
        {"at": "2026-01-01T00:00:00+00:00", "n": 2}, cache_dir=cache, bounds=bounds
    )


@pytest.mark.parametrize("where", ["hook", "listing inside a hook"])
def test_a_hook_rotates_but_never_archives(
    cache: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    _legacy(cache)
    packed = _no_compression(monkeypatch)
    with acting_as(access.context.hook()):
        if where == "hook":
            _append_both(cache, _tiny())
            _append_both(cache, _tiny())
        else:
            with internal_listing():
                _append_both(cache, _tiny())
                _append_both(cache, _tiny())
    assert packed == [] and _gz(cache) == []
    assert _closed(cache), "the file was still closed, which is only a rename"
    assert ledger_bounds._DEFERRED == {}
    assert verify_chain(cache_dir=cache).ok


def test_an_ordinary_append_leaves_a_large_segment_alone(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy(cache)
    monkeypatch.setattr(audit_mod, "INLINE_ARCHIVE_BYTES", 100)
    monkeypatch.setattr(ledger_bounds, "INLINE_ARCHIVE_BYTES", 100)
    packed = _no_compression(monkeypatch)
    with acting_as(access.context.cli()):
        _append_both(cache, _tiny())
        _append_both(cache, _tiny())
    assert packed == [] and verify_chain(cache_dir=cache).ok


def test_an_ordinary_append_still_archives_a_small_segment(cache: Path) -> None:
    _legacy(cache)
    with acting_as(access.context.cli()):
        _append_both(cache, _tiny())
    assert len(_gz(cache)) == 2 and verify_chain(cache_dir=cache).ok


def _cli_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    bounds = _tiny()
    monkeypatch.setattr(
        ledger_bounds.Bounds, "from_config", classmethod(lambda cls, config: bounds)
    )
    monkeypatch.setattr(audit_mod, "INLINE_ARCHIVE_BYTES", 100)
    return ["--path", str(tmp_path)]


def test_the_archive_command_archives_and_a_second_run_does_nothing(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _legacy(cache)
    before = (cache / "access-decisions" / "main.jsonl").read_bytes()
    args = ["access", "log", "archive", "--cache-dir", str(cache)]
    args += _cli_config(tmp_path, monkeypatch)
    assert main(args) == 0  # dry run
    out = capsys.readouterr().out
    assert "bytes to archive (too large for an ordinary append)" in out
    assert "Nothing was changed" in out and _gz(cache) == []
    assert (cache / "access-decisions" / "main.jsonl").read_bytes() == before

    assert main([*args, "--apply"]) == 0
    out = capsys.readouterr().out
    assert "decision log main: archive main." in out and "access audit ledger: archive" in out
    assert len(_gz(cache)) == 2
    assert verify_chain(cache_dir=cache).ok and verify_archives(cache_dir=cache).ok
    files = {p: p.read_bytes() for p in cache.rglob("*.gz")}
    assert main([*args, "--apply"]) == 0
    assert capsys.readouterr().out.count("nothing to archive") == 2
    assert {p: p.read_bytes() for p in cache.rglob("*.gz")} == files


def test_the_archive_command_refuses_an_unsealed_chain(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _legacy(cache)

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        for _ in range(2):
            with pytest.raises(access.AuditUnwritable):
                _row(cache, stands_unsealed=True)
    before = (cache / "access-decisions" / "main.jsonl").read_bytes()
    args = ["access", "log", "archive", "--apply", "--cache-dir", str(cache)]
    assert main(args + _cli_config(tmp_path, monkeypatch)) == 1
    assert "REFUSED: the log is not sealed; run `athenaeum access log reseal --apply`" in (
        capsys.readouterr().out
    )
    assert (cache / "access-decisions" / "main.jsonl").read_bytes() == before


def _librarian_ctx(cache: Path, seconds: float | None) -> Any:
    deadline = None if seconds is None else time.monotonic() + seconds
    return SimpleNamespace(
        dry_run=False, run_deadline=deadline, cache_dir=cache, config={}, run_profile=[]
    )


def test_the_librarian_archives_when_it_has_the_time_and_defers_when_not(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from athenaeum import librarian

    _legacy(cache)
    _cli_config(tmp_path, monkeypatch)
    short = _librarian_ctx(cache, 1.0)
    with caplog.at_level(logging.WARNING):
        librarian._run_access_archive(short)
    assert _gz(cache) == [] and "due and deferred" in caplog.text
    assert short.run_profile[0][2]["waiting"] == 2
    enough = _librarian_ctx(cache, 3600.0)
    librarian._run_access_archive(enough)
    assert len(_gz(cache)) == 2 and enough.run_profile[0][2]["archived_bytes"] > 0


def test_the_librarian_archives_after_the_spend_record_and_the_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import librarian
    from tests.test_librarian_run_phases import _make_ctx

    order: list[str] = []

    def note(name: str, value: Any = None) -> Any:
        def call(*a: Any, **k: Any) -> Any:
            order.append(name)
            return value

        return call

    monkeypatch.setattr(librarian.spend, "record_spend_per_knob_provider", note("spend", True))
    monkeypatch.setattr(librarian, "_maybe_push_after_run", note("push"))
    monkeypatch.setattr(librarian, "_run_access_archive", note("archive"))
    monkeypatch.setattr(librarian.RunContext, "emit_run_summary", note("summary"))
    ctx = _make_ctx(tmp_path, push_after_run=True, dry_run=False)
    ctx.usage.api_calls = 1
    librarian._run_finalize_phase(ctx)
    assert order == ["spend", "push", "archive", "summary"]

def test_doctor_and_verify_say_archiving_is_waiting(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _legacy(cache)
    extra = _cli_config(tmp_path, monkeypatch)
    result = doctor.check_access_ledgers(cache, {})
    assert result.status == "warn" and "too large for an ordinary append" in result.detail
    assert "athenaeum access log archive --apply" in result.detail
    assert main(["access", "log", "verify", "--cache-dir", str(cache), *extra]) == 0
    assert "athenaeum access log archive --apply" in capsys.readouterr().out


def test_doctor_and_verify_say_archiving_is_refused(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 40, _archiving())
    head = json.loads(_head_path(cache).read_text())
    head["start"] = [head["start"][0] + 2, "f" * 64]  # ahead of the manifest
    _head_path(cache).write_text(json.dumps(head))
    extra = _cli_config(tmp_path, monkeypatch)
    assert main(["access", "log", "verify", "--cache-dir", str(cache), *extra]) == 0
    assert "archiving is REFUSED: the head record and the manifest disagree" in (
        capsys.readouterr().out
    )
    result = doctor.check_access_ledgers(cache, {})
    assert result.status == "warn" and "REFUSED" in result.detail


_RETURNS = """
import os, signal, sys
from pathlib import Path
from athenaeum.request_context import RequestContext
from athenaeum.storage import local
from tests.test_access_ledger_bounds_4171 import _config, _store

tmp, cache, where = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
store = _store(tmp, cache, _config({"own_reads": "rows"}))
librarian = RequestContext.system("librarian")

def handler(signum, frame):
    store._gate(librarian, "put", ["vault"])  # and return: the append goes on
    print("handled")

signal.signal(signal.SIGTERM, handler)
target = "access-decisions" if where == "decision" else "access-audit"
method = "append_line" if where == "decision" else "append"
real = getattr(local.Ledger, method)
fired = []

def interrupted(self, *a, **k):
    if target in str(self.path) and not fired:
        fired.append(1)
        os.kill(os.getpid(), signal.SIGTERM)
    return real(self, *a, **k)

setattr(local.Ledger, method, interrupted)
store._gate(librarian, "put", ["vault"])
print("finished")
"""


def test_a_handler_that_returns_cannot_fork_the_decision_chain(
    tmp_path: Path, cache: Path
) -> None:
    done = _child(_RETURNS, str(tmp_path), str(cache), "decision")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["handled", "finished"]
    assert verify_chain(cache_dir=cache).ok
    assert [r["seq"] for r in _decisions(cache)] == [1]  # the nested one was refused


def test_a_handlers_audit_row_inside_an_interrupted_audit_append_is_kept(
    tmp_path: Path, cache: Path
) -> None:
    done = _child(_RETURNS, str(tmp_path), str(cache), "audit")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["handled", "finished"]
    assert [r["op"] for r in _audit_rows(cache)] == ["put", "put"]


def test_the_protected_ledger_paths_never_refuse(tmp_path: Path) -> None:
    """A cache folder inside a store location: asking which files to protect answers."""
    store = open_store({"storage": {"history": "none"}}, tmp_path, create=True)
    inside = tmp_path / "wiki" / "cache"
    for chain in (None, "main"):
        assert ledger_bounds.Segments(inside, chain).paths() == []
    del store


def test_protected_paths_survive_a_cache_inside_a_store_and_a_bad_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "wiki" / "cache"
    _rotating(monkeypatch)
    _segmented(cache, 30, _archiving())
    _rotating(monkeypatch, 300)
    for n in range(60):
        ledger_bounds.append_audit(
            {"at": "2026-01-01T00:00:00+00:00", "n": n},
            cache_dir=cache,
            bounds=ledger_bounds.Bounds(max_bytes=1000, max_age_days=0),
        )
    store = open_store({"storage": {"history": "none"}}, tmp_path, create=True)
    for chain in (None, "main"):
        prefix = "access-audit" if chain is None else "access-decision"
        expected = set((cache / f"{prefix}-segments").iterdir())
        expected |= set((cache / f"{prefix}-archive").iterdir())
        assert expected
        log = ledger_bounds.Segments(cache, chain)
        assert expected <= set(log.paths())
        manifest = (
            cache / "access-audit.manifest.json"
            if chain is None
            else _manifest_path(cache)
        )
        manifest.write_text("{nope")
        ledger_bounds._PATHS.clear()
        assert expected <= set(log.paths())
    del store


def test_a_segment_closed_after_the_first_listing_is_protected(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rotating(monkeypatch)
    _segmented(cache, 6, ROTATE)
    log = ledger_bounds.Segments(cache, "main")
    first = set(log.paths())
    _segmented(cache, 8, ROTATE)
    segments = set((cache / "access-decision-segments").iterdir())
    assert segments - first, "a rotation made a new segment after the first listing"
    assert segments <= set(log.paths())


def test_doctor_warns_when_archiving_is_stuck_under_the_size_bound(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _legacy(cache)
    bounds = ledger_bounds.Bounds(max_bytes=4000, max_age_days=0)
    monkeypatch.setattr(
        ledger_bounds.Bounds, "from_config", classmethod(lambda cls, config: bounds)
    )
    monkeypatch.setattr(audit_mod, "INLINE_ARCHIVE_BYTES", 100)
    # no ledger counts as over its bound, so only the stuck archive can warn
    monkeypatch.setattr(ledger_bounds.Segments, "live_bytes", lambda self: 0)
    monkeypatch.setattr(ledger_bounds.Segments, "due", lambda self, b: [("x", 200)])
    result = doctor.check_access_ledgers(cache, {})
    assert result.status == "warn" and "too large for an ordinary append" in result.detail


def test_the_settings_block_is_a_known_config_section() -> None:
    from athenaeum.config_core import find_unknown_config_keys

    assert find_unknown_config_keys({"access_ledgers": {"at_limit": "drop"}}) == []
