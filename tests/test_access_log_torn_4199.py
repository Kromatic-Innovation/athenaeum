# SPDX-License-Identifier: Apache-2.0
"""A cut-off write to the decision log is contained and repairable (athenaeum#4199).

Every log here is built with the real writer in a temporary directory and then cut
the way an interrupted write cuts it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from athenaeum.access import (
    AccessContext,
    AuditUnsealed,
    AuditUnwritable,
    Channel,
    IdentityProof,
    PrincipalKind,
    Reason,
    Right,
    append_decision,
    compile_policy,
    log_status,
    reseal_chain,
    verify_chain,
    xqueue,
)
from athenaeum.access import audit as audit_mod
from athenaeum.access import authorization as authz
from athenaeum.cli import main
from athenaeum.doctor import check_access_log
from athenaeum.request_context import RequestContext
from athenaeum.storage import DEFAULT_ADAPTER_NAME, local
from athenaeum.storage.ledger_bounds import Bounds, Segments

FRAGMENT = b'{"act_authorship":null,"channel":"cli","princ'


@pytest.fixture
def cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("torn-cache")


def _row(cache: Path, **over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "right": Right.WRITE,
        "outcome": "granted",
        "reason": Reason.GRANTED,
        "principal": "person:alice",
        "kind": "person",
        "resource": "people/page",
        "channel": "cli",
    }
    fields.update(over)
    return append_decision(cache_dir=cache, **fields)


def _file(cache: Path) -> Path:
    return cache / "access-decisions" / "main.jsonl"


def _rows(cache: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in _file(cache).read_bytes().splitlines()]


def _head_seq(cache: Path) -> int:
    stored = local.state("access_decision_head", cache_dir=cache, key="main").get()
    assert stored is not None
    return stored.value["seq"]


def _line(cache: Path, index: int) -> bytes:
    return _file(cache).read_bytes().split(b"\n")[index]


def _tear(cache: Path, tail: bytes = FRAGMENT, rows: int = 2) -> bytes:
    """*rows* sealed rows, then *tail* with no newline; returns the file."""
    for _ in range(rows):
        _row(cache)
    _file(cache).parent.mkdir(parents=True, exist_ok=True)
    with _file(cache).open("ab") as fh:
        fh.write(tail)
    return _file(cache).read_bytes()


def _removed(cache: Path) -> list[bytes]:
    return [p.read_bytes() for p in (cache / "access-decisions").glob("*.removed")]


def _join(cache: Path, fragment: bytes = FRAGMENT) -> None:
    """What the older writer left: the next row on the fragment's line, sealed."""
    _row(cache)
    _row(cache)
    row = _row(cache)
    lines = _file(cache).read_bytes().split(b"\n")[:-2]
    _file(cache).write_bytes(
        b"\n".join(lines) + b"\n" + fragment + audit_mod._canonical(row).encode() + b"\n"
    )


def _record_past(cache: Path, **over: Any) -> dict[str, Any]:
    """One append to a torn log: the row is written and said to be unsealed."""
    with pytest.raises(AuditUnsealed, match="access log reseal") as info:
        _row(cache, **over)
    return info.value.row


def test_recording_goes_on_on_a_new_line_and_nothing_is_sealed(cache: Path) -> None:
    before = _tear(cache)
    for seq in (3, 4, 5):
        assert _record_past(cache)["seq"] == seq
    assert _file(cache).read_bytes().startswith(before + b"\n")
    assert _head_seq(cache) == 2
    status = log_status(cache_dir=cache)
    assert (status.state, status.torn, status.unsealed) == ("unsealed", True, 3)
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.torn and (result.sealed, result.unsealed) == (2, 3)
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 3


def test_every_later_row_is_kept_by_the_repair(cache: Path) -> None:
    _tear(cache)
    written = [_record_past(cache) for _ in range(3)]
    dry = reseal_chain(cache_dir=cache)
    assert (dry.rows, dry.first_seq, dry.last_seq) == (3, 3, 5)
    assert dry.first is not None and dry.first["seq"] == 3
    done = reseal_chain(cache_dir=cache, apply=True)
    assert done.ok and done.applied and done.rows == 4
    rows = _rows(cache)
    assert rows[2:5] == written
    assert [r["resource"] for r in rows[5:]] == ["access-log:repair", "access-log:reseal"]
    result = verify_chain(cache_dir=cache)
    assert result.ok and not result.torn and result.unsealed == 0 and _head_seq(cache) == 7
    assert _row(cache)["seq"] == 8


def test_two_cut_off_writes_are_both_removed(cache: Path) -> None:
    _tear(cache)
    _record_past(cache)
    with _file(cache).open("ab") as fh:
        fh.write(b"{")
    _record_past(cache)
    assert reseal_chain(cache_dir=cache, apply=True).torn_bytes == len(FRAGMENT) + 1
    assert _removed(cache) == [FRAGMENT + b"{"] and verify_chain(cache_dir=cache).ok


def test_a_complete_row_without_its_newline_is_kept(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    _file(cache).write_bytes(_file(cache).read_bytes()[:-1])
    assert log_status(cache_dir=cache).state == "sealed"
    _row(cache)
    _row(cache)
    assert [r["seq"] for r in _rows(cache)] == [1, 2, 3, 4]
    assert verify_chain(cache_dir=cache).ok


def test_a_dry_run_changes_nothing(cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = _tear(cache)
    assert main(["access", "log", "reseal", "--cache-dir", str(cache)]) == 0
    out = capsys.readouterr().out
    assert f"would remove {len(FRAGMENT)} byte(s)" in out and "--apply" in out
    assert _file(cache).read_bytes() == before and not _removed(cache)


@pytest.mark.parametrize(
    "tail", [FRAGMENT, b"{", b'{"act_au', b"\x00" * 8], ids=["half", "brace", "short", "nul"]
)
def test_the_repair_keeps_the_bytes_and_records_itself(cache: Path, tail: bytes) -> None:
    before = _tear(cache, tail)
    assert main(["access", "log", "reseal", "--apply", "--cache-dir", str(cache)]) == 0
    assert _removed(cache) == [tail]
    assert _file(cache).read_bytes().startswith(before[: -len(tail)])
    marker, sealing = _rows(cache)[-2:]
    assert marker["resource"] == "access-log:repair"
    assert marker["reason_ref"] == f"repair/bytes:{len(tail)}"
    assert marker["store_id"] == f"removed:sha256:{hashlib.sha256(tail).hexdigest()}"
    assert marker["outcome"] is None and sealing["resource"] == "access-log:reseal"
    assert _head_seq(cache) == 4 and _row(cache)["seq"] == 5
    result = verify_chain(cache_dir=cache)
    assert result.ok and (result.rows, result.unsealed) == (5, 0)


@pytest.mark.parametrize("after", [0, 2], ids=["last-line", "rows-after"])
def test_the_line_the_older_writer_joined_is_split(cache: Path, after: int) -> None:
    _join(cache)
    joined = _line(cache, 2)[len(FRAGMENT) :]
    written = [_record_past(cache) for _ in range(after)]
    done = reseal_chain(cache_dir=cache, apply=True)
    assert done.ok and done.applied and done.torn_bytes == len(FRAGMENT)
    assert _line(cache, 2) == joined and _removed(cache) == [FRAGMENT]
    assert _rows(cache)[3 : 3 + after] == written
    assert _row(cache)["seq"] == 6 + after and verify_chain(cache_dir=cache).ok


def test_two_complete_rows_on_one_line_are_split_and_nothing_is_removed(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    first, second, third = _file(cache).read_bytes().split(b"\n")[:3]
    _file(cache).write_bytes(first + b"\n" + second + third + b"\n")
    done = reseal_chain(cache_dir=cache, apply=True)
    assert done.ok and done.torn_bytes == 0 and done.saved_to is None and not _removed(cache)
    assert _rows(cache)[2]["seq"] == 3 and verify_chain(cache_dir=cache).ok


def test_a_fragment_after_a_row_that_lacks_its_newline_keeps_the_row(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    _file(cache).write_bytes(_file(cache).read_bytes()[:-1] + FRAGMENT)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert [r["seq"] for r in _rows(cache)] == [1, 2, 3, 4]
    assert _removed(cache) == [FRAGMENT] and verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("appends", [0, 2])
def test_a_first_append_that_was_cut_off_is_repaired(cache: Path, appends: int) -> None:
    _tear(cache, rows=0)
    for _ in range(appends):
        _record_past(cache)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _row(cache)["seq"] == appends + 3 and verify_chain(cache_dir=cache).ok


def test_a_complete_row_that_does_not_chain_is_not_removed(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    row = json.loads(_line(cache, 1))
    row.update(seq=3, prev="1" * 64)
    before = _tear(cache, FRAGMENT + audit_mod._canonical(row).encode() + b"\n", rows=0)
    done = reseal_chain(cache_dir=cache, apply=True)
    assert not done.ok and "does not chain" in str(done.problem)
    assert _file(cache).read_bytes() == before and not _removed(cache)


def test_a_complete_object_that_is_no_row_is_not_removed(cache: Path) -> None:
    before = _tear(cache, b'{"a":1}' + FRAGMENT)
    assert not reseal_chain(cache_dir=cache, apply=True).ok
    assert _file(cache).read_bytes() == before


@pytest.mark.parametrize("joined", [False, True], ids=["own-line", "joined"])
def test_the_pair_log_reader_passes_a_torn_line(cache: Path, joined: bool) -> None:
    policy = compile_policy(
        {
            "version": 2,
            "operator": "owner",
            "stores": {
                name: {"location": f"{name}-adapter", "scope": "shared"} for name in ("a", "b")
            },
            "roles": {"all": ["read", "write"]},
            "grants": [{"to": "person:ada", "role": "all", "on": ["a", "b"]}],
            "detector": {"read": True},
        }
    )
    pair = xqueue.enqueue(policy, ("a", "page-1"), ("b", "page-2"), cache_dir=cache)
    assert pair is not None
    ada = AccessContext(
        policy=policy,
        principal_id="person:ada",
        kind=PrincipalKind.PERSON,
        known=True,
        active=True,
        channel=Channel.CLI,
        proof=IdentityProof.LOCAL_ACCOUNT,
    )
    xqueue.read_pair_log(ada, pair, cache_dir=cache)
    log = local.ledger("access_decision_log", cache_dir=cache, key=pair).path
    lines = log.read_bytes().split(b"\n")
    lines[:1] = [FRAGMENT + lines[0]] if joined else [FRAGMENT, lines[0]]  # before row 2
    log.write_bytes(b"\n".join(lines))
    rows = xqueue.read_pair_log(ada, pair, cache_dir=cache)
    assert [r["seq"] for r in rows] == [1, 2, 3]


def test_a_repair_does_not_stand_in_for_a_missing_head_record(cache: Path) -> None:
    before = _tear(cache)
    (cache / "access-decisions" / "main.head.json").unlink()
    done = reseal_chain(cache_dir=cache, apply=True)
    assert not done.ok and done.problem == "the head record is missing"
    assert _file(cache).read_bytes() == before


@pytest.mark.parametrize("rotated", [False, True], ids=["one-file", "rotated"])
def test_a_torn_sealed_row_is_refused_and_says_what_to_do(cache: Path, rotated: bool) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive") if rotated else None
    for _ in range(3):
        _row(cache, bounds=bounds)
    log = Segments(cache, "main")
    if rotated:
        while not log.manifest()["archives"] or not log.active().size():
            _row(cache, bounds=bounds)
    sealed = _head_seq(cache)
    last = _file(cache).read_bytes().splitlines()[-1]
    _file(cache).write_bytes(_file(cache).read_bytes()[: -len(last) - 1] + last[:40])
    before = _file(cache).read_bytes()
    with pytest.raises(AuditUnwritable, match="access log reseal"):
        _row(cache)
    assert "access log reseal" in str(verify_chain(cache_dir=cache).problem)
    assert "access log reseal" in check_access_log(cache).detail
    done = reseal_chain(cache_dir=cache, apply=True)
    assert not done.ok and "aside by hand" in str(done.problem)
    assert _file(cache).read_bytes() == before and _head_seq(cache) == sealed
    # what the message says to do works: the next append starts a new chain
    for path in list(_file(cache).parent.glob("main*")):
        path.rename(path.with_name(f"old-{path.name}"))
    assert _row(cache)["seq"] == 1 and verify_chain(cache_dir=cache).ok


def test_unsealed_rows_and_a_torn_line_are_both_dealt_with(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(cache)
    with monkeypatch.context() as m:
        m.setattr(audit_mod, "_save_head", lambda *a, **k: (_ for _ in ()).throw(OSError("x")))
        for _ in range(2):
            with pytest.raises(AuditUnwritable):
                _row(cache)
    with _file(cache).open("ab") as fh:
        fh.write(FRAGMENT)
    dry = reseal_chain(cache_dir=cache)
    assert dry.ok and dry.torn and (dry.rows, dry.first_seq, dry.last_seq) == (2, 2, 3)
    assert dry.first is not None and dry.first["seq"] == 2
    assert dry.last is not None and dry.last["principal"] == "person:alice"
    done = reseal_chain(cache_dir=cache, apply=True)
    assert done.applied and done.torn_bytes == len(FRAGMENT) and done.rows == 3
    assert [r["resource"] for r in _rows(cache)[-2:]] == ["access-log:repair", "access-log:reseal"]
    assert verify_chain(cache_dir=cache).ok and _head_seq(cache) == 5


@pytest.mark.parametrize("rows", [2, 0], ids=["sealed-rows", "first-ever"])
@pytest.mark.parametrize("step", ["side file", "log", "head"])
def test_a_stop_at_each_step_of_the_repair_is_safe(
    cache: Path, monkeypatch: pytest.MonkeyPatch, step: str, rows: int
) -> None:
    before = _tear(cache, rows=rows)
    real_save = audit_mod._save_head
    real = local.Ledger.rewrite

    def stop(*_a: Any, **_k: Any) -> None:
        raise OSError("stopped")

    with monkeypatch.context() as m:
        if step == "head":  # the save that seals, after the log was replaced
            m.setattr(
                audit_mod,
                "_save_head",
                lambda chain, where, row, **k: (
                    stop()
                    if row.get("resource") == "access-log:reseal"
                    else real_save(chain, where, row, **k)
                ),
            )
        else:
            suffix = ".removed" if step == "side file" else ".jsonl"
            m.setattr(
                local.Ledger,
                "rewrite",
                lambda led, data, **k: (
                    stop() if led.path.suffix == suffix else real(led, data, **k)
                ),
            )
        with pytest.raises(AuditUnwritable):
            reseal_chain(cache_dir=cache, apply=True)
    if step != "head":
        assert _file(cache).read_bytes() == before
    elif rows:
        assert _head_seq(cache) == rows
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _removed(cache) == [FRAGMENT]
    _row(cache)
    result = verify_chain(cache_dir=cache)
    assert result.ok and not result.torn and result.unsealed == 0


def test_a_reader_holding_the_old_file_reads_it_whole(cache: Path) -> None:
    before = _tear(cache)
    lines = local.ledger("access_decision_log", cache_dir=cache, key="main").snapshot_lines()
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert b"\n".join(lines) == before


def test_verify_in_another_process_after_a_repair(cache: Path) -> None:
    _tear(cache)
    command = [sys.executable, "-m", "athenaeum.cli", "access", "log", "verify"]
    command += ["--cache-dir", str(cache)]
    env = dict(os.environ)
    assert subprocess.run(command, env=env, capture_output=True).returncode == 3
    assert reseal_chain(cache_dir=cache, apply=True).applied
    done = subprocess.run(command, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_another_process_appends_and_verifies_while_the_repair_runs(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tear(cache)
    script = (
        "import sys\n"
        "from athenaeum.access import append_decision, verify_chain\n"
        "print('ready', flush=True)\n"
        "if sys.argv[2] == 'append':\n"
        "    append_decision(cache_dir=sys.argv[1], right='write', outcome='granted',"
        " reason='granted', principal='person:bob', kind='person', resource='p/x',"
        " channel='cli')\n"
        "else:\n"
        "    assert verify_chain(cache_dir=sys.argv[1]).ok\n"
    )
    real = local.Ledger.rewrite
    others: list[subprocess.Popen[str]] = []

    def rewrite(led: Any, data: bytes, **kw: Any) -> None:
        if led.path.suffix == ".jsonl":
            for what in ("append", "verify"):
                command = [sys.executable, "-c", script, str(cache), what]
                other = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
                assert other.stdout is not None and other.stdout.readline() == "ready\n"
                others.append(other)
            time.sleep(0.5)
            assert [other.poll() for other in others] == [None, None]  # both wait
        real(led, data, **kw)

    monkeypatch.setattr(local.Ledger, "rewrite", rewrite)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    for other in others:
        _, errors = other.communicate(timeout=60)
        assert other.returncode == 0, errors
    assert _rows(cache)[-1]["principal"] == "person:bob"
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.unsealed <= 1


def test_a_torn_log_is_not_rotated_or_archived(cache: Path) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    _tear(cache)
    for _ in range(2):
        _record_past(cache, bounds=bounds)
    audit_mod.run_archive(cache_dir=cache, bounds=bounds)
    log = Segments(cache, "main")
    assert log.closed() == [] and log.manifest()["archives"] == []
    assert reseal_chain(cache_dir=cache, apply=True).applied
    _row(cache, bounds=bounds)
    # rows 1-6 (two sealed, two unsealed, repair, re-seal) are closed and then archived
    assert log.closed() == []
    assert [(a["first_seq"], a["last_seq"]) for a in log.manifest()["archives"]] == [(1, 6)]
    assert verify_chain(cache_dir=cache).ok


def test_a_fragment_alone_in_a_just_rotated_log(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    log = Segments(cache, "main")
    rows = _rows(cache)
    log.rotate(
        {
            "name": log.name(1),
            "first_seq": 1,
            "start_hash": rows[0]["prev"],
            "last_seq": 2,
            "last_hash": audit_mod._hash(rows[1]),
            "newest": rows[1]["ts"],
        }
    )
    _tear(cache, rows=0)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert [r["seq"] for r in _rows(cache)] == [3, 4] and verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("cut", [True, False], ids=["fragment", "only-no-newline"])
def test_a_closed_segment_that_ends_in_a_fragment_is_information(
    cache: Path, capsys: pytest.CaptureFixture[str], cut: bool
) -> None:
    for _ in range(2):
        _row(cache)
    rows = _rows(cache)
    log = Segments(cache, "main")
    log.rotate(
        {
            "name": log.name(1),
            "first_seq": 1,
            "start_hash": rows[0]["prev"],
            "last_seq": 2,
            "last_hash": audit_mod._hash(rows[1]),
            "newest": rows[1]["ts"],
        }
    )
    segment = log.closed()[0][1].path
    segment.write_bytes(segment.read_bytes() + FRAGMENT if cut else segment.read_bytes()[:-1])
    before = segment.read_bytes()
    _row(cache)
    for action in (["reseal", "--apply"], ["verify"]):
        assert main(["access", "log", *action, "--cache-dir", str(cache)]) == 0
        assert capsys.readouterr().out.count(f"segment {log.name(1)} holds") == int(cut)
    assert segment.read_bytes() == before


def test_doctor_names_a_torn_line(cache: Path) -> None:
    _tear(cache)
    result = check_access_log(cache)
    assert result.status == "warn" and "torn line" in result.detail
    assert "athenaeum access log reseal --apply" in str(result.fix)


def test_doctor_names_a_joined_line(cache: Path) -> None:
    _join(cache)
    assert "torn line" in check_access_log(cache).detail


@pytest.mark.parametrize("multi", [False, True], ids=["single-user", "multi-user"])
def test_callers_are_treated_as_on_any_unsealed_log(
    cache: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, multi: bool
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    access = {
        "version": 2,
        "operator": "owner",
        "stores": {"main": {"location": DEFAULT_ADAPTER_NAME, "scope": "shared"}},
        "roles": {"all": ["read", "compile"]},
        "grants": [
            {"to": "owner", "role": "all", "on": "main"},
            {"to": "anyone", "rights": ["read"], "on": "main"},
        ],
    }
    gate = authz.authorizer({"access": access} if multi else {}, root, cache_dir=cache)
    _tear(cache)
    with caplog.at_level(logging.WARNING, logger=authz.__name__):
        for _ in range(2):
            owner = gate.check(RequestContext.system("cli"), "put", DEFAULT_ADAPTER_NAME)
            assert owner.allowed
    assert len(caplog.records) == 1 and "access log reseal" in caplog.records[0].getMessage()
    assert len(_file(cache).read_bytes().splitlines()) == 5
    if multi:
        other = gate.check(RequestContext.system("serve"), "read", DEFAULT_ADAPTER_NAME)
        assert not other.allowed and other.reason == "audit-unwritable"
        last = json.loads(_file(cache).read_bytes().splitlines()[-1])
        assert (last["outcome"], last["reason"]) == ("denied", "audit-unwritable")


@pytest.mark.parametrize("name", ["spend_ledger", "audit_log"])
def test_another_ledger_starts_a_new_line_after_a_fragment(tmp_path: Path, name: str) -> None:
    path = tmp_path / "ledger.jsonl"
    path.write_bytes(b'{"a": 1}\n{"b": ')
    local.ledger(name, override=path).append_line('{"c": 3}\n')
    assert local.ledger(name, override=path).read(tolerant=True) == [{"a": 1}, {"c": 3}]


def test_a_joined_line_with_rows_after_it_is_not_repaired(cache: Path) -> None:
    """The head record was not saved after the join, so the next row took its seq."""
    _join(cache)
    lines = _file(cache).read_bytes().split(b"\n")
    again = json.loads(lines[2][len(FRAGMENT) :])
    again["resource"] = "people/other"
    lines[3:3] = [audit_mod._canonical(again).encode()]
    _file(cache).write_bytes(b"\n".join(lines))
    before = _file(cache).read_bytes()
    assert not reseal_chain(cache_dir=cache, apply=True).ok
    assert _file(cache).read_bytes() == before and not _removed(cache)
