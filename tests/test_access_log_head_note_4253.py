# SPDX-License-Identifier: Apache-2.0
"""A head record rewritten by an older release can be put right (athenaeum#4253)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import claude_code_lifecycle
from athenaeum.access import audit as audit_mod
from athenaeum.access import log_status, reseal_chain, verify_chain
from athenaeum.cli import main
from athenaeum.doctor import check_access_log
from athenaeum.storage import holds_lock, ledger_bounds, local
from tests.test_access_ledger_bounds_4171 import _rotating, _row, _segmented

NOTE = "lost its archive note"


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cache"
    path.mkdir()
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(path))
    _rotating(monkeypatch)
    return path


def _head() -> local.State:
    return local.state("access_decision_head", key="main")


def _old_append(cache: Path) -> None:
    """An append as a release without log archiving made it: no ``start`` saved."""
    _row(cache)
    value = dict(_head().get().value)
    value.pop("start", None)
    _head().put(value, expect=local.ANY)


def _archived(cache: Path, mode: str = "archive") -> ledger_bounds.Bounds:
    bounds = ledger_bounds.Bounds(max_bytes=5000, max_age_days=0, at_limit=mode)
    _segmented(cache, 30, bounds)
    assert verify_chain(cache_dir=cache).start_seq > 0
    return bounds


def _log_cli(cache: Path, *args: str) -> int:
    return main(["access", "log", *args, "--cache-dir", str(cache)])


@pytest.mark.parametrize("mode", ["archive", "drop"])
@pytest.mark.parametrize("appends", [["old"], ["old"] * 3, ["old", "new", "old", "new"]])
def test_the_note_is_named_and_restored(
    cache: Path, capsys: pytest.CaptureFixture[str], mode: str, appends: list[str]
) -> None:
    _archived(cache, mode)
    removed = verify_chain(cache_dir=cache).start_seq
    for kind in appends:
        _old_append(cache) if kind == "old" else _row(cache)
    result = verify_chain(cache_dir=cache)
    assert (result.ok, result.head_note_lost) == (False, True) and NOTE in str(result.problem)
    status = log_status(cache_dir=cache)
    assert (status.state, status.refuses, status.head_note_lost) == ("broken", False, True)
    checked = check_access_log(cache)
    assert checked.status == "fail" and "still writing; restart it" in checked.detail
    assert _log_cli(cache, "verify") == 4
    assert "damaged" in claude_code_lifecycle.access_log_warning()
    before = (cache / "access-decisions" / "main.jsonl").read_bytes()
    capsys.readouterr()
    assert _log_cli(cache, "reseal") == 0
    said = capsys.readouterr().out
    assert "would restore" in said and "Stop here if you did not archive" in said
    kind = "DROPPED" if mode == "drop" else "archived"
    assert f"seq 1-{removed} {kind}" in said and "newest removal recorded 2" in said
    assert (cache / "access-decisions" / "main.jsonl").read_bytes() == before
    assert _log_cli(cache, "reseal", "--apply") == 0
    assert _head().get().value["start"][0] == removed
    assert verify_chain(cache_dir=cache).ok and log_status(cache_dir=cache).state == "sealed"
    last = json.loads((cache / "access-decisions" / "main.jsonl").read_text().splitlines()[-1])
    assert (last["resource"], last["reason_ref"]) == (
        "access-log:repair",
        f"repair/start:{removed}",
    )


def test_only_verify_and_reseal_read_the_archive(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bounds = _archived(cache)
    _old_append(cache)
    read: list[str] = []

    def unreadable(self: local.Ledger, *args: object) -> None:
        read.append(self.path.name)
        raise OSError("unreadable")

    monkeypatch.setattr(local.Ledger, "digest", unreadable)
    monkeypatch.setattr(local.Ledger, "iter_gzip_lines", unreadable)
    for packed in (cache / "access-decision-archive").glob("*.gz"):
        packed.chmod(0)
    assert log_status(cache_dir=cache).head_note_lost
    assert check_access_log(cache).status == "fail"
    assert "damaged" in claude_code_lifecycle.access_log_warning()
    _row(cache, bounds)
    _segmented(cache, 10, bounds)
    assert read == []


def test_the_repair_does_not_unpack_the_archive(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _archived(cache)
    _old_append(cache)

    def unpack(self: local.Ledger) -> None:
        raise AssertionError("the archive was unpacked")

    monkeypatch.setattr(local.Ledger, "iter_gzip_lines", unpack)
    assert verify_chain(cache_dir=cache).head_note_lost
    assert reseal_chain(cache_dir=cache, apply=True).applied
    assert verify_chain(cache_dir=cache).ok


def test_archiving_goes_on_after_the_restore(cache: Path) -> None:
    bounds = _archived(cache)
    _old_append(cache)
    held = verify_chain(cache_dir=cache).start_seq
    _segmented(cache, 30, bounds)  # nothing more leaves while the note is missing
    assert audit_mod.Segments(cache, "main").manifest()["start"][0] == held
    assert reseal_chain(cache_dir=cache, apply=True).applied
    _segmented(cache, 30, bounds)
    after = verify_chain(cache_dir=cache)
    assert after.ok and after.start_seq > held


def _changed_archive(cache: Path) -> None:
    packed = sorted((cache / "access-decision-archive").glob("*.gz"))[-1]
    packed.write_bytes(gzip.compress(gzip.decompress(packed.read_bytes()) + b"x\n"))


def _missing_archive(cache: Path) -> None:
    sorted((cache / "access-decision-archive").glob("*.gz"))[-1].unlink()


def _manifest_moved(cache: Path) -> None:
    log = audit_mod.Segments(cache, "main")
    manifest: dict[str, Any] = log.manifest()
    manifest["start"] = [manifest["start"][0] + 1, manifest["start"][1]]
    log._state().put(manifest, expect=local.ANY)


def _first_row_gone(cache: Path) -> None:
    log = audit_mod.Segments(cache, "main")
    path = log.closed()[0][1].path if log.closed() else log.active().path
    path.write_bytes(path.read_bytes().split(b"\n", 1)[1])


@pytest.mark.parametrize(
    "harm", [_changed_archive, _missing_archive, _manifest_moved, _first_row_gone]
)
def test_any_disagreement_stays_broken(cache: Path, harm: Any) -> None:
    _archived(cache)
    _old_append(cache)
    harm(cache)
    result = verify_chain(cache_dir=cache)
    assert (result.ok, result.head_note_lost) == (False, False)
    assert reseal_chain(cache_dir=cache, apply=True).head_start == 0
    assert "start" not in _head().get().value


@pytest.mark.parametrize("mode", ["drop", "archive"])
def test_a_removal_row_the_head_record_has_not_reached_is_refused(
    cache: Path, mode: str
) -> None:
    for _ in range(6):
        _row(cache)
    log = audit_mod.Segments(cache, "main")
    lines = log.active().path.read_bytes().splitlines(keepends=True)
    third, newest = json.loads(lines[2]), json.loads(lines[-1])
    end = third["seq"], audit_mod._hash(third)
    packed = gzip.compress(b"".join(lines[:3]))
    entry = {
        "name": log.name(1),
        "first_seq": 1,
        "start_hash": audit_mod.GENESIS,
        "last_seq": end[0],
        "last_hash": end[1],
        "newest": third["ts"],
        "mode": mode,
    }
    if mode == "archive":
        target = log.archive(entry["name"])
        target.path.parent.mkdir(parents=True, exist_ok=True)
        target.path.write_bytes(packed)
        entry["sha256"] = target.digest()
    manifest: dict[str, Any] = log.manifest()
    manifest.update(start=list(end), archives=[entry])
    log._state().put(manifest, expect=local.ANY)
    forged = audit_mod._maintenance_row(
        (newest["seq"], audit_mod._hash(newest)),
        resource=f"access-log:archive/{mode}/{entry['name']}/-",
        reason_ref=audit_mod._witness(*end),
        store_id=audit_mod._list_digest([entry]),
    )
    log.active().path.write_bytes(
        b"".join(lines[3:]) + audit_mod._canonical(forged).encode("ascii") + b"\n"
    )
    result = verify_chain(cache_dir=cache)
    assert (result.ok, result.head_note_lost) == (False, False)
    assert reseal_chain(cache_dir=cache, apply=True).head_start == 0
    assert not verify_chain(cache_dir=cache).ok


@pytest.mark.parametrize("harm", [_missing_archive, _first_row_gone])
def test_doctor_never_advises_an_apply_that_would_do_nothing(cache: Path, harm: Any) -> None:
    _archived(cache)
    _old_append(cache)
    harm(cache)
    checked = check_access_log(cache)
    assert checked.status == "fail" and "--apply" not in str(checked.fix)


# -- each source the restore rests on (athenaeum#4253) -----------------------------------


def _agreeing(cache: Path, **newest: Any) -> tuple[int, str]:
    """A lost note built by hand, everything agreeing but what *newest* changes in the
    newest archive entry; the removal row is made for the entries as they then are."""
    for _ in range(6):
        _row(cache)
    log = audit_mod.Segments(cache, "main")
    lines = log.active().path.read_bytes().splitlines(keepends=True)
    third, last = json.loads(lines[2]), json.loads(lines[-1])
    end = third["seq"], audit_mod._hash(third)
    entry = {
        "name": log.name(1),
        "first_seq": 1,
        "start_hash": audit_mod.GENESIS,
        "last_seq": end[0],
        "last_hash": end[1],
        "newest": third["ts"],
        "mode": "drop",
        **newest,
    }
    manifest: dict[str, Any] = log.manifest()
    manifest.update(start=list(end), archives=[entry])
    log._state().put(manifest, expect=local.ANY)
    removal = audit_mod._maintenance_row(
        (last["seq"], audit_mod._hash(last)),
        resource=f"access-log:archive/drop/{entry['name']}/-",
        reason_ref=audit_mod._witness(*end),
        store_id=audit_mod._list_digest([entry]),
    )
    log.active().path.write_bytes(
        b"".join(lines[3:]) + audit_mod._canonical(removal).encode("ascii") + b"\n"
    )
    # the head record covers the removal row and names no start, as an older writer saves it
    _head().put({"seq": removal["seq"], "hash": audit_mod._hash(removal)}, expect=local.ANY)
    return end


def _newest_entry_differs(cache: Path) -> None:
    _agreeing(cache, last_seq=2)


def _first_retained_row_differs(cache: Path) -> None:
    _agreeing(cache)
    path = audit_mod.Segments(cache, "main").active().path
    path.write_bytes(path.read_bytes().split(b"\n", 1)[1])


def _no_removal_row(cache: Path) -> None:
    _agreeing(cache)
    path = audit_mod.Segments(cache, "main").active().path
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))


def _lost(cache: Path) -> tuple[int, str] | None:
    return audit_mod._lost_start("main", cache)


def test_the_sources_built_by_hand_agree(cache: Path) -> None:
    end = _agreeing(cache)
    assert _lost(cache) == end
    assert verify_chain(cache_dir=cache).head_note_lost


@pytest.mark.parametrize(
    "disagree", [_newest_entry_differs, _first_retained_row_differs, _no_removal_row]
)
def test_each_source_is_needed(cache: Path, disagree: Any) -> None:
    disagree(cache)
    assert _lost(cache) is None


def test_a_note_that_is_there_is_not_overwritten(cache: Path) -> None:
    _agreeing(cache)
    value = {**_head().get().value, "start": [1, "0" * 64]}
    _head().put(value, expect=local.ANY)

    assert _lost(cache) is None
    reseal_chain(cache_dir=cache, apply=True)

    assert _head().get().value["start"] == [1, "0" * 64]


def test_no_note_is_restored_in_a_log_verify_finds_otherwise_wrong(cache: Path) -> None:
    _agreeing(cache)
    path = audit_mod.Segments(cache, "main").active().path
    lines = path.read_bytes().splitlines(keepends=True)
    lines[1] = lines[1].replace(b"person:alice", b"person:mallory")  # not a first row
    path.write_bytes(b"".join(lines))
    assert _lost(cache) is not None  # the sources the restore reads still agree
    assert not verify_chain(cache_dir=cache).head_note_lost

    reseal_chain(cache_dir=cache, apply=True)

    assert "start" not in _head().get().value


def test_a_log_that_moved_during_the_reseal_is_not_repaired(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _agreeing(cache)
    real = audit_mod._lost_start
    calls: list[str] = []

    def move(chain: str, cache_dir: Any) -> Any:
        found = real(chain, cache_dir)
        calls.append(chain)
        if len(calls) == 2:  # under the restore's own locks: a row the head does not cover
            log = audit_mod.Segments(cache, "main").active()
            last = json.loads(log.path.read_bytes().splitlines()[-1])
            row = audit_mod._maintenance_row(
                (last["seq"], audit_mod._hash(last)),
                resource="access-log:reseal",
                reason_ref="moved",
            )
            log.append_line(audit_mod._canonical(row) + "\n")
        return found

    monkeypatch.setattr(audit_mod, "_lost_start", move)

    with pytest.raises(audit_mod.AuditUnwritable):
        reseal_chain(cache_dir=cache, apply=True)

    assert "start" not in _head().get().value


@pytest.mark.parametrize("newline", [True, False], ids=["whole", "no-newline"])
def test_a_complete_newest_unsealed_row_is_never_removed(
    cache: Path, newline: bool
) -> None:
    """athenaeum#4199: unsealed is not damaged."""
    for _ in range(3):
        _row(cache)
    before = dict(_head().get().value)
    _row(cache)
    _head().put(before, expect=local.ANY)  # the newest row is past the head record
    path = audit_mod.Segments(cache, "main").active().path
    newest = path.read_bytes().splitlines()[-1]
    if not newline:
        path.write_bytes(path.read_bytes().rstrip(b"\n"))

    assert reseal_chain(cache_dir=cache, apply=True).ok

    assert newest in path.read_bytes().splitlines()


@pytest.mark.parametrize("step", ["verify", "reseal"])
def test_archives_are_hashed_before_the_append_lock_is_taken(
    cache: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    _archived(cache)
    _old_append(cache)
    held: list[bool] = []
    real = local.Ledger.digest

    def digest(self: local.Ledger) -> Any:
        held.append(holds_lock("access_decision_lock", cache_dir=cache))
        return real(self)

    monkeypatch.setattr(local.Ledger, "digest", digest)

    if step == "verify":
        assert verify_chain(cache_dir=cache).head_note_lost
    else:
        assert reseal_chain(cache_dir=cache, apply=True).applied

    assert held and not any(held)


@pytest.mark.parametrize("step", ["verify", "reseal"])
def test_the_archive_lock_is_held_while_an_archive_is_hashed(
    cache: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    _archived(cache)
    _old_append(cache)
    held: list[bool] = []
    real = local.Ledger.digest

    def digest(self: local.Ledger) -> Any:
        held.append(holds_lock("access_ledger_archive_lock", cache_dir=cache))
        return real(self)

    monkeypatch.setattr(local.Ledger, "digest", digest)

    if step == "verify":
        assert verify_chain(cache_dir=cache).head_note_lost
    else:
        assert reseal_chain(cache_dir=cache, apply=True).applied

    assert held and all(held)


def test_the_reseal_checks_the_archives_itself(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An archive changed after ``verify`` looked at it restores nothing."""
    _archived(cache)
    _old_append(cache)
    real = audit_mod.verify_chain

    def then_change(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        if found.head_note_lost:
            _changed_archive(cache)
        return found

    monkeypatch.setattr(audit_mod, "verify_chain", then_change)

    reseal_chain(cache_dir=cache, apply=True)

    assert "start" not in _head().get().value


def test_verify_reports_a_changed_archive_when_nothing_else_is_wrong(cache: Path) -> None:
    _archived(cache)
    assert verify_chain(cache_dir=cache).ok
    _changed_archive(cache)

    result = verify_chain(cache_dir=cache)

    assert result.ok is False
    assert "is not the file that was archived" in str(result.problem)
