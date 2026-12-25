# SPDX-License-Identifier: Apache-2.0
"""The cut-off check and the write are one step for every writer (athenaeum#4199)."""

from __future__ import annotations

import errno
import fcntl
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from athenaeum.storage import local, paths
from athenaeum.storage.backend import Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.filestore import append_line_durable


def _ledger(path: Path) -> local.Ledger:
    return local.ledger("audit_log", override=path)


def test_an_append_in_progress_is_not_taken_for_a_cut_off_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "audit.jsonl"
    _ledger(path).append({"n": 0})
    real = os.write
    one_write_at_a_time = threading.Lock()  # what the kernel does for O_APPEND
    half_written, other_at_write = threading.Event(), threading.Event()

    def write(fd: int, data: bytes) -> int:
        if not (path.exists() and os.path.sameopenfile(fd, probe)):
            return real(fd, data)
        if threading.current_thread().name != "slow":
            other_at_write.set()
            with one_write_at_a_time:
                return real(fd, data)
        with one_write_at_a_time:
            half = len(data) // 2
            real(fd, data[:half])
            half_written.set()
            other_at_write.wait(0.5)  # a reader sees a line with no newline here
            rest = data[half:]
            while rest:
                rest = rest[real(fd, rest) :]
            return len(data)

    probe = os.open(path, os.O_RDONLY)
    monkeypatch.setattr(os, "write", write)
    slow = threading.Thread(target=_ledger(path).append, args=({"n": 1},), name="slow")
    slow.start()
    assert half_written.wait(5)
    _ledger(path).append({"n": 2})
    slow.join(5)
    monkeypatch.undo()
    os.close(probe)

    assert path.read_bytes() == b'{"n": 0}\n{"n": 1}\n{"n": 2}\n'


@pytest.fixture
def held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A ledger ending in a cut-off line, whose file another writer never lets go."""
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"n": 0}\n{"n"')
    monkeypatch.setattr(local, "_APPEND_LOCK_SECONDS", 0.05)
    fd = os.open(path, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield path
    finally:
        os.close(fd)


def test_a_held_lock_delays_an_append_but_never_drops_or_joins_it(held: Path) -> None:
    writer = threading.Thread(target=_ledger(held).append, args=({"n": 1},))
    writer.start()
    writer.join(5)
    assert not writer.is_alive()
    assert held.read_bytes() == b'{"n": 0}\n{"n"\n{"n": 1}\n'


def test_the_lock_is_let_go_after_the_write(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    _ledger(path).append({"n": 0})
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def test_a_blank_line_already_in_a_ledger_costs_no_record(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"n": 0}\n\n{"n": 1}\n')
    led = _ledger(path)
    wanted = [{"n": 0}, {"n": 1}]
    assert led.read() == wanted
    assert led.read(tolerant=True) == wanted
    assert list(led.iter_reversed()) == wanted[::-1]
    led.append({"n": 2})
    assert led.read() == [*wanted, {"n": 2}]


@pytest.mark.parametrize("writer", ["append_line_durable", "files backend"])
def test_the_store_writers_wait_their_turn_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"n": 0}\n')
    if writer == "append_line_durable":

        def append(data: bytes) -> None:
            append_line_durable(path, data)

    else:
        backend = FilesBackend(tmp_path / "root")
        key = Key("ledgers", "_x.jsonl")
        backend.append(key, b'{"n": 0}\n')
        (path,) = (tmp_path / "root").rglob(key.name)

        def append(data: bytes) -> None:
            backend.append(key, data, whole_lines=True)

    real = os.write
    one_write_at_a_time = threading.Lock()
    half_written, other_at_write = threading.Event(), threading.Event()
    probe = os.open(path, os.O_RDONLY)

    def write(fd: int, data: bytes) -> int:
        if not os.path.sameopenfile(fd, probe):
            return real(fd, data)
        if threading.current_thread().name != "slow":
            other_at_write.set()
            with one_write_at_a_time:
                return real(fd, data)
        with one_write_at_a_time:
            half = len(data) // 2
            real(fd, data[:half])
            half_written.set()
            other_at_write.wait(0.5)
            rest = data[half:]
            while rest:
                rest = rest[real(fd, rest) :]
            return len(data)

    monkeypatch.setattr(os, "write", write)
    slow = threading.Thread(target=append, args=(b'{"n": 1}\n',), name="slow")
    slow.start()
    assert half_written.wait(5)
    append(b'{"n": 2}\n')
    slow.join(5)
    monkeypatch.undo()
    os.close(probe)

    assert path.read_bytes() == b'{"n": 0}\n{"n": 1}\n{"n": 2}\n'


def _timed_turn(fd: int, *wait: float) -> float:
    started = time.monotonic()
    with paths.append_turn(fd, *wait):
        pass
    return time.monotonic() - started


def test_the_wait_is_bounded_and_is_not_paid_twice(held: Path) -> None:
    fd = os.open(held, os.O_RDONLY)
    try:
        assert 1.9 < _timed_turn(fd) < 6  # the default, against a lock never let go
        assert _timed_turn(fd) < 0.5
        paths._append_stuck.clear()
        assert 0.25 < _timed_turn(fd, 0.3) < 1.5
    finally:
        os.close(fd)


def test_the_ledger_waits_two_seconds_at_most() -> None:
    assert local._APPEND_LOCK_SECONDS == 2.0


@pytest.mark.parametrize("fails", ["every call", "unlock only"])
def test_a_failing_flock_never_fails_an_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    real = fcntl.flock

    def flock(fd: int, operation: int) -> None:
        if fails == "every call" or operation == fcntl.LOCK_UN:
            raise OSError(errno.ENOTSUP, "no locks here")
        real(fd, operation)

    monkeypatch.setattr(fcntl, "flock", flock)
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"n": 0}\n{"n"')
    _ledger(path).append({"n": 1})
    append_line_durable(path, b'{"n": 2}\n')
    assert path.read_bytes() == b'{"n": 0}\n{"n"\n{"n": 1}\n{"n": 2}\n'
