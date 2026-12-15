# SPDX-License-Identifier: Apache-2.0
"""Scaffold a new knowledge directory: standard subdirs, schema files, git init.

Contract: :func:`init_knowledge_dir` is the ONE place that creates a fresh
``<knowledge_root>`` from nothing — subdirectory tree, bundled ``wiki/_schema``
files, the master index, a default ``athenaeum.yaml`` (via
:mod:`athenaeum.config`), and an initial git commit. It is idempotent: safe to
call again on an existing root without overwriting or losing data.
:func:`copy_templates` is a separate, opt-in step (``--with-templates``) that
copies user-facing entity-authoring scaffolds — distinct from the LLM-tier
``wiki/_schema`` files this module also ships.

Factoring rule: this module owns ONLY one-time scaffolding of a new/blank
root. It must not gain per-run pipeline logic (that is
:mod:`athenaeum.librarian`) or config *semantics* (defaults/resolution live in
:mod:`athenaeum.config`; this module only calls
:func:`athenaeum.config.write_default_config`).

Layering: L1 (data model — operates on the knowledge-root shape). Every file,
directory and git step goes through :mod:`athenaeum.storage` (athenaeum#3473):
the facade ``open_facade`` returns for anything inside a store, ``place_file``
and ``local`` for a destination outside one. Those imports, and the one of
:mod:`athenaeum.config` (L2), are function-local to avoid a module-level cycle
at import time.

Non-obvious invariants: a missing git identity is handled by setting a
repo-local ``user.name``/``user.email`` on the new knowledge repo (never
global) and saying so; any other git failure becomes a clear ``SystemExit``
rather than a raw exception. A failed init rolls back exactly what it
created, never pre-existing content — a first-run UX concern. Files init
writes keep ordinary umask permissions (``0644``), not the facade's ``0600``
default (operator ruling on athenaeum#3473).
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from athenaeum import storage
from athenaeum.schema_text import _MISSING

if TYPE_CHECKING:
    from athenaeum.storage import HistoryUnavailable, Ref, StorageFacade

# Schema files bundled in the package that get copied to wiki/_schema/
_SCHEMA_FILES = [
    "_entity-template.md",
    "access-levels.md",
    "observation-filter.md",
    "tags.md",
    "types.md",
]

# Entity-author templates shipped with the wheel. Copied into
# `<knowledge_root>/templates/` only when the user passes
# `athenaeum init --with-templates`. These are user-facing scaffolds
# (one per common entity type) — distinct from the LLM-tier `schema/`
# files above, which describe the wiki contract for compilation.
_TEMPLATE_FILES = [
    "person.md",
    "company.md",
    "project.md",
    "concept.md",
    "source.md",
]

# Example shape rules shipped with the wheel (issue athenaeum#901). Copied
# into `<knowledge_root>/rules/` only when the user passes
# `athenaeum init --with-rules` — the shape-rule engine
# (:mod:`athenaeum.rules`) never loads from this subpackage directly and
# never ships a rule as an engine default; see
# `athenaeum.rule_examples`'s module docstring.
_RULE_EXAMPLE_FILES = [
    "contact-bounce.yaml",
    # Issue athenaeum#902: the default contact-sync ruleset. Packaged EXAMPLES the
    # installer copies in, never engine defaults -- both ship `mode: observe`.
    "contact-sync-email-removal.yaml",
    "contact-sync-skip.yaml",
    "unrecognized-export-fallthrough.yaml",
]

# Standard subdirectories created during init
_SUBDIRS = [
    "raw",
    "raw/sessions",
    # Default auto-memory intake root (mirrors config.py's default
    # recall.extra_intake_roots) — created up front so the first
    # `athenaeum run` on a fresh root doesn't warn
    # "extra_intake_root not found".
    "raw/auto-memory",
    # Issue athenaeum#2313: the `remember` MCP tool's own write target
    # (default `source="claude-session"`). Also a `recall.extra_intake_roots`
    # default entry — created up front, same rationale as `raw/auto-memory`
    # above, so a long-running `athenaeum serve` process resolves it into
    # its extra-roots list from first start rather than only after the
    # directory happens to be created by a later `remember` call.
    "raw/claude-session",
    # Issue athenaeum#2385: the same write target for a server started with
    # `--transport http`, where the caller is not known to be Claude Code.
    # Also a `recall.extra_intake_roots` default entry, and created up front
    # for the same reason as `raw/claude-session` above.
    "raw/remote-session",
    "wiki",
    "wiki/_schema",
]

_INDEX_CONTENT = """\
---
title: Master Index
---

<!-- This file is the master index for the knowledge wiki. -->
"""


#: athenaeum#2778: the one-line message when no ``git`` binary is on PATH.
_GIT_MISSING_MESSAGE = (
    "athenaeum init: git is not installed or not on PATH. "
    "Install it (e.g. `apt-get install git`, `brew install git`) and retry."
)

_SEED_MESSAGE = "Initialize knowledge directory"

#: The repo-local identity the storage layer sets when git has none.
_FALLBACK_IDENTITY = ("Athenaeum", "athenaeum@localhost")

#: Files init writes get ordinary permissions: ``0666`` before the umask, so
#: ``0644`` under the usual ``022``, as they had before init went through the
#: storage layer (operator ruling on athenaeum#3473). Other writers keep ``0600``.
_FILE_MODES = {"pages": 0o666, "raw": 0o666, "config": 0o666, "state": 0o666}


def _git_failure(exc: HistoryUnavailable) -> SystemExit:
    """The short message for a git step that failed; the rollback has already run."""
    if exc.identity_fallback_tried:
        return SystemExit(
            "Git could not create the initial commit even after setting "
            "a repo-local identity. Nothing was left behind; fix git "
            "and retry: athenaeum init"
        )
    if exc.reason == _GIT_MISSING_MESSAGE:
        return SystemExit(exc.reason)
    return SystemExit(f"athenaeum init: {exc.reason}")


def _dir_ref(subdir: str) -> Ref:
    """The storage reference of one of :data:`_SUBDIRS`."""
    from athenaeum.storage import Ref

    if subdir == "raw":
        return Ref("raw", "")
    if subdir.startswith("raw/"):
        return Ref("raw", subdir.removeprefix("raw/"))
    if subdir == "wiki":
        return Ref("pages", "")
    return Ref("config", subdir)  # wiki/_schema: operator-owned policy


def _put(store: StorageFacade, ref: Ref, data: bytes, *, overwrite: bool = False) -> Ref | None:
    """Write *data* at *ref* through *store*; ``None`` when a file there was kept."""
    from athenaeum.storage import ANY, ConflictError

    try:
        store.put(ref, data, expect=ANY if overwrite else None)
    except ConflictError:
        return None
    return ref


def _rollback(store: StorageFacade, undo: list[Callable[[], object]]) -> None:
    """Remove only what this call created, newest first; never pre-existing content.

    The repository goes first (it makes the root non-empty), then each file and
    each directory (a directory only when empty), then the root and the ancestors
    the open created. Best effort: the failure being reported is never masked.
    """
    from athenaeum.storage import DEFAULT_ADAPTER_NAME

    steps: list[Callable[[], object]] = []
    if store.init_result(DEFAULT_ADAPTER_NAME) is not None:
        steps.append(store.history(DEFAULT_ADAPTER_NAME).discard_created_repository)
    steps.extend(reversed(undo))
    steps.append(store.discard_created_root)
    for step in steps:
        with contextlib.suppress(Exception):
            step()


def init_knowledge_dir(path: Path, *, history: str = "git") -> Path:
    """Create and initialize a knowledge directory at *path*.

    The function is **idempotent**: calling it twice on the same directory
    will not overwrite existing files or lose data.

    If git has no identity, a repo-local ``user.name``/``user.email`` is set on
    the new knowledge repo only (never ``--global``) and a notice is printed to
    stderr. If init fails for any reason, everything this call created is
    removed (a pre-existing directory's content is never touched), so a retry
    starts clean.

    ``history="none"`` (``athenaeum init --no-history``, athenaeum#3160) writes
    ``storage.history: none`` into the new configuration and creates no
    repository: no git command runs at all.

    Returns the resolved *path* for convenience.
    """
    from athenaeum.storage import HistoryUnavailable, local, open_facade

    path = local.probe(path.expanduser()).resolved
    try:
        # Opening creates the root and, under history=git, an empty repository when
        # there is none. A failure here (no git binary) has already been undone.
        store = open_facade(
            None if history == "git" else {"storage": {"history": "none"}},
            path,
            create=True,
            create_surfaces=False,
            namespace_modes=_FILE_MODES,
        )
    except HistoryUnavailable as exc:
        raise _git_failure(exc) from exc
    undo: list[Callable[[], object]] = []
    try:
        _scaffold(store, path, undo, history=history)
    except BaseException as exc:
        _rollback(store, undo)
        if isinstance(exc, HistoryUnavailable):
            raise _git_failure(exc) from exc
        raise
    return path


def _scaffold(
    store: StorageFacade,
    path: Path,
    undo: list[Callable[[], object]],
    *,
    history: str = "git",
) -> None:
    """Do the init work, appending the undo of everything this call creates to *undo*."""
    from athenaeum.storage import DEFAULT_ADAPTER_NAME, local

    # 1. Create directory tree (parents come first in _SUBDIRS)
    for subdir in _SUBDIRS:
        ref = _dir_ref(subdir)
        if store.ensure_dir(ref):
            undo.append(partial(store.remove_empty_dir, ref))

    # 2. Copy bundled schema files, 3. create master index (skip if already present)
    scaffold = [
        (path / "wiki" / "_schema" / fname, local.resource("athenaeum.schema", fname))
        for fname in _SCHEMA_FILES
    ]
    scaffold.append((path / "wiki" / "_index.md", _INDEX_CONTENT.encode("utf-8")))
    for target, data in scaffold:
        written = _put(store, store.ref_for_path(target), data)
        if written is not None:
            undo.append(partial(store.delete, written))

    # 4. Create default config (skip if already present)
    from athenaeum.config import write_default_config

    config_file = path / "athenaeum.yaml"
    if not local.probe(config_file).exists or local.is_config_marker(path):
        # Opening the store wrote its marker (athenaeum#3646); the default replaces it,
        # and a failed init takes the file away with the rest of what it made.
        undo.append(partial(store.delete, store.ref_for_path(config_file)))
    write_default_config(path, history=history)

    # 5. Make the initial commit, only in a repository this call created (none
    # under history=none). Hooks are off for it (athenaeum#2901): a global
    # ``core.hooksPath`` commit hook (e.g. a protected-branch guard) would
    # otherwise abort the seed commit of a repo the user has just created.
    opened = store.init_result(DEFAULT_ADAPTER_NAME)
    if opened is None or not opened.created:
        return
    seeded = store.history(DEFAULT_ADAPTER_NAME).seed(_SEED_MESSAGE)
    if seeded is not None and seeded.identity_fallback:
        # No git identity anywhere: a REPO-LOCAL one was set on this new repo
        # only, so a fresh machine needs no unlisted prerequisite.
        name, email = _FALLBACK_IDENTITY
        print(
            "No git identity is configured, so a repo-local one was set on "
            f"the knowledge repo only ({name} <{email}>). Change it with:\n"
            f"  git -C {path} config user.name 'Your Name'\n"
            f"  git -C {path} config user.email 'you@example.com'",
            file=sys.stderr,
        )


def _owning_store(dest: Path) -> StorageFacade | None:
    """A facade over the open store location *dest* is inside, or ``None`` outside any.

    A store's files are written only through its facade, so a destination inside
    one (``<knowledge_root>/templates`` right after ``athenaeum init``) needs it.
    """
    from athenaeum.storage import load_config, local, open_facade

    roots = [root for root in local.store_locations() if dest.is_relative_to(root)]
    if not roots:
        return None
    root = min(roots, key=lambda r: len(r.parts))  # a surface root sits inside its store
    return open_facade(load_config(root), root, namespace_modes=_FILE_MODES)


def _refuse_unaddressable(store: StorageFacade, dest: Path, names: list[str], what: str) -> None:
    """Exit with one line when *store* has no namespace for the files *names* under *dest*.

    Such a directory (``<knowledge_root>/my-templates``, ``<knowledge_root>/.git/x``)
    is inside the store but nothing in it is the store's to write.
    """
    try:
        for fname in names:
            store.ref_for_path(dest / fname)
    except ValueError:
        raise SystemExit(
            f"athenaeum init: {what} destination must be outside the knowledge directory "
            f"or under its templates/ or rules/ directory: {dest}"
        ) from None


def check_copy_destination(
    dest: Path,
    store: storage.StoreArg = _MISSING,
    *,
    what: str = "templates",
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Refuse a templates or rules destination the knowledge directory cannot hold.

    For a caller to run BEFORE :func:`init_knowledge_dir`: nothing is read from or
    written to disk, so a refused destination leaves nothing behind. A destination
    outside *knowledge_root* is always accepted. *what* names the destination in the
    message (``"templates"`` or ``"rules"``).
    """
    from athenaeum.storage import local, open_facade

    if store is _MISSING:
        store = None
    # A tilde is expanded before the seam, which would make it absolute under the cwd.
    if isinstance(store, (str, Path)):
        store = Path(store).expanduser()
    if isinstance(knowledge_root, (str, Path)):
        knowledge_root = Path(knowledge_root).expanduser()
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    root = local.probe(storage.legacy_path(res, "knowledge_root").expanduser()).resolved
    dest = local.probe(dest.expanduser()).resolved
    if not dest.is_relative_to(root):
        return
    names = _RULE_EXAMPLE_FILES if what == "rules" else _TEMPLATE_FILES
    _refuse_unaddressable(open_facade(None, root), dest, names, what)


def _copy_bundled(
    package: str, names: list[str], dest: Path, *, force: bool, what: str
) -> tuple[list[str], list[str]]:
    """Copy the resources *names* of *package* into *dest*: ``(written, skipped)``."""
    from athenaeum.storage import local, place_file

    dest = local.probe(dest.expanduser()).resolved
    store = _owning_store(dest)
    if store is not None:
        _refuse_unaddressable(store, dest, names, what)  # before anything is written
    written: list[str] = []
    skipped: list[str] = []
    for fname in names:
        data = local.resource(package, fname)
        if store is not None:
            ref = store.ref_for_path(dest / fname)
            placed = _put(store, ref, data, overwrite=force) is not None
        else:
            placed = place_file(dest / fname, data, overwrite=force) == "written"
        (written if placed else skipped).append(fname)
    return written, skipped


def copy_templates(dest: Path, *, force: bool = False) -> tuple[list[str], list[str]]:
    """Copy bundled entity templates into *dest*.

    Returns ``(written, skipped)`` lists of filenames. Without ``force``,
    pre-existing destination files are skipped (not overwritten). With
    ``force``, existing files are overwritten. A *dest* inside an open knowledge
    directory that is not one of its own directories (``templates/``, ``rules/``)
    is refused with a one-line ``SystemExit`` before anything is copied.
    """
    return _copy_bundled(
        "athenaeum.templates", _TEMPLATE_FILES, dest, force=force, what="templates"
    )


def copy_example_rules(dest: Path, *, force: bool = False) -> tuple[list[str], list[str]]:
    """Copy bundled EXAMPLE shape rules into *dest* (issue athenaeum#901).

    Returns ``(written, skipped)`` lists of filenames. Without ``force``,
    pre-existing destination files are skipped (not overwritten). With
    ``force``, existing files are overwritten. Mirrors :func:`copy_templates`
    exactly — same opt-in-copy shape, same idempotence contract. Every
    copied example ships ``mode: observe`` (`docs/design/shape-rules.md` §5); this
    function only copies bytes, it never activates anything.
    """
    return _copy_bundled(
        "athenaeum.rule_examples", _RULE_EXAMPLE_FILES, dest, force=force, what="rules"
    )
