# SPDX-License-Identifier: Apache-2.0
"""Whether a store's ``athenaeum.yaml`` can be used, and what it says, without loading it.

:func:`athenaeum.storage.loading.load_config` answers a file that cannot be read or
parsed with the defaults and a warning. That is not good enough where the defaults would
turn off a rule that keeps something private: a run, every write of a store and every
commit ask here and stop.

Layering: tier 3, storage group. Imports no storage module but
:mod:`athenaeum.storage.local` and :mod:`athenaeum.storage.rule_files`, so
:mod:`athenaeum.storage.backends.git` can import it.
"""

from __future__ import annotations

import logging
import os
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
from athenaeum.storage.rule_files import back_again, lost_rules, recorded_names, rules_stamp

__all__ = [
    "config_file_problem",
    "no_settings_record",
    "settings_record_set_aside",
    "settings_notes",
    "note_settings",
    "read_settings",
    "require_usable_config_file",
    "settings_in_file",
]

_LOG = logging.getLogger(__name__)

#: The last answer of :func:`config_file_problem` for a root whose file could be read, and
#: the state of that file and of the rule files.
_PROBLEMS: dict[str, tuple[Any, str | None]] = {}



#: The sections that mark a store as one that had settings of its own.
_MARKING = ("storage", "privacy", "access")
#: ``privacy.rules`` with a rule in it, which marks apart from its section.
_RULES = "privacy.rules"
#: What athenaeum writes into ``storage:`` by itself.
_WRITTEN_BY_ATHENAEUM = frozenset({"history", "intake_roots"})

#: The newest commit that marks a store, and for each marking section the newest commit in
#: which it had content.
_History = tuple[str | None, dict[str, str]]
#: The last :func:`_committed_settings` of a root, and the history it was read from.
_COMMITTED: dict[str, tuple[tuple[int, int], _History]] = {}
#: Roots whose history could not be read the last time it was asked: nothing learned
#: from such a read is kept.
_UNREAD: set[str] = set()
#: The settings file of a root that :func:`note_settings` has already dealt with.
_NOTED: dict[str, Any] = {}

_UNRECORDED: ContextVar[bool] = ContextVar("athenaeum_no_settings_record", default=False)


def _marked(settings: dict[str, Any]) -> frozenset[str]:
    """The sections that mark a store (athenaeum#4552): ``storage``, ``privacy`` and
    ``access`` with content the owner set. One rule for the record and for a committed
    version."""
    names = set()
    for name in _MARKING:
        section = settings.get(name)
        if isinstance(section, dict) and any(
            value not in (None, "", [], {})
            for key, value in section.items()
            if name != "storage" or key not in _WRITTEN_BY_ATHENAEUM
        ):
            names.add(name)
    privacy = settings.get("privacy")
    if isinstance(privacy, dict) and privacy.get("rules"):
        names.add(_RULES)
    return frozenset(names)


def _unread_history(root: Path | str) -> None:
    _UNREAD.add(str(root))
    _LOG.warning(
        "%s: the git history of athenaeum.yaml could not be read, so it cannot say "
        "whether this store had settings",
        root,
    )


def _read_history(root: Path | str) -> _History:
    _UNREAD.discard(str(root))
    try:
        # AMT: a commit that deleted the file has no version to show
        wanted = ["-n", "20", "--diff-filter=AMT", "--format=%H", "--", "athenaeum.yaml"]
        log = run_git(root, "log", *wanted, check=False, text=True)
        if log.returncode != 0 and "does not have any commits" not in log.stderr:
            raise OSError(log.stderr.strip())
        newest: str | None = None
        by_section: dict[str, str] = {}
        unread = ""
        for commit in log.stdout.split():
            shown = run_git(root, "show", f"{commit}:./athenaeum.yaml", check=False, text=True)
            if shown.returncode != 0:
                unread = shown.stderr.strip() or commit
                continue  # what the other versions give still counts
            names = _marked(settings_in_text(shown.stdout)[0])
            newest = newest or (commit if names else None)
            for name in names:
                by_section.setdefault(name, commit)
            if len(by_section) == len(_MARKING) + 1:  # and the rules
                break
        if unread:
            _unread_history(root)
        return newest, by_section
    except (OSError, GitCommandError, UnicodeDecodeError):
        _unread_history(root)
    return None, {}


def _committed_settings(root: Path | str) -> _History:
    """What the history of the store at *root* says about its ``athenaeum.yaml``. Read
    once, until the history moves; a failed read is not kept."""
    if not (Path(root) / ".git").exists():
        return None, {}
    stamp = local.history_stamp(root)
    known = _COMMITTED.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    found = _read_history(root)
    if stamp is not None and str(root) not in _UNREAD:
        _COMMITTED[str(root)] = (stamp, found)
    return found


def _lost_settings(root: Path | str, text: str | None) -> str | None:
    """Why the file cannot be used in a store that had settings: it is not there, sets
    nothing, or has an empty section that had content before. ``None`` otherwise."""
    bare: list[str] = []
    settings: dict[str, Any] = {}
    if text is not None:
        settings, why = settings_in_text(text)
        if why is not None:
            return None
        bare = [name for name in _MARKING if name in settings and settings[name] is None]
        privacy = settings.get("privacy")
        if isinstance(privacy, dict) and privacy.get("rules", ()) is None:
            bare.append(_RULES)
        # what a run of an older version leaves in an emptied file
        storage = settings.get("storage")
        keys = set(storage) if isinstance(storage, dict) else set()
        left_over = set(settings) == {"storage"} and keys == {"intake_roots"}
        if settings and not bare and not left_over:
            return None
    else:
        left_over = False
    commit, by_section = _committed_settings(root)
    try:
        recorded = local.settings_record(root)
    except OSError:
        _UNREAD.add(str(root))
        # with wiki/ itself closed there is no page to guard, and doctor says why
        if commit is None and os.access(Path(root) / "wiki", os.R_OK | os.X_OK):
            what = "it is gone" if text is None else "it sets nothing that can be used"
            return (
                f"{what}, and whether this store had settings cannot be told: "
                f"{local.SETTINGS_RECORD_RELPATH} cannot be looked at. Make its folder "
                f"readable, or write `{HARMLESS_SETTING}` into the file to go on with the "
                "default settings"
            )
        recorded = None
    if commit is None and recorded is None:
        return None
    # both: a cut file that was committed still has its sections in the record, and a
    # store without a record has them in the older commits
    recorded = recorded and frozenset(
        name for name in recorded if not name.startswith(local.SETTINGS_RECORD_RULE)
    )
    if commit is None and not recorded:
        return None  # a record of rule files alone: this file held nothing
    had = set(by_section) | (recorded or set())
    lost = [name for name in bare if name in had]
    if bare and not lost and not left_over and set(settings) - set(bare):
        return None  # an empty section that never had content, beside real settings
    if lost == [_RULES]:
        what = "its `rules:` under `privacy:` is there and empty, as in a file that was cut short"
        other = "write `rules: []`"
    elif lost:
        what = f"its `{lost[0]}:` is there and empty, as in a file that was cut short"
        other = f"replace the file with `{HARMLESS_SETTING}`"
    elif left_over:
        what = "it holds only `storage.intake_roots`, which athenaeum writes itself"
        other = f"replace the file with `{HARMLESS_SETTING}`"
    else:
        what = "it is gone" if text is None else "it is empty"
        other = f"write `{HARMLESS_SETTING}` into it"
    if lost:
        commit = by_section.get(lost[0])  # the newest version may be the cut one
    restore = (
        "Put your settings back"
        if commit is None
        else f"Restore it with `git -C {shlex.quote(str(root))} checkout "
        f"{commit[:12]} -- athenaeum.yaml`"
    )
    if lost == [_RULES]:
        return f"{what}, and it held rules. {restore}, or {other} to go on without them"
    on_purpose = ""
    if lost and set(settings) - set(bare):  # else deleting it would leave an empty file
        on_purpose = f", or delete the line `{lost[0]}:` if you left it empty on purpose"
    return (
        f"{what}, and this store had settings. {restore}, or {other} to go on with the "
        "default settings (what `athenaeum init` wrote, such as the spending limits, is "
        f"then gone){on_purpose}"
    )


def read_settings(root: Path | str) -> tuple[str | None, str | None]:
    """``(text, why it cannot be used)`` of the ``athenaeum.yaml`` at the store *root*:
    :func:`athenaeum.storage.local.read_config_checked`, and a store that had settings
    is not given the defaults for a file that lost them (athenaeum#4552)."""
    text, why = local.read_config_checked(root)
    why = why or _lost_settings(root, text)
    if why is None:
        settings = {} if text is None else settings_in_text(text)[0]
        why = lost_rules(root, settings, _unread_history)
    return text, why


@contextmanager
def no_settings_record() -> Iterator[None]:
    """For a write a read-only command makes by the way: it records nothing."""
    token = _UNRECORDED.set(True)
    try:
        yield
    finally:
        _UNRECORDED.reset(token)


def note_settings(root: Path | str) -> None:
    """Record that the store at *root* has settings, or rule files, it could lose. Called on
    the way to a write, so a dry run or a read-only command records nothing."""
    if _UNRECORDED.get():
        return
    files = rules_stamp(root)
    stamp = None if files is None else (local.config_stamp(root), files)
    if stamp is not None and _NOTED.get(str(root)) == stamp and local.has_settings_record(root):
        return
    text = local.read_config_checked(root)[0]
    names = frozenset() if text is None else _marked(settings_in_text(text)[0])
    names |= recorded_names(root, files or ())
    if not names:
        return
    try:
        local.write_settings_record(root, names)
    except OSError as exc:
        _LOG.warning(
            "%s: could not record that this store has settings (%s); an emptied "
            "athenaeum.yaml is then only known from git history",
            root,
            type(exc).__name__,
        )
        return
    if stamp is not None:
        _NOTED[str(root)] = stamp


@contextmanager
def settings_record_set_aside(root: Path | str) -> Iterator[None]:
    """Around a pull: an uncommitted record must not stop it (every machine uses the one
    file name), so it is taken out of the way and its names are added to what arrives."""
    path = Path(root) / local.SETTINGS_RECORD_RELPATH
    saved: bytes | None = None
    try:
        relpath = local.SETTINGS_RECORD_RELPATH
        if (Path(root) / ".git").exists() and path.is_file():
            status = run_git(root, "status", "--porcelain", "--", relpath, check=False, text=True)
            if status.stdout.strip():
                saved = path.read_bytes()
                held = run_git(root, "cat-file", "-e", f"HEAD:{relpath}", check=False, text=True)
                if held.returncode == 0:
                    run_git(root, "checkout", "-q", "HEAD", "--", relpath, check=False, text=True)
                else:
                    drop = ["rm", "-q", "--cached", "--ignore-unmatch", "--", relpath]
                    run_git(root, *drop, check=False, text=True)
                    path.unlink()
    except (OSError, GitCommandError) as exc:
        _LOG.warning("%s: the record of the settings stays as it is (%s)", root, type(exc).__name__)
    try:
        yield
    finally:
        if saved is not None:
            try:
                local.write_settings_record(root, local.settings_record_names(saved))
            except OSError as exc:
                _LOG.warning("%s: could not record that this store has settings (%s)", root,
                             type(exc).__name__)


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
    empty += [
        f"{path}: `{name}` is in `privacy.removed_rules` and the rule is there, so it applies"
        for name in back_again(root, settings)
    ]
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
    file, rules = local.config_stamp(root), rules_stamp(root)
    stamp = None if file is None or rules is None else (file, rules)
    known = _PROBLEMS.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    _UNREAD.discard(str(root))
    text, why = read_settings(root)
    if text is not None:
        why = why or settings_in_text(text)[1]
    answer = refusal_text(root, why)
    if stamp is not None and text is not None and str(root) not in _UNREAD:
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
