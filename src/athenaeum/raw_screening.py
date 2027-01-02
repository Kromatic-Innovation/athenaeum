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
* :func:`athenaeum.storage.raw_hold.make_raw_hold` is the hold. With
  ``librarian.hold_unscreened_raw`` on (the default) and at least one routing or
  discard rule configured, it names the raw files a whole-directory commit
  must leave out: those neither screened nor processed.
  :func:`athenaeum.storage.open_store` registers it with :mod:`athenaeum.storage`,
  whose whole-directory commits honour it. With no rule, or the setting off,
  nothing is registered and every commit is exactly what it was.

Screened state is a per-installation ledger of ``relative path -> sha256 of the
screened bytes`` in the cache directory, never a second copy of a file and never
a value. A file whose bytes no longer match its entry (another program wrote it
again) is unscreened again. Losing the ledger loses nothing: screening a screened
file changes nothing, so the next run re-marks it.

Raw intake addressed to a shared store (``raw/_stores/``), answer files
(``raw/answers/``) and sources named in ``librarian.non_intake_sources`` are not
screened and not held: the first two are records other installs wait for, the
last is a tool's operational artifacts, not intake.

Layering: L4 domain/pipeline. Imports the settings modules (L2) and
:mod:`athenaeum.storage` (L1) and :mod:`athenaeum.sensitivity_routing`. Every
file, git and process access goes through :mod:`athenaeum.storage`.
"""

from __future__ import annotations

import functools
import json
import logging
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from athenaeum import sensitivity_routing, storage
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.config_core import StorageConfigError
from athenaeum.intake_settings import resolve_raw_file_max_bytes
from athenaeum.models import parse_frontmatter
from athenaeum.page_labels import held_back
from athenaeum.privacy_rules import PageRules
from athenaeum.storage import (
    ConflictError,
    HistoryError,
    available_adapters,
    configured_routes,
    dir_view,
    fold_type,
    has_repository,
    hold_active,
    hold_requested,
    is_within_path,
    label_rules,
    local,
    raw_hold,
    raw_hold_for,
    repository,
    repository_root,
    rules_configured,
    set_raw_hold,
    type_needs_processing,
)
from athenaeum.storage_settings import resolve_storage_mapping

log = logging.getLogger(__name__)

__all__ = [
    "HoldMessage",
    "committed_raw_with_values",
    "emit_hold_messages",
    "install_raw_hold",
    "RawRewrite",
    "RawScreenReport",
    "hold_messages",
    "mark_processed",
    "raw_screen_ledger_path",
    "register_raw_root",
    "screen_raw_intake",
    "unscreened_raw_files",
    "whole_page_types",
]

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
#: The class listed for a committed raw file git could not read, and for a raw root whose
#: committed files git could not list.
UNREAD_CLASS = "could not be read"
UNLISTED_CLASS = "could not be listed"
UNPLACED_CLASS = "cannot be placed in the repository"
LOOP_CLASS = "is a link that leads back to itself"
MODULE_CLASS = "is in a submodule, a repository of its own"
FILTERED_CLASS = "is filtered by the parent repository"
PARENT_GIT_CLASS = "is a .git in a parent folder that git did not read"
REACH_TEXT = (
    "Anything else that commits or copies the knowledge directory can capture a raw "
    "file before it is screened, and a value already committed stays in history."
)


# ---------------------------------------------------------------------------
# What is configured
# ---------------------------------------------------------------------------


def whole_page_types(config: dict[str, Any] | None) -> frozenset[str]:
    """Page types a rule routes or discards whole (so a raw of that type cannot be screened).

    A ``storage.routes`` rule naming a page type with no ``fields``, and a
    ``storage.mapping`` entry whose location is outside the index.
    """
    types: set[str] = set()
    try:
        for route in configured_routes(config):
            if route.page_type is not None and route.fields is None:
                types.add(fold_type(route.page_type))
        adapters = available_adapters(config)
        for page_type, adapter_name in resolve_storage_mapping(config).items():
            adapter = adapters.get(adapter_name)
            if adapter is not None and not adapter.corpus_policy.in_corpus:
                types.add(fold_type(page_type))
    except StorageConfigError:
        # Rules that cannot be read: hold every raw file ("*" is no page type).
        return frozenset({"*"})
    return frozenset(types)


def _needs_processing(
    text: str, name: str, whole: frozenset[str], labels: PageRules = PageRules()
) -> bool:
    """A raw that cannot be screened without being processed.

    On an installation that routes or discards a whole page type, a file with no
    declared page type (its type is only known once it is classified) and a file
    whose declared type is one of those page types. The same holds for the label where a
    privacy rule picks pages by label (athenaeum#4486).
    """
    if labels.label_may_select(parse_frontmatter(text)[0]):
        return True
    if not whole:
        return False
    if "*" in whole:  # rules that cannot be read: every file is held
        return True
    return type_needs_processing(text, name, whole)


# ---------------------------------------------------------------------------
# The screened-state ledger
# ---------------------------------------------------------------------------


def _ledger_object(
    store: storage.StorageFacade,
    cache_dir: Path | None,
) -> tuple[local.Area, str]:
    """The ``raw_screened`` area and the object name of the store's ledger."""
    return raw_hold.ledger_object_at(store.directory(), cache_dir)


def raw_screen_ledger_path(
    store: storage.StorageFacade,
    cache_dir: Path | None = None,
) -> Path:
    """The ledger file for *store* (one per installation, in the cache dir)."""
    area, name = _ledger_object(store, cache_dir)
    return area.locate(name)


def _load_ledger(
    store: storage.StorageFacade,
    cache_dir: Path | None = None,
) -> dict[str, dict[str, str]]:
    return raw_hold.ledger_entries(*_ledger_object(store, cache_dir))


#: Bounded retries for a conflicting read-modify-write (ledger, raw file rewrite).
_MAX_RETRIES = 5


def _save_ledger(
    store: storage.StorageFacade,
    cache_dir: Path | None,
    ledger: dict[str, dict[str, str]],
    *,
    expect: bytes | None,
) -> None:
    """Write *ledger* only if the stored ledger still holds *expect* (``None``: absent).

    The raw-screened area has no versioned put, so this re-reads and compares just
    before the write (the version is the bytes themselves). Raises ``ConflictError``
    when the ledger changed since it was read. Storage gap: see the PR note on
    ``Area.put(expect=...)``; until then a write landing inside the re-read-to-write
    window is not detected.
    """
    area, name = _ledger_object(store, cache_dir)
    if raw_hold.read_ledger_bytes(area, name) != expect:
        raise ConflictError(f"the raw-screened ledger {name} changed since it was read")
    text = json.dumps({"version": 1, "files": ledger}, sort_keys=True, indent=0) + "\n"
    area.put(name, text.encode("utf-8"))


def _update_ledger(
    store: storage.StorageFacade,
    cache_dir: Path | None,
    apply: Callable[[dict[str, dict[str, str]]], None],
) -> None:
    """Read the ledger, ``apply`` the change to it, and write it back versioned.

    On a conflicting write the ledger is re-read and *apply* runs again against the
    fresh content (never a replay of the stale copy), up to ``_MAX_RETRIES`` times;
    then ``ConflictError`` propagates. Refusals (``LocalRefusal``) propagate too.
    """
    area, name = _ledger_object(store, cache_dir)
    for attempt in range(_MAX_RETRIES):
        raw = raw_hold.read_ledger_bytes(area, name)
        ledger = raw_hold.parse_ledger(raw)
        apply(ledger)
        try:
            _save_ledger(store, cache_dir, ledger, expect=raw)
            return
        except ConflictError:
            if attempt == _MAX_RETRIES - 1:
                raise


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


def register_raw_root(
    store: storage.StorageFacade,
    raw: storage.Resolved | None,
) -> None:
    """Record a run's own raw root so it is screened and held like ``raw/``.

    *raw* is the run's raw directory as a store and the location in it
    (``storage.Resolved(store, location)``). Ignored when it is
    the default ``raw/`` or lies outside the knowledge root (nothing there is in the
    repository a commit would capture).
    """
    knowledge_dir = store.directory()
    if raw is None:
        return
    raw_dir = raw.store.directory("raw", location=raw.location)
    root = local.probe(Path(knowledge_dir)).resolved
    try:
        rel = local.probe(Path(raw_dir)).resolved.relative_to(root).as_posix()
    except ValueError:
        return
    if rel and rel != raw_hold.RAW_DIRNAME:
        raw_hold.EXTRA_RAW_ROOTS.setdefault(root, set()).add(rel)


def _prefixes(
    store: storage.StorageFacade,
) -> list[str]:
    """Repository-relative raw roots: ``raw`` and any registered extra one."""
    return raw_hold.prefixes_at(store.directory())


def _memory_folders(knowledge_dir: Path, config: dict[str, Any] | None) -> Callable[[str], bool]:
    """Whether a raw name is that of a file in a scope folder of a memory intake root."""
    home = local.probe(knowledge_dir).resolved
    roots = {
        root.relative_to(home).as_posix()
        for root in resolve_extra_intake_roots(knowledge_dir, config=config)
        if root.is_relative_to(home)
    }
    return lambda rel: rel.count("/") > 1 and rel.rsplit("/", 2)[0] in roots


def _ref_for(rel: str, prefixes: list[str]) -> str:
    """``RawFile.ref`` for a raw path: ``<source>/<file name>``."""
    for prefix in prefixes:
        if rel.startswith(prefix + "/"):
            rest = rel[len(prefix) + 1 :].split("/")
            return f"{rest[0]}/{rest[-1]}" if len(rest) >= 2 else rest[-1]
    return rel.rsplit("/", 1)[-1]


def _iter_raw_files(
    store: storage.StorageFacade,
    excluded: frozenset[str],
    prefixes: list[str],
) -> list[str]:
    """Raw files as names relative to the store's root, in listing order; no link is followed."""
    knowledge_dir = store.directory()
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
    store: storage.StorageFacade,
    rel: str,
    text: str,
    *,
    expect: str,
) -> None:
    """Replace the raw file *rel* with *text* atomically, only if it is still at *expect*.

    The one place a screened raw file is rewritten (the name is the seam
    ``tests/test_3178_raw_screen_hold.py`` interrupts). It neither screens nor
    marks the file adopted, so a crash before the ledger save leaves it unmarked.
    """
    knowledge_dir = store.directory()
    dir_view(knowledge_dir).files.put(rel, text.encode("utf-8"), expect=expect)


def _fingerprint(
    store: storage.StorageFacade,
    rel: str,
) -> str:
    knowledge_dir = store.directory()
    try:
        stamp = dir_view(knowledge_dir).files.stamp(rel)
    except raw_hold.STORAGE_ERRORS:
        return ""
    return "" if stamp is None else f"{stamp.size}:{stamp.mtime_ns}"


def _about_a_private_page(
    store: storage.StorageFacade, config: dict[str, Any] | None, meta: dict[str, Any] | None
) -> bool:
    """Whether a structured note has the ``uid`` of a page in a private store. No compile can
    add it there, so it stays in ``raw/``, whatever type it gives (athenaeum#3174)."""
    uid = str(meta.get("uid") or "").strip() if isinstance(meta, dict) else ""
    try:
        return bool(uid) and storage.private_page_with(store, config, uid) is not None
    except (storage.ReadOnlySurfaceError, StorageConfigError, *raw_hold.STORAGE_ERRORS):
        return True


#: Why a raw file is held that nothing else holds: until it is compiled.
_COMPILE_FIRST = "compile"


def _compile_takes(rel: str, prefixes: list[str], in_memory_folder: Callable[[str], bool]) -> bool:
    """Whether the raw file *rel* is a note a compile reads: one in the folder of a source or
    in a folder of that. Any other would wait for ever."""
    under = next(prefix for prefix in prefixes if rel.startswith(f"{prefix}/"))
    depth = rel.removeprefix(f"{under}/").count("/")
    return depth in (1, 2) and rel.endswith((".md", ".jsonl")) and not in_memory_folder(rel)


def _private_types_in_wiki(store: storage.StorageFacade, config: dict[str, Any] | None) -> bool:
    try:
        return storage.private_type_in_wiki(store, config, remember=True) is not None
    except (StorageConfigError, *raw_hold.STORAGE_ERRORS):
        return True


def forget_pages_looked_at(
    store: storage.StorageFacade, config: dict[str, Any] | None
) -> None:
    """For a run without any rule: remove the list of pages that a search for private types
    made under an earlier one (athenaeum#4574)."""
    _private_types_in_wiki(store, config)


def may_belong_elsewhere(config: dict[str, Any] | None, name: str, text: str) -> bool:
    """Whether the raw note *name* is, or may be, one whose page a rule sends elsewhere whole.
    Such a note is copied to no other folder of the wiki while it is not compiled."""
    return held_back(config, text) or _needs_processing(
        text, name, whole_page_types(config), label_rules(config)
    )


def screen_raw_intake(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
    raw: storage.Resolved | None = None,
) -> RawScreenReport:
    """Screen every raw file not yet screened; return what happened.

    Inactive (nothing read, nothing written) unless a routing or discard rule is
    configured. Per file: vault write first (inside the screen), then the atomic
    replace, then the ledger mark. A failure of any step leaves the raw file as
    it was, unscreened, and names it in the report.
    """
    from athenaeum.intake import memory_is_picked, memory_kind

    knowledge_dir = store.directory()
    report = RawScreenReport()
    register_raw_root(store, raw)
    if not rules_configured(config):
        return report
    report.active = True
    report.hold_on = hold_requested(config)
    knowledge_dir = Path(knowledge_dir)
    # athenaeum#3293: a dropped file nobody is named for is not taken in by being
    # screened. Opened with this call's config: the caller's store may hold none.
    held = {f"raw/{name}" for name in store.raw.settle_drops(config)}
    ledger = _load_ledger(store, cache_dir)
    view = dir_view(knowledge_dir)
    whole = whole_page_types(config)
    labels = label_rules(config)
    # A note about a page that is public still, though its type is private, is kept: which
    # one that is shows only in the compile, so every note waits for it (athenaeum#3174).
    public = _private_types_in_wiki(store, config)
    in_scope_folder = _memory_folders(knowledge_dir, config)
    excluded = raw_hold.out_of_scope_sources(config)
    max_bytes = resolve_raw_file_max_bytes(config)
    # athenaeum#3523: the storage package's intake screen, by this call's config.
    screen_note_for_intake = storage.screen_note_for_intake

    present: set[str] = set()
    prefixes = _prefixes(store)
    marked: dict[str, dict[str, str]] = {}

    def screen_one(rel: str) -> bool:
        """One plan-and-apply pass over *rel*; ``True`` means re-plan (it changed under us)."""
        try:
            meta_now = view.files.meta(rel)
            data = view.files.read(rel)
            if meta_now is None or data is None:
                raise FileNotFoundError(rel)
        except raw_hold.STORAGE_ERRORS:
            report.failed.append(rel)
            log.warning("raw screening: %s could not be read; it stays unscreened", rel)
            return False
        digest = raw_hold.sha(data)
        entry = ledger.get(rel)
        state = entry.get("state") if entry is not None and entry.get("sha") == digest else None
        # With a rule for whole pages, one the store screened as it wrote it, perhaps before
        # there was the rule, is looked at again (athenaeum#4486, athenaeum#3174).
        note = not any(raw_hold.is_engine_file(rel.removeprefix(f"{p}/")) for p in prefixes)
        again = state == raw_hold.STATE_HELD or (
            state == STATE_SCREENED and bool(labels or whole) and note
        )
        if state is not None and not again:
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
        meta = meta if isinstance(meta, dict) else {}  # text between two lines is no block
        name = rel.rpartition("/")[2]
        kind = memory_kind(name, meta) if in_scope_folder(rel) else None
        picked = kind is not None and memory_is_picked(config, name, meta, text)
        # What a memory file says goes into a page of its own kind, so one that is not picked
        # is always screened, also when it names no page type (athenaeum#3174).
        # A note stricter than text with no label is never committed here (athenaeum#4490).
        held = held_back(config, text) or (
            "*" in whole if kind is not None else _needs_processing(text, rel, whole, labels)
        )
        waits = public and note and not held and _compile_takes(rel, prefixes, in_scope_folder)
        if waits:
            ledger[rel] = marked[rel] = {
                "sha": digest, "state": raw_hold.STATE_HELD, "for": _COMPILE_FIRST
            }  # fmt: skip
        if held or waits or _about_a_private_page(store, config, meta):
            report.needs_processing.append(rel)
            if again and not waits:
                ledger[rel] = marked[rel] = {"sha": digest, "state": raw_hold.STATE_HELD}
            return False
        if state == STATE_SCREENED and not picked:
            report.already += 1
            return False
        rewrite: RawRewrite | None = None
        try:
            screened_text = screen_note_for_intake(
                text, raw_ref=f"raw:{rel}", config=config, knowledge_root=knowledge_dir
            )
            if screened_text != text:
                old_fp = _fingerprint(store, rel)
                atomic_write_text(store, rel, screened_text, expect=meta_now.version)
                rewrite = RawRewrite(
                    rel=rel,
                    ref=_ref_for(rel, prefixes),
                    old_text=text,
                    new_text=screened_text,
                    old_fingerprint=old_fp,
                    new_fingerprint=_fingerprint(store, rel),
                )
                digest = raw_hold.sha(screened_text.encode("utf-8"))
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
        if picked:  # nothing compiles it, so its values are set aside here; it is not committed
            ledger[rel] = marked[rel] = {"sha": digest, "state": raw_hold.STATE_HELD}
            report.needs_processing.append(rel)
            return False
        ledger[rel] = marked[rel] = {"sha": digest, "state": STATE_SCREENED}
        report.screened += 1
        return False

    for rel in _iter_raw_files(store, excluded, prefixes):
        present.add(rel)
        if rel in held:
            continue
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
        _update_ledger(store, cache_dir, apply)
    except OSError:
        log.warning("raw screening: the screened-state ledger could not be written")
    return report


def unscreened_raw_files(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
) -> list[str]:
    """Raw files whose current bytes are neither marked screened nor processed. Read-only.

    Empty when no routing or discard rule is configured (nothing screens, so
    nothing is unscreened). Reads the files and the ledger; writes neither.
    """
    knowledge_dir = store.directory()
    if not rules_configured(config):
        return []
    knowledge_dir = Path(knowledge_dir)
    ledger = _load_ledger(store, cache_dir)
    view = dir_view(knowledge_dir)
    found: list[str] = []
    prefixes = _prefixes(store)
    for rel in _iter_raw_files(store, raw_hold.out_of_scope_sources(config), prefixes):
        try:
            data = view.files.read(rel)
            if data is None:
                raise FileNotFoundError(rel)
            digest = raw_hold.sha(data)
        except raw_hold.STORAGE_ERRORS:
            found.append(rel)
            continue
        entry = ledger.get(rel)
        held_back = entry is not None and entry.get("state") == raw_hold.STATE_HELD
        if entry is None or entry.get("sha") != digest or held_back:
            found.append(rel)
    return found


def mark_processed(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    path: Path,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """Record that a raw file that could not be screened has now been processed.

    Only a file that needed processing to be screened is marked; one whose
    screening failed stays held until a later run screens it (processing it does
    not remove a value from the file). Returns whether the file was marked.
    """
    knowledge_dir = store.directory()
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
    except (*raw_hold.STORAGE_ERRORS, ValueError):
        return False
    if not raw_hold.in_scope(rel, raw_hold.out_of_scope_sources(config), _prefixes(store)):
        return False
    meta, _body = parse_frontmatter(text)
    # athenaeum#4490: processing a stricter note does not make its file one to commit.
    if held_back(config, text):
        return False
    needs = _needs_processing(text, rel, whole_page_types(config), label_rules(config))
    held = _load_ledger(store, cache_dir).get(rel, {})
    waited = held.get("for") == _COMPILE_FIRST and held.get("sha") == raw_hold.sha(data)
    if not needs and not waited and not _about_a_private_page(store, config, meta):
        return False
    entry = {"sha": raw_hold.sha(data), "state": STATE_PROCESSED}

    def apply(fresh: dict[str, dict[str, str]]) -> None:
        fresh[rel] = entry

    try:
        _update_ledger(store, cache_dir, apply)
    except OSError:
        return False
    return True


# ---------------------------------------------------------------------------
# The hold
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# The notice and the warnings (one function, two readers)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldMessage:
    """One message: ``kind`` is ``notice`` or ``warning``."""

    kind: str
    text: str


def raw_in_git_tree(
    store: storage.StorageFacade,
) -> bool:
    """True when raw intake sits inside a git working tree (any ancestor holds ``.git``)."""
    knowledge_dir = store.directory()
    return repository_root(Path(knowledge_dir) / raw_hold.RAW_DIRNAME) is not None


def knowledge_dir_is_git_repo(
    store: storage.StorageFacade,
) -> bool:
    knowledge_dir = store.directory()
    return has_repository(Path(knowledge_dir))


def hold_messages(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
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
    if not rules_configured(config):
        return []
    messages: list[HoldMessage] = []
    in_tree = raw_in_git_tree(store)
    if hold_requested(config):
        messages.append(HoldMessage("notice", NOTICE_TEXT))
    elif in_tree:
        messages.append(HoldMessage("warning", HOLD_OFF_WARNING_TEXT))
    if in_tree or not knowledge_dir_is_git_repo(store):
        messages.append(HoldMessage("warning", REACH_TEXT))
    return messages


def _spellings(repo: Any, rel: str) -> list[str]:
    """Every committed spelling of the repository-relative folder *rel*; else *rel*.

    A file system that ignores case accepts other spellings than the committed ones,
    and git does not. One level is listed at a time, and ``HEAD`` may hold two
    spellings of one folder, so each that is the same folder on disk is kept.
    """
    built = [""]
    for part in rel.split("/"):
        alike = unicodedata.normalize("NFC", part).casefold()
        matches: list[str] = []
        for folder in built:
            try:
                names = repo.committed_folders(folder)
            except (HistoryError, ValueError, PermissionError):
                return [rel]  # listing the raw root reports what failed
            here = repo.root / folder / part
            for name in names:
                if name == part or (
                    unicodedata.normalize("NFC", name).casefold() == alike
                    and is_within_path(repo.root / folder / name, here)
                ):
                    matches.append(f"{folder}/{name}" if folder else name)
        if not matches:
            return [rel]
        built = matches
    return built


def _module_around(repo: Any, rel: str, name: str) -> dict[str, str]:
    """The submodule the raw folder *rel* lies in, with the *name* to list it by. git is asked
    only when a folder above it has a ``.git`` of its own."""
    found: set[str] = set()
    for above in list(Path(rel).parents)[:-1]:
        if has_repository(repo.root / above):
            repo.committed_files(above.as_posix(), modules=found)
    return {path: name for path in sorted(found) if rel.startswith(f"{path}/")}


def _alike(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


class _InModule(Exception):
    """A link leads into a submodule, of which ``HEAD`` holds no files."""


def _end_of(path: str, links: dict[str, str], modules: set[str], root: Path) -> str | None:
    """Where *path* leads in the repository at *root* by the committed *links* and past the
    *modules* (both by their :func:`_alike` name), ``None`` for a place outside it. One step at
    a time, as the system does it: ``..`` after a link goes up from where the link leads.

    Raises:
        RecursionError: the links lead back to themselves.
        _InModule: it goes into a submodule, where a name can be a link too.
    """
    steps, here, followed = path.split("/")[::-1], list[str](), 0
    away: Path | None = None  # the folder outside the repository it has come to
    while steps:
        step = steps.pop()
        if step == ".":
            continue
        if step == "/":
            away, here = Path("/"), []
        elif away is not None:
            # No commit says what is there, so the disk does.
            away = away.parent if step == ".." else local.probe(away / step).resolved
        elif step == ".." and here:
            here.pop()
        elif step == "..":
            away = root.parent
        else:
            if _alike("/".join(here)) in modules:
                raise _InModule
            here.append(step)
            target = links.get(_alike("/".join(here)))
            if target is not None:
                followed += 1
                if followed > _MAX_LINKS:
                    raise RecursionError
                here.pop()
                steps += [part for part in target.split("/") if part][::-1]
                if target.startswith("/"):
                    steps.append("/")
        if away == root:
            away = None
    if away is not None:
        return None
    if _alike("/".join(here)) in modules:
        raise _InModule
    return "/".join(here)


#: As many as the system follows before it calls it a loop.
_MAX_LINKS = 40


def _follow_links(
    repo: Any,
    roots: dict[str, str],
    committed: dict[str, str],
    wanted: Callable[[str], bool],
) -> list[tuple[str, list[str]]]:
    """Add to *committed* the files behind the links in it that are *wanted*, and behind those
    of *roots* that are links, all as ``HEAD`` holds them, whatever the disk has by now
    (athenaeum#4522). Returns the rows of links with nothing behind them to read, and of the
    submodules behind them. Names are compared without case, as the file system may do it."""
    targets = repo.committed_link_targets()
    links = {_alike(path): target for path, target in targets.items()}
    modules: set[str] = set()
    files = [(path, _alike(path)) for path in repo.committed_files(modules=modules)]
    alike_modules = {_alike(path) for path in modules}
    todo = [(path, rel) for path, rel in committed.items() if path in targets and wanted(rel)]
    rows: list[tuple[str, list[str]]] = []
    for root, prefix in roots.items():
        if _alike(root) in links:
            todo.append((root, prefix))
        elif any(alike.startswith(f"{_alike(root)}/") for _, alike in files):
            rows.append((prefix, [UNPLACED_CLASS]))  # a folder there, a link on the disk
    for link, rel in todo:  # a link found behind a link is added on the way
        try:
            end, why = _end_of(link, links, alike_modules, repo.root), UNPLACED_CLASS
        except RecursionError:
            end, why = None, LOOP_CLASS
        except _InModule:
            end, why = None, MODULE_CLASS
        if end is None:
            committed.pop(link, None)
            rows.append((rel, [why]))
            continue
        under, depth = _alike(end), end.count("/") + 1 if end else 0
        rows += [
            ("/".join([rel, *path.split("/")[depth:]]), [MODULE_CLASS])
            for path in modules
            if not under or _alike(path).startswith(f"{under}/")
        ]
        for path, alike in files:
            if path in committed or not (
                not under or alike == under or alike.startswith(f"{under}/")
            ):
                continue
            committed[path] = "/".join([rel, *path.split("/")[depth:]])
            if path in targets:
                todo.append((path, committed[path]))
    return rows


def _unusable_parent(knowledge_dir: Path, here: Path) -> list[tuple[str, list[str]]]:
    """The row for a parent's ``.git`` that git did not read, when that is what failed."""
    if has_repository(knowledge_dir):
        return []
    holder = next((p for p in here.parents if has_repository(p)), None)
    return [] if holder is None else [(str(holder), [PARENT_GIT_CLASS])]


#: Listed for a committed raw file that gives a type kept in a private place (athenaeum#3174).
PRIVATE_TYPE_CLASS = "a type kept in a private place"
#: Listed for one whose frontmatter cannot be read, so that it may give such a type.
UNREADABLE_BLOCK_CLASS = "frontmatter that cannot be read"


def committed_raw_with_values(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> list[tuple[str, list[str]]]:
    """Raw files whose committed text holds a routed or discarded value: ``(path, classes)``.

    Reads each raw file as committed at ``HEAD`` and names the classes a screen would
    act on in it (:func:`athenaeum.sensitivity_routing.routed_classes_in`), never a
    value. Only the latest committed version of a path is read: an earlier version that
    a later commit replaced is not listed. A knowledge directory with no ``.git`` of its
    own is read in the repository around it. Empty when no rule is configured or no
    repository holds the directory.

    What could not be looked at is listed too, never left out: a file as
    :data:`UNREAD_CLASS` or :data:`REFUSED_CLASS`, a raw root with :data:`UNLISTED_CLASS`,
    after :data:`REFUSED_CLASS` when this caller may not list it.
    """
    knowledge_dir = store.directory()
    if not rules_configured(config):
        return []
    knowledge_dir = Path(knowledge_dir)
    here = local.probe(knowledge_dir).resolved
    if not any(map(has_repository, (here, *here.parents))):
        return []  # no repository, so git is not asked
    excluded = raw_hold.out_of_scope_sources(config)
    prefixes = _prefixes(store)
    unlisted = [(prefix, [UNLISTED_CLASS]) for prefix in prefixes]
    try:
        repo = repository(knowledge_dir)
    except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
        raise  # a refusal is reported by the caller
    except (HistoryError, OSError):
        return _unusable_parent(knowledge_dir, here) or unlisted
    if repo is None:
        return _unusable_parent(knowledge_dir, here) or unlisted
    base = next((p for p in (here, *here.parents) if is_within_path(repo.root, p)), None)
    # With a .git of its own, a repository found above means git cannot use that one.
    if base is None or (base != here and has_repository(knowledge_dir)):
        return unlisted
    under = "" if base == here else f"{here.relative_to(base).as_posix()}/"
    found: list[tuple[str, list[str]]] = []
    #: path in the repository, as committed -> path under the knowledge directory
    committed: dict[str, str] = {}
    links: set[str] = set()  # those of them that are links
    modules: dict[str, str] = {}  # the submodules below the raw roots, the same way round
    roots: dict[str, str] = {}  # the raw roots that are links, the same way round
    for prefix in prefixes:
        try:
            held: list[str] = []
            for there in _spellings(repo, under + prefix):
                inside: set[str] = set()
                held = repo.committed_files(there, links=links, modules=inside)
                modules.update((path, prefix + path[len(there) :]) for path in inside)
                if there in held:  # the raw root is a committed link: read where it leads
                    links.discard(there)
                    roots[there] = prefix
                    continue
                for path in held:
                    committed[path] = prefix + path[len(there) :]
            if not held and prefix not in modules.values():
                modules.update(_module_around(repo, under + prefix, prefix))
            if not held and local.probe(repo.root / under / prefix).is_symlink:
                roots[under + prefix] = prefix  # perhaps committed in another spelling
        except ValueError:  # the raw root on disk leads out of the repository, or loops
            roots[under + prefix] = prefix
        except HistoryError:
            found.append((prefix, [UNLISTED_CLASS]))
        except storage.AccessDenied:
            # Fail closed: history that cannot be read is reported, never read as clean.
            found.append((prefix, [REFUSED_CLASS, UNLISTED_CLASS]))
        except (local.LocalRefusal, storage.BackendKeyError):
            raise
        except OSError:
            found.append((prefix, [UNLISTED_CLASS]))
    not_followed: dict[str, list[str]] = {}
    if roots or links:
        in_scope = functools.partial(raw_hold.in_scope, excluded=excluded, prefixes=prefixes)
        refused: list[str] | None = None
        try:
            found.extend(_follow_links(repo, roots, committed, in_scope))
        except storage.AccessDenied:  # reported, as above
            refused = [REFUSED_CLASS]
        except (local.LocalRefusal, storage.BackendKeyError):
            raise
        except (HistoryError, OSError):
            refused = []
        if refused is not None:
            found.extend((prefix, [*refused, UNLISTED_CLASS]) for prefix in roots.values())
            not_followed = {
                committed[link]: refused or [UNREAD_CLASS]
                for link in links
                if in_scope(committed[link])
            }
    names = {
        path: rel
        for path, rel in sorted(committed.items(), key=lambda item: item[1])
        if raw_hold.in_scope(rel, excluded, prefixes)
    }
    rows = [
        (rel, [MODULE_CLASS])
        for rel in modules.values()
        if raw_hold.in_scope(f"{rel}/", excluded, prefixes)
    ]
    looked: set[str] = set()

    def passed_over(why: str) -> Callable[[str], None]:
        def note(path: str) -> None:
            looked.add(names[path])
            rows.append((names[path], [why]))

        return note

    try:
        for path, raw in repo.read_paths_at(
            list(names),
            "HEAD",
            on_refused=passed_over(REFUSED_CLASS),
            on_unplaced=passed_over(UNPLACED_CLASS),
            # A parent repository is not the store's: its filters are not run.
            on_filtered=passed_over(FILTERED_CLASS) if base != here else None,
        ):
            rel = names[path]
            # Every path here was listed at HEAD, so no content means it was not read.
            if raw is None or isinstance(raw, HistoryError):
                rows.append((rel, [UNREAD_CLASS]))
            else:
                text = raw.decode("utf-8", errors="replace")
                classes = (
                    sensitivity_routing.routed_classes_in(text, config=config) if text else []
                )
                if why := storage.why_private(config, rel, text) if text else None:
                    by = PRIVATE_TYPE_CLASS if why == "type" else UNREADABLE_BLOCK_CLASS
                    classes = [*classes, by]
                if classes:
                    rows.append((rel, classes))
            looked.add(rel)
    except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
        raise
    except (HistoryError, OSError):  # git could not be asked, or not started part way
        rows.extend((rel, [UNREAD_CLASS]) for rel in names.values() if rel not in looked)
    named = {rel for rel, _ in rows}  # what a link itself holds says more
    rows.extend(row for row in not_followed.items() if row[0] not in named)
    return found + sorted(rows)


_EMITTED: set[tuple[str, str]] = set()


def emit_hold_messages(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> list[HoldMessage]:
    """Log :func:`hold_messages` once per process and knowledge root; return them."""
    knowledge_dir = store.directory()
    messages = hold_messages(config, store)
    for message in messages:
        key = (str(local.probe(Path(knowledge_dir)).resolved), message.text)
        if key in _EMITTED:
            continue
        _EMITTED.add(key)
        log.warning("%s", message.text)
    return messages


def install_raw_hold(
    config: dict[str, Any] | None,
    store: storage.StorageFacade,
) -> None:
    """Register the hold for *store*'s root when it is active, clear it when it is not.

    ``storage/routing.py`` does the same while it builds a store, when there is no store
    to pass here yet.

    A ``config`` of ``None`` leaves whatever is registered alone: a caller with no
    configuration to hand must not undo a hold the run installed.
    """
    if config is None:
        return
    knowledge_dir = store.directory()
    set_raw_hold(knowledge_dir, raw_hold_for(lambda: dir_view(knowledge_dir), config))
