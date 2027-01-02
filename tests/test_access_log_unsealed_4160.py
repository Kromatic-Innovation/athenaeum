# SPDX-License-Identifier: Apache-2.0
"""The decision log keeps recording when its head record is behind (athenaeum#4160).

Two operator rulings on athenaeum#4160: recovery is an explicit re-seal command, and
while the head record is behind the log keeps accepting rows, each chained to the one
before, without the head record advancing. Allow and deny are unchanged.

Every log here is built with the real writer in a temporary directory and then put
into the state under test.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum.access import (
    AuditUnsealed,
    AuditUnwritable,
    Reason,
    Right,
    append_decision,
    log_status,
    reseal_chain,
    verify_chain,
)
from athenaeum.access import audit as audit_mod
from athenaeum.access import authorization as authz
from athenaeum.cli import main
from athenaeum.request_context import RequestContext
from athenaeum.storage import DEFAULT_ADAPTER_NAME, local
from tests.environ_support import child_environ
from tests.store_support import run_roots

RESEAL = "athenaeum access log reseal"


@pytest.fixture
def cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("unsealed-cache")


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


def _head(cache: Path) -> dict[str, Any]:
    stored = local.state("access_decision_head", cache_dir=cache, key="main").get()
    assert stored is not None
    return stored.value


def _rows(cache: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in _file(cache).read_text().splitlines()]


def _crash(cache: Path, monkeypatch: pytest.MonkeyPatch, **over: Any) -> None:
    """One append interrupted between the row and the head record."""

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        with pytest.raises(AuditUnwritable):
            _row(cache, **over)


def _unseal(cache: Path, monkeypatch: pytest.MonkeyPatch, sealed: int = 2) -> None:
    """*sealed* sealed rows, then two interrupted appends."""
    for _ in range(sealed):
        _row(cache)
    _crash(cache, monkeypatch)
    _crash(cache, monkeypatch)
    assert _head(cache)["seq"] == sealed and len(_rows(cache)) == sealed + 2


def _append_unsealed(cache: Path, **over: Any) -> dict[str, Any]:
    with pytest.raises(AuditUnsealed) as info:
        _row(cache, **over)
    return info.value.row


# -- appends while unsealed -------------------------------------------------


def test_two_interrupted_appends_then_the_next_decision_is_logged(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    row = _append_unsealed(cache, stands_unsealed=True)
    assert row["seq"] == 5 and _rows(cache)[-1] == row
    assert row["prev"] == audit_mod._hash(_rows(cache)[-2])
    assert _head(cache)["seq"] == 2  # the head stays at the last sealed row
    result = verify_chain(cache_dir=cache)
    assert result.ok and (result.sealed, result.unsealed, result.rows) == (2, 3, 5)


def test_one_row_ahead_still_heals(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(cache)
    _crash(cache, monkeypatch)
    assert _row(cache)["seq"] == 3
    assert _head(cache)["seq"] == 3


def test_a_row_denied_because_unsealed_says_so(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    row = _append_unsealed(cache, grant="owner")
    assert (row["outcome"], row["reason"], row["grant"]) == (
        "denied",
        "audit-unwritable",
        None,
    )
    denied = _append_unsealed(cache, outcome="denied", reason=Reason.NO_GRANT)
    assert denied["reason"] == "no-grant"


def test_a_tail_row_that_does_not_chain_is_refused(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unseal(cache, monkeypatch)
    lines = _file(cache).read_text().splitlines()
    last = json.loads(lines[-1])
    last["prev"] = "1" * 64
    lines[-1] = audit_mod._canonical(last)
    _file(cache).write_text("\n".join(lines) + "\n")
    before = _file(cache).read_bytes()
    with pytest.raises(AuditUnwritable) as info:
        _row(cache)
    assert not isinstance(info.value, AuditUnsealed)
    assert _file(cache).read_bytes() == before
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1
    assert "seq 4" in capsys.readouterr().err


@pytest.mark.parametrize("position", [2, -1], ids=["middle", "end"])
def test_a_garbage_line_in_the_unsealed_stretch_stops_no_append(
    cache: Path, monkeypatch: pytest.MonkeyPatch, position: int
) -> None:
    _unseal(cache, monkeypatch)
    lines = _file(cache).read_text().splitlines()
    lines.insert(len(lines) if position < 0 else position + 1, "not json")
    _file(cache).write_text("\n".join(lines) + "\n")
    with pytest.raises(AuditUnsealed):
        _row(cache)
    assert not verify_chain(cache_dir=cache).ok
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok


def test_a_log_shorter_than_its_head_record_is_refused(cache: Path) -> None:
    for _ in range(4):
        _row(cache)
    _file(cache).write_text("\n".join(_file(cache).read_text().splitlines()[:2]) + "\n")
    with pytest.raises(AuditUnwritable) as info:
        _row(cache)
    assert not isinstance(info.value, AuditUnsealed) and "shorter" in str(info.value)
    assert not reseal_chain(cache_dir=cache, apply=True).ok
    assert not verify_chain(cache_dir=cache).ok


def test_an_edited_sealed_tail_is_refused_under_unsealed_rows(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row the head record names must still hash to it."""
    _unseal(cache, monkeypatch)
    rows = _rows(cache)
    rows[1]["outcome"] = "denied"  # the sealed tail, then re-chain what follows it
    for i in range(2, 4):
        rows[i]["prev"] = audit_mod._hash(rows[i - 1])
    _file(cache).write_text("".join(audit_mod._canonical(r) + "\n" for r in rows))
    with pytest.raises(AuditUnwritable) as info:
        _row(cache)
    assert not isinstance(info.value, AuditUnsealed)
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 2


def test_the_cursor_is_dropped_when_the_tail_is_cut(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated unsealed stretch is judged as a fresh process would judge it."""
    _unseal(cache, monkeypatch)
    _append_unsealed(cache)
    _append_unsealed(cache)
    _file(cache).write_text(
        "\n".join(_file(cache).read_text().splitlines()[:-1]) + "\n"
    )
    assert _append_unsealed(cache)["seq"] == 6


def test_the_cursor_is_dropped_after_a_reseal(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    _append_unsealed(cache)
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _row(cache)["seq"] == _head(cache)["seq"]


def test_an_unsealed_append_does_not_reread_the_unsealed_stretch(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    for _ in range(50):
        _append_unsealed(cache)
    read: list[bytes] = []
    original = local.Ledger.iter_lines_reversed

    def counting(self: Any, **kw: Any) -> Any:
        for line in original(self, **kw):
            read.append(line)
            yield line

    monkeypatch.setattr(local.Ledger, "iter_lines_reversed", counting)
    _append_unsealed(cache)
    assert len(read) <= 4  # the tail, the cursor row, never the 52 unsealed rows


def test_a_repeated_refusal_does_not_walk_the_stretch_again(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    for _ in range(50):
        _append_unsealed(cache)
    lines = _file(cache).read_text().splitlines()
    del lines[3]  # the break is far from the end
    _file(cache).write_text("\n".join(lines) + "\n")
    with pytest.raises(AuditUnwritable):
        _row(cache)
    read: list[bytes] = []
    original = local.Ledger.iter_lines_reversed

    def counting(self: Any, **kw: Any) -> Any:
        for line in original(self, **kw):
            read.append(line)
            yield line

    monkeypatch.setattr(local.Ledger, "iter_lines_reversed", counting)
    with pytest.raises(AuditUnwritable):
        _row(cache)
    assert len(read) <= 4  # the tail read only, none of the 50 unsealed rows


# -- the persisted cursor ----------------------------------------------------


def _sidecar(cache: Path) -> Path:
    return cache / "access-decisions" / "main.cursor.json"


def _new_process() -> None:
    audit_mod._CURSORS.clear()
    audit_mod._UNCHAINED.clear()


def _lines_read(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Every non-blank log line an append reads, in either direction."""
    read: list[bytes] = []
    back = local.Ledger.iter_lines_reversed
    forward = local.Ledger.iter_lines_from

    def counting_back(self: Any, **kw: Any) -> Any:
        for line in back(self, **kw):
            read.extend([line] if line else [])
            yield line

    def counting_forward(self: Any, offset: int) -> Any:
        for line in forward(self, offset):
            read.extend([line] if line else [])
            yield line

    monkeypatch.setattr(local.Ledger, "iter_lines_reversed", counting_back)
    monkeypatch.setattr(local.Ledger, "iter_lines_from", counting_forward)
    return read


def _long_stretch(cache: Path, monkeypatch: pytest.MonkeyPatch, rows: int) -> None:
    _unseal(cache, monkeypatch)
    for _ in range(rows):
        _append_unsealed(cache)
    _new_process()


@pytest.mark.parametrize("rows", [5, 300])
def test_a_new_process_reads_the_tail_and_the_cursor_row_only(
    cache: Path, monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    _long_stretch(cache, monkeypatch, rows)
    read = _lines_read(monkeypatch)
    _append_unsealed(cache)
    assert len(read) == 2  # the newest row, once from the end and once at the cursor
    assert _sidecar(cache).stat().st_mode & 0o777 == 0o600
    assert _head(cache)["seq"] == 2  # the cursor is not the head record


@pytest.mark.parametrize(
    "damage",
    [
        None,
        "not json",
        "[]",
        {"offset": 10**30},
        {"offset": -1},
        {"offset": 7},
        {"hash": "0" * 64},
        {"seq": 1},
        {"record_seq": 1},
    ],
    ids=["absent", "corrupt", "not-a-map", "past-eof", "negative", "mid-line",
         "wrong-hash", "behind-head", "other-record"],
)
def test_a_missing_or_stale_cursor_costs_one_full_walk(
    cache: Path, monkeypatch: pytest.MonkeyPatch, damage: Any
) -> None:
    _long_stretch(cache, monkeypatch, 40)
    if damage is None:
        _sidecar(cache).unlink()
    elif isinstance(damage, str):
        _sidecar(cache).write_text(damage)
    else:
        value = {**json.loads(_sidecar(cache).read_text()), **damage}
        _sidecar(cache).write_text(json.dumps(value))
    read = _lines_read(monkeypatch)
    _append_unsealed(cache)
    assert len(read) >= 43  # the 42 unsealed rows and the sealed one they chain from
    read.clear()
    _new_process()
    _append_unsealed(cache)
    assert len(read) == 2  # and the cursor is good again


def test_a_cursor_on_a_rewritten_row_is_discarded(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_stretch(cache, monkeypatch, 40)
    lines = _file(cache).read_text().splitlines()
    lines[-1] = lines[-1].replace("people/page", "people/pagX")
    _file(cache).write_text("\n".join(lines) + "\n")
    read = _lines_read(monkeypatch)
    _append_unsealed(cache)
    assert len(read) >= 43


def test_a_row_changed_before_the_cursor_is_still_caught_by_verify_and_reseal(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_stretch(cache, monkeypatch, 10)
    lines = _file(cache).read_text().splitlines()
    lines[5] = lines[5].replace("people/page", "people/pagX")  # same length
    _file(cache).write_text("\n".join(lines) + "\n")
    _append_unsealed(cache)  # an append does not read behind its cursor
    from athenaeum.doctor import check_access_log

    assert _sidecar(cache).exists() and check_access_log(cache).status == "fail"
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 7
    assert not reseal_chain(cache_dir=cache, apply=True).ok


def test_a_cursor_that_cannot_be_saved_still_appends(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_stretch(cache, monkeypatch, 3)
    saved = _sidecar(cache).read_bytes()

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(local.State, "put", boom)
    for _ in range(5):
        _append_unsealed(cache)
    read = _lines_read(monkeypatch)
    _append_unsealed(cache)
    assert len(read) == 2  # this process's copy, not the sidecar left behind
    assert _sidecar(cache).read_bytes() == saved


# -- what reseal, the append path and verify each insist on --------------------


def _tamper(cache: Path, index: int, old: str = "people/page", new: str = "people/pagX") -> None:
    lines = _file(cache).read_text().splitlines()
    assert old in lines[index]
    lines[index] = lines[index].replace(old, new, 1)
    _file(cache).write_text("\n".join(lines) + "\n")


def test_reseal_walks_every_row_however_fresh_the_cursor(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.doctor import check_access_log

    _long_stretch(cache, monkeypatch, 10)
    _tamper(cache, 5)  # behind a cursor that is still valid
    head = _head(cache)
    _new_process()
    first = reseal_chain(cache_dir=cache, apply=True)
    assert not first.ok and _head(cache) == head
    assert not verify_chain(cache_dir=cache).ok
    assert check_access_log(cache).status == "fail"
    assert not reseal_chain(cache_dir=cache, apply=True).ok and _head(cache) == head


def test_a_row_after_the_cursor_must_name_its_predecessor(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _long_stretch(cache, monkeypatch, 3)
    behind = _sidecar(cache).read_bytes()
    _append_unsealed(cache)
    _append_unsealed(cache)
    _sidecar(cache).write_bytes(behind)  # a cursor two rows behind the tail
    rows = _rows(cache)
    rows[-1]["prev"] = "1" * 64
    _file(cache).write_text("".join(audit_mod._canonical(r) + "\n" for r in rows))
    _new_process()
    with pytest.raises(AuditUnwritable) as info:
        _row(cache)
    assert not isinstance(info.value, AuditUnsealed)


@pytest.mark.parametrize("index", [-2, -1], ids=["middle", "last"])
def test_a_line_that_is_not_canonical_is_refused(
    cache: Path, monkeypatch: pytest.MonkeyPatch, index: int
) -> None:
    _unseal(cache, monkeypatch, sealed=2)
    _append_unsealed(cache)
    _append_unsealed(cache)
    _tamper(cache, index, ",", ", ")  # same values, other bytes
    _new_process()
    assert not reseal_chain(cache_dir=cache, apply=True).ok
    _new_process()
    if index != -1:  # an append does not read behind its cursor
        _sidecar(cache).unlink()
    with pytest.raises(AuditUnwritable) as info:
        _row(cache)
    assert not isinstance(info.value, AuditUnsealed)
    assert not verify_chain(cache_dir=cache).ok


# -- export-head anchors only what is sealed ----------------------------------


def test_export_head_prints_only_a_sealed_head(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    export = ["access", "log", "export-head", "--cache-dir", str(cache)]
    verify = ["access", "log", "verify", "--cache-dir", str(cache)]
    _row(cache)
    _row(cache)
    sealed = _head(cache)["hash"]
    assert main(export) == 0
    assert capsys.readouterr() == (sealed + "\n", "")
    _crash(cache, monkeypatch)
    _crash(cache, monkeypatch)
    assert main(export) == 3
    out, err = capsys.readouterr()
    assert out == sealed + "\n"
    assert "sealed through seq 2; 2 unsealed row(s) follow" in err and RESEAL in err
    assert err.count("\n") == 1
    assert audit_mod.export_head(cache_dir=cache) == sealed
    assert main([*verify, "--expect-head", sealed]) == 3
    assert main([*verify, "--expect-head", audit_mod._hash(_rows(cache)[-1])]) == 1
    _tamper(cache, -1, '"prev":"', '"prev":"0')
    capsys.readouterr()
    assert main(export) == 1
    assert capsys.readouterr().out == ""


# -- the caution, where the operator acts ---------------------------------------


def test_every_unsealed_message_says_to_look_first(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from athenaeum.doctor import check_access_log

    said = "not tamper-evident: anyone who can write the file could have written them"
    _unseal(cache, monkeypatch)
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 3
    assert said in capsys.readouterr().out
    assert said in (check_access_log(cache).fix or "")
    gate = _authorizer(tmp_path, cache, multi=False)
    with caplog.at_level(logging.WARNING, logger=authz.__name__):
        gate.check(RequestContext.system("cli"), "put", DEFAULT_ADAPTER_NAME)
    assert said in caplog.records[0].getMessage()


def test_the_dry_run_shows_what_there_is_to_look_at(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unseal(cache, monkeypatch)
    _append_unsealed(cache, principal="person:mallory")
    rows = _rows(cache)
    assert main(["access", "log", "reseal", "--cache-dir", str(cache)]) == 0
    out = capsys.readouterr().out
    assert "3 unsealed row(s), seq 3-5" in out and "not tamper-evident" in out
    assert f"first: seq 3  {rows[2]['ts']}  principal person:alice" in out
    assert f"last: seq 5  {rows[4]['ts']}  principal person:mallory" in out


# -- the re-seal row ------------------------------------------------------------


def test_the_reseal_row_claims_no_decision(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    assert main(["access", "log", "reseal", "--apply", "--cache-dir", str(cache)]) == 0
    marker = _rows(cache)[-1]
    assert [marker[k] for k in ("right", "outcome", "reason", "kind", "grant")] == [None] * 5
    assert marker["principal"] == "system:cli" and marker["channel"] == "cli"
    assert not _sidecar(cache).exists()


def test_a_later_reseal_says_it_supersedes_an_unfinished_one(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        with pytest.raises(AuditUnwritable):
            reseal_chain(cache_dir=cache, apply=True)
    assert reseal_chain(cache_dir=cache).supersedes == 5
    reseal_chain(cache_dir=cache, apply=True)
    assert _rows(cache)[-1]["reason_ref"] == "reseal/rows:3/seq:3-5/supersedes:5"
    assert verify_chain(cache_dir=cache).ok


# -- a saved refusal ------------------------------------------------------------


def _broken_far_from_the_end(cache: Path, monkeypatch: pytest.MonkeyPatch) -> bytes:
    """A 40-row unsealed stretch broken at its start; returns the unbroken bytes."""
    _long_stretch(cache, monkeypatch, 40)
    _sidecar(cache).unlink()
    good = _file(cache).read_bytes()
    _tamper(cache, 3)
    with pytest.raises(AuditUnwritable):
        _row(cache)  # walks, and saves the refusal
    _new_process()
    return good


def _refused_reading(cache: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    _new_process()
    with monkeypatch.context() as m:
        read = _lines_read(m)
        with pytest.raises(AuditUnwritable) as info:
            _row(cache)
    assert not isinstance(info.value, AuditUnsealed)
    return len(read)


def test_a_new_process_repeats_a_saved_refusal_without_walking(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_far_from_the_end(cache, monkeypatch)
    assert _refused_reading(cache, monkeypatch) == 1  # the newest row only
    _sidecar(cache).unlink()
    assert _refused_reading(cache, monkeypatch) >= 40  # and it is saved again
    assert _refused_reading(cache, monkeypatch) == 1


def test_an_appended_row_or_a_moved_head_discards_a_saved_refusal(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_far_from_the_end(cache, monkeypatch)
    last = _rows(cache)[-1]
    extra = {**last, "seq": last["seq"] + 1, "prev": audit_mod._hash(last)}
    with _file(cache).open("a") as fh:
        fh.write(audit_mod._canonical(extra) + "\n")
    assert _refused_reading(cache, monkeypatch) >= 40
    assert _refused_reading(cache, monkeypatch) == 1
    local.state("access_decision_head", cache_dir=cache, key="main").put(
        {"seq": 1, "hash": audit_mod._hash(_rows(cache)[0])}, expect=local.ANY
    )
    assert _refused_reading(cache, monkeypatch) >= 40


def test_reseal_and_verify_ignore_a_saved_refusal(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = _broken_far_from_the_end(cache, monkeypatch)
    _file(cache).write_bytes(good)  # repaired by hand: same size, same last row
    assert verify_chain(cache_dir=cache).ok
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert _row(cache)["seq"] == _head(cache)["seq"]


def test_two_threads_append_while_unsealed(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    errors: list[BaseException] = []

    def work() -> None:
        for _ in range(20):
            try:
                _row(cache)
            except AuditUnsealed:
                pass
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 44
    assert _append_unsealed(cache) == _rows(cache)[-1]  # and the next one is accepted


def test_two_processes_append_while_unsealed(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    script = (
        "import sys\n"
        "from athenaeum.access import AuditUnsealed, append_decision\n"
        "for _ in range(25):\n"
        "    try:\n"
        "        append_decision(right='write', outcome='granted', reason='granted',"
        " cache_dir=sys.argv[1])\n"
        "    except AuditUnsealed:\n"
        "        pass\n"
    )
    env = child_environ({**os.environ, "PYTHONPATH": str(Path(audit_mod.__file__).parents[2])})
    procs = [
        subprocess.Popen([sys.executable, "-c", script, str(cache)], env=child_environ(env))
        for _ in range(2)
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 54 and result.sealed == 2
    assert _append_unsealed(cache) == _rows(cache)[-1]  # and the next one is accepted


# -- verify -----------------------------------------------------------------


def test_verify_exit_codes_and_wording(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["access", "log", "verify", "--cache-dir", str(cache)]
    _row(cache)
    _row(cache)
    assert main(argv) == 0
    _crash(cache, monkeypatch)
    capsys.readouterr()
    assert main(argv) == 0  # one row ahead: the next append seals it
    assert "not sealed yet" in capsys.readouterr().out
    _crash(cache, monkeypatch)
    assert main(argv) == 3
    out = capsys.readouterr().out
    assert (
        "sealed through seq 2; 2 unsealed row(s) after it; they chain correctly" in out
    )
    assert RESEAL in out
    assert main([*argv, "--expect-head", "0" * 64]) == 1


# -- reseal -----------------------------------------------------------------


def test_reseal_is_a_dry_run_by_default(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unseal(cache, monkeypatch)
    before = _file(cache).read_bytes(), _head(cache)
    assert main(["access", "log", "reseal", "--cache-dir", str(cache)]) == 0
    out = capsys.readouterr().out
    assert "2 unsealed row(s), seq 3-4" in out and "--apply" in out
    assert (_file(cache).read_bytes(), _head(cache)) == before


def test_reseal_advances_the_head_and_records_itself(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unseal(cache, monkeypatch)
    argv = ["access", "log", "reseal", "--apply", "--cache-dir", str(cache)]
    assert main(argv) == 0
    marker = _rows(cache)[-1]
    assert marker["seq"] == 5 and marker["right"] is None
    assert marker["resource"] == "access-log:reseal"
    assert marker["reason_ref"] == "reseal/rows:2/seq:3-4"
    assert _head(cache) == {"seq": 5, "hash": audit_mod._hash(marker)}
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.unsealed == 0
    capsys.readouterr()
    before = _file(cache).read_bytes()
    assert main(argv) == 0  # idempotent
    assert "nothing to re-seal" in capsys.readouterr().out
    assert _file(cache).read_bytes() == before


def test_reseal_refuses_a_broken_stretch_and_changes_nothing(
    cache: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _unseal(cache, monkeypatch)
    lines = _file(cache).read_text().splitlines()
    del lines[2]  # a row removed from the middle of the unsealed stretch
    _file(cache).write_text("\n".join(lines) + "\n")
    before = _file(cache).read_bytes(), _head(cache)
    assert main(["access", "log", "reseal", "--apply", "--cache-dir", str(cache)]) == 1
    assert "refused" in capsys.readouterr().err
    assert (_file(cache).read_bytes(), _head(cache)) == before


def test_reseal_can_be_rerun_after_a_crash_before_the_head_write(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        with pytest.raises(AuditUnwritable):
            reseal_chain(cache_dir=cache, apply=True)
    done = reseal_chain(cache_dir=cache, apply=True)
    assert done.ok and done.rows == 3 and done.supersedes == 5
    assert verify_chain(cache_dir=cache).unsealed == 0


def test_reseal_waits_for_the_writers_lock(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unseal(cache, monkeypatch)
    done = threading.Event()

    def work() -> None:
        reseal_chain(cache_dir=cache, apply=True)
        done.set()

    thread = threading.Thread(target=work)
    with local.lock("access_decision_lock", cache_dir=cache):
        thread.start()
        assert not done.wait(0.3)
    thread.join(timeout=30)
    assert done.is_set()


# -- allow and deny are unchanged --------------------------------------------


def _authorizer(tmp_path: Path, cache: Path, *, multi: bool) -> authz.AccessAuthorizer:
    root = tmp_path / "knowledge"
    root.mkdir(exist_ok=True)
    config: dict[str, Any] = {}
    if multi:
        config = {
            "access": {
                "version": 2,
                "operator": "owner",
                "stores": {
                    "main": {"location": DEFAULT_ADAPTER_NAME, "scope": "shared"}
                },
                "roles": {"all": ["read", "compile"]},
                "grants": [
                    {"to": "owner", "role": "all", "on": "main"},
                    {"to": "anyone", "rights": ["read"], "on": "main"},
                ],
            }
        }
    return authz.authorizer(config, root, cache_dir=cache)


@pytest.mark.parametrize("multi", [False, True], ids=["single-user", "multi-user"])
def test_allow_and_deny_are_unchanged_and_the_row_is_on_disk(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, multi: bool
) -> None:
    gate = _authorizer(tmp_path, cache, multi=multi)
    assert gate.single_user is not multi
    caller = RequestContext.system("cli")
    assert gate.check(caller, "put", DEFAULT_ADAPTER_NAME).allowed

    def boom(self: Any, *a: Any, **k: Any) -> str:
        raise OSError("crash")

    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        gate.check(caller, "put", DEFAULT_ADAPTER_NAME)
    one_ahead = gate.check(
        caller, "put", DEFAULT_ADAPTER_NAME
    )  # one row ahead: allowed, as before
    assert one_ahead.allowed and verify_chain(cache_dir=cache).unsealed == 0
    with monkeypatch.context() as m:
        m.setattr(local.State, "put", boom)
        gate.check(caller, "put", DEFAULT_ADAPTER_NAME)
        gate.check(caller, "put", DEFAULT_ADAPTER_NAME)
    rows = len(_rows(cache))
    unsealed = gate.check(caller, "put", DEFAULT_ADAPTER_NAME)
    # develop: a single-user install allows, and so does a policy's local owner;
    # the row says what the caller was told
    assert unsealed.allowed
    assert len(_rows(cache)) == rows + 1
    assert _rows(cache)[-1]["outcome"] == "granted"
    if multi:  # anyone else under a policy is refused, and the row says so
        other = gate.check(RequestContext.system("serve"), "read", DEFAULT_ADAPTER_NAME)
        assert not other.allowed and other.reason == "audit-unwritable"
        assert _rows(cache)[-1]["outcome"] == "denied"


def test_many_unsealed_decisions_warn_once(
    tmp_path: Path,
    cache: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _unseal(cache, monkeypatch)
    gate = _authorizer(tmp_path, cache, multi=False)
    with caplog.at_level(logging.WARNING, logger=authz.__name__):
        for _ in range(100):
            assert gate.check(
                RequestContext.system("cli"), "put", DEFAULT_ADAPTER_NAME
            ).allowed
        assert len(caplog.records) == 1
        assert RESEAL in caplog.records[0].getMessage()
        authz._report_unlogged()
    assert (
        "100 access decisions were recorded unsealed" in caplog.records[-1].getMessage()
    )


# -- status, run summary, doctor ----------------------------------------------


def test_log_status(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert log_status(cache_dir=cache).state == "sealed"
    assert not list(cache.iterdir())  # a read of a missing log creates nothing
    _unseal(cache, monkeypatch)
    status = log_status(cache_dir=cache)
    assert (status.state, status.sealed, status.unsealed) == ("unsealed", 2, 2)
    _file(cache).write_text(_file(cache).read_text().splitlines()[0] + "\n")
    assert log_status(cache_dir=cache).state == "broken"


def _summary(tmp_path: Path, caplog: pytest.LogCaptureFixture, cache: Path) -> str:
    from athenaeum import librarian

    required = {
        f.name: None
        for f in dataclasses.fields(librarian.RunContext)
        if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING
    }
    roots = {"raw_root": tmp_path / "raw", "wiki_root": tmp_path / "wiki"}
    ctx = librarian.RunContext(
        **{**required, **roots, "knowledge_root": tmp_path, "cache_dir": cache}
    )
    run_roots(ctx)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="athenaeum"):
        ctx.emit_run_summary()
    return next(
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(librarian.RUN_SUMMARY_PREFIX)
    )


def test_run_summary_reports_unsealed_and_unlogged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "other"))
    cache.mkdir()
    _summary(tmp_path, caplog, cache)  # drains what earlier tests counted
    assert "access-log" not in _summary(tmp_path, caplog, cache)
    _unseal(cache, monkeypatch)
    _summary(tmp_path, caplog, cache)
    _append_unsealed(cache)
    line = _summary(tmp_path, caplog, cache)
    assert "access-log" in line and "state=unsealed" in line
    assert "unsealed_rows=3" in line and "logged_unsealed=1 unlogged=0" in line
    _file(cache).write_text("")
    with pytest.raises(AuditUnwritable):
        _row(cache)
    line = _summary(tmp_path, caplog, cache)
    assert "state=unwritable" in line and "logged_unsealed=0 unlogged=1" in line


def test_doctor_reports_unsealed_and_broken(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.doctor import check_access_log

    assert check_access_log(cache).status == "ok"
    _unseal(cache, monkeypatch)
    warned = check_access_log(cache)
    assert warned.status == "warn" and warned.fix and RESEAL in warned.fix
    _file(cache).write_text("")
    assert check_access_log(cache).status == "fail"
