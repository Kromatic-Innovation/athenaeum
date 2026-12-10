# SPDX-License-Identifier: Apache-2.0
"""The access decision log: content-free, hash-chained, fail-closed (athenaeum#3291)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest

from athenaeum.access import (
    AuditUnwritable,
    Reason,
    Right,
    append_decision,
    export_head,
    log_decision,
    should_log,
    verify_chain,
)
from athenaeum.access import audit as audit_mod
from athenaeum.cli import main
from athenaeum.storage import local

SECRET = "the-confidential-diagnosis-text"


@pytest.fixture
def cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("decision-cache")


def _add(cache: Path, n: int = 1, **over: Any) -> None:
    for i in range(n):
        fields: dict[str, Any] = {
            "right": Right.WRITE,
            "outcome": "granted",
            "reason": Reason.GRANTED,
            "principal": "person:alice",
            "kind": "person",
            "resource": f"people/page-{i}",
            "store_id": "main-store",
            "request_id": f"req-{i}",
            "channel": "cli",
        }
        fields.update(over)
        append_decision(cache_dir=cache, **fields)


def _file(cache: Path, chain: str = "main") -> Path:
    return cache / "access-decisions" / f"{chain}.jsonl"


def test_rows_hold_exactly_the_issue_fields(cache: Path) -> None:
    _add(cache)
    (row,) = local.ledger("access_decision_log", cache_dir=cache, key="main").read()
    assert tuple(row) == tuple(sorted(row))  # canonical: sorted keys
    assert set(row) == set(audit_mod.FIELDS)
    assert row["seq"] == 1 and row["prev"] == audit_mod.GENESIS
    assert row["right"] == "write" and row["reason"] == "granted"


def test_content_never_reaches_the_ledger(cache: Path) -> None:
    for field in ("resource", "principal", "reason_ref", "store_id", "request_id", "host"):
        with pytest.raises(ValueError):
            _add(cache, **{field: SECRET + " with spaces and more text"})
    with pytest.raises(ValueError):
        _add(cache, resource="x" * 300)
    with pytest.raises(TypeError):  # no free-text field exists to carry a body
        append_decision(  # type: ignore[call-arg]
            right="read", outcome="granted", reason="granted", cache_dir=cache, body=SECRET
        )
    with pytest.raises(ValueError):
        _add(cache, resource={"text": SECRET})
    with pytest.raises(ValueError):
        _add(cache, reason="because " + SECRET)
    _add(cache, 2)
    assert SECRET.encode() not in _file(cache).read_bytes()
    # A rejected row wrote nothing: the chain still verifies with only the two good rows.
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 2


def test_chain_verifies_and_head_matches(cache: Path) -> None:
    _add(cache, 4)
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 4
    assert export_head(cache_dir=cache) == result.head
    assert verify_chain(cache_dir=cache, expect_head=result.head).ok
    assert not verify_chain(cache_dir=cache, expect_head="0" * 64).ok


def test_empty_chain_is_ok(cache: Path) -> None:
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 0 and result.head == audit_mod.GENESIS


def test_editing_a_row_is_detected(cache: Path) -> None:
    _add(cache, 4)
    path = _file(cache)
    lines = path.read_text().splitlines()
    row = json.loads(lines[1])
    row["outcome"] = "denied"
    lines[1] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    path.write_text("\n".join(lines) + "\n")
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 3  # the row after the edit no longer chains


def test_editing_bytes_without_changing_values_is_detected(cache: Path) -> None:
    _add(cache, 2)
    path = _file(cache)
    lines = path.read_text().splitlines()
    lines[0] = lines[0].replace(",", ", ", 1)
    path.write_text("\n".join(lines) + "\n")
    assert verify_chain(cache_dir=cache).bad_seq == 1


def test_removing_a_row_is_detected(cache: Path) -> None:
    _add(cache, 4)
    path = _file(cache)
    lines = path.read_text().splitlines()
    del lines[1]
    path.write_text("\n".join(lines) + "\n")
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 2


def test_removing_the_first_row_is_detected(cache: Path) -> None:
    _add(cache, 3)
    path = _file(cache)
    path.write_text("\n".join(path.read_text().splitlines()[1:]) + "\n")
    assert verify_chain(cache_dir=cache).bad_seq == 1


def test_dropping_the_tail_needs_the_saved_head(cache: Path) -> None:
    _add(cache, 3)
    head = export_head(cache_dir=cache)
    path = _file(cache)
    path.write_text("\n".join(path.read_text().splitlines()[:-1]) + "\n")
    assert verify_chain(cache_dir=cache).ok  # the file alone cannot know
    assert not verify_chain(cache_dir=cache, expect_head=head).ok


def test_garbage_line_is_detected(cache: Path) -> None:
    _add(cache, 2)
    with _file(cache).open("a") as fh:
        fh.write("not json\n")
    result = verify_chain(cache_dir=cache)
    assert not result.ok and result.bad_seq == 3


def test_write_failure_raises(cache: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: Any, data: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(local.Ledger, "append_line", boom)
    with pytest.raises(AuditUnwritable) as info:
        _add(cache)
    assert info.value.reason is Reason.AUDIT_UNWRITABLE


def test_unwritable_location_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(AuditUnwritable):
        _add(blocker / "cache")


def test_vault_and_sensitive_reads_cannot_be_configured_off() -> None:
    assert should_log(Right.READ, "granted", vault=True, audit_reads=False)
    assert should_log(Right.READ, "denied", vault=True, audit_reads=False)
    assert should_log("read", "granted", sensitive=True, audit_reads=False)
    assert not should_log(Right.READ, "granted", audit_reads=False)
    assert should_log(Right.READ, "granted", audit_reads=True)


def test_writes_acts_refusals_and_break_glass_are_always_logged() -> None:
    for right in Right:
        if right is not Right.READ:
            assert should_log(right, "granted", audit_reads=False)
    for right in Right.ACTS:
        assert should_log(right, "granted", audit_reads=False)
    assert should_log(Right.READ, "denied", audit_reads=False)
    assert should_log(
        Right.READ, "granted", reason=Reason.GRANTED_BREAK_GLASS, audit_reads=False
    )
    with pytest.raises(ValueError):
        should_log(Right.READ, "maybe")


def test_log_decision_applies_should_log(cache: Path) -> None:
    base: dict[str, Any] = {"reason": Reason.GRANTED, "cache_dir": cache, "resource": "a/b"}
    assert log_decision(right=Right.READ, outcome="granted", audit_reads=False, **base) is None
    assert not _file(cache).exists()
    assert log_decision(right=Right.READ, outcome="granted", vault=True, audit_reads=False, **base)
    assert log_decision(right=Right.ERASE, outcome="granted", audit_reads=False, **base)
    assert verify_chain(cache_dir=cache).rows == 2


def test_chains_are_separate(cache: Path) -> None:
    _add(cache, 2, chain="main")
    _add(cache, 3, chain="queue-a-to-b")
    assert verify_chain("main", cache_dir=cache).rows == 2
    assert verify_chain("queue-a-to-b", cache_dir=cache).rows == 3
    assert export_head("main", cache_dir=cache) != export_head("queue-a-to-b", cache_dir=cache)
    path = _file(cache, "queue-a-to-b")
    path.write_text(path.read_text().replace("granted", "denied", 1))
    assert verify_chain("main", cache_dir=cache).ok
    assert not verify_chain("queue-a-to-b", cache_dir=cache).ok


@pytest.mark.parametrize("name", ["", "../x", "A", ".hidden", "a b", "x" * 65, "a/b"])
def test_chain_name_is_validated(cache: Path, name: str) -> None:
    with pytest.raises(ValueError):
        _add(cache, chain=name)
    with pytest.raises(ValueError):
        verify_chain(name, cache_dir=cache)


def test_concurrent_writers_keep_one_chain(cache: Path) -> None:
    errors: list[BaseException] = []

    def work(n: int) -> None:
        try:
            _add(cache, 10, principal=f"person:w{n}")
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    result = verify_chain(cache_dir=cache)
    assert result.ok and result.rows == 60


def test_file_is_private(cache: Path) -> None:
    _add(cache)
    assert _file(cache).stat().st_mode & 0o777 == 0o600


def test_facade_access_audit_rows_do_not_break_the_chain(cache: Path) -> None:
    local.ledger("access_audit", cache_dir=cache).append({"op": "read", "outcome": "granted"})
    _add(cache, 2)
    assert verify_chain(cache_dir=cache).ok


def test_cli_verify_and_export_head(cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _add(cache, 3)
    assert main(["access", "log", "export-head", "--cache-dir", str(cache)]) == 0
    head = capsys.readouterr().out.strip()
    assert head == export_head(cache_dir=cache)
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 0
    assert "3 row(s)" in capsys.readouterr().out
    assert (
        main(["access", "log", "verify", "--cache-dir", str(cache), "--expect-head", head]) == 0
    )
    path = _file(cache)
    lines = path.read_text().splitlines()
    del lines[1]
    path.write_text("\n".join(lines) + "\n")
    capsys.readouterr()
    assert main(["access", "log", "verify", "--cache-dir", str(cache)]) == 1
    assert "seq 2" in capsys.readouterr().err


def test_cli_chain_option_and_bad_name(cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _add(cache, 2, chain="pair-x")
    assert main(["access", "log", "verify", "--chain", "pair-x", "--cache-dir", str(cache)]) == 0
    assert main(["access", "log", "verify", "--chain", "Bad Name", "--cache-dir", str(cache)]) == 2


def test_tool_call_rows_carry_request_id() -> None:
    from athenaeum.audit_log import build_audit_record

    row = build_audit_record(tool_name="recall", outcome="ok", request_id="req-7")
    assert row["request_id"] == "req-7"
    assert build_audit_record(tool_name="recall", outcome="ok")["request_id"] is None
