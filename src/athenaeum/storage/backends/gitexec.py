# SPDX-License-Identifier: Apache-2.0
"""The one hardened runner for every ``git`` subprocess the storage seam starts
(storage epic athenaeum#3221, athenaeum#3507).

Every git call in :mod:`athenaeum.storage.backends.git` goes through
:func:`run_git`, or through :class:`ObjectReader` when one git answers many reads
(athenaeum#4504); both start git the same way. A bare
``subprocess.run(["git", ...])`` inherits the caller's
terminal, standard input and environment, so a git that wants a password, a
host-key answer or a commit-signing passphrase can hang a nightly run forever,
and a repository's own hooks run with the operator's privileges. The runner
closes those doors in one place:

* a **timeout** (:data:`DEFAULT_TIMEOUT`; :data:`NETWORK_TIMEOUT` for fetch and
  push). On expiry the whole process group is killed and
  :class:`GitTimeoutError` is raised; a git that hangs never hangs the caller.
* **no terminal and no standard input**: ``stdin`` is ``DEVNULL`` unless the
  caller passes ``input``, and the child runs in its own session, so ``ssh`` and
  ``git`` cannot open ``/dev/tty`` to prompt.
* **no prompts**: ``GIT_TERMINAL_PROMPT=0``, ``GIT_ASKPASS``/``SSH_ASKPASS`` empty
  and ``core.askPass`` unset, so a missing credential fails instead of asking.
* a **pinned locale** (``LC_ALL=C``) so the output the code parses does not
  change with the operator's language.
* **hooks and signing off by default** (operator ruling 2026-11-29): the child
  runs with ``core.hooksPath`` pointing at an empty directory and
  ``commit.gpgsign``, ``tag.gpgsign`` and ``tag.forceSignAnnotated`` false, so
  athenaeum's own commits never run a repository or global hook and never wait
  on a signing key. Turn them back on with ``storage.git.hooks_and_signing: true``
  in ``athenaeum.yaml`` (or ``ATHENAEUM_GIT_HOOKS_AND_SIGNING=1``); git then
  applies the operator's own configuration untouched.
* one **error type**, :class:`GitCommandError` (a :class:`subprocess.CalledProcessError`,
  so existing ``except`` clauses keep working), that carries the full command. It is
  also a :class:`HistoryError`, the name a caller outside the storage package catches
  (``athenaeum.storage.HistoryError``, athenaeum#3519).

Standard library only (the storage seam, tier 3).
"""

from __future__ import annotations

import atexit
import os
import secrets
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, cast, overload

from athenaeum.env_flags import env_bool
from athenaeum.storage import paths

__all__ = [
    "DEFAULT_TIMEOUT",
    "ENV_HOOKS_AND_SIGNING",
    "GitCommandError",
    "GitTimeoutError",
    "HistoryError",
    "NETWORK_TIMEOUT",
    "ObjectReader",
    "hooks_and_signing_enabled",
    "offline_git",
    "run_git",
    "set_repo_hooks_and_signing",
]

#: Seconds a local git command may run before it is killed.
DEFAULT_TIMEOUT: float = 300.0

#: Seconds a ``fetch`` or ``push`` may run (a slow link is not a hang).
NETWORK_TIMEOUT: float = 600.0

#: Seconds to wait for the pipes to close after a timed-out git was killed.
_REAP_TIMEOUT: float = 5.0

#: Environment override for the hooks-and-signing switch (wins over the config).
ENV_HOOKS_AND_SIGNING = "ATHENAEUM_GIT_HOOKS_AND_SIGNING"

#: Repository root (resolved) -> the hooks-and-signing setting its store was opened
#: with. A store opened without a config (``open_store(None, ...)``) registers
#: nothing, so it can never switch another store's setting off.
_POLICY: dict[str, bool] = {}
_policy_lock = threading.Lock()

#: Repository-selecting variables a parent process may have exported. Git would
#: honour them over the directory the caller named, so they are removed.
_SCRUBBED_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
)

_empty_hooks_dir: str | None = None
_empty_hooks_lock = threading.Lock()


def _key(path: str | os.PathLike[str]) -> str:
    return os.path.abspath(os.fspath(path))


def _within(path: str, root: str) -> bool:
    """Whether *path* is *root* or below it, by identity (a case alias or a symlinked
    spelling of a root is that root; no path text is compared).

    A root that cannot be resolved or traversed is no match. Any other error is raised
    rather than read as "no setting", which would silently run git with the default.
    """
    try:
        return paths.is_within_path(path, root)
    except (PermissionError, paths.PathRefused):
        return False


def set_repo_hooks_and_signing(root: str | os.PathLike[str], enabled: bool | None) -> None:
    """Record the setting a store opened on *root* carries; ``None`` forgets it.

    Applies to every git command run in *root* or below it. Another root is not
    affected, and a store opened without a config does not call this at all.
    """
    key = _key(root)
    with _policy_lock:
        for known in list(_POLICY):
            if known != key and _within(known, key) and _within(key, known):
                del _POLICY[known]  # one setting per place, whatever spelling recorded it
        if enabled is None:
            _POLICY.pop(key, None)
        else:
            _POLICY[key] = bool(enabled)


def _registered(location: str | os.PathLike[str] | None) -> bool | None:
    """The setting of the nearest registered root *location* is in or below, else ``None``."""
    here = _key(os.getcwd() if location is None else location)
    with _policy_lock:
        known = list(_POLICY.items())
    nearest: tuple[str, bool] | None = None
    for root, enabled in known:
        if _within(here, root) and (nearest is None or _within(root, nearest[0])):
            nearest = (root, enabled)
    return None if nearest is None else nearest[1]


def hooks_and_signing_enabled(
    repo: str | os.PathLike[str] | None = None, override: bool | None = None
) -> bool:
    """Whether git runs with the operator's own hooks and signing configuration for *repo*.

    The order is the environment variable, then *override*, then the setting
    registered for *repo* (or an ancestor directory), then ``False``. An unreadable
    environment value raises :class:`ValueError` rather than guessing in the
    permissive direction.
    """
    from_env = env_bool(ENV_HOOKS_AND_SIGNING, None, strict=True)
    if from_env is not None:
        return from_env
    if override is not None:
        return override
    return bool(_registered(repo))


def _no_hooks_dir() -> str:
    """An empty directory for ``core.hooksPath`` (made once per process, removed at exit)."""
    global _empty_hooks_dir
    with _empty_hooks_lock:
        if _empty_hooks_dir is None or not os.path.isdir(_empty_hooks_dir):
            path = tempfile.mkdtemp(prefix="athenaeum-no-hooks-")
            atexit.register(shutil.rmtree, path, True)
            _empty_hooks_dir = path
        return _empty_hooks_dir


class HistoryError(Exception):
    """A history or sync operation failed (athenaeum#3519).

    The base of every git failure the storage package raises: a caller catches this one
    name instead of a ``subprocess`` type. :attr:`returncode` is git's exit status (``1``
    when storage itself refused before git ran) and :attr:`stderr` what git reported.
    """

    def __init__(
        self, message: str = "", *, returncode: int = 1, stderr: bytes | str | None = ""
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class GitCommandError(subprocess.CalledProcessError, HistoryError):
    """A git command exited non-zero.

    A :class:`subprocess.CalledProcessError`: ``returncode``, ``stdout`` and
    ``stderr`` are as usual and ``cmd`` is the command the caller asked for
    (``["git", "add", "."]``), so a message names the whole command and never
    just the verb. :attr:`argv` is the argument list that actually ran, with the
    hardening options in front.
    """

    def __init__(
        self,
        returncode: int,
        cmd: list[str],
        output: bytes | str | None,
        stderr: bytes | str | None,
        *,
        argv: list[str],
    ) -> None:
        super().__init__(returncode, cmd, output, stderr)
        self.argv = argv

    @property
    def command(self) -> str:
        """The command as the operator would type it: ``git add .``."""
        return " ".join(map(str, self.cmd))


class GitTimeoutError(GitCommandError):
    """A git command ran past its timeout and was killed (with everything it started)."""

    def __init__(
        self,
        timeout: float,
        cmd: list[str],
        output: bytes | str | None,
        stderr: bytes | str | None,
        *,
        argv: list[str],
    ) -> None:
        super().__init__(-int(signal.SIGKILL), cmd, output, stderr, argv=argv)
        self.timeout = timeout

    def __str__(self) -> str:
        return f"Command '{self.command}' timed out after {self.timeout:g} seconds"


_OFFLINE: ContextVar[bool] = ContextVar("athenaeum_offline_git", default=False)


@contextmanager
def offline_git() -> Iterator[None]:
    """Git started inside this contacts no remote and starts no file system monitor.

    For a read that must only look (athenaeum#4508): a partial clone would otherwise
    fetch a missing object and write it, so here that object counts as not read.
    """
    token = _OFFLINE.set(True)
    try:
        yield
    finally:
        _OFFLINE.reset(token)


def _hardening_options(enabled: bool) -> list[str]:
    settings = ["core.askPass="]
    if _OFFLINE.get():
        # a reader runs no monitor, no hook and no signature program
        settings += [
            "core.fsmonitor=false",
            "log.showSignature=false",
            f"core.hooksPath={_no_hooks_dir()}",
        ]
    if not enabled:
        settings += [
            f"core.hooksPath={_no_hooks_dir()}",
            "commit.gpgsign=false",
            "tag.gpgsign=false",
            "tag.forceSignAnnotated=false",
            "push.gpgSign=false",
        ]
    return [part for setting in settings for part in ("-c", setting)]


def _environment(extra: Mapping[str, str] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    if extra:
        env.update(extra)
    if _OFFLINE.get():
        # no lazy fetch (git 2.45 and later); and no transport at all, on any git
        env.update({"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""})
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "LC_ALL": "C",
            "LANGUAGE": "",
        }
    )
    return env


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)  # its own session: pgid == pid
        else:  # pragma: no cover - non-POSIX
            proc.kill()
    except (ProcessLookupError, PermissionError):
        proc.kill()


@overload
def run_git(
    repo: str | os.PathLike[str] | None,
    *args: str,
    check: bool = ...,
    text: Literal[True],
    input: bytes | str | None = ...,
    env: Mapping[str, str] | None = ...,
    timeout: float | None = ...,
    hooks_and_signing: bool | None = ...,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git(
    repo: str | os.PathLike[str] | None,
    *args: str,
    check: bool = ...,
    text: Literal[False] = ...,
    input: bytes | str | None = ...,
    env: Mapping[str, str] | None = ...,
    timeout: float | None = ...,
    hooks_and_signing: bool | None = ...,
) -> subprocess.CompletedProcess[bytes]: ...


def run_git(
    repo: str | os.PathLike[str] | None,
    *args: str,
    check: bool = True,
    text: bool = False,
    input: bytes | str | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    hooks_and_signing: bool | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Run ``git *args`` (in *repo* when given) and return the completed process.

    Output is always captured; with ``text=True`` it is decoded as file names
    are (UTF-8, undecodable bytes preserved), and a ``str`` *input* is encoded the
    same way. *env* adds variables (``GIT_INDEX_FILE``); the hardening variables
    always win. *timeout* defaults to :data:`DEFAULT_TIMEOUT`.

    Raises :class:`GitCommandError` on a non-zero exit when *check* is true (the
    returned process carries ``returncode`` otherwise, for the callers that read
    an exit code as an answer), :class:`GitTimeoutError` always on a timeout, and
    :class:`FileNotFoundError` when there is no ``git`` on ``PATH``.
    """
    asked = ["git", *map(str, args)]
    where = args[1] if len(args) > 1 and args[0] == "-C" else repo
    enabled = hooks_and_signing_enabled(where, hooks_and_signing)
    argv = ["git", *_hardening_options(enabled), *map(str, args)]
    limit = DEFAULT_TIMEOUT if timeout is None else timeout
    stdin_bytes = os.fsencode(input) if isinstance(input, str) else input
    proc = subprocess.Popen(
        argv,
        cwd=None if repo is None else os.fspath(repo),
        stdin=subprocess.DEVNULL if stdin_bytes is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_environment(env),
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(stdin_bytes, timeout=limit)
    except subprocess.TimeoutExpired as exc:
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=_REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # A descendant in a session of its own (a daemonised ssh control master)
            # still holds the pipes: stop waiting for it rather than hang here.
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
            proc.wait()
            out, err = exc.stdout or b"", exc.stderr or b""
        raise GitTimeoutError(limit, asked, out, err, argv=argv) from exc
    except BaseException:
        _kill_tree(proc)
        proc.wait()
        raise
    stdout: bytes | str = os.fsdecode(out) if text else out
    stderr: bytes | str = os.fsdecode(err) if text else err
    if check and proc.returncode != 0:
        raise GitCommandError(proc.returncode, asked, stdout, stderr, argv=argv)
    return cast(
        "subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]",
        subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr),
    )


class ObjectReader:
    """One ``git cat-file --batch`` that answers many reads, one object at a time.

    Started on the first :meth:`read`, with the environment and options of
    :func:`run_git`, and started again after a git that stopped. Use it as a context
    manager: leaving it ends git. *options* are added to the command (``--filters``).

    A reply is not delimited by the size git announces: with ``--filters`` that is the
    size before the filter ran. Each request is followed by one for a name nothing has,
    random per git process, and the reply ends where git says that name is missing.
    """

    def __init__(
        self, repo: str | os.PathLike[str], *options: str, timeout: float | None = None
    ) -> None:
        self._repo = os.fspath(repo)
        self._asked = ["git", "cat-file", "--batch", *options]
        self._limit = DEFAULT_TIMEOUT if timeout is None else timeout
        self._proc: subprocess.Popen[bytes] | None = None
        self._end = b""

    def __enter__(self) -> ObjectReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def read(self, oid: bytes, path: bytes = b"") -> bytes | None:
        """The content of blob *oid* (as *path*, with ``--filters``), or ``None``.

        ``None`` when git did not answer with that blob, or stopped: the caller reads the
        object on its own to learn why. *path* must fit on one line and not begin with a
        blank. Raises :class:`GitTimeoutError` when one read runs past the timeout.
        """
        proc = self._proc or self._start()
        assert proc.stdin is not None and proc.stdout is not None
        tail = b"\n" + self._end + b" missing\n"
        request = oid + (b" " + path if path else b"") + b"\n" + self._end + b"\n"
        reply = bytearray()
        deadline = time.monotonic() + self._limit
        try:
            proc.stdin.write(request)
            with selectors.DefaultSelector() as ready:
                ready.register(proc.stdout, selectors.EVENT_READ)
                while not reply.endswith(tail):
                    left = deadline - time.monotonic()
                    if left <= 0 or not ready.select(left):
                        self._kill()
                        raise GitTimeoutError(self._limit, self._asked, b"", b"", argv=self._argv())
                    chunk = os.read(proc.stdout.fileno(), 1 << 16)
                    if not chunk:
                        self._kill()
                        return None
                    reply += chunk
        except BrokenPipeError:
            self._kill()
            return None
        except BaseException:
            self._kill()
            raise
        head, newline, content = bytes(reply[: -len(tail)]).partition(b"\n")
        return content if newline and head.startswith(oid + b" blob ") else None

    def close(self) -> None:
        """End git: it stops by itself when its input ends, and is killed if it does not."""
        proc = self._proc
        if proc is None:
            return
        assert proc.stdin is not None
        proc.stdin.close()
        try:
            proc.wait(_REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass
        self._kill()

    def _argv(self) -> list[str]:
        options = _hardening_options(hooks_and_signing_enabled(self._repo))
        return ["git", *options, *self._asked[1:]]

    def _start(self) -> subprocess.Popen[bytes]:
        self._end = b"end." + secrets.token_hex(16).encode()
        self._proc = subprocess.Popen(
            self._argv(),
            cwd=self._repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=_environment(None),
            start_new_session=True,
        )
        return self._proc

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if proc.poll() is None:
            _kill_tree(proc)
        proc.wait()
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                pipe.close()
