# SPDX-License-Identifier: Apache-2.0
"""A view over a bare directory, for code that holds only a path (athenaeum#3517).

:func:`dir_view` wraps a directory (whatever it is called, present or not) in a
:class:`DirView`. It generalises the page view of athenaeum#3471: ``wiki_view`` is
``dir_view`` and ``WikiView`` is ``DirView``. Addressing is lexical and relative to
the directory. Building a view registers nothing and creates nothing.

``pages``   ``.md`` pages: ``list``, ``read``, ``read_versioned``, ``meta``, ``put``,
            ``delete``
``schema``  files under ``_schema/``: ``read``, ``list``
``files``   any relative name (``_``- and ``.``-prefixed, any extension): ``read``,
            ``read_versioned``, ``meta``, ``stamp``, ``list``, ``dirs``, ``put``, ``append``,
            ``delete``, ``move``
``present()``, ``ensure_dir(name)``, ``remove_empty_dir(name)``

No method is called ``exists``, ``stat``, ``rename`` or any other name the storage
boundary lint lists, so a wave lane can call all of them.

Names
    A *page* is a ``.md`` file with no ``_``- or ``.``-prefixed path segment.
    ``pages.list(hidden=True)`` returns every ``.md`` file whose own file name does not
    start with ``_``, inside ``_``- and ``.``-prefixed directories too: what a
    ``rglob("*.md")`` filtered on the file name returns. The keyed page calls
    (``read``, ``meta``, ``put``, ``delete``) accept any name such a listing returns,
    except one under ``_schema/``: a hidden listing does return ``_schema/*.md``, and
    those are read with ``schema.read`` or ``files.read``, never ``pages.read``, which
    raises ``BackendKeyError`` for them. A name that is not a page, an absolute name, an empty one,
    a ``.`` or ``..`` segment and a ``.git`` segment raise
    :class:`~athenaeum.storage.backend.BackendKeyError`.

Listings
    A prefix is a name prefix, as for a store listing: name a directory with its
    trailing slash (``files.list("_verdicts/")``). ``files.list`` returns regular
    files, never anything under ``.git`` and never the backend's temporary files;
    ``recursive=False`` keeps to the directory of the prefix, and *pattern* is an
    ``fnmatch`` pattern applied to the name relative to that directory. ``files.dirs``
    takes a directory and returns its child directories, as names under the view.

Writes
    ``put`` is atomic and returns the version of what was stored. ``expect=None``
    creates and refuses an existing file, ``expect=<version>`` replaces only that
    version, ``expect=ANY`` (the default) writes unconditionally; a refusal is a
    :class:`~athenaeum.storage.backend.ConflictError`. An existing file keeps its mode;
    a new one is ``0600`` (``files.put(mode=...)`` says otherwise), before the umask.
    ``read_versioned`` returns ``(bytes, version)`` for a read-modify-write that
    replaces with ``put(expect=version)``. ``files.stamp`` carries the permission bits
    (``mode``) and the modified time (``mtime_ns``), so a copy that must keep both
    passes them to ``put(mode=, modified=)``.
    ``files.append`` is one ``O_APPEND`` write and an ``fsync``; a new file is ``0644``
    unless *mode* is given (a sensitive location overrides both, see Binding).
    ``delete`` removes a regular file, or a symlink itself,
    never a directory. ``files.move`` is one rename. Parents are created.

Symlinks
    A symlinked directory on the way to a name is refused: a read finds nothing, a
    listing leaves it out, a write or a delete raises ``BackendKeyError``. The one
    exception is a link that leads to, or into, one of the *external_roots* the view
    was built with. A symlinked file is followed only to a file inside the directory.
    Every decision is made by :mod:`athenaeum.storage.paths`, on directory descriptors.

Refused (:class:`~athenaeum.storage.local.LocalRefusal`)
    A view over the filesystem root, the home directory itself, or the machine-local
    cache root or anything inside it; and any name that reaches the cache root from a
    view above it (cache files are reached through registered kinds). Also a path at
    or inside a registered store location that nothing describes any more: such a
    directory is store content, and without its store there is nobody to ask.

Binding
    Decided on every call, for the name the call addresses, by identity
    (:func:`athenaeum.storage.paths.names_within`): the spelling of a path (another
    case, a symlink, ``/var`` for ``/private/var``) never changes the answer. When the
    addressed name is at or inside a location of a live store facade, the call first
    asks that facade's authorizer and writes its audit row
    (:meth:`StorageFacade._view_gate`): the view has no authorizer of its own. The
    innermost location decides, so a view over a knowledge root asks the vault's
    authorizer for a name under the vault. When several live facades own the name,
    all are asked and one refusal refuses. A symlinked file is gated where it leads
    too. A listing asks each nested location it would enter and leaves out the ones
    that refuse. ``files.move`` asks ``delete`` for the source and ``put`` for the
    destination, and refuses a move between locations. A facade is held weakly; when
    the one that owned a directory is gone, the next call reopens the store as it was
    opened (same configuration, authorizer and classifier) instead of becoming plain
    file access, so dropping a facade never drops its checks.

    On a memory location the name is then mapped through the location's layout to a
    key of that backend (a name no namespace owns goes to a ``loose`` namespace) and
    nothing touches the disk; otherwise the bytes are read and written beneath the
    directory. In a sensitive location files are ``0600`` and new directories
    ``0700``, as that facade's own backend makes them. A directory no facade owns and
    no store location covers is used directly, which grants nothing the path did not
    already.

Privacy (athenaeum#3221)
    Every write goes through :func:`_view_write`, the one function here that calls a
    backend write. It decides the object's treatment from what the object is
    (:func:`_privacy_treatment`: for a bound view the location-relative name through
    the location's layout, so a view over ``wiki/``, one over a sub-directory and the
    single-file functions agree) and passes the bytes through :func:`_privacy_step`.
    That step applies the treatment (athenaeum#3225): ``route`` goes through the owning
    facade's own screen, the code a facade write runs (vault record first, then the
    pointer; a refusal for a class no rule places), ``verify`` refuses a private value
    and never changes the bytes, ``opaque`` is untouched. A view no facade owns has no
    configuration and no classifier, so it cannot screen. Every write of store content
    needs an open store: a write, append, move, delete or erasure that no open store
    owns and that lands under a store's root (a registered store location, or the
    nearest directory holding the store's ``athenaeum.yaml``, judged where symlinks lead),
    whatever the name, is refused
    (:func:`_refuse_unbound_store_write`, athenaeum#3646) and writes nothing. A store
    writes a minimal ``athenaeum.yaml`` at its root on its first write when it has none,
    so every store written through carries its marker. A write outside every store's
    root is not store content and is stored as given. Just before
    the step, :func:`_privacy_audit` (athenaeum#3522) asks a bound view's facade, when
    it has a classifier, what the treatment would do and appends one row to the
    machine-local ``view_privacy_audit`` ledger; it never changes the bytes and never
    fails the write (``athenaeum storage privacy-audit`` prints the ledger grouped).
    The step ends with the check for values nobody cleared (athenaeum#4002,
    :mod:`athenaeum.storage.hold_net`): a page others may read that would get one is not
    written, and :class:`~athenaeum.storage.HeldPublicWrite` is raised.
    No public parameter selects, skips or weakens the step, and none may be added.

The module is ``wiki_dir`` and not ``wiki_view`` so that ``storage.wiki_view`` stays
the function once the module has been imported.

Layering: tier 3 storage. It reaches :mod:`athenaeum.storage.facade` only when that
module is already loaded (no facade can be live otherwise).
"""

from __future__ import annotations

import builtins
import dataclasses
import fnmatch
import hashlib
import logging
import os
import stat as stat_mod
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import athenaeum.storage.registry as _registry
from athenaeum.models import is_dot_page
from athenaeum.request_context import current_caller
from athenaeum.storage import backend as _backend
from athenaeum.storage import keep_local, local, paths
from athenaeum.storage.backend import (
    ANY,
    BackendKeyError,
    ConflictError,
    Key,
    Meta,
    NotFoundError,
    logical_name,
    page_changes,
)
from athenaeum.storage.backends.files import (
    SURFACE_LAYOUT,
    FilesBackend,
    NamespaceLayout,
    wiki_class,
)

__all__ = [
    "DirView",
    "PRIVACY_AUDIT_KIND",
    "PRIVACY_OUTCOMES",
    "Stamp",
    "WikiView",
    "append_file",
    "dir_view",
    "privacy_audit_report",
    "privacy_audit_rows",
    "read_file",
    "remove_file",
    "render_privacy_audit_report",
    "wiki_view",
    "write_file",
]

_log = logging.getLogger(__name__)

_PAGES = "pages"
_SCHEMA = "schema"
_FILES = "files"
_LOOSE = "loose"
_SCHEMA_DIR = "_schema"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)

#: The treatments :func:`_privacy_treatment` gives, declared in the artifact registry
#: (athenaeum#3521): free text that is screened once the switch is on; a machine record
#: that is checked and refused, never rewritten; not text.
ROUTE = _registry.ROUTE
VERIFY = _registry.VERIFY
OPAQUE = _registry.OPAQUE


@dataclass(frozen=True)
class Stamp:
    """What identifies one state of a regular file: for change detection, not content."""

    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int
    #: The permission bits (``st_mode & 0o7777``); ``None`` where the location has none.
    mode: int | None = None


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------


def _checked(name: str) -> str:
    """*name* when it is a valid view-relative name, else :class:`BackendKeyError`."""
    Key(_FILES, name)  # non-empty, relative, no empty, '.' or '..' segment
    if any(segment.casefold() == ".git" for segment in name.split("/")):
        raise BackendKeyError(f"invalid name {name!r}: a .git segment is never addressed")
    return name


def _checked_prefix(prefix: str) -> str:
    if not isinstance(prefix, str) or prefix.startswith("/"):
        raise BackendKeyError(f"invalid prefix {prefix!r}: must be a relative name prefix")
    if any(s in ("..", ".") or s.casefold() == ".git" for s in prefix.split("/")):
        raise BackendKeyError(f"invalid prefix {prefix!r}")
    return prefix


def _is_page(name: str) -> bool:
    return wiki_class(logical_name(name)) == "pages"


def _descend_page_dirs(directory: str) -> bool:
    return not any(s.startswith(("_", ".")) for s in directory.split("/"))


def _is_hidden_page(name: str) -> bool:
    return name.endswith(".md") and not name.rpartition("/")[2].startswith("_")


def _page_name(name: str) -> str:
    _checked(name)
    if name.split("/", 1)[0].casefold() == _SCHEMA_DIR:  # any case: one directory when folded
        raise BackendKeyError(
            f"{name!r} is a schema file, not a page: read it with schema.read or files.read"
        )
    if not _is_hidden_page(name):
        raise BackendKeyError(f"{name!r} is not a page name")
    return name


def _everything(_name: str) -> bool:
    return True


def _nothing(_name: str) -> bool:
    return False


# ---------------------------------------------------------------------------
# The privacy choke point (athenaeum#3221)
# ---------------------------------------------------------------------------


def _privacy_treatment(
    name: str,
    layout: Mapping[str, NamespaceLayout] | None = None,
    intake: Sequence[str] = (),
) -> str:
    """The treatment of the object called *name*: decided by what it is.

    The answer is :func:`athenaeum.storage.registry.privacy_treatment`, the one reader
    of the artifact registry's declarations; this function only finds the namespace.

    With *layout* (a bound view) *name* is relative to the owning location and that
    location's layout names the namespace, so the same object gets the same treatment
    however the view that reached it was rooted. Without it (a view no facade owns,
    which can never screen) *name* is taken as ``wiki/``-relative.
    """
    return _registry.privacy_treatment(*_privacy_object(name, layout, intake))


def _privacy_object(
    name: str,
    layout: Mapping[str, NamespaceLayout] | None = None,
    intake: Sequence[str] = (),
) -> tuple[str, str]:
    """``(namespace, name in it)`` of the object *name* (see :func:`_privacy_treatment`).

    *intake* is the location-relative directories of the owning store's extra intake
    roots (:func:`_intake_of`): a note below one that no namespace owns is a raw note and
    gets the raw treatment (athenaeum#3225), not the undeclared ``verify``.
    """
    owner: str | None
    if layout is None:
        owner, inner = wiki_class(logical_name(name)), name
    else:
        classify = sys.modules["athenaeum.storage.facade"]._classify
        # Every reserved name of a layout is lower case. A case variant of one that is
        # not on disk yet names the same file on a folding volume, so it gets the
        # treatment of the name it folds to rather than none.
        owner, inner = classify(layout, name) or classify(layout, name.casefold()) or (None, name)
        if owner is None and any(name.startswith(f"{prefix}/") for prefix in intake):
            owner = "raw"
    if owner is None:
        in_wiki = name if layout is None else name.removeprefix("wiki/")
        if (layout is None or in_wiki != name) and is_dot_page(in_wiki):
            return "pages", in_wiki  # search shows it (athenaeum#4002)
    return owner or "", inner


def _intake_of(access: _Access) -> tuple[str, ...]:
    """The extra intake roots of *access*'s store inside its knowledge-root location.

    The relative entries of ``recall.extra_intake_roots``, as names relative to the
    store's default location; ``()`` for a view no store owns or another location.
    """
    store = access.facade
    if store is None or access.rel is None:
        return ()
    facade = sys.modules["athenaeum.storage.facade"]
    if access.location != facade.DEFAULT_ADAPTER_NAME:
        return ()
    recall = (store._config or {}).get("recall") or {}
    entries = recall.get("extra_intake_roots") or []
    out: list[str] = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, str) or not entry.strip() or os.path.isabs(entry):
            continue
        parts = [p for p in entry.strip().replace(os.sep, "/").split("/") if p not in ("", ".")]
        if parts and ".." not in parts:
            out.append("/".join(parts))
    return tuple(out)


def _privacy_step(
    access: _Access, treatment: str, name: str, data: bytes, *, chunk: bool | None = None
) -> bytes:
    """The bytes to store for *data*: the treatment the registry declares, applied.

    ``route`` is the owning facade's own screen (:meth:`StorageFacade._screen_for_view`,
    the code :meth:`StorageFacade._write` runs: a vault record first, then the pointer,
    a discard marker for a class with no vault, a refusal for a class no rule places);
    ``verify`` refuses a private value and never changes the bytes; ``opaque`` is
    untouched (athenaeum#3225). *name* is relative to the owning location. *chunk* is given
    for an append (:meth:`StorageFacade._screen_apply`).

    A view no facade owns has no configuration and no classifier, so it cannot screen:
    its bytes are stored as given. A write of store content there is refused before this
    step (:func:`_refuse_unbound_store_write`, athenaeum#3646), so what reaches this step
    unbound is a write outside every store's root.
    """
    store = access.facade
    namespace, inner = _privacy_object(name, access.layout, _intake_of(access))
    if store is None:
        return data
    screened = store._screen_for_view(
        treatment, namespace, inner, data, access.location, access.caller, chunk=chunk
    )
    for other, location, layout, rel in access.others:
        # Stores opened with different settings have different rules; one that holds the
        # page is enough (athenaeum#4002).
        owned, name_in_it = _privacy_object(rel, layout)
        other._hold_for_view(owned, name_in_it, screened, location, access.caller, chunk=chunk)
    return screened


#: The machine-local ledger of :func:`_privacy_audit` (athenaeum#3522).
PRIVACY_AUDIT_KIND = "view_privacy_audit"
#: Its outcomes, in the order the report lists them: the ones a resolution is owed for first.
PRIVACY_OUTCOMES = ("would_refuse", "would_rewrite", "unchanged")


def _privacy_audit(access: _Access, treatment: str, subject: str, data: bytes) -> None:
    """Record what screening *data* would do, without doing it (athenaeum#3522). TRANSITIONAL.

    Runs only for a view bound to a facade that has a classifier: the treatment the
    object's declaration names is run by
    :meth:`~athenaeum.storage.facade.StorageFacade._privacy_outcome` and one row is
    appended to the ``view_privacy_audit`` ledger in that facade's cache: the time, the
    caller's label, the namespace, the object's name in it, the treatment, the outcome
    (``unchanged``, ``would_rewrite`` or ``would_refuse``) and the classes found. Never
    a value and never a span of text. Any failure is logged and swallowed: the audit
    observes, so it never fails the write it watches. athenaeum#3225 removes it when
    :func:`_privacy_step` applies the treatment.
    """
    store = access.facade
    if store is None or store._classifier is None:
        return
    namespace = ""
    try:
        namespace, inner = _privacy_object(subject, access.layout, _intake_of(access))
        outcome, classes = store._privacy_outcome(
            treatment, namespace, inner, data, access.location
        )
        local.ledger(PRIVACY_AUDIT_KIND, cache_dir=store._cache_dir).append(
            {
                "at": datetime.now(timezone.utc).isoformat(),
                "caller": access.caller.label() if access.caller is not None else "",
                "namespace": namespace,
                "artifact": inner,
                "treatment": treatment,
                "outcome": outcome,
                "classes": list(classes),
            }
        )
    except Exception as exc:  # noqa: BLE001 - an audit never fails the write it watches
        # The exception's text is not logged: a classifier's message may quote the bytes.
        _log.warning(
            "view privacy audit failed for a %s write (%s); the write proceeds",
            namespace or "view",
            type(exc).__name__,
        )


def privacy_audit_rows(cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every row of the ``view_privacy_audit`` ledger, oldest first (a torn line is skipped)."""
    return local.ledger(PRIVACY_AUDIT_KIND, cache_dir=cache_dir).read(tolerant=True)


def privacy_audit_report(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """*rows* grouped by object and outcome: what the screening switch would change.

    One group per ``(namespace, artifact, treatment, outcome)``, with the number of rows
    and every class found. Refusals come first, then rewrites, then unchanged writes;
    within an outcome, by namespace and name.
    """
    fields = ("namespace", "artifact", "treatment", "outcome")
    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(str(row.get(f, "")) for f in fields)
        group = groups.setdefault(key, {**dict(zip(fields, key)), "count": 0, "classes": set()})
        group["count"] += 1
        group["classes"].update(str(c) for c in row.get("classes") or ())
    rank = {outcome: i for i, outcome in enumerate(PRIVACY_OUTCOMES)}
    ordered = sorted(
        groups.values(),
        key=lambda g: (rank.get(g["outcome"], len(rank)), g["namespace"], g["artifact"]),
    )
    return [{**g, "classes": sorted(g["classes"])} for g in ordered]


def render_privacy_audit_report(groups: Sequence[Mapping[str, Any]]) -> str:
    """*groups* (from :func:`privacy_audit_report`) as one line each, plus totals."""
    if not groups:
        return "no directory-view writes audited\n"
    lines = [
        f"{g['outcome']:<14} {g['treatment']:<7} {g['count']:>6}  "
        f"{g['namespace'] or '-'}:{g['artifact']}  classes={','.join(g['classes']) or '-'}"
        for g in groups
    ]
    totals = {o: sum(g["count"] for g in groups if g["outcome"] == o) for o in PRIVACY_OUTCOMES}
    total = "total " + " ".join(f"{o}={n}" for o, n in totals.items())
    return "\n".join([*lines, total]) + "\n"


#: The file that marks a directory as a store's root on disk: the store's own
#: configuration (the ``config`` kind of :mod:`athenaeum.storage.local`, anchored at the root).
_STORE_ROOT_MARKER = "athenaeum.yaml"

#: What :func:`_store_root_of` returns for a path the kernel cannot resolve.
_UNRESOLVABLE = "<a path that cannot be resolved>"


def _store_root_of(target: str) -> str | None:
    """The root of the store that holds the path *target*, or ``None`` when there is none.

    A store's root is a store location registered in this process
    (:func:`local.store_locations`: every location a store has been opened on) or, on
    disk, the nearest directory above *target* that holds the store's own configuration
    file (``athenaeum.yaml``). Decided by identity, as :mod:`athenaeum.storage.paths`
    decides containment: the deepest existing directory the kernel reaches for *target*
    (symlinks and ``..`` in the kernel's order) is opened and its ancestors are walked by
    descriptor, so a symlinked view is judged where it leads; every directory up to the
    filesystem root is checked, the home directory included (a store may be rooted there).
    A path the kernel cannot resolve (a symlink
    loop, ``..`` through a missing directory) is not provably outside, so it counts as
    store content, as :func:`local._refuse_in_store` decides. Everything under a store's
    root is store content, whatever its name (operator ruling on athenaeum#3646,
    2026-12-14): pages, ledgers, dot-files and internal files such as
    ``_attribution/_key``.
    """
    # Never collapsed lexically: ``a/link/..`` is wherever the kernel says, not ``a``.
    absolute = target if os.path.isabs(target) else os.path.join(os.getcwd(), target)
    try:
        fd, rest = paths._containing_dir(absolute)
    except (paths.PathRefused, OSError):
        return _UNRESOLVABLE
    try:
        for location in local.store_locations():
            if paths.is_within_path(absolute, location):
                return os.fspath(location)
        levels = _marked_ancestor(fd)
        if levels is None:
            return None
        # Named for the message only (the decision was made by identity above): the
        # physical path where every ancestor can be listed, else the spelling given.
        named = _physical_path(fd, levels)
        if named is not None:
            return named
        text = absolute
        for _ in range(len(rest) + levels):
            text = os.path.dirname(text)
        return text
    except (paths.PathRefused, OSError):
        return _UNRESOLVABLE
    finally:
        os.close(fd)


def _marked_ancestor(fd: int) -> int | None:
    """How many levels above *fd* the nearest directory holding the store's marker is,
    walking by descriptor up to the filesystem root."""
    cur = os.dup(fd)
    levels = 0
    try:
        while True:
            here = paths.identity(cur)
            try:
                marker = os.stat(_STORE_ROOT_MARKER, dir_fd=cur)
            except (FileNotFoundError, NotADirectoryError):
                marker = None
            if marker is not None and stat_mod.S_ISREG(marker.st_mode):
                return levels
            parent = paths._open_search("..", cur)
            if paths.identity(parent) == here:
                os.close(parent)
                return None
            os.close(cur)
            cur = parent
            levels += 1
    finally:
        os.close(cur)


def _physical_path(fd: int, levels: int) -> str | None:
    """The path of the directory *levels* above *fd*, named by inode from the filesystem
    root down (for a message only; it decides nothing); ``None`` when an ancestor cannot
    be listed or is not listed in its parent (a mount point, a firmlink)."""
    names: list[str] = []
    cur = os.dup(fd)
    try:
        for _ in range(levels):
            parent = paths._open_search("..", cur)
            os.close(cur)
            cur = parent
        while True:
            here = os.fstat(cur)
            parent = paths._open_search("..", cur)
            if paths.identity(parent) == paths._ident(here):
                os.close(parent)
                return "/" + "/".join(reversed(names))
            try:
                names.append(paths._child_name(parent, here))
            except paths.PathRefused:
                os.close(parent)
                return None
            os.close(cur)
            cur = parent
    finally:
        os.close(cur)


def _refuse_unbound_store_write(view: DirView, access: _Access, name: str) -> None:
    """Refuse a write of store content that no open store owns (athenaeum#3646).

    A view no store owns has no configuration, no authorizer and no classifier, so a write
    there could be neither gated nor screened. Such a write under a store's root
    (:func:`_store_root_of`) raises
    :class:`~athenaeum.storage.local.UnboundStoreWrite` (a
    :class:`~athenaeum.storage.local.LocalRefusal`) before anything changes; a write
    outside every store's root is not store content and is unaffected.
    """
    if access.facade is not None:
        return
    root = _store_root_of(os.path.join(os.fspath(view.root), name))
    if root is not None:
        raise local.UnboundStoreWrite(
            f"{name!r} under {os.fspath(view.root)!r} is refused: it is store content (under "
            f"the store root {root!r}) and no open store owns it, so the write could not be "
            "gated or screened; open the store first (storage.facade_for)"
        )


def _view_write(
    view: DirView,
    op: str,
    name: str,
    data: bytes | None = None,
    *,
    expect: str | None | object = ANY,
    mode: int | None = None,
    modified: float | None = None,
    src: str | None = None,
    overwrite: bool = False,
    erasure: bool = False,
    whole_lines: bool = False,
) -> str | None:
    """Every write of a view: gate, privacy step, then the one backend write.

    *op* is ``put``, ``append`` or ``move`` (*src* to *name*; the bytes are the
    source's). Nothing else in this module calls a backend write. A put over an existing
    object and an overwriting move first file the replaced bytes in the undo area
    (:func:`_view_undo`, athenaeum#3790); an append replaces nothing. *erasure* is set
    only by :func:`redact_file`: a redaction keeps no copy of the bytes it replaces. A
    write of store content that no open store owns is refused first
    (:func:`_refuse_unbound_store_write`).
    """
    access = view._access("put", name)
    _refuse_unbound_store_write(view, access, name)
    engine = access.engine
    if op == "move":
        assert src is not None
        source = view._access("delete", src)
        # A move removes its source: one out of a store is refused like a delete there.
        _refuse_unbound_store_write(view, source, src)
        if source.owners != access.owners:
            raise ValueError("move needs one location for both names")
        data = engine.read(src, None)
        if data is None:
            raise NotFoundError(f"move source {src!r} does not exist")
    assert data is not None
    subject = name if access.rel is None else access.rel
    treatment = _privacy_treatment(
        subject, access.layout if access.rel is not None else None, _intake_of(access)
    )
    _privacy_audit(access, treatment, subject, data)
    stored = _privacy_step(
        access, treatment, subject, data, chunk=whole_lines if op == "append" else None
    )
    mark_raw: tuple[str, str | None, bytes] | None = None
    if op != "move" and not erasure and access.facade is not None and access.rel is not None:
        # athenaeum#3293: a raw item a view writes carries the source label: a new item is
        # stamped, a rewrite keeps the core the store already holds, and an append to an
        # existing item adds a chunk, which is not stamped. Each is then recorded in the
        # adoption ledger with the bytes it leaves stored, except an append to a file the
        # store has not adopted: recording that would vouch for a drop's own label.
        namespace, inner = _privacy_object(access.rel, access.layout, _intake_of(access))
        if namespace == "raw":
            existing = access.engine.read(name, None)
            if existing is None or op == "put":
                stored = access.facade._stamp_view_raw(
                    inner, access.location, stored, access.caller, existing
                )
                mark_raw = (inner, access.location, b"")  # an append here creates the item
            elif not access.facade._raw_unadopted(inner, access.location, existing):
                mark_raw = (inner, access.location, existing)
    def note() -> None:
        # athenaeum#4552: a page was written, so the record of the settings goes with it
        if access.facade is not None and access.rel is not None:
            access.facade._note_page_write(
                *_privacy_object(access.rel, access.layout, _intake_of(access))
            )
        if access.facade is not None and access.location is not None:
            access.facade._note_location_used(access.location)

    if op == "put":
        if not erasure:
            _view_undo(view, access, name, replaced=True)
        version = engine.put(name, stored, expect, mode, modified)
        note()
        if mark_raw is not None:
            access.facade._mark_view_raw(mark_raw[0], mark_raw[1], stored)
        return version
    if op == "append":
        engine.append(name, stored, 0o644 if mode is None else mode, whole_lines)
        note()
        if mark_raw is not None:
            if whole_lines:
                stored = _backend.line_break(mark_raw[2][-1:], stored) + stored
            # The bytes the append leaves: a concurrent write makes them differ from the
            # file, which is then read as unadopted, never as the store's own.
            access.facade._mark_view_raw(mark_raw[0], mark_raw[1], mark_raw[2] + stored)
        return None
    assert src is not None
    if overwrite:
        _view_undo(view, access, name, replaced=True)  # the destination
    if stored == data:
        engine.move(src, name, overwrite)
    else:  # the step changed the bytes: the destination gets them, the source goes
        engine.put(name, stored, ANY if overwrite else None, None, None)
        engine.delete(src, ANY)
    note()
    return None


def _view_undo(
    view: DirView, access: _Access, name: str, *, replaced: bool = False
) -> str | None:
    """File the current bytes of *name* in the undo area before a view replaces or removes it.

    The view's half of the storage undo hook (athenaeum#3790): only store content is
    copied (a name no facade owns is not), only when the registry declares its object
    ``copy``, and only when it exists (a create copies nothing). Returns the entry id, or
    ``None``. A copy that cannot be filed raises
    :class:`~athenaeum.storage.undo.UndoCopyError`, which refuses the write.
    """
    if access.facade is None or access.rel is None:
        return None
    namespace, inner = _privacy_object(access.rel, access.layout, _intake_of(access))
    if _registry.undo_treatment(namespace, inner) != _registry.UNDO_COPY:
        return None
    path = os.path.join(os.path.abspath(view.root), name)
    try:
        data = access.engine.read(name, None)
    except OSError as exc:
        undo = sys.modules["athenaeum.storage.undo"]
        raise undo.UndoCopyError(
            f"the undo copy of {path} could not be read ({exc}); the write is refused "
            "and the object is unchanged"
        ) from exc
    if data is None:
        return None
    mode: int | None = None
    if isinstance(access.engine, _Disk):
        try:
            st = os.lstat(path)
            mode = stat_mod.S_IMODE(st.st_mode) if stat_mod.S_ISREG(st.st_mode) else None
        except OSError:
            mode = None
    return str(access.facade._view_undo_copy(path, data, mode, replaced=replaced))


def _view_delete(view: DirView, name: str, expect: str | object) -> bool:
    """Every delete of a view: gate, the unbound-write refusal, the undo copy, then the one
    backend delete."""
    access = view._access("delete", name)
    _refuse_unbound_store_write(view, access, name)
    _view_undo(view, access, name)
    return access.engine.delete(name, expect)


# ---------------------------------------------------------------------------
# Engines: where the bytes of a view live
# ---------------------------------------------------------------------------


class _Engine(Protocol):
    def present(self) -> bool: ...
    def ensure_dir(self, name: str) -> bool: ...
    def remove_empty_dir(self, name: str) -> bool: ...
    def read(self, name: str, max_bytes: int | None) -> bytes | None: ...
    def meta(self, name: str) -> Meta | None: ...
    def stamp(self, name: str) -> Stamp | None: ...
    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]: ...
    def dirs(self, directory: str) -> list[str]: ...
    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str: ...
    def append(self, name: str, data: bytes, mode: int, whole_lines: bool) -> None: ...
    def delete(self, name: str, expect: str | object) -> bool: ...
    def move(self, src: str, dst: str, overwrite: bool) -> None: ...


class _Disk:
    """A view's bytes beneath its directory: the files backend plus the path primitive."""

    def __init__(self, root: Path, external: tuple[str, ...], sensitive: bool = False) -> None:
        self._root = root
        self._external = external
        #: A sensitive location: files ``0600`` and directories ``0700``, whatever mode
        #: was asked for, as the owning facade's own backend makes them.
        self._sensitive = sensitive

    def _backend(
        self,
        accepts: Callable[[str], bool] = _everything,
        descends: Callable[[str], bool] = _everything,
        mode: int = 0o600,
    ) -> FilesBackend:
        layout = {_FILES: NamespaceLayout("", accepts, descends, mode)}
        return FilesBackend(
            self._root, layout, sensitive=self._sensitive, external_roots=self._external
        )

    @contextmanager
    def _fds(self) -> Iterator[tuple[int, list[int]] | None]:
        """``(root descriptor, external root descriptors)``; ``None`` when there is no root."""
        opened: list[int] = []
        try:
            try:
                root_fd = os.open(self._root, _DIR_FLAGS)
            except (FileNotFoundError, NotADirectoryError):
                yield None
                return
            opened.append(root_fd)
            for path in self._external:
                try:
                    opened.append(os.open(path, _DIR_FLAGS))
                except (FileNotFoundError, NotADirectoryError):
                    continue
            yield root_fd, opened[1:]
        finally:
            for fd in opened:
                os.close(fd)

    @contextmanager
    def _at(self, name: str, *, strict: bool) -> Iterator[tuple[int, str] | None]:
        """``(parent directory descriptor, leaf)`` of *name*, through the primitive.

        ``None`` when a directory on the way is missing. A refused component (a
        symlinked directory) is ``None`` too, or a :class:`BackendKeyError` when *strict*.
        """
        with self._fds() as fds:
            if fds is None:
                yield None
                return
            try:
                parent_fd, leaf = paths.resolve_beneath(
                    fds[0], name, external_roots=fds[1], stored_name=False
                )
            except (FileNotFoundError, NotADirectoryError):
                yield None
                return
            except paths.PathRefused as exc:
                if strict:
                    raise BackendKeyError(f"{name!r} resolves outside the directory") from exc
                yield None
                return
            try:
                yield parent_fd, leaf
            finally:
                os.close(parent_fd)

    def _refused_on_the_way(self, name: str) -> bool:
        """Whether a directory component of *name* is refused (not the leaf)."""
        try:
            with self._at(name, strict=True):
                return False
        except BackendKeyError:
            return True

    def _reading(self, name: str, call: Callable[[], Any]) -> Any:
        try:
            return call()
        except NotFoundError:
            return None
        except BackendKeyError:
            if self._refused_on_the_way(name):
                return None  # a symlinked directory: a read finds nothing there
            raise

    # -- the directory ---------------------------------------------------------

    def present(self) -> bool:
        return self._root.is_dir()

    def ensure_dir(self, name: str) -> bool:
        if not name:
            if self._root.is_dir():  # the root is followed, as it is when opened
                return False
            return self._backend().ensure_dir(_FILES)
        return self._backend().ensure_dir(Key(_FILES, name))

    def remove_empty_dir(self, name: str) -> bool:
        return self._backend().remove_empty_dir(Key(_FILES, name))

    # -- reads -----------------------------------------------------------------

    def read(self, name: str, max_bytes: int | None) -> bytes | None:
        backend, key = self._backend(), Key(_FILES, name)
        if max_bytes is None:
            return self._reading(name, lambda: backend.read(key))

        def bounded() -> bytes:
            stream = backend.read_stream(key, max(max_bytes, 1))
            try:
                return next(iter(stream), b"")[:max_bytes]
            finally:
                close = getattr(stream, "close", None)
                if close is not None:
                    close()

        return self._reading(name, bounded)

    def meta(self, name: str) -> Meta | None:
        return self._reading(name, lambda: self._backend().stat(Key(_FILES, name)))

    def stamp(self, name: str) -> Stamp | None:
        with self._at(name, strict=False) as at:
            if at is None:
                return None
            try:
                st = os.stat(at[1], dir_fd=at[0], follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                return None
        if not stat_mod.S_ISREG(st.st_mode):
            return None
        return Stamp(
            st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, stat_mod.S_IMODE(st.st_mode)
        )

    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]:
        return _backend.list_all(self._backend(accepts, descends), _FILES, prefix)

    def dirs(self, directory: str) -> list[str]:
        with self._fds() as fds:
            if fds is None:
                return []
            try:
                dfd = paths.open_dir_beneath(fds[0], directory, external_roots=fds[1])
            except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                return []
            try:
                found = []
                for entry in os.listdir(dfd):
                    if entry.casefold() == ".git":
                        continue
                    try:
                        child = paths.open_dir_beneath(dfd, entry, external_roots=fds[1])
                    except (FileNotFoundError, NotADirectoryError, paths.PathRefused):
                        continue  # a file, or a symlink that leads nowhere allowed
                    os.close(child)
                    found.append(f"{directory}/{entry}" if directory else entry)
            finally:
                os.close(dfd)
        return sorted(found, key=_backend.name_sort_key)

    # -- writes (reached only through _view_write and delete) -------------------

    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str:
        backend, key = self._backend(mode=0o600 if mode is None else mode), Key(_FILES, name)
        version = backend.put(key, data, expect=expect)
        if modified is None:
            return version
        with self._at(name, strict=True) as at:
            if at is not None:
                os.utime(at[1], (modified, modified), dir_fd=at[0], follow_symlinks=False)
        stored = backend.stat(key)
        return version if stored is None else stored.version

    def append(self, name: str, data: bytes, mode: int, whole_lines: bool) -> None:
        self._backend(mode=mode).append(Key(_FILES, name), data, whole_lines=whole_lines)

    def delete(self, name: str, expect: str | object) -> bool:
        if expect is not ANY:
            return self._backend().delete(Key(_FILES, name), expect=expect)
        with self._at(name, strict=True) as at:
            if at is None:
                return False
            parent_fd, leaf = at
            try:
                st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if not (stat_mod.S_ISREG(st.st_mode) or stat_mod.S_ISLNK(st.st_mode)):
                    return False  # a directory (or a device) is never removed
                page_changes.note(leaf)
                FilesBackend.note_removal(parent_fd, leaf)
                os.unlink(leaf, dir_fd=parent_fd)
            except (FileNotFoundError, NotADirectoryError):
                return False
            _fsync_quiet(parent_fd)
            return True

    def move(self, src: str, dst: str, overwrite: bool) -> None:
        backend = self._backend()
        for _attempt in range(3):
            try:
                backend.move(Key(_FILES, src), Key(_FILES, dst))
                return
            except ConflictError:
                if not overwrite:
                    raise
            # The destination exists and is to be replaced: one rename onto it.
            with self._at(src, strict=True) as s, self._at(dst, strict=True) as d:
                if s is None or d is None:
                    continue
                try:
                    source = os.stat(s[1], dir_fd=s[0], follow_symlinks=False)
                    target = os.stat(d[1], dir_fd=d[0], follow_symlinks=False)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if not stat_mod.S_ISREG(source.st_mode):
                    raise NotFoundError(f"move source {src!r} does not exist")
                if stat_mod.S_ISDIR(target.st_mode):
                    raise ConflictError(f"move destination {dst!r} is a directory")
                page_changes.note(s[1])
                page_changes.note(d[1])
                os.rename(s[1], d[1], src_dir_fd=s[0], dst_dir_fd=d[0])
                _fsync_quiet(d[0])
                _fsync_quiet(s[0])
                return
        raise ConflictError(f"move of {src!r} to {dst!r} kept racing another writer")


def _fsync_quiet(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError:
        pass


class _Memory:
    """A view's bytes in the memory backend of the location that owns the addressed name.

    A view-relative name becomes a location-relative one (the view's directory inside
    the location, *sub*, is put in front; or, when the location lies below the view's
    directory at *inner*, that part is taken off), and that is classified through the
    location's layout into a key. A name no namespace owns lives in the ``loose``
    namespace under its location-relative path.
    """

    def __init__(
        self,
        backend: Any,
        layout: Mapping[str, NamespaceLayout],
        classify: Callable[[Mapping[str, NamespaceLayout], str], tuple[str, str] | None],
        sub: str,
        inner: str,
    ) -> None:
        self._backend = backend
        self._layout = layout
        self._classify = classify
        self._sub = sub
        self._inner = inner
        self._paths = FilesBackend("", layout)  # for ``rel_path`` only: nothing is opened

    def _to_location(self, name: str) -> str:
        if self._inner:
            if not name.startswith(self._inner + "/"):
                raise BackendKeyError(f"{name!r} is not inside the location that owns it")
            return name[len(self._inner) + 1 :]
        return f"{self._sub}/{name}" if self._sub else name

    def _to_view(self, full: str) -> str | None:
        if self._inner:
            return f"{self._inner}/{full}"
        if not self._sub:
            return full
        return full[len(self._sub) + 1 :] if full.startswith(self._sub + "/") else None

    def _key(self, name: str) -> Key:
        full = self._to_location(name)
        owner = self._classify(self._layout, full)
        return Key(*owner) if owner is not None else Key(_LOOSE, full)

    def _objects(self) -> dict[str, Meta]:
        """Every object of the location that the view can name, by view-relative name."""
        out: dict[str, Meta] = {}
        for namespace in (*self._layout, _LOOSE):
            for meta in _backend.list_all(self._backend, namespace):
                if namespace == _LOOSE:
                    full = meta.key.name
                else:
                    try:
                        full = self._paths.rel_path(meta.key).as_posix()
                    except BackendKeyError:
                        continue
                name = self._to_view(full)
                if name is not None and ".git" not in full.split("/"):
                    out.setdefault(name, dataclasses.replace(meta, key=Key(_FILES, name)))
        return out

    def present(self) -> bool:
        return True

    def dir_modified_ns(self, name: str) -> int | None:
        """When something under directory *name* last changed; ``None`` for no directory.

        A directory is the location's root, a folder on the way to a namespace (or that
        folder itself, even while it is empty: 0), or a folder that leads to an object.
        """
        inside = f"{name}/" if name else ""
        times = [
            int(meta.modified.timestamp() * 1_000_000_000) if meta.modified else 0
            for held, meta in self._objects().items()
            if held.startswith(inside)
        ]
        if times:
            return max(times)
        folders = (mount.directory for ns in self._layout.values() for mount in ns.all_mounts)
        return 0 if not name or any(f"{f}/".startswith(inside) for f in folders) else None

    def ensure_dir(self, name: str) -> bool:
        return False  # a memory location has no directories to make

    def remove_empty_dir(self, name: str) -> bool:
        return False

    def read(self, name: str, max_bytes: int | None) -> bytes | None:
        try:
            data = bytes(self._backend.read(self._key(name)))
        except NotFoundError:
            return None
        return data if max_bytes is None else data[:max_bytes]

    def meta(self, name: str) -> Meta | None:
        found = self._backend.stat(self._key(name))
        return None if found is None else dataclasses.replace(found, key=Key(_FILES, name))

    def stamp(self, name: str) -> Stamp | None:
        found = self._backend.stat(self._key(name))
        if found is None:
            return None
        at = int(found.modified.timestamp() * 1_000_000_000)
        # A new version is a new file, as an atomic replace on disk gives a new inode.
        number = int(hashlib.sha256(found.version.encode("utf-8")).hexdigest()[:12], 16)
        return Stamp(found.size, at, at, number)

    def listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]:
        start = prefix.rpartition("/")[0]
        out = []
        for name, meta in self._objects().items():
            if not name.startswith(prefix) or not accepts(name):
                continue
            if all(descends(d) for d in _dirs_between(start, name.rpartition("/")[0])):
                out.append(meta)
        return sorted(out, key=lambda m: _backend.name_sort_key(m.key.name))

    def dirs(self, directory: str) -> list[str]:
        inside = f"{directory}/" if directory else ""
        found = {
            inside + name[len(inside) :].split("/", 1)[0]
            for name in self._objects()
            if name.startswith(inside) and "/" in name[len(inside) :]
        }
        return sorted(found, key=_backend.name_sort_key)

    def put(
        self,
        name: str,
        data: bytes,
        expect: str | None | object,
        mode: int | None,
        modified: float | None,
    ) -> str:
        return str(self._backend.put(self._key(name), data, expect=expect))

    def append(self, name: str, data: bytes, mode: int, whole_lines: bool) -> None:
        _backend.append(self._backend, self._key(name), data, whole_lines=whole_lines)

    def delete(self, name: str, expect: str | object) -> bool:
        return bool(self._backend.delete(self._key(name), expect=expect))

    def move(self, src: str, dst: str, overwrite: bool) -> None:
        source, target = self._key(src), self._key(dst)
        if overwrite and self._backend.stat(source) is not None:
            self._backend.delete(target)
        _backend.move(self._backend, source, target)


def _dirs_between(start: str, directory: str) -> list[str]:
    """The directories entered going from *start* down to *directory* (both view-relative)."""
    parts = directory.split("/") if directory else []
    walked = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    return [d for d in walked if len(d) > len(start)]


# ---------------------------------------------------------------------------
# The view
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Access:
    """One call of a view after the gate: where its bytes live and who owns the name."""

    engine: _Engine
    #: The caller the owning facade checked; ``None`` when no facade owns the name.
    caller: Any
    #: ``(facade serial, location name)`` of each owner; ``()`` when there is none.
    owners: tuple[tuple[int, str], ...]
    #: The owning location's layout and the name relative to that location.
    layout: Mapping[str, NamespaceLayout] | None
    rel: str | None
    #: The facade that owns the name and its innermost location; ``None`` when unbound.
    facade: Any = None
    location: str | None = None
    #: Each other open store that owns the name: the store, its location, the location's
    #: layout and the name relative to it.
    others: tuple[tuple[Any, str, Mapping[str, NamespaceLayout], str], ...] = ()


def _ident(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of the existing directory *path* (links followed), else ``None``."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if stat_mod.S_ISDIR(st.st_mode) else None


def _file_ident(path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of whatever is at *path* (links followed), else ``None``."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _names_one_of(files: Sequence[Path]) -> Callable[[str], bool]:
    """Whether a path names one of *files*: the same entry of the same directory (by the
    directory's identity and the folded name), or the same existing file. *files* are looked
    at once, for the names of one listing (athenaeum#4575)."""
    if not files:
        return lambda path: False
    entries = {(_ident(file.parent), file.name.casefold()) for file in files}
    there = {ident for file in files if (ident := _file_ident(file)) is not None}
    parents: dict[str, tuple[int, int] | None] = {}

    def names_one(path: str) -> bool:
        folder, name = os.path.split(path)
        if folder not in parents:
            parents[folder] = _ident(folder or ".")
        parent = parents[folder]
        if parent is not None and (parent, name.casefold()) in entries:
            return True
        return _file_ident(path) in there

    return names_one


def _is_one_of(path: str, files: Sequence[Path]) -> bool:
    """:func:`_names_one_of` for one path."""
    return _names_one_of(files)(path)


def _rekeyed(metas: Sequence[Meta], namespace: str, strip: int = 0) -> list[Meta]:
    return [dataclasses.replace(m, key=Key(namespace, m.key.name[strip:])) for m in metas]



#: The memory of the scan in progress: who has been answered about which location.
_SCAN_CHECKS: ContextVar[dict[tuple[Any, str, int, str], Any] | None] = ContextVar(
    "athenaeum_scan_checks", default=None
)


@contextmanager
def scan_checks(memo: dict[tuple[Any, str, int, str], Any]) -> Iterator[None]:
    """Reads inside the block are part of one scan of many records.

    A scan keeps one *memo* and enters this around each of its reads, so each location
    is asked, and recorded, once for the scan rather than once a record. Ownership is
    still resolved for every entry, a refusal is never remembered, another caller is
    asked afresh, and a read that is counted is counted every time. A record the scan
    goes on to return is read again outside the block, which records that record.
    """
    token = _SCAN_CHECKS.set(memo)
    try:
        yield
    finally:
        _SCAN_CHECKS.reset(token)

def scan_memo() -> dict[tuple[Any, str, int, str], Any] | None:
    """The memory of the :func:`scan_checks` block in progress, or ``None`` outside one.

    For the facade's keyed read, which asks its authorizer on a path of its own.
    """
    return _SCAN_CHECKS.get()


class _Pages:
    """The pages of a view (see the module docstring for what a page name is)."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def list(self, prefix: str = "", *, hidden: bool = False) -> list[Meta]:
        """Pages whose name starts with *prefix*, sorted; ``[]`` for a missing directory."""
        rule = (_is_hidden_page, _everything) if hidden else (_is_page, _descend_page_dirs)
        return _rekeyed(self._view._listing(_checked_prefix(prefix), *rule), _PAGES)

    def stamps(
        self,
        unreadable: Callable[[str, OSError], None] | None = None,
        *,
        leave_out_links: bool = False,
        devices: dict[str, int] | None = None,
    ) -> dict[str, tuple[int, int, int, int]] | None:
        """``(mtime_ns, ctime_ns, size, inode)`` of every page ``list(hidden=True)`` names.

        One ``stat`` per file and nothing read, for a caller that only asks whether
        anything changed. Gated as the listing is. ``None`` when a ``stat`` alone cannot
        answer (a symlink, or a view that is not a directory): the caller lists instead.
        With *unreadable*, a folder that cannot be opened is handed to it and the rest
        is answered. With *leave_out_links* a symlink has no stamp, and is not followed, and
        the rest is answered: for a caller that takes a page without a stamp for changed.
        *devices* gets the disk of each page. It is not in the stamp: a restart can change it.
        """
        # Held for the whole walk, as in ``_listing``: it asks the facades that are alive.
        alive: list[Any] = []
        access = self._view._access("list", "", directory=True, alive=alive)
        if isinstance(access.engine, _Memory):
            return None
        descends = self._view._guarded(_everything, access)
        found: dict[str, tuple[int, int, int, int]] = {}
        targets = [""]
        while targets:
            directory = targets.pop()
            try:
                with os.scandir(os.path.join(self._view._root, directory)) as entries:
                    for entry in entries:
                        name = f"{directory}/{entry.name}" if directory else entry.name
                        if entry.name == ".git":
                            continue
                        if entry.is_symlink():
                            if leave_out_links:
                                continue
                            return None
                        if entry.is_dir(follow_symlinks=False):
                            if descends(name):
                                targets.append(name)
                        elif _is_hidden_page(name) and entry.is_file(follow_symlinks=False):
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                continue  # erased since it was listed: only this one is gone
                            found[name] = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
                            if devices is not None:
                                devices[name] = st.st_dev
            except (FileNotFoundError, NotADirectoryError):
                continue
            except PermissionError as exc:
                # errno: the file system's no. The store's own refusal carries none.
                if unreadable is None or exc.errno is None:
                    raise
                unreadable(directory, exc)
        return found

    def read(self, name: str) -> bytes | None:
        """The page's bytes, or ``None`` when there is no such page."""
        _page_name(name)
        return self._view._access("read", name).engine.read(name, None)

    def read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """``(bytes, version)`` of the page, or ``None`` when there is none; see
        :meth:`_Files.read_versioned`."""
        _page_name(name)
        return _read_versioned(self._view, name)

    def meta(self, name: str) -> Meta | None:
        """What is known about the page, or ``None`` when there is no such page."""
        _page_name(name)
        found = self._view._access("read", name).engine.meta(name)
        return None if found is None else _rekeyed([found], _PAGES)[0]

    def put(self, name: str, data: bytes, *, expect: str | None | object = ANY) -> str:
        """Write a page and return its new version (see the module docstring for *expect*)."""
        version = _view_write(self._view, "put", _page_name(name), data, expect=expect)
        assert version is not None
        return version

    def delete(self, name: str, *, expect: str | object = ANY) -> bool:
        """Remove the page; ``False`` when there was none."""
        _page_name(name)
        return _view_delete(self._view, name, expect)


def _read_versioned(view: DirView, name: str) -> tuple[bytes, str] | None:
    engine = view._access("read", name).engine
    found = engine.meta(name)
    if found is None:
        return None
    data = engine.read(name, None)
    return None if data is None else (data, found.version)


class _Schema:
    """The files under ``_schema/`` of a view, by their name under that directory."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def read(self, name: str) -> bytes | None:
        """The bytes of ``_schema/<name>``, or ``None`` when there is no such file."""
        full = _checked(f"{_SCHEMA_DIR}/{name}" if name else name)
        return self._view._access("read", full).engine.read(full, None)

    def list(self, prefix: str = "") -> list[Meta]:
        """Schema files whose name starts with *prefix*, sorted."""
        full = f"{_SCHEMA_DIR}/{_checked_prefix(prefix)}"
        found = self._view._listing(full, _everything, _everything)
        return _rekeyed(found, _SCHEMA, len(_SCHEMA_DIR) + 1)


class _Files:
    """Any file of a view by its relative name: ``_``- and ``.``-prefixed, any extension."""

    def __init__(self, view: DirView) -> None:
        self._view = view

    def read(self, name: str, max_bytes: int | None = None) -> bytes | None:
        """The file's bytes (at most *max_bytes* of them), or ``None`` when there is none."""
        _checked(name)
        return self._view._access("read", name).engine.read(name, max_bytes)

    def read_versioned(self, name: str) -> tuple[bytes, str] | None:
        """``(bytes, version)`` of the file, or ``None`` when there is none.

        The version is taken BEFORE the bytes, so a write landing between the two
        steps makes the version older than the bytes: a read-modify-write that
        passes it as ``put(expect=version)`` then fails with a
        :class:`~athenaeum.storage.backend.ConflictError` instead of losing that write.
        """
        _checked(name)
        return _read_versioned(self._view, name)

    def meta(self, name: str) -> Meta | None:
        """Version, size and modified time of the file, or ``None`` when there is none."""
        _checked(name)
        return self._view._access("read", name).engine.meta(name)

    def stamp(self, name: str) -> Stamp | None:
        """The file's :class:`Stamp`; ``None`` when it is absent or not a regular file."""
        _checked(name)
        return self._view._access("read", name).engine.stamp(name)

    def list(
        self, prefix: str = "", *, recursive: bool = True, pattern: str | None = None
    ) -> builtins.list[Meta]:
        """Regular files whose name starts with *prefix*, sorted (see the module docstring)."""
        _checked_prefix(prefix)
        base = len(prefix.rpartition("/")[0])
        start = base + 1 if base else 0

        def matches(name: str) -> bool:
            return pattern is None or fnmatch.fnmatchcase(name[start:], pattern)

        return self._view._listing(prefix, matches, _everything if recursive else _nothing)

    def dirs(self, prefix: str = "") -> builtins.list[str]:
        """The directories directly inside the directory *prefix*, sorted."""
        directory = prefix.strip("/")
        if directory:
            _checked(directory)
        return self._view._access("list", directory, directory=True).engine.dirs(directory)

    def put(
        self,
        name: str,
        data: bytes,
        *,
        expect: str | None | object = ANY,
        mode: int | None = None,
        modified: float | None = None,
    ) -> str:
        """Write the file atomically and return its new version.

        *mode* is the mode of a new file (``0600`` when ``None``; an existing file
        keeps its own); *modified* sets the modified time after the write.
        """
        version = _view_write(
            self._view, "put", _checked(name), data, expect=expect, mode=mode, modified=modified
        )
        assert version is not None
        return version

    def append(
        self, name: str, data: bytes, *, mode: int = 0o644, whole_lines: bool = False
    ) -> None:
        """Append *data* exactly as given, durably; a new file takes *mode*.

        *whole_lines* says *data* is complete lines, which then start on a new line when
        the file ends part way through one (athenaeum#4219).
        """
        _view_write(
            self._view, "append", _checked(name), data, mode=mode, whole_lines=whole_lines
        )

    def delete(self, name: str, *, expect: str | object = ANY) -> bool:
        """Remove the file (or the symlink itself); ``False`` when nothing was there."""
        _checked(name)
        return _view_delete(self._view, name, expect)

    def move(self, src: str, dst: str, *, overwrite: bool = False) -> None:
        """Rename *src* to *dst* inside the view; an existing *dst* is a
        :class:`~athenaeum.storage.backend.ConflictError` unless *overwrite*."""
        _checked(src)
        _view_write(self._view, "move", _checked(dst), src=src, overwrite=overwrite)


def _refuse_root(root: Path) -> None:
    for what, other in (
        ("the filesystem root", os.sep),
        ("the home directory", os.path.expanduser("~")),
    ):
        here = _ident(root)
        if here is not None and here == _ident(other):
            raise local.LocalRefusal(f"a directory view over {what} is refused")
    try:
        cached = paths.is_within_path(root, local.cache_root())
    except paths.PathRefused as exc:
        raise local.LocalRefusal(
            f"a directory view over {os.fspath(root)!r} is refused: the path cannot be "
            "resolved (a '..' through a missing or symlinked directory, or a symlink loop)"
        ) from exc
    if cached:
        raise local.LocalRefusal(_CACHE_REFUSAL)


_CACHE_REFUSAL = (
    "a directory view at or inside the machine-local cache root is refused; "
    "cache files are reached through their registered kinds (storage.local)"
)


def _is_fallback_file(store: Any, location: Any, names: Sequence[str]) -> bool:
    """Whether *names*, the path below *location*, is an attribution file or a withheld
    value kept in ``excluded`` because *store* configures no place for it
    (:func:`athenaeum.storage.routing.uses_fallback`,
    :func:`athenaeum.storage.withheld.chosen_by`)."""
    if location.name != keep_local.FALLBACK_NAME or not names:
        return False
    if names[0] == keep_local.CARDS_FOLDER and len(names) > 1:
        if len(names) > 2 and not (len(names) == 3 and keep_local.is_card_file(names[2])):
            return False  # the user's own
        root = Path(store._knowledge_root)
        folder = location.adapter.resolve_root(root)
        withheld = sys.modules["athenaeum.storage.withheld"]
        return not withheld.chosen_by(names[1], store._config, folder, root)
    return (
        keep_local.is_attribution_name(names[0])
        and sys.modules["athenaeum.storage.routing"].uses_fallback(
            store._config, Path(store._knowledge_root)
        )
    )


class DirView:
    """Pages, schema files and plain files of one directory (see the module docstring)."""

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        external_roots: Sequence[str | os.PathLike[str]] = (),
    ) -> None:
        self._root = Path(root)
        _refuse_root(self._root)
        self._external = tuple(os.fspath(p) for p in external_roots)
        self.pages = _Pages(self)
        self.schema = _Schema(self)
        self.files = _Files(self)

    @property
    def root(self) -> Path:
        return self._root

    # -- who owns an addressed name -------------------------------------------------

    def _owners(
        self, target: str, what: str, revive: bool = True, alive: list[Any] | None = None
    ) -> list[tuple[Any, Any, list[str]]]:
        """``(facade, innermost location, names below its root)`` for each live facade
        that owns *target*, oldest facade first.

        Refuses (:class:`LocalRefusal`) a target at or inside the cache root and one that
        cannot be resolved. Store content is never used as plain files and never under a
        looser opening than it once had: every way a location that contains the target
        was opened and that is not live is reopened first
        (:func:`athenaeum.storage.facade._revive`), so all of them are asked. When one
        of them can no longer be reopened, or nothing describes the store, the target is
        refused. The facades reopened for the call are appended to *alive* when given, so a
        caller that goes on to walk below the target (a listing) keeps every one of them
        alive for the whole walk (athenaeum#3513).
        """
        facade = sys.modules.get("athenaeum.storage.facade")
        live = [] if facade is None else facade._view_roots()
        known = [os.fspath(p) for p in local.store_locations()]
        described = [] if facade is None else facade._described()
        tokens = [] if facade is None else facade._forgotten_tokens()
        head = [os.fspath(local.cache_root()), *(text for _f, _l, text in live)]
        try:
            found = paths.names_within(
                target, [*head, *known, *(text for text, _d in described), *tokens]
            )
        except paths.PathRefused as exc:
            raise local.LocalRefusal(
                f"{what} is refused: the path cannot be resolved (a '..' through a missing "
                "or symlinked directory, or a symlink loop)"
            ) from exc
        if found[0] is not None:
            raise local.LocalRefusal(_CACHE_REFUSAL)
        in_known = found[len(head) : len(head) + len(known)]
        if facade is not None:
            at = len(head) + len(known)
            uids = {s._description.uid for s, _l, _t in live if s._description is not None}
            wanted = {
                d.uid: d
                for (_text, d), names in zip(described, found[at : at + len(described)])
                if names is not None and d.uid not in uids
            }
            if wanted:
                if not revive:
                    raise local.LocalRefusal(f"{what} is refused: its store could not be reopened")
                held = [facade._revive(d) for d in wanted.values()]  # alive while re-asked
                if alive is not None:
                    alive.extend(held)
                try:
                    return self._owners(target, what, revive=False)
                finally:
                    del held
            lost = zip([*known, *tokens], [*in_known, *found[at + len(described) :]])
            if any(n is not None and facade._forgotten_unmet(r, uids) for r, n in lost):
                raise local.LocalRefusal(
                    f"{what} is refused: it is inside a store location that was once opened "
                    "in a way this process can no longer reopen, so its checks cannot be "
                    "repeated. Opening the store again does not lift this unless it is opened "
                    "with the very same option objects (the same authorizer, stamper, "
                    "classifier and vault check, by identity); otherwise the process must be "
                    "restarted"
                )
        best: dict[int, tuple[Any, Any, list[str]]] = {}
        for (store, location, _text), names in zip(live, found[1 : len(head)]):
            if names is None:
                continue
            held_best = best.get(store._serial)
            if held_best is None or len(names) < len(held_best[2]):
                best[store._serial] = (store, location, names)
        if not best and any(names is not None for names in in_known):
            raise local.LocalRefusal(
                f"{what} is refused: it is inside a store location that no open store "
                "describes; open the store first (storage.facade_for)"
            )
        return [best[serial] for serial in sorted(best)]

    def _access(
        self,
        op: str,
        name: str = "",
        *,
        directory: bool = False,
        alive: list[Any] | None = None,
    ) -> _Access:
        """Gate *op* on *name* (view-relative; ``""`` is the directory) and say where it lives.

        Every live facade that owns the addressed entry is asked, innermost location
        each: the directory the entry is in, where a symlinked entry leads, and, when
        external roots let a symlinked directory be followed, the view's own directory.
        Facades reopened to answer are appended to *alive* (see :meth:`_owners`).

        Inside :func:`scan_checks` a location that has already answered this caller for
        this operation is not asked again.
        """
        root = os.fspath(self._root)
        what = f"{name!r} under {root!r}" if name else f"a directory view over {root!r}"
        leaf: list[str] = []
        if not name:
            targets = [root]
        elif directory:
            targets = [os.path.join(root, name)]
        else:
            full = os.path.join(root, name)
            facade = sys.modules.get("athenaeum.storage.facade")
            if facade is not None and _is_one_of(full, facade._audit_ledgers()):
                raise local.LocalRefusal(
                    f"{what} is refused: it is an open store's access-audit ledger"
                )
            if os.path.islink(full):
                # The entry itself lives in its directory; it is also gated where it leads.
                head, _, tail = name.rpartition("/")
                leaf = [tail]
                targets = [os.path.join(root, head) if head else root, full]
            else:
                targets = [full]
        if self._external and name:
            targets.append(root)  # a followed link may lead out of the view's own location
        asked: dict[tuple[int, str], tuple[Any, Any, str]] = {}
        primary: list[tuple[Any, Any, list[str]]] = []
        for index, target in enumerate(targets):
            owners = self._owners(target, what, alive=alive)
            if index == 0:
                primary = owners
            for store, location, names in owners:
                decides = location.name
                if _is_fallback_file(store, location, [*names, *leaf]):
                    decides = keep_local.DEFAULT_LOCATION
                asked[(store._serial, decides)] = (store, location, decides)
        caller: Any = None
        sensitive = False
        once = _SCAN_CHECKS.get()
        for key in sorted(asked):
            store, location, decides = asked[key]
            mark = (current_caller(), op, *key)
            checked = None if once is None else once.get(mark)
            if checked is None:
                checked = store._view_gate(op, decides)  # one refusal refuses the call
                if once is not None and not store._counts_read(checked, op, decides):
                    once[mark] = checked
            caller = checked if caller is None else caller
            sensitive = sensitive or location.adapter.sensitive
        if not primary:
            return _Access(_Disk(self._root, self._external), None, (), None, None)
        store, location, names = primary[0]
        rel = [*names, *leaf]
        layout = location.layout if location.layout is not None else SURFACE_LAYOUT
        engine: _Engine
        if location.root is None:
            parts = name.split("/") if name else []
            keep = len(rel) - len(parts)
            sub = "/".join(rel[:keep]) if keep >= 0 else ""
            inner = "/".join(parts[:-keep]) if keep < 0 else ""
            classify = sys.modules["athenaeum.storage.facade"]._classify
            engine = _Memory(location.backend, layout, classify, sub, inner)
        else:
            engine = _Disk(self._root, self._external, sensitive)
        owners_key = tuple(sorted((s._serial, loc.name) for s, loc, _n in primary))
        others = tuple(
            (s, loc.name, loc.layout or SURFACE_LAYOUT, "/".join([*below, *leaf]))
            for s, loc, below in primary[1:]
        )
        return _Access(
            engine, caller, owners_key, layout, "/".join(rel), store, location.name, others
        )

    # -- listings -------------------------------------------------------------------

    def _listing(
        self, prefix: str, accepts: Callable[[str], bool], descends: Callable[[str], bool]
    ) -> list[Meta]:
        """List under *prefix*: the directory it starts in is gated, and so is each
        nested location the walk would enter; one that refuses is left out."""
        start = prefix.rpartition("/")[0]
        # Every facade reopened for the start gate stays alive until the walk is done:
        # the walk asks the facades that are alive, and one dropped in between (the
        # reopened ones are kept only a few at a time) would no longer be asked.
        alive: list[Any] = []
        access = self._access("list", start, directory=True, alive=alive)
        if not isinstance(access.engine, _Memory):
            listed = access.engine.listing(prefix, accepts, self._guarded(descends, access))
            facade = sys.modules.get("athenaeum.storage.facade")
            is_ledger = _names_one_of([] if facade is None else facade._audit_ledgers())
            return [m for m in listed if self._link_listable(m.key.name, access, is_ledger)]
        found = {m.key.name: m for m in access.engine.listing(prefix, accepts, descends)}
        for nested in self._nested_memory(start, descends, access):
            for meta in nested.listing(prefix, accepts, descends):
                found.setdefault(meta.key.name, meta)
        return sorted(found.values(), key=lambda m: _backend.name_sort_key(m.key.name))

    def _link_listable(
        self, name: str, access: _Access, is_ledger: Callable[[str], bool]
    ) -> bool:
        """Whether a listed entry may be shown: never an open store's audit ledger, and a
        symlinked file is judged where it leads."""
        path = os.path.join(self._root, name)
        if is_ledger(path):
            return False
        return not os.path.islink(path) or self._may_list(path, access)

    def _may_list(self, path: str, access: _Access) -> bool:
        """Whether every owner of *path* beyond the listing's own allows ``list`` (and it
        is not the cache root, nor store content nobody can answer for)."""
        try:
            owners = self._owners(path, repr(path))
        except local.LocalRefusal:
            return False
        facade = sys.modules["athenaeum.storage.facade"] if owners else None
        for store, location, _names in owners:
            if (store._serial, location.name) in access.owners:
                continue
            assert facade is not None
            try:
                store._view_gate("list", location.name)
            except facade.AccessDenied:
                return False
        return True

    def _guarded(
        self, descends: Callable[[str], bool], access: _Access
    ) -> Callable[[str], bool]:
        """*descends*, stopping at the cache root, at a store location nobody describes
        and at a location whose facade refuses ``list``. Decided by directory identity.

        A symlinked directory (entered only through a declared external root) can land
        anywhere inside a location, not just on its root, so it is judged like any
        addressed name: every owner of where it leads is asked ``list``."""
        facade = sys.modules.get("athenaeum.storage.facade")
        owned: dict[tuple[int, int], list[tuple[Any, Any]] | None] = {}
        for store, location, text in [] if facade is None else facade._view_roots():
            ident = _ident(text)
            holders = owned.setdefault(ident, []) if ident is not None else None
            if holders is not None:
                holders.append((store, location))
        for path in (*local.store_locations(), local.cache_root()):
            ident = _ident(path)
            if ident is not None and (ident not in owned or path == local.cache_root()):
                owned[ident] = None
        verdicts: dict[tuple[int, int], bool] = {}

        def guarded(relative: str) -> bool:
            if not descends(relative):
                return False
            if self._external and os.path.islink(os.path.join(self._root, relative)):
                if not self._may_list(os.path.join(self._root, relative), access):
                    return False
            ident = _ident(os.path.join(self._root, relative))
            if ident is None or ident not in owned:
                return True
            holders = owned[ident]
            if holders is None:
                return False
            if ident not in verdicts:
                assert facade is not None
                try:
                    for store, location in holders:
                        store._view_gate("list", location.name)
                    verdicts[ident] = True
                except facade.AccessDenied:
                    verdicts[ident] = False
            return verdicts[ident]

        return guarded

    def _nested_memory(
        self, start: str, descends: Callable[[str], bool], access: _Access
    ) -> Iterator[_Memory]:
        """An engine for each memory location below the listed directory that the walk
        would enter and whose facade allows ``list``."""
        facade = sys.modules.get("athenaeum.storage.facade")
        if facade is None:
            return
        base = os.path.join(self._root, start) if start else os.fspath(self._root)
        for store, location, text in facade._view_roots():
            if location.root is not None or (store._serial, location.name) in access.owners:
                continue
            try:
                names = paths.names_within(text, [base])[0]
            except paths.PathRefused:
                continue
            if not names:
                continue
            inner = "/".join([start, *names] if start else names)
            if not all(descends(d) for d in _dirs_between(start, inner)):
                continue
            try:
                store._view_gate("list", location.name)
            except facade.AccessDenied:
                continue
            layout = location.layout if location.layout is not None else SURFACE_LAYOUT
            yield _Memory(location.backend, layout, facade._classify, "", inner)

    # -- the directory itself ---------------------------------------------------------

    def present(self) -> bool:
        """Whether the directory exists."""
        return self._access("list").engine.present()

    def exists(self) -> bool:
        """Deprecated alias of :meth:`present` (a name the boundary lint flags)."""
        return self.present()

    def ensure_dir(self, name: str = "") -> bool:
        """Make the directory, or the sub-directory *name*; ``True`` when it was created."""
        if name:
            _checked(name)
        return self._access("put", name, directory=True).engine.ensure_dir(name)

    def remove_empty_dir(self, name: str) -> bool:
        """Remove the sub-directory *name* when it is empty; ``False`` when there is none.

        A directory that holds anything is a
        :class:`~athenaeum.storage.backend.ConflictError`, as on the store facade.
        """
        _checked(name)
        return self._access("delete", name, directory=True).engine.remove_empty_dir(name)


WikiView = DirView


def dir_view(
    root: str | os.PathLike[str],
    *,
    external_roots: Sequence[str | os.PathLike[str]] = (),
) -> DirView:
    """A :class:`DirView` over *root*, which need not exist and registers nothing."""
    return DirView(root, external_roots=external_roots)


def in_memory(path: str | os.PathLike[str]) -> bool:
    """Whether *path* lies in a location a live store keeps in memory, not on disk."""
    facade = sys.modules.get("athenaeum.storage.facade")
    return facade is not None and facade._in_memory(path) is not None


def wiki_view(wiki_root: str | os.PathLike[str]) -> DirView:
    """:func:`dir_view` under the name athenaeum#3471 gave it."""
    return dir_view(wiki_root)


# -- one file by its path ------------------------------------------------------


def _file(path: str | os.PathLike[str]) -> tuple[_Files, str]:
    target = Path(path)
    return dir_view(target.parent).files, target.name


def read_file(path: str | os.PathLike[str], max_bytes: int | None = None) -> bytes | None:
    """``dir_view(parent).files.read(name, max_bytes)`` for the file at *path*."""
    files, name = _file(path)
    return files.read(name, max_bytes)


def write_file(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    expect: str | None | object = ANY,
    mode: int | None = None,
) -> str:
    """``dir_view(parent).files.put(name, data, expect=..., mode=...)`` for *path*."""
    files, name = _file(path)
    return files.put(name, data, expect=expect, mode=mode)


def append_file(
    path: str | os.PathLike[str], data: bytes, *, mode: int = 0o644, whole_lines: bool = False
) -> None:
    """``dir_view(parent).files.append(name, data, ...)`` for *path*."""
    files, name = _file(path)
    files.append(name, data, mode=mode, whole_lines=whole_lines)


def remove_file(path: str | os.PathLike[str]) -> bool:
    """``dir_view(parent).files.delete(name)`` for *path*."""
    files, name = _file(path)
    return files.delete(name)


def redact_file(
    path: str | os.PathLike[str], data: bytes, *, expect: str | None | object = ANY
) -> str:
    """Replace the file at *path* with its redacted *data*: no undo copy of the replaced
    bytes is taken, and every undo copy an earlier replace or delete of it filed is
    removed (athenaeum#3790).

    The redaction counterpart of :func:`write_file`, as :func:`erase_file` is of
    :func:`remove_file`: the bytes a redaction removes must not outlive it in the undo area,
    and earlier copies of the file hold them too.
    """
    files, name = _file(path)
    view = files._view
    # Removing the file's undo history is as destructive as an erasure: gated as ``erase``
    # before anything changes, as :meth:`StorageFacade.forget_undo` is.
    view._access("erase", _checked(name))
    before = files.read(name)
    version = _view_write(view, "put", name, data, expect=expect, erasure=True)
    assert version is not None
    access = view._access("put", name)
    if access.facade is not None:
        access.facade._forget_undo_path(
            os.path.join(os.path.abspath(view.root), name), (before, data)
        )
    return version


def erase_file(path: str | os.PathLike[str]) -> bool:
    """Erase the file at *path*: remove it with no undo copy, and remove every undo copy
    an earlier replace or delete of it filed (athenaeum#3790).

    The erasure counterpart of :func:`remove_file`, like
    :meth:`~athenaeum.storage.facade.StorageFacade.erase` is of ``delete``: an undo copy
    holds the bytes from before the erasure, so none is taken and none may outlive it.
    """
    files, name = _file(path)
    _checked(name)
    view = files._view
    # Gated as ``erase`` before anything changes: no undo copy is kept and earlier ones go.
    view._access("erase", name)
    before = files.read(name)
    access = view._access("delete", name)
    _refuse_unbound_store_write(view, access, name)
    removed = access.engine.delete(name, ANY)
    if access.facade is not None:
        access.facade._forget_undo_path(
            os.path.join(os.path.abspath(view.root), name), (before,)
        )
    return bool(removed)
