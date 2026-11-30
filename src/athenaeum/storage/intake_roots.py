# SPDX-License-Identifier: Apache-2.0
"""Declared external intake roots (athenaeum#3506, storage epic athenaeum#3221).

A supported layout has ``raw/auto-memory/<scope>`` (or ``raw/auto-memory`` itself)
as a symlink to a directory outside the knowledge directory. The store follows a
symlinked directory under ``raw/`` only when it leads to, or into, a directory
listed in ``storage.intake_roots``; the comparison is by device and inode
(:mod:`athenaeum.storage.paths`), and such a root is read, never written.

Operator ruling (2026-11-29), "seed once, then declared":

* The first ``athenaeum run`` after upgrade records the linked folders it finds
  into ``storage.intake_roots`` and reports them (:func:`record_intake_roots`).
  It does this one time: once the key exists, even as an empty list, nothing is
  ever added to it by the program.
* From then on only a listed folder is read. A linked folder that is not listed
  is refused by the store and named by ``athenaeum doctor`` (:func:`intake_roots_status`).

A listed target is not used (:func:`usable`) when it is not a directory, when it
is the filesystem root or the home directory, when it is at or inside the
machine-local cache, or when it is, is inside, or contains a store location:
a link under ``raw/`` must never become a second, differently-authorized door to
pages, vault records or keys.

Layering: imports :mod:`athenaeum.storage.paths`, ``local`` and ``routing``;
:mod:`athenaeum.config` only inside functions.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.storage import local, paths
from athenaeum.storage.routing import available_adapters

__all__ = [
    "IntakeRoot",
    "IntakeStatus",
    "Recorded",
    "linked_folders",
    "record_intake_roots",
    "intake_roots_status",
    "usable",
]

_log = logging.getLogger(__name__)

#: Unusable declared roots already logged by this process (a store is opened often).
_WARNED: set[tuple[IntakeRoot, str]] = set()


@dataclass(frozen=True)
class IntakeRoot:
    """One symlink under ``raw/`` and the outside directory it leads to."""

    #: The link's place, relative to the knowledge directory (``raw/auto-memory/x``).
    link: str
    #: The absolute directory the link leads to.
    target: str


@dataclass(frozen=True)
class IntakeStatus:
    """What is declared, what of it is used, and what is linked but not declared."""

    #: ``False`` until ``storage.intake_roots`` exists: nothing has been recorded yet.
    recorded: bool
    usable: tuple[IntakeRoot, ...]
    #: A declared root that is not used, with the reason.
    unusable: tuple[tuple[IntakeRoot, str], ...]
    #: Linked folders found under the intake roots that no usable root covers.
    undeclared: tuple[IntakeRoot, ...]


@dataclass(frozen=True)
class Recorded:
    """What the one-time recording wrote, and what it found and left out."""

    recorded: tuple[IntakeRoot, ...]
    skipped: tuple[tuple[IntakeRoot, str], ...]


def _declared(config: dict[str, Any] | None) -> list[IntakeRoot] | None:
    from athenaeum.config import resolve_storage_intake_roots

    pairs = resolve_storage_intake_roots(config)
    return None if pairs is None else [IntakeRoot(link, target) for link, target in pairs]


def _same(one: str | os.PathLike[str], other: str | os.PathLike[str]) -> bool:
    try:
        a, b = os.stat(one), os.stat(other)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _location_roots(config: dict[str, Any] | None, knowledge_root: Path) -> list[Path]:
    """The knowledge directory and the root of every other store location."""
    roots = [knowledge_root]
    for adapter in available_adapters(config).values():
        root = adapter.resolve_root(knowledge_root)
        if root not in roots:
            roots.append(root)
    return roots


def _problem(target: str, config: dict[str, Any] | None, knowledge_root: Path) -> str | None:
    """Why the directory *target* is not used as an intake root, or ``None``."""
    if not os.path.isdir(target):
        return "it is not a directory"
    if _same(target, os.sep):
        return "it is the filesystem root"
    if _same(target, os.path.expanduser("~")):
        return "it is the home directory"
    try:
        if paths.is_within_path(target, local.cache_root()):
            return "it is at or inside the machine-local cache"
        for root in _location_roots(config, knowledge_root):
            if paths.is_within_path(target, root):
                return f"it is at or inside the store location {os.fspath(root)!r}"
            if paths.is_within_path(root, target):
                return f"it contains the store location {os.fspath(root)!r}"
    except (paths.PathRefused, OSError):
        return "it cannot be resolved"
    return None


def usable(config: dict[str, Any] | None, knowledge_root: Path | str) -> list[IntakeRoot]:
    """The declared intake roots the store reads through (see the module docstring).

    Empty when ``storage.intake_roots`` is absent: nothing outside is trusted until
    the first run has recorded what is linked. A root that is not used is logged
    once per process with the reason; ``athenaeum doctor`` reports it too.
    """
    root = Path(knowledge_root)
    out: list[IntakeRoot] = []
    for declared in _declared(config) or []:
        problem = _problem(declared.target, config, root)
        if problem is None:
            out.append(declared)
        elif (declared, problem) not in _WARNED:
            _WARNED.add((declared, problem))
            _log.warning("storage.intake_roots: %s is not used: %s", declared.link, problem)
    return out


def _intake_positions(config: dict[str, Any] | None) -> list[str]:
    """The ``recall.extra_intake_roots`` entries that are places under ``raw/``."""
    recall = config.get("recall") if isinstance(config, dict) else None
    entries = recall.get("extra_intake_roots") if isinstance(recall, dict) else None
    out: list[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, str) or os.path.isabs(os.path.expanduser(entry)):
            continue
        parts = [p for p in entry.strip().split("/") if p not in ("", ".")]
        if len(parts) >= 2 and parts[0] == "raw" and ".." not in parts:
            out.append("/".join(parts))
    return out


def _covered(target: str, roots: Sequence[IntakeRoot]) -> bool:
    """Whether the directory *target* is one of *roots*' targets or inside one (identity)."""
    for root in roots:
        try:
            if paths.is_within_path(target, root.target):
                return True
        except (paths.PathRefused, OSError):
            continue
    return False


def linked_folders(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    *,
    trusted: Sequence[IntakeRoot] | None = None,
) -> list[IntakeRoot]:
    """The symlinked directories at the intake roots under ``raw/`` and one level below.

    Looks at each ``recall.extra_intake_roots`` entry that is a place under ``raw/``
    (``raw/auto-memory`` by default) and at the entries directly inside it, the
    per-scope folders. Each result is the link's place and the directory it leads to,
    with symlinks resolved. Nothing is read but directory entries and link targets.

    With *trusted*, an intake root that is itself a symlink is looked into only when
    it leads into one of those roots: the entries of a folder nobody declared are not
    listed. ``None`` (the one-time recording) looks into every intake root.
    """
    root = Path(knowledge_root)
    found: dict[str, IntakeRoot] = {}

    def note(position: str) -> str | None:
        here = root / position
        if not os.path.islink(here) or not os.path.isdir(here):
            return None
        target = os.fspath(local.probe(here).resolved)
        found.setdefault(position, IntakeRoot(position, target))
        return target

    for position in _intake_positions(config):
        target = note(position)
        if target is not None and trusted is not None and not _covered(target, trusted):
            continue
        try:
            names = sorted(os.listdir(root / position))
        except OSError:
            continue
        for name in names:
            note(f"{position}/{name}")
    return [found[position] for position in sorted(found)]


def intake_roots_status(config: dict[str, Any] | None, knowledge_root: Path | str) -> IntakeStatus:
    """What ``athenaeum doctor`` reports about linked intake folders. Reads no file content."""
    root = Path(knowledge_root)
    declared = _declared(config)
    good: list[IntakeRoot] = []
    bad: list[tuple[IntakeRoot, str]] = []
    for item in declared or []:
        problem = _problem(item.target, config, root)
        if problem is None:
            good.append(item)
        else:
            bad.append((item, problem))
    linked = linked_folders(config, root, trusted=good if declared is not None else None)
    undeclared = [item for item in linked if not _covered(item.target, good)]
    return IntakeStatus(declared is not None, tuple(good), tuple(bad), tuple(undeclared))


def record_intake_roots(knowledge_root: Path | str) -> Recorded | None:
    """Record the linked intake folders into ``storage.intake_roots``, one time.

    ``None`` when the key already exists (nothing is looked at or written). Otherwise
    every linked folder found (:func:`linked_folders`) whose target can be used is
    written to ``athenaeum.yaml`` and logged; an empty list is written when there is
    none, so that this never runs a second time. A folder left out is logged with the
    reason. When ``athenaeum.yaml`` cannot be edited without rewriting other lines,
    :class:`~athenaeum.config.StorageConfigError` is raised and nothing is trusted.
    """
    from athenaeum.config import write_storage_intake_roots
    from athenaeum.storage.loading import load_config

    root = Path(knowledge_root)
    config = load_config(root)
    if _declared(config) is not None:
        return None
    keep: list[IntakeRoot] = []
    skipped: list[tuple[IntakeRoot, str]] = []
    for item in linked_folders(config, root):
        problem = _problem(item.target, config, root)
        if problem is None:
            keep.append(item)
        else:
            skipped.append((item, problem))
    if not write_storage_intake_roots(root, [(item.link, item.target) for item in keep]):
        return None  # recorded by another process in the meantime
    for item in keep:
        _log.warning(
            "storage.intake_roots: recorded the linked folder %s -> %s (read only)",
            item.link,
            item.target,
        )
    for item, problem in skipped:
        _log.warning(
            "storage.intake_roots: the linked folder %s was not recorded: %s",
            item.link,
            problem,
        )
    _log.warning(
        "storage.intake_roots: %d linked folder(s) recorded in athenaeum.yaml. From now on "
        "a linked folder under raw/ is read only when it is listed there.",
        len(keep),
    )
    return Recorded(tuple(keep), tuple(skipped))
