# SPDX-License-Identifier: Apache-2.0
"""Whether a privacy rule that had a file of its own is lost (athenaeum#4552).

Each file of ``privacy-rules/`` is one rule. A file that is gone would only turn its rule
off, and what the rule keeps private would become public. So a store that had such a rule
does not go on without it, as with ``athenaeum.yaml`` itself
(:mod:`athenaeum.storage.config_file`), until the owner says it was removed on purpose.

A rule goes by its name: its file may be renamed, or the rule moved into ``athenaeum.yaml``.
That a store had one is known from the newest commit and from the record of the settings.

Layering: tier 3, storage group. Imports no storage module but
:mod:`athenaeum.storage.local` and the git runner, for :mod:`athenaeum.storage.config_file`.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from athenaeum.storage import local
from athenaeum.storage.backends.gitexec import GitCommandError, run_git

__all__ = [
    "RULES_FOLDER",
    "RulesStamp",
    "back_again",
    "lost_rules",
    "recorded_names",
    "rules_stamp",
]

#: The folder of one-rule files under the knowledge root (athenaeum#3998).
RULES_FOLDER = "privacy-rules"

#: The rule files on disk: name, time and size of each.
RulesStamp = tuple[tuple[str, int, int], ...]
_GIT_ERRORS = (OSError, GitCommandError, UnicodeDecodeError)
_NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")

#: The name of the rule in each file of a root, by the state of its files.
_NAMES: dict[str, tuple[RulesStamp, dict[str, str | None]]] = {}
#: The rule files in the newest commit of a root and their hashes, by the state of its history.
_COMMITTED: dict[str, tuple[tuple[int, int], dict[str, str]]] = {}


def _is_rule_file(name: str) -> bool:
    return name.lower().endswith((".yaml", ".yml")) and not name.startswith(".")


def rules_stamp(root: Path | str) -> RulesStamp | None:
    """The state of the rule files at *root*; ``None`` when it cannot be told, which the
    loading of the rules refuses."""
    try:
        with os.scandir(Path(root) / RULES_FOLDER) as entries:
            found = [
                (entry.name, entry.stat().st_mtime_ns, entry.stat().st_size)
                for entry in entries
                if _is_rule_file(entry.name)
            ]
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except OSError:
        return None
    return tuple(sorted(found))


def _rule_name(text: str) -> str | None:
    try:
        rule = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    name = rule.get("name") if isinstance(rule, dict) else None
    return name if isinstance(name, str) and _NAME.fullmatch(name) else None


def _in_files(root: Path | str, stamp: RulesStamp) -> dict[str, str | None]:
    """The name of the rule in each file, ``None`` for one that cannot be read."""
    known = _NAMES.get(str(root))
    if known is not None and known[0] == stamp:
        return known[1]
    found: dict[str, str | None] = {}
    for file, _time, _size in stamp:
        try:
            text = (Path(root) / RULES_FOLDER / file).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            found[file] = None
        else:
            found[file] = _rule_name(text)
    _NAMES[str(root)] = (stamp, found)
    return found


def recorded_names(root: Path | str, stamp: RulesStamp) -> frozenset[str]:
    """What the record of the settings says of the rule files there are now."""
    names = _in_files(root, stamp).values()
    return frozenset(f"{local.SETTINGS_RECORD_RULE}{name}" for name in names if name)


def _committed(root: Path | str, unread: Callable[[Path | str], None]) -> dict[str, str]:
    """The rule files in the newest commit, with git's hash of each. Older commits are not
    asked: a rule that was retired and committed before there was a record is not lost."""
    if not (Path(root) / ".git").exists():
        return {}
    stamp = local.history_stamp(root)
    known = _COMMITTED.get(str(root))
    if stamp is not None and known is not None and known[0] == stamp:
        return known[1]
    try:
        tree = ["ls-tree", "-z", "HEAD", f"{RULES_FOLDER}/"]
        listed = run_git(root, *tree, check=False, text=True)
    except _GIT_ERRORS:
        unread(root)
        return {}
    # An error is a store without a commit. A line is "<mode> blob <hash>\t<path>".
    lines = listed.stdout.split("\0") if listed.returncode == 0 else []
    found = {
        name: line.partition("\t")[0].rpartition(" ")[2]
        for line in lines
        if _is_rule_file(name := line.rpartition("/")[2])
    }
    if stamp is not None:
        _COMMITTED[str(root)] = (stamp, found)
    return found


def _changed(root: Path | str, file: str, committed: str) -> bool:
    """Whether the rule file *file* is not there as it was *committed*."""
    try:
        data = (Path(root) / RULES_FOLDER / file).read_bytes()
    except OSError:
        return True
    made = hashlib.sha1 if len(committed) == 40 else hashlib.sha256
    return made(b"blob %d\0" % len(data) + data).hexdigest() != committed


def _rule_in(root: Path | str, version: str) -> str | None:
    shown = run_git(root, "show", version, check=False, text=True)
    return _rule_name(shown.stdout) if shown.returncode == 0 else None


def _last_version(root: Path | str, rule: str) -> tuple[str, str] | None:
    """``(version, file)`` of the rule named *rule* before the commit that took it away."""
    if not (Path(root) / ".git").exists():
        return None
    try:
        wanted = ["-n", "50", "--diff-filter=D", "--format=%x00%H", "--name-only"]
        log = run_git(root, "log", *wanted, "--", f"{RULES_FOLDER}/", check=False, text=True)
        for part in log.stdout.split("\0")[1:]:
            commit, *files = part.splitlines()
            for file in filter(None, files):
                if _rule_in(root, f"{commit}^:{file}") == rule:
                    return f"{commit[:12]}^", file.rpartition("/")[2]
    except _GIT_ERRORS:
        pass  # only the message is shorter
    return None


def _in_settings(settings: dict[str, Any]) -> tuple[set[str], set[str]]:
    """The names of the rules in ``athenaeum.yaml``, and of those it says were removed."""
    block = settings.get("privacy")
    block = block if isinstance(block, dict) else {}
    rules, removed = block.get("rules"), block.get("removed_rules")
    found = {
        str(rule.get("name"))
        for rule in (rules if isinstance(rules, list) else ())
        if isinstance(rule, dict)
    }
    return found, {str(name) for name in (removed if isinstance(removed, list) else ())}


def back_again(root: Path | str, settings: dict[str, Any]) -> list[str]:
    """The names under ``privacy.removed_rules`` of rules that are there: the rule counts."""
    rules, removed = _in_settings(settings)
    if not removed:
        return []
    here = {name for name in _in_files(root, rules_stamp(root) or ()).values() if name}
    return sorted(removed & (rules | here))


def lost_rules(
    root: Path | str, settings: dict[str, Any], unread: Callable[[Path | str], None]
) -> str | None:
    """Why the store at *root* does not go on: a rule that had a file is in no file and not
    in *settings*, the owner's own. ``None`` when none is lost, or ``privacy.removed_rules``
    names it. *unread* is told of a history that could not be read."""
    stamp = rules_stamp(root)
    if stamp is None:
        return None
    try:
        recorded = local.settings_record(root) or frozenset()
    except OSError:
        recorded = frozenset()
    mark = local.SETTINGS_RECORD_RULE
    had: dict[str, tuple[str, str] | None] = {
        name[len(mark) :]: None for name in recorded if name.startswith(mark)
    }
    for file, hashed in _committed(root, unread).items():
        if not _changed(root, file, hashed):
            continue
        try:
            if name := _rule_in(root, f"HEAD:{RULES_FOLDER}/{file}"):
                had[name] = ("HEAD", file)
        except _GIT_ERRORS:
            unread(root)
    if not had:
        return None
    here = _in_files(root, stamp).values()
    if None in here:
        return None  # the loading of the rules refuses that file and names it
    lost = sorted(set(had).difference(here, *_in_settings(settings)))
    if not lost:
        return None
    ways = []
    there = {name for name, _time, _size in stamp}
    for rule in lost:
        version = had[rule] or _last_version(root, rule)
        if version is not None and version[1] in there:  # it has another rule now
            shown = shlex.quote(f"{version[0]}:{RULES_FOLDER}/{version[1]}")
            ways.append(
                f"put `{rule}` into a file of its own: `git -C {shlex.quote(str(root))} show "
                f"{shown}` prints it"
            )
            continue
        ways.append(
            f"put a file with the rule `{rule}` back"
            if version is None
            else f"restore it with `git -C {shlex.quote(str(root))} checkout "
            f"{shlex.quote(version[0])} -- {shlex.quote(f'{RULES_FOLDER}/{version[1]}')}`"
        )
    return (
        f"the privacy rule {', '.join(f'`{rule}`' for rule in lost)} had a file in "
        f"{RULES_FOLDER}/, and it is in no file there and not in athenaeum.yaml any more. "
        f"To go on, {'; '.join(ways)}. "
        f"Or, if you removed it on purpose, write `removed_rules: [{', '.join(lost)}]` under "
        "`privacy:` in athenaeum.yaml"
    )
