# SPDX-License-Identifier: Apache-2.0
"""Whether a store's ``athenaeum.yaml`` can be used, and what it says, without loading it.

:func:`athenaeum.storage.loading.load_config` answers a file that cannot be read or
parsed with the defaults and a warning. That is not good enough where the defaults would
turn off a rule that keeps something private: a run, every write of a store and every
commit ask here and stop.

Layering: tier 3, storage group. Imports no storage module but
:mod:`athenaeum.storage.local`, so :mod:`athenaeum.storage.backends.git` can import it.
"""

from __future__ import annotations

import logging
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import get_close_matches
from pathlib import Path
from typing import Any

from athenaeum.config_core import (
    HARMLESS_SETTING,
    STORAGE_KEYS,
    ConfigFileError,
    refusal_text,
    settings_in_text,
)
from athenaeum.storage import local
from athenaeum.storage.backends.gitexec import GitCommandError, run_git

__all__ = [
    "config_file_problem",
    "no_settings_record",
    "settings_notes",
    "note_settings",
    "read_settings",
    "require_usable_config_file",
    "settings_in_file",
]

_LOG = logging.getLogger(__name__)

#: The last answer of :func:`config_file_problem` for a root whose file could be read, and
#: the file it was about.
_PROBLEMS: dict[str, tuple[tuple[int, ...], str | None]] = {}



#: The sections that mark a store as one that had settings of its own.
_MARKING = ("storage", "privacy", "access")
#: What athenaeum writes into ``storage:`` by itself.
_WRITTEN_BY_ATHENAEUM = frozenset({"history", "intake_roots"})

#: The last :func:`_committed_settings` of a root, and the history it was read from.
_COMMITTED: dict[str, tuple[tuple[int, int], str | None]] = {}

_UNRECORDED: ContextVar[bool] = ContextVar("athenaeum_no_settings_record", default=False)


def _marks(settings: dict[str, Any]) -> bool:
    """Whether *settings* mark their store (athenaeum#4552): a ``storage``, ``privacy`` or
    ``access`` section with content the owner set. One rule for the record and for a
    committed version."""
    for name in _MARKING:
        section = settings.get(name)
        if isinstance(section, dict) and any(
            value not in (None, "", [], {})
            for key, value in section.items()
            if name != "storage" or key not in _WRITTEN_BY_ATHENAEUM
        ):
            return True
    return False


def _read_history(root: Path | str) -> str | None:
    try:
        log = run_git(
            root, "log", "-n", "20", "--format=%H", "--", "athenaeum.yaml", check=False, text=True
        )
        if log.returncode != 0 and "does not have any commits" not in log.stderr:
            raise OSError(log.stderr.strip())
        for commit in log.stdout.split():
            shown = run_git(root, "show", f"{commit}:./athenaeum.yaml", check=False, text=True)
            if shown.returncode == 0 and _marks(settings_in_text(shown.stdout)[0]):
                return commit
    except (OSError, GitCommandError, UnicodeDecodeError):
        _LOG.warning(
            "%s: the git history of athenaeum.yaml could not be read, so it cannot say "
            "whether this store had settings",
            root,
        )
    return None


def _committed_settings(root: Path | str) -> str | None:
    """The newest commit of the store at *root* whose ``athenaeum.yaml`` marks it. Read
    once, until the history moves."""
    if not (Path(root) / ".git").exists():
        return None
    stamp = local.history_stamp(root)
    known = _COMMITTED.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    commit = _read_history(root)
    if stamp is not None:
        _COMMITTED[str(root)] = (stamp, commit)
    return commit


def _lost_settings(root: Path | str, text: str | None) -> str | None:
    """Why a file that sets nothing, is not there, or has an empty ``storage:``,
    ``privacy:`` or ``access:`` cannot be used in a store that had settings; ``None``
    otherwise."""
    bare: list[str] = []
    if text is not None:
        settings, why = settings_in_text(text)
        if why is not None:
            return None
        bare = [name for name in _MARKING if name in settings and settings[name] is None]
        if settings and not bare:
            return None
    commit = _committed_settings(root)
    if commit is None and not local.has_settings_record(root):
        return None
    if bare:
        what = f"its `{bare[0]}:` is there and empty, as in a file that was cut short"
        other = f"replace the file with `{HARMLESS_SETTING}`"
    else:
        what = "it is gone" if text is None else "it is empty"
        other = f"write `{HARMLESS_SETTING}` into it"
    restore = (
        "Put your settings back"
        if commit is None
        else f"Restore it with `git -C {shlex.quote(str(root))} checkout "
        f"{commit[:12]} -- athenaeum.yaml`"
    )
    return (
        f"{what}, and this store had settings. {restore}, or {other} to go on with the "
        "default settings (what `athenaeum init` wrote, such as the spending limits, is "
        "then gone)"
    )


def read_settings(root: Path | str) -> tuple[str | None, str | None]:
    """``(text, why it cannot be used)`` of the ``athenaeum.yaml`` at the store *root*:
    :func:`athenaeum.storage.local.read_config_checked`, and a store that had settings
    is not given the defaults for a file that lost them (athenaeum#4552)."""
    text, why = local.read_config_checked(root)
    return text, why or _lost_settings(root, text)


@contextmanager
def no_settings_record() -> Iterator[None]:
    """For a write a read-only command makes by the way: it records nothing."""
    token = _UNRECORDED.set(True)
    try:
        yield
    finally:
        _UNRECORDED.reset(token)


def note_settings(root: Path | str) -> None:
    """Record that the store at *root* has settings an empty file would lose. Called on
    the way to a write, so a dry run or a read-only command records nothing."""
    if _UNRECORDED.get() or local.has_settings_record(root):
        return
    text = local.read_config_checked(root)[0]
    if text is None or not _marks(settings_in_text(text)[0]):
        return
    try:
        local.write_settings_record(root)
    except OSError as exc:
        _LOG.warning(
            "%s: could not record that this store has settings (%s); an emptied "
            "athenaeum.yaml is then only known from git history",
            root,
            type(exc).__name__,
        )


def settings_notes(root: Path | str) -> list[str]:
    """What in a usable ``athenaeum.yaml`` at *root* is probably not what was meant: an
    empty file, and a key of ``storage:`` that is one letter or so off a known one."""
    text = local.read_config_checked(root)[0]
    if text is None or text == local.STORE_MARKER_CONFIG:
        return []
    settings, why = settings_in_text(text)
    if why is not None:
        return []
    path = Path(root) / "athenaeum.yaml"
    if not settings:
        if text.strip():
            return []  # all comments, as `init` writes it
        if _lost_settings(root, text) is not None:
            return []  # refused, and reported as that
        return [f"{path} is empty, so the default settings are used"]
    empty = [
        f"{path}: `{name}:` is there and empty, so its defaults are used"
        for name in _MARKING
        if name in settings and settings[name] is None
    ]
    if empty and _lost_settings(root, text) is not None:
        return []
    storage = settings.get("storage") or {}
    return empty + [
        f"{path}: `storage.{key}` is not read; did you mean `storage.{near[0]}`?"
        for key in storage
        if key not in STORAGE_KEYS
        for near in [get_close_matches(str(key), STORAGE_KEYS, n=1, cutoff=0.7)]
        if near
    ]


def config_file_problem(root: Path | str) -> str | None:
    """Why the ``athenaeum.yaml`` at the store *root* cannot be used, or ``None``.

    A file that is there must be readable, UTF-8, valid YAML and a mapping. A missing or
    empty file is no problem for a store that never had settings. The answer names the file
    and, for YAML, the line; it never quotes the file, which may hold a secret. Asked on
    every write, so a file that has not changed is not parsed again. A file that could not
    be read is asked again each time: that can pass without the file changing.
    """
    stamp = local.config_stamp(root)
    known = _PROBLEMS.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    text, why = read_settings(root)
    if text is not None:
        why = why or settings_in_text(text)[1]
    answer = refusal_text(root, why)
    if stamp is not None and text is not None:
        _PROBLEMS[str(root)] = (stamp, answer)
    return answer


def require_usable_config_file(root: Path | str) -> None:
    """Raise :class:`~athenaeum.config_core.ConfigFileError` when the ``athenaeum.yaml`` at
    the store *root* is there and cannot be used."""
    problem = config_file_problem(root)
    if problem is not None:
        raise ConfigFileError(problem)


def settings_in_file(root: Path | str) -> dict[str, Any] | None:
    """The user's own settings in the ``athenaeum.yaml`` at the store *root*, without the
    defaults and without a notice; ``None`` when there is no such file. Raises
    :class:`~athenaeum.config_core.ConfigFileError` for one that cannot be used."""
    text, why = read_settings(root)
    settings: dict[str, Any] = {}
    if text is not None:
        settings, bad = settings_in_text(text)
        why = why or bad
    problem = refusal_text(root, why)
    if problem is not None:
        raise ConfigFileError(problem)
    return None if text is None else settings
