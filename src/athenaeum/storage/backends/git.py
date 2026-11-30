# SPDX-License-Identifier: Apache-2.0
"""The git backend (storage epic athenaeum#3221, athenaeum#3235).

A :class:`GitBackend` is the plain-files backend
(:class:`~athenaeum.storage.backends.files.FilesBackend`) plus two optional
capabilities, ``history`` and ``sync``, reached as :attr:`GitBackend.history`
and :attr:`GitBackend.sync`. Every git operation the code base performs lives
in this module. ``athenaeum.store`` re-exports the module-level functions below
under their old names until athenaeum#3225, so importers are untouched.

``history`` (:class:`GitHistory`): ``snapshot``, ``commit``, ``head``,
``restore``, ``read_at``, ``list_at``, ``changed``, ``content_id``, ``pin``,
``read_pinned``, ``uncommitted``, ``deletion_messages`` and ``initialize``.
``sync`` (:class:`GitSync`): ``remote``, ``fetch``, ``integrate``, ``push`` and
``rewritten_since``. Every operation that acts on the whole tree takes an
``exclude`` set of repository-relative paths (the screening hold): an excluded
path is never staged, never merged into a commit, never pushed and never
touched by a restore.

History is *declared* by configuration (``storage.history``, with a
per-location override), not probed. :meth:`GitBackend.open` compares the
declaration with the repository on disk and refuses on a mismatch
(:class:`HistoryMismatchError`).

The ``journal`` namespace lives inside the git directory, so it is never
staged and never appears in a commit.

The module-level functions below moved here unchanged from
``athenaeum.store``; behaviour is the same.

Layering: the storage seam (tier 3). Standard library, :mod:`athenaeum.storage.backend`
and :mod:`athenaeum.storage.backends.files` only; it must not import
``athenaeum.store`` (the store imports this module).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

from athenaeum.storage.backend import (
    BackendError,
    BackendKeyError,
    Capabilities,
    ConflictError,
    Key,
)
from athenaeum.storage.backends.files import (
    DEFAULT_HAND_EDITED,
    KNOWLEDGE_ROOT_LAYOUT,
    FilesBackend,
    NamespaceLayout,
)

__all__ = [
    "GitBackend",
    "GitCapabilities",
    "GitHistory",
    "GitSync",
    "GIT_MISSING_MESSAGE",
    "HistoryMismatchError",
    "HistoryUnavailable",
    "InitResult",
    "JOURNAL",
    "PushFailureReason",
    "PushResult",
    "RestorePoint",
    "WorkingTreeNotCleanError",
]


def _repo_has_remote(repo: Path) -> bool:
    """True when the git repository at *repo* has at least one remote."""
    result = subprocess.run(
        ["git", "remote"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


#: A raw-hold: given a repository root and the repository-relative paths git
#: reports as changed under ``raw/``, the subset that must stay out of any
#: commit (athenaeum#3178). Registered per knowledge root by
#: :func:`athenaeum.storage.open_store` and consulted by every whole-directory
#: commit below, so the snapshot, the pre-sync snapshots and the store-move
#: restore points all honour it.
RawHold = Callable[[Path, "list[str]"], "list[str]"]

_RAW_HOLDS: dict[Path, RawHold] = {}


def set_raw_hold(knowledge_root: Path, hold: RawHold | None) -> None:
    """Register (or with ``None`` clear) the raw-hold for *knowledge_root*."""
    key = Path(knowledge_root).resolve()
    if hold is None:
        _RAW_HOLDS.pop(key, None)
    else:
        _RAW_HOLDS[key] = hold


_STATUS_ARGV = ("status", "--porcelain=v1", "-z", "--no-renames", "-uall")


def _git_z(repo: Path, *args: str) -> list[str]:
    out = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout
    return [item for item in out.split("\0") if item]


def _held_raw_paths(repo: Path) -> list[str]:
    """Repository-relative paths the registered hold keeps out of a commit (it scopes them)."""
    hold = _RAW_HOLDS.get(Path(repo).resolve())
    if hold is None:
        return []
    changed = [entry[3:] for entry in _git_z(repo, *_STATUS_ARGV)]
    return hold(repo, changed) if changed else []


def _commit_all(repo: Path, label: str, exclude: Collection[str] = ()) -> str | None:
    """``git add -A`` + ``git commit`` in *repo* iff it has changes; return the
    new HEAD SHA, or ``None`` when there was nothing to commit (or no ``.git``).

    With a raw-hold registered for *repo* (athenaeum#3178) the paths it names
    are never staged: they are left exactly as they are in the working tree.
    *exclude* (athenaeum#3235) names further repository-relative paths held the
    same way.
    """
    if not (repo / ".git").exists():
        return None
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    if not status.stdout.strip():
        return None
    held = sorted({*_held_raw_paths(repo), *exclude})
    if not held:
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    else:
        held_set = set(held)
        specs = [
            entry[3:]
            for entry in _git_z(repo, *_STATUS_ARGV)
            if entry[3:] not in held_set
        ]
        if specs:
            subprocess.run(
                ["git", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"],
                cwd=str(repo),
                check=True,
                input="\0".join(f":(literal){p}" for p in specs) + "\0",
                text=True,
            )
        staged = _git_z(repo, "diff", "--cached", "--name-only", "-z")
        staged_held = [p for p in staged if p in held_set]
        if staged_held:
            # Staged by something else before this call: take it back out.
            subprocess.run(
                ["git", "reset", "-q", "--pathspec-from-file=-", "--pathspec-file-nul"],
                cwd=str(repo),
                check=True,
                input="\0".join(f":(literal){p}" for p in staged_held) + "\0",
                text=True,
            )
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo)).returncode == 0:
            return None
    subprocess.run(["git", "commit", "-m", label], cwd=str(repo), check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def held_raw_paths_for_commit(repo: Path, rel_paths: Sequence[str]) -> list[str]:
    """The subset of *rel_paths* the registered raw-hold keeps out of a commit.

    For a scoped commit that names its own paths (the retirement snapshot).
    ``[]`` when no hold is registered for *repo*.
    """
    hold = _RAW_HOLDS.get(Path(repo).resolve())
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
    result = subprocess.run(
        ["git", "show", f"HEAD:{rel_path}"], cwd=str(repo), capture_output=True
    )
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


def commit_paths(
    root: Path, paths: Sequence[Path], message: str, *, allow_empty: bool = False
) -> str | None:
    """Commit exactly *paths* (and nothing else that is staged or modified) in
    the git repository containing *root*; return the new HEAD SHA.

    ``None`` when *root* is not inside a git repository (nothing is committed).
    With *allow_empty* a commit is written even when *paths* are unchanged (a
    decision answered "keep what is published" still leaves a record).
    Raises ``subprocess.CalledProcessError`` when git refuses.
    """
    top = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if top.returncode != 0 or not top.stdout.strip():
        return None
    repo = top.stdout.strip()
    rels = [str(p) for p in paths]
    subprocess.run(["git", "-C", repo, "add", "--", *rels], check=True, capture_output=True)
    try:
        subprocess.run(
            [
                "git", "-C", repo, "commit", "-m", message, "--only",
                *(["--allow-empty"] if allow_empty else []), "--", *rels,
            ],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError:
        # Leave the index as it was (review on PR athenaeum#2984): a path this
        # call staged must not ride along in a later whole-index commit.
        subprocess.run(["git", "-C", repo, "reset", "-q", "--", *rels], capture_output=True)
        raise
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()


def blob_id(path: Path) -> str:
    """The git object id *path*'s bytes have (``git hash-object``), committed or not."""
    return subprocess.run(
        ["git", "hash-object", "--", str(path)], capture_output=True, text=True, check=True
    ).stdout.strip()


def repo_head(repo: Path) -> str | None:
    """The HEAD commit SHA of the git repository at *repo*, or ``None`` (no repo / no commit)."""
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def repo_is_clean(repo: Path) -> bool:
    """Whether *repo* has no modified, staged or untracked files."""
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=str(repo), capture_output=True, text=True
    )
    return status.returncode == 0 and not status.stdout.strip()


def restore_repo(repo: Path, sha: str) -> None:
    """Return *repo*'s working tree and HEAD to commit *sha* (``reset --hard`` + ``clean -fd``).

    Ignored files are left alone. Raises ``subprocess.CalledProcessError`` on failure.
    """
    subprocess.run(["git", "reset", "--hard", sha], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "clean", "-fd"], cwd=str(repo), check=True, capture_output=True)


# -- Sync read side (athenaeum#2930, design note federation-multi-writer-sync §3.1) --
#
# Read-only git operations a multi-writer sync needs. None writes a commit, moves
# a branch, or touches the working tree; ``fetch_remote_branch`` only adds objects
# and remote-tracking refs. The seam holds no opinion about page content.


def _git_out(repo: Path, *args: str) -> bytes:
    """Run ``git *args`` in *repo*; return stdout bytes. Raises ``CalledProcessError``."""
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True).stdout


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
    _git_out(repo, "fetch", "--quiet", remote, branch)
    return _git_out(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()


def common_ancestor(repo: Path, rev_a: str, rev_b: str) -> str | None:
    """The best common ancestor commit of two revisions, or ``None`` for unrelated histories."""
    result = subprocess.run(
        ["git", "merge-base", rev_a, rev_b], cwd=str(repo), capture_output=True, text=True
    )
    if result.returncode == 0:
        return result.stdout.strip() or None
    if result.returncode == 1:
        return None
    raise subprocess.CalledProcessError(
        result.returncode, result.args, result.stdout, result.stderr
    )


def read_file_at_revision(repo: Path, rev: str, path: str) -> bytes | None:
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
    return _git_out(repo, "cat-file", "--filters", f"{rev}:{path}")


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


def remote_history_rewritten(repo: Path, last_seen: str | None, fetched_tip: str) -> bool:
    """Whether the fetched remote tip no longer contains the commit last seen there.

    ``True`` when *last_seen* is not an ancestor of (or equal to) *fetched_tip*.
    An ordinary fast-forward keeps *last_seen* in the history and is ``False``,
    as is a first sync (``last_seen`` is ``None``). Where "last seen" is kept is
    the caller's concern; this takes it as an argument and stores nothing.
    """
    if last_seen is None:
        return False
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", last_seen, fetched_tip],
        cwd=str(repo),
        capture_output=True,
    )
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    raise subprocess.CalledProcessError(
        result.returncode, result.args, result.stdout, result.stderr
    )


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


@dataclass(frozen=True)
class PushResult:
    """Outcome of :func:`push_branch`. ``reason`` is ``None`` exactly when ``ok``."""

    ok: bool
    reason: PushFailureReason | None = None
    detail: str = ""


def _git_env_c() -> dict[str, str]:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    return env


def build_merged_tree(repo: Path, base_rev: str, changes: Mapping[str, bytes | None]) -> str:
    """Write a tree object: *base_rev*'s tree with *changes* applied; return its SHA.

    *changes* maps a repository path to its merged bytes, or to ``None`` to delete
    it. Built in a throwaway index, so the repository's index, working tree and
    branches are not touched; the only effect is new objects in the object database.
    """
    with tempfile.TemporaryDirectory(prefix="athenaeum-merge-index-") as tmp:
        env = _git_env_c()
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")

        def run(*args: str, stdin: bytes | None = None) -> bytes:
            return subprocess.run(
                ["git", *args],
                cwd=str(repo),
                check=True,
                capture_output=True,
                input=stdin,
                env=env,
            ).stdout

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


def _move_branch(repo: Path, branch: str, old: str, new: str) -> None:
    """Move *branch* from *old* to *new*, a descendant of *old*. The last step of a merge."""
    head = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "HEAD"], cwd=str(repo), capture_output=True, text=True
    )
    if head.returncode == 0 and head.stdout.strip() == f"refs/heads/{branch}":
        # Checked out: advance branch, index and working tree together. A
        # fast-forward cannot leave a conflict marker, and git refuses it rather
        # than overwrite a local change.
        _git_out(repo, "merge", "--ff-only", "--quiet", new)
    else:
        _git_out(repo, "update-ref", f"refs/heads/{branch}", new, old)


def _dirty_outside(repo: Path, exclude: Collection[str]) -> bool:
    """Whether *repo* has a change at a path not named in *exclude*."""
    held = set(exclude)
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
    local_rev = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    local = local_rev.decode().strip()
    if expected_local is not None:
        if local != expected_local:
            raise ConflictError(f"merge refused: {branch} is at {local}, not {expected_local}")
    head = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "HEAD"], cwd=str(repo), capture_output=True, text=True
    )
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
    result = subprocess.run(
        ["git", "push", "--porcelain", remote, f"refs/heads/{branch}:refs/heads/{branch}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        env=_git_env_c(),
    )
    if result.returncode == 0:
        return PushResult(ok=True)
    detail = (result.stderr.strip() or result.stdout.strip())[:2000]
    for line in result.stdout.splitlines():
        if line.startswith("!") and "[rejected]" in line:
            if "(fetch first)" in line or "(non-fast-forward)" in line:
                return PushResult(False, PushFailureReason.REJECTED_REMOTE_MOVED, detail)
    return PushResult(False, PushFailureReason.OTHER, detail)


# -- Sync orchestration helpers (athenaeum#2935, design note §4) -----------
#
# Small read helpers and the fast-forward the integrate sequence needs, so the
# orchestrator in ``sync_integrate`` never shells out to git itself.


def current_branch(repo: Path) -> str | None:
    """The checked-out branch name of *repo*, or ``None`` (detached HEAD / no repo)."""
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() or None if result.returncode == 0 else None


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether commit *ancestor* is *descendant* or reachable from it."""
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=str(repo),
        capture_output=True,
    )
    if result.returncode in (0, 1):
        return result.returncode == 0
    raise subprocess.CalledProcessError(
        result.returncode, result.args, result.stdout, result.stderr
    )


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
    cmd = ["git", "cat-file", "blob", blob]
    if path is not None:
        cmd = ["git", "cat-file", "--filters", f"--path={path}", blob]
    result = subprocess.run(cmd, cwd=str(repo), capture_output=True)
    return result.stdout if result.returncode == 0 else None


def write_blob(repo: Path, data: bytes, pin_ref: str | None = None) -> str:
    """Write *data* into *repo*'s object database as a blob and return its id.

    With *pin_ref* (a ref name under ``refs/``) the blob is also referenced from
    that ref, so ``git gc`` never prunes a version that no commit holds
    (athenaeum#2940: the raiser's payload as last accepted, when the committed
    copy is a merge of it with the target's own edits). Raises
    ``subprocess.CalledProcessError`` when git refuses.
    """
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        input=data,
    ).stdout.decode().strip()
    if pin_ref is not None:
        subprocess.run(
            ["git", "update-ref", pin_ref, blob], cwd=str(repo), check=True, capture_output=True
        )
    return blob


def blob_id_of(repo: Path, data: bytes) -> str:
    """The blob id git would give *data*; nothing is written to the object database."""
    return subprocess.run(
        ["git", "hash-object", "--stdin"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        input=data,
    ).stdout.decode().strip()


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
    # The argv is ``git -c core.hooksPath=<devnull> <verb> <args...>``; the hooks
    # override is plumbing, so the command shown is ``git <verb> <args...>``.
    command = " ".join(["git", *map(str, exc.cmd[3:])]) if len(exc.cmd) > 3 else "git"
    return f"{command} failed" + (f": {detail}" if detail else "")


def _git_runner(repo: Path) -> Callable[..., None]:
    git = ["git", "-c", f"core.hooksPath={os.devnull}"]

    def run(*argv: str) -> None:
        subprocess.run([*git, *argv], cwd=str(repo), check=True, capture_output=True)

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
        subprocess.run(
            [
                "git",
                "-c",
                f"core.hooksPath={os.devnull}",
                "add",
                "-A",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
            ],
            cwd=str(repo),
            check=True,
            capture_output=True,
            input=("\0".join(f":(literal){p}" for p in specs) + "\0").encode(),
        )


def _seed_commit(
    repo: Path, message: str, *, allow_empty: bool, exclude: Collection[str] = ()
) -> bool:
    """Stage everything in *repo* except *exclude* and the registered raw hold, and make
    the first commit; ``True`` when the identity fallback was needed. Raises
    :class:`subprocess.CalledProcessError` / :class:`FileNotFoundError` for the caller
    to translate."""
    run = _git_runner(repo)
    commit = ["commit", "-q", *(["--allow-empty"] if allow_empty else []), "-m"]
    _stage_except(repo, sorted({*_held_raw_paths(repo), *exclude}))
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
        held = sorted({*exclude, *_held_raw_paths(self._repo)})
        stash = self._backend.stash_dir() / uuid.uuid4().hex
        kept = []
        for rel in held:
            source = self._repo / rel
            if source.is_file():
                target = stash / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                kept.append(rel)
        restore_repo(self._repo, rev)
        for rel in kept:
            target = self._repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stash / rel, target)
        shutil.rmtree(stash, ignore_errors=True)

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
        branch = self._branch_name()
        tip = _git_out(
            self._repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"
        ).decode().strip()
        if tip != local:
            raise ConflictError(f"integrate refused: {branch} is at {tip}, not {local}")
        for tip_rev in (local, remote):
            if not is_ancestor(self._repo, base, tip_rev):
                raise ConflictError(f"integrate refused: {base} is not an ancestor of {tip_rev}")
        held = set(exclude)
        merged: dict[str, bytes | None] = {}
        conflicts = []
        for path, data in changes.items():
            if path not in held:
                merged[path] = data
            elif data != read_file_at_revision(self._repo, local, path):
                conflicts.append(path)
        if conflicts:
            raise ConflictError(
                "integrate refused: the incoming changes touch held paths whose "
                "committed content differs: " + ", ".join(sorted(conflicts))
            )
        return write_merge_commit(
            self._repo, branch, remote, merged, message, exclude=held, expected_local=local
        )

    def push(self, exclude: Collection[str] = ()) -> PushResult:
        """Push the branch without force.

        A branch with no commits is not pushable: ``PushFailureReason.OTHER``, never an
        exception. Refuses (``PushFailureReason.OTHER``) when a commit not yet on the remote
        touches a path in *exclude* (a merge commit counts when it differs from
        either parent there): a held path must never leave the machine.
        """
        branch = self._branch_name()
        tip = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
            cwd=str(self._repo),
            capture_output=True,
        )
        if tip.returncode != 0:  # a branch with no commit has nothing to push or to scan
            return PushResult(
                False,
                PushFailureReason.OTHER,
                f"nothing to push: branch {branch!r} has no commits",
            )
        held = sorted(set(exclude))
        if held:
            leaked = _git_z(
                self._repo,
                "log", "--format=", "--name-only", "-z", "--no-renames", "-m",
                f"refs/heads/{branch}", "--not", f"--remotes={self._remote}",
                "--", *(f":(literal){p}" for p in held),
            )
            if leaked:
                return PushResult(
                    False,
                    PushFailureReason.OTHER,
                    "refusing to push: unpushed commits contain held paths: "
                    + ", ".join(sorted(set(leaked))),
                )
        return push_branch(self._repo, branch, self._remote)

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
        #: HEAD right after the seed commit this backend made, else ``None``.
        self._seed_head: str | None = None
        self._journal_dir = str(git_dir(Path(root_text)) / "athenaeum" / JOURNAL)
        super().__init__(
            root_text,
            {**layout, JOURNAL: NamespaceLayout(_JOURNAL_DIRECTORY)},
            sensitive=sensitive,
            hand_edited=hand_edited,
            redirects={_JOURNAL_DIRECTORY: self._journal_dir},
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
        if seed_message is not None and Path(root).resolve() in _RAW_HOLDS:
            raise ValueError(
                "seed_message is refused while a raw hold is registered for this root: "
                "it would commit held files; open without it and call history.seed()"
            )
        if initialize and history == "git" and not _has_repository(os.fspath(root)):
            if seed_message is None:
                subprocess.run(
                    ["git", "init", "-q"], cwd=os.fspath(root), check=True, capture_output=True
                )
                result = InitResult(created=True)
            else:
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
