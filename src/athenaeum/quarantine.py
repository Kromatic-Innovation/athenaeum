# SPDX-License-Identifier: Apache-2.0
"""Per-file quarantine for poison raw-intake files (issue athenaeum#898).

A raw intake file that keeps exceeding its per-file bound (byte size,
LLM-call count, or wall-clock — the consecutive-count accounting lives in
:mod:`athenaeum.librarian`, mirroring the athenaeum#663 stuck-file ledger's shape) is
QUARANTINED: physically moved out of ``raw_root`` into
``<wiki_root>/_quarantine/<source>/<filename>`` so it drops out of
:func:`athenaeum.intake.discover_raw_files`'s discovery set without any
change to that function itself, and recorded in a durable, append-only audit
ledger naming the file and the bound it exceeded.

This is deliberately a HEAVIER, more visible action than the athenaeum#663 stuck-file
skip: a stuck file stays on disk and is merely skipped in place (an
unbounded-content processing FAILURE may be transient, so leaving it for
inspection costs nothing); a bound violation is a measured RESOURCE fact, and
crossing the consecutive-run threshold means the file has already cost
:data:`athenaeum.run_settings.DEFAULT_QUARANTINE_THRESHOLD` (or its configured
override) nights of budget for zero durable progress. Removing it from the
discovery set is what actually stops the bleed; the athenaeum#663 skip alone would
not, since a skip-in-place file is still discovered and checked every run.

Persistence mirrors the other librarian ledgers in shape (JSONL, one record
per line, tolerant reader that skips a torn trailing line). As of issue
athenaeum#982 (slice S7 of the whole-store adapter design lock, athenaeum#911) every
read/write routes through the storage seam — the ledger append and both
directions of the physical move go through :class:`~athenaeum.storage.Store`'s
``append`` and ``move`` when a store is injected, and through
:func:`athenaeum.storage.dir_view` (athenaeum#3255) otherwise, rather than a local
``O_APPEND`` + fsync helper and the standard library's recursive move utility.
:mod:`athenaeum.calibration` /
:mod:`athenaeum.retraction_cascade` still carry their own per-module copy of
the pre-migration ``_append_jsonl_line`` pattern, pending their own migration
slices. One ledger, ``<wiki_root>/_quarantine.jsonl``, carries two record
kinds: ``quarantine`` (the file was moved out) and ``release`` (an operator's
reversing decision — AC6: quarantine is reversible, and an operator decision
is the ONLY way back; there is no automatic un-quarantine, by design).
Surfaced through :func:`athenaeum.decisions.list_pending_decisions` as
``type: "quarantine"`` items via :func:`athenaeum.decisions.quarantine_to_decision`.

Layering: L4 domain/pipeline module, a peer of :mod:`athenaeum.calibration`
and :mod:`athenaeum.retraction_cascade`. Imports only stdlib plus
:mod:`athenaeum.storage` at module scope — no
filesystem-path-object module, no recursive-move-utility module (issue
athenaeum#982). :mod:`athenaeum.librarian`
(the entity phase runner) is the one caller that resolves the
consecutive-violation threshold and decides WHEN to call
:func:`quarantine_file` — this module only executes the mechanical action
(move + ledger write) and the reversal, and never imports ``librarian`` back.

Store injection (issue athenaeum#982): every public function below takes the wiki
(and, where it moves files, the raw) as a store, plus a keyword-only
``store=`` parameter. When ``store=`` is omitted, directory views over exactly those two
roots are used (see :func:`_resolve`); a caller that already holds a resolved
:class:`~athenaeum.storage.Store` (for example from
:func:`athenaeum.storage.resolve_store_for_class`) may pass it explicitly instead. That
injected ``store=`` is an object store and is never the store-reference argument: the
wiki and raw arguments are ``wiki_store`` and ``raw_store`` (athenaeum#3906); a wiki or
raw that is not its store's default location is named by ``location`` / ``raw_location``.
``ledger_path`` is a plain path and is typed ``Any`` (matching this module's existing
``raw: Any`` convention).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, NamedTuple

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.note_names import public_ref
from athenaeum.storage import ConflictError, DirView, Store, StoreKey, dir_view, local

log = logging.getLogger(__name__)

#: Schema version stamped on every ledger record so a future reader can migrate.
QUARANTINE_LEDGER_VERSION = 1

#: Sidecar filename under ``wiki_root``, alongside ``_calibration.jsonl`` and
#: ``_pending_retractions.jsonl``.
QUARANTINE_LEDGER_FILENAME = "_quarantine.jsonl"

#: Holding directory under ``wiki_root`` a quarantined file is moved into,
#: preserving its ``<source>/<filename>`` shape so a release can restore it
#: to the exact ``raw_root``-relative path it came from.
QUARANTINE_DIR_NAME = "_quarantine"

#: Record kinds in the single quarantine ledger.
QUARANTINE_KIND = "quarantine"
RELEASE_KIND = "release"
#: Issue athenaeum#2075: one tripped attempt on the retry schedule. Informational
#: only — never a pending decision (``list_pending_quarantine`` filters on
#: ``QUARANTINE_KIND``), and never released.
ATTEMPT_KIND = "attempt"

#: Surface names addressing the two roots on an injected store (issue athenaeum#982).
#: Internal to this module only — never registered with :mod:`athenaeum.storage`
#: — so they must not collide with a real adapter name; see :class:`_StoreOps`.
_WIKI_SURFACE = "quarantine-wiki"
_RAW_SURFACE = "quarantine-raw"


def quarantine_item_id(ref: str, created_at: str) -> str:
    """Deterministic idempotency key for one quarantine EVENT.

    Keyed on ``(ref, created_at)`` rather than ``ref`` alone: the same ref can
    legitimately be quarantined, released, and quarantined again later (a
    fresh run of consecutive bound violations on edited-then-still-bad
    content), and each event needs its own id for the ledger's
    quarantine/release pairing to stay unambiguous.
    """
    digest = hashlib.sha1(f"{ref}\x00{created_at}".encode("utf-8")).hexdigest()
    return digest[:16]


def _relative_key(path: Any, root: Any) -> str | None:
    """POSIX-style store key for *path* relative to *root*, or ``None`` when
    *path* is not actually rooted under *root*.

    Mirrors the standard library path-object's ``relative_to``'s
    ``ValueError`` on an unrelated path, without calling any method of that
    module (module docstring, issue athenaeum#982: every read/write routes
    through :mod:`athenaeum.storage.filestore` instead, and this module no longer
    imports it).
    """
    rel = os.path.relpath(os.fspath(path), os.fspath(root))
    if rel.split(os.sep, 1)[0] == os.pardir:
        return None
    return rel if os.sep == "/" else rel.replace(os.sep, "/")


def _ledger_key(wiki: DirView, ledger_path: Any) -> str:
    """The ledger's store key: ``ledger_path`` made relative to the wiki directory
    *wiki* views when given, else the default ``_quarantine.jsonl`` filename.

    Known limitation introduced by the store migration (issue athenaeum#982,
    not exercised by any test or caller in this repo): the store addresses
    objects by a surface-relative :class:`~athenaeum.storage.filestore.StoreKey`, so a
    ``ledger_path`` override that is NOT under ``wiki_root`` is no longer
    representable and raises ``ValueError`` here — previously (pre-migration)
    an arbitrary absolute path worked unconditionally.
    """
    if ledger_path is None:
        return QUARANTINE_LEDGER_FILENAME
    key = _relative_key(ledger_path, wiki.root)
    if key is None:
        raise ValueError(
            f"ledger_path={ledger_path!r} must be located under "
            f"wiki_root={os.fspath(wiki.root)!r}: the store (issue athenaeum#982) addresses "
            "objects by a surface-relative key, so an override outside "
            "wiki_root is not representable"
        )
    return key


class _StoreOps:
    """The three operations of this module over an injected :class:`Store`."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def read_ledger(self, key: str) -> bytes | None:
        return self._store.read(StoreKey(surface=_WIKI_SURFACE, key=key))

    def append_ledger(self, key: str, data: bytes) -> None:
        self._store.append(StoreKey(surface=_WIKI_SURFACE, key=key), data)

    def hold(self, original_key: str, quarantine_key: str) -> None:
        self._store.move(
            StoreKey(surface=_RAW_SURFACE, key=original_key),
            StoreKey(surface=_WIKI_SURFACE, key=quarantine_key),
        )

    def release(self, quarantine_key: str, original_key: str) -> None:
        self._store.move(
            StoreKey(surface=_WIKI_SURFACE, key=quarantine_key),
            StoreKey(surface=_RAW_SURFACE, key=original_key),
        )

    def discard(self, quarantine_key: str) -> None:
        if not self._store.delete(StoreKey(surface=_WIKI_SURFACE, key=quarantine_key)):
            raise FileNotFoundError(quarantine_key)


class _ViewOps:
    """The same operations over directory views of the two roots (athenaeum#3255).

    A move is one ``files.move`` inside a view of the roots' nearest common
    directory. Two roots with no usable common directory fall back to a
    create-only put at the destination followed by a delete of the source.
    """

    def __init__(self, wiki: DirView, raw: DirView | None = None) -> None:
        self._wiki_view = wiki
        self._raw_view = raw
        self._wiki_root = os.fspath(wiki.root)
        self._raw_root = None if raw is None else os.fspath(raw.root)
        self._wiki = wiki.files

    def read_ledger(self, key: str) -> bytes | None:
        return self._wiki.read(key)

    def append_ledger(self, key: str, data: bytes) -> None:
        self._wiki.append(key, data, whole_lines=True)

    def _common(self) -> tuple[str, str, str] | None:
        """``(common directory, wiki prefix, raw prefix)``; ``None`` if roots share only ``/``."""
        assert self._raw_root is not None
        wiki = os.path.abspath(self._wiki_root)
        raw = os.path.abspath(self._raw_root)
        common = os.path.commonpath([wiki, raw])
        if common == os.path.dirname(common):
            return None

        def prefix(root: str) -> str:
            rel = os.path.relpath(root, common)
            return "" if rel == os.curdir else rel.replace(os.sep, "/") + "/"

        return common, prefix(wiki), prefix(raw)

    def _move(self, source: DirView, source_key: str, dest: DirView, dest_key: str) -> None:
        shared = self._common()
        if shared is not None:
            common, wiki_prefix, raw_prefix = shared
            prefixes = {self._wiki_root: wiki_prefix, self._raw_root: raw_prefix}
            try:
                dir_view(common).files.move(
                    prefixes[os.fspath(source.root)] + source_key,
                    prefixes[os.fspath(dest.root)] + dest_key,
                )
                return
            except local.LocalRefusal as exc:
                # Only a refusal of the shared *view itself* (its common directory is the
                # home directory, the filesystem root or the cache) may fall back to one
                # view per root. Any other refusal on this write path propagates.
                if not str(exc).startswith("a directory view over "):
                    raise
        self._move_between_views(source, source_key, dest, dest_key)

    @staticmethod
    def _move_between_views(
        source_view: DirView, source_key: str, dest_view: DirView, dest_key: str
    ) -> None:
        """Copy then delete, the delete guarded by the source version that was copied.

        A source changed after it was read (``ConflictError`` on the delete) is re-read and
        its newer bytes copied over the destination copy, so a concurrent write is never
        deleted unseen. Bounded; a source that will not hold still raises.
        """
        source = source_view.files
        dest = dest_view.files
        dest_version: str | None | object = None
        for _attempt in range(5):
            meta = source.meta(source_key)
            data = source.read(source_key)
            if meta is None or data is None:
                raise FileNotFoundError(f"move source {source_key!r} does not exist")
            dest_version = dest.put(dest_key, data, expect=dest_version)
            try:
                source.delete(source_key, expect=meta.version)
            except ConflictError:
                continue
            return
        raise ConflictError(f"move source {source_key!r} kept changing during the move")

    def hold(self, original_key: str, quarantine_key: str) -> None:
        assert self._raw_view is not None
        self._move(self._raw_view, original_key, self._wiki_view, quarantine_key)

    def release(self, quarantine_key: str, original_key: str) -> None:
        assert self._raw_view is not None
        self._move(self._wiki_view, quarantine_key, self._raw_view, original_key)

    def discard(self, quarantine_key: str) -> None:
        if not self._wiki.delete(quarantine_key):
            raise FileNotFoundError(quarantine_key)


class _Resolved(NamedTuple):
    """The wiki (and raw) directory a call names and the operations over them."""

    wiki: DirView
    raw: DirView | None
    ops: _StoreOps | _ViewOps


def _resolve(
    store: Store | None,
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade | None = None,
    *,
    need_raw: bool = False,
    location: str | None = None,
    raw_location: str | None = None,
) -> _Resolved:
    """The directories the arguments name, and the injected store's operations, else views.

    *wiki_store* (and, when *need_raw*, *raw_store*) are the store-reference arguments;
    the wiki directory is the store's wiki at *location* and the raw directory the
    raw store's raw at *raw_location*. *store* is the injected object store.
    :func:`athenaeum.storage.resolve_store_for_class`
    is the canonical resolver, but it needs an *entity_class* + *config* +
    *knowledge_root* this module's public functions were never given; a caller that
    already holds a real resolved store should pass it via *store=* instead.
    """
    wiki = dir_view(wiki_store.directory("wiki", location=location))
    raw: DirView | None = None
    if need_raw:
        assert raw_store is not None
        raw = dir_view(raw_store.directory("raw", location=raw_location))
    return _Resolved(wiki, raw, _StoreOps(store) if store is not None else _ViewOps(wiki, raw))


def _read_records(
    ops: _StoreOps | _ViewOps, wiki: DirView, ledger_path: Any
) -> list[dict[str, Any]]:
    """Every well-formed ledger record, tolerating a torn trailing line.

    Returns ``[]`` when the ledger does not exist. Malformed lines (a crash
    mid-write, or a hand-edit) are skipped, not fatal.
    """
    try:
        raw_bytes = ops.read_ledger(_ledger_key(wiki, ledger_path))
        if raw_bytes is None:
            return []
    except (OSError, KeyError):
        # OSError covers FilesystemStore (FileNotFoundError, PermissionError,
        # ...); KeyError covers a store-fake backend with no on-disk concept
        # of a missing object (design note §6.3: "no exists()";
        # tests/test_store_conformance.py pins ``read`` on a missing key to
        # ``(FileNotFoundError, KeyError)`` across backends).
        return []
    records: list[dict[str, Any]] = []
    for line in raw_bytes.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue  # torn trailing write or hand-edit; skip
        if isinstance(record, dict):
            records.append(record)
    return records


def read_quarantine_ledger(
    wiki_store: storage.StorageFacade,
    *,
    ledger_path: Any = None,
    store: Store | None = None,
    location: str | None = None,
) -> list[dict[str, Any]]:
    """Read every well-formed ledger record, tolerating a torn trailing line.

    Returns ``[]`` when the ledger does not exist. Malformed lines (a crash
    mid-write, or a hand-edit) are skipped, not fatal.
    """
    res = _resolve(store, wiki_store, location=location)
    return _read_records(res.ops, res.wiki, ledger_path)


def _released_ids(records: list[dict[str, Any]]) -> set[str]:
    return {str(r.get("id")) for r in records if r.get("kind") == RELEASE_KIND}


def _pending(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    released = _released_ids(records)
    return [
        r
        for r in records
        if r.get("kind") == QUARANTINE_KIND and str(r.get("id")) not in released
    ]


def list_pending_quarantine(
    wiki_store: storage.StorageFacade,
    *,
    ledger_path: Any = None,
    store: Store | None = None,
    location: str | None = None,
) -> list[dict[str, Any]]:
    """Quarantined files awaiting an operator decision (issue athenaeum#898, AC 4/5).

    Excludes any quarantine event that already has a matching ``release``
    record — the same "unreviewed" filter shape as
    :func:`athenaeum.calibration.list_pending_audit`.
    """
    res = _resolve(store, wiki_store, location=location)
    return _pending(_read_records(res.ops, res.wiki, ledger_path))


def quarantine_file(
    raw: Any,
    *,
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade,
    bound: str,
    detail: str,
    violations: int,
    ledger_path: Any = None,
    store: Store | None = None,
    attempts: list[dict[str, Any]] | None = None,
    location: str | None = None,
    raw_location: str | None = None,
) -> dict[str, Any]:
    """Move *raw* out of the discovery set and record the quarantine (issue athenaeum#898, AC 4).

    ``raw`` is an :class:`athenaeum.models.RawFile` (or anything duck-typing
    its ``path``/``source``/``ref``). The file is moved — not copied — from
    its ``raw_root``-relative location to the mirrored key under
    ``<wiki_root>/_quarantine/`` via :meth:`~athenaeum.storage.filestore.Store.move`
    (issue athenaeum#982), so a subsequent
    :func:`athenaeum.intake.discover_raw_files` call over ``raw_root`` no
    longer finds it (AC 4: "moves the file out of the discovery set"). A
    ``quarantine`` record is appended to the ledger naming the ref, the
    ``bound`` that was exceeded (``"bytes"`` / ``"llm_calls"`` /
    ``"wall_clock"``), a human-readable ``detail`` string, and the
    consecutive-violation count that triggered this — the audit trail AC 4
    requires. Both the ``original_path`` (for :func:`release_quarantine`) and
    the ``quarantine_path`` are recorded, ``wiki_root``-relative and
    ``raw_root``-relative respectively.

    ``attempts`` (issue athenaeum#2075) is the retry-schedule history that led
    here (one dict per tripped attempt: ``attempt``, ``at``, ``bound``,
    ``detail``, ``used``, ``limit``, ``outcome``). When given it is stored on
    the record so the decision item can state it; a record WITHOUT it is a
    legacy one-shot park that :func:`requeue_legacy_quarantine` may re-queue.

    Returns the appended record (also the shape :func:`list_pending_quarantine`
    and :func:`athenaeum.decisions.quarantine_to_decision` consume).

    Ordering (code-review finding, athenaeum#898): the ledger record is written
    **before** the file is moved, deliberately. If the move raises partway
    (disk-full, permission error, or the SIGTERM this run's per-file loop
    installs a handler for) after the ledger write already landed, the
    failure mode is a ledger entry pointing at a file that is still in its
    original place — DETECTABLE (the caller can log it, and the record is
    visible to anyone reading the ledger or ``list_pending_quarantine``) —
    rather than the reverse ordering's failure mode, a file silently moved
    with no ledger record at all: invisible to AC 4/5's listing surface,
    findable only by a manual filesystem search. Neither ordering makes the
    two-step sequence atomic; this one fails toward visibility. The caller
    (the entity loop in ``librarian.py``) wraps this call in a try/except so
    a raised exception here does not crash the run — it logs and leaves the
    file's bound-violation ledger entry retry-eligible for the next run.

    Note (issue athenaeum#982): :meth:`~athenaeum.storage.filestore.Store.move` refuses
    rather than clobbering when the destination key already exists — a
    slightly stricter failure mode than the pre-migration recursive move
    utility, which would have silently overwritten an existing file at the
    destination. Not exercised by any existing test (a quarantine
    destination is only ever occupied by a file this same ``ref``'s prior,
    still-unreleased quarantine already owns).
    """
    res = _resolve(
        store, wiki_store, raw_store, need_raw=True, location=location, raw_location=raw_location
    )
    assert res.raw is not None
    ops = res.ops

    original_relpath = _relative_key(raw.path, res.raw.root)
    if original_relpath is None:
        # A live store hands the raw directory back under its own spelling of it (a
        # symlinked directory is its resolved path), so compare the resolved spellings.
        original_relpath = _relative_key(
            local.probe(raw.path).resolved, local.probe(res.raw.root).resolved
        )
    if original_relpath is None:
        # Defensive: a raw file not actually rooted under raw_root (e.g. a
        # hand-built test double) still gets a sensible, reconstructable
        # relative path rather than raising here.
        original_relpath = f"{raw.source}/{os.path.basename(os.fspath(raw.path))}"

    quarantine_key = f"{QUARANTINE_DIR_NAME}/{original_relpath}"

    created_at = now_iso()
    config = storage.store_config(wiki_store)  # an error message can quote the note
    record = {
        "v": QUARANTINE_LEDGER_VERSION,
        "kind": QUARANTINE_KIND,
        "id": quarantine_item_id(raw.ref, created_at),
        "created_at": created_at,
        "ref": raw.ref,
        "source": raw.source,
        "bound": bound,
        "detail": storage.without_values(detail, config),
        "violations": violations,
        "original_path": original_relpath,
        "quarantine_path": quarantine_key,
    }
    if attempts:
        record["attempts"] = [
            {**a, "detail": storage.without_values(str(a["detail"]), config)}
            if a.get("detail")
            else a
            for a in attempts
        ]
    ledger_key = _ledger_key(res.wiki, ledger_path)
    ops.append_ledger(
        ledger_key,
        (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
    )

    ops.hold(original_relpath, quarantine_key)

    log.info(
        "athenaeum#898: quarantined %s -> %s (bound=%s violations=%d)",
        raw.ref,
        quarantine_key,
        bound,
        violations,
    )
    return record


def record_attempt(
    raw: Any,
    *,
    wiki_store: storage.StorageFacade,
    attempt: dict[str, Any],
    ledger_path: Any = None,
    store: Store | None = None,
    location: str | None = None,
) -> dict[str, Any]:
    """Append one tripped-attempt record to the quarantine ledger (athenaeum#2075 AC2).

    *attempt* is the history dict the librarian built (``attempt``, ``at``,
    ``bound``, ``detail``, ``used``, ``limit``, ``outcome``). The file is NOT
    moved: during the retry schedule it stays in ``raw/``. Informational only —
    the record has ``kind == "attempt"`` and never surfaces as a decision.
    """
    res = _resolve(store, wiki_store, location=location)
    ops = res.ops
    created_at = now_iso()
    ref = public_ref(wiki_store, raw.ref, storage.raw_text(wiki_store, raw.ref))
    record = {
        "v": QUARANTINE_LEDGER_VERSION,
        "kind": ATTEMPT_KIND,
        "id": quarantine_item_id(ref, created_at),
        "created_at": created_at,
        "ref": ref,
        "source": raw.source,
        **attempt,
    }
    ops.append_ledger(
        _ledger_key(res.wiki, ledger_path),
        (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
    )
    return record


def requeue_legacy_quarantine(
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade,
    *,
    apply: bool,
    bounds: tuple[str, ...] = ("llm_calls", "wall_clock"),
    note: str = "requeued under the athenaeum#2075 retry schedule",
    ledger_path: Any = None,
    store: Store | None = None,
    location: str | None = None,
    raw_location: str | None = None,
) -> list[dict[str, Any]]:
    """Re-queue pre-schedule quarantine entries once (athenaeum#2075 AC5).

    Eligible: a pending quarantine record whose ``bound`` is in *bounds* and
    that carries no ``attempts`` history, i.e. a legacy one-shot park. A
    record written by the retry schedule has already used its attempts, so it
    is never eligible; that is what makes a second invocation a no-op for
    anything that failed the schedule. Eligible files are released via
    :func:`release_quarantine`; the next librarian run then processes them with
    a fresh attempt count. Returns one dict per considered record:
    ``{id, ref, bound, status}`` (plus ``reason`` when skipped) with status ``eligible`` (dry run),
    ``requeued``, ``skipped`` or ``error:<ExcType>``.
    """
    out: list[dict[str, Any]] = []
    res = _resolve(
        store, wiki_store, raw_store, need_raw=True, location=location, raw_location=raw_location
    )
    for rec in _pending(_read_records(res.ops, res.wiki, ledger_path)):
        row = {"id": rec.get("id"), "ref": rec.get("ref"), "bound": rec.get("bound")}
        if rec.get("attempts"):
            out.append(
                {
                    **row,
                    "status": "skipped",
                    "reason": "has retry history; use `quarantine release`",
                }
            )
            continue
        if rec.get("bound") not in bounds:
            out.append(
                {
                    **row,
                    "status": "skipped",
                    "reason": f"bound {rec.get('bound')!r} is not requeue-eligible; "
                    "use `quarantine release`",
                }
            )
            continue
        if not apply:
            out.append({**row, "status": "eligible"})
            continue
        try:
            release_quarantine(
                wiki_store,
                raw_store,
                quarantine_id=str(rec.get("id")),
                note=note,
                ledger_path=ledger_path,
                store=store,
                location=location,
                raw_location=raw_location,
            )
        except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
            log.warning("athenaeum#2075: requeue of %s failed: %s", rec.get("ref"), exc)
            out.append({**row, "status": f"error:{type(exc).__name__}"})
            continue
        out.append({**row, "status": "requeued"})
    return out


def release_quarantine(
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade,
    *,
    quarantine_id: str,
    note: str = "",
    ledger_path: Any = None,
    store: Store | None = None,
    record_budget: bool = True,
    location: str | None = None,
    raw_location: str | None = None,
) -> dict[str, Any]:
    """Reverse a quarantine: move the file back into the discovery set (issue athenaeum#898, AC 6).

    Looks up the quarantine event by ``quarantine_id`` (the id
    :func:`quarantine_file` returned/recorded); moves the file from its
    quarantine holding key back to its original ``raw_root``-relative
    location via :meth:`~athenaeum.storage.filestore.Store.move` (issue athenaeum#982), so
    the NEXT :func:`athenaeum.intake.discover_raw_files` call finds it again —
    the only path back into the discovery set (no automatic un-quarantine
    exists anywhere in this module, by design: AC 6 requires an operator
    decision). Appends a ``release`` record to the ledger.

    Raises ``ValueError`` if ``quarantine_id`` is unknown or already
    released — each quarantine event is released at most once, mirroring
    :func:`athenaeum.calibration.record_audit_review`'s guard.

    If the quarantined file is no longer present at release time (manually
    deleted, moved by an operator, etc. — surfaced as
    :class:`FileNotFoundError` from :meth:`~athenaeum.storage.filestore.Store.move`), the
    release record is still written — a decision that can never be marked
    resolved because its file evaporated would be a worse failure mode than
    a release record that describes a file the operator must restore some
    other way — but a WARNING is logged naming exactly what happened.
    """
    return _close_quarantine(
        wiki_store,
        raw_store,
        quarantine_id=quarantine_id,
        note=note,
        ledger_path=ledger_path,
        store=store,
        discard=False,
        record_budget=record_budget,
        location=location,
        raw_location=raw_location,
    )


def discard_quarantine(
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade,
    *,
    quarantine_id: str,
    note: str = "",
    ledger_path: Any = None,
    store: Store | None = None,
    record_budget: bool = True,
    location: str | None = None,
    raw_location: str | None = None,
) -> dict[str, Any]:
    """Permanently drop a quarantined file and close its record (athenaeum#3540).

    The counterpart of :func:`release_quarantine` for a file the operator does
    not want ingested: deletes the held file and appends a closing ``release``
    record carrying ``disposition: "discarded"``, so the pending decision
    clears through the same filter as a release. Same guards (unknown or
    already-closed id raises ``ValueError``) and same missing-file rule (a file
    already deleted by hand logs a warning and still writes the closing record).
    """
    return _close_quarantine(
        wiki_store,
        raw_store,
        quarantine_id=quarantine_id,
        note=note,
        ledger_path=ledger_path,
        store=store,
        discard=True,
        record_budget=record_budget,
        location=location,
        raw_location=raw_location,
    )


def _close_quarantine(
    wiki_store: storage.StorageFacade,
    raw_store: storage.StorageFacade,
    *,
    quarantine_id: str,
    note: str,
    ledger_path: Any,
    store: Store | None,
    discard: bool,
    record_budget: bool,
    location: str | None,
    raw_location: str | None,
) -> dict[str, Any]:
    """Shared body of :func:`release_quarantine` / :func:`discard_quarantine`."""
    res = _resolve(
        store, wiki_store, raw_store, need_raw=True, location=location, raw_location=raw_location
    )
    ops = res.ops
    records = _read_records(ops, res.wiki, ledger_path)
    quarantined = next(
        (
            r
            for r in records
            if r.get("kind") == QUARANTINE_KIND and str(r.get("id")) == quarantine_id
        ),
        None,
    )
    if quarantined is None:
        raise ValueError(f"unknown quarantine item id: {quarantine_id!r}")
    if quarantine_id in _released_ids(records):
        raise ValueError(f"quarantine item already released: {quarantine_id!r}")

    quarantine_key = str(quarantined.get("quarantine_path", ""))
    original_key = str(quarantined.get("original_path", ""))
    try:
        if discard:
            ops.discard(quarantine_key)
        else:
            ops.release(quarantine_key, original_key)
    except FileNotFoundError:
        log.warning(
            "athenaeum#898: quarantined file missing on disk at %s time: %s "
            "(ledger record %s) — closing the ledger record anyway so the "
            "decision does not stay stuck forever; the file itself cannot be "
            "restored by this call.",
            "discard" if discard else "release",
            quarantine_key,
            quarantine_id,
        )

    released_at = now_iso()
    record = {
        "v": QUARANTINE_LEDGER_VERSION,
        "kind": RELEASE_KIND,
        "id": quarantine_id,
        "created_at": released_at,
        # Issue athenaeum#1990: decision-time metric's resolution-side
        # timestamp, equal to this record's own ``created_at`` — named
        # explicitly so the budget instrumentation reads one field name
        # across every decision type.
        "answered_at": released_at,
        "ref": quarantined.get("ref"),
        "note": note,
    }
    if discard:
        record["disposition"] = "discarded"
    ledger_key = _ledger_key(res.wiki, ledger_path)
    ops.append_ledger(
        ledger_key,
        (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
    )
    log.info(
        "athenaeum#898: released quarantine %s (ref=%s)",
        quarantine_id,
        quarantined.get("ref"),
    )
    # Issue athenaeum#1990: quarantine resolves through its own dedicated
    # path (not through athenaeum.decision_answers' unified applier), so
    # the budget-instrumentation event is recorded here directly rather
    # than at that other module's single choke point. Best-effort — a
    # ledger-write hiccup on the event log must never fail an already-
    # successful release.
    try:
        if not record_budget:
            # The unified applier records the event at its own choke point.
            return record
        from athenaeum.decision_budget import record_decision_answered

        record_decision_answered(
            wiki_store,
            location=location,
            decision_id=quarantine_id,
            decision_type="quarantine",
            raised_at=str(quarantined.get("created_at") or ""),
            answered_at=released_at,
        )
    except Exception as exc:  # noqa: BLE001 - must never break release
        log.debug(
            "quarantine: budget-event recording skipped (%s): %s",
            type(exc).__name__,
            exc,
        )
    return record


__all__ = [
    "QUARANTINE_LEDGER_VERSION",
    "QUARANTINE_LEDGER_FILENAME",
    "QUARANTINE_DIR_NAME",
    "QUARANTINE_KIND",
    "RELEASE_KIND",
    "ATTEMPT_KIND",
    "quarantine_item_id",
    "read_quarantine_ledger",
    "list_pending_quarantine",
    "quarantine_file",
    "record_attempt",
    "requeue_legacy_quarantine",
    "release_quarantine",
    "discard_quarantine",
]
