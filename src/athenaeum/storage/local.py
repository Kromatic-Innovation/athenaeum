# SPDX-License-Identifier: Apache-2.0
"""The local face of the storage package: typed machine-local data (athenaeum#3236).

Every machine-local file (caches, indexes, logs, secrets, scratch space,
exports, package resources, subprocesses) is reached through one typed API in
this module, and callers hold no raw paths. The one exception is
:func:`handoff`, which gives a third-party callable the directory of a kind
and nothing else.

A *kind* is registered by name (:func:`register_kind`) with a ``private`` flag.
A private kind's files are created ``0600`` and its directories ``0700``, and
the mode is re-applied on every write, so a file created loose by an older
version is tightened on its next touch.

Store content is not machine-local data. A kind's resolved location may not
fall inside a store location (:func:`register_store_location`), except the
``config`` kind, which is ``athenaeum.yaml`` at the root of the store itself.
The check runs when an accessor is built and again on every write, so a store
registered after an accessor was created is still enforced. The one gap is a
SQLite connection or a log handler already open: their later writes happen
inside ``sqlite3`` / ``logging``, so they are checked when opened (the handler
also on every emit), not per statement. The log handler builds its stream on the
checked descriptor, every time it opens (also after a ``close()``); a connection
is verified after ``sqlite3.connect`` to be on the file that was checked, by
``(st_dev, st_ino)``, because ``sqlite3`` can only be handed a path.

What identity containment can and cannot see (athenaeum#3513). Containment walks
the ancestors of an open directory descriptor, by ``(st_dev, st_ino)``, the way
the kernel resolves them (``..`` and symlinks included). It therefore cannot see
two things:

* A *hardlink*: a second name for a file whose other name is outside the
  directory. The file's directory ancestry says nothing about its other links, so
  an append-style open refuses a descriptor whose ``st_nlink`` is above one
  (:class:`LocalRefusal`) instead of writing through it.
* A *bind mount* (Linux). A directory bind-mounted into the store from elsewhere
  appears at its mount point, and the walk to its ancestors follows the mount
  tree, so it is judged *inside* the store; containment cannot tell it was
  mounted from outside, and the reverse also holds: a store directory bind-mounted
  to a path outside the store is judged *outside*, though it is the same inode
  (same ``st_dev``/``st_ino``) as the store directory. Identity is exact for what
  the walk can reach through the mount tree; it cannot know where a mount's
  contents come from. Do not bind-mount across the store boundary.

Operator override paths: a file kind registered ``overridable`` accepts a full
file path that replaces its cache-relative location while keeping the kind's
private mode and API binding. The caller passes ``override=`` (the value its own
config resolver produced, e.g. ``serve_settings.resolve_serve_audit_log``: CLI, env and
yaml tiers already folded) and, when the kind names an ``override_env``,
:mod:`local` reads that variable itself for a caller that has no config. An
explicit ``override`` beats the env var, which beats the cache default. This
module cannot import ``config`` (tier 0), so yaml and CLI tiers stay with the
caller; parity tests pin the env tier to the real resolvers. A blank value at any
tier means unset. The override is a file the operator named: it is created
``0700`` for its parent only when that parent is absent, and an existing parent
is never tightened.

The cache root is resolved here exactly as ``athenaeum.config_core.resolve_cache_dir``
does: ``argument > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``, ``~``
expanded. A parity test pins the two together.

System lookups (athenaeum#3467), for callers that may import nothing above this
module: :func:`system_file_target` resolves a *named* system file from a small
registered table (so no caller holds the raw path), :func:`which` looks an
executable up on ``PATH``, and :func:`probe` reports whether an operator-supplied
path exists, is a directory or symlink, and where it resolves to. None of them
reads file content, so :func:`probe` does not refuse a store location: an extra
intake root normally sits inside the knowledge root.

Layering: tier 0 foundation. Standard library and :mod:`athenaeum.clock` only.
"""

from __future__ import annotations

import builtins
import errno
import fcntl
import fnmatch
import gzip
import hashlib
import importlib
import importlib.metadata
import importlib.resources
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import uuid
import warnings
import weakref
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from athenaeum.clock import now_iso
from athenaeum.storage import paths
from athenaeum.storage.backend import ANY

__all__ = [
    "ANY",
    "HANDOFF_PATH",
    "HOST_ANCHORS",
    "REFUSED_TOOLS",
    "APIS",
    "Area",
    "CalledProcessError",
    "ChildInfo",
    "DirInfo",
    "Export",
    "Handoff",
    "HostDir",
    "HostFile",
    "KEYCHAIN_INSTALL_HINT",
    "Keychain",
    "Kind",
    "KindError",
    "Ledger",
    "Log",
    "LocalRefusal",
    "PathProbe",
    "Secret",
    "State",
    "StateValue",
    "SubprocessError",
    "TempArea",
    "Text",
    "TimeoutExpired",
    "UnknownKindError",
    "VersionConflict",
    "area",
    "cache_root",
    "dir_info",
    "ensure_cache_root",
    "export",
    "handoff",
    "host_dir",
    "is_within",
    "host_file",
    "keychain",
    "kind",
    "kind_path",
    "kinds",
    "ledger",
    "log",
    "lock",
    "log_handler",
    "package_mtime",
    "physical_normalize",
    "probe",
    "tree_stamp",
    "read_config",
    "read_store_declaration",
    "register_kind",
    "register_store_location",
    "remove_config",
    "resource",
    "run",
    "secret",
    "spawn",
    "sqlite",
    "sqlite_replace",
    "sqlite_set_aside",
    "state",
    "store_locations",
    "system_file_target",
    "temp",
    "text",
    "which",
    "write_config",
]

#: ``ATHENAEUM_CACHE_DIR`` overrides the default cache root.
_CACHE_ENV = "ATHENAEUM_CACHE_DIR"

#: File tools that :func:`run` refuses: files are reached through the store or a
#: kind, never through a subprocess.
REFUSED_TOOLS: frozenset[str] = frozenset({"git", "cp", "mv", "rm", "tar"})

#: Re-exported so a lane that catches a process error need not import ``subprocess``.
TimeoutExpired = subprocess.TimeoutExpired
SubprocessError = subprocess.SubprocessError
CalledProcessError = subprocess.CalledProcessError

#: Anchors outside the cache and the store: the user's home directory and the places
#: derived from it. They are located by :func:`_host_location`, never by the cache root.
HOST_ANCHORS: frozenset[str] = frozenset(
    {"home", "xdg_config", "xdg_data", "xdg_state", "claude_config"}
)
_ANCHORS: frozenset[str] = frozenset({"cache", "root"}) | HOST_ANCHORS

#: Kinds that may live inside a store location. ``config`` is ``athenaeum.yaml`` at the
#: root of the store itself; ``quiesce_marker`` is the operator's sentinel beside the
#: store's run lock; ``authority_manifest`` is the operator's hand-edited manifest, a
#: sibling of ``athenaeum.yaml`` (athenaeum#3697). The set is pinned by a test: widening
#: it is a decision, not a side effect of registering a kind at the ``root`` anchor.
_STORE_RESIDENT: frozenset[str] = frozenset({"config", "quiesce_marker", "authority_manifest"})

_KEY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
#: ``sun_path`` holds 104 bytes on macOS, including the terminating NUL.
_SUN_PATH_LIMIT = 104

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC
_PRIVATE_FILE_MODE = 0o600
_PRIVATE_DIR_MODE = 0o700


class LocalRefusal(Exception):
    """The local face refused a request (shell, file tool, store location)."""


class UnboundStoreWrite(LocalRefusal):
    """A write of store content that no open store owns was refused (athenaeum#3646).

    Raised by a directory view (:mod:`athenaeum.storage.wiki_dir`). It names a writer
    running outside its store, not a failure of the data written, so a caller that
    turns other failures into a softer outcome lets this one surface.
    """


class KindError(LocalRefusal):
    """A kind was used in a way its registration does not allow."""


class UnknownKindError(KindError, KeyError):
    """No kind is registered under the name."""

    def __str__(self) -> str:
        return Exception.__str__(self)


class VersionConflict(Exception):
    """A compare-and-swap ``put`` saw a version other than the one expected."""


class _HandoffPath:
    """Marker type of :data:`HANDOFF_PATH`."""

    def __repr__(self) -> str:
        return "HANDOFF_PATH"

    def _refuse(self, *_: object) -> Any:
        raise TypeError(
            "HANDOFF_PATH is a sentinel for handoff(kind).call(); it is not a path or a string"
        )

    __str__ = __format__ = __fspath__ = _refuse


#: The sentinel :meth:`Handoff.call` replaces with the kind's directory.
HANDOFF_PATH = _HandoffPath()


# ---------------------------------------------------------------------------
# Kinds
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Kind:
    """A registered machine-local kind.

    ``relpath`` is relative to the anchor: the cache root, or, for the
    ``config`` kind, the store root passed to :func:`read_config`. ``shape`` is
    ``"file"`` or ``"dir"``.
    """

    name: str
    private: bool
    relpath: str
    apis: frozenset[str]
    shape: Literal["file", "dir"] = "file"
    anchor: Literal[
        "cache", "root", "home", "xdg_config", "xdg_data", "xdg_state", "claude_config"
    ] = "cache"
    overridable: bool = False
    override_env: str | None = None
    create_mode: int | None = None

    @property
    def keyed(self) -> bool:
        """The relpath names ``{key}``: the accessor takes ``key=``."""
        return "{key}" in self.relpath


#: The accessors a kind may be registered for. Each accessor refuses a kind
#: that was not registered for it.
APIS: frozenset[str] = frozenset(
    {
        "state",
        "ledger",
        "log",
        "secret",
        "sqlite",
        "area",
        "handoff",
        "lock",
        "config",
        "text",
        "host_file",
        "host_file_read",
        "host_dir",
        "host_dir_read",
    }
)

_KINDS: dict[str, Kind] = {}
_STORE_LOCATIONS: list[Path] = []


def register_kind(
    name: str,
    *,
    private: bool,
    relpath: str,
    apis: Sequence[str],
    shape: Literal["file", "dir"] = "file",
    anchor: Literal[
        "cache", "root", "home", "xdg_config", "xdg_data", "xdg_state", "claude_config"
    ] = "cache",
    overridable: bool = False,
    override_env: str | None = None,
    create_mode: int | None = None,
) -> Kind:
    """Register a kind. Re-registering an identical kind is a no-op.

    *apis* names the accessors the kind may be used through (see :data:`APIS`).
    *overridable* lets the accessors take ``override=``, a full file path replacing the
    cache-relative location (file kinds, cache anchor only); *override_env* names an
    environment variable consulted when no explicit override is passed, and implies
    *overridable*. A relpath naming ``{key}`` in its last segment makes the accessor take
    ``key=``.

    *create_mode* (ledger-style append kinds only, and never a private kind) is the exact
    mode a NEW file is created with, independent of the umask; without it a new file is
    ``0o666`` before the umask. An existing file's mode is left alone.

    Two kinds under one anchor may not equal, contain or sit inside one another, with
    two exceptions, stated once here: a *file* kind may sit inside a *directory* kind
    that is registered for ``handoff`` and nothing else (a third-party callable owns that
    directory's content, and the file is a stamp the owner keeps there), and under a host
    anchor a directory kind may contain any other kind (a kind's own directory holds the
    files of the other kinds, and a settings directory holds its ``projects``). Equal
    relpaths are never allowed. An empty relpath is the anchor directory itself and is
    allowed only for a host directory kind.
    """
    if override_env is not None:
        overridable = True
        if not override_env or not override_env.replace("_", "").isalnum():
            raise KindError(f"kind {name!r}: override_env {override_env!r} is not a variable name")
    if overridable and (shape != "file" or anchor != "cache"):
        raise KindError(f"kind {name!r}: only cache file kinds may be overridable")
    if create_mode is not None and (
        private or shape != "file" or not 0 <= create_mode <= 0o777 or create_mode & 0o200 == 0
    ):
        raise KindError(
            f"kind {name!r}: create_mode must be an owner-writable mode on a public file kind"
        )
    if not name or not name.replace("_", "").isalnum():
        raise KindError(f"kind name {name!r} must be letters, digits and underscores")
    if shape not in ("file", "dir") or anchor not in _ANCHORS:
        raise KindError(f"kind {name!r}: shape/anchor not recognised (anchors: {sorted(_ANCHORS)})")
    host = anchor in HOST_ANCHORS
    if relpath == "" and host and shape == "dir":
        rel_parts: tuple[str, ...] = ()
    else:
        rel = Path(relpath)
        if not rel.parts or rel.is_absolute() or ".." in rel.parts or "\x00" in relpath:
            raise KindError(
                f"kind {name!r}: relpath {relpath!r} must be relative and stay inside its anchor "
                "(only a host directory kind may be empty, meaning the anchor itself)"
            )
        rel_parts = rel.parts
    if "{" in relpath or "}" in relpath:
        if (
            relpath.count("{key}") != 1
            or "{" in relpath.replace("{key}", "")
            or ("}" in relpath.replace("{key}", ""))
        ):
            raise KindError(f"kind {name!r}: relpath {relpath!r} may name only one {{key}}")
        if shape != "file" or "{key}" not in rel_parts[-1]:
            raise KindError(f"kind {name!r}: {{key}} belongs in the file name of a file kind")
    api_set = frozenset(apis)
    if not api_set or not api_set <= APIS:
        raise KindError(f"kind {name!r}: apis must be a non-empty subset of {sorted(APIS)}")
    new = Kind(
        name=name,
        private=private,
        relpath=relpath,
        apis=api_set,
        shape=shape,
        anchor=anchor,
        overridable=overridable,
        override_env=override_env,
        create_mode=create_mode,
    )
    existing = _KINDS.get(name)
    if existing is not None and existing != new:
        raise KindError(f"kind {name!r} is already registered differently")
    for other in _KINDS.values():
        if other.name == name or other.anchor != anchor:
            continue
        theirs = Path(other.relpath).parts
        n = min(len(theirs), len(rel_parts))
        if theirs[:n] != rel_parts[:n]:
            continue
        if len(theirs) < len(rel_parts) and _may_nest(other, new):
            continue
        if len(theirs) > len(rel_parts) and _may_nest(new, other):
            continue
        raise KindError(
            f"kind {name!r}: relpath {relpath!r} overlaps kind {other.name!r} "
            f"({other.relpath!r}); one kind may not equal, contain or sit inside another"
        )
    _KINDS[name] = new
    return new


def _may_nest(outer: Kind, inner: Kind) -> bool:
    """Whether *inner* may sit inside *outer* (see :func:`register_kind`)."""
    if outer.shape != "dir":
        return False
    if outer.anchor in HOST_ANCHORS:
        return True
    return inner.shape == "file" and outer.apis == frozenset({"handoff"})


def kind(name: str) -> Kind:
    """Return the registered kind *name*."""
    try:
        return _KINDS[name]
    except KeyError:
        raise UnknownKindError(f"no kind registered as {name!r}") from None


def kinds() -> dict[str, Kind]:
    """A copy of the registry, by name."""
    return dict(_KINDS)


# Kinds that resolve to today's cache paths (no file moves). Private flags follow
# the mode the writing code gives the file today.
register_kind(
    "audit_log",
    private=True,
    relpath="remote-audit.jsonl",
    apis=("ledger",),
    override_env="ATHENAEUM_SERVE_AUDIT_LOG",
)
register_kind("access_audit", private=True, relpath="access-audit.jsonl", apis=("ledger",))
# Closed segments, their manifest and compressed archives of the two access ledgers
# (athenaeum#4171). A ledger's active file keeps the path it has always had.
register_kind(
    "access_audit_segment",
    private=True,
    relpath="access-audit-segments/{key}.jsonl",
    apis=("ledger",),
)
register_kind(
    "access_audit_manifest", private=True, relpath="access-audit.manifest.json", apis=("state",)
)
register_kind(
    "access_audit_archive",
    private=True,
    relpath="access-audit-archive/{key}.jsonl.gz",
    apis=("ledger",),
)
register_kind("access_audit_lock", private=True, relpath="access-audit.lock", apis=("lock",))
register_kind(
    "access_decision_segment",
    private=True,
    relpath="access-decision-segments/{key}.jsonl",
    apis=("ledger",),
)
register_kind(
    "access_decision_manifest",
    private=True,
    relpath="access-decisions/{key}.manifest.json",
    apis=("state",),
)
register_kind(
    "access_decision_archive",
    private=True,
    relpath="access-decision-archive/{key}.jsonl.gz",
    apis=("ledger",),
)
register_kind(
    "access_ledger_archive_lock",
    private=True,
    relpath="access-ledger-archive.lock",
    apis=("lock",),
)
# The hash-chained access decision log (athenaeum#3291), one file per chain. A separate kind
# from ``access_audit``: the facade appends unchained rows there, and one unchained row would
# break the chain walk. Rows hold identifiers and vocabulary values, never content.
register_kind(
    "access_decision_log",
    private=True,
    relpath="access-decisions/{key}.jsonl",
    apis=("ledger",),
)
# The newest row's ``seq`` and hash per chain, so an edited or truncated tail is caught
# (athenaeum#3291). One small JSON value per chain.
register_kind(
    "access_decision_head",
    private=True,
    relpath="access-decisions/{key}.head.json",
    apis=("state",),
)
# Where appends last checked an unsealed chain to: one small JSON value per chain
# (athenaeum#4160). A hint that saves re-reading, never a trust anchor.
register_kind(
    "access_decision_cursor",
    private=True,
    relpath="access-decisions/{key}.cursor.json",
    apis=("state",),
)
# The bytes a repair took out of a torn decision log (athenaeum#4199), one file per
# repair, beside the log. They are no row of the chain.
register_kind(
    "access_decision_removed",
    private=True,
    relpath="access-decisions/{key}.removed",
    apis=("ledger",),
)
register_kind(
    "access_decision_lock", private=True, relpath="access-decisions.lock", apis=("lock",)
)
# Break-glass grants (athenaeum#3298): one JSON document of emergency read grants, kept in
# the cache dir outside every store. Holds principal ids, store names and times, never a
# reason; the reason text is a separate keyed value below.
register_kind(
    "access_break_glass", private=True, relpath="access-break-glass.json", apis=("state",)
)
# The reason text of one break-glass grant, keyed by its ``reason_ref``. The decision log
# carries the reference only (athenaeum#3298).
register_kind(
    "access_break_glass_reason",
    private=True,
    relpath="access-break-glass-reasons/{key}.json",
    apis=("state",),
)
# The cross-store question queue (athenaeum#3302): one JSON object per store pair, kept
# outside every store's index and recall. Holds opaque references to the two pages, never
# a value from either store.
register_kind(
    "access_xqueue", private=True, relpath="access-xqueue", shape="dir", apis=("area",)
)
# What screening each directory-view write would have done (athenaeum#3522). Private: a
# row names the object written (a page name is often a person's name), never a value.
register_kind(
    "view_privacy_audit", private=True, relpath="view-privacy-audit.jsonl", apis=("ledger",)
)
# Page writes held because they had a value nobody cleared (athenaeum#4002). Private: a row
# names the page by its uid or file name, the rule and a count, never a value.
register_kind(
    "privacy_holds", private=True, relpath="privacy-holds.jsonl", apis=("ledger",)
)
# What was held and on what grounds (athenaeum#4002), so that it is tried again only when
# those change. Private: a row names the page and has keyed hashes, never a value.
register_kind(
    "privacy_held", private=True, relpath="privacy-held.jsonl", apis=("ledger",)
)
# ``create_mode=0o644``: the old appenders (``store.append_line_durable``) created these
# ``0644``; a new file keeps exactly that, whatever the umask (file modes never loosen,
# epic Kromatic-Innovation/athenaeum#3221).
register_kind(
    "push_records",
    private=False,
    relpath="_push_records.jsonl",
    apis=("ledger",),
    create_mode=0o644,
)
register_kind(
    "push_references",
    private=False,
    relpath="_push_references.jsonl",
    apis=("ledger",),
    create_mode=0o644,
)
# ``overridable`` so the ``erasure.key_source.path`` an operator names is accepted
# (athenaeum#3477); the file is still private, and ``_locate`` still refuses a path
# inside a registered store location.
register_kind(
    "erasure_key",
    private=True,
    relpath="_erasure_hmac_key",
    apis=("secret",),
    overridable=True,
)
register_kind("config_env", private=True, relpath="config.env", apis=("secret",))
# The installation key (athenaeum#3290): an Ed25519 seed, created once by exclusive create.
# Deliberately NOT ``overridable`` and without ``override_env``: no configuration value may
# redirect which key an installation signs with.
register_kind("install_key", private=True, relpath="install-key", apis=("secret",))
# The key's rotation and revocation records. Public keys and signatures only, never a seed.
register_kind(
    "install_key_ledger", private=True, relpath="install-key-ledger.jsonl", apis=("ledger",)
)
# Serialises rotate / revoke; creation needs no lock (it is exclusive).
register_kind("install_key_lock", private=True, relpath="install-key.lock", apis=("lock",))
# First-seen writers of shared stores (athenaeum#3301): per store, each fingerprint's first
# sighting, its self-given label and who introduced it. Machine-local; never read as authority.
register_kind(
    "writers_first_seen", private=True, relpath="writers-first-seen.json", apis=("state",)
)
# Clone detection (athenaeum#3301): the digest first seen under each (store, fingerprint,
# writer_seq) and the "key in use in two places" flags. Digests and counters, no content.
register_kind(
    "writers_clone_ledger", private=True, relpath="writers-clone-ledger.jsonl", apis=("ledger",)
)
# Serialises the read-modify-write of the two kinds above.
register_kind("writers_lock", private=True, relpath="writers.lock", apis=("lock",))
register_kind(
    "auto_memory_manifest", private=False, relpath="auto-memory-manifest.json", apis=("state",)
)
# One-time access notices an install has already shown (athenaeum#3304): notice key ->
# the time it was shown. Holds no content.
register_kind("access_notices", private=True, relpath="access-notices.json", apis=("state",))
# Signing on write and checking on arrival in a separately held store (athenaeum#3300).
# The per-(installation, store) writer counter and its lock.
register_kind("access_writer_seq", private=True, relpath="access-writer-seq.json", apis=("state",))
register_kind(
    "access_writer_seq_lock", private=True, relpath="access-writer-seq.lock", apis=("lock",)
)
# What this install saw arrive: one envelope row per verdict. Machine-local; never in a store.
register_kind(
    "access_arrival_ledger", private=True, relpath="access-arrival.jsonl", apis=("ledger",)
)
# Signed cores retained under ``access.arrival.raw_retention: keep-signed-cores``.
register_kind(
    "access_arrival_cores", private=True, relpath="access-arrival-cores.jsonl", apis=("ledger",)
)
register_kind("access_arrival_lock", private=True, relpath="access-arrival.lock", apis=("lock",))
# The store declaration this install trusts (a pin per surface) and the versions that
# arrived by sync, by digest.
register_kind(
    "access_declaration_pins", private=True, relpath="access-declaration-pins.json", apis=("state",)
)
register_kind(
    "access_declaration_arrivals",
    private=True,
    relpath="access-declaration-arrivals.jsonl",
    apis=("ledger",),
)
register_kind("wiki_index", private=False, relpath="wiki-index.db", apis=("sqlite",))
register_kind(
    "wiki_dedupe_embeddings",
    private=False,
    relpath="wiki-dedupe-embeddings.sqlite",
    apis=("sqlite",),
)
# Vectors of page names, keyed by hash (athenaeum#4190). Private: derived from names.
register_kind("name_embeddings", private=True, relpath="name-embeddings.sqlite", apis=("sqlite",))
register_kind("wiki_vectors", private=False, relpath="wiki-vectors", shape="dir", apis=("handoff",))
register_kind(
    "contact_index", private=True, relpath="contact-index", shape="dir", apis=("area", "handoff")
)
register_kind(
    "entity_index", private=True, relpath="entity-index", shape="dir", apis=("area", "handoff")
)
register_kind("fts5_build_lock", private=True, relpath=".fts5-build.lock", apis=("lock",))
register_kind("vector_write_lock", private=True, relpath=".vector-write.lock", apis=("lock",))
register_kind("config", private=False, relpath="athenaeum.yaml", anchor="root", apis=("config",))

# The remaining machine-local cache files (athenaeum#3445). Private flag = the mode
# the writing code gives the file today (none narrows it; they take the umask),
# except ``witness_hook_errors``, which may carry prompt fragments and so is private
# from here on. Ledgers are JSON-lines appends, states are one JSON document.
#
# Deliberately NOT kinds, with the reason (a test pins this list against a scan of
# the source, so a new unregistered cache file fails):
# - cli_tool_bridge socket: an AF_UNIX socket made inside a private ``mkdtemp``
#   directory (``0700``, socket ``0600``), never under the cache root. It is served by
#   :meth:`TempArea.listen_unix` (athenaeum#3518), so it needs no kind.
# - ``replay.jsonl`` (spend backtest) and the provider ``tools.json`` / ``mcp.json``:
#   files in a ``tempfile`` directory, which :func:`temp` already covers.
# - Store-side files (``registry.json``, ``registry-body-emails.json``,
#   ``compiled-exempt.json``, ``athenaeum-sync.lock`` and every ``_``-prefixed
#   ledger that the registry marks as store content): they live in the store, which the
#   facade owns. The ledgers that still sit in the cache until athenaeum#3227 moves them
#   are registered below as interim cache kinds.
# - the ``push_used_scoring`` reports and ``_asof`` outputs: derived output with no
#   JSON or ledger shape yet.
# The per-installation screened ledger of raw intake (athenaeum#3239): one
# ``<digest>.json`` per knowledge root, at the path it has always had.
register_kind("raw_screened", private=True, relpath="raw-screened", shape="dir", apis=("area",))
# Which card each note still waiting in raw/ has (athenaeum#4490): one
# ``<digest of its full path>.json``. No text of a note but its own questions.
register_kind("note_cards", private=True, relpath="note-cards", shape="dir", apis=("area",))
# Held around "is this batch already in the spend ledger?" plus the append
# (athenaeum#4188); it sits beside whichever ledger file is in use.
register_kind(
    "spend_ledger_lock",
    private=False,
    relpath="spend.jsonl.lock",
    apis=("lock",),
    overridable=True,
)
register_kind(
    "spend_ledger",
    private=False,
    relpath="spend.jsonl",
    apis=("ledger",),
    overridable=True,
    override_env="ATHENAEUM_SPEND_LEDGER",
    create_mode=0o644,
)
register_kind(
    "batch_reservations", private=False, relpath="batch_reservations.jsonl", apis=("ledger",)
)
register_kind("batch_reconcile", private=False, relpath="batch_reconcile.jsonl", apis=("ledger",))
register_kind(
    "run_summary",
    private=False,
    relpath="run_summary.jsonl",
    apis=("ledger",),
    overridable=True,
)
# Private: its writer (``atomic_write_text``) creates the file ``0600`` today.
register_kind("hook_degradation", private=True, relpath="hook_degradation.jsonl", apis=("ledger",))
register_kind(
    "witness_hook_errors", private=True, relpath="witness_hook_errors.jsonl", apis=("ledger",)
)
#: The closed set of ``step`` values in a ``witness_hook_errors`` line (athenaeum#4357):
#: the part of the witness hook that failed. The writer and the readout both check it.
WITNESS_HOOK_STEPS: tuple[str, ...] = (
    "load-config",
    "import",
    "record-turn",
    "periodic-anchor",
    "session-close",
    "session-anchor",
)
_STATE_KINDS: tuple[tuple[str, str], ...] = (
    ("decision_notify_state", "decision-notify-state.json"),
    ("zero_yield_state", "zero_yield_state.json"),
    ("recovery_yield_state", "recovery_yield_state.json"),
    ("full_compile_stamp", "full-compile-stamp.json"),
    ("ingest_manifest", "ingest-manifest.json"),
    ("reasoning_trigger_stamp", "reasoning-trigger-stamp.json"),
    ("answer_pass_stamp", "answer-pass-stamp.json"),
    ("fts5_manifest", "fts5-manifest.json"),
    ("vector_manifest", "vector-manifest.json"),
    # Standing vector failures (athenaeum#2204 hook status): event, class, time.
    ("vector_failures", "vector-failures.json"),
    ("spend_limit_notice", "spend-limit-notice.json"),
    # An unfinished signal-mining pass, so the next run resumes it.
    ("signal_mining_progress", "signal-mining-progress.json"),
    ("store_access_evidence", "store_access_evidence.json"),
    # Per-note content-class answers for auto-memory intake (athenaeum#3560).
    ("relevance_class_cache", "relevance_class_cache.json"),
    # Wiki-dedup comparisons that gave no verdict, one record per pair (athenaeum#4226).
    ("failed_comparisons", "failed-comparisons.json"),
)
# Private: the requests of a batch that is under way hold the text of its notes (athenaeum#3174).
register_kind("pending_batches", private=True, relpath="pending_batches.json", apis=("state",))
# Private: what a privacy decision needs of each raw file, by file name, beside the search
# index (athenaeum#4526).
register_kind("raw_labels", private=True, relpath="raw-labels.json", apis=("state",))
# Counts from the last walk of the wiki pages, one small file per knowledge root
# (athenaeum#4255): no page name, so nothing to erase with a page.
register_kind("status_corpus", private=True, relpath="status-corpus-{key}.json", apis=("state",))
# The most files each folder of a store has held (athenaeum#4304), one file per
# knowledge root: folder paths and counts, and for raw/ and the intake folders a short
# digest of each file name there or missing, with times (athenaeum#4412). No file name.
register_kind("place_counts", private=True, relpath="place-counts-{key}.json", apis=("state",))
# When each private record was first found with nothing pointing to it (athenaeum#4516),
# one file per knowledge root: record ids, times and folder paths. No value.
register_kind(
    "unused_records", private=True, relpath="unused-records-{key}.json", apis=("state",)
)
# The body-address index (athenaeum#3477): a hash of every address in a wiki page
# body, recomputed by ``athenaeum registry`` on each machine, so a private cache file.
# athenaeum#4046: one file per knowledge root; ``{key}`` is a hash of the root's wiki path.
register_kind(
    "body_email_index", private=True, relpath="registry-body-emails-{key}.json", apis=("state",)
)
# The one file every root shared before. Only its presence is read; ``athenaeum registry``
# empties it, so it stops naming people since removed.
register_kind(
    "body_email_index_unkeyed",
    private=True,
    relpath="registry-body-emails.json",
    apis=("state",),
)
# When a tick last failed to save a root's body-address index, so it waits a day.
register_kind(
    "body_email_index_retry",
    private=True,
    relpath="registry-body-emails-{key}.retry.json",
    apis=("state",),
)
# Private: its writer (``atomic_write_text``) created the file ``0600`` (athenaeum#3253).
register_kind(
    "import_memory_state", private=True, relpath="import_memory_state.json", apis=("state",)
)
# Private: its writer (``atomic_write_text`` via mkstemp) created the file ``0600``, and
# file modes never loosen (Kromatic-Innovation/athenaeum#3579,
# epic Kromatic-Innovation/athenaeum#3221).
register_kind(
    "repair_debt_counters", private=True, relpath="repair_debt_counters.json", apis=("state",)
)
# Private: its writer (``atomic_write_text`` via mkstemp) created the file ``0600``, and
# file modes never loosen (Kromatic-Innovation/athenaeum#3262,
# epic Kromatic-Innovation/athenaeum#3221).
register_kind(
    "full_rebuild_marker", private=True, relpath="full-rebuild-required.json", apis=("state",)
)
register_kind(
    "index_refresh_owed", private=True, relpath="index-refresh-owed.json", apis=("state",)
)
# Private: its writer (``push_state`` via ``atomic_write_text``/mkstemp) created the file
# ``0600``, and file modes never loosen (Kromatic-Innovation/athenaeum#3264,
# epic Kromatic-Innovation/athenaeum#3221).
register_kind(
    "push_failure_state", private=True, relpath="push_failure_state.json", apis=("state",)
)
for _name, _relpath in _STATE_KINDS:
    register_kind(_name, private=False, relpath=_relpath, apis=("state",))
del _name, _relpath

# Kinds added by athenaeum#3518. Each relpath is read off the code that writes the file
# (the issue's table was corrected where it disagreed: see the PR description). Private
# flag = the mode the writer gives the file today.
#
# Text files.
register_kind("kill_switch", private=False, relpath="disabled", apis=("text",))
register_kind("stopwords_cache", private=False, relpath="stopwords.txt", apis=("text",))
# The Claude Code rebuild worker (athenaeum#3361, ``claude_code_lifecycle``). The names
# are the ones a deployment's shell hook used, so a monitor of ``rebuild.stamp`` keeps
# working when the deployment switches to the entry point.
register_kind("rebuild_log", private=False, relpath="rebuild.log", apis=("text",))
register_kind("rebuild_log_previous", private=False, relpath="rebuild.log.1", apis=("text",))
register_kind("rebuild_stamp", private=False, relpath="rebuild.stamp", apis=("text",))
register_kind("rebuild_lock", private=False, relpath="rebuild.lock", shape="dir", apis=("area",))
register_kind("context_seen", private=False, relpath="context-seen-{key}.txt", apis=("text",))
# A stamp inside the vector directory that ``wiki_vectors`` hands to a third-party callable.
register_kind(
    "wiki_vectors_generation", private=False, relpath="wiki-vectors/.generation", apis=("text",)
)
# The operator's quiesce sentinel, beside the store's run lock (the one root kind besides
# ``config``; see :data:`_STORE_RESIDENT`).
register_kind(
    "quiesce_marker", private=False, relpath=".athenaeum-quiesce", anchor="root", apis=("text",)
)
# The operator's authority manifest, a hand-edited sibling of ``athenaeum.yaml`` at the
# store root (the third root kind; see :data:`_STORE_RESIDENT`, athenaeum#3697).
register_kind(
    "authority_manifest",
    private=False,
    relpath="authority-manifest.yaml",
    anchor="root",
    apis=("text",),
)
# Ledgers.
_LEDGER_KINDS: tuple[tuple[str, str, bool], ...] = (
    # Private, though the writers create these with the umask today: the registry rows hold
    # personal data (athenaeum#3477), and a row that does must name a private kind.
    ("topics_trace", "_last_turn_topics.jsonl", True),
    ("pii_hazard_shadow", "pii_hazard_shadow/{key}.jsonl", True),
    ("store_intake_dispatch", "_store_intake_dispatch.jsonl", False),
    ("subject_population_reports", "1944/subject-population-{key}.jsonl", False),
)
for _name, _relpath, _private in _LEDGER_KINDS:
    register_kind(_name, private=_private, relpath=_relpath, apis=("ledger",))
del _name, _relpath, _private
# Where a ledger that moved into the store sat in the cache before its move
# (athenaeum#3227). Only ``athenaeum storage migrate`` reaches these: it reads the old
# file, appends what the store lacks, then deletes it. No writer uses them.
_LEGACY_LEDGER_KINDS: tuple[tuple[str, str], ...] = (
    ("legacy_raise_ledger", "_raise_ledger.jsonl"),
    ("legacy_raise_acceptance_ledger", "_raise_acceptance.jsonl"),
    ("legacy_decay_sweep_records", "_decay_sweep_records.jsonl"),
    ("legacy_adapter_provenance", "_adapter_provenance_records.jsonl"),
    ("legacy_redaction_ledger", "_redaction_ledger.jsonl"),
    ("legacy_drop_ledger", "_drops.jsonl"),
)
for _name, _relpath in _LEGACY_LEDGER_KINDS:
    register_kind(_name, private=False, relpath=_relpath, apis=("text",))
del _name, _relpath
# Directories of named objects.
register_kind(
    "hook_notice_shown", private=False, relpath="hook_notice_shown", shape="dir", apis=("area",)
)
# Where the drop quarantine sat before it moved into the store (athenaeum#3661); only
# ``athenaeum storage migrate`` reaches it. Private (athenaeum#3518 review): it holds a
# dropped raw file's bytes verbatim, which can carry private data. Fail closed: 0600
# files, 0700 directories.
register_kind(
    "legacy_drop_quarantine",
    private=True,
    relpath="drop-quarantine",
    shape="dir",
    apis=("area",),
)
register_kind(
    "live_session_markers",
    private=True,
    relpath="live-session-markers",
    shape="dir",
    apis=("area",),
)
register_kind("storage_moves", private=True, relpath="storage_moves", shape="dir", apis=("area",))
# The shared rolling undo area (athenaeum#3617): copies kept so a delete or merge can be
# reversed within the one undo window; private, never inside a store, purged by age.
register_kind("undo_area", private=True, relpath="undo", shape="dir", apis=("area",))
# Files under the home directory (schedule.py) and the operator's notify config.
register_kind(
    "schedule_launchd_plist",
    private=True,
    relpath="Library/LaunchAgents/com.athenaeum.run.plist",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_launchd_log",
    private=False,
    relpath="Library/Logs/athenaeum-run.log",
    anchor="home",
    apis=("host_file",),
)
# The writer hard-codes ``~/.config`` and ``~/.local/state`` and ignores XDG_CONFIG_HOME
# and XDG_STATE_HOME, so these sit at the ``home`` anchor, not an XDG one (the code wins).
register_kind(
    "schedule_systemd_service",
    private=True,
    relpath=".config/systemd/user/athenaeum-run.service",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_systemd_timer",
    private=False,
    relpath=".config/systemd/user/athenaeum-run.timer",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_systemd_stamp",
    private=False,
    relpath="systemd/timers/stamp-athenaeum-run.timer",
    anchor="xdg_data",
    apis=("host_file",),
)
register_kind(
    "schedule_state_dir",
    private=False,
    relpath=".local/state/athenaeum",
    shape="dir",
    anchor="home",
    apis=("host_dir",),
)
register_kind(
    "schedule_run_log",
    private=False,
    relpath=".local/state/athenaeum/schedule-run.log",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_no_prior_crontab",
    private=False,
    relpath=".local/state/athenaeum/schedule-no-prior-crontab",
    anchor="home",
    apis=("host_file",),
)
# The periodic `ingest --if-triggered` unit (athenaeum#4163). The unit's name is the
# operator's choice, so these kinds are keyed by it.
register_kind(
    "schedule_interval_launchd_plist",
    private=True,
    relpath="Library/LaunchAgents/{key}.plist",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_interval_launchd_log",
    private=False,
    relpath="Library/Logs/athenaeum-ingest.log",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_interval_systemd_service",
    private=True,
    relpath=".config/systemd/user/{key}.service",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_interval_systemd_timer",
    private=False,
    relpath=".config/systemd/user/{key}.timer",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_interval_log",
    private=False,
    relpath=".local/state/athenaeum/schedule-interval.log",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "schedule_interval_record",
    private=False,
    relpath=".local/state/athenaeum/schedule-interval.json",
    anchor="home",
    apis=("host_file",),
)
register_kind(
    "notify_config",
    private=False,
    relpath="athenaeum/notify.yaml",
    anchor="xdg_config",
    apis=("host_file_read",),
)
# The user's own service-unit folders, read only: `doctor` looks for a unit that starts
# athenaeum with a flag the command line no longer takes.
register_kind(
    "service_units_launchd",
    private=False,
    relpath="Library/LaunchAgents",
    shape="dir",
    anchor="home",
    apis=("host_dir_read",),
)
register_kind(
    "service_units_systemd",
    private=False,
    relpath=".config/systemd/user",
    shape="dir",
    anchor="home",
    apis=("host_dir_read",),
)
# The Claude Code tree, read only.
register_kind(
    "claude_projects",
    private=False,
    relpath="projects",
    shape="dir",
    anchor="claude_config",
    apis=("host_dir_read",),
)
register_kind(
    "claude_settings",
    private=False,
    relpath="",
    shape="dir",
    anchor="claude_config",
    apis=("host_dir_read",),
)


def _unregister_kind(name: str) -> None:
    """Remove a registered kind (tests only)."""
    _KINDS.pop(name, None)


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def cache_root(cache_dir: Path | str | None = None) -> Path:
    """The cache root: ``argument > ATHENAEUM_CACHE_DIR env > ~/.cache/athenaeum``.

    Reproduces ``athenaeum.config_core.resolve_cache_dir`` exactly (``~`` expanded,
    not resolved). An empty env value counts as unset.
    """
    if cache_dir is not None:
        return Path(cache_dir).expanduser()
    env = os.environ.get(_CACHE_ENV)
    if env:
        return Path(env).expanduser()
    return (Path("~/.cache") / "athenaeum").expanduser()


def register_store_location(path: Path | str) -> None:
    """Declare *path* a store location: no non-config kind may resolve inside it."""
    # Not resolved: containment is decided by identity (paths.is_within_path) every
    # time a location is checked, so a spelling, a symlink or a case alias of it is
    # the same store without comparing any string.
    p = Path(path).expanduser().absolute()
    if p not in _STORE_LOCATIONS:
        _STORE_LOCATIONS.append(p)


def store_locations() -> tuple[Path, ...]:
    """The declared store locations."""
    return tuple(_STORE_LOCATIONS)


def _reset_store_locations() -> None:
    """Forget every declared store location (tests only)."""
    _STORE_LOCATIONS.clear()


def _refuse_in_store(label: str, path: Path) -> None:
    """Refuse when *path* resolves inside a declared store location.

    Called when an accessor is built and again on every write, against the store
    locations declared *now*, so a store registered later is still enforced.
    """
    for store in _STORE_LOCATIONS:
        try:
            inside = paths.is_within_path(path, store)
        except paths.PathRefused:
            # A path the kernel cannot resolve is not provably outside. This holds
            # whether or not the store directory exists yet.
            inside = True
        if inside:
            raise _store_refusal(label)


def in_store_location(path: Path | str) -> bool:
    """Whether *path* is inside a declared store location, as :func:`_refuse_in_store` decides.

    A caller with an operator-named path uses it to pick the writer: a path inside a store
    goes through that store's view, any other through :func:`export`.
    """
    try:
        _refuse_in_store("path", Path(path))
    except LocalRefusal:
        return True
    return False


def is_within(path: Path | str, root: Path | str) -> bool:
    """Whether *path* is *root* or something inside it, decided by file identity.

    Symlinks and ``..`` are resolved the way a write to *path* would resolve them,
    and a case alias on a case-insensitive volume is the same directory; no
    spelling of either path is compared (:func:`athenaeum.storage.paths.is_within_path`).
    *root* need not exist yet, and neither need the tail of *path*.

    Raises :class:`LocalRefusal` for a path the kernel cannot resolve (a symlink
    loop, ``..`` through a missing directory): it is not provably outside *root*,
    so the caller picks the side to fail on rather than this predicate guessing.
    """
    try:
        return paths.is_within_path(path, root)
    except paths.PathRefused as exc:
        raise LocalRefusal(f"cannot decide whether {path} is inside {root}: {exc}") from exc


def subfolder_of(path: Path | str, root: Path | str) -> str | None:
    """The POSIX folder of *path* under *root*, or ``None`` when it is not strictly inside.

    Decided by file identity, as :func:`is_within` decides (symlinks and ``..``
    followed, a case alias is the same directory). ``None`` too for *root* itself and
    for a path the kernel cannot resolve.
    """
    try:
        names = paths.names_within(path, [root])[0]
    except (paths.PathRefused, OSError):
        return None
    return "/".join(names) if names else None


def within_folder(path: Path | str, root: Path | str, folder: str | None) -> bool:
    """Whether *path* is in *folder* of *root*; every path is when *folder* is ``None``."""
    return folder is None or is_within(path, Path(root) / folder)


def _store_refusal(label: str) -> LocalRefusal:
    return LocalRefusal(
        f"{label} would live inside a store location; machine-local kinds "
        "may not share a directory with store content"
    )


def _refuse_dir_in_store(label: str, dir_fd: int) -> None:
    """:func:`_refuse_in_store` for a directory already open: the one a write will use."""
    above: list[tuple[int, int]] = []  # the way up, walked once for all of them (athenaeum#4592)
    for store in _STORE_LOCATIONS:
        try:
            store_fd = os.open(store, _DIR_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            continue  # a store that does not exist holds nothing yet
        try:
            above = above or paths.ancestor_ids(dir_fd)
            inside = paths.identity(store_fd) in above
        finally:
            os.close(store_fd)
        if inside:
            raise _store_refusal(label)


def read_store_declaration(surface_root: Path | str, relpath: str) -> str | None:
    """The text of the store declaration at ``<surface_root>/<relpath>``, or ``None`` if absent.

    The ungated reader the authorizer's own rights lookup needs (athenaeum#3269): it
    opens the file directly, so it never passes through the directory view's gate
    and writes no access-audit row. Only
    :func:`athenaeum.store_access.load_store_declaration` calls it
    (``tests/storage/test_declaration_reader.py`` pins that); every other reader of
    store content goes through ``storage.dir_view`` or the facade. A dangling symlink
    counts as present, so reading it raises. Raises :class:`OSError` or
    :class:`UnicodeDecodeError` when the file cannot be read or decoded.
    """
    parts = PurePosixPath(relpath).parts
    try:
        fd = os.open(surface_root, _DIR_FLAGS)  # the configured root itself is followed
    except (FileNotFoundError, NotADirectoryError):
        return None  # no root, so no declaration
    try:
        for index, name in enumerate(parts):
            if not _exact_entry(fd, name):
                return None
            last = index == len(parts) - 1
            flags = os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC | (0 if last else os.O_DIRECTORY)
            try:
                child = os.open(name, flags, dir_fd=fd)  # a link at any step is refused (ELOOP)
            except FileNotFoundError:
                return None  # went away between the listing and the open
            os.close(fd)
            fd = child
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, f"{relpath} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read().decode("utf-8")
    finally:
        os.close(fd)


def _fold_name(name: str) -> str:
    """*name* as a case- and normalisation-folding volume could see it."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFD", name).casefold()).casefold()


def _exact_entry(dir_fd: int, name: str) -> bool:
    """Whether *dir_fd* holds an entry spelt byte for byte *name*; ``False`` when it holds none.

    Raises :class:`OSError` when the directory holds an entry that a volume could read as
    *name* without being it (another case, another normalisation form, a Unicode case
    alias): such an entry is a different file on git's side and the same one on disk.
    """
    wanted = _fold_name(name)
    near = [entry for entry in os.listdir(dir_fd) if _fold_name(entry) == wanted]
    if not near:
        return False
    if near != [name]:
        raise OSError(errno.EINVAL, f"{name!r} is ambiguous here: {sorted(near)!r}")
    return True


def _open_parent(path: Path) -> int:
    """The parent directory of *path*, opened the way the kernel resolves it (links followed)."""
    return os.open(path.parent, _DIR_FLAGS)


def _open_checked(path: Path, flags: int, mode: int, *, guard: str | None) -> int:
    """Open *path*, judging containment on the very directory the open then uses.

    The parent is opened once; a symlinked leaf is chased to the directory that really
    holds the file, that directory is checked against the store locations by identity
    (``guard`` names the kind; only the config kind, which lives in a store, passes
    ``None``), and the file is opened in it with ``O_NOFOLLOW``. Nothing is resolved a
    second time: a leaf swapped for a symlink after the chase is refused, not followed.
    """
    parent_fd = _open_parent(path)
    try:
        try:
            dir_fd, name, owned = paths.chase_leaf(parent_fd, path.name)
        except paths.PathRefused as exc:
            raise LocalRefusal(f"{path}: {exc}") from exc
        try:
            if guard is not None:
                _refuse_dir_in_store(guard, dir_fd)
            try:
                return paths.open_at(name, flags | os.O_NOFOLLOW | _CLOEXEC, mode, dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LocalRefusal(f"{path}: became a symlink while being opened") from exc
                raise
        finally:
            if owned:
                os.close(dir_fd)
    finally:
        os.close(parent_fd)


def _refuse_hardlink(fd: int, path: Path | str) -> None:
    """Close *fd* and refuse when its file has another name (``st_nlink`` above one).

    Identity containment judges the directory a file sits in; a hardlink to a file
    outside the store has the same inode and would be written through, so an append
    refuses it rather than trusting the one name it was reached by.
    """
    if os.fstat(fd).st_nlink > 1:
        os.close(fd)
        raise LocalRefusal(f"{path}: has more than one hard link; not appending through it")


def _override_path(k: Kind, override: Path | str | None) -> Path | None:
    """The operator override for *k*: explicit argument, else its env var, else ``None``."""
    if override is not None and not k.overridable:
        raise KindError(f"kind {k.name!r} is not overridable")
    for candidate in (override, os.environ.get(k.override_env) if k.override_env else None):
        if candidate is not None and str(candidate).strip():
            # Collapse ``..`` so a path that starts inside the cache root and climbs out
            # of it is anchored where it really is, not tightened above it. Only when the
            # kernel agrees the collapse is the same place: ``a/link/..`` is refused, never
            # collapsed to ``a`` (the check and the writer once disagreed on it).
            try:
                return Path(paths.physical_normalize(Path(candidate).expanduser()))
            except paths.PathRefused as exc:
                raise KindError(f"kind {k.name!r}: override {candidate!s}: {exc}") from exc
    return None


def _check_key(k: Kind, key: str | None) -> str:
    """The kind's relpath with its ``{key}`` filled in (or unchanged for an unkeyed kind)."""
    if not k.keyed:
        if key is not None:
            raise KindError(f"kind {k.name!r} takes no key")
        return k.relpath
    if key is None:
        raise KindError(f"kind {k.name!r} is keyed: pass key=")
    if (
        not isinstance(key, str)
        or not 1 <= len(key) <= 128
        or key.startswith(".")
        or not set(key) <= _KEY_CHARS
    ):
        raise KindError(
            f"kind {k.name!r}: key {key!r} must be 1-128 characters of [A-Za-z0-9._-] "
            "and may not start with a dot"
        )
    return k.relpath.replace("{key}", key)


def _locate(
    k: Kind,
    cache_dir: Path | str | None = None,
    root: Path | str | None = None,
    override: Path | str | None = None,
    key: str | None = None,
) -> Path:
    relpath = _check_key(k, key)
    if k.anchor == "root":
        if root is None:
            raise KindError(f"kind {k.name!r} is addressed through its store root, not the cache")
        path = Path(root).expanduser() / relpath
    elif k.anchor in HOST_ANCHORS:
        raise KindError(f"kind {k.name!r} is a host kind; use host_file or host_dir")
    else:
        path = _override_path(k, override) or cache_root(cache_dir) / relpath
    if k.name not in _STORE_RESIDENT:
        _refuse_in_store(f"kind {k.name!r}", path)
    return path


def kind_path(name: str, *, cache_dir: Path | str | None = None) -> tuple[Path, bool]:
    """Where the cache kind *name* is, and whether it is a folder; nothing is made or read.

    For a caller inside the storage package that reads every byte of a kind, such as the
    search for a record id (athenaeum#4516).
    """
    k = kind(name)
    return _locate(k, cache_dir), k.shape == "dir"


def _host_base(anchor: str, home: Path | str | None) -> Path:
    """The directory a host anchor names. With *home* given, the environment is ignored."""
    explicit = home is not None
    base = Path(home).expanduser() if home is not None else Path.home()
    if anchor == "home":
        return base
    if anchor == "claude_config":
        # ``CLAUDE_CONFIG_DIR`` is used as given when it is set and non-empty, exactly as
        # ``transcript_verify.default_projects_root`` reads it.
        value = None if explicit else os.environ.get("CLAUDE_CONFIG_DIR")
        return Path(value) if value else base / ".claude"
    variable, fallback = {
        "xdg_config": ("XDG_CONFIG_HOME", ".config"),
        "xdg_data": ("XDG_DATA_HOME", ".local/share"),
        "xdg_state": ("XDG_STATE_HOME", ".local/state"),
    }[anchor]
    value = None if explicit else os.environ.get(variable, "")
    if value and Path(value).is_absolute():
        return Path(value)
    return base / fallback


def _host_location(
    k: Kind,
    *,
    home: Path | str | None = None,
    root: Path | str | None = None,
    key: str | None = None,
) -> Path:
    """Where the host kind *k* is. *root* (a read-only directory kind only) replaces it."""
    if root is not None:
        return Path(root).expanduser()
    base = _host_base(k.anchor, home)
    relpath = _check_key(k, key)
    return base / relpath if relpath else base


def _anchor(k: Kind, path: Path, cache_dir: Path | str | None) -> Path:
    """The directory below which :func:`_ensure_dir` may create levels: the cache
    root, or, for an override path the operator named, that file's own parent.

    Whether *path* is under the cache root is decided by file identity, not by
    comparing spellings (athenaeum#3513). A path the kernel cannot resolve takes the
    narrower anchor, its own parent: nothing above the file is ever created for it.
    So does one the check cannot examine (an ancestor it may not search raises
    ``PermissionError``): the narrower anchor fails toward creating less.
    """
    if not k.overridable:
        return cache_root(cache_dir)
    try:
        inside = is_within(path, cache_root(cache_dir))
    except (LocalRefusal, OSError):
        inside = False
    return cache_root(cache_dir) if inside else path.parent


def _need(
    name: str,
    api: str,
    *,
    shape: str,
    private: bool | None = None,
    what: str,
    anchors: tuple[str, ...] = ("cache",),
) -> Kind:
    k = kind(name)
    if api not in k.apis:
        raise KindError(f"kind {name!r} is not registered for {api}; it allows {sorted(k.apis)}")
    if k.anchor not in anchors:
        raise KindError(f"kind {name!r} is not a cache kind; {what} cannot use it")
    if k.shape != shape:
        raise KindError(f"kind {name!r} is a {k.shape} kind; {what} needs a {shape} kind")
    if private is True and not k.private:
        raise KindError(f"kind {name!r} is not private; {what} requires a private kind")
    return k


# ---------------------------------------------------------------------------
# File mechanics
# ---------------------------------------------------------------------------


def _file_mode(private: bool) -> int:
    return _PRIVATE_FILE_MODE if private else 0o666


def _ensure_dir(directory: Path, *, private: bool, root: Path) -> None:
    """Create *directory*. A private one, and every level between it and *root*,
    is ``0700``. *root* itself is created ``0700`` only when absent and is never
    tightened when it exists: it is shared with non-private kinds."""
    mode = _PRIVATE_DIR_MODE if private else 0o777
    if not root.is_dir():
        root.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    levels: list[Path] = []
    here = directory
    # Walk up by file identity: a case alias or a symlinked spelling of *root* ends the
    # walk at *root* itself, which is never listed (so never tightened). A path the
    # kernel cannot resolve raises LocalRefusal (athenaeum#3513).
    while here.parent != here and is_within(here, root) and not is_within(root, here):
        levels.append(here)
        here = here.parent
    for level in reversed(levels):
        if not level.is_dir():
            level.mkdir(mode=mode, exist_ok=True)
        if private and not level.is_symlink():
            # Never tighten through a link: the far side is not this kind's directory.
            os.chmod(level, _PRIVATE_DIR_MODE)


def _prepare_file(k: Kind, path: Path, anchor: Path) -> None:
    """Every write path starts here: refuse a store location, then make the directories."""
    _guard(k, path)
    _ensure_dir(path.parent, private=k.private, root=anchor)


def _guard_label(k: Kind) -> str | None:
    """The store-location label of *k*, ``None`` for the config kind (it may live in a store)."""
    return None if k.name in _STORE_RESIDENT else f"kind {k.name!r}"


def _guard(k: Kind, path: Path) -> None:
    if k.name not in _STORE_RESIDENT:
        _refuse_in_store(f"kind {k.name!r}", path)


def _write_atomic(
    path: Path, data: bytes, *, private: bool, guard: str | None, exclusive: bool = False
) -> None:
    """Replace *path* atomically. A private file is ``0600``. A non-private file
    keeps the mode it already has (as ``filestore`` does); a new one takes the umask.

    *guard* is required: it names the kind for the store-location check made on the
    very directory the write then uses. Only a store-resident kind (:data:`_STORE_RESIDENT`)
    and the store's settings record pass ``None``.
    With *exclusive* the file is created only if the name is free
    (hard-linked into place) and :class:`VersionConflict` is raised when it is not."""
    parent_fd = _open_parent(path)
    try:
        if guard is not None:
            _refuse_dir_in_store(guard, parent_fd)
        _write_atomic_at(
            parent_fd, path.name, data, private=private, exclusive=exclusive, shown=path
        )
    finally:
        os.close(parent_fd)


#: ``os.link`` failures meaning "this filesystem has no hard links" (not "name taken").
_NO_HARDLINK_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.EMLINK})


def _create_in_place(parent_fd: int, name: str, data: bytes, *, private: bool, shown: Path) -> None:
    """Exclusive-create fallback for filesystems without hard links.

    ``O_CREAT|O_EXCL`` still picks one winner, but the name appears before the content is
    written, so a concurrent reader can see a short file; readers that care retry.
    """
    try:
        fd = paths.open_at(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
            _file_mode(private),
            parent_fd,
        )
    except FileExistsError:
        raise VersionConflict(f"{shown} already exists") from None
    try:
        with os.fdopen(fd, "wb") as fh:
            if private:
                os.fchmod(fh.fileno(), _PRIVATE_FILE_MODE)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise


def _write_atomic_at(
    parent_fd: int,
    name: str,
    data: bytes,
    *,
    private: bool,
    exclusive: bool,
    shown: Path,
) -> None:
    """Like :func:`_write_atomic`, into the directory open (and already checked) as *parent_fd*."""
    keep: int | None = None
    if not private:
        try:
            keep = stat.S_IMODE(os.stat(name, dir_fd=parent_fd).st_mode)
        except FileNotFoundError:
            pass
    tmp = f".{name}.{os.getpid()}.{uuid.uuid4().hex}"
    fd = paths.open_at(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC,
        _file_mode(private),
        parent_fd,
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            if private:
                os.fchmod(fh.fileno(), _PRIVATE_FILE_MODE)
            elif keep is not None:
                os.fchmod(fh.fileno(), keep)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if exclusive:
            try:
                os.link(tmp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except FileExistsError:
                raise VersionConflict(f"{shown} already exists") from None
            except OSError as exc:
                if exc.errno not in _NO_HARDLINK_ERRNOS:
                    raise
                _create_in_place(parent_fd, name, data, private=private, shown=shown)
            os.unlink(tmp, dir_fd=parent_fd)
        else:
            os.replace(tmp, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=parent_fd)
        except FileNotFoundError:
            pass
        raise


def _check_name(name: str) -> str:
    if not name or name.startswith(".") or "/" in name or "\\" in name or "\x00" in name:
        raise KindError(
            f"object name {name!r} must be a plain name: no path parts, no leading dot "
            "(dot-prefixed names are the temporary files of an in-flight write)"
        )
    return name


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FileLock:
    """An exclusive ``flock`` on a sidecar file, held for a compare-and-swap.

    *guard* is required, as for :func:`_write_atomic`: the lock file is created in the
    kind's directory, so it gets the same store-location check on the directory it is
    opened in.
    """

    def __init__(self, path: Path, private: bool, *, guard: str | None) -> None:
        self._path = path
        self._private = private
        self._guard = guard
        self._fd = -1

    def __enter__(self) -> _FileLock:
        if self._guard is not None:
            _refuse_in_store(self._guard, self._path)
        self._fd = _open_checked(
            self._path, os.O_RDWR | os.O_CREAT, _file_mode(self._private), guard=self._guard
        )
        if self._private:
            os.fchmod(self._fd, _PRIVATE_FILE_MODE)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StateValue:
    """A JSON value and the opaque version token it was read at."""

    value: Any
    version: str


class State:
    """JSON state with compare-and-swap, one file per kind."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    @property
    def path(self) -> Path:
        return self._path

    def stamp(self) -> tuple[int, int, int, int] | None:
        """``(mtime_ns, ctime_ns, size, inode)`` of what is stored now, ``None`` when nothing
        is: for a caller that asks whether it changed. Every :meth:`put` makes a new file."""
        try:
            st = os.stat(self._path)
        except FileNotFoundError:
            return None
        return st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino

    def get(self) -> StateValue | None:
        """The current value and version, or ``None`` when nothing is stored."""
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        return StateValue(json.loads(data.decode("utf-8")), _version(data))

    def put(
        self,
        value: Any,
        *,
        expect: str | None | Any,
        indent: int | None = None,
        sort_keys: bool = True,
        trailing_newline: bool = False,
    ) -> str:
        """Store *value*; return its new version.

        ``expect=None`` creates only, a version token swaps only if the stored
        version still matches, and :data:`ANY` overwrites. *indent*, *sort_keys* and
        *trailing_newline* let a lane keep the bytes its writer produced before: the
        default is the compact, key-sorted document, and ``indent=2,
        trailing_newline=True`` is ``json.dumps(value, indent=2, sort_keys=True) + "\\n"``
        (a writer that never sorted passes ``sort_keys=False``).
        """
        if not (expect is ANY or expect is None or isinstance(expect, str)):
            raise TypeError(
                f"expect must be ANY, None (create-only) or a version string, not {expect!r}"
            )
        text = json.dumps(value, sort_keys=sort_keys, ensure_ascii=False, indent=indent)
        data = (text + "\n" if trailing_newline else text).encode("utf-8")
        _prepare_file(self._k, self._path, self._anchor)
        with _FileLock(
            self._path.with_name(self._path.name + ".lock"),
            self._k.private,
            guard=_guard_label(self._k),
        ):
            if expect is not ANY:
                try:
                    current: str | None = _version(self._path.read_bytes())
                except FileNotFoundError:
                    current = None
                if current != expect:
                    raise VersionConflict(
                        f"state {self._k.name!r}: expected version {expect!r}, found {current!r}"
                    )
            _write_atomic(self._path, data, private=self._k.private, guard=_guard_label(self._k))
        return _version(data)

    def delete(self) -> None:
        """Remove the stored value and its ``.lock`` sidecar; a missing value is not an error.

        Serialised with :meth:`put` on the same lock, so a delete is never
        silently overwritten by a compare-and-swap that already passed its check. The
        sidecar goes while the lock is still held; a ``put`` already queued on it then
        runs against the unlinked file and a later one makes a fresh sidecar, which is
        the one gap of removing a lock file.
        """
        _guard(self._k, self._path)
        if not self._path.parent.is_dir():
            return
        with _FileLock(
            self._path.with_name(self._path.name + ".lock"),
            self._k.private,
            guard=_guard_label(self._k),
        ):
            for victim in (self._path, self._path.with_name(self._path.name + ".lock")):
                try:
                    victim.unlink()
                except FileNotFoundError:
                    pass


def state(
    name: str,
    *,
    cache_dir: Path | str | None = None,
    override: Path | str | None = None,
    key: str | None = None,
) -> State:
    """JSON get/put with compare-and-swap for the file kind *name*."""
    k = _need(name, "state", shape="file", what="state")
    path = _locate(k, cache_dir, override=override, key=key)
    return State(k, path, _anchor(k, path, cache_dir))


# ---------------------------------------------------------------------------
# ledger, log, log_handler
# ---------------------------------------------------------------------------


def _tolerant_row(line: bytes) -> dict[str, Any] | None:
    """One ledger line as a record, or ``None`` for a blank, torn or non-object line."""
    if not line.strip():
        return None
    try:
        row = json.loads(line.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    return row if isinstance(row, dict) else None


class Ledger:
    """An append-only JSON-lines file."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def append(self, record: Mapping[str, Any]) -> None:
        """Append one record as a single line, fsynced."""
        line = json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n"
        _append_line(self._k, self._path, self._anchor, line)

    def append_line(self, data: str | bytes) -> None:
        """Append exactly *data*: one fsynced ``O_APPEND`` write of one or more complete lines.

        Nothing is re-serialised, so a lane keeps the bytes its writer produced. Data that
        is empty or does not end in a newline is refused (a torn line would corrupt every
        later append).
        """
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not payload:
            raise LocalRefusal("ledger.append_line: nothing to append (empty data)")
        if not payload.endswith(b"\n"):
            raise LocalRefusal("ledger.append_line: data must end with a newline")
        _append_bytes(self._k, self._path, self._anchor, payload)

    def rewrite(self, data: bytes, *, keep: int = 0) -> None:
        """Replace the file atomically with its first *keep* bytes and then *data*:
        a reader sees the old bytes or the new (athenaeum#4199)."""
        if keep:
            with self._path.open("rb") as fh:
                data = fh.read(keep) + data
        _prepare_file(self._k, self._path, self._anchor)
        _write_atomic(self._path, data, private=self._k.private, guard=_guard_label(self._k))

    def read(self, *, tolerant: bool = False) -> list[dict[str, Any]]:
        """Every record, oldest first; ``[]`` when the ledger does not exist.

        With ``tolerant=True`` a line that is not a JSON object (a torn tail, a stray
        value) is skipped instead of raising.
        """
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return []
        if not tolerant:
            return [json.loads(row) for row in raw.decode("utf-8").splitlines() if row.strip()]
        rows: list[dict[str, Any]] = []
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                row = json.loads(line.decode("utf-8", errors="replace"))
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    def iter_reversed(self, *, block_size: int = 65536) -> Iterator[dict[str, Any]]:
        """Records newest first, reading the file from its END in blocks.

        Lazy: a caller that stops after a few records reads only the tail of the file, never
        the whole of it. Tolerant like ``read(tolerant=True)``: a torn or stray line is
        skipped. ``[]``-equivalent (yields nothing) when the ledger does not exist.
        """
        for line in self.iter_lines_reversed(block_size=block_size):
            row = _tolerant_row(line)
            if row is not None:
                yield row

    def iter_lines_reversed(self, *, block_size: int = 65536) -> Iterator[bytes]:
        """Raw lines newest first, without their newline, read from the END in blocks.

        Nothing is skipped or parsed (a trailing newline yields one empty line), so a
        caller that must reject a torn or stray line sees it.
        """
        try:
            fh = self._path.open("rb")
        except FileNotFoundError:
            return
        with fh:
            pos = fh.seek(0, os.SEEK_END)
            carry = b""
            while pos > 0:
                step = min(block_size, pos)
                pos -= step
                fh.seek(pos)
                chunk = fh.read(step) + carry
                lines = chunk.split(b"\n")
                # lines[0] may be the tail of a line that starts in an earlier block.
                carry = lines[0] if pos > 0 else b""
                yield from reversed(lines[1:] if pos > 0 else lines)

    def file_id(self) -> int:
        """A number that changes when the file is replaced, though it may be used
        again later. ``OSError`` when the ledger does not exist."""
        return self._path.stat().st_ino

    def size(self) -> int:
        """The ledger's length in bytes; ``0`` when it does not exist."""
        try:
            return self._path.stat().st_size
        except FileNotFoundError:
            return 0

    def iter_lines_from(self, offset: int) -> Iterator[bytes]:
        """Raw lines oldest first from byte *offset*, without their newline.

        Nothing is skipped or parsed. Yields nothing when the ledger does not exist or
        *offset* is at or past its end.
        """
        try:
            fh = self._path.open("rb")
        except FileNotFoundError:
            return
        with fh:
            fh.seek(offset)
            for line in fh:
                yield line.removesuffix(b"\n")

    def read_all(self) -> str:
        """The ledger's text, byte for byte (undecodable bytes replaced); ``""`` when absent."""
        try:
            return self._path.read_bytes().decode("utf-8", errors="replace")
        except FileNotFoundError:
            return ""

    @property
    def path(self) -> Path:
        return self._path

    def present(self) -> bool:
        """Whether the ledger's file is there."""
        return self._path.exists()

    def move_to(self, dest: Ledger) -> None:
        """Rename this ledger's file to *dest*'s, byte for byte (athenaeum#4171)."""
        _guard(self._k, self._path)
        _prepare_file(dest._k, dest._path, dest._anchor)
        os.replace(self._path, dest._path)

    def compress_to(self, dest: Ledger) -> None:
        """Write this ledger gzip-compressed to *dest*, atomically (athenaeum#4171)."""
        _prepare_file(dest._k, dest._path, dest._anchor)
        tmp = dest._path.with_name(f".{dest._path.name}.{os.getpid()}.{uuid.uuid4().hex}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = _open_checked(tmp, flags, _file_mode(dest._k.private), guard=_guard_label(dest._k))
        try:
            with os.fdopen(fd, "wb") as raw, self._path.open("rb") as src:
                # level 6: a large first archive is compressed by the appending process
                with gzip.GzipFile(
                    fileobj=raw, mode="wb", compresslevel=6, mtime=0
                ) as packed:
                    shutil.copyfileobj(src, packed)
                raw.flush()
                os.fsync(raw.fileno())
            os.replace(tmp, dest._path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def digest(self) -> str | None:
        """The SHA-256 of the file's bytes, ``None`` when it is not there."""
        digest = hashlib.sha256()
        try:
            with self._path.open("rb") as fh:
                for block in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(block)
        except FileNotFoundError:
            return None
        return digest.hexdigest()

    def remove_stale_temps(self) -> None:
        """Delete half-written compressed files beside this one.

        Call only while holding the lock that every compressor of this directory
        holds, so none is being written.
        """
        _guard(self._k, self._path)
        for tmp in self._path.parent.glob(".*.gz.*"):
            tmp.unlink(missing_ok=True)

    def iter_gzip_lines(self) -> Iterator[bytes]:
        """Raw lines of a compressed ledger, oldest first, without their newline."""
        with gzip.open(self._path, "rb") as fh:
            for line in fh:
                yield line.removesuffix(b"\n")

    def snapshot_lines(self) -> Iterator[bytes]:
        """The raw lines the ledger holds now, without their newline (athenaeum#4171).

        The file is opened and measured before this returns, so a later rename or
        append changes nothing that is read.
        """
        try:
            fh = self._path.open("rb")
        except FileNotFoundError:
            return iter(())
        size = os.fstat(fh.fileno()).st_size

        def lines() -> Iterator[bytes]:
            left = size
            with fh:
                for line in fh:
                    if left <= 0:
                        return
                    left -= len(line)
                    yield line.removesuffix(b"\n")

        return lines()

    def remove(self) -> None:
        """Delete the ledger's file; a missing one is not an error."""
        _guard(self._k, self._path)
        self._path.unlink(missing_ok=True)

    def could_append(self) -> bool:
        """Whether a row could be appended, without creating the ledger or anything else.

        For a check that may never be followed by a write (athenaeum#3181).
        """
        return _could_append(self._k, self._path)

    def ensure_writable(self) -> bool:
        """Create the ledger if absent (opened for append, then closed); ``False`` on ``OSError``.

        A store-location refusal is not an ``OSError`` and is raised, not reported.
        """
        try:
            _prepare_file(self._k, self._path, self._anchor)
            fd = _open_append(self._k, self._path)
            try:
                if self._k.private:
                    os.fchmod(fd, _PRIVATE_FILE_MODE)
            finally:
                os.close(fd)
        except OSError:
            return False
        return True


def folder_refuses_write(folder: Path, room: int) -> str | None:
    """Why *folder* would take no file of *room* bytes, or ``None``; nothing is written.

    It cannot see a quota or an I/O error: only a write meets those.
    """
    try:
        disk = os.statvfs(folder)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return exc.strerror or type(exc).__name__
    if disk.f_flag & os.ST_RDONLY:
        return os.strerror(errno.EROFS)
    if not os.access(folder, os.W_OK | os.X_OK):
        return os.strerror(errno.EACCES)
    if disk.f_bavail * disk.f_frsize < room:
        return os.strerror(errno.ENOSPC)
    return None


def _could_append(k: Kind, path: Path) -> bool:
    """Whether an append to *path* would open it, creating and changing nothing.

    A file that is there is opened for append and closed. For one that is not, the
    nearest folder that is there must be a folder this process may write in.
    """
    _guard(k, path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        try:
            return os.fstat(fd).st_nlink == 1  # an append refuses a hard link
        finally:
            os.close(fd)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    for folder in path.parents:
        try:
            if not stat.S_ISDIR(os.stat(folder).st_mode):
                return False
        except FileNotFoundError:
            if folder.is_symlink():
                return False  # dangling: no folder can be made there
            continue
        except OSError:
            return False
        return os.access(folder, os.R_OK | os.W_OK | os.X_OK)
    return False


def _open_append(k: Kind, path: Path) -> int:
    """Open *path* for append, creating it. A kind with ``create_mode`` gets a NEW file at
    exactly that mode (an exclusive create, then ``fchmod``, so the umask cannot narrow
    it); an existing file is opened as it is."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    guard = _guard_label(k)
    if k.create_mode is None:
        fd = _open_checked(path, flags, _file_mode(k.private), guard=guard)
        _refuse_hardlink(fd, path)
        return fd
    try:
        fd = _open_checked(path, flags | os.O_EXCL, k.create_mode, guard=guard)
    except FileExistsError:
        fd = _open_checked(path, flags, k.create_mode, guard=guard)
        _refuse_hardlink(fd, path)
        return fd
    os.fchmod(fd, k.create_mode)
    return fd


def _append_line(k: Kind, path: Path, anchor: Path, line: str) -> None:
    _append_bytes(k, path, anchor, line.encode("utf-8"))


# Longest an append waits for another writer of the same file.
_APPEND_LOCK_SECONDS = 2.0


def _lacks_newline(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            fh.seek(-1, os.SEEK_END)
            return fh.read(1) != b"\n"
    except OSError:  # unreadable or emptied since: append as asked
        return False


def _append_bytes(k: Kind, path: Path, anchor: Path, payload: bytes) -> None:
    _prepare_file(k, path, anchor)
    fd = _open_append(k, path)
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
        with paths.append_turn(fd, _APPEND_LOCK_SECONDS):
            # A last line without its newline (a cut-off write) must not have this
            # one joined to it (athenaeum#4199).
            if os.fstat(fd).st_size and _lacks_newline(path):
                payload = b"\n" + payload
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def ledger(
    name: str,
    *,
    cache_dir: Path | str | None = None,
    override: Path | str | None = None,
    key: str | None = None,
) -> Ledger:
    """Append-only JSON-lines ledger for the file kind *name*."""
    k = _need(name, "ledger", shape="file", what="ledger")
    path = _locate(k, cache_dir, override=override, key=key)
    return Ledger(k, path, _anchor(k, path, cache_dir))


class Log:
    """An append-only text log; each :meth:`append` is stamped with the UTC time."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def append(self, message: str) -> None:
        stamp = now_iso()
        for row in str(message).splitlines() or [""]:
            _append_line(self._k, self._path, self._anchor, f"{stamp} {row}\n")

    def read_text(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""


def log(
    name: str,
    *,
    cache_dir: Path | str | None = None,
    override: Path | str | None = None,
    key: str | None = None,
) -> Log:
    """Text log for the file kind *name*."""
    k = _need(name, "log", shape="file", what="log")
    path = _locate(k, cache_dir, override=override, key=key)
    return Log(k, path, _anchor(k, path, cache_dir))


class _GuardedFileHandler(logging.FileHandler):
    """A file handler that re-checks the store locations on every emit."""

    def __init__(self, k: Kind, path: Path) -> None:
        self._kind = k
        super().__init__(path, encoding="utf-8")

    def _open(self) -> Any:
        """Open the stream on a checked descriptor, never by path.

        ``logging.FileHandler`` calls this on construction and again lazily on the first
        emit after ``close()``; every one of those opens goes through
        :func:`_open_checked`, so none is a second, unchecked resolution of the path.
        """
        path = Path(self.baseFilename)
        fd = _open_checked(
            path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT,
            _file_mode(self._kind.private),
            guard=_guard_label(self._kind),
        )
        _refuse_hardlink(fd, path)  # closes fd on refusal
        try:
            if self._kind.private:
                os.fchmod(fd, _PRIVATE_FILE_MODE)
            return os.fdopen(fd, "a", encoding=self.encoding, errors=self.errors)
        except BaseException:
            os.close(fd)
            raise

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _guard(self._kind, Path(self.baseFilename))
            if self.stream is None:
                self.stream = self._open()
        except LocalRefusal:
            self.handleError(record)
            return
        super().emit(record)


def log_handler(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> logging.Handler:
    """A :class:`logging.FileHandler` on the file kind *name*, mode applied.

    The file exists, with the kind's mode, before the handler opens it.
    """
    k = _need(name, "log", shape="file", what="log_handler")
    path = _locate(k, cache_dir, override=override)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    fd = _open_checked(
        path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k)
    )
    try:
        if k.private:
            os.fchmod(fd, _PRIVATE_FILE_MODE)
    finally:
        os.close(fd)
    return _GuardedFileHandler(k, path)


# ---------------------------------------------------------------------------
# secret
# ---------------------------------------------------------------------------


class Secret:
    """Secret bytes in a private file. Never synced, never listed."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def read(self) -> bytes | None:
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def write(self, data: bytes) -> None:
        _prepare_file(self._k, self._path, self._anchor)
        _write_atomic(self._path, bytes(data), private=True, guard=_guard_label(self._k))

    def create_exclusive(self, data: bytes) -> bool:
        """Create the file with *data* only if the name is free; ``True`` when this call made it.

        The content is fully written and fsynced before the name appears (hard-linked into
        place), so a concurrent reader never sees a partial file, and of any number of
        racing callers exactly one gets ``True``. An existing file is left untouched. On a
        filesystem without hard links it falls back to ``O_CREAT|O_EXCL`` plus a write: still
        one winner, but a reader may briefly see a short file.
        """
        _prepare_file(self._k, self._path, self._anchor)
        try:
            _write_atomic(
                self._path, bytes(data), private=True, guard=_guard_label(self._k), exclusive=True
            )
        except VersionConflict:
            return False
        return True

    def delete(self) -> None:
        _guard(self._k, self._path)
        try:
            parent_fd = _open_parent(self._path)
        except FileNotFoundError:
            return
        try:
            _refuse_dir_in_store(f"kind {self._k.name!r}", parent_fd)
            try:
                os.unlink(self._path.name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        finally:
            os.close(parent_fd)


def secret(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> Secret:
    """Secret bytes for the private file kind *name*."""
    k = _need(name, "secret", shape="file", private=True, what="secret")
    path = _locate(k, cache_dir, override=override)
    return Secret(k, path, _anchor(k, path, cache_dir))


# ---------------------------------------------------------------------------
# keychain
# ---------------------------------------------------------------------------

#: The ``pip`` hint a missing ``keyring`` is refused with.
KEYCHAIN_INSTALL_HINT = "pip install 'athenaeum[keychain]'"


def _macos_keyring_backend() -> Any:
    """The ``keyring`` macOS backend, instantiated directly (athenaeum#3498).

    Never ``keyring.get_keyring()``, ``get_password`` or ``set_password``: those honour
    ``PYTHON_KEYRING_BACKEND``, a ``keyringrc.cfg`` file and the priority of any installed
    plugin, any of which would silently swap the backend that holds the key. Refused off
    macOS and when the ``keychain`` extra is not installed.
    """
    if sys.platform != "darwin":
        raise LocalRefusal(
            f"the macOS Keychain is only available on macOS, not {sys.platform!r}; "
            "the key is not falling back to a file"
        )
    try:
        # By name, not an ``import`` statement: this tier-0 module imports the standard
        # library and ``athenaeum.clock`` only (a test pins it), and ``keyring`` is an extra.
        macos = importlib.import_module("keyring.backends.macOS")
    except ImportError as exc:
        raise LocalRefusal(
            f"the macOS Keychain source needs the 'keyring' package: {KEYCHAIN_INSTALL_HINT}"
        ) from exc
    return macos.Keyring()


class Keychain:
    """One secret in the macOS login keychain, as text under a fixed service and account.

    Not synced by this package and never listed. Every backend failure is a
    :class:`LocalRefusal`: ``keyring.errors.KeyringError`` and ``RuntimeError`` from the
    backend, a missing ``keyring`` package, a platform that is not macOS. A ``None`` result
    on :meth:`read` means "no item" only because the backend is the pinned macOS one (or
    the one a test injected); there is no other backend to ask.

    Caveat from ``keyring`` itself: any script run by the same Python executable as the same
    user can read the item without a prompt.
    """

    def __init__(self, service: str, account: str, backend: Any = None) -> None:
        self._service = service
        self._account = account
        self._backend = backend

    def _keyring(self) -> Any:
        if self._backend is None:
            self._backend = _macos_keyring_backend()
        return self._backend

    def _call(self, method: str, *args: str) -> Any:
        backend = self._keyring()
        try:
            keyring_error = importlib.import_module("keyring.errors").KeyringError
        except ImportError as exc:
            raise LocalRefusal(f"the keychain needs 'keyring': {KEYCHAIN_INSTALL_HINT}") from exc
        try:
            return getattr(backend, method)(self._service, self._account, *args)
        except (keyring_error, RuntimeError, NameError) as exc:
            # NameError: the macOS backend's native ``api`` failed to import and it is unbound.
            # The message of a backend error can name the item; the class alone is enough.
            raise LocalRefusal(f"the keychain refused {method}: {type(exc).__name__}") from exc

    def read(self) -> str | None:
        """The stored text, or ``None`` when the keychain holds no item."""
        value = self._call("get_password")
        return value if value else None

    def write(self, value: str) -> None:
        """Store *value*, replacing any item."""
        self._call("set_password", value)

    def delete(self) -> bool:
        """Delete the item. ``True`` iff there was one."""
        if self.read() is None:
            return False
        self._call("delete_password")
        return True


def keychain(service: str, account: str, *, backend: Any = None) -> Keychain:
    """The macOS login keychain item *service* / *account*.

    *backend* is for tests: a ``keyring.backend.KeyringBackend`` used instead of the macOS
    one. Without it the backend is always ``keyring.backends.macOS.Keyring``.
    """
    return Keychain(service, account, backend)


# ---------------------------------------------------------------------------
# sqlite
# ---------------------------------------------------------------------------


def _unlink_in_kind_dir(k: Kind, path: Path) -> bool:
    """Unlink *path* (never following a link), judged against the directory it sits in."""
    try:
        parent_fd = _open_parent(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    try:
        if k.name not in _STORE_RESIDENT:
            _refuse_dir_in_store(f"kind {k.name!r}", parent_fd)
        try:
            os.unlink(path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            return False
        return True
    finally:
        os.close(parent_fd)


_SQLITE_SIDECARS = ("-wal", "-shm", "-journal")


def _connect_on_checked(
    path: Path, checked_fd: int, connect: Callable[[], sqlite3.Connection]
) -> sqlite3.Connection:
    """``connect()``, then prove the database it opened is the file *checked_fd* names.

    ``sqlite3`` takes only a path, so the file it opens is resolved a second time. The
    path is looked up again after the connect and its ``(st_dev, st_ino)`` compared with
    the checked descriptor's; on a mismatch (the file was swapped in between, so the
    connection is on something else) the connection is closed and :class:`LocalRefusal`
    raised. A swap undone before the lookup is not seen.
    """
    conn = connect()
    try:
        checked = os.fstat(checked_fd)
        try:
            opened = os.stat(path)
        except OSError as exc:
            raise LocalRefusal(f"{path}: changed while the database was being opened") from exc
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            raise LocalRefusal(f"{path}: was replaced while the database was being opened")
    except BaseException:
        conn.close()
        raise
    return conn


def _wait_out_commit(conn: sqlite3.Connection, path: Path) -> None:
    """Give a writer in the middle of its commit a moment, when *conn* cannot see it.

    Closing any descriptor of a file drops this process's locks on it, so another thread
    here may be writing without a lock that shows. A read-only connection then takes the
    journal for one a dead writer left and refuses to read. Nothing is repaired: that is
    for the next writer, and until then the caller's own read says so.
    """
    deadline = time.monotonic() + _COMMIT_WAIT_SEC
    while os.path.exists(path.with_name(path.name + "-journal")):
        conn.execute("PRAGMA busy_timeout = 0")
        try:
            conn.execute("PRAGMA schema_version").fetchone()
            return
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF != sqlite3.SQLITE_READONLY:
                return
        finally:
            conn.execute(f"PRAGMA busy_timeout = {_SQLITE_DEFAULT_WAIT_MS}")
        if time.monotonic() > deadline:
            return
        time.sleep(0.02)


def set_mtime(name: str, mtime_ns: int, *, cache_dir: Path | str | None = None) -> None:
    """Put the modification time of the SQLite file kind *name* back to *mtime_ns*.

    For a writer whose change must not read as a fresh build of the file.
    """
    k = _need(name, "sqlite", shape="file", what="set_mtime")
    path = _locate(k, cache_dir)
    _guard(k, path)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def sqlite(
    name: str,
    *,
    cache_dir: Path | str | None = None,
    override: Path | str | None = None,
    read_only: bool = False,
    busy_timeout_ms: int | None = None,
    fresh: bool = False,
) -> sqlite3.Connection:
    """A connection to the SQLite file kind *name*, created with the kind's mode.

    ``read_only=True`` opens with ``mode=ro``: it never creates the database file or its
    directory and raises :class:`FileNotFoundError` when the database is absent. (For a
    database in WAL mode SQLite itself may create the ``-wal`` and ``-shm`` sidecar files
    beside it; the database file is never written.) After a writer was killed in the middle
    of its commit, reads fail until the next writer, whose first statement undoes it.
    ``fresh=True`` removes an existing database (and its journal files) before opening.
    *busy_timeout_ms* sets ``PRAGMA busy_timeout``.

    The store-location check runs when the connection is opened; statements run
    later inside ``sqlite3`` are not checked.
    """
    k = _need(name, "sqlite", shape="file", what="sqlite")
    if read_only and fresh:
        raise KindError(f"kind {name!r}: fresh=True cannot be combined with read_only=True")
    path = _locate(k, cache_dir, override=override)
    if read_only:
        absolute = Path(os.path.abspath(path))
        check_fd = _open_checked(absolute, os.O_RDONLY | os.O_NONBLOCK, 0, guard=_guard_label(k))
        try:
            if not stat.S_ISREG(os.fstat(check_fd).st_mode):
                raise FileNotFoundError(errno.ENOENT, "not a regular file", str(absolute))
            uri = "file:" + urllib.parse.quote(str(absolute)) + "?mode=ro"
            conn = _connect_on_checked(absolute, check_fd, lambda: sqlite3.connect(uri, uri=True))
        finally:
            os.close(check_fd)
        _wait_out_commit(conn, absolute)
    else:
        _prepare_file(k, path, _anchor(k, path, cache_dir))
        if fresh:
            for suffix in ("", *_SQLITE_SIDECARS):
                _unlink_in_kind_dir(k, path.with_name(path.name + suffix))
        # The file is created through the checked descriptor; ``sqlite3`` itself can only be
        # handed a path, so it reopens that path. The descriptor stays open across the
        # connect and the file ``sqlite3`` opened is then verified to be the one checked.
        fd = _open_checked(
            path, os.O_RDWR | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k)
        )
        try:
            if k.private:
                os.fchmod(fd, _PRIVATE_FILE_MODE)
            conn = _connect_on_checked(path, fd, lambda: sqlite3.connect(path))
        finally:
            os.close(fd)
    if busy_timeout_ms is not None:
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    return conn


#: What ``sqlite3.connect`` sets by default.
_SQLITE_DEFAULT_WAIT_MS = 5000
#: Seconds :func:`_wait_out_commit` waits.
_COMMIT_WAIT_SEC = 0.2

#: Seconds :func:`sqlite_replace` waits for the readers of the file it replaces.
_REPLACE_WAIT_SEC = 10.0


@contextmanager
def sqlite_replace(
    name: str, *, cache_dir: Path | str | None = None
) -> Iterator[sqlite3.Connection]:
    """An empty in-memory database whose content becomes the database *name* on a clean exit.

    The file changes in one SQLite transaction: a reader sees the old content or the new,
    never an empty or half-written file. A block that raises leaves the old content, and
    so does a process killed during the copy, once the next writer has opened the file. The
    caller keeps other writers out. After a clean exit nothing of
    the old content is left in the file. A file that is not a readable database is removed
    and written again.
    """
    _need(name, "sqlite", shape="file", what="sqlite_replace")
    deadline = 0.0

    def give_up(status: int, _remaining: int, _total: int) -> None:
        # ``backup`` retries a locked file for ever.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() > deadline:
            raise sqlite3.OperationalError("database is locked")

    scratch = sqlite3.connect(":memory:")
    try:
        yield scratch
        scratch.commit()
        for fresh in (False, True):
            deadline = time.monotonic() + _REPLACE_WAIT_SEC
            conn = sqlite(name, cache_dir=cache_dir, fresh=fresh)
            try:
                scratch.backup(conn, progress=give_up)
                return
            except sqlite3.DatabaseError as exc:
                code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                if fresh or code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    raise
            finally:
                conn.close()
    finally:
        scratch.close()


def sqlite_set_aside(
    name: str, *, cache_dir: Path | str | None = None, suffix: str = ".corrupt"
) -> Literal["renamed", "removed", "absent"]:
    """Move the database *name* aside to ``<file><suffix>``, or remove it if it cannot be.

    Returns ``"renamed"``, ``"removed"`` (the rename failed, so the database was deleted) or
    ``"absent"`` (nothing was there). An older aside file is replaced. The journal files
    go with it.
    """
    k = _need(name, "sqlite", shape="file", what="sqlite_set_aside")
    if not suffix or "/" in suffix or "\x00" in suffix:
        raise KindError(f"sqlite_set_aside: suffix {suffix!r} must be a plain, non-empty suffix")
    path = _locate(k, cache_dir)
    try:
        parent_fd = _open_parent(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    try:
        _refuse_dir_in_store(f"kind {k.name!r}", parent_fd)
        try:
            os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return "absent"
        outcome: Literal["renamed", "removed"]
        try:
            os.rename(path.name, path.name + suffix, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            outcome = "renamed"
        except OSError:
            os.unlink(path.name, dir_fd=parent_fd)
            outcome = "removed"
        for extra in _SQLITE_SIDECARS:
            try:
                os.unlink(path.name + extra, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
        return outcome
    finally:
        os.close(parent_fd)


# ---------------------------------------------------------------------------
# lock
# ---------------------------------------------------------------------------


def lock(
    name: str, *, cache_dir: Path | str | None = None, override: Path | str | None = None
) -> AbstractContextManager[object]:
    """An exclusive, blocking ``flock`` on the file kind *name*, as a context manager.

    The kernel drops the lock if the holder dies.
    """
    k = _need(name, "lock", shape="file", what="lock")
    path = _locate(k, cache_dir, override=override)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    return _FileLock(path, k.private, guard=_guard_label(k))


@contextmanager
def try_lock(name: str, *, cache_dir: Path | str | None = None) -> Iterator[bool]:
    """:func:`lock` without waiting: yields whether the lock was taken."""
    k = _need(name, "lock", shape="file", what="lock")
    path = _locate(k, cache_dir)
    _prepare_file(k, path, _anchor(k, path, cache_dir))
    fd = _open_checked(path, os.O_RDWR | os.O_CREAT, _file_mode(k.private), guard=_guard_label(k))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# area, temp
# ---------------------------------------------------------------------------


#: A temporary file of :func:`_write_atomic_at`: ``.<name>.<pid>.<uuid hex>``.
_TEMP_NAME = re.compile(r"^\..+\.\d+\.[0-9a-f]{32}$")


class Area:
    """A directory of named objects: put, read, append, list, delete.

    A private directory kind keeps its files ``0600`` and its directories ``0700``; a
    non-private one takes the umask. A name is one safe segment, or two joined by ``/``
    (one level of subdirectory). Every operation that touches an object works on the open
    directory descriptor of the directory that holds it, checks that directory against the
    store locations, and refuses a symlink at the subdirectory level (nothing is followed
    out of the area through one, and nothing is changed on the far side).
    """

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def _segments(self, name: str) -> list[str]:
        segments = name.split("/")
        if len(segments) > 2:
            raise KindError(f"object name {name!r} may have at most one level of subdirectory")
        return [_check_name(segment) for segment in segments]

    def _holder(self, name: str, *, create: bool) -> tuple[int, str]:
        """``(owned fd of the directory holding the object, its leaf name)``.

        Raises ``FileNotFoundError`` when the directory is absent and *create* is false.
        """
        segments = self._segments(name)
        if create:
            _guard(self._k, self._path)
            _ensure_dir(self._path, private=self._k.private, root=self._anchor)
        area_fd = _open_parent(self._path / segments[0])  # the area directory itself
        try:
            label = _guard_label(self._k)
            if label is not None:
                _refuse_dir_in_store(label, area_fd)
            if len(segments) == 1:
                return area_fd, segments[0]
            sub = segments[0]
            try:
                st = os.stat(sub, dir_fd=area_fd, follow_symlinks=False)
            except FileNotFoundError:
                if not create:
                    raise
                paths.make_dir(sub, _PRIVATE_DIR_MODE if self._k.private else 0o777, area_fd)
            else:
                if stat.S_ISLNK(st.st_mode):
                    raise LocalRefusal(
                        f"kind {self._k.name!r}: {sub!r} is a symlink; an area never follows "
                        "a link out of its directory"
                    )
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, "not a directory", sub)
            sub_fd = os.open(sub, _DIR_FLAGS | os.O_NOFOLLOW, dir_fd=area_fd)
            try:
                if self._k.private:
                    os.fchmod(sub_fd, _PRIVATE_DIR_MODE)
            except BaseException:
                os.close(sub_fd)
                raise
            os.close(area_fd)
            return sub_fd, segments[1]
        except BaseException:
            try:
                os.close(area_fd)
            except OSError:
                pass  # already handed on
            raise

    def put(self, name: str, data: bytes, *, create_only: bool = False) -> None:
        """Write *data* atomically. With *create_only*, raise :class:`VersionConflict` if
        the name already exists (the existing object is left untouched)."""
        dir_fd, leaf = self._holder(name, create=True)
        try:
            _write_atomic_at(
                dir_fd,
                leaf,
                bytes(data),
                private=self._k.private,
                exclusive=create_only,
                shown=self._path / name,
            )
        finally:
            os.close(dir_fd)

    def append(self, name: str, data: bytes) -> None:
        """Append *data* with one fsynced ``O_APPEND`` write, creating the object if absent."""
        dir_fd, leaf = self._holder(name, create=True)
        try:
            try:
                fd = paths.open_at(
                    leaf,
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | _CLOEXEC,
                    _file_mode(self._k.private),
                    dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LocalRefusal(
                        f"{self._path / name}: is a symlink; not appending to it"
                    ) from exc
                raise
            _refuse_hardlink(fd, self._path / name)
            try:
                if self._k.private:
                    os.fchmod(fd, _PRIVATE_FILE_MODE)
                view = memoryview(bytes(data))
                while view:
                    view = view[os.write(fd, view) :]
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)

    def read(self, name: str) -> bytes:
        dir_fd, leaf = self._holder(name, create=False)
        try:
            try:
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC, dir_fd=dir_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LocalRefusal(
                        f"{self._path / name}: is a symlink; not reading it"
                    ) from exc
                raise
            with os.fdopen(fd, "rb") as fh:
                return fh.read()
        finally:
            os.close(dir_fd)

    def present(self, name: str) -> bool:
        """Whether a regular file by that name exists. Nothing is created or read."""
        try:
            dir_fd, leaf = self._holder(name, create=False)
        except (FileNotFoundError, NotADirectoryError):
            return False
        try:
            try:
                return stat.S_ISREG(os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False).st_mode)
            except FileNotFoundError:
                return False
        finally:
            os.close(dir_fd)

    def locate(self, name: str) -> Path:
        """The path of *name*, as a token for a frozen ``Path`` return value.

        The lint still forbids I/O on it in lane code; this is only for a signature that
        returns a path. The same checks as every other operation are made here too.
        """
        try:
            dir_fd, _ = self._holder(name, create=False)
        except (FileNotFoundError, NotADirectoryError):
            pass
        else:
            os.close(dir_fd)
        _guard(self._k, self._path)
        return self._path.joinpath(*self._segments(name))

    def list(self) -> list[str]:
        """The objects: top-level files, and the files one level down as ``dir/name``."""
        found: list[str] = []
        try:
            # The area directory is opened once, judged like every content operation
            # judges it, and listed by descriptor: a directory swapped for a link to a
            # store is refused, not listed.
            area_fd = _open_parent(self._path / "_")
        except (FileNotFoundError, NotADirectoryError):
            return []
        try:
            label = _guard_label(self._k)
            if label is not None:
                _refuse_dir_in_store(label, area_fd)
            with os.scandir(area_fd) as top:
                for entry in top:
                    if entry.name.startswith("."):
                        continue
                    if entry.is_file():
                        found.append(entry.name)
                    elif entry.is_dir(follow_symlinks=False):
                        try:
                            sub_fd = os.open(entry.name, _DIR_FLAGS | os.O_NOFOLLOW, dir_fd=area_fd)
                        except OSError:
                            continue  # replaced by a link, or gone, since the scan
                        try:
                            with os.scandir(sub_fd) as inner:
                                found.extend(
                                    f"{entry.name}/{child.name}"
                                    for child in inner
                                    if not child.name.startswith(".")
                                    and child.is_file(follow_symlinks=False)
                                )
                        finally:
                            os.close(sub_fd)
        finally:
            os.close(area_fd)
        return sorted(found)

    def sweep_temps(self, matches: Callable[[bytes], bool]) -> int:
        """Remove the leftover temporary files of :meth:`put` whose bytes *matches* says yes
        to; return how many. They are of a process that was killed: :meth:`list` hides them."""
        try:
            area_fd, _ = self._holder("_", create=False)
        except (FileNotFoundError, NotADirectoryError):
            return 0
        removed = 0
        try:
            with os.scandir(area_fd) as top:
                names = [entry.name for entry in top if _TEMP_NAME.match(entry.name)]
            for name in names:
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC, dir_fd=area_fd)
                    with os.fdopen(fd, "rb") as fh:
                        data = fh.read()
                    if matches(data):
                        os.unlink(name, dir_fd=area_fd)
                        removed += 1
                except FileNotFoundError:
                    continue  # its writer finished
        finally:
            os.close(area_fd)
        return removed

    def delete(self, name: str) -> None:
        try:
            dir_fd, leaf = self._holder(name, create=False)
        except (FileNotFoundError, NotADirectoryError):
            return
        try:
            try:
                os.unlink(leaf, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
        finally:
            os.close(dir_fd)

    def delete_all(self, names: Iterable[str]) -> None:
        """:meth:`delete` for each of *names*, with the area opened and judged once.

        Each object is unlinked by the descriptor that was judged, so what the path of the
        area leads to meanwhile does not matter. Stopped part way, the rest are untouched.
        """
        try:
            area_fd, _ = self._holder("_", create=False)
        except (FileNotFoundError, NotADirectoryError):
            return
        try:
            for name in names:
                segments = self._segments(name)
                if len(segments) > 1:
                    self.delete(name)
                    continue
                try:
                    os.unlink(segments[0], dir_fd=area_fd)
                except FileNotFoundError:
                    pass
        finally:
            os.close(area_fd)


def area(name: str, *, cache_dir: Path | str | None = None) -> Area:
    """A directory of named objects for the directory kind *name*."""
    k = _need(name, "area", shape="dir", what="area")
    return Area(k, _locate(k, cache_dir), cache_root(cache_dir))


def _rmtree_quiet(path: str) -> None:
    shutil.rmtree(path, ignore_errors=True)


class TempArea:
    """A private scratch directory with put/read by name; removed on close.

    :attr:`path` is the one raw path this module hands out besides :func:`handoff`.
    """

    def __init__(
        self, *, prefix: str = "athenaeum-", max_path_bytes: int | None = None, keep: bool = False
    ) -> None:
        directory = Path(tempfile.mkdtemp(prefix=prefix))
        if max_path_bytes is not None and len(os.fsencode(directory)) + 16 > max_path_bytes:
            # A unix socket path is capped (104 bytes on macOS): make the directory under /tmp.
            shutil.rmtree(directory, ignore_errors=True)
            directory = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
        try:
            os.chmod(directory, _PRIVATE_DIR_MODE)
            _refuse_in_store("temp area", directory)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        self._path = directory
        self._finalizer = None if keep else weakref.finalize(self, _rmtree_quiet, str(directory))

    @property
    def path(self) -> Path:
        """The directory: ``0700``, outside every store location."""
        return self._path

    def _object(self, name: str) -> Path:
        return self._path / _check_name(name)

    def put(self, name: str, data: bytes) -> None:
        obj = self._object(name)
        _refuse_in_store("temp area", obj)
        _write_atomic(obj, bytes(data), private=True, guard="temp area")

    def put_json(self, name: str, value: Any) -> Path:
        """Write *value* as JSON under *name*; return the file's path."""
        self.put(name, json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        return self._object(name)

    def read(self, name: str) -> bytes:
        return self._object(name).read_bytes()

    def list(self) -> list[str]:
        try:
            return sorted(
                p.name for p in self._path.iterdir() if p.is_file() and not p.name.startswith(".")
            )
        except FileNotFoundError:
            return []

    def listen_unix(self, name: str, *, mode: int = 0o600, backlog: int = 8) -> socket.socket:
        """Bind an ``AF_UNIX`` stream socket at ``<path>/<name>`` and return it, listening.

        *name* is one path segment. The encoded socket path must stay under 104 bytes, or
        :class:`LocalRefusal` is raised before anything is created. An existing entry at
        the name is removed only when it is a socket; a regular file, directory or link
        there is refused. The mode is applied before ``listen``, and the directory is
        ``0700``, so no other user can connect in between.
        """
        obj = self._object(name)
        length = len(os.fsencode(obj))
        if length >= _SUN_PATH_LIMIT:
            raise LocalRefusal(
                f"socket path is {length} bytes; a unix socket path must stay under "
                f"{_SUN_PATH_LIMIT} bytes (make the scratch directory with max_path_bytes=)"
            )
        _refuse_in_store("temp area", obj)
        try:
            existing = os.lstat(obj)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode):
                raise LocalRefusal(f"{name!r} already exists and is not a socket; not replacing it")
            os.unlink(obj)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(obj))
            os.chmod(obj, mode)
            sock.listen(backlog)
        except BaseException:
            sock.close()
            raise
        return sock

    def close(self) -> None:
        if self._finalizer is not None:
            self._finalizer()

    def __enter__(self) -> TempArea:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def temp(
    *, prefix: str = "athenaeum-", max_path_bytes: int | None = None, keep: bool = False
) -> TempArea:
    """A scratch area; use as a context manager so it is removed afterwards.

    With *max_path_bytes*, a directory whose encoded path plus 16 bytes would exceed it is
    made under ``/tmp`` instead. ``keep=True`` leaves the directory behind on close.
    """
    return TempArea(prefix=prefix, max_path_bytes=max_path_bytes, keep=keep)


class Text:
    """A text file of one kind. ``read`` is ``None`` only when the file is absent."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def read(self) -> str | None:
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return None
        return data.decode("utf-8", errors="replace")

    def write(self, text: str) -> None:
        """Replace the file atomically with exactly *text* (no sidecar file is left)."""
        _prepare_file(self._k, self._path, self._anchor)
        _write_atomic(
            self._path, text.encode("utf-8"), private=self._k.private, guard=_guard_label(self._k)
        )

    def append_line(self, text: str) -> None:
        """Append *text* and a newline (none is added when *text* already ends in one)."""
        _append_line(
            self._k, self._path, self._anchor, text if text.endswith("\n") else text + "\n"
        )

    def delete(self) -> bool:
        """Remove the file; ``False`` when it was not there."""
        _guard(self._k, self._path)
        return _unlink_in_kind_dir(self._k, self._path)


def text(
    name: str,
    *,
    cache_dir: Path | str | None = None,
    root: Path | str | None = None,
    key: str | None = None,
) -> Text:
    """A text file for the file kind *name* (*root* for the store-root kind)."""
    k = _need(name, "text", shape="file", what="text", anchors=("cache", "root"))
    path = _locate(k, cache_dir, root, key=key)
    anchor = Path(root).expanduser() if k.anchor == "root" and root is not None else None
    return Text(k, path, anchor if anchor is not None else cache_root(cache_dir))


# ---------------------------------------------------------------------------
# export, config, resource
# ---------------------------------------------------------------------------


def _remove_file(path: Path, label: str) -> bool:
    """Remove the file, or the symlink itself, at *path*; ``False`` when nothing is there.

    The directory is opened once and checked against the store locations (*label* names
    the caller in the refusal); the leaf is judged and unlinked in it, never followed. A
    directory is refused, not removed.
    """
    try:
        parent_fd = _open_parent(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    try:
        _refuse_dir_in_store(label, parent_fd)
        try:
            st = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if stat.S_ISDIR(st.st_mode):
            raise LocalRefusal(f"{label}: {path} is a directory; refusing to remove it")
        try:
            os.unlink(path.name, dir_fd=parent_fd)
        except FileNotFoundError:
            return False  # removed by someone else since the stat
        return True
    finally:
        os.close(parent_fd)


class Export:
    """A file the user named. Written atomically, with the user's own umask."""

    def __init__(self, user_path: Path | str) -> None:
        self._path = Path(user_path).expanduser()

    def write(self, data: bytes | str, *, private: bool = False) -> None:
        """Replace the file atomically. ``private=True`` makes a *new* file ``0600``; an
        existing file keeps the mode it has."""
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        _refuse_in_store("export target", self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(
            self._path,
            payload,
            private=private and not os.path.lexists(self._path),
            guard="export target",
        )

    def append(self, data: bytes | str) -> None:
        """Append with one fsynced ``O_APPEND`` write; the parents are created."""
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        _refuse_in_store("export target", self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = _open_checked(
            self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666, guard="export target"
        )
        _refuse_hardlink(fd, self._path)
        try:
            view = memoryview(payload)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def version_of(data: bytes) -> str:
        """The version token of file content: what :meth:`swap` compares against."""
        return _version(data)

    def read_versioned(self) -> tuple[bytes, str] | None:
        """``(bytes, version)`` of the file, or ``None`` when it is absent.

        The version is of the bytes returned, so a :meth:`swap` at it fails if the file
        changed after this read. Refused for a path inside a store location, as
        :meth:`read` is.
        """
        data = self._read_or_none()
        return None if data is None else (data, _version(data))

    def _read_or_none(self) -> bytes | None:
        _refuse_in_store("export source", self._path)
        try:
            return self._path.read_bytes()
        except FileNotFoundError:
            return None

    def create_only(self, data: bytes | str, *, private: bool = False) -> None:
        """Create the file only if the name is free; raise :class:`VersionConflict` if it is not.

        Atomic in the kernel, not a check followed by a write: the content is written to a
        temporary file and hard-linked into place (``link`` fails if the name exists), so a
        file created by anyone, at any moment, is never replaced and a reader never sees a
        short file. A filesystem without hard links falls back to ``O_CREAT|O_EXCL``. The
        parents are created. ``private=True`` makes the new file ``0600``; otherwise it takes
        the umask, as :meth:`write` does.
        """
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        _refuse_in_store("export target", self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(
            self._path, payload, private=private, guard="export target", exclusive=True
        )

    def swap(self, data: bytes | str, *, expect: str | None) -> None:
        """Replace the file only if it is still at version *expect* (a compare-and-swap).

        *expect* is a token from :meth:`read_versioned` / :meth:`version_of`, or ``None``
        for "the file is absent" (which is :meth:`create_only`). A different version, or a
        file that is gone, raises :class:`VersionConflict` and changes nothing; the caller
        re-reads and tries again. The check and the replace run under an advisory ``flock``
        on the directory (no lock file appears), the serialisation the files backend uses
        for an in-store compare-and-swap, so two cooperating writers cannot both pass the
        check. A writer that bypasses this class is not serialised. The file keeps the mode
        it has.
        """
        if expect is None:
            self.create_only(data)
            return
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        _refuse_in_store("export target", self._path)
        try:
            parent_fd = _open_parent(self._path)
        except (FileNotFoundError, NotADirectoryError):
            raise VersionConflict(
                f"{self._path}: expected version {expect!r}, found none"
            ) from None
        try:
            _refuse_dir_in_store("export target", parent_fd)
            fcntl.flock(parent_fd, fcntl.LOCK_EX)
            try:
                fd = os.open(
                    self._path.name, os.O_RDONLY | os.O_NOFOLLOW | _CLOEXEC, dir_fd=parent_fd
                )
            except FileNotFoundError:
                current: str | None = None
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LocalRefusal(f"{self._path}: is a symlink; not swapping it") from exc
                raise
            else:
                with os.fdopen(fd, "rb") as fh:
                    current = _version(fh.read())
            if current != expect:
                raise VersionConflict(
                    f"{self._path}: expected version {expect!r}, found {current!r}"
                )
            _write_atomic_at(
                parent_fd,
                self._path.name,
                payload,
                private=False,
                exclusive=False,
                shown=self._path,
            )
        finally:
            os.close(parent_fd)  # also drops the flock

    def delete(self) -> bool:
        """Remove the file, or the symlink itself; ``False`` when nothing is there.

        Delete-if-present: an absent file, or an absent directory, is not an error. Never
        follows a link and never removes a directory (that is refused).
        """
        _refuse_in_store("export target", self._path)
        return _remove_file(self._path, "export target")

    def size(self) -> int:
        """The file's size in bytes, from ``stat``; the file is not read.

        Refused for a path inside a store location: store content is read through
        the store, which checks and audits the read (athenaeum#3486).
        """
        _refuse_in_store("export source", self._path)
        return self._path.stat().st_size

    def read(self, max_bytes: int | None = None) -> bytes:
        """The file's bytes; with *max_bytes*, at most that many (a bounded read).

        Refused for a path inside a store location, as :meth:`size` is.
        """
        _refuse_in_store("export source", self._path)
        if max_bytes is None:
            return self._path.read_bytes()
        with self._path.open("rb") as fh:
            return fh.read(max_bytes)

    def read_tail(self, max_bytes: int) -> tuple[bytes, bool]:
        """The last *max_bytes* bytes, and whether they began in the middle of the file."""
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        with self._path.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            mid_file = size > max_bytes
            if mid_file:
                fh.seek(size - max_bytes)
            return fh.read(max_bytes), mid_file

    def iter_lines(self, *, errors: str = "replace") -> Iterator[str]:
        """The file's lines, streamed, without their line endings."""
        with self._path.open("r", encoding="utf-8", errors=errors, newline=None) as fh:
            for line in fh:
                yield line.rstrip("\n")


def export(user_path: Path | str) -> Export:
    """The file the user named, to write an export to or read an import from."""
    return Export(user_path)


def _config_kind() -> Kind:
    k = kind("config")
    if "config" not in k.apis:
        raise KindError("kind 'config' is not registered for config")
    return k


def read_config(root: Path | str) -> str | None:
    """The text of ``athenaeum.yaml`` at the store *root*, or ``None`` if absent."""
    path = _locate(_config_kind(), root=root)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


#: Why :func:`read_config_checked` has no text for a file with other bytes in it.
NOT_UTF8 = "it is not UTF-8 text"


def read_config_checked(root: Path | str) -> tuple[str | None, str | None]:
    """``(text, why it cannot be read)`` of ``athenaeum.yaml`` at the store *root*, in one
    read. Both are ``None`` when there is no such file."""
    path = Path(root) / _config_kind().relpath
    try:
        return path.read_bytes().decode("utf-8"), None
    except FileNotFoundError:
        return None, "it is a link to a file that is not there" if path.is_symlink() else None
    except NotADirectoryError:
        return None, None
    except OSError as exc:
        return None, f"it cannot be read ({exc.strerror})"
    except UnicodeDecodeError:
        return None, NOT_UTF8


def config_stamp(root: Path | str) -> tuple[int, ...] | None:
    """What changes when ``athenaeum.yaml`` at the store *root* does, ``None`` when it
    cannot be looked at."""
    try:
        found = os.stat(Path(root) / _config_kind().relpath)
    except OSError:
        return None
    return (found.st_dev, found.st_ino, found.st_mtime_ns, found.st_ctime_ns, found.st_size)


def write_config(root: Path | str, text: str) -> None:
    """Write ``athenaeum.yaml`` at the store *root* atomically."""
    path = _locate(_config_kind(), root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, text.encode("utf-8"), private=False, guard=None)


def remove_config(root: Path | str) -> None:
    """Remove ``athenaeum.yaml`` at the store *root*; a missing file is not an error."""
    _locate(_config_kind(), root=root).unlink(missing_ok=True)


#: The minimal ``athenaeum.yaml`` a store writes when it is opened without one
#: (athenaeum#3646). It sets nothing, so the store keeps its defaults; it marks the
#: directory as a store's root, so a write under it through a view no open store owns
#: is refused. ``athenaeum init`` replaces it with the full default configuration.
STORE_MARKER_CONFIG = (
    "# athenaeum store configuration.\n"
    "# Written when this store was first opened without one: it marks this directory as\n"
    "# a store's root. It sets nothing; add settings below, or run `athenaeum init` to\n"
    "# replace it with the commented default configuration.\n"
)


def ensure_config_marker(root: Path | str) -> bool:
    """Write :data:`STORE_MARKER_CONFIG` as ``athenaeum.yaml`` at *root* when there is none.

    Create-only: an existing file (a configuration, or a marker) is never touched, even
    one written by another process a moment earlier. ``True`` when this call wrote it.
    The root itself must exist.
    """
    path = _locate(_config_kind(), root=root)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o644)
    except FileExistsError:
        return False
    try:
        os.write(fd, STORE_MARKER_CONFIG.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def has_config(root: Path | str) -> bool:
    """Whether ``athenaeum.yaml`` at the store *root* is a regular file (a configuration or
    a marker); a directory or a dangling symlink of that name does not count."""
    return os.path.isfile(_locate(_config_kind(), root=root))


#: Under the knowledge root: this store has had settings with a ``storage`` or ``privacy``
#: section (athenaeum#4552). It holds that and nothing about what they said.
SETTINGS_RECORD_RELPATH = "wiki/_store/settings-seen"
_SETTINGS_RECORD_TEXT = (
    "This store has had settings of its own in athenaeum.yaml.\n"
    "While this file is here, an empty or missing athenaeum.yaml stops every write, and so\n"
    "does an empty one of the sections named below. A word with `rule:` names a rule that\n"
    "had a file of its own in privacy-rules/.\n"
)
_SETTINGS_RECORD_SECTIONS = "sections:"


def history_stamp(root: Path | str) -> tuple[int, int] | None:
    """What changes when the git history of the store at *root* moves, or ``None``."""
    try:
        info = os.stat(Path(root) / ".git" / "logs" / "HEAD")
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


#: Every section that can mark a store: what a record whose names cannot be read stands for.
_ALL_MARKING_SECTIONS = frozenset({"storage", "privacy", "privacy.rules", "access"})
#: Before the name of a privacy rule that had a file of its own.
SETTINGS_RECORD_RULE = "rule:"


def settings_record(root: Path | str) -> frozenset[str] | None:
    """The names of the sections the record at *root* says had content; ``None`` when
    there is no record. A record whose names cannot be read stands for all of them.
    Raises :class:`OSError` when it cannot be told whether there is one."""
    path = Path(root) / SETTINGS_RECORD_RELPATH
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except UnicodeDecodeError:
        return _ALL_MARKING_SECTIONS
    except OSError:
        path.stat()  # raises when even that cannot be seen
        return _ALL_MARKING_SECTIONS
    return _recorded_sections(text) or _ALL_MARKING_SECTIONS


def _recorded_sections(text: str) -> frozenset[str]:
    """Every name on every ``sections:`` line: a file two machines wrote, conflict markers
    and all, loses none."""
    found: set[str] = set()
    for line in text.splitlines():
        if line.startswith(_SETTINGS_RECORD_SECTIONS):
            found.update(line[len(_SETTINGS_RECORD_SECTIONS) :].split())
    return frozenset(
        name
        for name in found
        if name in _ALL_MARKING_SECTIONS or name.startswith(SETTINGS_RECORD_RULE)
    )


def _settings_record_bytes(sections: frozenset[str]) -> bytes:
    named = " ".join(sorted(sections))
    return f"{_SETTINGS_RECORD_TEXT}{_SETTINGS_RECORD_SECTIONS} {named}\n".encode()


def settings_record_names(data: bytes) -> frozenset[str]:
    """The section names a record with these bytes stands for."""
    return _recorded_sections(data.decode("utf-8", "replace")) or _ALL_MARKING_SECTIONS


def merge_settings_records(*sides: bytes | None) -> bytes | None:
    """The record a merge of two changed records leaves: the union, never fewer names."""
    present = [side for side in sides if side is not None]
    if not present:
        return None
    found: set[str] = set()
    for side in present:
        found |= _recorded_sections(side.decode("utf-8", "replace")) or _ALL_MARKING_SECTIONS
    return _settings_record_bytes(frozenset(found))


def has_settings_record(root: Path | str) -> bool:
    try:
        return settings_record(root) is not None
    except OSError:
        return False  # not known to be there: the caller then writes it, or says it cannot


def write_settings_record(root: Path | str, sections: frozenset[str]) -> None:
    """Write the record at *root*, or add *sections* to it. It holds their names and
    nothing about what they said. A store without a ``wiki/`` has none."""
    path = Path(root) / SETTINGS_RECORD_RELPATH
    if not path.parent.parent.is_dir():
        return
    known = settings_record(root)
    if known is not None and sections <= known:
        return
    path.parent.mkdir(exist_ok=True)
    data = _settings_record_bytes((known or frozenset()) | sections)
    _write_atomic(path, data, private=False, guard=None)


def is_config_marker(root: Path | str) -> bool:
    """Whether ``athenaeum.yaml`` at *root* is exactly the marker a store opening wrote;
    ``False`` for anything that cannot be read as that file (a directory of that name)."""
    try:
        return read_config(root) == STORE_MARKER_CONFIG
    except OSError:
        return False


#: Named system files :func:`system_file_target` may resolve. Callers name the
#: file; only this table holds the path.
_SYSTEM_FILES: Mapping[str, str] = {"localtime": "/etc/localtime"}


def system_file_target(name: str) -> str:
    """The fully resolved target of the registered system file *name* (symlinks followed).

    ``"localtime"`` is ``/etc/localtime``, which is normally a symlink into the zoneinfo
    tree. The file need not exist: like :func:`os.path.realpath`, a dangling or absent
    path resolves to the path itself. An unregistered *name* raises :class:`UnknownKindError`.
    """
    try:
        path = _SYSTEM_FILES[name]
    except KeyError:
        raise UnknownKindError(f"no system file registered under {name!r}") from None
    return os.path.realpath(path)


def which(name: str, *, path: str | None = None, executable: bool = False) -> str | None:
    """Where the executable *name* is, or ``None``.

    A bare name is looked up on ``PATH`` (:func:`shutil.which`), or on *path* when given.
    By default a name that is itself a path (relative to the working directory, or
    absolute) also counts when something exists at it, whether or not it is executable,
    matching how an operator-supplied ``..._BIN`` override has always been accepted. With
    ``executable=True`` only what :func:`shutil.which` finds counts: an executable regular
    file, never a plain file that merely exists.
    """
    # ``path`` is passed only when given: callers' tests stub ``shutil.which`` with one argument.
    found = shutil.which(name) if path is None else shutil.which(name, path=path)
    if found is not None or executable:
        return found
    return name if os.path.exists(name) else None


def package_mtime(distribution: str) -> float | None:
    """The modified time of the installed *distribution*'s metadata directory, or ``None``."""
    try:
        dist = importlib.metadata.distribution(distribution)
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return None
    location = getattr(dist, "_path", None)
    if location is None:
        return None
    try:
        return os.stat(location).st_mtime
    except OSError:
        return None


@dataclass(frozen=True)
class PathProbe:
    """What :func:`probe` found at a path. Nothing is read from it."""

    exists: bool
    is_dir: bool
    is_symlink: bool
    resolved: Path
    is_file: bool = False
    size: int | None = None
    mtime_ns: int | None = None
    ctime_ns: int | None = None
    ino: int | None = None
    #: Filled only by ``probe(path, listable=True)``; ``None`` otherwise.
    listable: bool | None = None

    @property
    def mtime(self) -> float | None:
        """The modified time in seconds, or ``None`` when the path does not exist."""
        return None if self.mtime_ns is None else self.mtime_ns / 1e9


def tree_stamp(path: Path | str) -> str:
    """A digest of every regular file under *path*: its relative name, size and mtime.

    One directory walk and one stat per file, nothing read. Changes when a file
    is written, added or removed anywhere below *path*, committed or not. The
    empty string when *path* is not a directory. ``.git`` is not entered. A folder a
    live store keeps in memory is stamped from its objects and their versions.
    """
    root = str(path)
    if not os.path.isdir(root):
        facade = sys.modules.get("athenaeum.storage.facade")
        return "" if facade is None else str(facade._memory_tree_stamp(path))
    digest = hashlib.sha256()
    stack = [root]
    rows: list[str] = []
    while stack:
        here = stack.pop()
        try:
            with os.scandir(here) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name != ".git":
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=True):
                            st = entry.stat()
                            rows.append(f"{entry.path[len(root):]}:{st.st_size}:{st.st_mtime_ns}")
                    except OSError:
                        continue
        except OSError:
            continue
    for row in sorted(rows):
        digest.update(row.encode("utf-8", "surrogateescape"))
        digest.update(b"\n")
    return digest.hexdigest()[:16]


def page_names(folder: Path | str) -> frozenset[str] | None:
    """The names of the pages a listing of *folder* shows (``*.md``, no leading ``_``),
    or ``None`` when it is missing or cannot be listed. Names only: no file is looked at,
    so a page that cannot be read is still named (athenaeum#4241)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    return frozenset(n for n in names if n.endswith(".md") and not n.startswith("_"))


def probe(path: Path | str, *, listable: bool = False) -> PathProbe:
    """Look at an operator-supplied *path* without reading or changing it.

    ``exists``, ``is_dir``, ``is_file`` and the size, times and inode follow symlinks (a
    dangling link does not exist); ``is_symlink`` does not. ``is_file`` is true only for a
    regular file, so a FIFO or socket exists and is not a file. ``resolved`` is the path
    with symlinks followed and made absolute, even when it does not exist. With
    *listable*, ``listable`` says whether the directory can be listed. Store locations are
    not refused: only metadata is looked at.

    A path that is not on disk and lies in a store location kept in memory is answered
    from that location (athenaeum#3221): an object is a file, and the location's root, its
    namespaces' folders and every folder that leads to an object are directories.
    """
    p = Path(path)
    resolved = p.resolve()
    try:
        st: os.stat_result | None = os.stat(p)
    except OSError:
        st = None
    if st is None:
        facade = sys.modules.get("athenaeum.storage.facade")
        held = None if facade is None else facade._memory_probe(p, resolved, listable)
        if held is not None:
            return held
    can_list: bool | None = None
    if listable:
        try:
            with os.scandir(p):
                pass
            can_list = True
        except OSError:
            can_list = False
    return PathProbe(
        exists=st is not None,
        is_dir=st is not None and stat.S_ISDIR(st.st_mode),
        is_symlink=p.is_symlink(),
        resolved=resolved,
        is_file=st is not None and stat.S_ISREG(st.st_mode),
        size=None if st is None else st.st_size,
        mtime_ns=None if st is None else st.st_mtime_ns,
        ctime_ns=None if st is None else st.st_ctime_ns,
        ino=None if st is None else st.st_ino,
        listable=can_list,
    )


def physical_normalize(path: Path | str) -> Path:
    """*path* with ``..`` collapsed, only where the kernel agrees the collapse is the same place.

    ``a/link/..`` is refused with :class:`LocalRefusal`, never collapsed to ``a``: a check
    that collapsed it textually and a writer that followed the link would name two places
    (athenaeum#3505). Both parents of a ``..`` path must exist to be compared.
    """
    try:
        return Path(paths.physical_normalize(path))
    except paths.PathRefused as exc:
        raise LocalRefusal(f"{os.fspath(path)!r}: '..' cannot be resolved ({exc})") from exc


def resource(package: str, name: str) -> bytes:
    """The bytes of resource *name* shipped inside *package*."""
    rel = Path(name)
    if not name or rel.is_absolute() or ".." in rel.parts:
        raise KindError(f"resource name {name!r} must be relative and stay inside its package")
    return importlib.resources.files(package).joinpath(name).read_bytes()


# ---------------------------------------------------------------------------
# run, handoff
# ---------------------------------------------------------------------------


#: Shells and ``env`` run any command, so they would carry a refused tool past the check.
_REFUSED_LAUNCHERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "env", "xcrun"})


def _tool_name(argument: object) -> str:
    if isinstance(argument, bytes):
        argument = os.fsdecode(argument)
    if not isinstance(argument, (str, os.PathLike)):
        return ""
    return os.path.basename(os.fsdecode(os.fspath(argument))).lower().removesuffix(".exe")


def _vet_argv(who: str, argv: Any, executable: object, *, allow_launchers: bool = False) -> None:
    if isinstance(argv, (str, bytes)) or not argv:
        raise LocalRefusal(f"{who} takes a non-empty argument list, not a string")
    if not isinstance(argv[0], (str, os.PathLike)):
        raise LocalRefusal(f"{who} needs argv[0] to be a string or path")
    for candidate in (argv[0], executable):
        tool = _tool_name(candidate)
        # ``git-<cmd>`` (``libexec/git-core/git-fetch``) is git under another name.
        if tool in REFUSED_TOOLS or tool.startswith("git-"):
            raise LocalRefusal(
                f"{who} refuses {tool!r}: files are reached through the store or a kind"
            )
        if tool in _REFUSED_LAUNCHERS and not allow_launchers:
            raise LocalRefusal(f"{who} refuses {tool!r}: it can run any command")


def _cwd(value: Any) -> Any:
    return value.path if isinstance(value, TempArea) else value


def check_argv(argv: Sequence[str]) -> None:
    """Raise :class:`LocalRefusal` if :func:`run` would refuse *argv*."""
    _vet_argv("local.run", argv, None)


def run(
    argv: Sequence[str | os.PathLike[str]], *, operator_command: bool = False, **kw: Any
) -> subprocess.CompletedProcess[Any]:
    """The one way to run a subprocess: :func:`subprocess.run` with a vetted argv.

    Refuses ``shell=True``, a string in place of an argument list, an
    ``argv[0]`` that is not a string or path, the file tools ``git``, ``cp``,
    ``mv``, ``rm`` and ``tar`` and any ``git-<cmd>`` tool (files are reached through the
    store or a kind), and the launchers ``sh``, ``bash``, ``zsh``, ``env`` and ``xcrun``.

    ``operator_command=True`` lifts only the launcher refusal. It is for an argv read from
    operator configuration (``decision_notify``) and nothing else: a test pins the one
    module that may pass it. ``shell=True``, a string argv and the file tools stay
    refused. ``cwd`` may be a :class:`TempArea`.
    """
    if kw.get("shell"):
        raise LocalRefusal("local.run refuses shell=True; pass an argument list")
    _vet_argv("local.run", argv, kw.get("executable"), allow_launchers=operator_command)
    kw.pop("shell", None)
    if "cwd" in kw:
        kw["cwd"] = _cwd(kw["cwd"])
    return subprocess.run(list(argv), **kw)


def spawn(
    argv: Sequence[str | os.PathLike[str]],
    *,
    detach: bool = True,
    cwd: Any = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Start a child process and do not wait for it.

    The argv is vetted exactly as for :func:`run` (there is no ``operator_command`` here:
    a launcher is refused). The child has stdin, stdout and stderr on ``DEVNULL`` and,
    with *detach*, its own session, so it outlives the caller and a signal to the
    caller's group does not reach it. Raises ``OSError`` or ``ValueError`` as
    :class:`subprocess.Popen` does. *cwd* may be a :class:`TempArea`.
    """
    _vet_argv("local.spawn", argv, None)
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=_cwd(cwd),
        env=None if env is None else dict(env),
        start_new_session=detach,
    )
    # The child is not waited for. Dropping the handle of a running child makes Popen
    # warn and queue it to be reaped by the next subprocess call, which is what we want.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ResourceWarning)
        del proc


def _substitute(value: Any, directory: Path, found: list[int]) -> Any:
    if value is HANDOFF_PATH:
        found[0] += 1
        return directory
    if isinstance(value, tuple):
        items = [_substitute(v, directory, found) for v in value]
        return type(value)(*items) if hasattr(value, "_fields") else type(value)(items)
    if isinstance(value, list):
        return type(value)([_substitute(v, directory, found) for v in value])
    if isinstance(value, defaultdict):
        out = type(value)(value.default_factory)
        for key, v in value.items():
            out[key] = _substitute(v, directory, found)
        return out
    if isinstance(value, dict):
        return type(value)((key, _substitute(v, directory, found)) for key, v in value.items())
    return value


class Handoff:
    """The directory of one kind, handed to a callable that needs a path."""

    def __init__(self, k: Kind, path: Path, anchor: Path) -> None:
        self._k = k
        self._path = path
        self._anchor = anchor

    def call(self, target: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        """Call *target* with every :data:`HANDOFF_PATH` replaced by the kind's directory.

        The sentinel is replaced at the top level of the arguments and inside
        any list, tuple or dict among them (their types are kept), and refuses
        when there is none. The directory is a :class:`Path`
        and exists, with the kind's mode, when *target* runs.
        """
        found = [0]
        new_args = [_substitute(a, self._path, found) for a in args]
        new_kw = {key: _substitute(v, self._path, found) for key, v in kw.items()}
        if not found[0]:
            raise LocalRefusal("handoff.call needs HANDOFF_PATH in the arguments; none was found")
        _guard(self._k, self._path)
        _ensure_dir(self._path, private=self._k.private, root=self._anchor)
        return target(*new_args, **new_kw)

    def _sibling(self, tag: str) -> Path:
        return self._path.with_name(f"{self._path.name}.{tag}-{uuid.uuid4().hex}")

    @contextmanager
    def rebuild(self) -> Iterator[Handoff]:
        """Build the directory aside, then swap it in.

        Yields a :class:`Handoff` over a sibling scratch directory
        ``<relpath>.tmp-<uuid>``. On a clean exit the live directory is renamed to
        ``<relpath>.old-<uuid>``, the scratch one is renamed into place and the old one is
        removed (a failed second rename puts the old one back). On an exception the
        scratch directory is removed and the live one is untouched.
        """
        _guard(self._k, self._path)
        scratch = self._sibling("tmp")
        _ensure_dir(scratch, private=self._k.private, root=self._anchor)
        try:
            yield Handoff(self._k, scratch, self._anchor)
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        old: Path | None = None
        if os.path.lexists(self._path):
            old = self._sibling("old")
            os.rename(self._path, old)
        try:
            os.rename(scratch, self._path)
        except BaseException:
            if old is not None:
                os.rename(old, self._path)
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        if old is not None:
            shutil.rmtree(old, ignore_errors=True)

    def sweep_stale(self, older_than_seconds: float) -> int:
        """Remove leftover ``.tmp-*`` and ``.old-*`` siblings older than the age; count them."""
        _guard(self._k, self._path)
        prefixes = (f"{self._path.name}.tmp-", f"{self._path.name}.old-")
        try:
            entries = list(os.scandir(self._path.parent))
        except (FileNotFoundError, NotADirectoryError):
            return 0
        now = time.time()
        removed = 0
        for entry in entries:
            if not entry.name.startswith(prefixes):
                continue
            try:
                if now - entry.stat(follow_symlinks=False).st_mtime < older_than_seconds:
                    continue
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.unlink(entry.path)
            except FileNotFoundError:
                continue
            removed += 1
        return removed


def handoff(name: str, *, cache_dir: Path | str | None = None) -> Handoff:
    """The only way a path reaches code: hand the directory kind *name* to a callable."""
    k = _need(name, "handoff", shape="dir", what="handoff")
    return Handoff(k, _locate(k, cache_dir), cache_root(cache_dir))


@dataclass(frozen=True)
class ChildInfo:
    """One entry of a directory kind: its name and the bytes the disk allocated for it."""

    name: str
    is_dir: bool
    allocated_bytes: int


@dataclass(frozen=True)
class DirInfo:
    """What :func:`dir_info` found: whether the directory exists, is empty, and its children."""

    exists: bool
    empty: bool
    children: tuple[ChildInfo, ...]


def _allocated(entry: os.DirEntry[str]) -> int:
    st = entry.stat(follow_symlinks=False)
    total = st.st_blocks * 512
    if entry.is_dir(follow_symlinks=False):
        try:
            with os.scandir(entry.path) as it:
                total += sum(_allocated(child) for child in it)
        except OSError:
            pass
    return total


def dir_info(
    name: str, *, cache_dir: Path | str | None = None, child: str | None = None
) -> DirInfo:
    """Describe the directory kind *name* without creating anything.

    Children are listed by name, with the bytes allocated to each (a directory's is the
    sum of what is below it; links are not followed). A missing directory is
    ``DirInfo(False, True, ())``.

    With *child*, the listing is of ``<kind dir>/<child>`` instead: one plain name (no
    path parts, no leading dot), and a link in its place is refused, so the listing can
    never leave the kind's directory. A missing *child* reads as a missing directory.
    """
    k = _need(name, "handoff", shape="dir", what="dir_info")
    path = _locate(k, cache_dir)
    if child is not None:
        path = path / _check_name(child)
        if path.is_symlink():
            raise KindError(f"child {child!r} of kind {name!r} is a link; it is not followed")
    try:
        with os.scandir(path) as it:
            children = tuple(
                sorted(
                    (ChildInfo(e.name, e.is_dir(follow_symlinks=False), _allocated(e)) for e in it),
                    key=lambda c: c.name,
                )
            )
    except (FileNotFoundError, NotADirectoryError):
        return DirInfo(False, True, ())
    return DirInfo(True, not children, children)


def ensure_cache_root(cache_dir: Path | str | None = None) -> Path:
    """Create the cache root (``0700``, only when absent) and return it.

    An existing root is never tightened: it is shared with non-private kinds.
    """
    root = cache_root(cache_dir)
    _refuse_in_store("cache root", root)
    root.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# host files and directories (home-anchored kinds)
# ---------------------------------------------------------------------------


class HostFile:
    """A file of a host kind (under the home directory or an XDG or Claude directory).

    Destructive operations exist only here, on a registered kind: there is no function in
    this module that removes an arbitrary path.
    """

    def __init__(self, k: Kind, path: Path, *, writable: bool) -> None:
        self._k = k
        self._path = path
        self._writable = writable

    def _need_writable(self, what: str) -> None:
        if not self._writable:
            raise KindError(f"kind {self._k.name!r} is read-only; it cannot {what}")

    def probe(self) -> PathProbe:
        return probe(self._path)

    def read(self, max_bytes: int | None = None) -> bytes | None:
        """The file's bytes (at most *max_bytes*), or ``None`` when it is absent."""
        try:
            with self._path.open("rb") as fh:
                return fh.read() if max_bytes is None else fh.read(max_bytes)
        except FileNotFoundError:
            return None

    def write(self, data: bytes | str) -> None:
        """Replace the file atomically; parents are created, a private kind's file is ``0600``."""
        self._need_writable("write")
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        _guard(self._k, self._path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(self._path, payload, private=self._k.private, guard=_guard_label(self._k))

    def remove(self) -> bool:
        """Remove the file, or the symlink itself; ``False`` when nothing is there.

        Never follows a link and never removes a directory (that is refused).
        """
        self._need_writable("remove")
        _guard(self._k, self._path)
        return _remove_file(self._path, f"kind {self._k.name!r}")


class _ReadOnlyExport(Export):
    """A file of a read-only host directory: the read side of :class:`Export` only."""

    def write(self, data: bytes | str, *, private: bool = False) -> None:
        raise KindError("this file belongs to a read-only directory kind; it cannot be written")

    def append(self, data: bytes | str) -> None:
        raise KindError("this file belongs to a read-only directory kind; it cannot be appended to")

    def create_only(self, data: bytes | str, *, private: bool = False) -> None:
        raise KindError("this file belongs to a read-only directory kind; it cannot be written")

    def swap(self, data: bytes | str, *, expect: str | None) -> None:
        raise KindError("this file belongs to a read-only directory kind; it cannot be written")

    def delete(self) -> bool:
        raise KindError("this file belongs to a read-only directory kind; it cannot be deleted")


def _glob_segments(pattern: str, *, most: int, what: str) -> list[str]:
    segments = pattern.split("/")
    if not 1 <= len(segments) <= most or any(
        not seg or seg in (".", "..") or "\x00" in seg or "\\" in seg for seg in segments
    ):
        raise KindError(
            f"{what} {pattern!r} must be {most} or fewer plain segments: "
            "no empty part, no '.' or '..', no leading '/'"
        )
    return segments


class HostDir:
    """A directory of a host kind. Listing is one or two levels deep; links are followed as
    they are for the readers of these directories today (a linked project directory counts)."""

    def __init__(self, k: Kind, path: Path, *, writable: bool) -> None:
        self._k = k
        self._path = path
        self._writable = writable

    def _need_writable(self, what: str) -> None:
        if not self._writable:
            raise KindError(f"kind {self._k.name!r} is read-only; it cannot {what}")

    def probe(self) -> PathProbe:
        return probe(self._path)

    def ensure(self) -> bool:
        """Create the directory (and its parents); ``True`` when it was created now."""
        self._need_writable("ensure")
        _guard(self._k, self._path)
        if self._path.is_dir():
            return False
        self._path.mkdir(mode=_PRIVATE_DIR_MODE if self._k.private else 0o777, parents=True)
        return True

    def remove_if_empty(self) -> bool:
        """Remove the kind's own directory, only when empty; ``False`` when absent or not empty.

        A symlink at that name, or anything that is not a directory, is refused.
        """
        self._need_writable("remove_if_empty")
        _guard(self._k, self._path)
        try:
            parent_fd = _open_parent(self._path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        try:
            _refuse_dir_in_store(f"kind {self._k.name!r}", parent_fd)
            try:
                st = os.stat(self._path.name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if stat.S_ISLNK(st.st_mode):
                raise LocalRefusal(
                    f"kind {self._k.name!r}: {self._path} is a symlink; refusing to remove it"
                )
            if not stat.S_ISDIR(st.st_mode):
                raise LocalRefusal(f"kind {self._k.name!r}: {self._path} is not a directory")
            try:
                os.rmdir(self._path.name, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                    return False
                raise
            return True
        finally:
            os.close(parent_fd)

    def _scan(self, directory: Path) -> Sequence[os.DirEntry[str]]:
        try:
            with os.scandir(directory) as it:
                return list(it)
        except (FileNotFoundError, NotADirectoryError):
            return []

    def list(self, pattern: str = "*", *, dirs: bool = False) -> list[str]:
        """Names matching *pattern* one level down: files, or directories with ``dirs=True``."""
        _glob_segments(pattern, most=1, what="list pattern")
        return sorted(
            e.name
            for e in self._scan(self._path)
            if fnmatch.fnmatchcase(e.name, pattern) and (e.is_dir() if dirs else e.is_file())
        )

    def find(self, pattern: str) -> builtins.list[str]:
        """Files matching *pattern* at most two levels down, as ``name`` or ``dir/name``.

        ``"*/x.jsonl"`` is the files called ``x.jsonl`` one directory in. (This is the
        ``glob`` of the design, renamed because the boundary lint treats the method name
        ``glob`` on any receiver as a direct path access.)
        """
        segments = _glob_segments(pattern, most=2, what="find pattern")
        if len(segments) == 1:
            return sorted(
                e.name
                for e in self._scan(self._path)
                if fnmatch.fnmatchcase(e.name, segments[0]) and e.is_file()
            )
        found: list[str] = []
        for outer in self._scan(self._path):
            if not (fnmatch.fnmatchcase(outer.name, segments[0]) and outer.is_dir()):
                continue
            for inner in self._scan(Path(outer.path)):
                if fnmatch.fnmatchcase(inner.name, segments[1]) and inner.is_file():
                    found.append(f"{outer.name}/{inner.name}")
        return sorted(found)

    def file(self, name: str) -> Export:
        """A file below the directory (``name`` or ``dir/name``), for reading only."""
        segments = _glob_segments(name, most=2, what="file name")
        return _ReadOnlyExport(self._path.joinpath(*segments))


def _host_need(name: str, apis: tuple[str, str], *, shape: str) -> tuple[Kind, bool]:
    k = kind(name)
    present = [api for api in apis if api in k.apis]
    if not present:
        raise KindError(
            f"kind {name!r} is not registered for {apis[0]}; it allows {sorted(k.apis)}"
        )
    if k.anchor not in HOST_ANCHORS:
        raise KindError(f"kind {name!r} is not a host kind; use its own accessor")
    if k.shape != shape:
        raise KindError(f"kind {name!r} is a {k.shape} kind; it needs a {shape} kind")
    return k, present[0] == apis[0]


def host_file(
    name: str, *, home: Path | str | None = None, key: str | None = None
) -> HostFile:
    """The file of the host kind *name*.

    *home* replaces the home directory (for a test, or a caller that takes a ``home``
    argument); when it is given the XDG and Claude environment variables are ignored, so a
    test can never reach the real home. A path inside a store location is refused. A kind
    whose relpath names ``{key}`` takes *key*.
    """
    k, writable = _host_need(name, ("host_file", "host_file_read"), shape="file")
    path = _host_location(k, home=home, key=key)
    _guard(k, path)
    return HostFile(k, path, writable=writable)


def host_dir(
    name: str, *, home: Path | str | None = None, root: Path | str | None = None
) -> HostDir:
    """The directory of the host kind *name*.

    *root* replaces a read-only directory kind's location (a caller-supplied
    ``projects_root``); a kind that can be written to, removed or ensured rejects it.
    """
    k, writable = _host_need(name, ("host_dir", "host_dir_read"), shape="dir")
    if root is not None and writable:
        raise KindError(f"kind {name!r} is writable; it does not accept root=")
    path = _host_location(k, home=home, root=root)
    _guard(k, path)
    return HostDir(k, path, writable=writable)
