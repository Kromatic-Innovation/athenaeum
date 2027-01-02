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

from athenaeum import access, claude_code_lifecycle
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
from tests.environ_support import child_environ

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


def test_an_object_with_no_seq_is_removed_with_the_fragment(cache: Path) -> None:
    _tear(cache, b'{"a":1}' + FRAGMENT)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _removed(cache) == [b'{"a":1}' + FRAGMENT]
    assert [r["seq"] for r in _rows(cache)] == [1, 2, 3, 4] and verify_chain(cache_dir=cache).ok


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
    env = child_environ(os.environ)
    refused = subprocess.run(command, env=child_environ(env), capture_output=True)
    assert refused.returncode == 3
    assert reseal_chain(cache_dir=cache, apply=True).applied
    done = subprocess.run(command, env=child_environ(env), capture_output=True, text=True)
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


# -- where the torn line is decides what may be done with it ---------------------------


def _put(cache: Path, lines: list[bytes], tail: bytes = b"") -> bytes:
    """Replace the active file with *lines*, each ended, then *tail*."""
    _file(cache).write_bytes(b"".join(line + b"\n" for line in lines) + tail)
    return _file(cache).read_bytes()


def _lines(cache: Path) -> list[bytes]:
    return _file(cache).read_bytes().splitlines()


def _verbs(cache: Path, *action: str) -> int:
    return main(["access", "log", *action, "--cache-dir", str(cache)])


def _assert_broken(cache: Path) -> None:
    assert not verify_chain(cache_dir=cache).ok
    assert log_status(cache_dir=cache).state == "broken"
    assert check_access_log(cache).status == "fail"
    assert _verbs(cache, "verify") == 1
    assert _verbs(cache, "export-head") == 1


def _assert_reseal_refused(cache: Path, before: bytes) -> None:
    head = _head_seq(cache)
    for apply in (False, True):
        assert not reseal_chain(cache_dir=cache, apply=apply).ok
    assert _file(cache).read_bytes() == before and _head_seq(cache) == head
    assert _removed(cache) == []


@pytest.mark.parametrize(
    "damage",
    ["one-cut", "three-cut", "one-gone-and-a-tail", "first-cut"],
)
def test_a_reseal_never_takes_a_row_out_of_the_sealed_part(cache: Path, damage: str) -> None:
    for _ in range(10):
        _row(cache)
    lines = _lines(cache)
    tail = b""
    if damage == "one-cut":
        lines[3] = lines[3][:-1]
    elif damage == "three-cut":
        lines[3:6] = [line[:-1] for line in lines[3:6]]
    elif damage == "first-cut":
        lines[0] = lines[0][:-1]
    else:
        del lines[3]
        tail = FRAGMENT
    before = _put(cache, lines, tail)
    _assert_reseal_refused(cache, before)


STRAY = {
    "garbage": b"garbage",
    "number": b"123\n",
    "object": b"{}",
    "space": b" ",
    "crlf": b"\r\n",
    "nuls-then-a-row-end": b'\x00\x00\x00ed"}',
}


@pytest.mark.parametrize("tail", STRAY.values(), ids=STRAY)
def test_a_stray_line_stops_no_append_and_is_never_sealed_past(cache: Path, tail: bytes) -> None:
    before = _tear(cache, tail)
    for seq in (3, 4, 5):
        assert _record_past(cache)["seq"] == seq
        assert log_status(cache_dir=cache).state == "unsealed"
    assert log_status(cache_dir=cache, use_cursor=False).state == "unsealed"
    assert _file(cache).read_bytes().startswith(before) and _head_seq(cache) == 2
    remote = _record_past(cache, channel="http", principal="person:bob")
    assert (remote["outcome"], remote["reason"]) == ("denied", "audit-unwritable")
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 3 and "neither a row nor" in str(result.problem)
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1
    assert "not a row" in check_access_log(cache).detail
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _removed(cache) and _row(cache)["seq"] == 9  # two rows record the repair
    assert verify_chain(cache_dir=cache).ok and not verify_chain(cache_dir=cache).torn


def test_a_row_with_a_stray_carriage_return_is_not_sealed_past(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    _file(cache).write_bytes(_file(cache).read_bytes()[:-1] + b"\r\n")
    assert _record_past(cache)["seq"] == 3 and _head_seq(cache) == 2


@pytest.mark.parametrize("tail", [b'{"act_a\x00\x00', b"\x00\x00\x00", b'{"a\x00'])
def test_a_short_fragment_padded_with_nuls_is_a_torn_line(cache: Path, tail: bytes) -> None:
    _tear(cache, tail)
    assert _record_past(cache)["seq"] == 3
    assert _record_past(cache)["seq"] == 4 and _head_seq(cache) == 2
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok


def _refuse_write(*args: Any, **kwargs: Any) -> None:
    raise OSError("read-only")


def test_a_head_record_that_cannot_be_written_still_gets_the_row(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tear(cache)
    with monkeypatch.context() as m:
        m.setattr(audit_mod, "_mark_torn", _refuse_write)
        m.setattr(audit_mod, "_save_head", _refuse_write)
        for seq in (3, 4, 5):
            with pytest.raises(AuditUnsealed) as info:
                _row(cache)
            assert info.value.row["seq"] == seq
    assert _head_seq(cache) == 2
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("unnoted", [1, 2])
def test_an_unnoted_fragment_is_never_sealed_past(
    cache: Path, monkeypatch: pytest.MonkeyPatch, unnoted: int
) -> None:
    """The row went in, the note did not; the head record can be written again."""
    _tear(cache)
    with monkeypatch.context() as m:
        m.setattr(audit_mod, "_mark_torn", _refuse_write)
        m.setattr(audit_mod, "_save_head", _refuse_write)
        for _ in range(unnoted):
            _record_past(cache)
    with pytest.raises(AuditUnsealed):
        _row(cache)
    assert _head_seq(cache) == 2


def test_the_head_record_notes_the_torn_line_before_the_row_is_written(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tear(cache)
    noted: list[bool] = []

    def stopped(*args: Any, **kwargs: Any) -> None:
        noted.append(audit_mod._head_torn("main", cache))
        raise OSError("stopped")

    monkeypatch.setattr(local.Ledger, "append_line", stopped)
    with pytest.raises(AuditUnwritable):
        _row(cache)
    assert noted == [True]


# -- a torn line among sealed rows -----------------------------------------------------


def _older_writer(cache: Path) -> None:
    """A fragment with sealed rows on both sides and no note on the head record."""
    for _ in range(4):
        _row(cache)
    lines = _lines(cache)
    _put(cache, [*lines[:2], FRAGMENT, *lines[2:]])
    assert not audit_mod._head_torn("main", cache)


def test_a_torn_line_among_sealed_rows_is_broken_until_repaired(cache: Path) -> None:
    _older_writer(cache)
    _assert_broken(cache)
    assert "reseal" in str(verify_chain(cache_dir=cache).problem)
    assert verify_chain(cache_dir=cache).problem == log_status(cache_dir=cache).problem
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok and log_status(cache_dir=cache).state == "sealed"


def test_a_file_with_a_torn_line_among_its_rows_is_not_rotated(cache: Path) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    _older_writer(cache)
    for _ in range(2):
        _row(cache, bounds=bounds)
    assert Segments(cache, "main").closed() == []
    assert reseal_chain(cache_dir=cache, apply=True).applied
    _row(cache, bounds=bounds)
    log = Segments(cache, "main")
    assert len(log.closed()) + len(log.manifest()["archives"]) == 1
    assert verify_chain(cache_dir=cache).ok


def _close(cache: Path) -> tuple[Segments, list[dict[str, Any]]]:
    """Rotate the rows written so far into a segment."""
    log = Segments(cache, "main")
    rows = _rows(cache)
    log.rotate(
        {
            "name": log.name(1),
            "first_seq": 1,
            "start_hash": rows[0]["prev"],
            "last_seq": rows[-1]["seq"],
            "last_hash": audit_mod._hash(rows[-1]),
            "newest": rows[-1]["ts"],
        }
    )
    return log, rows


@pytest.mark.parametrize("where", ["middle", "twice-at-the-end", "joined"])
def test_a_closed_segment_tolerates_a_fragment_only_as_its_last_line(
    cache: Path, capsys: pytest.CaptureFixture[str], where: str
) -> None:
    for _ in range(3):
        _row(cache)
    log, _ = _close(cache)
    segment = log.closed()[0][1].path
    first, second, third = segment.read_bytes().splitlines()
    lines = {
        "middle": [first, FRAGMENT, second, third],
        "twice-at-the-end": [first, second, third, FRAGMENT, FRAGMENT],
        "joined": [first, FRAGMENT + second, third],
    }[where]
    segment.write_bytes(b"".join(line + b"\n" for line in lines))
    _row(cache)
    _assert_broken(cache)
    capsys.readouterr()
    assert _verbs(cache, "reseal", "--apply") == 0
    out = capsys.readouterr().out
    assert f"segment {log.name(1)} is BROKEN" in out and "rows chain" not in out


def test_a_fragment_closing_the_segment_and_one_alone_after_it_are_repaired(
    cache: Path,
) -> None:
    for _ in range(2):
        _row(cache)
    log, rows = _close(cache)
    segment = log.closed()[0][1].path
    segment.write_bytes(segment.read_bytes() + FRAGMENT)
    audit_mod._save_head("main", cache, rows[-1])
    _tear(cache, rows=0)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert [r["seq"] for r in _rows(cache)] == [3, 4] and verify_chain(cache_dir=cache).ok


# -- the other readers -----------------------------------------------------------------


@pytest.mark.parametrize("line", [b"garbage", b"123", b"{}"])
def test_the_pair_log_reader_refuses_a_line_that_is_not_a_row(cache: Path, line: bytes) -> None:
    _row(cache)
    with _file(cache).open("ab") as fh:
        fh.write(line + b"\n")
    with pytest.raises(ValueError, match="is not a row"):
        audit_mod.read_rows("main", cache_dir=cache)


def test_noting_a_torn_line_keeps_where_the_log_starts(cache: Path) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    log = Segments(cache, "main")
    while not log.manifest()["archives"]:
        _row(cache, bounds=bounds)
    with _file(cache).open("ab") as fh:
        fh.write(FRAGMENT)
    start = audit_mod._head_start("main", cache)
    assert start[0] > 0
    _record_past(cache)
    assert audit_mod._head_start("main", cache) == start
    assert verify_chain(cache_dir=cache).ok


def test_nothing_is_retired_from_a_log_torn_since_it_was_prepared(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for _ in range(2):
        _row(cache)
    log, _ = _close(cache)
    _row(cache)
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    prepare = audit_mod._prepare_retire

    def torn_meanwhile(*args: Any) -> Any:
        made = prepare(*args)
        with _file(cache).open("ab") as fh:
            fh.write(FRAGMENT)
        return made

    monkeypatch.setattr(audit_mod, "_prepare_retire", torn_meanwhile)
    audit_mod.archive_due(cache_dir=cache, bounds=bounds)
    assert log.manifest()["archives"] == [] and len(log.closed()) == 1


def test_a_torn_log_may_not_be_advanced_even_with_nothing_after_the_head(cache: Path) -> None:
    _tear(cache)
    log = Segments(cache, "main")
    assert audit_mod._may_advance("main", cache, log, None) == audit_mod._NOT_SEALED


@pytest.mark.parametrize("after", [0, 1])
def test_the_exported_head_is_the_sealed_one_after_a_fragment(
    cache: Path, capsys: pytest.CaptureFixture[str], after: int
) -> None:
    _tear(cache)
    sealed = audit_mod._hash(json.loads(_line(cache, 1)))
    newer = [_record_past(cache) for _ in range(after)]
    assert _verbs(cache, "export-head") == 3
    assert capsys.readouterr().out.splitlines()[0] == sealed
    assert verify_chain(cache_dir=cache, expect_head=sealed).ok
    for row in newer:
        assert not verify_chain(cache_dir=cache, expect_head=audit_mod._hash(row)).ok


def test_rows_joined_on_one_line_are_split_by_every_walk(cache: Path) -> None:
    for _ in range(4):
        _row(cache)
    rows = _rows(cache)
    first, second, third, fourth = _lines(cache)
    joined = [first, second + third, fourth]
    digest = audit_mod._hash
    entry = {"last_seq": 4, "last_hash": digest(rows[3])}
    assert audit_mod._segment_rows(joined, 0, audit_mod.GENESIS, entry) == (4, None)
    _put(cache, joined)
    led = local.ledger("access_decision_log", cache_dir=cache, key="main")
    offset = len(first) + 1
    assert audit_mod._walk_forward(led, (2, digest(rows[1]), offset)) == (4, digest(rows[3]))


def test_the_row_recording_an_archive_is_found_on_a_joined_line(cache: Path) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    log = Segments(cache, "main")
    while not log.manifest()["archives"]:
        _row(cache, bounds=bounds)
    _row(cache)
    _row(cache)
    lines = _lines(cache)
    at = next(i for i, line in enumerate(lines) if b"access-log:archive" in line)
    assert at + 2 < len(lines)
    lines[at : at + 2] = [lines[at] + lines[at + 1]]
    _put(cache, lines)
    assert audit_mod._may_advance("main", cache, log, None) is None


def test_an_unreadable_head_record_refuses_the_repair(cache: Path) -> None:
    before = _tear(cache)
    (cache / "access-decisions" / "main.head.json").write_bytes(b"not json")
    done = reseal_chain(cache_dir=cache, apply=True)
    assert not done.ok and done.problem == "the head record is unreadable"
    assert _file(cache).read_bytes() == before


def test_the_repair_row_names_who_ran_it(cache: Path) -> None:
    _tear(cache)
    reseal_chain(cache_dir=cache, apply=True, principal="person:bob")
    repair = next(r for r in _rows(cache) if r["resource"] == "access-log:repair")
    assert repair["principal"] == "person:bob"


@pytest.mark.parametrize("damage", ["last-row-cut", "row-gone"])
def test_a_reseal_does_not_say_a_broken_closed_segment_chains(
    cache: Path, capsys: pytest.CaptureFixture[str], damage: str
) -> None:
    for _ in range(3):
        _row(cache)
    log, _ = _close(cache)
    segment = log.closed()[0][1].path
    first, second, third = segment.read_bytes().splitlines()
    lines = [first, second, third[:-1]] if damage == "last-row-cut" else [first, third, FRAGMENT]
    _row(cache)
    segment.write_bytes(b"".join(line + b"\n" for line in lines))
    assert not verify_chain(cache_dir=cache).ok
    capsys.readouterr()
    assert _verbs(cache, "reseal", "--apply") == 0
    out = capsys.readouterr().out
    assert f"segment {log.name(1)} is BROKEN" in out and "rows chain" not in out


def test_nothing_is_written_to_a_torn_log_that_has_no_head_record_and_cannot_get_one(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _tear(cache, rows=0)
    with monkeypatch.context() as m:
        m.setattr(audit_mod, "_mark_torn", _refuse_write)
        with pytest.raises(AuditUnwritable) as info:
            _row(cache)
        assert not isinstance(info.value, AuditUnsealed)
    assert _file(cache).read_bytes() == before
    _record_past(cache)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok


def test_a_torn_line_after_a_closed_segment_is_named_by_its_own_seq(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    _close(cache)
    for _ in range(2):
        _row(cache)
    _put(cache, [FRAGMENT, *_lines(cache)])
    assert verify_chain(cache_dir=cache).bad_seq == 4


def test_a_reused_inode_does_not_stop_rotation(cache: Path) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    for _ in range(3):
        _row(cache)
    key = str(cache), "main"
    audit_mod._DAMAGED[key] = _file(cache).stat().st_ino, b"another file's first line"
    _row(cache, bounds=bounds)
    log = Segments(cache, "main")
    assert len(log.closed()) + len(log.manifest()["archives"]) == 1


def test_a_blank_line_is_no_damage_to_any_reader(cache: Path) -> None:
    for _ in range(2):
        _row(cache)
    first, second = _file(cache).read_bytes().splitlines()
    _file(cache).write_bytes(b"\n" + first + b"\n\n" + second + b"\n\n")

    log = Segments(cache, "main")
    assert log._first_ts("ts") == json.loads(first)["ts"]
    assert [r["seq"] for r in audit_mod.read_rows("main", cache_dir=cache)] == [1, 2]
    entry = {"last_seq": 2, "last_hash": audit_mod._hash(json.loads(second))}
    start = json.loads(first)["prev"]
    lines = _file(cache).read_bytes().split(b"\n")
    assert audit_mod._segment_rows(lines, 0, start, entry) == (2, None)
    status = log_status(cache_dir=cache)
    assert (status.state, status.torn) == ("sealed", False)
    _row(cache)
    result = verify_chain(cache_dir=cache)
    assert (result.ok, result.torn, result.sealed) == (True, False, 3)


def test_the_pair_log_reader_counts_the_cut_off_rows(
    cache: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _tear(cache)
    _record_past(cache)
    with caplog.at_level(logging.WARNING):
        assert [r["seq"] for r in audit_mod.read_rows("main", cache_dir=cache)] == [1, 2, 3]
    assert "1 cut-off row(s)" in caplog.text


def test_a_stray_line_behind_sealed_rows_stays_broken(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    first, rest = _file(cache).read_bytes().split(b"\n", 1)
    _file(cache).write_bytes(first + b"\ngarbage\n" + rest)
    assert not verify_chain(cache_dir=cache).ok


def test_a_stray_last_line_of_a_closed_segment_is_refused(cache: Path) -> None:
    _row(cache)
    line = _lines(cache)[0].rstrip(b"\n")
    row = json.loads(line)
    entry = {"last_seq": 1, "last_hash": audit_mod._hash(row)}
    assert audit_mod._segment_rows([line], 0, audit_mod.GENESIS, entry) == (1, None)
    assert audit_mod._segment_rows([line, b"garbage"], 0, audit_mod.GENESIS, entry)[1] == 2


def test_the_run_summary_calls_damage_that_still_records_damaged(cache: Path) -> None:
    _older_writer(cache)
    access.run_log_report(cache_dir=cache)
    _row(cache)
    report = access.run_log_report(cache_dir=cache)
    assert report is not None and report["state"] == "damaged"
    assert report["unlogged"] == 0


@pytest.mark.parametrize(
    ("lost", "advice", "repaired"),
    [(False, "access log reseal", True), (True, "a re-seal cannot repair it", False)],
    ids=["repairable", "a-row-gone"],
)
def test_the_rotation_warning_recommends_only_a_re_seal_that_works(
    cache: Path,
    caplog: pytest.LogCaptureFixture,
    lost: bool,
    advice: str,
    repaired: bool,
) -> None:
    bounds = Bounds(max_bytes=600, max_age_days=0, at_limit="archive")
    _older_writer(cache)
    if lost:  # the fragment took a sealed row with it
        lines = _lines(cache)
        _put(cache, [lines[0], *lines[2:]])
    for _ in range(2):
        _row(cache, bounds=bounds)
    assert Segments(cache, "main").closed() == []
    said = [m for m in caplog.messages if "not rotated" in m]
    assert said and all(advice in m for m in said)
    resealed = reseal_chain(cache_dir=cache, apply=True)
    assert (resealed.ok, resealed.applied) == (repaired, repaired)
    assert verify_chain(cache_dir=cache).ok is repaired



# -- the head record's note alone, and a stray line in a closed segment ----------


def _noted_torn(cache: Path) -> str:
    """Sealed rows, the head record's torn note, and no fragment in the file."""
    for _ in range(3):
        _row(cache)
    record = audit_mod._record("main", cache)
    assert record is not None
    audit_mod._mark_torn("main", cache, record)
    return record[1]


def test_export_head_keeps_to_the_sealed_head_while_the_log_is_noted_torn(cache: Path) -> None:
    sealed = _noted_torn(cache)
    _record_past(cache)
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.torn and result.unsealed == 1
    assert access.export_head(cache_dir=cache) == sealed != result.head


def test_a_re_seal_clears_the_note_when_there_is_no_row_to_seal(cache: Path) -> None:
    _noted_torn(cache)
    assert verify_chain(cache_dir=cache).torn
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert not audit_mod._head_torn("main", cache)
    assert not verify_chain(cache_dir=cache).torn


def test_a_stray_line_in_a_closed_segment_is_not_read_as_one_in_the_active_file(
    cache: Path,
) -> None:
    for _ in range(3):
        _row(cache)
    log, _ = _close(cache)
    _, segment = log.closed()[0]
    segment.path.write_bytes(segment.path.read_bytes() + b"garbage\n")
    _row(cache)
    status = log_status(cache_dir=cache)
    assert not status.torn and not status.refuses
    result = verify_chain(cache_dir=cache)
    assert not result.ok and not result.torn


def test_the_status_scans_the_active_file_outside_the_append_lock(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _older_writer(cache)
    real = audit_mod._damage_among
    held: list[bool] = []

    def watched(*args: Any) -> int | None:
        held.append(audit_mod.holds_lock("access_decision_lock", cache_dir=cache))
        return real(*args)

    monkeypatch.setattr(audit_mod, "_damage_among", watched)
    assert log_status(cache_dir=cache).state == "broken"
    assert not verify_chain(cache_dir=cache).ok
    assert held == [False, False]


# -- a whole value is not a cut-off write (athenaeum#4199 review) ------------------


def _edit_last(cache: Path, **change: Any) -> None:
    lines = _lines(cache)
    row = {**json.loads(lines[-1]), **change}
    _put(cache, [*lines[:-1], audit_mod._canonical(row).encode("ascii")])


@pytest.mark.parametrize("seq", [None, "3"], ids=["null", "string"])
def test_an_edited_row_is_not_removed_and_fails_verify(cache: Path, seq: object) -> None:
    for _ in range(3):
        _row(cache)
    _edit_last(cache, seq=seq)
    before = _file(cache).read_bytes()
    assert not verify_chain(cache_dir=cache).ok
    result = reseal_chain(cache_dir=cache, apply=True)
    assert (result.ok, result.applied) == (False, False)
    assert _file(cache).read_bytes() == before


def test_an_edited_row_ending_a_closed_segment_fails_verify(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    log, rows = _close(cache)
    segment = log.closed()[0][1]
    extra = audit_mod._canonical({**rows[-1], "seq": None})
    segment.path.write_bytes(segment.path.read_bytes() + extra.encode("ascii") + b"\n")
    assert not verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("line", [b'{"seq":5}', b'{"act_authorship":null}'], ids=["seq", "object"])
def test_a_whole_value_that_is_no_row_stops_no_append_and_can_be_removed(
    cache: Path, capsys: pytest.CaptureFixture[str], line: bytes
) -> None:
    for _ in range(3):
        _row(cache)
    _put(cache, [*_lines(cache), line])
    _record_past(cache)
    result = verify_chain(cache_dir=cache)
    assert not result.ok and "shows the repair" in str(result.problem)
    assert _verbs(cache, "reseal", "--apply") == 0
    assert "complete JSON" in capsys.readouterr().out
    assert verify_chain(cache_dir=cache).ok


def test_an_edit_that_moves_the_saved_offset_into_a_line_is_refused(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(cache)

    def no_head(*args: object) -> None:
        raise OSError("no room")

    monkeypatch.setattr(audit_mod, "_save_head", no_head)
    for _ in range(4):
        with pytest.raises(AuditUnsealed):
            _row(cache)
    lines = _lines(cache)
    row = {**json.loads(lines[2]), "resource": "a-much-longer-resource-name-than-before"}
    _put(cache, [*lines[:2], audit_mod._canonical(row).encode("ascii"), *lines[3:]])
    assert log_status(cache_dir=cache).state == "broken"
    with pytest.raises(AuditUnwritable):
        _row(cache)


def test_damage_no_re_seal_repairs_is_not_told_to_re_seal(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    log, _ = _close(cache)
    segment = log.closed()[0][1]
    segment.path.write_bytes(segment.path.read_bytes() + b"garbage\n")
    result = verify_chain(cache_dir=cache)
    assert not result.ok and "cannot repair" in str(result.problem)
    checked = check_access_log(cache)
    assert checked.status == "warn" and "closed segment" in checked.detail


def test_status_says_whether_appends_are_refused(cache: Path) -> None:
    _older_writer(cache)
    status = log_status(cache_dir=cache)
    assert (status.state, status.refuses) == ("broken", False)
    _file(cache).write_bytes(b"")
    status = log_status(cache_dir=cache)
    assert (status.state, status.refuses) == ("broken", True)


def test_a_log_that_cannot_be_read_refuses(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(cache)

    def unreadable(*args: object, **kwargs: object) -> None:
        raise OSError("no")

    monkeypatch.setattr(audit_mod, "_check_tail", unreadable)
    status = log_status(cache_dir=cache)
    assert (status.state, status.refuses) == ("broken", True)


def test_the_summary_says_unwritable_when_appends_are_refused(cache: Path) -> None:
    for _ in range(3):
        _row(cache)
    access.run_log_report(cache_dir=cache)
    _file(cache).write_bytes(b"")
    report = access.run_log_report(cache_dir=cache)
    assert report is not None
    assert (report["state"], report["unlogged"]) == ("unwritable", 0)


def test_the_summary_says_unwritable_for_damage_with_a_decision_unlogged(cache: Path) -> None:
    _older_writer(cache)
    access.run_log_report(cache_dir=cache)
    audit_mod.note_unlogged(1)
    report = access.run_log_report(cache_dir=cache)
    assert report is not None and report["state"] == "unwritable"


def test_the_pair_log_reader_refuses_a_row_that_is_not_canonical(cache: Path) -> None:
    _row(cache)
    row = json.loads(_lines(cache)[0])
    _put(cache, [json.dumps(row).encode("ascii")])
    with pytest.raises(ValueError, match="is not a row"):
        audit_mod.read_rows("main", cache_dir=cache)


@pytest.mark.parametrize(
    ("damage", "said"),
    [(True, "is damaged but still recording"), (False, "is not recording")],
    ids=["damaged", "refusing"],
)
def test_the_session_notice_tells_damaged_from_not_recording(
    cache: Path, monkeypatch: pytest.MonkeyPatch, damage: bool, said: str
) -> None:
    _older_writer(cache)
    if not damage:
        _file(cache).write_bytes(b"")
    monkeypatch.setattr(claude_code_lifecycle, "_cache_dir", lambda: cache)
    assert said in claude_code_lifecycle.access_log_warning()
