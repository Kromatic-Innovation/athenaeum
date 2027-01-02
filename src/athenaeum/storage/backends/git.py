# SPDX-License-Identifier: Apache-2.0
"""The git backend (storage epic athenaeum#3221, athenaeum#3235).

A :class:`GitBackend` is the plain-files backend
(:class:`~athenaeum.storage.backends.files.FilesBackend`) plus two optional
capabilities, ``history`` and ``sync``, reached as :attr:`GitBackend.history`
and :attr:`GitBackend.sync`. Every git operation the code base performs lives
in this module; callers reach the module-level functions below through it.

``history`` (:class:`GitHistory`): ``snapshot``, ``commit``, ``head``,
``restore``, ``read_at``, ``list_at``, ``changed``, ``content_id``, ``pin``,
``read_pinned``, ``uncommitted``, ``deletion_messages`` and ``initialize``.
``sync`` (:class:`GitSync`): ``remote``, ``fetch``, ``pull``, ``integrate``, ``push``
and ``rewritten_since``. A repository named by a path, not by a location, is a
:class:`Repository` (:func:`repository`, athenaeum#3519). Every operation that
acts on the whole tree takes an ``exclude`` set of repository-relative paths (the
screening hold): an excluded path is never staged, never merged into a commit,
never pushed and never touched by a restore.

History is *declared* by configuration (``storage.history``, with a
per-location override), not probed. :meth:`GitBackend.open` compares the
declaration with the repository on disk and refuses on a mismatch
(:class:`HistoryMismatchError`).

The ``journal`` namespace lives inside the git directory, so it is never
staged and never appears in a commit.

The module-level functions below moved here unchanged from the file store
module; behaviour is the same.

Layering: the storage seam (tier 3). Standard library, :mod:`athenaeum.storage.backend`
and :mod:`athenaeum.storage.backends.files` only; it must not import
``athenaeum.storage.filestore`` (the store imports this module).
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any

from athenaeum.storage import keep_local, paths
from athenaeum.storage.backend import (
    BackendError,
    BackendKeyError,
    Capabilities,
    ConflictError,
    Key,
    page_changes,
)
from athenaeum.storage.backends.files import (
    DEFAULT_HAND_EDITED,
    KNOWLEDGE_ROOT_LAYOUT,
    FilesBackend,
    NamespaceLayout,
)
from athenaeum.storage.backends.gitexec import (
    NETWORK_TIMEOUT,
    GitCommandError,
    GitTimeoutError,
    HistoryError,
    ObjectReader,
    run_git,
    set_repo_hooks_and_signing,
)
from athenaeum.storage.config_file import require_usable_config_file

__all__ = [
    "GitBackend",
    "GitCapabilities",
    "GitCommandError",
    "GitHistory",
    "GitSync",
    "GitTimeoutError",
    "GIT_MISSING_MESSAGE",
    "HistoryError",
    "HistoryMismatchError",
    "HistoryUnavailable",
    "InitResult",
    "JOURNAL",
    "PullResult",
    "PushFailureReason",
    "PushResult",
    "Repository",
    "RestorePoint",
    "WorkingTreeNotCleanError",
    "has_repository",
    "repository",
    "repository_root",
]

log = logging.getLogger(__name__)


def _repo_has_remote(repo: Path) -> bool:
    """True when the git repository at *repo* has at least one remote."""
    result = run_git(repo, "remote", check=False, text=True)
    return result.returncode == 0 and bool(result.stdout.strip())


#: A raw-hold: given a repository root and the repository-relative paths git
#: reports as changed under ``raw/``, the subset that must stay out of any
#: commit (athenaeum#3178). Registered per knowledge root by
#: :func:`athenaeum.storage.open_store` and consulted by every whole-directory
#: commit below, so the snapshot, the pre-sync snapshots and the store-move
#: restore points all honour it.
RawHold = Callable[[Path, "list[str]"], "list[str]"]

_RAW_HOLDS: dict[Path, RawHold] = {}


def _same_place(one: Path, other: Path) -> bool:
    """Whether two paths name one directory, by identity (never by comparing their text).

    A path the kernel cannot resolve, or that this process may not traverse, is not a
    repository git can commit in, so it is no match. Any other error (descriptors
    exhausted, an I/O error) is raised: a hold that could not be looked up must stop the
    commit, never let it through unheld.
    """
    try:
        return paths.is_within_path(one, other) and paths.is_within_path(other, one)
    except (PermissionError, paths.PathRefused):
        return False


def _raw_hold_for(repo: str | os.PathLike[str]) -> RawHold | None:
    """The hold registered for the directory *repo* names, under any spelling of it.

    A hold is registered for a place, not for a string: a case alias or a
    symlinked spelling of the knowledge root is the same repository to git, so
    it is the same hold here.
    """
    for root, hold in list(_RAW_HOLDS.items()):
        if _same_place(Path(repo), root):
            return hold
    return None


def has_raw_hold(knowledge_root: str | os.PathLike[str]) -> bool:
    """Whether a raw-hold is registered for the directory *knowledge_root* names."""
    return _raw_hold_for(knowledge_root) is not None


def set_raw_hold(knowledge_root: Path, hold: RawHold | None) -> None:
    """Register (or with ``None`` clear) the raw-hold for *knowledge_root*."""
    for root in list(_RAW_HOLDS):
        if _same_place(Path(knowledge_root), root):
            del _RAW_HOLDS[root]  # one hold per place, whatever spelling registered it
    key = Path(knowledge_root).resolve()
    if hold is None:
        _RAW_HOLDS.pop(key, None)
    else:
        _RAW_HOLDS[key] = hold


#: Further changed paths to keep out of commits, by the place they are in.
_ALSO_HELD: dict[Path, frozenset[str]] = {}


def hold_also(place: Path, names: Collection[str]) -> None:
    """Keep *names*, relative to the repository at *place*, out of its commits too, until the
    next call for *place*; with no names nothing more is held (athenaeum#4561). A store that
    is opened meanwhile registers its raw-hold anew, and leaves these alone."""
    for root in list(_ALSO_HELD):
        if _same_place(Path(place), root):
            del _ALSO_HELD[root]
    if names:
        _ALSO_HELD[Path(place).resolve()] = frozenset(names)


_STATUS_ARGV = ("status", "--porcelain=v1", "-z", "--no-renames", "-uall")


def _git_z(repo: Path, *args: str) -> list[str]:
    out = run_git(repo, *args, text=True).stdout
    return [item for item in out.split("\0") if item]


def _held_raw_paths(repo: Path) -> list[str]:
    """Repository-relative paths the registered hold keeps out of a commit (it scopes them)."""
    hold = _raw_hold_for(repo)
    also = [names for root, names in list(_ALSO_HELD.items()) if _same_place(Path(repo), root)]
    if hold is None and not also:
        return []
    changed = [entry[3:] for entry in _git_z(repo, *_STATUS_ARGV)]
    held = hold(repo, changed) if hold is not None and changed else []
    return [*held, *(p for names in also for p in changed if p in names and p not in held)]


def _require_usable_settings(repo: Path) -> None:
    """Refuse to commit while the ``athenaeum.yaml`` of *repo*, or of the store whose
    ``wiki/`` it is, cannot be used: what must stay out of a commit is set there."""
    for root in (repo, repo.parent):
        require_usable_config_file(root)


def _held_local_paths(repo: Path) -> list[str]:
    """Changed paths :mod:`athenaeum.storage.keep_local` keeps out of a commit."""
    return keep_local.held_paths(repo, [entry[3:] for entry in _git_z(repo, *_STATUS_ARGV)])


def _closed_paths(repo: Path) -> list[str]:
    """Changed files this process may not read (athenaeum#4534). ``git add`` stops at the first
    one, and no other change would be committed."""
    closed = [
        path
        for path in (entry[3:] for entry in _git_z(repo, *_STATUS_ARGV))
        if (repo / path).is_file()
        and not (repo / path).is_symlink()
        and not os.access(repo / path, os.R_OK)
    ]
    if closed:
        log.warning(
            "%d changed file(s) may not be read and are left out of the commit: %s",
            len(closed),
            ", ".join(closed),
        )
    return closed


def _commit_all(repo: Path, label: str, exclude: Collection[str] = ()) -> str | None:
    """``git add -A`` + ``git commit`` in *repo* iff it has changes; return the
    new HEAD SHA, or ``None`` when there was nothing to commit (or no ``.git``).

    With a raw-hold registered for *repo* (athenaeum#3178) the paths it names
    are never staged: they are left exactly as they are in the working tree.
    *exclude* (athenaeum#3235) names further repository-relative paths held the
    same way, and so are the attribution files that stay on this machine
    (:mod:`athenaeum.storage.keep_local`) and the files this process may not read.
    """
    if not (repo / ".git").exists():
        return None
    _require_usable_settings(repo)
    status = run_git(repo, "status", "--porcelain", check=False, text=True)
    if not status.stdout.strip():
        return None
    held = sorted(
        {*_held_raw_paths(repo), *_held_local_paths(repo), *_closed_paths(repo), *exclude}
    )
    if not held:
        run_git(repo, "add", "-A")
    else:
        held_set = set(held)
        specs = [
            entry[3:]
            for entry in _git_z(repo, *_STATUS_ARGV)
            if entry[3:] not in held_set
        ]
        if specs:
            run_git(
                repo,
                "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
                input="\0".join(f":(literal){p}" for p in specs) + "\0",
            )
        staged = _git_z(repo, "diff", "--cached", "--name-only", "-z")
        staged_held = [p for p in staged if p in held_set]
        if staged_held:
            # Staged by something else before this call: take it back out.
            run_git(
                repo,
                "reset", "-q", "--pathspec-from-file=-", "--pathspec-file-nul",
                input="\0".join(f":(literal){p}" for p in staged_held) + "\0",
            )
        if run_git(repo, "diff", "--cached", "--quiet", check=False).returncode == 0:
            return None
    run_git(repo, "commit", "-m", label)
    return run_git(repo, "rev-parse", "HEAD", text=True).stdout.strip()


def uncommitted_paths(repo: Path) -> list[str]:
    """Repository-relative paths of the files git reports as changed; ``[]`` with no ``.git``."""
    if not (repo / ".git").exists():
        return []
    return [entry[3:] for entry in _git_z(repo, *_STATUS_ARGV)]


def held_raw_paths_for_commit(repo: Path, rel_paths: Sequence[str]) -> list[str]:
    """The subset of *rel_paths* the registered raw-hold keeps out of a commit.

    For a scoped commit that names its own paths (the retirement snapshot).
    ``[]`` when no hold is registered for *repo*.
    """
    hold = _raw_hold_for(repo)
    if hold is None:
        return []
    return hold(repo, [p for p in rel_paths])


def committed_tracked_paths(repo: Path, prefix: str) -> list[str]:
    """Repository-relative paths git tracks under *prefix* (empty when not a repository)."""
    if not (repo / ".git").exists():
        return []
    try:
        return _git_z(repo, "ls-files", "-z", "--", prefix)
    except (subprocess.CalledProcessError, OSError):
        return []


def committed_text(repo: Path, rel_path: str) -> str | None:
    """The text of *rel_path* at ``HEAD``, or ``None`` when it is not committed."""
    result = run_git(repo, "show", f"HEAD:{rel_path}", check=False)
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def commit_repo(repo: Path, label: str) -> str | None:
    """Public form of :func:`_commit_all`: commit every change in *repo*.

    Returns the new HEAD SHA, or ``None`` when there was nothing to commit (or
    no ``.git``). Used by the per-type store move (athenaeum#2620) to take its
    own restore points.
    """
    return _commit_all(repo, label)


def _is_below(rel: str, folder: str) -> bool:
    """Whether the repository path *rel* is in *folder*. Case is ignored: the disk may."""
    parts, above = rel.casefold().split("/"), folder.casefold().split("/")
    return folder == "." or parts[: len(above)] == above


def _below(repo: str, path: Path) -> str:
    """*path* as git names it in *repo* when it is spelled below it, else as given."""
    try:
        return Path(path).relative_to(repo).as_posix()
    except ValueError:
        return Path(path).as_posix()


def commit_paths(
    root: Path,
    paths: Sequence[Path],
    message: str,
    *,
    allow_empty: bool = False,
    literal: bool = False,
) -> str | None:
    """Commit exactly *paths* (and nothing else that is staged or modified) in
    the git repository containing *root*; return the new HEAD SHA.

    With *literal* (athenaeum#3519) each path is passed as a ``:(literal)`` pathspec,
    so a name that looks like a pattern or pathspec magic names only itself.

    ``None`` when *root* is not inside a git repository, or when every change named is
    one :mod:`athenaeum.storage.keep_local` holds (nothing is committed).
    With *allow_empty* a commit is written even when *paths* are unchanged (a
    decision answered "keep what is published" still leaves a record).
    Raises ``subprocess.CalledProcessError`` when git refuses.
    """
    top = run_git(None, "-C", str(root), "rev-parse", "--show-toplevel", check=False, text=True)
    if top.returncode != 0 or not top.stdout.strip():
        return None
    repo = top.stdout.strip()
    _require_usable_settings(Path(repo))
    _require_usable_settings(Path(root))  # a store below the top of the repository
    # Named outright, one git ignores would fail the whole commit, so it is dropped first.
    local = set(keep_local.held_paths(Path(repo), [_below(repo, p) for p in paths]))
    paths = [p for p in paths if _below(repo, p) not in local]
    if not paths:
        return None
    rels = [_literal(str(p)) if literal else str(p) for p in paths]
    changed = [e[3:] for e in _git_z(Path(repo), *_STATUS_ARGV, "--", *rels)]
    held = set(keep_local.held_paths(Path(repo), changed))
    if held or any(keep_local.holds(Path(repo) / p) for p in paths):
        # A folder named whole holds files that stay on this machine: name the others.
        rels = [_literal(rel) for rel in changed if rel not in held]
        if not rels:
            return None
    run_git(None, "-C", repo, "add", "--", *rels)
    try:
        run_git(
            None,
            "-C", repo, "commit", "-m", message, "--only",
            *(["--allow-empty"] if allow_empty else []), "--", *rels,
        )
    except subprocess.CalledProcessError:
        # Leave the index as it was (review on PR athenaeum#2984): a path this
        # call staged must not ride along in a later whole-index commit.
        run_git(None, "-C", repo, "reset", "-q", "--", *rels, check=False)
        raise
    return run_git(None, "-C", repo, "rev-parse", "HEAD", text=True).stdout.strip()


def _literal(rel: str) -> str:
    """*rel* as a pathspec that matches that one path and is never read as a pattern."""
    return rel if rel == "." else f":(literal){rel}"


def blob_id(path: Path) -> str:
    """The git object id *path*'s bytes have (``git hash-object``), committed or not."""
    return run_git(None, "hash-object", "--", str(path), text=True).stdout.strip()


def repo_head(repo: Path) -> str | None:
    """The HEAD commit SHA of the git repository at *repo*, or ``None`` (no repo / no commit)."""
    result = run_git(repo, "rev-parse", "--verify", "HEAD", check=False, text=True)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def repo_is_clean(repo: Path) -> bool:
    """Whether *repo* has no modified, staged or untracked files."""
    status = run_git(repo, "status", "--porcelain", check=False, text=True)
    return status.returncode == 0 and not status.stdout.strip()


def restore_repo(repo: Path, sha: str) -> None:
    """Return *repo*'s working tree and HEAD to commit *sha* (``reset --hard`` + ``clean -fd``).

    Ignored files are left alone. Raises ``subprocess.CalledProcessError`` on failure.
    """
    page_changes.note_tree()
    run_git(repo, "reset", "--hard", sha)
    run_git(repo, "clean", "-fd")


# -- Sync read side (athenaeum#2930, design note federation-multi-writer-sync §3.1) --
#
# Read-only git operations a multi-writer sync needs. None writes a commit, moves
# a branch, or touches the working tree; ``fetch_remote_branch`` only adds objects
# and remote-tracking refs. The seam holds no opinion about page content.


def _git_out(repo: Path, *args: str) -> bytes:
    """Run ``git *args`` in *repo*; return stdout bytes. Raises ``CalledProcessError``."""
    return run_git(repo, *args).stdout


def remote_url(repo: Path, remote: str = "origin") -> str | None:
    """The URL of *remote* in *repo*, or ``None`` when it is not set (read-only)."""
    try:
        return _git_out(repo, "remote", "get-url", remote).decode().strip() or None
    except (subprocess.CalledProcessError, OSError):
        return None


def fetch_remote_branch(repo: Path, branch: str, remote: str = "origin") -> str:
    """Fetch *branch* from *remote* and return the fetched tip commit SHA.

    The local branch and working tree are untouched. Raises
    ``subprocess.CalledProcessError`` when the fetch fails (no network, unknown
    remote or branch).
    """
    run_git(repo, "fetch", "--quiet", remote, branch, timeout=NETWORK_TIMEOUT)
    return _git_out(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()


def common_ancestor(repo: Path, rev_a: str, rev_b: str) -> str | None:
    """The best common ancestor commit of two revisions, or ``None`` for unrelated histories."""
    result = run_git(repo, "merge-base", rev_a, rev_b, check=False, text=True)
    if result.returncode == 0:
        return result.stdout.strip() or None
    if result.returncode == 1:
        return None
    raise _exit_error(result, "merge-base", rev_a, rev_b)


def read_file_at_revision(
    repo: Path, rev: str, path: str, filters: bool = True
) -> bytes | None:
    """The content of *path* at *rev*, or ``None`` if the path is absent there.

    Reads the object database only; the working tree and index are not touched.
    The content is smudged (``git cat-file --filters``), i.e. what a checkout of
    *rev* would write, so a repository with a clean/smudge filter yields the
    working-tree form and not the committed bytes. With no filter configured the
    bytes equal ``git cat-file blob``.
    Raises ``subprocess.CalledProcessError`` for an unknown revision.
    """
    _git_out(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")
    entry = _git_out(repo, "ls-tree", "-z", rev, "--", path)
    if not entry:
        return None
    meta = entry.split(b"\t", 1)[0].split()
    if len(meta) != 3 or meta[1] != b"blob":
        return None
    how = "--filters" if filters else "blob"
    return _git_out(repo, "cat-file", how, f"{rev}:{path}")


def read_files_at_revision(
    repo: Path, rev: str, rels: Iterable[str], filters: bool = True
) -> Iterator[bytes | HistoryError | None]:
    """:func:`read_file_at_revision` of each of *rels*, in order, from a few git processes.

    One content is held at a time, and each of *rels* is taken just before it is read. A
    read that fails gives its :class:`HistoryError` in place of the content, and the next
    one goes on. A file the shared git cannot be asked for on one line, or did not answer
    for, is read by :func:`read_file_at_revision`.
    """
    blobs: dict[bytes, tuple[bytes, bytes]] | None = {}
    try:
        listed = _git_out(repo, "ls-tree", "-r", "-z", rev).split(b"\0")
    except GitTimeoutError as exc:
        yield from (exc for _ in rels)
        return
    except GitCommandError:
        # A damaged folder anywhere fails the listing; a file elsewhere may still be read.
        blobs, listed = None, []
    for entry in listed:
        meta, _, name = entry.partition(b"\t")
        if blobs is not None and meta:
            mode, kind, oid = meta.split()
            if kind == b"blob":
                blobs[name] = (mode, oid)
    del listed
    # A symlink's target is never filtered, but a filtering batch takes every blob for a
    # regular file: links are read by a git without filters.
    options = ("--filters",) if filters else ()
    with ObjectReader(repo, *options) as files, ObjectReader(repo) as links:
        for rel in rels:
            name = os.fsencode(rel)
            try:
                content = None
                if blobs is not None:
                    if name not in blobs:
                        yield None
                        continue
                    mode, oid = blobs[name]
                    if mode == b"120000":
                        content = links.read(oid)
                    elif not (b"\n" in name or name.endswith(b"\r") or name[:1] in b" \t:"):
                        content = files.read(oid, name)
                if content is None:
                    content = read_file_at_revision(repo, rev, rel, filters)
            except HistoryError as exc:
                yield exc
            else:
                yield content


def changed_paths(repo: Path, rev_a: str, rev_b: str) -> list[str]:
    """Sorted paths that differ between two revisions (added, modified or deleted).

    Renames are reported as a delete plus an add; pairing a page by uid is the
    caller's business, not the seam's.
    """
    raw = _git_out(repo, "diff", "--name-only", "-z", "--no-renames", rev_a, rev_b)
    return sorted(p.decode() for p in raw.split(b"\0") if p)


def deletion_commit_messages(repo: Path, rev_a: str, rev_b: str, path: str) -> list[str]:
    """Full messages of the commits in ``rev_a..rev_b`` that delete *path*.

    Read-only; the range is the history one side of a merge added since the
    common ancestor. Merge commits are not counted (a merge carries no diff of
    its own against its first parent). Renames are not followed: a path that
    moved away reads as deleted, matching :func:`changed_paths`. Raises
    ``subprocess.CalledProcessError`` for an unknown revision.
    """
    raw = _git_out(
        repo, "log", "--no-renames", "--diff-filter=D", "--format=%B%x00",
        f"{rev_a}..{rev_b}", "--", path,
    )
    return [m.strip("\n") for m in raw.decode("utf-8", "replace").split("\0") if m.strip()]


def merge_commits_between(repo: Path, rev_a: str, rev_b: str) -> list[str]:
    """The merge commits (two or more parents) reachable from *rev_b* and not from *rev_a*.

    Read-only; an empty list when the range holds none. Raises
    ``subprocess.CalledProcessError`` for an unknown revision.
    """
    raw = _git_out(repo, "rev-list", "--merges", f"{rev_a}..{rev_b}")
    return [line for line in raw.decode().split("\n") if line.strip()]


#: A ``git log --format=@@%H`` header: ``@@`` and one full object id (SHA-1 or SHA-256).
_LOG_HEADER = re.compile(r"@@([0-9a-f]{40}|[0-9a-f]{64})")


def commits_touching_between(
    repo: Path, rev_a: str | None, rev_b: str, pathspec: str
) -> list[tuple[str, str]]:
    """``(commit, path)`` for each commit in ``rev_a..rev_b`` changing a path matching *pathspec*.

    *pathspec* is a git glob (``**/_store/access.yaml``), matched without regard to case.
    With *rev_a* ``None`` the range is the whole history of *rev_b*. The history is not
    simplified (``--full-history``) and a merge is compared with each parent (``-m``), so
    every side branch is walked and every version a path took in the range is reachable
    from some pair, including one the range later reverted. Oldest commit first.

    A header is read only when it is ``@@`` and a full object id: a path that merely
    starts with ``@@`` is a path.
    """
    rev_range = rev_b if rev_a is None else f"{rev_a}..{rev_b}"
    tokens = _git_z(
        repo,
        "log", "--full-history", "-m", "--no-renames", "--reverse", "--format=@@%H",
        "--name-only", "-z", rev_range, "--", f":(glob,icase){pathspec}",
    )
    found: list[tuple[str, str]] = []
    rev: str | None = None
    for raw in tokens:
        token = raw.lstrip("\n")  # ``-z`` leaves a newline before the first name of a commit
        header = _LOG_HEADER.fullmatch(token)
        if header is not None:
            rev = header.group(1)
        elif rev is not None and token and (rev, token) not in found:
            found.append((rev, token))
    return found


def pin_checkout_bytes(repo: Path, pathspec: str) -> None:
    """Make a checkout write the blob's bytes for paths matching *pathspec*.

    Adds a line to the repository's own ``info/attributes``, which outranks every
    ``.gitattributes`` in the tree, unsetting the attributes that rewrite a file on
    checkout (``ident``, ``filter``, ``text``/``eol``, ``working-tree-encoding``), so a
    pushed ``.gitattributes`` cannot make the file on disk differ from the blob that was
    recorded (athenaeum#3300). Idempotent; local to this clone, never pushed.
    """
    where = _git_out(repo, "rev-parse", "--path-format=absolute", "--git-path", "info/attributes")
    target = Path(where.decode().strip())
    line = f"{pathspec} -text -ident -filter !eol !working-tree-encoding"
    text = target.read_text() if target.exists() else ""
    if line in text.splitlines():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text + ("" if not text or text.endswith("\n") else "\n") + line + "\n")


def remote_history_rewritten(repo: Path, last_seen: str | None, fetched_tip: str) -> bool:
    """Whether the fetched remote tip no longer contains the commit last seen there.

    ``True`` when *last_seen* is not an ancestor of (or equal to) *fetched_tip*.
    An ordinary fast-forward keeps *last_seen* in the history and is ``False``,
    as is a first sync (``last_seen`` is ``None``). Where "last seen" is kept is
    the caller's concern; this takes it as an argument and stores nothing.
    """
    if last_seen is None:
        return False
    result = run_git(repo, "merge-base", "--is-ancestor", last_seen, fetched_tip, check=False)
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    raise _exit_error(result, "merge-base", "--is-ancestor", last_seen, fetched_tip)


# -- Sync write side (athenaeum#2931, design note federation-multi-writer-sync §4.1/§4.2) --
#
# The merge commit and the push. Nothing here rewrites a commit that exists: the
# merge commit is a new object whose parents are the two tips, the branch only ever
# moves forward onto it, and a push names its refspec without the forcing prefix.


class WorkingTreeNotCleanError(RuntimeError):
    """Raised when a merge is asked of a checked-out branch with uncommitted changes."""


class PushFailureReason(str, Enum):
    """Why a push failed (design note §4.2): distinguishable, never merged into one."""

    REJECTED_REMOTE_MOVED = "rejected_remote_moved"  # remote branch moved: integrate, retry
    OTHER = "other"  # no network, no permission, unknown remote, a remote-side hook...


#: The longest ``detail`` a :class:`PushResult` or :class:`PullResult` carries.
_DETAIL_LIMIT = 2000


@dataclass(frozen=True)
class PushResult:
    """Outcome of a push. ``reason`` is ``None`` exactly when ``ok``.

    ``returncode`` is git's exit status (``0`` when ``ok``; ``1`` when storage refused
    the push before git ran). ``detail`` is cut at 2,000 characters.
    """

    ok: bool
    reason: PushFailureReason | None = None
    detail: str = ""
    returncode: int = 0


@dataclass(frozen=True)
class PullResult:
    """Outcome of a pull: git's exit status and what it reported (cut at 2,000 characters)."""

    ok: bool
    returncode: int
    detail: str = ""


def _checked_remote(remote: str) -> str:
    """*remote* when it cannot be read as an option; a remote may be a name or a URL."""
    if not remote or remote.startswith("-") or any(c in remote for c in "\0\n"):
        raise ValueError(f"not a remote name: {remote!r}")
    return remote


def _checked_branch(branch: str) -> str:
    """*branch* when it is a plain branch name.

    A pull or push argument that starts with ``+`` forces, one with ``:`` is a refspec
    that names another destination, and one that starts with ``-`` is an option. None of
    them is a branch name, so each is refused before git sees it.
    """
    if not branch or branch[0] in "-+" or any(c in branch for c in ":^~?*[\\ \t\n\0"):
        raise ValueError(f"not a branch name: {branch!r}")
    return branch


def build_merged_tree(repo: Path, base_rev: str, changes: Mapping[str, bytes | None]) -> str:
    """Write a tree object: *base_rev*'s tree with *changes* applied; return its SHA.

    *changes* maps a repository path to its merged bytes, or to ``None`` to delete
    it. Built in a throwaway index, so the repository's index, working tree and
    branches are not touched; the only effect is new objects in the object database.
    """
    with tempfile.TemporaryDirectory(prefix="athenaeum-merge-index-") as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}

        def run(*args: str, stdin: bytes | None = None) -> bytes:
            return run_git(repo, *args, input=stdin, env=env).stdout

        run("read-tree", base_rev)
        for path, data in sorted(changes.items()):
            if data is None:
                run("update-index", "--force-remove", "--", path)
                continue
            existing = run("ls-files", "-s", "--", path).split()
            mode = existing[0].decode() if existing else "100644"
            # `--path` so the repository's clean filter (e.g. an encryption filter)
            # applies to the merged bytes, mirroring the smudged read (athenaeum#3076).
            out = run("hash-object", "-w", f"--path={path}", "--stdin", stdin=data)
            blob = out.decode().strip()
            run("update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
        return run("write-tree").decode().strip()


def commit_merge(repo: Path, tree: str, local_rev: str, remote_rev: str, message: str) -> str:
    """Create (do not attach to any branch) a merge commit of *tree* with two parents.

    Parents are, in order, *local_rev* and *remote_rev*. Returns the commit SHA.
    """
    out = _git_out(
        repo, "commit-tree", tree, "-p", local_rev, "-p", remote_rev, "-m", message
    )
    return out.decode().strip()


@contextmanager
def _keeping_local_files(repo: Path) -> Iterator[None]:
    """The private files that stay on this machine keep their bytes while git updates
    the working tree.

    Git overwrites a file it ignores without asking, so a remote that tracks a key would
    replace the one in use here. They are copied into the git directory first; the copy is
    removed only once every file is back, so a crash leaves them recoverable there.
    """
    names = keep_local.files_in(repo)
    if not names:
        yield
        return
    stash = git_dir(repo) / "athenaeum" / "restore-stash" / uuid.uuid4().hex
    for rel in names:
        (stash / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo / rel, stash / rel)
    try:
        yield
    finally:
        for rel in names:
            target = repo / rel
            if not target.is_file() or target.read_bytes() != (stash / rel).read_bytes():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stash / rel, target)
        shutil.rmtree(stash, ignore_errors=True)


def _move_branch(repo: Path, branch: str, old: str, new: str) -> None:
    """Move *branch* from *old* to *new*, a descendant of *old*. The last step of a merge."""
    head = run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False, text=True)
    if head.returncode == 0 and head.stdout.strip() == f"refs/heads/{branch}":
        # Checked out: advance branch, index and working tree together. A
        # fast-forward cannot leave a conflict marker, and git refuses it rather
        # than overwrite a local change.
        page_changes.note_tree()
        with _keeping_local_files(repo):
            _git_out(repo, "merge", "--ff-only", "--quiet", new)
    else:
        _git_out(repo, "update-ref", f"refs/heads/{branch}", new, old)


def _dirty_outside(repo: Path, exclude: Collection[str]) -> bool:
    """Whether *repo* has a change at a path not named in *exclude* and not held locally."""
    held = {*exclude, *_held_local_paths(repo)}
    return any(entry[3:] not in held for entry in _git_z(repo, *_STATUS_ARGV))


def write_merge_commit(
    repo: Path,
    branch: str,
    remote_rev: str,
    changes: Mapping[str, bytes | None],
    message: str,
    exclude: Collection[str] = (),
    expected_local: str | None = None,
) -> str:
    """Integrate *remote_rev* into local *branch* as one two-parent merge commit.

    With *expected_local* (athenaeum#3235) the merge commit's first parent is that
    revision and the branch is moved only from it: a branch that has moved since
    raises :class:`ConflictError` instead of being merged over.

    Paths named in *exclude* (athenaeum#3235, the screening hold) do not count
    as uncommitted changes: they were never staged and stay as they are.

    *changes* is the merged tree expressed against the branch's current tree: the
    path -> merged bytes (``None`` deletes) for every path whose merged content
    differs from the local one. All-or-nothing (design note §4.1): the tree and the
    commit are built first; the branch is moved to the commit last. A failure
    anywhere before that leaves the branch, index and working tree exactly as they
    were. Returns the new commit SHA.

    Raises :class:`WorkingTreeNotCleanError` if *branch* is checked out with
    uncommitted changes (snapshot them as a local commit first, design note §4
    step 2), and ``subprocess.CalledProcessError`` on any git failure.
    """
    _require_usable_settings(repo)
    local_rev = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    local = local_rev.decode().strip()
    if expected_local is not None:
        if local != expected_local:
            raise ConflictError(f"merge refused: {branch} is at {local}, not {expected_local}")
    head = run_git(repo, "symbolic-ref", "--quiet", "HEAD", check=False, text=True)
    if (
        head.stdout.strip() == f"refs/heads/{branch}"
        and not repo_is_clean(repo)
        and _dirty_outside(repo, exclude)
    ):
        raise WorkingTreeNotCleanError(
            f"refusing to merge into checked-out branch {branch!r}: uncommitted changes"
        )
    tree = build_merged_tree(repo, local, changes)
    commit = commit_merge(repo, tree, local, remote_rev, message)
    _move_branch(repo, branch, local, commit)
    return commit


def push_branch(repo: Path, branch: str, remote: str = "origin") -> PushResult:
    """Push *branch* to *remote* without force and report why it failed (design note §4.2).

    ``REJECTED_REMOTE_MOVED`` means the remote branch has commits this one lacks
    (fetch, integrate, push again); ``OTHER`` is anything else (no network, no
    permission, unknown remote). The refspec is a plain ``branch:branch``, so the
    remote can only be fast-forwarded.
    """
    result = run_git(
        repo,
        "push", "--porcelain", remote, f"refs/heads/{branch}:refs/heads/{branch}",
        check=False,
        text=True,
        timeout=NETWORK_TIMEOUT,
    )
    return _push_outcome(result)


def _push_outcome(result: subprocess.CompletedProcess[str]) -> PushResult:
    """The :class:`PushResult` of a finished ``git push --porcelain``."""
    if result.returncode == 0:
        return PushResult(ok=True)
    detail = (result.stderr.strip() or result.stdout.strip())[:_DETAIL_LIMIT]
    for line in result.stdout.splitlines():
        if line.startswith("!") and "[rejected]" in line:
            if "(fetch first)" in line or "(non-fast-forward)" in line:
                return PushResult(
                    False, PushFailureReason.REJECTED_REMOTE_MOVED, detail, result.returncode
                )
    return PushResult(False, PushFailureReason.OTHER, detail, result.returncode)


def push_upstream(repo: Path, remote: str = "origin", branch: str | None = None) -> PushResult:
    """``git push <remote> [branch]``, as the command line does it (athenaeum#3519).

    With no *branch* git applies ``push.default`` and the checkout's configured upstream,
    so a local branch that tracks a differently named remote branch updates that one
    (under ``push.default = upstream``; the default ``simple`` refuses the mismatch).
    No force flag is ever passed and a forcing refspec is refused. Like every storage git
    command it runs under the store's one git policy (:mod:`.gitexec`): no prompt, a
    timeout, and the repository's hooks and signing only when
    ``storage.git.hooks_and_signing`` is on.
    """
    argv = ["push", "--porcelain", _checked_remote(remote)]
    if branch is not None:
        argv.append(_checked_branch(branch))
    return _push_outcome(run_git(repo, *argv, check=False, text=True, timeout=NETWORK_TIMEOUT))


def pull_branch(
    repo: Path,
    remote: str = "origin",
    branch: str | None = None,
    *,
    ff_only: bool = True,
    autostash: bool = True,
    rev: str | None = None,
) -> PullResult:
    """``git pull [--ff-only] [--autostash] <remote> [branch]`` (athenaeum#3519).

    With *rev* (a full object id already fetched) nothing is fetched again: the pull
    merges that commit from this repository (``git pull . <rev>``), so what lands is
    exactly what the caller looked at, and *remote* and *branch* are not used.

    With no *branch* git pulls the checkout's configured upstream. A non-zero exit is
    never raised: the result carries it (a diverged history under ``--ff-only``, an
    autostash that does not re-apply, no network). Only a timeout raises
    (:class:`GitTimeoutError`). The command runs under the store's one git policy, as
    :func:`push_upstream` does: there is no hook exception for a pull.
    """
    argv = ["pull"]
    if ff_only:
        argv.append("--ff-only")
    if autostash:
        argv.append("--autostash")
    if rev is not None:
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev) is None:
            raise ValueError("pull: rev must be a full object id")
        argv += [".", rev]
    else:
        argv.append(_checked_remote(remote))
        if branch is not None:
            argv.append(_checked_branch(branch))
    page_changes.note_tree()
    with _keeping_local_files(repo):
        result = run_git(repo, *argv, check=False, text=True, timeout=NETWORK_TIMEOUT)
    detail = (result.stderr.strip() or result.stdout.strip())[:_DETAIL_LIMIT]
    return PullResult(result.returncode == 0, result.returncode, detail)


#: Every place in a repository an attribution file or a withheld value could be.
_PRIVATE_PATHSPECS = (
    f":(glob)**/{keep_local.CARDS_FOLDER}/**",
    f":(glob)**/{keep_local.FOLDER}/**",
    *(f":(glob)**/{name}*" for name in keep_local.LEDGERS),
)


def _warn_about_private_files(repo: Path, remote: str, rev: str) -> None:
    """Say so when commits of *rev* that *remote* does not have yet hold attribution files
    that belong out of commits: an earlier version, or a commit made by hand, put them
    there, and the push sends them. It never stops a push, and neither does its failure."""
    try:
        paths_sent = _git_z(
            repo,
            "log", "--format=", "--name-only", "-z", "--no-renames", "-m",
            "--diff-filter=d", rev, "--not", f"--remotes={remote}",
            "--", *_PRIVATE_PATHSPECS,
        )
        found = set(keep_local.private_paths(repo, paths_sent))
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning(
            "could not check whether this push of %s sends private attribution files (%s); "
            "pushing anyway",
            repo,
            type(exc).__name__,
        )
        return
    if found:
        log.warning(
            "this push of %s sends %d private attribution file(s) (`_attribution*`: values set "
            "aside, or the key behind their hashes; `sensitivity/`: values taken off a page) "
            "in commits nobody has pushed yet; "
            "`athenaeum doctor` says what to do",
            repo,
            len(found),
        )


def _push_guarded(
    repo: Path,
    remote: str,
    branch: str | None,
    exclude: Collection[str],
    *,
    upstream: bool,
) -> PushResult:
    """Push after checking that there is something to push and that no held path leaves.

    *branch* is the branch to push; ``None`` (only with *upstream*) is whatever ``HEAD``
    is on. A branch with no commits, and an unpushed commit that adds or changes a path
    in *exclude* (a merge commit counts when it differs from either parent there), are
    refused as ``PushFailureReason.OTHER`` before git is asked to push anything. A commit
    that only deletes such a path is not counted: a deletion sends no content to the
    remote. An earlier unpushed commit that added the path is still refused, even if a
    later one deletes it, because its blob would still reach the remote.
    """
    rev = "HEAD" if branch is None else f"refs/heads/{branch}"
    tip = run_git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    if tip.returncode != 0:  # a branch with no commit has nothing to push or to scan
        what = "HEAD" if branch is None else f"branch {branch!r}"
        return PushResult(
            False, PushFailureReason.OTHER, f"nothing to push: {what} has no commits", 1
        )
    held = sorted(set(exclude))
    if held:
        leaked = _git_z(
            repo,
            "log", "--format=", "--name-only", "-z", "--no-renames", "-m",
            "--diff-filter=d", rev, "--not", f"--remotes={remote}",
            "--", *(f":(literal){p}" for p in held),
        )
        if leaked:
            return PushResult(
                False,
                PushFailureReason.OTHER,
                "refusing to push: unpushed commits contain held paths: "
                + ", ".join(sorted(set(leaked))),
                1,
            )
    _warn_about_private_files(repo, remote, rev)
    if upstream:
        return push_upstream(repo, remote, branch)
    assert branch is not None
    return push_branch(repo, branch, remote)


# -- Sync orchestration helpers (athenaeum#2935, design note §4) -----------
#
# Small read helpers and the fast-forward the integrate sequence needs, so the
# orchestrator in ``sync_integrate`` never shells out to git itself.


def current_branch(repo: Path) -> str | None:
    """The checked-out branch name of *repo*, or ``None`` (detached HEAD / no repo)."""
    result = run_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False, text=True)
    return result.stdout.strip() or None if result.returncode == 0 else None


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether commit *ancestor* is *descendant* or reachable from it."""
    result = run_git(repo, "merge-base", "--is-ancestor", ancestor, descendant, check=False)
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise _exit_error(result, "merge-base", "--is-ancestor", ancestor, descendant)


def fast_forward_branch(repo: Path, branch: str, rev: str) -> None:
    """Move *branch* forward to *rev*, a descendant of its tip (design note §4.1 step 2).

    Never rewrites history: refuses (``CalledProcessError``) if *rev* does not
    descend from the branch tip, or would overwrite an uncommitted change.
    """
    tip = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    old = tip.decode().strip()
    if not is_ancestor(repo, old, rev):
        raise subprocess.CalledProcessError(1, ["fast-forward", branch, rev])
    _move_branch(repo, branch, old, rev)


def blob_id_at_revision(repo: Path, rev: str, path: str) -> str | None:
    """The git blob id of *path* at *rev*, or ``None`` when absent there."""
    entry = _git_out(repo, "ls-tree", "-z", rev, "--", path)
    if not entry:
        return None
    meta = entry.split(b"\t", 1)[0].split()
    if len(meta) != 3 or meta[1] != b"blob":
        return None
    return meta[2].decode()


def read_blob(repo: Path, blob: str, path: str | None = None) -> bytes | None:
    """The bytes of the git blob *blob*, or ``None`` when *repo* has no such blob.

    With *path* (the repo-relative file the blob was committed as) the blob is
    smudged through the repository's filters (``git cat-file --filters
    --path=<path>``), matching :func:`read_file_at_revision`. Without it the raw
    stored bytes are returned.

    The rule (athenaeum#3127): a caller that reads a blob **a commit holds** and
    then compares, merges, displays or re-commits it as a checkout would see it
    MUST pass *path*; otherwise a repo with clean/smudge filters yields the
    clean-form bytes and the comparison is silently wrong. Omit *path* only when
    the blob was written by :func:`write_blob` (never cleaned), so its stored
    bytes are exactly what was put in. A blob id from :func:`blob_id` (``git
    hash-object -- <path>``) names the clean-filtered form, like a committed blob,
    so it needs *path* too. Every call site carries a comment naming which case
    it is, and ``tests/test_read_blob_callers.py`` fails when a new caller is
    added unclassified.

    Reads the object database only (athenaeum#2940: the last accepted version of
    a raised copy is read back by the blob id the acceptance ledger holds).
    *blob* must be a full 40- or 64-hex object id; anything else is ``None``.
    """
    if len(blob) not in (40, 64) or any(c not in "0123456789abcdef" for c in blob):
        return None
    cmd = ["cat-file", "blob", blob]
    if path is not None:
        cmd = ["cat-file", "--filters", f"--path={path}", blob]
    result = run_git(repo, *cmd, check=False)
    return result.stdout if result.returncode == 0 else None


def write_blob(repo: Path, data: bytes, pin_ref: str | None = None) -> str:
    """Write *data* into *repo*'s object database as a blob and return its id.

    With *pin_ref* (a ref name under ``refs/``) the blob is also referenced from
    that ref, so ``git gc`` never prunes a version that no commit holds
    (athenaeum#2940: the raiser's payload as last accepted, when the committed
    copy is a merge of it with the target's own edits). Raises
    ``subprocess.CalledProcessError`` when git refuses.
    """
    blob = run_git(repo, "hash-object", "-w", "--stdin", input=data).stdout.decode().strip()
    if pin_ref is not None:
        run_git(repo, "update-ref", pin_ref, blob)
    return blob


def blob_id_of(repo: Path, data: bytes) -> str:
    """The blob id git would give *data*; nothing is written to the object database."""
    return run_git(repo, "hash-object", "--stdin", input=data).stdout.decode().strip()


def git_dir(repo: Path) -> Path:
    """The absolute git directory of *repo* (a linked worktree's own one included).

    Read-only. Raises ``subprocess.CalledProcessError`` outside a git repository.
    """
    return Path(_git_out(repo, "rev-parse", "--absolute-git-dir").decode().strip())


def list_tracked_files(repo: Path) -> list[str]:
    """Sorted paths git tracks in *repo* right now (its index), relative to the root.

    Read-only. A path that is only untracked or ignored in the working tree is not
    listed. Raises ``subprocess.CalledProcessError`` outside a git repository.
    """
    raw = _git_out(repo, "ls-files", "-z")
    # ``replace``: a filename that is not UTF-8 must not abort a sync; the caller
    # matches on ASCII base names and prints the path.
    return sorted(p.decode(errors="replace") for p in raw.split(b"\0") if p)


def list_files_at_revision(repo: Path, rev: str, prefix: str = "") -> list[str]:
    """Sorted blob paths at *rev* under *prefix* (the whole tree when empty)."""
    args = ["ls-tree", "-r", "-z", "--name-only", rev]
    if prefix:
        args += ["--", prefix.rstrip("/") + "/"]
    raw = _git_out(repo, *args)
    return sorted(p.decode() for p in raw.split(b"\0") if p)


# ---------------------------------------------------------------------------
# The backend (athenaeum#3235)
# ---------------------------------------------------------------------------

#: The namespace that holds the backend's own bookkeeping. It is mapped inside
#: the git directory, so no commit ever stages it.
JOURNAL = "journal"

#: Stands in for the journal's directory in its layout; :class:`GitBackend` passes
#: it to the files backend as a redirect to a directory inside the git directory.
_JOURNAL_DIRECTORY = ".git/athenaeum/journal"

_HISTORY_VALUES = ("git", "none")


class HistoryMismatchError(BackendError):
    """The declared ``storage.history`` does not match the repository on disk."""


#: The one-line message when no ``git`` binary is on PATH (athenaeum#2778). The same
#: text ``athenaeum init`` prints; ``tests/storage/test_git_backend.py`` pins the two
#: together so they cannot drift.
GIT_MISSING_MESSAGE = (
    "athenaeum init: git is not installed or not on PATH. "
    "Install it (e.g. `apt-get install git`, `brew install git`) and retry."
)

#: The repo-local identity set when git has none configured anywhere.
_FALLBACK_IDENTITY = ("Athenaeum", "athenaeum@localhost")


class HistoryUnavailable(BackendError):
    """A repository could not be created; nothing this call made was left behind.

    :attr:`reason` is the text to show the operator: :data:`GIT_MISSING_MESSAGE`
    when ``git`` is absent, otherwise the full git command that failed (``git add
    .``, never just the verb) and what git reported. :attr:`identity_fallback_tried`
    is ``True`` when the failure came after a repo-local identity had been set and
    the seed commit retried, so a caller can say that even the fallback did not help.
    """

    def __init__(self, reason: str, *, identity_fallback_tried: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.identity_fallback_tried = identity_fallback_tried


@dataclass(frozen=True)
class InitResult:
    """What :meth:`GitHistory.initialize` did.

    ``created`` is ``False`` when a repository already existed (nothing was
    touched). ``identity_fallback`` is ``True`` when git had no identity and a
    repo-local one (``Athenaeum <athenaeum@localhost>``) was set so the seed
    commit could land; the caller decides whether to tell the operator.
    """

    created: bool
    identity_fallback: bool = False


def _is_identity_error(exc: subprocess.CalledProcessError) -> bool:
    stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
    stderr = stderr or ""
    return "user.name" in stderr or "user.email" in stderr or exc.returncode == 128


def _failure_reason(exc: subprocess.CalledProcessError) -> str:
    stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
    detail = (stderr or "").strip()
    if isinstance(exc, GitCommandError):
        command = exc.command
    else:
        # A hand-built error whose argv is ``git -c core.hooksPath=<devnull> <verb> <args...>``;
        # the hooks override is plumbing, so the command shown is ``git <verb> <args...>``.
        command = " ".join(["git", *map(str, exc.cmd[3:])]) if len(exc.cmd) > 3 else "git"
    if isinstance(exc, GitTimeoutError):
        return f"{command} timed out after {exc.timeout:g} seconds"
    return f"{command} failed" + (f": {detail}" if detail else "")


def _exit_error(
    result: subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str], *asked: str
) -> GitCommandError:
    """The error for a git exit code that is neither of the two answers a caller reads."""
    return GitCommandError(
        result.returncode, ["git", *asked], result.stdout, result.stderr, argv=list(result.args)
    )


def _git_runner(repo: Path) -> Callable[..., None]:
    def run(*argv: str) -> None:
        run_git(repo, *argv)

    return run


def _stage_except(repo: Path, held: Collection[str]) -> None:
    """``git add .`` of everything except the repository-relative paths in *held*."""
    run = _git_runner(repo)
    if not held:
        run("add", ".")
        return
    held_set = set(held)
    specs = [e[3:] for e in _git_z(repo, *_STATUS_ARGV) if e[3:] not in held_set]
    if specs:
        run_git(
            repo,
            "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
            input="\0".join(f":(literal){p}" for p in specs) + "\0",
        )


def _seed_commit(
    repo: Path, message: str, *, allow_empty: bool, exclude: Collection[str] = ()
) -> bool:
    """Stage everything in *repo* except *exclude* and the registered raw hold, and make
    the first commit; ``True`` when the identity fallback was needed. Raises
    :class:`subprocess.CalledProcessError` / :class:`FileNotFoundError` for the caller
    to translate."""
    _require_usable_settings(repo)
    run = _git_runner(repo)
    commit = ["commit", "-q", *(["--allow-empty"] if allow_empty else []), "-m"]
    _stage_except(
        repo, sorted({*_held_raw_paths(repo), *_held_local_paths(repo), *exclude})
    )
    try:
        run(*commit, message)
    except subprocess.CalledProcessError as exc:
        if not _is_identity_error(exc):
            raise
        for key, value in zip(("user.name", "user.email"), _FALLBACK_IDENTITY):
            run("config", "--local", key, value)
        try:
            run(*commit, message)
        except subprocess.CalledProcessError as retry:
            retry.identity_fallback_tried = True  # type: ignore[attr-defined]
            raise
        return True
    return False


def _unavailable(exc: Exception, *, remove: Path | None) -> HistoryUnavailable:
    if remove is not None:
        shutil.rmtree(remove, ignore_errors=True)
    if isinstance(exc, FileNotFoundError):
        return HistoryUnavailable(GIT_MISSING_MESSAGE)
    assert isinstance(exc, subprocess.CalledProcessError)
    return HistoryUnavailable(
        _failure_reason(exc),
        identity_fallback_tried=getattr(exc, "identity_fallback_tried", False),
    )


def _create_repository(
    repo: Path, seed_message: str | None, *, allow_empty: bool = False
) -> InitResult:
    """Create the repository at *repo*, optionally with a seed commit of what is in it.

    The one implementation behind :meth:`GitHistory.initialize` and
    ``GitBackend.open(initialize=True, seed_message=...)``. *allow_empty* lets the seed
    commit land on a tree with nothing in it (a fresh root). On any failure the
    ``.git`` this call made is removed and :class:`HistoryUnavailable` is raised.
    """
    fallback = False
    try:
        _git_runner(repo)("init", "-q")
        if seed_message is not None:
            fallback = _seed_commit(repo, seed_message, allow_empty=allow_empty)
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise _unavailable(exc, remove=repo / ".git") from exc
    return InitResult(created=True, identity_fallback=fallback)


@dataclass(frozen=True)
class RestorePoint:
    """A commit made by :meth:`GitHistory.snapshot`: where a restore returns to."""

    rev: str
    label: str


@dataclass(frozen=True)
class GitCapabilities(Capabilities):
    """:class:`~athenaeum.storage.backend.Capabilities` plus the git pair."""

    history: bool = False
    sync: bool = False


def _has_repository(root: str) -> bool:
    return (Path(root) / ".git").exists()


def _restore_keeping(repo: Path, rev: str, exclude: Collection[str], stash_root: Path) -> None:
    """Return *repo* to *rev* while the held files keep their bytes.

    Held files are *exclude* plus whatever the registered raw hold keeps out of a
    commit. They are copied under *stash_root* (inside the git directory) first and
    copied back after the reset; the copy is removed only on success, so a crash
    leaves them recoverable there.
    """
    # Ignored, the private files would survive the reset only while the rule that ignores
    # them does, and a tracked ignore file goes back to what *rev* holds: keep both.
    ignored = _git_z(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard")
    private = keep_local.held_paths(repo, ignored)
    rules = keep_local.ignore_files(repo, private)
    held = sorted(
        {*exclude, *_held_raw_paths(repo), *_held_local_paths(repo), *private, *rules}
    )
    stash = stash_root / uuid.uuid4().hex
    kept = []
    for rel in held:
        source = repo / rel
        if source.is_file():
            target = stash / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            kept.append(rel)
    restore_repo(repo, rev)
    for rel in kept:
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(stash / rel, target)
    shutil.rmtree(stash, ignore_errors=True)


def _integrate_checked(
    repo: Path,
    branch: str,
    base: str,
    local: str,
    remote: str,
    changes: Mapping[str, bytes | None],
    message: str,
    exclude: Collection[str],
) -> str:
    """The checks of :meth:`GitSync.integrate`, then :func:`write_merge_commit`."""
    tip = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    if tip.decode().strip() != local:
        raise ConflictError(
            f"integrate refused: {branch} is at {tip.decode().strip()}, not {local}"
        )
    for tip_rev in (local, remote):
        if not is_ancestor(repo, base, tip_rev):
            raise ConflictError(f"integrate refused: {base} is not an ancestor of {tip_rev}")
    held = set(exclude)
    merged: dict[str, bytes | None] = {}
    conflicts = []
    for path, data in changes.items():
        if path not in held:
            merged[path] = data
        elif data != read_file_at_revision(repo, local, path):
            conflicts.append(path)
    if conflicts:
        raise ConflictError(
            "integrate refused: the incoming changes touch held paths whose "
            "committed content differs: " + ", ".join(sorted(conflicts))
        )
    return write_merge_commit(
        repo, branch, remote, merged, message, exclude=held, expected_local=local
    )


class GitHistory:
    """The ``history`` capability of one :class:`GitBackend`."""

    def __init__(self, backend: GitBackend) -> None:
        self._backend = backend

    @property
    def _repo(self) -> Path:
        return Path(self._backend.root)

    # -- addressing -----------------------------------------------------------

    def _rel(self, key: Key) -> str:
        """The repository-relative path of *key* (never a journal key)."""
        return str(self._backend.rel_path(key))

    def _rels(self, keys: Collection[Key]) -> list[str]:
        return [self._rel(key) for key in keys]

    # -- required by the protocol ---------------------------------------------

    def initialize(self, *, seed_message: str | None = None) -> InitResult:
        """Create the repository when it is missing.

        Without *seed_message* this is ``git init`` alone. With one it also stages
        everything and makes a first commit, with hooks off for these calls so a
        global ``core.hooksPath`` guard cannot abort the seed of a repository
        just created (athenaeum#2901). When git has no identity a repo-local one
        is set and the commit retried (:attr:`InitResult.identity_fallback`).

        A repository that already exists is left alone (``created=False``). On
        any failure the ``.git`` this call made is removed and
        :class:`HistoryUnavailable` is raised; nothing else is touched.
        """
        if _has_repository(self._backend.root):
            return InitResult(created=False)
        return _create_repository(self._repo, seed_message)

    def seed(self, message: str, exclude: Collection[str] = ()) -> InitResult | None:
        """Make the first commit of the tree, only when HEAD has no commit.

        ``None`` (nothing touched) when the repository already has a commit. Files
        named in *exclude*, and those the registered raw hold keeps out of a commit,
        are left unstaged exactly as :meth:`snapshot` leaves them. The repository
        is not removed on failure: whether to remove it is the opener's call
        (:meth:`discard_created_repository`). An empty tree gets an empty commit.
        The commit runs with hooks off and falls back to a repo-local identity, as
        :meth:`initialize` does; the result's ``created`` is ``True`` and
        ``identity_fallback`` says whether the fallback was used. A failure raises
        :class:`HistoryUnavailable`.
        """
        if self.head() is not None:
            return None
        try:
            fallback = _seed_commit(self._repo, message, allow_empty=True, exclude=exclude)
        except (FileNotFoundError, subprocess.CalledProcessError) as exc:
            raise _unavailable(exc, remove=None) from exc
        self._backend._seed_head = self.head()
        return InitResult(created=True, identity_fallback=fallback)

    def discard_created_repository(self) -> bool:
        """Remove the ``.git`` this backend's :meth:`GitBackend.open` created; else do nothing.

        The rollback of an init: ``True`` only when ``open(initialize=True)`` made the
        repository and it was removed. ``False`` when this open created none, or
        there is no ``.git``. Refused with :class:`ConflictError`, nothing removed,
        when commits were made after the seed (HEAD is neither unborn nor the seed
        commit) or when ``.git`` is a symlink. Nothing but ``.git`` is touched.
        """
        result = self._backend.init_result
        if result is None or not result.created:
            return False
        git_path = self._repo / ".git"
        if git_path.is_symlink():
            raise ConflictError(f"{git_path} is a symlink; it is not removed")
        if not git_path.exists():
            return False
        head = self.head()
        if head is not None and head != self._backend._seed_head:
            raise ConflictError(
                "the repository has commits made after it was created; it is not removed"
            )
        shutil.rmtree(git_path)
        return True

    def snapshot(self, label: str, exclude: Collection[str] = ()) -> RestorePoint | None:
        """Commit every change except *exclude*; ``None`` when there is nothing to commit."""
        sha = _commit_all(self._repo, label, exclude=exclude)
        return None if sha is None else RestorePoint(sha, label)

    def commit(self, keys: Collection[Key], message: str, *, allow_empty: bool = False) -> str:
        """Commit exactly *keys*, nothing else staged or modified; return the new revision."""
        paths = [self._repo / rel for rel in self._rels(keys)]
        rev = commit_paths(self._repo, paths, message, allow_empty=allow_empty)
        if rev is None:
            if _has_repository(self._backend.root):
                raise HistoryError("nothing committed: the named files stay on this machine")
            raise HistoryMismatchError(f"{self._repo} is not inside a git repository")
        return rev

    def head(self) -> str | None:
        return repo_head(self._repo)

    def restore(self, rev: str, exclude: Collection[str] = ()) -> None:
        """Return the tree and HEAD to *rev*; held files keep their bytes.

        Held files are *exclude* plus whatever the registered raw hold keeps out of
        a commit. They are copied into the git directory first and copied back
        after the reset; the copy is removed only on success, so a crash leaves
        them recoverable there.
        """
        _restore_keeping(self._repo, rev, exclude, self._backend.stash_dir())

    def read_at(self, key: Key, rev: str) -> bytes | None:
        return read_file_at_revision(self._repo, rev, self._rel(key))

    def list_at(self, namespace: str, prefix: str, rev: str) -> list[Key]:
        """Keys of *namespace* under *prefix* at *rev*, sorted by name."""
        layout = self._backend.layout_for(namespace)
        found: set[Key] = set()
        for mount in layout.all_mounts:
            for rel in list_files_at_revision(self._repo, rev, mount.directory):
                key = self._backend.key_for(rel)
                if key is not None and key.namespace == namespace and key.name.startswith(prefix):
                    found.add(key)
        return sorted(found, key=lambda key: key.name.encode())

    def changed(self, rev_a: str, rev_b: str, exclude: Collection[str] = ()) -> list[Key]:
        """Keys that differ between two revisions; a path no namespace owns is left out."""
        held = set(exclude)
        keys = []
        for rel in changed_paths(self._repo, rev_a, rev_b):
            key = None if rel in held else self._backend.key_for(rel)
            if key is not None:
                keys.append(key)
        return keys

    def content_id(self, key: Key) -> str:
        """The blob id *key*'s working-tree bytes have, committed or not."""
        return blob_id(self._repo / self._rel(key))

    def pin(self, data: bytes) -> str:
        """Store *data* as a blob no commit holds, kept from ``git gc``; return its id."""
        blob = blob_id_of(self._repo, data)
        return write_blob(self._repo, data, pin_ref=f"refs/athenaeum/pins/{blob}")

    def read_pinned(self, pin_id: str) -> bytes | None:
        # A pinned blob is written raw (never cleaned), so it is read raw.
        return read_blob(self._repo, pin_id)

    def uncommitted(self, keys: Collection[Key]) -> list[Key]:
        """The subset of *keys* with a modified, staged or untracked change.

        A key whose file is gone is not reported, deleted tracked files included
        (the same as ``FilesystemStore.uncommitted_paths``).

        Raises :class:`HistoryMismatchError` when the location has no git
        directory of its own: git would otherwise answer from a repository
        that merely contains it. Every key is reported when git itself fails.
        """
        if not _has_repository(self._backend.root):
            raise HistoryMismatchError(f"{self._repo} has no repository of its own")
        wanted = {self._rel(key): key for key in keys}
        existing = [rel for rel in wanted if (self._repo / rel).exists()]
        if not existing:
            return []
        try:
            entries = _git_z(self._repo, *_STATUS_ARGV, "--", *existing)
        except (subprocess.CalledProcessError, OSError):
            return [wanted[rel] for rel in existing]
        dirty = {entry[3:] for entry in entries}
        return [wanted[rel] for rel in existing if rel in dirty]

    def deletion_messages(self, key: Key, rev_a: str, rev_b: str) -> list[str]:
        return deletion_commit_messages(self._repo, rev_a, rev_b, self._rel(key))


class GitSync:
    """The ``sync`` capability of one :class:`GitBackend`."""

    def __init__(self, backend: GitBackend, *, branch: str | None, remote: str) -> None:
        self._backend = backend
        self._branch = branch
        self._remote = remote
        self._fetched: str | None = None

    @property
    def _repo(self) -> Path:
        return Path(self._backend.root)

    def _branch_name(self) -> str:
        branch = self._branch or current_branch(self._repo)
        if branch is None:
            raise HistoryMismatchError(f"{self._repo} has no branch checked out and none was named")
        return branch

    def remote(self) -> str | None:
        """The URL of the remote, or ``None`` when it is not set."""
        return remote_url(self._repo, self._remote)

    def fetch(self) -> str:
        """Fetch the branch from the remote; return the fetched tip. The tree is untouched."""
        self._fetched = fetch_remote_branch(self._repo, self._branch_name(), self._remote)
        return self._fetched

    def pull(
        self,
        *,
        ff_only: bool = True,
        autostash: bool = True,
        branch: str | None = None,
        rev: str | None = None,
    ) -> PullResult:
        """``git pull`` from the remote; see :func:`pull_branch`. Never raises for a failed pull.

        With no *branch* (and none named when the backend was opened) git pulls the
        checkout's configured upstream.
        """
        return pull_branch(
            self._repo,
            self._remote,
            branch or self._branch,
            ff_only=ff_only,
            autostash=autostash,
            rev=rev,
        )

    def integrate(
        self,
        base: str,
        local: str,
        remote: str,
        changes: Mapping[str, bytes | None],
        *,
        message: str = "Merge remote changes",
        exclude: Collection[str] = (),
    ) -> str:
        """Integrate *remote* into the local branch as one two-parent merge commit.

        *base* is the common ancestor the caller merged against, *local* the
        branch tip it saw. *changes* maps repository paths to merged bytes
        (``None`` deletes). A path in *exclude* is never rewritten, so it must not
        change: *changes* may name it only with the content *local* already
        holds. Refuses (:class:`~athenaeum.storage.backend.ConflictError`) when
        *changes* alters a held path (that would revert or overwrite it silently),
        when the branch moved since *local* was read (checked again when the
        branch is moved), or when *base* is not an ancestor of both tips.
        """
        return _integrate_checked(
            self._repo, self._branch_name(), base, local, remote, changes, message, exclude
        )

    def push(
        self,
        exclude: Collection[str] = (),
        *,
        branch: str | None = None,
        upstream: bool = False,
    ) -> PushResult:
        """Push the branch without force.

        A branch with no commits is not pushable: ``PushFailureReason.OTHER``, never an
        exception. Refuses (``PushFailureReason.OTHER``) when a commit not yet on the remote
        touches a path in *exclude* (a merge commit counts when it differs from
        either parent there): a held path must never leave the machine.

        By default the branch is pushed to the remote branch of its own name. With
        *upstream* the push is ``git push <remote> [branch]`` (:func:`push_upstream`):
        with no *branch*, the checkout's configured upstream under ``push.default``.
        """
        if upstream:
            named = branch or self._branch
            checked = None if named is None else _checked_branch(named)
            return _push_guarded(self._repo, self._remote, checked, exclude, upstream=True)
        target = _checked_branch(branch) if branch is not None else self._branch_name()
        return _push_guarded(self._repo, self._remote, target, exclude, upstream=False)

    def rewritten_since(self, last_seen: str | None) -> bool:
        """Whether the tip the last :meth:`fetch` returned lacks *last_seen*."""
        if self._fetched is None:
            raise HistoryMismatchError("rewritten_since needs a fetch first")
        return remote_history_rewritten(self._repo, last_seen, self._fetched)


class GitBackend(FilesBackend):
    """The files backend over a git working tree, plus ``history`` and ``sync``.

    Open one with :meth:`open`; it refuses unless the declared history matches
    the repository (see :class:`HistoryMismatchError`).
    """

    capabilities: GitCapabilities

    def __init__(
        self,
        root: str | os.PathLike[str],
        layout: Mapping[str, NamespaceLayout] = KNOWLEDGE_ROOT_LAYOUT,
        *,
        history: str = "git",
        sensitive: bool = False,
        hand_edited: Collection[str] = DEFAULT_HAND_EDITED,
        branch: str | None = None,
        remote: str = "origin",
        read_only_roots: Sequence[tuple[Any, ...]] | None = None,
    ) -> None:
        root_text = os.fspath(root)
        if history not in _HISTORY_VALUES:
            raise ValueError(f"history must be one of {_HISTORY_VALUES}, not {history!r}")
        if history != "git":
            where = "a repository exists" if _has_repository(root_text) else "no repository exists"
            raise HistoryMismatchError(
                f"{root_text}: history is declared {history!r} but {where}; "
                "a git backend needs history declared 'git' "
                "(a plain location uses the files backend)"
            )
        if not _has_repository(root_text):
            raise HistoryMismatchError(
                f"{root_text}: history is declared 'git' but there is no repository; "
                "create it with GitBackend.open(..., initialize=True)"
            )
        #: What :meth:`open` did when it created the repository, else ``None``.
        self.init_result: InitResult | None = None
        #: The hooks-and-signing setting this backend was opened with, else ``None``.
        self.hooks_and_signing: bool | None = None
        #: HEAD right after the seed commit this backend made, else ``None``.
        self._seed_head: str | None = None
        self._journal_dir = str(git_dir(Path(root_text)) / "athenaeum" / JOURNAL)
        super().__init__(
            root_text,
            {**layout, JOURNAL: NamespaceLayout(_JOURNAL_DIRECTORY)},
            sensitive=sensitive,
            hand_edited=hand_edited,
            redirects={_JOURNAL_DIRECTORY: self._journal_dir},
            read_only_roots=read_only_roots,
        )
        self.history = GitHistory(self)
        self.sync = GitSync(self, branch=branch, remote=remote)
        base = self.capabilities
        self.capabilities = GitCapabilities(
            read_many=base.read_many,
            read_stream=base.read_stream,
            append=base.append,
            move=base.move,
            size=base.size,
            directories=base.directories,
            history=True,
            sync=self.sync.remote() is not None,
        )

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        layout: Mapping[str, NamespaceLayout] = KNOWLEDGE_ROOT_LAYOUT,
        *,
        history: str = "git",
        initialize: bool = False,
        seed_message: str | None = None,
        hooks_and_signing: bool | None = None,
        **options: object,
    ) -> GitBackend:
        """Open the location, checking the declared *history* against the repository.

        With ``initialize=True`` a declared-``git`` location that has no
        repository yet is created first; without it that case is refused.
        *seed_message* (only with ``initialize``) also stages what the root holds and
        makes the first commit in the same step, with the hooks, identity-fallback and
        clean-up behaviour of :meth:`GitHistory.initialize`; an empty root gets an
        empty seed commit. What was done is on :attr:`init_result`
        (``None`` when this call created no repository). A failure leaves no ``.git``
        behind and raises :class:`HistoryUnavailable`.
        """
        result: InitResult | None = None
        if hooks_and_signing is not None:
            # Before any git runs, the seed commit included. ``None`` records nothing:
            # a backend opened without a setting never changes another one's.
            set_repo_hooks_and_signing(root, hooks_and_signing)
        if seed_message is not None and has_raw_hold(root):
            raise ValueError(
                "seed_message is refused while a raw hold is registered for this root: "
                "it would commit held files; open without it and call history.seed()"
            )
        if initialize and history == "git" and not _has_repository(os.fspath(root)):
            # One path for both: a missing git or a failing init is HistoryUnavailable, and the
            # ``.git`` this call made is removed on any failure.
            result = _create_repository(Path(root), seed_message, allow_empty=True)
        elif seed_message is not None and not initialize:
            raise ValueError("seed_message needs initialize=True")
        try:
            backend = cls(root, layout, history=history, **options)  # type: ignore[arg-type]
        except BaseException:
            if result is not None and result.created:
                shutil.rmtree(Path(root) / ".git", ignore_errors=True)
            raise
        backend.init_result = result
        backend.hooks_and_signing = hooks_and_signing
        if result is not None and seed_message is not None:
            backend._seed_head = backend.history.head()
        return backend

    # -- addressing ----------------------------------------------------------------

    def rel_path(self, key: Key) -> PurePosixPath:
        """The repository-relative path of *key*. A journal key has none: it is never committed."""
        if key.namespace == JOURNAL:
            raise BackendKeyError(f"{key} is in the journal namespace, which git never holds")
        return super().rel_path(key)

    def stash_dir(self) -> Path:
        """Where :meth:`GitHistory.restore` parks held files while it resets the tree."""
        return Path(self._journal_dir).parent / "restore-stash"


# ---------------------------------------------------------------------------
# A repository named by path (athenaeum#3519)
# ---------------------------------------------------------------------------

#: Asked before every :class:`Repository` call with the repository root and the
#: operation (``history.read``, ``history.commit``, ``sync.fetch``, ``sync.push``),
#: and, for a read that names where it reads, a third argument: those paths (absolute,
#: resolved inside the repository). The facade module supplies it (it knows the stores
#: opened in this process and their authorizers); this module must not import the facade.
_repository_gate: Callable[..., None] | None = None

#: ``(take, release)`` of the per-repository sync lease, supplied the same way.
_repository_leases: tuple[Callable[[Path], tuple[str, str]], Callable[[Path], None]] | None = None

#: The only refs :meth:`Repository.pin` writes.
_PIN_NAMESPACE = "refs/athenaeum/"


def set_repository_services(
    *,
    gate: Callable[..., None] | None,
    leases: tuple[Callable[[Path], tuple[str, str]], Callable[[Path], None]] | None,
) -> None:
    """Install the authorization step and the lease of every :class:`Repository`.

    Called once by :mod:`athenaeum.storage.facade` when it is imported.
    ``athenaeum.storage.repository`` and ``athenaeum.storage.Repository`` import the
    facade first, so a handle obtained through the package always has both.
    """
    global _repository_gate, _repository_leases
    _repository_gate = gate
    _repository_leases = leases


def has_repository(root: str | os.PathLike[str]) -> bool:
    """Whether a repository sits exactly at *root* (a parent's repository does not count)."""
    return _has_repository(os.fspath(root))


def repository_root(path: str | os.PathLike[str]) -> Path | None:
    """The top level of the repository that contains *path*, or ``None``.

    Walks up as ``git rev-parse --show-toplevel`` does, starting at the nearest
    directory that exists (so a file, or a path yet to be created, is answered by
    where it would live). ``None`` when no repository contains it or git is not
    installed.
    """
    probe = os.path.abspath(os.fspath(path))
    while not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        top = run_git(None, "-C", probe, "rev-parse", "--show-toplevel", check=False, text=True)
    except FileNotFoundError:
        return None
    found = top.stdout.strip()
    return Path(found) if top.returncode == 0 and found else None


def repository(
    path: str | os.PathLike[str], *, remote: str = "origin", branch: str | None = None
) -> Repository | None:
    """The :class:`Repository` that contains *path*, or ``None`` when there is none.

    For the callers that hold a repository path and no knowledge root, and for a
    surface mounted below its repository's top level. *remote* and *branch* are what
    its sync calls use; with no *branch* they use the checked-out one.
    """
    remote = _checked_remote(remote)
    if branch is not None:
        branch = _checked_branch(branch)
    top = repository_root(path)
    return None if top is None else Repository._at_top_level(top, remote, branch)


def _checked_pin_ref(ref: str) -> str:
    rest = ref[len(_PIN_NAMESPACE) :]
    parts = rest.split("/")
    if (
        not ref.startswith(_PIN_NAMESPACE)
        or not rest
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in parts)
        or ".." in ref
        or any(c in ref for c in ":^~?*[\\@{ \t\n\0")
    ):
        raise ValueError(f"a pin ref must be under {_PIN_NAMESPACE}: {ref!r}")
    return ref


class Repository:
    """History, sync and the sync lease of one git repository, named by its path.

    Get one from :func:`repository`. :attr:`root` is always the repository's top
    level: built directly from a directory inside a repository, the handle is the
    handle of the containing repository, because that is what git acts on (and so what
    the authorization step must be asked about). A directory in no repository is a
    :class:`ValueError`.

    Every path argument is absolute or relative to :attr:`root`. Either form is
    resolved the way the kernel would resolve it and must stay inside the repository:
    a path outside it, or one that leaves it through a symlink, raises
    :class:`ValueError` before git or the filesystem is touched. A path names one file:
    it is passed to git after ``--`` as a literal pathspec, never as a pattern (only
    :meth:`added_paths` takes a pattern). Nothing here uses a shell or a force flag.

    Authorization: when :attr:`root` is at, inside or above a location root of a storage
    facade opened in this process (still held or not: a dropped one is reopened to be
    asked), each call first asks that facade's authorizer, with the ambient
    caller, about every such location: ``history.read`` for the reads,
    ``history.commit`` for the writes, ``sync.fetch`` for :meth:`fetch`, :meth:`pull`,
    :meth:`rewritten_since` and :meth:`remote_url`, and ``sync.push`` for :meth:`push`,
    :meth:`integrate` and :meth:`fast_forward`. That is also what refuses a write on a
    read-only surface. :meth:`tracked_paths` with a prefix, :meth:`read_path_at` and
    :meth:`read_paths_at` name where they read, so for a path that is in the working tree
    and reached through no symlink they ask only about the locations that hold it (and,
    for a prefix, the ones below it); every other call asks about the whole repository.
    A repository no store was opened on in this process is the transitional equivalent
    of the direct git call it replaces. The caller rule is the facade's own: a call
    with no ambient caller is refused (athenaeum#3225) and the authorizer decides for
    the ambient caller. A whole-repository call on a
    repository that holds a location the caller may not read is therefore refused: on
    a knowledge root, which holds the off-corpus location, do repository work inside
    ``acting_as(...)`` as an owner caller (``cli``, ``hook`` or ``scheduled``).

    Held raw files: :meth:`snapshot`, :meth:`commit_paths`, :meth:`restore` and
    :meth:`push` consult the raw hold registered for :attr:`root`, as the functions
    they wrap do; :meth:`remove_paths` and :meth:`move_path` refuse a held path.

    Git policy: every command runs through :func:`~.gitexec.run_git`, or for
    :meth:`read_paths_at` :class:`~.gitexec.ObjectReader`, under the store's
    one policy (no prompt, a timeout, hooks and signing only with
    ``storage.git.hooks_and_signing``). :meth:`pull` and :meth:`push` are no exception.

    Failures raise :class:`~.gitexec.HistoryError` (``athenaeum.storage.HistoryError``).
    """

    def __init__(
        self, root: str | os.PathLike[str], *, remote: str = "origin", branch: str | None = None
    ) -> None:
        top = repository_root(root)
        if top is None:
            raise ValueError(f"{os.fspath(root)!r} is not inside a git repository")
        self._bind(top, remote, branch)

    @classmethod
    def _at_top_level(cls, top: Path, remote: str, branch: str | None) -> Repository:
        """The handle of the repository whose top level is *top* (already resolved by git)."""
        handle = cls.__new__(cls)
        handle._bind(top, remote, branch)
        return handle

    def _bind(self, top: Path, remote: str, branch: str | None) -> None:
        self._root = top
        self._remote = _checked_remote(remote)
        self._branch = None if branch is None else _checked_branch(branch)
        self._fetched: str | None = None

    @property
    def root(self) -> Path:
        """The repository's top level (read-only: it is what every call is authorized on)."""
        return self._root

    def __repr__(self) -> str:
        return f"Repository({str(self.root)!r})"

    # -- plumbing -------------------------------------------------------------------

    def _ask(self, op: str, paths: Sequence[Path] = ()) -> None:
        if _repository_gate is None:
            return
        if paths:
            _repository_gate(self.root, op, paths)
        else:
            _repository_gate(self.root, op)

    def _ask_at(self, op: str, path: str | os.PathLike[str]) -> str:
        """Ask about *op* on *path* and return its repository-relative form.

        Git reads the tree path as it is spelled, and a location is a directory of the
        working tree. The two name the same thing only while every part of *path* below
        the root is there and is not a symlink: then the locations asked are the ones
        that hold that path and any below it. Otherwise (a part is a symlink, so the
        spelled path and the place it leads to differ, or a part is absent, so it cannot
        be placed and its absence must not show in the kind of answer) the whole
        repository is asked about, as for a call that names no path. A path that cannot
        be placed in the repository at all is refused as it always was, after the whole
        repository was asked about, so a caller the repository refuses learns nothing.
        """
        try:
            rel = self._rel(path)
        except ValueError:
            self._ask(op)
            raise
        probe = os.fspath(self.root)
        for name in [] if rel == "." else rel.split("/"):
            probe = os.path.join(probe, name)
            try:
                plain = not stat.S_ISLNK(os.lstat(probe).st_mode)
            except OSError:
                plain = False
            if not plain:
                self._ask(op)
                return rel
        self._ask(op, [self.root / rel])
        return rel

    def _rel(self, path: str | os.PathLike[str]) -> str:
        """The repository-relative form of *path*; :class:`ValueError` when it is outside."""
        text = os.fspath(path)
        if not text or "\0" in text:
            raise ValueError(f"not a path: {text!r}")
        # A relative path is a path below the root, and is checked exactly as an
        # absolute one is: resolved as the kernel would, then placed by identity
        # (storage.paths). A symlinked directory that leads out of the repository is
        # therefore refused in either spelling.
        absolute = text if os.path.isabs(text) else os.path.join(self.root, text)
        try:
            clean = paths.physical_normalize(absolute)
            inside = paths.is_within_path(clean, self.root)
        except paths.PathRefused as exc:
            raise ValueError(f"{text!r} cannot be placed in the repository {self.root}") from exc
        if not inside:
            raise ValueError(f"{text!r} is outside the repository {self.root}")
        # The relative part is found by identity too: a symlinked or differently cased
        # spelling of the root is still the root.
        probe, tail = clean, []
        while True:
            try:
                if os.path.samefile(probe, self.root):
                    break
            except OSError:
                pass  # this part does not exist (yet): keep walking up
            parent, name = os.path.split(probe)
            if parent == probe:
                raise ValueError(f"{text!r} is outside the repository {self.root}")
            tail.append(name)
            probe = parent
        return "/".join(reversed(tail)) or "."

    def _rels(self, paths: Collection[str | os.PathLike[str]]) -> list[str]:
        if isinstance(paths, (str, os.PathLike)):
            raise TypeError("pass a list of paths, not one path")
        return [self._rel(path) for path in paths]

    def _branch_name(self) -> str:
        branch = self._branch or current_branch(self.root)
        if branch is None:
            raise HistoryMismatchError(f"{self.root} has no branch checked out and none was named")
        return branch

    # -- read -----------------------------------------------------------------------

    def head(self) -> str | None:
        """The ``HEAD`` commit, or ``None`` when the repository has no commit."""
        self._ask("history.read")
        return repo_head(self.root)

    def head_info(self) -> tuple[str, str] | None:
        """``(committer date in strict ISO 8601, subject)`` of ``HEAD``, or ``None``."""
        self._ask("history.read")
        result = run_git(self.root, "log", "-1", "--format=%cI%x00%s", check=False, text=True)
        if result.returncode != 0 or "\0" not in result.stdout:
            return None
        date, subject = result.stdout.rstrip("\n").split("\0", 1)
        return date, subject

    def current_branch(self) -> str | None:
        """The checked-out branch, or ``None`` on a detached ``HEAD``."""
        self._ask("history.read")
        return current_branch(self.root)

    def is_clean(self) -> bool:
        """Whether nothing is modified, staged or untracked."""
        self._ask("history.read")
        return repo_is_clean(self.root)

    def uncommitted(self, paths: Collection[str | os.PathLike[str]]) -> list[str]:
        """The subset of *paths* (repository-relative) with a modified, staged or untracked change.

        A path whose file is gone is not reported, a deleted tracked file included.
        Every existing path is reported when git itself fails.
        """
        self._ask("history.read")
        existing = [rel for rel in self._rels(paths) if os.path.lexists(self.root / rel)]
        if not existing:
            return []
        try:
            entries = _git_z(self.root, *_STATUS_ARGV, "--", *map(_literal, existing))
        except (subprocess.CalledProcessError, OSError):
            return existing
        dirty = {entry[3:] for entry in entries}
        return [rel for rel in existing if rel in dirty]

    def status(
        self, paths: Collection[str | os.PathLike[str]], *, timeout: float | None = None
    ) -> list[tuple[str, str]]:
        """``(code, path)`` for each changed file under *paths* (repository-relative).

        *code* is the two-letter ``git status --porcelain=v1`` code (``??`` for an
        untracked file); a directory in *paths* reports every changed file below it,
        untracked files one by one. A path that does not exist is skipped. Read-only:
        git runs with ``GIT_OPTIONAL_LOCKS=0``, so the status read never refreshes the
        index on disk. *timeout* bounds the git call (:class:`~.gitexec.GitTimeoutError`).
        """
        self._ask("history.read")
        existing = [rel for rel in self._rels(paths) if os.path.lexists(self.root / rel)]
        if not existing:
            return []
        out = run_git(
            self.root,
            *_STATUS_ARGV,
            "--",
            *map(_literal, existing),
            text=True,
            env={"GIT_OPTIONAL_LOCKS": "0"},
            timeout=timeout,
        ).stdout
        return [(entry[:2], entry[3:]) for entry in out.split("\0") if entry]

    def tracked_paths(self, prefix: str = "") -> list[str]:
        """Sorted paths git tracks now, under *prefix* when given.

        With a *prefix* that is in the working tree and reached through no symlink, the
        call is authorized on the locations that hold that directory or lie below it;
        otherwise on every location in the repository. A location that refuses refuses
        the call: its paths are never silently left out.
        """
        args = ["ls-files", "-z"]
        if prefix:
            args += ["--", _literal(self._ask_at("history.read", prefix))]
        else:
            self._ask("history.read")
        raw = _git_out(self.root, *args)
        return sorted(p.decode(errors="replace") for p in raw.split(b"\0") if p)

    def committed_files(self, prefix: str = "", *, links: set[str] | None = None) -> list[str]:
        """Sorted paths of the files ``HEAD`` holds, under *prefix* when given; empty when
        there is no commit yet. Authorized as :meth:`tracked_paths` is. Those that are
        symbolic links are put in *links* as well.

        Read from ``HEAD``, not from the index, so an empty answer means nothing is
        committed: a commit, a folder or a branch git cannot read is a
        :class:`~.gitexec.HistoryError`.
        """
        args = ["ls-tree", "-r", "-z", "HEAD"]
        if prefix:
            args += ["--", self._ask_at("history.read", prefix)]
        else:
            self._ask("history.read")
        try:
            raw = _git_out(self.root, *args)
        except GitCommandError:
            # git says this only of a branch with no commit, not of one it cannot read
            log = run_git(
                self.root, "log", "-1", "--no-show-signature", "--format=%H", check=False
            )
            if b"does not have any commits yet" in log.stderr:
                # A branch whose ref was lost leaves its commits behind.
                kinds = ("cat-file", "--batch-all-objects", "--batch-check=%(objecttype)")
                if b"commit" not in _git_out(self.root, *kinds).split():
                    return []
            raise
        entries = [entry.partition(b"\t") for entry in raw.split(b"\0") if entry]
        if links is not None:
            links.update(os.fsdecode(name) for meta, _, name in entries if meta[:6] == b"120000")
        return sorted(os.fsdecode(name) for meta, _, name in entries if meta.split()[1] == b"blob")

    def committed_link_targets(self) -> dict[str, str]:
        """Each symbolic link ``HEAD`` holds, with what it names. The disk is not looked at,
        where the link may be another one by now."""
        self._ask("history.read")
        raw = _git_out(self.root, "ls-tree", "-r", "-z", "HEAD")
        entries = [entry.partition(b"\t") for entry in raw.split(b"\0") if entry]
        held = [(name, meta.split()[2]) for meta, _, name in entries if meta[:6] == b"120000"]
        asked = b"".join(blob + b"\n" for _, blob in held)
        out = run_git(self.root, "cat-file", "--batch", input=asked).stdout if held else b""
        targets: dict[str, str] = {}
        for name, _ in held:
            head, _, out = out.partition(b"\n")
            if not head.split()[-1:][0].isdigit():
                raise HistoryError(f"git could not read a link: {head.decode(errors='replace')}")
            size = int(head.split()[-1])
            targets[os.fsdecode(name)] = os.fsdecode(out[:size])
            out = out[size + 1 :]
        return targets

    def committed_folders(self, folder: str = "") -> list[str]:
        """The names of the folders ``HEAD`` holds directly in *folder*, as committed."""
        args = ["ls-tree", "-d", "-z", "--name-only", "HEAD"]
        if folder:
            args += ["--", f"{self._ask_at('history.read', folder)}/"]
        else:
            self._ask("history.read")
        out = _git_out(self.root, *args)
        return [os.fsdecode(name).rpartition("/")[2] for name in out.split(b"\0") if name]

    def ignored_by(self, paths: Collection[str | os.PathLike[str]]) -> dict[str, Path]:
        """Which of *paths* an ignore rule keeps out of a commit, each with the file the rule
        is in (``git check-ignore``, one process for all). A tracked path is not one.
        """
        self._ask("history.read")
        rels = {self._rel(path): os.fspath(path) for path in paths}
        if not rels:
            return {}
        args = ("check-ignore", "-v", "-z", "--stdin")
        asked = b"".join(os.fsencode(rel) + b"\0" for rel in rels)
        result = run_git(self.root, *args, input=asked, check=False)
        if result.returncode not in (0, 1):
            raise _exit_error(result, *args)
        fields = iter(result.stdout.split(b"\0")[:-1])
        found: dict[str, Path] = {}
        # source, line, pattern, path; a pattern that starts with "!" keeps the path in
        for source, _line, pattern, name in zip(fields, fields, fields, fields, strict=True):
            if not pattern.startswith(b"!"):
                found[rels[os.fsdecode(name)]] = self.root / os.fsdecode(source)
        return found

    def is_ignored(self, path: str | os.PathLike[str]) -> bool:
        """Whether an ignore rule excludes *path* (``git check-ignore``)."""
        self._ask("history.read")
        rel = self._rel(path)
        result = run_git(self.root, "check-ignore", "-q", "--", rel, check=False)
        if result.returncode in (0, 1):
            return result.returncode == 0
        raise _exit_error(result, "check-ignore", "-q", "--", rel)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        """Whether commit *ancestor* is *descendant* or reachable from it."""
        self._ask("history.read")
        return is_ancestor(self.root, ancestor, descendant)

    def merge_base(self, rev_a: str, rev_b: str) -> str | None:
        """The best common ancestor of two revisions, or ``None`` for unrelated histories."""
        self._ask("history.read")
        return common_ancestor(self.root, rev_a, rev_b)

    def merges_between(self, rev_a: str, rev_b: str) -> list[str]:
        """The merge commits reachable from *rev_b* and not from *rev_a*."""
        self._ask("history.read")
        return merge_commits_between(self.root, rev_a, rev_b)

    def commits_touching(
        self, rev_a: str | None, rev_b: str, pathspec: str
    ) -> list[tuple[str, str]]:
        """``(commit, path)`` for each commit in ``rev_a..rev_b`` changing a path matching the glob
        *pathspec* (any case), side branches included, oldest first; *rev_a* ``None`` is the whole
        history of *rev_b* (athenaeum#3300)."""
        self._ask("history.read")
        return commits_touching_between(self.root, rev_a, rev_b, pathspec)

    def pin_checkout_bytes(self, pathspec: str) -> None:
        """Make a checkout write the blob's bytes, unchanged, for paths matching *pathspec*."""
        self._ask("sync.fetch")
        pin_checkout_bytes(self.root, pathspec)

    def changed_paths(self, rev_a: str, rev_b: str) -> list[str]:
        """Sorted paths that differ between two revisions, whoever owns them.

        Unlike the keyed ``history.changed`` of a location this drops nothing: a path
        no namespace owns (``.gitignore``) is listed. A rename is a delete plus an add.
        """
        self._ask("history.read")
        return changed_paths(self.root, rev_a, rev_b)

    def list_paths_at(self, rev: str, prefix: str = "") -> list[str]:
        """Sorted file paths at *rev* under *prefix* (the whole tree when empty)."""
        self._ask("history.read")
        return list_files_at_revision(self.root, rev, self._rel(prefix) if prefix else "")

    def read_path_at(
        self, path: str | os.PathLike[str], rev: str, *, missing_ok: bool = True
    ) -> bytes | None:
        """The bytes of *path* at *rev*, undecoded; ``None`` when the path is absent there.

        The bytes are what a checkout of *rev* would write (the repository's smudge
        filter applied, as :func:`read_file_at_revision`), so they compare and merge
        with working-tree bytes. An unknown *rev* is ``None`` too, unless *missing_ok*
        is false: then it raises :class:`~.gitexec.HistoryError`.

        Authorized on the locations that hold *path*, not on the whole repository, when
        *path* is in the working tree and reached through no symlink. The location is
        decided by the working tree as it is now, whatever *rev* is: a path a location
        holds today is that location's at every revision.
        """
        rel = self._ask_at("history.read", path)
        if missing_ok:
            known = run_git(
                self.root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False
            )
            if known.returncode != 0:
                return None
        return read_file_at_revision(self.root, rev, rel)

    def read_paths_at(
        self,
        paths: Iterable[str | os.PathLike[str]],
        rev: str,
        *,
        on_refused: Callable[[str], None] | None = None,
        on_unplaced: Callable[[str], None] | None = None,
        on_filtered: Callable[[str], None] | None = None,
    ) -> Iterator[tuple[str, bytes | HistoryError | None]]:
        """``(path, content)`` for each of *paths* at *rev*, in order, as :meth:`read_path_at`.

        For many files: a few git processes serve them all, and one content is held at a
        time (athenaeum#4504). A read that fails gives its :class:`~.gitexec.HistoryError`
        as the content.

        Every path is authorized by itself, exactly as :meth:`read_path_at` does it: by this
        call, before anything is read, and again just before its own read, so access
        withdrawn in between is noticed. A refusal is raised; with *on_refused* the refused
        path is passed to it instead, is not read, and the others are. A path that cannot be
        placed in the repository (a link that leads out of it) raises as well, or goes to
        *on_unplaced* in the same way.

        With *on_filtered* no filter of the repository is run: a path that has a
        ``filter`` attribute is passed to it and not read, and the others are read as
        committed.
        """
        # A list: the first round is over when this call returns.
        named = (os.fspath(path) for path in paths)
        asked = list(self._ask_each(named, on_refused, on_unplaced))
        if on_filtered is not None and asked:
            stdin = b"".join(os.fsencode(rel) + b"\0" for _, rel in asked)
            out = run_git(self.root, "check-attr", "-z", "--stdin", "filter", input=stdin)
            fields = iter(out.stdout.split(b"\0")[:-1])
            plain = {
                os.fsdecode(name)
                for name, _, value in zip(fields, fields, fields, strict=True)
                if value in (b"unspecified", b"unset")
            }
            for path, rel in asked:
                if rel not in plain:
                    on_filtered(path)
            asked = [(path, rel) for path, rel in asked if rel in plain]
        allowed = [path for path, _ in asked]
        filters = on_filtered is None
        return self._read_allowed(allowed, rev, on_refused, on_unplaced, filters)

    def _ask_each(
        self,
        paths: Iterable[str],
        on_refused: Callable[[str], None] | None,
        on_unplaced: Callable[[str], None] | None,
    ) -> Iterator[tuple[str, str]]:
        """``(path, repository-relative path)`` of each of *paths* that may be read now."""
        for path in paths:
            try:
                rel = self._ask_at("history.read", path)
            except PermissionError:
                if on_refused is None:
                    raise
                on_refused(path)
            except (ValueError, OSError):
                if on_unplaced is None:
                    raise
                on_unplaced(path)
            else:
                yield path, rel

    def _read_allowed(
        self,
        allowed: list[str],
        rev: str,
        on_refused: Callable[[str], None] | None,
        on_unplaced: Callable[[str], None] | None,
        filters: bool = True,
    ) -> Iterator[tuple[str, bytes | HistoryError | None]]:
        if not allowed:
            return
        reading = ""

        def rels() -> Iterator[str]:
            nonlocal reading
            for reading, rel in self._ask_each(allowed, on_refused, on_unplaced):
                yield rel

        # Named once, so every file is read from the same commit.
        try:
            known = run_git(
                self.root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False
            )
        except GitTimeoutError as exc:
            yield from ((path, exc) for path in allowed)
            return
        if known.returncode != 0:
            yield from ((path, None) for path in allowed)
            return
        commit = known.stdout.decode().strip()
        how: dict[str, bool] = {} if filters else {"filters": False}
        for content in read_files_at_revision(self.root, commit, rels(), **how):
            yield reading, content

    def content_id(self, path: str | os.PathLike[str]) -> str:
        """The blob id the working file's bytes have, committed or not."""
        self._ask("history.read")
        return blob_id(self.root / self._rel(path))

    def content_id_at(self, path: str | os.PathLike[str], rev: str) -> str | None:
        """The blob id of *path* at *rev*, or ``None`` when absent there."""
        self._ask("history.read")
        return blob_id_at_revision(self.root, rev, self._rel(path))

    def content_id_of(self, data: bytes) -> str:
        """The blob id git would give *data*; nothing is written."""
        self._ask("history.read")
        return blob_id_of(self.root, data)

    def read_blob(self, blob: str, path: str | os.PathLike[str] | None = None) -> bytes | None:
        """The bytes of blob *blob*, or ``None``; see :func:`read_blob` for when to pass *path*."""
        self._ask("history.read")
        return read_blob(self.root, blob, None if path is None else self._rel(path))

    def first_commit(self, path: str | os.PathLike[str]) -> str | None:
        """The earliest commit that added *path*, or ``None`` when none did."""
        self._ask("history.read")
        out = run_git(
            self.root,
            "log", "--diff-filter=A", "--format=%H", "--", _literal(self._rel(path)),
            text=True,
        ).stdout
        revs = out.split()
        return revs[-1] if revs else None

    def is_shallow(self) -> bool:
        """Whether this is a shallow clone: its oldest commits are cut off, so a file added
        before the cut is listed as added by the cut commit and history order is lost."""
        self._ask("history.read")
        out = run_git(self.root, "rev-parse", "--is-shallow-repository", text=True).stdout
        return out.strip() == "true"

    def addition_order(self, directory: str | os.PathLike[str]) -> dict[str, int]:
        """``{name: n}`` for every file under *directory* that a commit of ``HEAD`` added.

        Names are relative to *directory*. *n* is the place of the earliest commit that
        added the file in a topological walk of the history (parents before children,
        deterministic for one history), so a file added in an ancestor commit has a smaller
        *n* than one added later in its descendants; files added in one commit share an *n*.
        A file not in the result is not in this repository's history (untracked, or only in
        the working tree); a repository with no commit has an empty result.
        """
        self._ask("history.read")
        if repo_head(self.root) is None:
            return {}
        prefix = self._rel(directory).rstrip("/") + "/"
        tokens = _git_z(
            self.root,
            "log", "--root", "--reverse", "--topo-order", "--diff-filter=A", "--name-only",
            "--format=@@%H", "-z", "--", _literal(prefix),
        )
        order: dict[str, int] = {}
        place = -1
        for token in tokens:
            name = token.lstrip("\n")
            if name.startswith("@@"):
                place += 1
            elif name.startswith(prefix):
                order.setdefault(name[len(prefix) :], place)
        return order

    def log(self, path: str | os.PathLike[str], *, follow: bool = True) -> list[tuple[str, str]]:
        """``(revision, the path's name at that revision)`` for each commit that changed
        *path*, newest first. With *follow* the history continues across renames."""
        self._ask("history.read")
        # NUL-separated, so a name is never quoted: ``@@<rev>``, then ``<status>``
        # followed by one path (two for a rename or copy: the old name, then the new).
        tokens = iter(
            _git_z(
                self.root,
                "log", *(["--follow"] if follow else []), "--format=@@%H", "--name-status",
                "-z", "--", _literal(self._rel(path)),
            )
        )
        found: list[tuple[str, str]] = []
        rev: str | None = None
        for token in tokens:
            if token.startswith("@@"):
                rev = token[2:].strip()
                continue
            status = token.strip()
            name = next(tokens, "")
            if status[:1] in ("R", "C"):
                name = next(tokens, "")
            if rev is not None and name:
                found.append((rev, name))
                rev = None
        return found

    def added_paths(self, *patterns: str, all_refs: bool = True) -> list[str]:
        """Sorted paths matching one of the pathspecs *patterns* that some commit added. The
        history is walked once for all of them.

        With *all_refs* every ref is searched, so a path that has since left the
        checked-out branch is still found; without it, only the history of ``HEAD``.
        """
        self._ask("history.read")
        if not patterns or not all(patterns):
            raise ValueError("an empty pattern would match every path")
        names = _git_z(
            self.root,
            "log", *(["--all"] if all_refs else []), "--diff-filter=A", "--name-only",
            "--format=", "-z", "--", *patterns,
        )
        return sorted({name.lstrip("\n") for name in names} - {""})

    def deletion_messages(self, path: str | os.PathLike[str], rev_a: str, rev_b: str) -> list[str]:
        """Full messages of the commits in ``rev_a..rev_b`` that delete *path*."""
        self._ask("history.read")
        return deletion_commit_messages(self.root, rev_a, rev_b, _literal(self._rel(path)))

    # -- write ----------------------------------------------------------------------

    def snapshot(self, label: str, *, exclude: Collection[str] = ()) -> str | None:
        """Commit every change except *exclude* and the held raw files; the new revision,
        or ``None`` when there was nothing to commit."""
        self._ask("history.commit")
        return _commit_all(self.root, label, exclude=exclude)

    def commit_paths(
        self,
        paths: Collection[str | os.PathLike[str]],
        message: str,
        *,
        allow_empty: bool = False,
    ) -> str | None:
        """Commit exactly *paths*, nothing else staged or modified; return the new revision.

        ``None`` when nothing changed in them (unless *allow_empty*, which records a
        commit anyway), and when every named path is a held raw file. A held path named
        beside others is left out of the commit.
        """
        self._ask("history.commit")
        rels = self._rels(paths)
        held = set(held_raw_paths_for_commit(self.root, rels))
        kept = [rel for rel in rels if rel not in held]
        if not kept:
            return None
        if not allow_empty and not _git_z(self.root, *_STATUS_ARGV, "--", *map(_literal, kept)):
            return None
        targets = [Path(rel) for rel in kept]
        return commit_paths(
            self.root, targets, message, allow_empty=allow_empty, literal=True
        )

    def remove_paths(self, paths: Collection[str | os.PathLike[str]], message: str) -> str:
        """``git rm`` *paths* and commit the removal; return the new revision.

        All or nothing: when git refuses one path (a file with changes that are not
        committed, a path it does not track) nothing is deleted and
        :class:`~.gitexec.HistoryError` is raised. A held raw file is refused the same
        way rather than skipped, because the caller is about to delete it.
        """
        self._ask("history.commit")
        _require_usable_settings(self.root)
        rels = self._rels(paths)
        held = held_raw_paths_for_commit(self.root, rels)
        if held:
            raise HistoryError(
                "refusing to remove held raw files (adopt them first): "
                + ", ".join(sorted(held))
            )
        specs = [_literal(rel) for rel in rels]
        page_changes.note_tree()
        run_git(self.root, "rm", "--quiet", "--", *specs)
        try:
            run_git(self.root, "commit", "-q", "-m", message, "--", *specs)
        except GitCommandError:
            # Put the files back: a removal that was not recorded must not stay staged.
            run_git(self.root, "reset", "-q", "--", *specs, check=False)
            run_git(self.root, "checkout", "--", *specs, check=False)
            raise
        return run_git(self.root, "rev-parse", "HEAD", text=True).stdout.strip()

    def move_path(
        self,
        src: str | os.PathLike[str],
        dst: str | os.PathLike[str],
        message: str | None = None,
    ) -> None:
        """``git mv`` *src* to *dst*, so the file keeps its history.

        An untracked *src* is added first. An existing *dst* is refused, never
        overwritten. With *message* the move is committed (only these two paths);
        without one it is left staged for the caller's own commit. A held raw file is
        refused.

        A refused or failed move leaves nothing behind: everything is checked before
        anything is staged or created, and when git itself then refuses, the source
        is unstaged again and the directories made for *dst* are removed.
        """
        self._ask("history.commit")
        _require_usable_settings(self.root)
        src_rel, dst_rel = self._rel(src), self._rel(dst)
        if held_raw_paths_for_commit(self.root, [src_rel]):
            raise HistoryError(f"refusing to move a held raw file (adopt it first): {src_rel}")
        inside = [rel for rel in keep_local.files_in(self.root) if _is_below(rel, src_rel)]
        if inside or keep_local.held_paths(self.root, [src_rel, dst_rel]):
            raise HistoryError(
                f"refusing to move {src_rel} to {dst_rel}: attribution files stay on this machine"
            )
        if not os.path.lexists(self.root / src_rel):
            raise HistoryError(f"cannot move {src_rel}: there is no such file")
        if os.path.lexists(self.root / dst_rel):
            raise HistoryError(f"refusing to move {src_rel} onto {dst_rel}: it exists")
        tracked = bool(_git_z(self.root, "ls-files", "-z", "--", _literal(src_rel)))
        made: list[Path] = []
        moved = False
        try:
            if not tracked:
                run_git(self.root, "add", "--", _literal(src_rel))
            missing = []
            parent = (self.root / dst_rel).parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                made.append(directory)
            page_changes.note_tree()
            run_git(self.root, "mv", "--", src_rel, dst_rel)  # plain paths: mv takes no magic
            moved = True
            if message is not None:
                # A source git never tracked has no deletion to record.
                specs = [_literal(dst_rel), *([_literal(src_rel)] if tracked else [])]
                run_git(self.root, "commit", "-q", "-m", message, "--", *specs)
        except HistoryError:
            self._undo_move(src_rel, dst_rel, moved=moved, unstage=not tracked, made=made)
            raise

    def _undo_move(
        self, src_rel: str, dst_rel: str, *, moved: bool, unstage: bool, made: list[Path]
    ) -> None:
        """Best effort: put a move that git refused back the way it was."""
        try:
            if moved:
                run_git(self.root, "mv", "--", dst_rel, src_rel, check=False)
            if unstage:
                run_git(self.root, "reset", "-q", "--", _literal(src_rel), check=False)
        except (HistoryError, OSError):
            pass  # the original failure is the one to report
        for directory in reversed(made):
            try:
                directory.rmdir()
            except OSError:
                break  # not empty: something else is there now; leave it

    def restore(self, rev: str, *, exclude: Collection[str] = ()) -> None:
        """Return the tree and ``HEAD`` to *rev* (``reset --hard`` and ``clean -fd``).

        Files in *exclude*, and the held raw files, keep their bytes: they are parked
        inside the git directory while the tree resets. Ignored files are left alone.
        """
        self._ask("history.commit")
        stash_root = git_dir(self.root) / "athenaeum" / "restore-stash"
        _restore_keeping(self.root, rev, exclude, stash_root)

    def pin(self, data: bytes, *, ref: str | None = None) -> str:
        """Store *data* as a blob no commit holds, kept from ``git gc``; return its id.

        *ref* names the ref that keeps it; only refs under ``refs/athenaeum/`` are
        accepted. The default is ``refs/athenaeum/pins/<blob id>``.
        """
        self._ask("history.commit")
        if ref is not None:
            return write_blob(self.root, data, pin_ref=_checked_pin_ref(ref))
        blob = blob_id_of(self.root, data)
        return write_blob(self.root, data, pin_ref=f"{_PIN_NAMESPACE}pins/{blob}")

    # -- sync -----------------------------------------------------------------------

    def remote_url(self, remote: str | None = None) -> str | None:
        """The URL of *remote* (the handle's own by default), or ``None`` when not set."""
        self._ask("sync.fetch")
        return remote_url(self.root, self._remote if remote is None else _checked_remote(remote))

    def fetch(self, branch: str | None = None) -> str:
        """Fetch *branch* (the handle's by default); return its tip. The tree is untouched."""
        self._ask("sync.fetch")
        name = _checked_branch(branch) if branch is not None else self._branch_name()
        self._fetched = fetch_remote_branch(self.root, name, self._remote)
        return self._fetched

    def rewritten_since(self, last_seen: str | None) -> bool:
        """Whether the tip the last :meth:`fetch` returned lacks *last_seen*."""
        self._ask("sync.fetch")
        if self._fetched is None:
            raise HistoryMismatchError("rewritten_since needs a fetch first")
        return remote_history_rewritten(self.root, last_seen, self._fetched)

    def fast_forward(self, rev: str) -> None:
        """Move the branch forward to *rev*, a descendant of its tip. Never rewinds."""
        self._ask("sync.push")
        branch = self._branch_name()
        try:
            fast_forward_branch(self.root, branch, rev)
        except HistoryError:
            raise
        except subprocess.CalledProcessError as exc:
            raise HistoryError(
                f"cannot fast-forward {branch} to {rev}: it does not descend from the branch tip",
                returncode=exc.returncode,
            ) from exc

    def pull(
        self,
        *,
        ff_only: bool = True,
        autostash: bool = True,
        branch: str | None = None,
        rev: str | None = None,
    ) -> PullResult:
        """``git pull [--ff-only] [--autostash] <remote> [branch]``.

        With no *branch* (and none named for the handle) git pulls the checkout's
        configured upstream. A failed pull is never raised: the result carries git's
        exit status and what it reported. Runs under the store's git policy like every
        other command (no hook exception). With *rev*, a full object id already fetched,
        that commit is merged without a second fetch.
        """
        self._ask("sync.fetch")
        return pull_branch(
            self.root,
            self._remote,
            branch or self._branch,
            ff_only=ff_only,
            autostash=autostash,
            rev=rev,
        )

    def integrate(
        self,
        base: str,
        local: str,
        remote: str,
        changes: Mapping[str, bytes | None],
        *,
        message: str = "Merge remote changes",
        exclude: Collection[str] = (),
    ) -> str:
        """Integrate *remote* into the branch as one two-parent merge commit.

        The contract of :meth:`GitSync.integrate`: *changes* maps repository paths to
        merged bytes (``None`` deletes), and the merge is refused
        (:class:`~athenaeum.storage.backend.ConflictError`) when the branch moved since
        *local*, when *base* is not an ancestor of both tips, or when *changes* would
        alter a path in *exclude*.
        """
        self._ask("sync.push")
        return _integrate_checked(
            self.root, self._branch_name(), base, local, remote, changes, message, exclude
        )

    def push(
        self,
        *,
        branch: str | None = None,
        upstream: bool = False,
        exclude: Collection[str] = (),
    ) -> PushResult:
        """Push without force; the result says why a push failed and carries git's exit status.

        By default the branch (*branch*, the handle's, else the checked-out one) is
        pushed to the remote branch of its own name. With *upstream* the push is
        ``git push <remote> [branch]``: with no branch git applies ``push.default``
        and the checkout's configured upstream. Neither form passes a force flag, and
        a forcing or renaming refspec in *branch* is a :class:`ValueError`.

        Refused before git runs when an unpushed commit carries a path in *exclude* or
        a held raw file. Runs under the store's git policy (no hook exception).
        """
        self._ask("sync.push")
        held = {*exclude, *_held_raw_paths(self.root)}
        named = branch or self._branch
        checked = None if named is None else _checked_branch(named)
        if upstream:
            return _push_guarded(self.root, self._remote, checked, held, upstream=True)
        return _push_guarded(
            self.root, self._remote, checked or self._branch_name(), held, upstream=False
        )

    # -- the sync lease -------------------------------------------------------------

    def lease(self) -> tuple[str, str]:
        """Try once to take the repository's sync lease; ``(outcome, detail)``.

        The outcome is ``LEASE_TAKEN`` (this call took it, or this process already
        held it), ``LEASE_HELD`` (another process holds it: leave the repository
        alone) or ``LEASE_NOT_TAKEN`` (no git directory or no file locking: proceed
        unguarded). Never blocks and never raises for a held lease.
        """
        if _repository_leases is None:
            raise HistoryError(
                "the repository lease is not loaded; get the handle from "
                "athenaeum.storage.repository()"
            )
        return _repository_leases[0](self.root)

    def release_lease(self) -> None:
        """Drop the sync lease if this process holds it; otherwise do nothing."""
        if _repository_leases is not None:
            _repository_leases[1](self.root)
