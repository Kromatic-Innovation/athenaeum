# SPDX-License-Identifier: Apache-2.0
"""Declared external intake roots (athenaeum#3506, storage epic athenaeum#3221).

A supported layout has ``raw/auto-memory/<scope>`` (or ``raw/auto-memory`` itself)
as a symlink to a directory outside the knowledge directory. The store follows a
symlinked directory under ``raw/`` only at a place listed in
``storage.intake_roots``, and only while the link there leads to exactly the
directory listed for it. The comparison is by device and inode
(:mod:`athenaeum.storage.paths`), and such a folder is read, never written.

Operator ruling (2026-11-29), "seed once, then declared":

* The first ``athenaeum run`` after upgrade records the linked folders it finds
  into ``storage.intake_roots`` and reports them (:func:`record_intake_roots`).
  It does this one time: once the key exists, even as an empty list, nothing is
  ever added to it by the program.
* From then on only a listed link is read. A linked folder that is not listed
  is refused by the store and named by ``athenaeum doctor``
  (:func:`intake_roots_status`).

A listed target is not used (:func:`usable`) when it is not a directory, when it
is or contains the home directory (which covers the filesystem root), or when it
is, is inside, or contains the machine-local cache or a store location. A link
under ``raw/`` must never become a second, differently-authorized door to pages,
vault records, keys or credentials.

The target is opened once, when it is validated, and every check is made on that
open directory. Its ``(st_dev, st_ino)`` is what the backend is given: the
target's path is never opened again, so a directory swapped in at that path
later is a different object and the link stops being followed.

Absolute ``recall.extra_intake_roots`` entries (athenaeum#3544) are declared the same way,
by their entry: no symlink under ``raw/`` leads to such a folder, so each is given a
place of its own under :data:`EXTRA_PLACE` that names it in the store (``IntakeRoot.extra``
is true), and is read, never written, through that place. They need no recording step, so
a configuration that already names one keeps working. A configured absolute entry that
is missing or is not a directory is an error when the configuration is loaded
(:func:`athenaeum.config.check_extra_intake_roots`). An entry inside the knowledge
directory is ordinary store content and is not declared.

The retire pass is the one thing that may delete in a declared root, and it does so
through the root's own directory at its real path (:func:`intake_root_containing` names the root and
the name below it), never through the symlink under ``raw/``.

Layering: imports :mod:`athenaeum.storage.paths`, ``local`` and ``routing``;
:mod:`athenaeum.config` and
:mod:`athenaeum.config_core` only inside functions.
"""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from athenaeum.storage import local, paths
from athenaeum.storage.routing import available_adapters

__all__ = [
    "EXTRA_PLACE",
    "IntakeRoot",
    "IntakeStatus",
    "Recorded",
    "intake_root_containing",
    "intake_root_leads_to",
    "intake_roots_in_use",
    "intake_roots_status",
    "linked_folders",
    "record_intake_roots",
    "usable",
    "write_storage_intake_roots",
]

_log = logging.getLogger(__name__)

#: Unusable declared roots already logged by this process (a store is opened often).
_WARNED: set[tuple[IntakeRoot, str]] = set()

#: Where the declared roots of absolute ``recall.extra_intake_roots`` entries are named.
EXTRA_PLACE = "raw/_extra-intake"

_DIR = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class IntakeRoot:
    """One symlink under ``raw/`` and the outside directory it leads to."""

    #: The link's place, relative to the knowledge directory (``raw/auto-memory/x``).
    link: str
    #: The absolute directory the link leads to.
    target: str
    #: ``(st_dev, st_ino)`` of the target as it was when validated (:func:`usable`).
    identity: tuple[int, int] | None = field(default=None, compare=False)
    #: ``True`` for the root of an absolute ``recall.extra_intake_roots`` entry: *link* is
    #: then only its name in the store, and no symlink there leads to *target*.
    extra: bool = False


@dataclass(frozen=True)
class IntakeStatus:
    """What is declared, what of it is used, and what is linked but not declared."""

    #: ``False`` until ``storage.intake_roots`` exists: nothing has been recorded yet.
    recorded: bool
    usable: tuple[IntakeRoot, ...]
    #: A declared root that is not used, with the reason.
    unusable: tuple[tuple[IntakeRoot, str], ...]
    #: Symlinked folders anywhere under ``raw/`` that no usable entry covers.
    undeclared: tuple[IntakeRoot, ...]
    #: Usable entries whose place holds no link to their target: nothing is read.
    unlinked: tuple[IntakeRoot, ...] = ()
    #: Symlinked folders stored inside a listed folder (``link`` is their place as a
    #: ``raw/`` path): they are never followed and cannot be listed.
    nested: tuple[str, ...] = ()


@dataclass(frozen=True)
class Recorded:
    """What the one-time recording wrote, and what it found and left out."""

    recorded: tuple[IntakeRoot, ...]
    skipped: tuple[tuple[IntakeRoot, str], ...]


def _declared(config: dict[str, Any] | None) -> list[IntakeRoot] | None:
    from athenaeum.storage_settings import resolve_storage_intake_roots

    pairs = resolve_storage_intake_roots(config)
    return None if pairs is None else [IntakeRoot(link, target) for link, target in pairs]


def _extra_place(target: str) -> str:
    """The name in the store of the absolute extra intake root *target*."""
    digest = hashlib.sha256(target.encode("utf-8", "surrogateescape")).hexdigest()[:10]
    base = os.path.basename(target.rstrip(os.sep)) or "root"
    return f"{EXTRA_PLACE}/{base}-{digest}"


def extra_intake_name(target: str) -> str:
    """The name in the store of the absolute extra intake root *target*."""
    return _extra_place(target)


def _extras(config: dict[str, Any] | None, knowledge_root: Path) -> list[IntakeRoot]:
    """The absolute ``recall.extra_intake_roots`` entries that lie outside the store."""
    recall = config.get("recall") if isinstance(config, dict) else None
    entries = recall.get("extra_intake_roots") if isinstance(recall, dict) else None
    found: dict[str, IntakeRoot] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, str) or not entry.strip():
            continue
        expanded = os.path.expanduser(entry.strip())
        if not os.path.isabs(expanded):
            continue
        target = os.path.abspath(expanded)
        if target not in found and not _in_store(target, config, knowledge_root):
            found[target] = IntakeRoot(_extra_place(target), target, extra=True)
    return list(found.values())


def _in_store(target: str, config: dict[str, Any] | None, knowledge_root: Path) -> bool:
    """Whether *target* is, or is inside, the knowledge directory or another store location."""
    try:
        fd = os.open(target, _DIR)
    except OSError:
        return False
    try:
        return any(_inside(fd, os.fspath(r)) for r in _location_roots(config, knowledge_root))
    finally:
        os.close(fd)


def _location_roots(config: dict[str, Any] | None, knowledge_root: Path) -> list[Path]:
    """The knowledge directory and the root of every other store location."""
    roots = [knowledge_root]
    for adapter in available_adapters(config).values():
        root = adapter.resolve_root(knowledge_root)
        if root not in roots:
            roots.append(root)
    return roots


def _inside(fd: int, place: str | os.PathLike[str]) -> bool:
    """Whether the open directory *fd* is *place* or inside it. A missing place holds nothing."""
    try:
        place_fd = os.open(place, _DIR)
    except OSError:
        return False
    try:
        return paths.is_within(fd, place_fd)
    finally:
        os.close(place_fd)


def _pin(
    target: str,
    config: dict[str, Any] | None,
    knowledge_root: Path,
    cache_dir: Path | str | None,
) -> tuple[tuple[int, int] | None, str | None]:
    """``(identity, None)`` of a usable *target*, or ``(None, why it is not used)``.

    The directory is opened once and every check is made on that descriptor, so the
    identity returned is the identity of the directory that was checked.
    """
    try:
        fd = os.open(target, _DIR)
    except OSError:
        return None, "it is not a directory"
    try:
        if paths.is_within(os.path.expanduser("~"), fd):
            return None, "it is, or contains, the home directory"
        places = [("the machine-local cache", os.fspath(local.cache_root(cache_dir)))]
        places += [
            (f"the store location {os.fspath(root)!r}", os.fspath(root))
            for root in _location_roots(config, knowledge_root)
        ]
        for what, place in places:
            if paths.is_within(place, fd):
                return None, f"it is, or contains, {what}"
            if _inside(fd, place):
                return None, f"it is inside {what}"
        return paths.identity(fd), None
    except (paths.PathRefused, OSError):
        return None, "it cannot be resolved"
    finally:
        os.close(fd)


def _checked(
    config: dict[str, Any] | None, knowledge_root: Path, cache_dir: Path | str | None
) -> tuple[list[IntakeRoot], list[tuple[IntakeRoot, str]]]:
    good: list[IntakeRoot] = []
    bad: list[tuple[IntakeRoot, str]] = []
    for declared in [*(_declared(config) or []), *_extras(config, knowledge_root)]:
        pinned, problem = _pin(declared.target, config, knowledge_root, cache_dir)
        if pinned is None:
            bad.append((declared, problem or "it cannot be resolved"))
        else:
            good.append(IntakeRoot(declared.link, declared.target, pinned, declared.extra))
    return good, bad


def usable(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    cache_dir: Path | str | None = None,
) -> list[IntakeRoot]:
    """The declared intake roots the store reads through, each with its pinned identity.

    Empty when ``storage.intake_roots`` is absent: nothing outside is trusted until
    the first run has recorded what is linked. *cache_dir* is the store's own cache
    directory (the default cache root when ``None``). A root that is not used is
    logged once per process with the reason; ``athenaeum doctor`` reports it too.
    """
    good, bad = _checked(config, Path(knowledge_root), cache_dir)
    for declared, problem in bad:
        if (declared, problem) not in _WARNED:
            _WARNED.add((declared, problem))
            _log.warning("storage.intake_roots: %s is not used: %s", declared.link, problem)
    return good


def leads_to(knowledge_root: Path | str, root: IntakeRoot) -> bool:
    """Whether *root*'s directory is, right now, the one it was pinned to.

    For a linked root, that the symlink at its place leads to it; for the root of an
    absolute extra entry, that the directory at its path is it.
    """
    place = root.target if root.extra else Path(knowledge_root) / root.link
    try:
        if not root.extra and not os.path.islink(place):
            return False
        st = os.stat(place)
    except OSError:
        return False
    return root.identity == (st.st_dev, st.st_ino)


def intake_root_containing(
    roots: Sequence[IntakeRoot], path: str | os.PathLike[str]
) -> tuple[IntakeRoot, str] | None:
    """``(root, name below it)`` for the file *path* inside one of *roots*, or ``None``.

    Decided by identity: the file's directory is opened and its names are found by inode
    up to the root's pinned directory (:func:`athenaeum.storage.paths.names_beneath`),
    so the name returned is the one the directories store, and a delete addressed by
    it, from the root's own directory, never passes a link under ``raw/``. A root counts
    only while it still is the directory it was pinned to; the caller asks
    :func:`leads_to` for the knowledge directory's view of that.
    """
    try:
        parent_fd = os.open(os.path.dirname(os.fspath(path)), _DIR)
    except OSError:
        return None
    try:
        for root in roots:
            try:
                root_fd = paths.open_declared_dir(root.target, root.identity or (-1, -1))
            except (OSError, paths.PathRefused):
                continue
            try:
                names = paths.names_beneath(parent_fd, root_fd)
            except (OSError, paths.PathRefused):
                names = None
            finally:
                os.close(root_fd)
            if names is not None:
                return root, "/".join([*names, os.path.basename(os.fspath(path))])
        return None
    finally:
        os.close(parent_fd)


def intake_roots_in_use(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    cache_dir: Path | str | None = None,
) -> list[IntakeRoot]:
    """The :func:`usable` roots that are, right now, the directories they were pinned to."""
    return [r for r in usable(config, knowledge_root, cache_dir) if leads_to(knowledge_root, r)]


def intake_root_leads_to(knowledge_root: Path | str, root: IntakeRoot) -> bool:
    """:func:`leads_to`, under the name the storage package exports."""
    return leads_to(knowledge_root, root)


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


def linked_folders(knowledge_root: Path | str) -> list[IntakeRoot]:
    """Every symlinked directory stored under ``raw/``: its place and where it leads.

    Walks the real directories under ``raw/`` and follows no link, so a link stored
    inside an outside folder is never seen here. Nothing is read but directory
    entries and link targets. ``raw`` itself being a symlink yields nothing.
    """
    root = Path(knowledge_root)
    raw = root / "raw"
    if os.path.islink(raw):
        return []
    found: list[IntakeRoot] = []
    for directory, dirnames, filenames in os.walk(raw, followlinks=False):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in sorted([*dirnames, *filenames]):
            here = os.path.join(directory, name)
            if os.path.islink(here) and os.path.isdir(here):
                place = Path(here).relative_to(root).as_posix()
                found.append(IntakeRoot(place, os.fspath(local.probe(here).resolved)))
    return sorted(found, key=lambda item: item.link)


def _nested(knowledge_root: Path, roots: Sequence[IntakeRoot]) -> list[str]:
    """Places of the symlinked folders stored directly inside a listed, linked folder."""
    out: list[str] = []
    for root in roots:
        try:
            with os.scandir(knowledge_root / root.link) as entries:
                out.extend(
                    f"{root.link}/{entry.name}"
                    for entry in entries
                    if entry.is_symlink() and entry.is_dir()
                )
        except OSError:
            continue
    return sorted(out)


def intake_roots_status(
    config: dict[str, Any] | None,
    knowledge_root: Path | str,
    cache_dir: Path | str | None = None,
) -> IntakeStatus:
    """What ``athenaeum doctor`` reports about linked intake folders. Reads no file content."""
    root = Path(knowledge_root)
    recorded = _declared(config) is not None
    good, bad = _checked(config, root, cache_dir)
    linked = [item for item in good if leads_to(root, item)]
    covered = {item.link for item in linked}
    undeclared = [item for item in linked_folders(root) if item.link not in covered]
    return IntakeStatus(
        recorded,
        tuple(good),
        tuple(bad),
        tuple(undeclared),
        tuple(item for item in good if item.link not in covered),
        tuple(_nested(root, linked)),
    )


def write_storage_intake_roots(
    knowledge_dir: Path, roots: Sequence[tuple[str, str]]
) -> bool:
    """Record *roots* (``(link, target)`` pairs) as ``storage.intake_roots``, once.

    Returns ``False`` and writes nothing when ``athenaeum.yaml`` already has the
    key: the list is recorded one time and is the operator's from then on. An
    empty *roots* is recorded as an empty list, which is what marks the
    installation as recorded.

    The edit is surgical, like :func:`athenaeum.owner_page.write_owner_config`: the new lines go
    directly under an existing block-style ``storage:`` line (indented like its
    other keys), or a new ``storage:`` block is appended at the end of the file.
    Every other line stays byte-identical. The result is parsed before it is
    written: unless it differs from the old configuration by exactly this key,
    nothing is written and :class:`StorageConfigError` says to add the entries by
    hand (a ``storage:`` section written in flow style, for example).
    """
    from athenaeum.config_core import StorageConfigError, _find_top_level_block

    text = local.read_config(knowledge_dir) or ""
    before = (yaml.safe_load(text) if text.strip() else None) or {}
    if not isinstance(before, dict):
        raise StorageConfigError(
            "athenaeum.yaml is not a mapping; storage.intake_roots was not recorded"
        )
    storage_before = before.get("storage")
    if isinstance(storage_before, dict) and "intake_roots" in storage_before:
        return False
    wanted = [{"link": link, "target": target} for link, target in roots]
    lines = text.splitlines(keepends=True)
    span = _find_top_level_block(lines, "storage")
    by_hand = (
        "storage.intake_roots could not be recorded in athenaeum.yaml without "
        "rewriting other lines; add it by hand under storage:"
    )
    if span is None:
        if storage_before is not None:
            raise StorageConfigError(by_hand)
        indent = "  "
    else:
        child = next(
            (
                line
                for line in lines[span[0] + 1 : span[1]]
                if line.strip() and not line.lstrip().startswith("#")
            ),
            None,
        )
        indent = "  " if child is None else child[: len(child) - len(child.lstrip())]
        if not indent or indent.strip(" "):
            raise StorageConfigError(by_hand)
    rendered = yaml.safe_dump(
        {"intake_roots": wanted}, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    block = "".join(indent + line for line in rendered.splitlines(keepends=True))
    if span is None:
        new_text = text
        if new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += "storage:\n" + block
    else:
        new_text = "".join(lines[: span[0] + 1]) + block + "".join(lines[span[0] + 1 :])
    expected = dict(before)
    expected["storage"] = {
        "intake_roots": wanted,
        **(storage_before if isinstance(storage_before, dict) else {}),
    }
    try:
        after = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise StorageConfigError(by_hand) from exc
    if after != expected:
        raise StorageConfigError(by_hand)
    local.write_config(knowledge_dir, new_text)
    return True


def record_intake_roots(
    knowledge_root: Path | str, cache_dir: Path | str | None = None
) -> Recorded | None:
    """Record the linked intake folders into ``storage.intake_roots``, one time.

    ``None`` when the key already exists (nothing is looked at or written). Otherwise
    each symlinked folder stored in the knowledge directory at an intake root
    (``recall.extra_intake_roots`` under ``raw/``, ``raw/auto-memory`` by default) or
    directly inside one is written to ``athenaeum.yaml`` and logged, when its target
    can be used (:func:`usable`). A link stored inside an outside folder is not looked
    at. An empty list is written when there is none, so that this never runs a second
    time. A folder left out is logged with the reason. When ``athenaeum.yaml`` cannot
    be edited without rewriting other lines,
    :class:`~athenaeum.config_core.StorageConfigError` is raised and nothing is trusted.
    """
    from athenaeum.storage.loading import load_config

    root = Path(knowledge_root)
    config = load_config(root)
    if _declared(config) is not None:
        return None
    positions = set(_intake_positions(config))
    keep: list[IntakeRoot] = []
    skipped: list[tuple[IntakeRoot, str]] = []
    for item in linked_folders(root):
        if item.link not in positions and item.link.rpartition("/")[0] not in positions:
            continue
        pinned, problem = _pin(item.target, config, root, cache_dir)
        if pinned is None:
            skipped.append((item, problem or "it cannot be resolved"))
        else:
            keep.append(item)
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
