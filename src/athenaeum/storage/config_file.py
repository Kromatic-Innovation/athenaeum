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

from difflib import get_close_matches
from pathlib import Path
from typing import Any

from athenaeum.config_core import ConfigFileError, refusal_text, settings_in_text
from athenaeum.storage import local
from athenaeum.storage.backends.gitexec import run_git

__all__ = [
    "config_file_problem",
    "settings_notes",
    "note_settings",
    "read_settings",
    "require_usable_config_file",
    "settings_in_file",
]

#: The last answer of :func:`config_file_problem` for a root whose file could be read, and
#: the file it was about.
_PROBLEMS: dict[str, tuple[tuple[int, ...], str | None]] = {}


#: A key that changes nothing, for the owner who wants the defaults.
HARMLESS_SETTING = "auto_recall: true"


def _committed_settings(root: Path | str) -> str | None:
    """The newest commit of the store at *root* whose ``athenaeum.yaml`` sets something."""
    if not (Path(root) / ".git").exists():
        return None
    try:
        log = run_git(
            root, "log", "-n", "20", "--format=%H", "--", "athenaeum.yaml", check=False, text=True
        )
        for commit in log.stdout.split():
            shown = run_git(root, "show", f"{commit}:./athenaeum.yaml", check=False, text=True)
            if shown.returncode == 0 and settings_in_text(shown.stdout)[0]:
                return commit
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _lost_settings(root: Path | str, text: str | None) -> str | None:
    """Why a file that sets nothing, or is not there, cannot be used: the store had
    settings. ``None`` for a file that sets something and for a store that never had any."""
    if text is not None:
        settings, why = settings_in_text(text)
        if settings or why is not None:
            return None
    commit = _committed_settings(root)
    if commit is None and not local.has_settings_record(root):
        return None
    what = "is gone" if text is None else "is empty"
    restore = (
        "Put your settings back"
        if commit is None
        else f"Restore it with `git -C {root} checkout {commit[:12]} -- athenaeum.yaml`"
    )
    return (
        f"it {what}, and this store had settings. {restore}, or write `{HARMLESS_SETTING}` "
        "into it to go on with the default settings"
    )


def read_settings(root: Path | str) -> tuple[str | None, str | None]:
    """``(text, why it cannot be used)`` of the ``athenaeum.yaml`` at the store *root*:
    :func:`athenaeum.storage.local.read_config_checked`, and a store that had settings
    is not given the defaults for an empty or missing file (athenaeum#4552)."""
    text, why = local.read_config_checked(root)
    return text, why or _lost_settings(root, text)


def note_settings(root: Path | str) -> None:
    """Record that the store at *root* has settings an empty file would lose. Called on
    the way to a write, so a dry run or a read-only command records nothing."""
    text = local.read_config_checked(root)[0]
    if text is None:
        return
    settings = settings_in_text(text)[0]
    storage = settings.get("storage") or {}
    if settings.get("privacy") or any(key != "history" for key in storage):
        local.write_settings_record(root)


#: What ``storage:`` reads.
_STORAGE_KEYS = (
    "action",
    "adapters",
    "backend",
    "git",
    "history",
    "intake_roots",
    "mapping",
    "pii_scan_exclude",
    "routes",
    "rules",
    "runlock",
    "undo",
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
        if _lost_settings(root, text) is not None:
            return []  # refused, and reported as that
        return [f"{path} is empty, so the default settings are used"]
    storage = settings.get("storage") or {}
    return [
        f"{path}: `storage.{key}` is not read; did you mean `storage.{near[0]}`?"
        for key in storage
        if key not in _STORAGE_KEYS
        for near in [get_close_matches(str(key), _STORAGE_KEYS, n=1, cutoff=0.7)]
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
