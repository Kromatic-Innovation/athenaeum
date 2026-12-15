# SPDX-License-Identifier: Apache-2.0
"""Screen raw intake first in a run, and hold unscreened raw files out of commits (athenaeum#3178).

Other programs write raw intake directly. Before this module the first thing a
compile run did with such a file was commit it (the pre-processing snapshot and
the snapshot that precedes a sync stage the whole knowledge directory), while
value routing ran later and changed only the in-memory copy: a routed value
stayed in the raw file, was committed and could be pushed.

Two mechanisms, one module:

* :func:`screen_raw_intake` is the screening phase. It runs at the very start of
  a run, before any commit. For every raw file not yet screened it applies the
  same screen ``remember`` applies at write time
  (:func:`athenaeum.storage.value_routing.screen_note_for_intake`: free-text value
  routing, discard, declared-field rules). The vault record is written first,
  then the raw file is replaced atomically with the screened text, then the file
  is marked screened. A file that cannot be screened without being processed (no
  declared page type on an installation that routes or discards a whole page
  type, or a declared type that is itself routed or discarded whole) is not
  rewritten; it stays unscreened until it has been processed.
* :func:`make_raw_hold` is the hold. With ``librarian.hold_unscreened_raw`` on
  (the default) and at least one routing or discard rule configured, it names the
  raw files a whole-directory commit must leave out: those neither screened nor
  processed. :func:`athenaeum.storage.open_store` registers it with
  :mod:`athenaeum.storage`, whose whole-directory commits honour it. With no rule,
  or the setting off, nothing is registered and every commit is exactly what it
  was.

Screened state is a per-installation ledger of ``relative path -> sha256 of the
screened bytes`` in the cache directory, never a second copy of a file and never
a value. A file whose bytes no longer match its entry (another program wrote it
again) is unscreened again. Losing the ledger loses nothing: screening a screened
file changes nothing, so the next run re-marks it.

Raw intake addressed to a shared store (``raw/_stores/``), answer files
(``raw/answers/``) and sources named in ``librarian.non_intake_sources`` are not
screened and not held: the first two are records other installs wait for, the
last is a tool's operational artifacts, not intake.

Layering: L4 domain/pipeline. Imports :mod:`athenaeum.config` (L2) and
:mod:`athenaeum.storage` (L1) and, by name at call time,
:mod:`athenaeum.sensitivity_routing`. Every file, git and process access goes
through :mod:`athenaeum.storage`.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import (
    StorageConfigError,
    resolve_cache_dir,
    resolve_hold_unscreened_raw,
    resolve_non_intake_sources,
    resolve_raw_file_max_bytes,
    resolve_sensitivity_routing,
    resolve_storage_mapping,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import (
    STORE_RAW_DIRNAME,
    BackendKeyError,
    ConflictError,
    HistoryError,
    available_adapters,
    configured_routes,
    dir_view,
    has_repository,
    local,
    repository,
    repository_root,
    set_raw_hold,
)

#: A raw hold: the repository root and the changed paths under ``raw/`` in, the
#: paths a whole-directory commit must leave out, out.
RawHold = Callable[[Path, "list[str]"], "list[str]"]

#: What a read or write through the storage package can refuse besides ``OSError``.
_STORAGE_ERRORS = (OSError, local.LocalRefusal, BackendKeyError, ConflictError)

log = logging.getLogger(__name__)

__all__ = [
    "HoldMessage",
    "committed_raw_with_values",
    "emit_hold_messages",
    "install_raw_hold",
    "RawRewrite",
    "RawScreenReport",
    "hold_active",
    "hold_messages",
    "hold_requested",
    "make_raw_hold",
    "mark_processed",
    "raw_screen_ledger_path",
    "register_raw_root",
    "rules_configured",
    "screen_raw_intake",
    "unscreened_raw_files",
    "whole_page_types",
]

RAW_DIRNAME = "raw"
ANSWERS_SOURCE = "answers"
LEDGER_DIRNAME = "raw-screened"
STATE_SCREENED = "screened"
STATE_PROCESSED = "processed"

NOTICE_TEXT = (
    "Raw notes are not snapshotted before they are processed. Routed or discarded "
    "values are screened out of history and kept only in their vault, or nowhere "
    "for a discard."
)
HOLD_OFF_WARNING_TEXT = (
    "librarian.hold_unscreened_raw is off and raw intake is kept in a git working "
    "tree: routed or discarded values can leak into that history."
)
#: The class listed for a committed raw path whose history this caller may not read.
REFUSED_CLASS = "history not readable by this caller: run as the owner"
REACH_TEXT = (
    "Anything else that commits or copies the knowledge directory can capture a raw "
    "file before it is screened, and a value already committed stays in history."
)


# ---------------------------------------------------------------------------
# What is configured
# ---------------------------------------------------------------------------


def rules_configured(config: dict[str, Any] | None) -> bool:
    """True when at least one routing or discard rule is configured.

    A rule is ``sensitivity.routing.enabled`` (value routing) or any
    ``storage.routes`` entry (a field, page-type or class route, or a discard). A
    configuration that cannot be read counts as configured: the hold then errs
    toward keeping values out of commits.
    """
    try:
        if resolve_sensitivity_routing(config).get("enabled", False):
            return True
    except ValueError:
        return True
    try:
        return bool(configured_routes(config))
    except StorageConfigError:
        return True


def hold_requested(config: dict[str, Any] | None) -> bool:
    """``librarian.hold_unscreened_raw`` (default on); an unreadable value reads as on."""
    try:
        return resolve_hold_unscreened_raw(config)
    except StorageConfigError:
        return True


def hold_active(config: dict[str, Any] | None) -> bool:
    """The hold is on AND at least one rule exists; with no rule nothing is held."""
    return hold_requested(config) and rules_configured(config)


def whole_page_types(config: dict[str, Any] | None) -> frozenset[str]:
    """Page types a rule routes or discards whole (so a raw of that type cannot be screened).

    A ``storage.routes`` rule naming a page type with no ``fields``, and a
    ``storage.mapping`` entry whose location is outside the index.
    """
    types: set[str] = set()
    try:
        for route in configured_routes(config):
            if route.page_type is not None and route.fields is None:
                types.add(route.page_type)
        adapters = available_adapters(config)
        for page_type, adapter_name in resolve_storage_mapping(config).items():
            adapter = adapters.get(adapter_name)
            if adapter is not None and not adapter.corpus_policy.in_corpus:
                types.add(page_type)
    except StorageConfigError:
        # Rules that cannot be read: hold every raw file ("*" is no page type).
        return frozenset({"*"})
    return frozenset(types)


def _needs_processing(meta: dict[str, Any], whole: frozenset[str]) -> bool:
    """A raw that cannot be screened without being processed.

    On an installation that routes or discards a whole page type, a file with no
    declared page type (its type is only known once it is classified) and a file
    whose declared type is one of those page types.
    """
    if not whole:
        return False
    if "*" in whole:  # rules that cannot be read: every file is held
        return True
    declared = str(meta.get("type") or "").strip()
    return not declared or declared in whole


# ---------------------------------------------------------------------------
# The screened-state ledger
# ---------------------------------------------------------------------------


def _ledger_object(
    store: storage.StoreArg,
    cache_dir: Path | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> tuple[local.Area, str]:
    """The ``raw_screened`` area and the object name of *knowledge_root*'s ledger."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    key = hashlib.sha256(
        str(local.probe(Path(knowledge_dir)).resolved).encode("utf-8")
    ).hexdigest()[:16]
    return local.area("raw_screened", cache_dir=resolve_cache_dir(cache_dir)), f"{key}.json"


def raw_screen_ledger_path(
    store: storage.StoreArg | None = None,
    cache_dir: Path | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> Path:
    """The ledger file for *knowledge_root* (one per installation, in the cache dir)."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    area, name = _ledger_object(knowledge_dir, cache_dir)
    return area.locate(name)


def _load_ledger(
    store: storage.StoreArg | None = None,
    cache_dir: Path | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> dict[str, dict[str, str]]:
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    area, name = _ledger_object(knowledge_dir, cache_dir)
    try:
        raw = _read_ledger_bytes(area, name)
    except (OSError, local.LocalRefusal):
        return {}
    return _parse_ledger(raw)


#: Bounded retries for a conflicting read-modify-write (ledger, raw file rewrite).
_MAX_RETRIES = 5


def _parse_ledger(raw: bytes | None) -> dict[str, dict[str, str]]:
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {
        rel: entry
        for rel, entry in files.items()
        if isinstance(entry, dict) and isinstance(entry.get("sha"), str)
    }


def _read_ledger_bytes(area: local.Area, name: str) -> bytes | None:
    try:
        return area.read(name)
    except FileNotFoundError:
        return None


def _save_ledger(
    store: storage.StoreArg,
    cache_dir: Path | None,
    ledger: dict[str, dict[str, str]],
    *,
    expect: bytes | None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Write *ledger* only if the stored ledger still holds *expect* (``None``: absent).

    The raw-screened area has no versioned put, so this re-reads and compares just
    before the write (the version is the bytes themselves). Raises ``ConflictError``
    when the ledger changed since it was read. Storage gap: see the PR note on
    ``Area.put(expect=...)``; until then a write landing inside the re-read-to-write
    window is not detected.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    area, name = _ledger_object(knowledge_dir, cache_dir)
    if _read_ledger_bytes(area, name) != expect:
        raise ConflictError(f"the raw-screened ledger {name} changed since it was read")
    text = json.dumps({"version": 1, "files": ledger}, sort_keys=True, indent=0) + "\n"
    area.put(name, text.encode("utf-8"))


def _update_ledger(
    store: storage.StoreArg,
    cache_dir: Path | None,
    apply: Callable[[dict[str, dict[str, str]]], None],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Read the ledger, ``apply`` the change to it, and write it back versioned.

    On a conflicting write the ledger is re-read and *apply* runs again against the
    fresh content (never a replay of the stale copy), up to ``_MAX_RETRIES`` times;
    then ``ConflictError`` propagates. Refusals (``LocalRefusal``) propagate too.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    area, name = _ledger_object(knowledge_dir, cache_dir)
    for attempt in range(_MAX_RETRIES):
        raw = _read_ledger_bytes(area, name)
        ledger = _parse_ledger(raw)
        apply(ledger)
        try:
            _save_ledger(knowledge_dir, cache_dir, ledger, expect=raw)
            return
        except ConflictError:
            if attempt == _MAX_RETRIES - 1:
                raise


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


def _out_of_scope_sources(config: dict[str, Any] | None) -> frozenset[str]:
    return frozenset({ANSWERS_SOURCE, STORE_RAW_DIRNAME, *resolve_non_intake_sources(config)})


#: Raw roots other than ``<knowledge root>/raw`` that a run was pointed at with
#: ``--raw-root`` and that sit inside the knowledge root, by resolved knowledge
#: root. Set by :func:`register_raw_root`, read by every scope check.
_EXTRA_RAW_ROOTS: dict[Path, set[str]] = {}


def register_raw_root(
    store: storage.StoreArg,
    raw_root: Path | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Record a run's own raw root so it is screened and held like ``raw/``.

    Ignored when it is the default ``raw/`` or lies outside the knowledge root
    (nothing there is in the repository a commit would capture).
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if raw_root is None:
        return
    root = local.probe(Path(knowledge_dir)).resolved
    try:
        rel = local.probe(Path(raw_root)).resolved.relative_to(root).as_posix()
    except ValueError:
        return
    if rel and rel != RAW_DIRNAME:
        _EXTRA_RAW_ROOTS.setdefault(root, set()).add(rel)


def _prefixes(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[str]:
    """Repository-relative raw roots: ``raw`` and any registered extra one."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    return [
        RAW_DIRNAME,
        *sorted(_EXTRA_RAW_ROOTS.get(local.probe(Path(knowledge_dir)).resolved, ())),
    ]


def _in_scope(rel: str, excluded: frozenset[str], prefixes: list[str]) -> bool:
    for prefix in prefixes:
        if not rel.startswith(prefix + "/"):
            continue
        rest = rel[len(prefix) + 1 :].split("/")
        # A file directly in the raw root has no source directory; it is still intake.
        return len(rest) == 1 or rest[0] not in excluded
    return False


def _ref_for(rel: str, prefixes: list[str]) -> str:
    """``RawFile.ref`` for a raw path: ``<source>/<file name>``."""
    for prefix in prefixes:
        if rel.startswith(prefix + "/"):
            rest = rel[len(prefix) + 1 :].split("/")
            return f"{rest[0]}/{rest[-1]}" if len(rest) >= 2 else rest[-1]
    return rel.rsplit("/", 1)[-1]


def _iter_raw_files(
    store: storage.StoreArg,
    excluded: frozenset[str],
    prefixes: list[str],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[str]:
    """Raw files as names relative to *knowledge_root*, in listing order; no link is followed."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    view = dir_view(knowledge_dir)
    found: list[str] = []
    for prefix in prefixes:
        if not local.probe(knowledge_dir / prefix).is_dir:
            continue
        for meta in view.files.list(prefix + "/"):
            name = meta.key.name
            rest = name[len(prefix) + 1 :].split("/")
            if len(rest) > 1 and rest[0] in excluded:
                continue
            if local.probe(knowledge_dir / name).is_symlink:
                continue  # git tracks the link, not what it points at
            found.append(name)
    return found


# ---------------------------------------------------------------------------
# The screening phase
# ---------------------------------------------------------------------------


@dataclass
class RawRewrite:
    """One raw file the screen replaced: what keyed records need to follow it."""

    rel: str
    ref: str
    old_text: str
    new_text: str
    old_fingerprint: str
    new_fingerprint: str


@dataclass
class RawScreenReport:
    """The outcome of one screening phase. Paths only, never a value."""

    active: bool = False
    hold_on: bool = False
    scanned: int = 0
    already: int = 0
    screened: int = 0
    rewritten: list[RawRewrite] = field(default_factory=list)
    needs_processing: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    @property
    def unscreened(self) -> list[str]:
        """Every raw file still neither screened nor processed, sorted."""
        return sorted({*self.needs_processing, *self.failed})

    def profile_fields(self) -> dict[str, object]:
        """The run-summary tokens: counts, and with the hold off, each file named."""
        fields: dict[str, object] = {
            "reason": "completed",
            "scanned": self.scanned,
            "screened": self.screened,
            "rewritten": len(self.rewritten),
        }
        if self.hold_on:
            fields["held"] = len(self.unscreened)
            fields["failed"] = len(self.failed)
        else:
            fields["unscreened_staged"] = ",".join(self.unscreened) if self.unscreened else "none"
        return fields


def atomic_write_text(
    store: storage.StoreArg,
    rel: str,
    text: str,
    *,
    expect: str,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Replace the raw file *rel* with *text* atomically, only if it is still at *expect*.

    The one place a screened raw file is rewritten (the name is the seam
    ``tests/test_3178_raw_screen_hold.py`` interrupts). It neither screens nor
    marks the file adopted, so a crash before the ledger save leaves it unmarked.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    dir_view(knowledge_dir).files.put(rel, text.encode("utf-8"), expect=expect)


def _fingerprint(
    store: storage.StoreArg,
    rel: str,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> str:
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    try:
        stamp = dir_view(knowledge_dir).files.stamp(rel)
    except _STORAGE_ERRORS:
        return ""
    return "" if stamp is None else f"{stamp.size}:{stamp.mtime_ns}"


def screen_raw_intake(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
    raw_root: Path | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> RawScreenReport:
    """Screen every raw file not yet screened; return what happened.

    Inactive (nothing read, nothing written) unless a routing or discard rule is
    configured. Per file: vault write first (inside the screen), then the atomic
    replace, then the ledger mark. A failure of any step leaves the raw file as
    it was, unscreened, and names it in the report.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    report = RawScreenReport()
    register_raw_root(knowledge_dir, raw_root)
    if not rules_configured(config):
        return report
    report.active = True
    report.hold_on = hold_requested(config)
    knowledge_dir = Path(knowledge_dir)
    ledger = _load_ledger(knowledge_dir, cache_dir)
    view = dir_view(knowledge_dir)
    whole = whole_page_types(config)
    excluded = _out_of_scope_sources(config)
    max_bytes = resolve_raw_file_max_bytes(config)
    # athenaeum#3523: the storage package's intake screen, by this call's config.
    screen_note_for_intake = storage.screen_note_for_intake

    present: set[str] = set()
    prefixes = _prefixes(knowledge_dir)
    marked: dict[str, dict[str, str]] = {}

    def screen_one(rel: str) -> bool:
        """One plan-and-apply pass over *rel*; ``True`` means re-plan (it changed under us)."""
        try:
            meta_now = view.files.meta(rel)
            data = view.files.read(rel)
            if meta_now is None or data is None:
                raise FileNotFoundError(rel)
        except _STORAGE_ERRORS:
            report.failed.append(rel)
            log.warning("raw screening: %s could not be read; it stays unscreened", rel)
            return False
        digest = _sha(data)
        entry = ledger.get(rel)
        if entry is not None and entry.get("sha") == digest:
            report.already += 1
            return False
        if max_bytes and len(data) > max_bytes:
            report.failed.append(rel)
            log.warning("raw screening: %s is over the per-file limit; it stays unscreened", rel)
            return False
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            report.failed.append(rel)
            log.warning("raw screening: %s is not UTF-8 text; it stays unscreened", rel)
            return False
        meta, _body = parse_frontmatter(text)
        if _needs_processing(meta, whole):
            report.needs_processing.append(rel)
            return False
        rewrite: RawRewrite | None = None
        try:
            screened_text = screen_note_for_intake(
                text, raw_ref=f"raw:{rel}", config=config, knowledge_root=knowledge_dir
            )
            if screened_text != text:
                old_fp = _fingerprint(knowledge_dir, rel)
                atomic_write_text(knowledge_dir, rel, screened_text, expect=meta_now.version)
                rewrite = RawRewrite(
                    rel=rel,
                    ref=_ref_for(rel, prefixes),
                    old_text=text,
                    new_text=screened_text,
                    old_fingerprint=old_fp,
                    new_fingerprint=_fingerprint(knowledge_dir, rel),
                )
                digest = _sha(screened_text.encode("utf-8"))
        except (ConflictError, local.LocalRefusal) as exc:
            if isinstance(exc, ConflictError):
                return True  # the file changed since it was read: re-plan on a fresh read
            raise  # a refusal on a write path is surfaced, not recorded as a failed file
        except Exception as exc:  # noqa: BLE001 - any failure leaves the file unscreened
            report.failed.append(rel)
            log.warning(
                "raw screening: %s was not screened (%s); it is unscreened and unchanged",
                rel,
                type(exc).__name__,
            )
            return False
        if rewrite is not None:
            report.rewritten.append(rewrite)
        ledger[rel] = marked[rel] = {"sha": digest, "state": STATE_SCREENED}
        report.screened += 1
        return False

    for rel in _iter_raw_files(knowledge_dir, excluded, prefixes):
        present.add(rel)
        report.scanned += 1
        for _attempt in range(_MAX_RETRIES):
            if not screen_one(rel):
                break
        else:
            report.failed.append(rel)
            log.warning("raw screening: %s kept changing while screened; it stays unscreened", rel)

    gone = [r for r in ledger if r not in present]

    def apply(fresh: dict[str, dict[str, str]]) -> None:
        # Re-applied on every fresh read: only this pass's own changes, so a
        # concurrent mark_processed entry is kept.
        fresh.update(marked)
        for rel in gone:
            fresh.pop(rel, None)

    try:
        _update_ledger(knowledge_dir, cache_dir, apply)
    except OSError:
        log.warning("raw screening: the screened-state ledger could not be written")
    return report


def unscreened_raw_files(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[str]:
    """Raw files whose current bytes are neither marked screened nor processed. Read-only.

    Empty when no routing or discard rule is configured (nothing screens, so
    nothing is unscreened). Reads the files and the ledger; writes neither.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not rules_configured(config):
        return []
    knowledge_dir = Path(knowledge_dir)
    ledger = _load_ledger(knowledge_dir, cache_dir)
    view = dir_view(knowledge_dir)
    found: list[str] = []
    prefixes = _prefixes(knowledge_dir)
    for rel in _iter_raw_files(knowledge_dir, _out_of_scope_sources(config), prefixes):
        try:
            data = view.files.read(rel)
            if data is None:
                raise FileNotFoundError(rel)
            digest = _sha(data)
        except _STORAGE_ERRORS:
            found.append(rel)
            continue
        entry = ledger.get(rel)
        if entry is None or entry.get("sha") != digest:
            found.append(rel)
    return found


def mark_processed(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    path: Path,
    *,
    cache_dir: Path | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> bool:
    """Record that a raw file that could not be screened has now been processed.

    Only a file that needed processing to be screened is marked; one whose
    screening failed stays held until a later run screens it (processing it does
    not remove a value from the file). Returns whether the file was marked.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not hold_active(config):
        return False
    knowledge_dir = Path(knowledge_dir)
    try:
        rel = (
            local.probe(Path(path))
            .resolved.relative_to(local.probe(knowledge_dir).resolved)
            .as_posix()
        )
        data = dir_view(knowledge_dir).files.read(rel)
        if data is None:
            return False
        text = data.decode("utf-8")
    except (*_STORAGE_ERRORS, ValueError):
        return False
    if not _in_scope(rel, _out_of_scope_sources(config), _prefixes(knowledge_dir)):
        return False
    meta, _body = parse_frontmatter(text)
    if not _needs_processing(meta, whole_page_types(config)):
        return False
    entry = {"sha": _sha(data), "state": STATE_PROCESSED}

    def apply(fresh: dict[str, dict[str, str]]) -> None:
        fresh[rel] = entry

    try:
        _update_ledger(knowledge_dir, cache_dir, apply)
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# The hold
# ---------------------------------------------------------------------------


def make_raw_hold(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> RawHold:
    """The hold :mod:`athenaeum.storage.filestore` consults before a whole-directory commit.

    Given the repository root and the changed paths under ``raw/``, returns those
    that are in scope and whose current bytes are neither marked screened nor
    marked processed. Reads only the files git reports as changed.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    knowledge_dir = Path(knowledge_dir)
    excluded = _out_of_scope_sources(config)

    def hold(repo: Path, rel_paths: list[str]) -> list[str]:
        ledger = _load_ledger(knowledge_dir)
        view = dir_view(repo)
        held: list[str] = []
        for rel in rel_paths:
            if not _in_scope(rel, excluded, _prefixes(knowledge_dir)):
                continue
            here = local.probe(Path(repo) / rel)
            if here.is_symlink or not here.is_file:
                continue
            try:
                data = view.files.read(rel)
                if data is None:
                    raise FileNotFoundError(rel)
                digest = _sha(data)
            except _STORAGE_ERRORS:
                held.append(rel)  # cannot prove it screened
                continue
            entry = ledger.get(rel)
            if entry is None or entry.get("sha") != digest:
                held.append(rel)
        return held

    return hold


# ---------------------------------------------------------------------------
# The notice and the warnings (one function, two readers)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldMessage:
    """One message: ``kind`` is ``notice`` or ``warning``."""

    kind: str
    text: str


def raw_in_git_tree(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> bool:
    """True when raw intake sits inside a git working tree (any ancestor holds ``.git``)."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    return repository_root(Path(knowledge_dir) / RAW_DIRNAME) is not None


def knowledge_dir_is_git_repo(
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> bool:
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    return has_repository(Path(knowledge_dir))


def hold_messages(
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[HoldMessage]:
    """The hold notice and warnings for an installation, in print order.

    The one source both the rule-load path (a run) and ``athenaeum storage
    status`` print from. Empty when no routing or discard rule is configured.

    * Hold on and a rule configured: the notice.
    * Hold off and a rule configured, raw intake kept in a git working tree: the
      hold-off warning.
    * Either way, raw intake inside a git working tree or a knowledge directory
      that is not a git repository: the reach warning.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not rules_configured(config):
        return []
    messages: list[HoldMessage] = []
    in_tree = raw_in_git_tree(knowledge_dir)
    if hold_requested(config):
        messages.append(HoldMessage("notice", NOTICE_TEXT))
    elif in_tree:
        messages.append(HoldMessage("warning", HOLD_OFF_WARNING_TEXT))
    if in_tree or not knowledge_dir_is_git_repo(knowledge_dir):
        messages.append(HoldMessage("warning", REACH_TEXT))
    return messages


def committed_raw_with_values(
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[tuple[str, list[str]]]:
    """Raw files whose committed text holds a routed or discarded value: ``(path, classes)``.

    Reads each tracked raw file as committed at ``HEAD`` and names the classes a
    screen would act on in it (:func:`athenaeum.sensitivity_routing.routed_classes_in`),
    never a value. Only the latest committed version of a path is read: an
    earlier version that a later commit replaced is not listed. Empty when no
    rule is configured or the directory is not a git repository.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not rules_configured(config):
        return []
    routed_classes_in = importlib.import_module("athenaeum.sensitivity_routing").routed_classes_in
    knowledge_dir = Path(knowledge_dir)
    excluded = _out_of_scope_sources(config)
    found: list[tuple[str, list[str]]] = []
    prefixes = _prefixes(knowledge_dir)
    repo = repository(knowledge_dir) if has_repository(knowledge_dir) else None
    if repo is None:
        return []
    tracked: list[str] = []
    for prefix in prefixes:
        try:
            tracked.extend(repo.tracked_paths(prefix))
        except HistoryError:
            continue
        except PermissionError:  # storage's AccessDenied; importing it would grow an import cycle
            # Fail closed: history that cannot be read is reported, never read as clean.
            found.append((prefix, [REFUSED_CLASS]))
    for rel in sorted(tracked):
        if not _in_scope(rel, excluded, prefixes):
            continue
        try:
            raw = repo.read_path_at(rel, "HEAD")
        except HistoryError:
            continue
        except PermissionError:  # storage's AccessDenied; importing it would grow an import cycle
            found.append((rel, [REFUSED_CLASS]))
            continue
        text = "" if raw is None else raw.decode("utf-8", errors="replace")
        if not text:
            continue
        classes = routed_classes_in(text, config=config)
        if classes:
            found.append((rel, classes))
    return found


_EMITTED: set[tuple[str, str]] = set()


def emit_hold_messages(
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[HoldMessage]:
    """Log :func:`hold_messages` once per process and knowledge root; return them."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    messages = hold_messages(config, knowledge_dir)
    for message in messages:
        key = (str(local.probe(Path(knowledge_dir)).resolved), message.text)
        if key in _EMITTED:
            continue
        _EMITTED.add(key)
        log.warning("%s", message.text)
    return messages


def install_raw_hold(
    config: dict[str, Any] | None,
    store: storage.StoreArg | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Register the hold with the store when it is active, clear it when it is not.

    A ``config`` of ``None`` leaves whatever is registered alone: a caller with no
    configuration to hand must not undo a hold the run installed.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if config is None:
        return
    hold = make_raw_hold(knowledge_dir, config) if hold_active(config) else None
    set_raw_hold(knowledge_dir, hold)

