# SPDX-License-Identifier: Apache-2.0
"""Whether the files of the decision queue can be read (athenaeum#4534).

The queue is four files in the wiki folder: the open questions, the open merge proposals and
the archive of each. A person edits them, so one of them can come back in another encoding or
with a broken byte. Taken for an empty queue, such a file would be written over; so every
reader gets its text from :func:`decode`, which refuses with :class:`QueueUnreadable`.

The four are one queue. Whoever is about to change one asks :func:`require` first: a block that
left the open file while the archive refuses it would be lost.

Layering: L4 (records). Imports :mod:`athenaeum.storage` only.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.storage import local

__all__ = [
    "QUEUE_FILES",
    "QueueUnreadable",
    "asking",
    "decode",
    "note_waits",
    "problem",
    "closed_notice",
    "problem_beside",
    "problems_beside",
    "read_from",
    "reading",
    "refuse_folder",
    "require",
    "require_to_ask",
]

QUESTIONS_FILE = "_pending_questions.md"
QUEUE_FILES = (
    QUESTIONS_FILE,
    "_pending_questions_archive.md",
    "_pending_merges.md",
    "_pending_merges_archive.md",
)


_RESTORE = "put back the last good version from git or a backup"
_RIGHTS = "give the account that runs athenaeum the right to read and write it"
_A_FILE = "put the file itself there"
_ENCODING = "save it again as UTF-8 text, or " + _RESTORE


class QueueUnreadable(OSError):
    """A queue file is there and cannot be read. The message names the file and the line, and
    never the folder or any of the text. It has no ``errno``: no note is at fault, and the
    disk may be well."""

    def __init__(self, name: str, why: str, line: int | None = None, fix: str = _RESTORE) -> None:
        where = name if line is None else f"{name}, line {line},"
        super().__init__(f"{where} cannot be read: {why}")
        self.name = name
        self.line = line
        #: What a person can do about it.
        self.fix = fix


def _line_at(data: bytes, offset: int) -> int:
    before = data[:offset].replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return before.count(b"\n") + 1


def decode(name: str, data: bytes) -> str:
    """*data* of the file *name* as text.

    Raises:
        QueueUnreadable: *name* is a queue file and *data* is not UTF-8 text. UTF-16 without a
            byte-order mark is valid UTF-8 with a NUL beside every character, and reads as a
            queue with no question in it, so a NUL at the very start counts too. One further
            on is a character a note brought along, and concerns its question only.
    """
    if name not in QUEUE_FILES:
        return data.decode("utf-8")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            raise QueueUnreadable(name, "it is UTF-16, not UTF-8 text", 1, _ENCODING) from None
        fix = f"correct that line, or {_RESTORE}"
        line = _line_at(data, exc.start)
        raise QueueUnreadable(name, "it is not UTF-8 text", line, fix) from None
    if b"\0" in data[:4]:
        raise QueueUnreadable(name, "it is not UTF-8 text", 1, _ENCODING)
    return text


@contextmanager
def reading(name: str) -> Iterator[None]:
    """Within this context the system's refusal to read the queue file *name* is a
    :class:`QueueUnreadable`. A refusal of the store's own (``AccessDenied``) stays one."""
    try:
        yield
    except (QueueUnreadable, storage.AccessDenied, FileNotFoundError):
        raise
    except storage.BackendKeyError as exc:
        # A refused path is its cause. With none, the store only has no queue here.
        if name not in QUEUE_FILES or exc.__cause__ is None:
            raise
        raise QueueUnreadable(name, "it is a link out of the folder", fix=_A_FILE) from None
    except (OSError, local.LocalRefusal) as exc:
        if name not in QUEUE_FILES:
            raise
        why = getattr(exc, "strerror", None) or type(exc).__name__
        fix = _RIGHTS if isinstance(exc, PermissionError) else _RESTORE
        raise QueueUnreadable(name, str(why), fix=fix) from None


def read_from(door: Any, name: str, **where: Any) -> str | None:
    """The text of *name* read through *door*, a space or view of a store; ``None`` when it
    returns no bytes.

    Raises:
        QueueUnreadable: *name* is a queue file and cannot be read.
    """
    with reading(name):
        data = door.read(name, **where)
    return None if data is None else decode(name, data)


def _problems(files: Any, **where: Any) -> Iterator[QueueUnreadable]:
    for name in QUEUE_FILES:
        try:
            read_from(files, name, **where)
        except (FileNotFoundError, storage.NotFoundError, storage.BackendKeyError):
            continue  # not there, or a location that has no queue
        except QueueUnreadable as exc:
            yield exc


def problem(files: Any, **where: Any) -> QueueUnreadable | None:
    """The first queue file that is there and cannot be read through *files*, the files of a
    wiki folder (``dir_view(...).files``) or the queue of a store (``store.queue``, for which
    *where* can name the ``location``)."""
    return next(_problems(files, **where), None)


def refuse_folder(path: Path) -> None:
    """Refuse a folder that stands at *path*, the place of a queue file. A read finds no file
    there, and a write would fail once the pages of a note are written.

    Raises:
        QueueUnreadable: it is a folder.
    """
    if path.name in QUEUE_FILES and local.probe(path).is_dir:
        raise QueueUnreadable(path.name, "a folder is in its place", fix=_A_FILE)


#: What :func:`_stamp` said of each file the last time its text could be read.
_READ_BEFORE: dict[Path, tuple[Any, ...]] = {}


def _stamp(path: Path) -> tuple[Any, ...] | None:
    """Changes when the file at *path* does, its permissions included; ``None`` when there is
    no such file on disk."""
    found = local.probe(path)
    if not found.is_file or found.ctime_ns is None:
        return None
    return found.resolved, found.ino, found.size, found.mtime_ns, found.ctime_ns


def problems_beside(path: Path) -> list[QueueUnreadable]:
    """Every file that cannot be read of the queue that the queue file *path* belongs to. A
    folder that cannot be opened is a queue that cannot be read.

    Asked before each change of the queue, so a file that could be read and has not changed
    since is not read again: a pass over many answers would read every archive for each."""
    found = []
    try:
        with reading(path.name):
            files = storage.dir_view(path.parent).files
    except QueueUnreadable as exc:
        return [exc]
    for name in QUEUE_FILES:
        place = path.parent / name
        try:
            with reading(name):
                refuse_folder(place)
                stamp = _stamp(place)  # before the read, so a write in between is seen
            if stamp is not None and _READ_BEFORE.get(place) == stamp:
                continue
            _READ_BEFORE.pop(place, None)
            read_from(files, name)
            if stamp is not None:
                _READ_BEFORE[place] = stamp
        except (FileNotFoundError, storage.NotFoundError, storage.BackendKeyError):
            continue  # not there, or a location that has no queue
        except QueueUnreadable as exc:
            found.append(exc)
    return found


def problem_beside(path: Path) -> QueueUnreadable | None:
    """The first of :func:`problems_beside`."""
    return next(iter(problems_beside(path)), None)


def closed_notice(path: Path) -> str:
    """One line for the owner when :func:`problem_beside` finds something, else ``""``."""
    if (found := problem_beside(path)) is None:
        return ""
    return (
        f"The decision queue is closed: wiki/{found}. Until it is repaired no question is asked "
        "and no answer applied; `athenaeum doctor` says what to do"
    )


def require(path: Path) -> None:
    """Refuse to go on when *path* is a queue file and any file of its queue cannot be read.

    Raises:
        QueueUnreadable: as :func:`problem` returns it.
    """
    if path.name not in QUEUE_FILES:
        return
    if (found := problem_beside(path)) is not None:
        raise found


# A compile writes its pages before it raises the questions about them. While the queue is
# closed that order would use the note up, so the compile asks here before its first page.
_ASKING: ContextVar[tuple[Path, set[str]] | None] = ContextVar("athenaeum_asking", default=None)


@contextmanager
def asking(pending_path: Path) -> Iterator[set[str]]:
    """Within this context :func:`require_to_ask` looks at the queue of *pending_path*. Yields
    the refs of the notes that could not ask, filled as they are met."""
    waiting: set[str] = set()
    token = _ASKING.set((pending_path, waiting))
    try:
        yield waiting
    finally:
        _ASKING.reset(token)


def note_waits(ref: str) -> None:
    """Record that the note *ref* waits for the queue."""
    if (held := _ASKING.get()) is not None:
        held[1].add(ref)


def require_to_ask(ref: str | None = None) -> None:
    """Refuse when a question is about to come of the note *ref* and cannot be put in the queue.

    Raises:
        QueueUnreadable: a file of the queue cannot be read.
    """
    if (held := _ASKING.get()) is None:
        return
    if (found := problem_beside(held[0])) is not None:
        if ref is not None:
            note_waits(ref)
        raise found
