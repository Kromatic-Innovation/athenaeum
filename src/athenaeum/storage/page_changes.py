# SPDX-License-Identifier: Apache-2.0
"""Tells a command that it changed a page or a note, so that it refreshes the index.

Every engine that changes a file of a store calls :func:`note` (one file) or
:func:`note_tree` (git moved the working tree). Outside a :func:`recording` block both
do nothing.

The state is the process's, not the context's: a compile writes from worker threads,
which do not inherit a context variable.

Layering: L0 leaf of the storage package; imports nothing from it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

__all__ = ["note", "note_tree", "pending", "recording", "settled"]


class _Recorder:
    def __init__(self, on_change: Callable[[], None], every: bool) -> None:
        self.on_change = on_change
        self.every = every
        self.pending = False


_LOCK = threading.Lock()
_RECORDER: _Recorder | None = None


@contextmanager
def recording(on_change: Callable[[], None], *, every: bool = False) -> Iterator[None]:
    """Record changes until the block ends.

    *on_change* is called before the first change, and before the first one after each
    :func:`settled`; with *every*, before each change. It must not raise and must not
    change a page.
    """
    global _RECORDER
    with _LOCK:
        outer, _RECORDER = _RECORDER, _Recorder(on_change, every)
    try:
        yield
    finally:
        with _LOCK:
            _RECORDER = outer


def note(name: str) -> None:
    """The file *name* is about to be written or removed.

    Only a file an index can hold counts: a Markdown file whose name does not start
    with ``_`` or ``.``. One that turns out not to be indexed costs one comparison.
    """
    leaf = name.rpartition("/")[2]
    if leaf.endswith(".md") and leaf[0] not in "._":
        note_tree()


def note_tree() -> None:
    """Any file of a store may be about to change."""
    recorder = _RECORDER
    if recorder is None or (recorder.pending and not recorder.every):
        return
    with _LOCK:
        if recorder.pending and not recorder.every:
            return
        recorder.pending = True
        recorder.on_change()


def pending() -> bool:
    """Whether this command changed something since the index was last refreshed."""
    recorder = _RECORDER
    return recorder is not None and recorder.pending


def settled() -> None:
    """The index holds every change noted so far."""
    recorder = _RECORDER
    if recorder is not None:
        with _LOCK:
            recorder.pending = False
