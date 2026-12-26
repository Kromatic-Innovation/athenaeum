# SPDX-License-Identifier: Apache-2.0
"""One path primitive for containment and safe opens (athenaeum#3505, epic athenaeum#3221).

Every "is this path inside that root" decision and every open of a name beneath
a root in the storage package goes through this module. It replaces three
string-based checks that each re-resolved the path after deciding:

* a check on the *string* of a resolved path disagrees with a writer that
  resolves the same text again (case aliases on a case-insensitive filesystem;
  a symlink followed by ``..``, which ``Path.resolve`` and ``os.path.normpath``
  order differently);
* a check followed by an ``open`` by path leaves a window in which a component
  is swapped for a symlink.

The primitive instead walks directory file descriptors one component at a time
and hands the caller the **object it then uses**: an open parent directory
descriptor and a leaf name. Containment is decided by ``(st_dev, st_ino)``
identity of opened ancestors, never by comparing strings.

* :func:`resolve_beneath` -- walk a relative name beneath a root descriptor.
  ``O_NOFOLLOW`` on every component, ``..`` pops the descriptor stack (never
  textual), never above the root, the final component is never followed.
  ``external_roots`` names directories a symlinked component may lead into.
* :func:`open_dir_beneath` -- the same walk, ending in a directory descriptor.
* :func:`is_within` / :func:`is_within_path` -- identity containment.
* :func:`names_within` -- containment in several roots at once, with the names that
  lead from each root down to the path.
* :func:`names_beneath` -- the names that lead from a root descriptor down to a
  directory descriptor, found by inode.
* :func:`follow_leaf` / :func:`chase_leaf` -- resolve a symlinked *leaf* by
  identity, for the places that deliberately follow a link to a file.
* :func:`remove_empty_dirs_under` -- remove a chain of empty directories with
  ``unlinkat(AT_REMOVEDIR)`` relative to a no-follow descriptor walk.
* :func:`physical_normalize` -- the one place a ``..`` is collapsed lexically,
  and only after proving that the kernel agrees.

POSIX only (macOS and Linux). Python does not expose ``openat2``; the
per-component ``dir_fd`` walk is the portable equivalent. Residual limit: a
file *name* created in a directory between the walk and the caller's use is the
caller's own race to handle with ``O_EXCL``/``O_NOFOLLOW``; what cannot happen
is a swapped directory component redirecting that use.

Layering: tier 0 foundation. Standard library only.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import stat as stat_mod
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import PurePath
from typing import Any

__all__ = [
    "PathRefused",
    "SymlinkRefused",
    "DirectoryReplaced",
    "append_turn",
    "chase_leaf",
    "follow_leaf",
    "identity",
    "is_within",
    "is_within_path",
    "line_break",
    "make_dir",
    "names_beneath",
    "names_within",
    "open_at",
    "open_link_dir",
    "open_dir_beneath",
    "physical_normalize",
    "remove_empty_dirs_under",
    "resolve_beneath",
]

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
#: Open a directory without following a final symlink.
_DIR_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _CLOEXEC
#: Open a directory, following the kernel's own resolution (trusted anchors).
_DIR_FOLLOW = os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC
_MAX_LINKS = 40
#: Open a directory only to pass through it or identify it: search permission is
#: enough (``O_SEARCH`` on macOS, ``O_PATH`` on Linux), read permission is not needed.
_SEARCH = getattr(os, "O_SEARCH", None) or getattr(os, "O_PATH", None)
#: ``_PC_CASE_SENSITIVE`` of Darwin's ``<sys/unistd.h>`` (absent from ``os.pathconf_names``).
_PC_CASE_SENSITIVE = 11
#: ``FS_IOC_GETFLAGS`` and ``FS_CASEFOLD_FL`` of Linux's ``<linux/fs.h>``.
_FS_IOC_GETFLAGS = 0x80086601
_FS_CASEFOLD_FL = 0x40000000
#: How many directory entries the case-folding probe looks at before giving up.
_PROBE_ENTRIES = 512

try:  # pragma: no cover - always present on the supported platforms
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


class PathRefused(ValueError):
    """The name is malformed or would leave the root (an escape, never a missing file)."""


class DirectoryReplaced(PathRefused):
    """The directory named is not the one the caller pinned: another took its name."""


class SymlinkRefused(PathRefused):
    """A directory on the way is a symlink that leads to no allowed root (athenaeum#3506)."""


def identity(fd: int) -> tuple[int, int]:
    """``(st_dev, st_ino)`` of the object *fd* is open on."""
    st = os.fstat(fd)
    return st.st_dev, st.st_ino


def _ident(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _is_symlink_at(name: str, dir_fd: int) -> bool:
    return stat_mod.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)


def _split(relative: str | os.PathLike[str]) -> list[str]:
    text = os.fspath(relative)
    if not isinstance(text, str):
        raise PathRefused("path must be text")
    if not text:
        raise PathRefused("empty path")
    if "\x00" in text:
        raise PathRefused("NUL byte in path")
    if text.startswith("/"):
        raise PathRefused(f"absolute path {text!r}")
    parts = text.split("/")
    if any(p == "" for p in parts):
        raise PathRefused(f"empty segment in {text!r}")
    parts = [p for p in parts if p != "."]
    if not parts:
        raise PathRefused(f"path {text!r} names no entry")
    return parts


_MKDIR_LOCK = threading.Lock()
#: How long a writer that lost a ``mkdir`` race waits for the winner's directory to settle.
_MKDIR_SETTLE_SECONDS = 0.003


def make_dir(name: str, mode: int, dir_fd: int | None = None) -> bool:
    """``mkdir`` that is safe to race: ``True`` when this call made it, ``False`` when it existed.

    On macOS (APFS) the loser of two concurrent ``mkdir`` calls on one name can
    open the winner's directory before it accepts entries: a file created in it
    in that instant fails with ``ENOENT``. Threads are serialised here; a loser
    from another process waits a few milliseconds, once.
    """
    with _MKDIR_LOCK:
        try:
            os.mkdir(name, mode, dir_fd=dir_fd)
        except FileExistsError:
            created = False
        else:
            return True
    time.sleep(_MKDIR_SETTLE_SECONDS)
    return created


def open_at(name: str, flags: int, mode: int, dir_fd: int) -> int:
    """``os.open(name, flags, mode, dir_fd=dir_fd)`` that survives macOS's racing ``O_CREAT``.

    On macOS several threads creating the *same* name with ``O_CREAT`` through
    ``openat`` can see a spurious ``ENOENT`` (the path form does not). When the
    directory is really gone the error persists and is raised after a bounded wait.
    """
    attempts = 25 if flags & os.O_CREAT else 1
    for attempt in range(attempts):
        try:
            return os.open(name, flags, mode, dir_fd=dir_fd)
        except FileNotFoundError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.001)
    raise AssertionError("unreachable")  # pragma: no cover


class _Frame:
    __slots__ = ("boundary", "fd", "owned")

    def __init__(self, fd: int, boundary: bool, owned: bool) -> None:
        self.fd = fd
        self.boundary = boundary
        self.owned = owned


def _open_component(
    parent_fd: int, name: str, external: dict[tuple[int, int], int]
) -> tuple[int, bool]:
    """Open directory *name* under *parent_fd*; ``(fd, entered_external_root)``.

    A symlink is refused unless it leads to one of the *external* roots or to a
    directory inside one (identity up the ``..`` chain, athenaeum#3517).
    A missing name raises :class:`FileNotFoundError`; a non-directory raises
    :class:`NotADirectoryError`.
    """
    try:
        return os.open(name, _DIR_NOFOLLOW, dir_fd=parent_fd), False
    except OSError as exc:
        if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
            raise
    # Do not trust the errno: classify with lstat (ELOOP / ENOTDIR vary by platform).
    if not _is_symlink_at(name, parent_fd):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), name)
    if not external:
        raise SymlinkRefused(f"{name!r} is a symlink")
    try:
        fd = os.open(name, _DIR_FOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise SymlinkRefused(f"{name!r} is a symlink that does not lead to a directory") from exc
    try:
        allowed = identity(fd) in external or any(_dir_within(fd, root) for root in external)
    except BaseException:
        os.close(fd)
        raise
    if allowed:
        return fd, True
    os.close(fd)
    raise SymlinkRefused(f"{name!r} is a symlink to a directory that is not an allowed root")


def _walk(
    root_fd: int,
    parts: Sequence[str],
    external: dict[tuple[int, int], int],
    create_mode: int | None,
    on_create: Callable[[int], None] | None,
) -> list[_Frame]:
    """Walk *parts* (all directories); the stack, root first. Caller closes owned frames."""
    stack = [_Frame(root_fd, True, False)]
    try:
        for name in parts:
            if name == "..":
                if stack[-1].boundary:
                    raise PathRefused("'..' would leave the root")
                frame = stack.pop()
                if frame.owned:
                    os.close(frame.fd)
                continue
            top = stack[-1].fd
            try:
                fd, boundary = _open_component(top, name, external)
            except FileNotFoundError:
                if create_mode is None:
                    raise
                if make_dir(name, create_mode, top) and on_create is not None:
                    on_create(top)
                fd, boundary = _open_component(top, name, external)
            stack.append(_Frame(fd, boundary, True))
    except BaseException:
        _close_frames(stack)
        raise
    return stack


def _close_frames(stack: Sequence[_Frame]) -> None:
    for frame in stack:
        if frame.owned:
            os.close(frame.fd)


def _alias_probes(name: str) -> list[str]:
    candidates = {
        name.swapcase(),
        unicodedata.normalize("NFC", name),
        unicodedata.normalize("NFD", name),
    }
    candidates.discard(name)
    return sorted(candidates)


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def _stored_name(parent_fd: int, name: str, st: os.stat_result) -> str:
    """The spelling *parent_fd* stores for the existing entry *name* (``st`` is its lstat).

    On a case-sensitive, normalisation-sensitive directory a name that opens is
    its own on-disk spelling, and one ``lstat`` of a case-swapped probe proves
    it: on a case-insensitive one the probe of an existing name always exists
    and is the same object. Only then is the spelling looked up: from the
    opened entry itself where the kernel reports it (``F_GETPATH``, macOS), so
    the cost does not grow with the directory, and otherwise by listing the
    directory.

    An entry that vanished while it was being looked at is returned as *name*:
    the caller's own open then reports it missing. Refused only when two
    entries are the same object under spellings that fold together.
    """
    for probe in _alias_probes(name):
        try:
            other = os.stat(probe, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            continue
        if _ident(other) == _ident(st):
            break
    else:
        return name
    reported = _kernel_spelling(parent_fd, name, st)
    if reported is not None:
        return reported
    entries = os.listdir(parent_fd)
    if name in entries:
        return name
    folded = _fold(name)
    matches = []
    for entry in entries:
        if _fold(entry) != folded:
            continue
        try:
            if _ident(os.stat(entry, dir_fd=parent_fd, follow_symlinks=False)) == _ident(st):
                matches.append(entry)
        except OSError:
            continue
    if not matches:
        return name  # removed since the lstat: a missing entry, not an escape
    if len(matches) != 1:
        raise PathRefused(f"{name!r} has no unique on-disk spelling")
    return matches[0]


def _kernel_spelling(parent_fd: int, name: str, st: os.stat_result) -> str | None:
    """The stored spelling of *name* as the kernel reports it for the opened entry, or ``None``.

    macOS only (``F_GETPATH``). The entry is opened without following it and
    without needing read permission. A file with several hard links can be
    reported under another link's path, so the answer is used only when it
    folds to *name* and is the same object in this directory.
    """
    getpath = getattr(fcntl, "F_GETPATH", None)
    flags = getattr(os, "O_EVTONLY", None)
    nofollow = getattr(os, "O_SYMLINK", None)
    if getpath is None or flags is None or nofollow is None:
        return None
    try:
        fd = os.open(name, flags | nofollow | os.O_NONBLOCK | _CLOEXEC, dir_fd=parent_fd)
    except OSError:
        return None
    try:
        if identity(fd) != _ident(st):
            return None
        raw = fcntl.fcntl(fd, getpath, bytes(1024))
    except OSError:
        return None
    finally:
        os.close(fd)
    stored = os.fsdecode(raw.split(b"\0", 1)[0]).rpartition("/")[2]
    if not stored or _fold(stored) != _fold(name):
        return None
    try:
        same = _ident(os.stat(stored, dir_fd=parent_fd, follow_symlinks=False)) == _ident(st)
    except OSError:
        return None
    return stored if same else None


def resolve_beneath(
    root_fd: int,
    relative: str | os.PathLike[str],
    *,
    external_roots: Sequence[int] = (),
    create_mode: int | None = None,
    on_create: Callable[[int], None] | None = None,
    stored_name: bool = True,
) -> tuple[int, str]:
    """Resolve *relative* beneath *root_fd*: ``(open parent directory fd, on-disk leaf name)``.

    The caller owns (and must close) the returned descriptor. The leaf is not
    followed and need not exist: when it does, the name returned is the one the
    directory stores (a case or Unicode-normalisation variant is replaced by the
    on-disk spelling, or refused when that is ambiguous); when it does not, or
    it vanishes while being looked at, the name is returned as given.

    ``stored_name=False`` skips that lookup and returns the leaf as given. Every
    spelling of an entry opens the same object, so a caller that only opens,
    stats or unlinks the leaf does not need it; a caller that reports the name
    back, or renames onto it, does.

    Refused with :class:`PathRefused`: an absolute path, a NUL byte, an empty
    segment, a final ``..``, a ``..`` that would climb above the root (or above
    an external root entered through a symlink), and a symlinked directory
    component unless it leads to one of *external_roots* or to a directory inside
    one (descriptors; identity by ``(st_dev, st_ino)``), and from there ``..`` never
    climbs above the directory the link named. A missing directory is a
    :class:`FileNotFoundError`, unless *create_mode* is given, in which case the
    missing directories are made with that mode (*on_create* receives each new
    directory's parent descriptor, to fsync it).
    """
    parts = _split(relative)
    leaf = parts[-1]
    if leaf == "..":
        raise PathRefused("path names no leaf (ends in '..')")
    external = {identity(fd): fd for fd in external_roots}
    stack = _walk(root_fd, parts[:-1], external, create_mode, on_create)
    try:
        top = stack[-1]
        name = leaf
        if stored_name:
            try:
                st = os.stat(leaf, dir_fd=top.fd, follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                pass
            else:
                name = _stored_name(top.fd, leaf, st)
        if top.owned:
            stack.pop()
            return top.fd, name
        return os.dup(top.fd), name
    finally:
        _close_frames(stack)


def open_dir_beneath(
    root_fd: int,
    relative: str | os.PathLike[str],
    *,
    external_roots: Sequence[int] = (),
    create_mode: int | None = None,
    on_create: Callable[[int], None] | None = None,
) -> int:
    """Like :func:`resolve_beneath`, but *relative* names a directory; its owned descriptor.

    An empty *relative* (or ``"."``) is the root itself, duplicated.
    """
    text = os.fspath(relative)
    if text in ("", "."):
        return os.dup(root_fd)
    parts = _split(text)
    external = {identity(fd): fd for fd in external_roots}
    stack = _walk(root_fd, parts, external, create_mode, on_create)
    top = stack[-1]
    if top.owned:
        stack.pop()
        _close_frames(stack)
        return top.fd
    _close_frames(stack)
    return os.dup(top.fd)


def remove_empty_dirs_under(
    root_fd: int,
    chain: Sequence[str],
    *,
    last_only: bool = False,
    expect_identity: tuple[int, int] | None = None,
) -> list[str]:
    """Remove the nested empty directories *chain* beneath *root_fd*, deepest first.

    *chain* is the directory names, outermost first, each inside the previous
    (``["a", "b", "c"]`` is ``a/b/c``). The walk opens every component with
    ``O_NOFOLLOW`` and removes with ``unlinkat(AT_REMOVEDIR)`` relative to the
    parent descriptor, so a component swapped for a symlink after the caller
    looked can never redirect a removal to the link's target: the walk refuses
    (:class:`PathRefused`) and nothing under the target is touched. Stops at
    the first directory that is missing or not empty. Returns the names removed
    (deepest first).

    With *last_only* only the final name is removed (the caller removes a recorded
    set one directory at a time). A missing component, or a final directory that
    is already gone, returns ``[]``; a final directory that is not empty (or is
    not a directory, a symlink included: ``rmdir`` never follows) raises the
    :class:`OSError` ``rmdir`` raised, for the caller to word.

    *expect_identity* (``last_only`` only) is the ``(st_dev, st_ino)`` the final
    directory was pinned with: a different directory under that name (renamed
    away and recreated) raises :class:`DirectoryReplaced` and nothing is removed.
    """
    for name in chain:
        if name in ("", ".", "..") or "/" in name or "\x00" in name:
            raise PathRefused(f"bad chain component {name!r}")
    if not chain:
        return []
    stack = [_Frame(root_fd, True, False)]
    removed: list[str] = []
    try:
        for name in chain[:-1] if last_only else chain:
            try:
                fd, _ = _open_component(stack[-1].fd, name, {})
            except (FileNotFoundError, NotADirectoryError):
                if last_only:
                    return []
                break
            stack.append(_Frame(fd, False, True))
        if last_only:
            if expect_identity is not None:
                try:
                    seen = os.stat(chain[-1], dir_fd=stack[-1].fd, follow_symlinks=False)
                except FileNotFoundError:
                    return []
                if (seen.st_dev, seen.st_ino) != expect_identity:
                    raise DirectoryReplaced(f"{chain[-1]!r} is not the directory that was pinned")
            try:
                os.rmdir(chain[-1], dir_fd=stack[-1].fd)
            except FileNotFoundError:
                return []
            _fsync_quiet(stack[-1].fd)
            return [chain[-1]]
        opened = len(stack) - 1
        for index in range(opened, 0, -1):
            frame = stack.pop()
            os.close(frame.fd)
            try:
                os.rmdir(chain[index - 1], dir_fd=stack[-1].fd)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    break
                raise
            removed.append(chain[index - 1])
            _fsync_quiet(stack[-1].fd)
    finally:
        _close_frames(stack)
    return removed


def _fsync_quiet(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Containment by identity
# ---------------------------------------------------------------------------


def _read_link(name: str, dir_fd: int | None) -> str | None:
    try:
        if dir_fd is None:
            if not os.path.islink(name):
                return None
            return os.readlink(name)
        if not _is_symlink_at(name, dir_fd):
            return None
        return os.readlink(name, dir_fd=dir_fd)
    except OSError:
        return None


def _open_search(name: str | os.PathLike[str], dir_fd: int | None = None) -> int:
    """Open the directory *name* (links followed) to pass through or identify it.

    Search permission is enough where the platform has a flag for it; where it
    has none, or the directory grants read but not search, a plain read-only
    open is used.
    """
    if _SEARCH is not None:
        try:
            return os.open(name, _SEARCH | os.O_DIRECTORY | _CLOEXEC, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM, errno.EINVAL):
                raise
    return os.open(name, _DIR_FOLLOW, dir_fd=dir_fd)


def _containing_dir(path: str | os.PathLike[str]) -> tuple[int, list[str]]:
    """Open the deepest existing directory the kernel reaches for *path*.

    ``(descriptor, remaining names)``: the names are the trailing components
    below that directory, outermost first (the ones that do not exist yet, and
    the name of a file when the path names a file). The kernel resolves
    symlinks and ``..`` in the order the writer's own ``open`` would; a
    symlinked leaf is followed too. A file's containing directory is returned
    for a file. The directory is opened for search only, so an ancestor the
    caller may pass through but not list is no obstacle.
    """
    current = os.fspath(path)
    if not current:
        raise PathRefused("empty path")
    if "\x00" in current:
        raise PathRefused("NUL byte in path")
    remaining: list[str] = []
    for _ in range(_MAX_LINKS * 4):
        try:
            return _open_search(current), remaining[::-1]
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
        head, tail = os.path.split(current.rstrip("/") or "/")
        head = head or "."
        link = _read_link(current.rstrip("/") or "/", None)
        if link is not None:
            current = link if os.path.isabs(link) else os.path.join(head, link)
            continue
        if tail in ("", ".", ".."):
            raise PathRefused(f"cannot resolve {current!r}")
        remaining.append(tail)
        current = head
    raise PathRefused(f"too many symbolic links in {os.fspath(path)!r}")


def _dir_within(fd: int, root_id: tuple[int, int]) -> bool:
    """Whether the directory *fd* is the root or below it, by identity up the ``..`` chain."""
    cur = os.dup(fd)
    try:
        while True:
            here = identity(cur)
            if here == root_id:
                return True
            parent = _open_search("..", cur)
            if identity(parent) == here:
                os.close(parent)
                return False
            os.close(cur)
            cur = parent
    finally:
        os.close(cur)


def open_link_dir(parent_fd: int, name: str, want: tuple[int, int]) -> int:
    """Open the symlinked directory *name* in *parent_fd* if it leads exactly to *want*.

    *want* is the ``(st_dev, st_ino)`` the caller recorded for the one directory this
    link is declared to lead to (athenaeum#3506). The link is followed by the kernel and
    the directory it reaches is compared by identity, so the link's text, and whatever
    now stands at the path it once named, do not matter: a target swapped for another
    directory, or for a symlink to one, is a different object and is refused with
    :class:`SymlinkRefused`. So is a *name* that is not a symlink. The caller owns the
    returned descriptor. A missing name raises :class:`FileNotFoundError`.
    """
    if not _is_symlink_at(name, parent_fd):
        raise SymlinkRefused(f"{name!r} is not a symlink")
    try:
        fd = os.open(name, _DIR_FOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise SymlinkRefused(f"{name!r} is a symlink that does not lead to a directory") from exc
    if identity(fd) != want:
        os.close(fd)
        raise SymlinkRefused(f"{name!r} is a symlink that does not lead to its declared directory")
    return fd


def open_declared_dir(path: str, want: tuple[int, int]) -> int:
    """Open the directory at *path* if it is exactly the directory *want* (athenaeum#3544).

    For a declared intake root that no symlink under ``raw/`` leads to (an absolute
    ``recall.extra_intake_roots`` entry). The path is opened once, followed by the
    kernel, and the directory it reaches is compared by identity, so whatever now stands
    at that path in place of the declared directory is refused with
    :class:`SymlinkRefused`. The caller owns the returned descriptor.
    """
    try:
        fd = os.open(path, _DIR_FOLLOW)
    except OSError as exc:
        raise SymlinkRefused(f"{path!r} is not a directory") from exc
    if identity(fd) != want:
        os.close(fd)
        raise SymlinkRefused(f"{path!r} is not its declared directory")
    return fd


def names_beneath(fd: int, root_fd: int) -> list[str] | None:
    """The directory names that lead from *root_fd* down to the directory *fd*, or ``None``.

    ``None`` when *fd* is not the root or below it; ``[]`` when it is the root. Decided
    by identity up the ``..`` chain, and each name is found by inode in its parent
    (never taken from a path string), so the names are the ones the directories store.
    A directory below the root that is not listed in its parent (a mount point), or
    whose parent cannot be listed, raises :class:`PathRefused`: it has no name there.
    """
    root_id = identity(root_fd)
    if not _dir_within(fd, root_id):
        return None
    names: list[str] = []
    cur = os.dup(fd)
    try:
        while True:
            here = os.fstat(cur)
            if _ident(here) == root_id:
                return names[::-1]
            parent = _open_search("..", cur)
            os.close(cur)
            cur = parent
            if identity(cur) == _ident(here):
                return None  # moved out from under the root while it was being walked
            names.append(_child_name(cur, here))
    finally:
        os.close(cur)


def is_within(path_or_fd: int | str | os.PathLike[str], root_fd: int) -> bool:
    """Whether *path_or_fd* is *root_fd* or something inside it, by ``(st_dev, st_ino)``.

    A directory descriptor is judged where it is. A path is resolved by the
    kernel the way an ``open`` of it would be (symlinks and ``..`` in the
    kernel's order, a symlinked leaf followed), its deepest existing directory
    is opened, and the ancestors of *that descriptor* are compared with the
    root's by identity. No string of either path is ever compared, so a
    differently-cased spelling on a case-insensitive volume is the same
    directory, and a path through a symlink and ``..`` gets the verdict of the
    place a write to it would really land.
    """
    root_id = identity(root_fd)
    if isinstance(path_or_fd, int):
        if not stat_mod.S_ISDIR(os.fstat(path_or_fd).st_mode):
            raise ValueError("a descriptor must be a directory; pass a path for a file")
        return _dir_within(path_or_fd, root_id)
    fd, _remaining = _containing_dir(path_or_fd)
    try:
        return _dir_within(fd, root_id)
    finally:
        os.close(fd)


def _probe_folds_case(fd: int) -> bool | None:
    """Ask the directory *fd*: does a case-swapped spelling of an entry name the same entry?

    ``None`` when it has no entry with a cased letter (or cannot be listed).
    """
    try:
        with os.scandir(fd) as entries:
            for count, entry in enumerate(entries):
                if count >= _PROBE_ENTRIES:
                    break
                alias = entry.name.swapcase()
                if alias == entry.name:
                    continue
                try:
                    there = os.stat(alias, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                except OSError:
                    continue
                try:
                    here = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                return _ident(there) == _ident(here)
    except OSError:
        return None
    return None


def _own_name_folds_case(fd: int) -> bool | None:
    """The same question asked of the directory's own name in its parent (same device only)."""
    try:
        here = os.fstat(fd)
        parent = os.open("..", _DIR_FOLLOW, dir_fd=fd)
    except OSError:
        return None
    try:
        if os.fstat(parent).st_dev != here.st_dev:
            return None
        with os.scandir(parent) as entries:
            for entry in entries:
                alias = entry.name.swapcase()
                if entry.inode() != here.st_ino or alias == entry.name:
                    continue
                try:
                    there = os.stat(alias, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return False
                except OSError:
                    return None
                return _ident(there) == _ident(here)
    except OSError:
        return None
    finally:
        os.close(parent)
    return None


def _folds_case(fd: int) -> bool:
    """Whether a name made in the directory *fd* is matched without regard to case.

    Asked of the volume where it answers (``pathconf`` on macOS, the casefold
    flag on Linux), else of the directory's entries, else of its own name. With
    no evidence at all (an empty directory with an uncased name) the platform's
    usual answer stands: Linux distinguishes case, everything else is assumed to
    fold, which errs towards "inside".
    """
    if sys.platform == "darwin":
        try:
            return os.fpathconf(fd, _PC_CASE_SENSITIVE) == 0
        except (OSError, ValueError):
            pass
    try:
        readable = os.open(".", _DIR_FOLLOW, dir_fd=fd)
    except OSError:
        return not sys.platform.startswith("linux")
    try:
        if sys.platform.startswith("linux") and fcntl is not None:
            try:
                raw = fcntl.ioctl(readable, _FS_IOC_GETFLAGS, bytes(8))
                if int.from_bytes(raw[:4], sys.byteorder) & _FS_CASEFOLD_FL:
                    return True
            except OSError:
                pass
        verdict = _probe_folds_case(readable)
        if verdict is None:
            verdict = _own_name_folds_case(readable)
    finally:
        os.close(readable)
    if verdict is None:
        return not sys.platform.startswith("linux")
    return verdict


def _name_key(fd: int) -> Callable[[str], str]:
    """How two names not yet made in the directory *fd* compare once they exist.

    A folding volume matches case and Unicode normalisation together. macOS
    volumes that distinguish case (APFS, HFS+) still treat the normalisation
    forms of a name as one name. Anything else compares names as written.
    """
    if _folds_case(fd):
        return _fold
    if sys.platform == "darwin":
        return lambda name: unicodedata.normalize("NFC", name)
    return lambda name: name


def is_within_path(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """:func:`is_within` for a root named by path, which need not exist yet.

    A root that does not exist holds nothing now; a path *planned* under it is
    inside when both reach the same deepest existing directory (by identity)
    and the path's remaining names start with the root's. Those remaining names
    are not on disk, so they are compared the way that directory's volume will
    match them once they are: case and Unicode normalisation are folded where
    the volume folds them. A case alias of a root that is yet to be created is
    therefore the same root.

    A path the kernel cannot resolve (a symlink loop, ``..`` through a missing
    directory) raises :class:`PathRefused` whether or not the root exists: it is
    not provably outside, and the caller decides which way to fail.
    """
    try:
        root_fd = _open_search(root)
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
    else:
        try:
            return is_within(path, root_fd)
        finally:
            os.close(root_fd)
    root_dir, root_rest = _containing_dir(root)
    try:
        path_dir, path_rest = _containing_dir(path)
        try:
            if not root_rest:  # the root appeared since the open above
                return _dir_within(path_dir, identity(root_dir))
            if identity(root_dir) != identity(path_dir) or len(path_rest) < len(root_rest):
                return False
            key = _name_key(root_dir)
            return [key(name) for name in path_rest[: len(root_rest)]] == [
                key(name) for name in root_rest
            ]
        finally:
            os.close(path_dir)
    finally:
        os.close(root_dir)


def _ancestor_ids(fd: int) -> list[tuple[int, int]]:
    """Identity of the directory *fd* and of each ancestor, nearest first."""
    ids: list[tuple[int, int]] = []
    cur = os.dup(fd)
    try:
        while True:
            here = identity(cur)
            if ids and here == ids[-1]:
                return ids
            ids.append(here)
            parent = _open_search("..", cur)
            os.close(cur)
            cur = parent
    finally:
        os.close(cur)


def _child_name(parent_fd: int, child: os.stat_result) -> str:
    """The name the directory *child* has in *parent_fd* (found by inode, not by text)."""
    try:
        readable = os.open(".", _DIR_FOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        raise PathRefused("an ancestor directory cannot be listed") from exc
    try:
        with os.scandir(readable) as entries:
            for entry in entries:
                if entry.inode() != child.st_ino:
                    continue
                try:
                    st = os.stat(entry.name, dir_fd=readable, follow_symlinks=False)
                except OSError:
                    continue
                if _ident(st) == _ident(child):
                    return entry.name
    except OSError as exc:
        raise PathRefused("an ancestor directory cannot be listed") from exc
    finally:
        os.close(readable)
    raise PathRefused("a directory is not listed in its parent (a mount point?)")


def _stored_names(root: str | os.PathLike[str], names: Sequence[str]) -> list[str]:
    """*names* (nested directories below *root*) as the directories store them.

    A case or normalisation variant that reaches the same directory is replaced by the
    on-disk spelling, so two spellings of one path give one answer. Where the spelling
    cannot be read the name is kept as given.
    """
    out: list[str] = []
    cur = _open_search(root)
    try:
        for name in names:
            try:
                st = os.stat(name, dir_fd=cur, follow_symlinks=False)
                stored = _stored_name(cur, name, st)
                nxt = _open_search(name, cur)
            except OSError:
                return list(names)
            out.append(stored)
            os.close(cur)
            cur = nxt
    finally:
        os.close(cur)
    return out


def _names_down(
    path: str | os.PathLike[str],
    path_dir: int,
    path_rest: Sequence[str],
    depth: int,
    root: str | os.PathLike[str],
) -> list[str]:
    """The *depth* directory names that lead from *root* down to the directory *path_dir*.

    The text of *path* is only a hint: the names it suggests are used when, joined
    onto *root*, they reach *path_dir* by identity. Otherwise (an alias spelling: a
    symlink, another case) each name is found by inode in its parent directory.
    """
    if depth == 0:
        return []
    parts = os.path.abspath(os.fspath(path)).split(os.sep)
    dirs = parts[: len(parts) - len(path_rest)] if path_rest else parts
    hint = dirs[-depth:]
    if len(hint) == depth and all(hint):
        try:
            if _ident(os.stat(os.path.join(os.fspath(root), *hint))) == identity(path_dir):
                return _stored_names(root, hint)
        except OSError:
            pass
    names: list[str] = []
    cur = os.dup(path_dir)
    try:
        for _ in range(depth):
            parent = _open_search("..", cur)
            try:
                names.append(_child_name(parent, os.fstat(cur)))
            except BaseException:
                os.close(parent)
                raise
            os.close(cur)
            cur = parent
    finally:
        os.close(cur)
    return names[::-1]


def _planned_names(
    root: str | os.PathLike[str], path_dir: int, path_rest: Sequence[str], folded: set[str]
) -> list[str] | None:
    """:func:`names_within` for a *root* that does not exist (see :func:`is_within_path`)."""
    text = os.fspath(root).rstrip("/")
    base = os.path.basename(text)
    if base not in ("", ".", "..") and not os.path.islink(text) and _fold(base) not in folded:
        # The root's own name would have to be one of the path's names that are not
        # on disk either. It is not, under the coarsest matching any volume does.
        return None
    root_dir, root_rest = _containing_dir(root)
    try:
        if not root_rest:  # the root appeared while it was being looked at
            raise PathRefused(f"{os.fspath(root)!r} changed while it was being resolved")
        if identity(root_dir) != identity(path_dir) or len(path_rest) < len(root_rest):
            return None
        key = _name_key(root_dir)
        if [key(n) for n in path_rest[: len(root_rest)]] != [key(n) for n in root_rest]:
            return None
        return list(path_rest[len(root_rest) :])
    finally:
        os.close(root_dir)


def names_within(
    path: str | os.PathLike[str], roots: Sequence[str | os.PathLike[str]]
) -> list[list[str] | None]:
    """For each of *roots*: the names leading from it down to *path*, or ``None`` outside it.

    Containment is :func:`is_within_path`'s, decided once for many roots: *path* is
    resolved by the kernel (symlinks and ``..`` in its order, a symlinked leaf
    followed), its deepest existing directory is opened, and each root is looked for
    among that directory's ancestors by ``(st_dev, st_ino)``. A root that does not
    exist is matched as a planned one, its names folded the way the volume will match
    them. So a case alias, a symlink to the root and a second mount path of it all
    name the same root. ``[]`` means *path* is the root itself.

    The names are what a caller needs to address *path* relative to the root: the
    directories below the root and the file name, each as its directory stores it (so
    a case alias of a path gives the same names as the path), and then the names of
    *path* that are not on disk, as given. A path or root the kernel cannot
    resolve raises :class:`PathRefused`: it is not provably outside.
    """
    path_dir, path_rest = _containing_dir(path)
    try:
        if len(path_rest) == 1:  # perhaps an existing file: its name as the directory stores it
            try:
                st = os.stat(path_rest[0], dir_fd=path_dir, follow_symlinks=False)
                path_rest = [_stored_name(path_dir, path_rest[0], st)]
            except OSError:
                pass
        ids = _ancestor_ids(path_dir)
        folded = {_fold(name) for name in path_rest}
        out: list[list[str] | None] = []
        for root in roots:
            try:
                st = os.stat(root)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise PathRefused(f"{os.fspath(root)!r} cannot be examined") from exc
                out.append(_planned_names(root, path_dir, path_rest, folded))
                continue
            if not stat_mod.S_ISDIR(st.st_mode) or _ident(st) not in ids:
                out.append(None)
                continue
            depth = ids.index(_ident(st))
            out.append(_names_down(path, path_dir, path_rest, depth, root) + list(path_rest))
        return out
    finally:
        os.close(path_dir)


def names_within_scanned(
    path: str | os.PathLike[str],
    roots: Sequence[str | os.PathLike[str]],
    memo: dict[Any, Any],
) -> list[list[str] | None]:
    """:func:`names_within` for one of many files: a directory is placed once a scan.

    The answer is the same. For a regular file that is not a symlink, *memo* keeps
    where its directory lies under each root, keyed by what that depends on, all
    looked up again for every file: the directory the path leads to now, its real
    path, the identity of every directory on that path, and of every root. Moving
    or swapping any of them, or re-pointing a symlink on the way, changes the key.
    Anything else (a symlink or a directory as the leaf, ``..``, a path the kernel
    does not report) takes :func:`names_within` itself.
    """
    head, leaf = os.path.split(os.fspath(path))
    if leaf in ("", ".", "..") or not head or ".." in head.split(os.sep) or "\x00" in head:
        return names_within(path, roots)
    try:
        dir_fd = _open_search(head)
    except OSError:
        return names_within(path, roots)
    try:
        key = _scan_key(dir_fd, roots)
        if key is None:
            return names_within(path, roots)
        try:
            st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return names_within(path, roots)
        if not stat_mod.S_ISREG(st.st_mode):
            return names_within(path, roots)
        placed = memo.get(key)
        if placed is None:
            placed = names_within(head, roots)
            if _scan_key(dir_fd, roots) != key:  # moved while it was being placed
                return names_within(path, roots)
            memo[key] = placed
        stored = _stored_name(dir_fd, leaf, st)
        out: list[list[str] | None] = []
        for root, there, above in zip(roots, key[-1], placed):
            if there is None:  # planned: judged for this name, as names_within does
                out.append(_planned_names(root, dir_fd, [stored], {_fold(stored)}))
            else:
                out.append(None if above is None else [*above, stored])
        return out
    finally:
        os.close(dir_fd)


def _scan_key(
    dir_fd: int, roots: Sequence[str | os.PathLike[str]]
) -> tuple[Any, ...] | None:
    """What the place of the open directory under *roots* depends on, or ``None``."""
    real = _descriptor_path(dir_fd)
    if real is None:
        return None
    chain: list[tuple[int, int]] = []
    at = real
    try:
        while True:
            chain.append(_ident(os.stat(at, follow_symlinks=False)))
            up = os.path.dirname(at)
            if up == at:
                break
            at = up
    except OSError:
        return None
    if chain[0] != identity(dir_fd):
        return None
    there: list[tuple[int, int] | None] = []
    for root in roots:
        try:
            st = os.stat(root)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return None
            there.append(None)
            continue
        there.append(_ident(st) if stat_mod.S_ISDIR(st.st_mode) else (0, 0))
    names = tuple(os.fspath(root) for root in roots)
    return (real, tuple(chain), names, tuple(there))


def _descriptor_path(fd: int) -> str | None:
    """The path the kernel reports for an open directory, or ``None``."""
    try:
        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is not None:
            return os.fsdecode(fcntl.fcntl(fd, getpath, bytes(1024)).split(b"\0", 1)[0])
        found = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None
    return found if os.path.isabs(found) and not found.endswith(" (deleted)") else None


def chase_leaf(parent_fd: int, leaf: str) -> tuple[int, str, bool]:
    """Follow a symlinked leaf to the entry it names: ``(dir fd, name, owned)``.

    Not a symlink (or absent): ``(parent_fd, leaf, False)``. A chain of links is
    followed by opening each target's *directory* through the kernel and keeping
    the descriptor, so the caller can judge where the file really is by identity
    (:func:`is_within`) and open it with ``O_NOFOLLOW`` there. When *owned* is
    true the caller closes the descriptor. A link to a directory (or to ``..``)
    is a :class:`PathRefused`: it names no file.
    """
    cur_fd, cur, owned = parent_fd, leaf, False
    try:
        for _ in range(_MAX_LINKS):
            target = _read_link(cur, cur_fd)
            if target is None:
                return cur_fd, cur, owned
            head, tail = os.path.split(target)
            if tail in ("", ".", ".."):
                raise PathRefused(f"symlink {cur!r} names a directory, not a file")
            nfd = os.open(head or ".", _DIR_FOLLOW, dir_fd=cur_fd)
            if owned:
                os.close(cur_fd)
            cur_fd, cur, owned = nfd, tail, True
        raise PathRefused(f"too many symbolic links at {leaf!r}")
    except BaseException:
        if owned:
            os.close(cur_fd)
        raise


def follow_leaf(parent_fd: int, leaf: str, roots: Sequence[int]) -> tuple[int, str, bool]:
    """:func:`chase_leaf`, refusing a link whose target lies outside every one of *roots*.

    A leaf that is not a symlink needs no check (the walk that produced
    *parent_fd* already placed it).
    """
    cur_fd, cur, owned = chase_leaf(parent_fd, leaf)
    if cur_fd == parent_fd and cur == leaf:
        return cur_fd, cur, owned
    try:
        if any(_dir_within(cur_fd, identity(root)) for root in roots):
            return cur_fd, cur, owned
    except BaseException:
        if owned:
            os.close(cur_fd)
        raise
    if owned:
        os.close(cur_fd)
    raise PathRefused(f"symlink {leaf!r} leads outside the location")


def physical_normalize(path: str | os.PathLike[str]) -> str:
    """*path* with ``..`` collapsed, only when the kernel agrees the collapse is the same place.

    ``os.path.normpath`` collapses ``a/link/..`` to ``a`` textually while the
    kernel (and ``Path.resolve``) go through ``link`` first; a check that used
    one and a writer that used the other approved a file and wrote another
    (the symlink-plus-``..`` bug of athenaeum#3505). Here the collapsed form is
    returned only if it reaches the same directory as the original by identity;
    otherwise :class:`PathRefused`. A path with no ``..`` is returned unchanged
    (``.`` and ``//`` removed).

    Both parents must exist to be compared, so a ``..`` path whose parent
    directory is yet to be created is refused too: there is nothing to prove
    the collapse against.
    """
    pure = PurePath(os.fspath(path))
    if ".." not in pure.parts:
        return str(pure)
    collapsed = os.path.normpath(str(pure))
    if collapsed == str(pure):
        return collapsed
    refusal = f"{os.fspath(path)!r}: '..' cannot be resolved"
    try:
        original_fd = _open_search(os.path.dirname(str(pure)) or ".")
    except OSError as exc:
        raise PathRefused(refusal) from exc
    try:
        try:
            collapsed_fd = _open_search(os.path.dirname(collapsed) or ".")
        except OSError as exc:
            raise PathRefused(refusal) from exc
        try:
            same = identity(original_fd) == identity(collapsed_fd)
        finally:
            os.close(collapsed_fd)
    finally:
        os.close(original_fd)
    if not same or os.path.basename(str(pure)) in ("..", ""):
        raise PathRefused(
            f"{os.fspath(path)!r}: '..' follows a symlink; the textual and real parents differ"
        )
    return collapsed


def line_break(last: bytes, data: bytes) -> bytes:
    """What goes before *data* so it starts a line, given the object's last byte.

    A newline when the object ends part way through a line (a write that was cut off
    leaves it so), else nothing; nothing either for an empty object or empty *data*.
    """
    return b"\n" if data and last and not last.endswith(b"\n") else b""


#: After a wait that timed out, how long appends to that file stop waiting.
_APPEND_STUCK_SECONDS = 30.0
_append_stuck: dict[tuple[int, int], float] = {}  # (st_dev, st_ino) -> until


@contextmanager
def append_turn(fd: int, wait_seconds: float = 2.0) -> Iterator[None]:
    """This writer's turn on the file behind *fd*, across threads and processes.

    A last line without its newline is a cut-off write only while no one else is
    writing: read during another append, it gets a stray blank line. So the check
    and the write are done inside one turn. The wait is bounded, so a hook never
    hangs on a stopped writer, and after one timeout on a file this process does
    not wait for it again for a while. On timeout (or where ``flock`` is not
    supported) the append goes ahead unlocked, which is no worse than having no
    lock: the usual cost is a blank line, which every reader skips, but a holder
    stopped between two short writes has its row split and lost.
    """
    file = os.fstat(fd)
    key = (file.st_dev, file.st_ino)
    now = time.monotonic()
    stuck = _append_stuck.get(key, 0.0) > now
    deadline = now + (0.0 if stuck else wait_seconds)
    held = False
    while not held:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                if not stuck:
                    _append_stuck[key] = time.monotonic() + _APPEND_STUCK_SECONDS
                break
            time.sleep(0.002)
        except OSError:
            break
    try:
        yield
    finally:
        if held:  # explicit: a forked child may share the descriptor
            _append_stuck.pop(key, None)
            # the row is written: closing the descriptor releases the lock anyway
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
