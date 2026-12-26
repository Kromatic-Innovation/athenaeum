# SPDX-License-Identifier: Apache-2.0
"""Who opened an access ledger: a record for the tests that expect nothing to change.

``test_the_command_changes_nothing`` has failed with an empty ``access-audit.jsonl`` in
its own cache folder, which the command under test does not open when run alone. This
keeps, for the running test, the call stack and thread of every open or replacement of
an access ledger file in this process, and ``conftest`` prints it when a "changes
nothing" test fails. It records and changes nothing else. A subprocess is not seen.

Also :func:`join_lease_threads`, for tests that start a lease's renewal thread.
"""

from __future__ import annotations

import functools
import os
import threading
import traceback
from collections import deque
from collections.abc import Callable, Collection
from typing import Any

#: The files of the two access ledgers, their segments and locks included.
_LEDGER_NAMES = ("access-audit", "access-decisions")
_LEASE_THREAD_PREFIX = "athenaeum-lease-"

_entries: deque[str] = deque(maxlen=50)
_current = "-"
_installed = False


def _note(how: str, path: object) -> None:
    text = os.fspath(path)  # type: ignore[arg-type]
    if not any(name in text for name in _LEDGER_NAMES):
        return
    thread = threading.current_thread()
    born = getattr(thread, "_athenaeum_born", None)
    stack = traceback.extract_stack(limit=30)[:-2]
    _entries.append(
        f"{how} {text}\n"
        f"  existed before: {os.path.exists(text)}; ATHENAEUM_CACHE_DIR="
        f"{os.environ.get('ATHENAEUM_CACHE_DIR')}\n"
        f"  thread={thread.name} daemon={thread.daemon} first seen after test={born}\n"
        f"  test running={_current}\n" + "".join(traceback.format_list(stack))
    )


def _recording(real: Callable[..., Any], how: str, path_at: int) -> Callable[..., Any]:
    @functools.wraps(real)  # a test reads the signature of what is wrapped
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        _note(how, args[path_at])
        return real(*args, **kwargs)

    return wrapper


def _install() -> None:
    global _installed
    if _installed:
        return
    from athenaeum.storage import local

    local._open_append = _recording(local._open_append, "open for append", 1)
    local._write_atomic = _recording(local._write_atomic, "replace", 0)
    _installed = True


def begin(nodeid: str) -> None:
    """Start the record of the test *nodeid*."""
    global _current
    _install()
    _current = nodeid
    _entries.clear()


def end(nodeid: str) -> None:
    """Note which test each thread still alive was first seen after."""
    for thread in threading.enumerate():
        if thread is threading.main_thread():
            continue
        if not hasattr(thread, "_athenaeum_born"):
            thread._athenaeum_born = nodeid  # type: ignore[attr-defined]


def report() -> str:
    """The opens recorded for the running test, and the threads alive now."""
    threads = "\n".join(
        f"  {t.name} daemon={t.daemon} first seen after test="
        f"{getattr(t, '_athenaeum_born', '(this one)')}"
        for t in threading.enumerate()
    )
    opens = "\n".join(_entries) or "none by this process (a subprocess is not recorded)\n"
    return f"access ledger opens during {_current}:\n{opens}\nthreads alive:\n{threads}\n"


def lease_threads() -> set[threading.Thread]:
    """The lease renewal threads alive now."""
    return {t for t in threading.enumerate() if t.name.startswith(_LEASE_THREAD_PREFIX)}


def join_lease_threads(
    timeout: float = 5.0, *, before: Collection[threading.Thread] = ()
) -> list[str]:
    """Join every lease renewal thread not in *before*; the names of those still running.

    *before* is :func:`lease_threads` at the start of the test: a thread an earlier test
    in the same process left behind is not this test's.
    """
    running = []
    for thread in threading.enumerate():
        if thread.name.startswith(_LEASE_THREAD_PREFIX) and thread not in before:
            thread.join(timeout)
            if thread.is_alive():
                running.append(thread.name)
    return running
