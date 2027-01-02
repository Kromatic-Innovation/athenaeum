# SPDX-License-Identifier: Apache-2.0
"""The persistent stuck-raw-file ledger (athenaeum#663), as a low leaf.

Hoisted out of :mod:`athenaeum.librarian` for athenaeum#1597 AC3: ``status.py``
needs to read the SAME ledger the librarian's entity phase writes (to report
"N of the M pending raw files are permanently held, dominant last_error=X" on
``athenaeum status`` between runs), but ``status.py``'s own module docstring
documents why it must never import ``librarian.py`` at all — doing so would
reopen the ``{librarian, drain, status}`` SCC athenaeum#640 dissolved. This
module is the shared leaf both sides import instead, mirroring the exact
pattern :mod:`athenaeum.intake` (athenaeum#545) and :mod:`athenaeum.zero_yield`
(athenaeum#899) already established: hoist the shared bit DOWN to a leaf
neither hub needs to import the other for.

Depends only on :mod:`athenaeum.models` (for :class:`~athenaeum.models.RawFile`
content hashing), :mod:`athenaeum.provider` (which errors say that no model could be
asked, athenaeum#4375) and the standard library — no edge back to ``librarian``,
``status``, or any other hub module. ``librarian.py`` re-exports
:data:`STUCK_MANIFEST_NAME` and the loader under their original names so
existing call sites and tests (``from athenaeum.librarian import
STUCK_MANIFEST_NAME``) keep working unchanged.

Layering: L2 (primitive/utility) — the same tier as :mod:`athenaeum.zero_yield`,
the other small persisted-state sidecar leaf both ``librarian.py`` (writer)
and ``status.py`` (reader) import at top level.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import threading
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.page_labels import PAGE_NOT_WRITTEN, POINTER_REFUSED
from athenaeum.provider import names_model_access_error

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

# Detail cap (athenaeum#1653): a stuck-ledger entry lives in the wiki tree, so
# ``last_error_detail`` must never grow into a de-facto second copy of a raw
# file's content or a request payload — see :func:`error_detail`'s docstring.
_ERROR_DETAIL_MAX_CHARS = 500

# Filename of the persistent stuck-file ledger, written beside the wiki root
# (issue athenaeum#663). Kept ``_``-prefixed + ``.json`` so it stays out of
# ``rebuild_index`` (which only globs ``*.md`` and skips ``_``-prefixed names).
# Removed when empty.
STUCK_MANIFEST_NAME = "_stuck_files.json"

# Issue athenaeum#1597 AC1: last_error values naming an exception class that no
# longer exists in the codebase. A ledger entry escalated against
# ``PersonNeverLLMRewriteError`` is a permanent refusal that can never
# recur -- the guard that raised it (``_refuse_person_rewrite`` in
# ``athenaeum.tiers``, issue athenaeum#1183 AC4) was removed by operator
# ruling on athenaeum#1600 ("LLMs ... should be rewriting everything. There
# should be no prohibition there."). Dropped at LOAD time (not merely
# ignored at read time) so every reader -- the librarian's own retry
# decisions AND status.py's dominant-error warning surface, both of which
# go through this one shared leaf -- sees an identical, already-cleaned
# view with no bespoke migration code, and so the file itself is one
# load-drop-rewrite cycle away from having the stale entries gone from
# disk too (the librarian re-persists whatever load_stuck_ledger handed
# it). A file dropped here is simply re-attempted on the next run, exactly
# like a genuinely-new file -- if it fails again, it starts a fresh
# consecutive-failure count under whatever error actually occurs now.
_RETIRED_LAST_ERRORS = frozenset({"PersonNeverLLMRewriteError"})

# Issue athenaeum#2110: a thinking-only ``max_tokens`` response used to raise
# ``ValueError`` from ``response_text`` before the truncation fallback could
# run, escalating raw files for a budget/ordering bug rather than a content
# problem. ``tier3_merge`` now routes that case to the full-echo fallback, so
# entries held with this detail prefix are dropped at load (same mechanism as
# above) and re-attempted fresh. Matched on ``last_error_detail`` as well as
# ``last_error`` because ``ValueError`` alone is far too broad to retire.
_RETIRED_VALUE_ERROR_DETAIL_PREFIX = "response_text: no text block found"
# Time-boxed: only entries last failed BEFORE this date are retired. Other
# call sites (tier3_merge_full, tier3_create; athenaeum#2112) can still raise
# the same error, and an unbounded drop would let such a file retry forever
# without ever reaching the stuck threshold.
_RETIRED_VALUE_ERROR_BEFORE = "2026-10-24"


#: What the file system answers when the machine, not the note, stops a write: no space,
#: over quota, read-only, no permission, an I/O error.
_MACHINE_ERRNOS = frozenset(
    {errno.ENOSPC, errno.EDQUOT, errno.EROFS, errno.EACCES, errno.EPERM, errno.EIO}
)

#: How ``str()`` of an ``OSError`` that carries an ``errno`` starts.
_ERRNO_DETAIL = re.compile(r"\[Errno (\d+)\]")
_OS_ERROR_NAMES = frozenset({"OSError", "PermissionError", "AccessDenied"})


#: The end of a ``skipped`` label, and of a ``last_error``, that says a private store was not
#: there or takes no page (athenaeum#4486). The note is not at fault, so it waits and is never
#: set aside.
PRIVATE_STORE_AWAY = "private-store-away"

#: The ``skipped`` label of a note that names a page which is in a private store: no compile
#: can add to that page, so the note is kept (athenaeum#4486).
PRIVATE_PAGE_EXISTS = "private-page-exists"

#: The ``last_error`` of a note that would have asked a question while the decision queue
#: could not be read (athenaeum#4534). It waits, at no cost, until the queue can be read.
QUEUE_UNREADABLE = "QueueUnreadable"

#: The ``last_error`` of a note whose page somebody else changed while the run worked on it
#: (athenaeum#4593). It waits as after a batch request error, longer each time.
PAGE_CHANGED = "PageChanged"
#: After this many runs in a row with such a change the owner is told, once.
PAGE_CHANGED_TRIES = 3

#: Every label of such a note: the second is that of one with the ``uid`` of the page.
PRIVATE_PAGE_LABELS = (PRIVATE_PAGE_EXISTS, "structured-upsert-private-store")

#: The ``skipped`` label of a note about a page in ``wiki/`` whose type belongs in a location
#: outside the index. It waits until that page has moved or the setting has changed.
PAGE_STILL_PUBLIC = "private-type-page-in-wiki"

#: The model read no new page of the type the note says it is.
TYPE_NOT_READ = "declared-type-not-read"
#: The note says it is of a private type, and more came of it than a page of that type.
MORE_THAN_ITS_PAGE = "declared-type-and-more"
#: The note's label cannot be read, and a privacy rule asks for it.
LABEL_NOT_READ = "label-not-read"
#: A page bound for a private place could not be made or written.
PRIVATE_PAGE_FAILED = "private-page-not-written"

#: How the label of every note ends that a run found to belong in a private store.
_BELONGS_IN_A_PRIVATE_STORE = (
    *PRIVATE_PAGE_LABELS,
    PRIVATE_STORE_AWAY,
    PAGE_STILL_PUBLIC,
    TYPE_NOT_READ,
    MORE_THAN_ITS_PAGE,
    PRIVATE_PAGE_FAILED,
    LABEL_NOT_READ,
)

#: The end of a label or ``last_error`` of a note that is not at fault: it is tried again by
#: itself and is never set aside.
_WAITING = (PRIVATE_STORE_AWAY, PAGE_STILL_PUBLIC)


def waits_by_itself(label: str | None) -> bool:
    """Whether a kept note with *label* waits for something outside it."""
    return label is not None and label.endswith(_WAITING)


def is_machine_failure(exc: BaseException) -> bool:
    """Whether *exc* is the file system refusing, which is no fault of the note.

    Only an ``errno`` says so. A refusal of the store itself (``AccessDenied`` without
    one) and a name that is too long are about the note, and still count.
    """
    return isinstance(exc, OSError) and exc.errno in _MACHINE_ERRNOS


def _names_machine_failure(entry: dict[str, Any]) -> bool:
    found = _ERRNO_DETAIL.match(str(entry.get("last_error_detail") or ""))
    return (
        entry.get("last_error") in _OS_ERROR_NAMES
        and found is not None
        and int(found[1]) in _MACHINE_ERRNOS
    )


def _is_retired_entry(entry: dict[str, Any]) -> bool:
    if entry.get("last_error") in _RETIRED_LAST_ERRORS:
        return True
    detail = entry.get("last_error_detail")
    # athenaeum#4375: a login or key failure an earlier version counted against the
    # file. This version marks the failures it counts, so each is released once.
    if not entry.get("counted_access_error") and names_model_access_error(
        str(entry.get("last_error", "")).removeprefix("BatchRequestError:"), str(detail or "")
    ):
        return True
    # An earlier version counted a full or closed disk against the note. This version
    # marks its own such entries, as a wait or as a try that wrote part of its pages.
    if not entry.keys() & {"waits", "wrote_pages"} and _names_machine_failure(entry):
        return True
    return (
        entry.get("last_error") == "ValueError"
        and isinstance(detail, str)
        and detail.startswith(_RETIRED_VALUE_ERROR_DETAIL_PREFIX)
        and entry.get("last_failed", "") < _RETIRED_VALUE_ERROR_BEFORE
    )


def stuck_content_hash(raw: Any) -> str:
    """Stable short hash of a raw file's content (athenaeum#663 ledger key).

    Keying the ledger on (ref, content-hash) means a re-edited raw file starts
    a FRESH consecutive count instead of inheriting the old file's stuck
    verdict. Best-effort: any read error hashes the empty string, which simply
    means the entry never matches and the file is treated as workable (fail
    open, never fail-stuck)."""
    try:
        payload = raw.content
    except Exception:  # noqa: BLE001 — a raw we cannot read is never held stuck
        payload = ""
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def error_detail(exc: BaseException) -> str:
    """Bounded, human-readable detail for a stuck-ledger entry's exception (athenaeum#1653).

    ``last_error`` (see :data:`_RETIRED_LAST_ERRORS` and
    :func:`held_stuck_summary` above) must stay the bare exception class
    name forever -- this is the sibling field that carries everything else
    a human needs to root-cause a stuck file without grepping a rotated log.

    Returns ``str(exc)`` plus, when present on the exception: ``status_code``,
    ``request_id``, and the response body's ``error.type`` / ``error.message``
    -- the shape the ``anthropic`` SDK's ``APIStatusError`` (and its
    subclasses, e.g. ``BadRequestError``) populates. Read via ``getattr``/
    dict access rather than an ``isinstance`` check against the SDK's actual
    classes, so this module never needs to import ``anthropic`` -- the same
    duck-typed, SDK-optional stance :mod:`athenaeum._retry` takes for its own
    transient-type registry.

    A :class:`~athenaeum._retry.TransientAPIError` is unwrapped to its
    ``last_error`` first (detected the same way, via ``getattr`` -- not an
    import of ``_retry``, for the identical layering reason): the wrapper
    itself carries no provider detail, only the underlying exception it gave
    up on does. This mirrors what the transient branch's own log line
    already unwraps (``librarian.py``'s ``TransientAPIError`` handler logs
    ``exc.last_error``, not ``exc``).

    Never includes the request payload or a raw file's content -- neither is
    ever an attribute this function reads. All whitespace (including
    newlines from a multi-line provider message) collapses to single spaces,
    then the result is capped at :data:`_ERROR_DETAIL_MAX_CHARS` characters,
    because the ledger lives in the wiki tree and a stray multi-KB provider
    body must never turn a stuck-file entry into a second copy of it.
    """
    last_error = getattr(exc, "last_error", None)
    unwrapped: BaseException = last_error if isinstance(last_error, BaseException) else exc

    parts = [str(unwrapped)]

    status_code = getattr(unwrapped, "status_code", None)
    if status_code is not None:
        parts.append(f"status_code={status_code}")

    request_id = getattr(unwrapped, "request_id", None)
    if isinstance(request_id, str) and request_id:
        parts.append(f"request_id={request_id}")

    body = getattr(unwrapped, "body", None)
    error_body = body.get("error") if isinstance(body, dict) else None
    if isinstance(error_body, dict):
        error_type = error_body.get("type")
        if isinstance(error_type, str) and error_type:
            parts.append(f"error.type={error_type}")
        error_message = error_body.get("message")
        if isinstance(error_message, str) and error_message:
            parts.append(f"error.message={error_message}")

    detail = re.sub(r"\s+", " ", " ".join(parts)).strip()
    # Before the cut, which could leave a part of a value that no rule recognises.
    return storage.without_values(detail, None)[:_ERROR_DETAIL_MAX_CHARS]


#: The version each manifest had when this process last read or wrote it, keyed by
#: ``(absolute wiki root, manifest name)``; ``None`` means it was absent. The public
#: ``load_*``/``write_*`` signatures carry no version, so the load leaves it here for the
#: write that follows: a write then replaces only the version that was loaded
#: (athenaeum#3554). A write with no load before it stays unconditional.
_LOADED: dict[tuple[str, str], str | None] = {}
_LOADED_LOCK = threading.Lock()


def _loaded_key(store: StorageFacade, name: str, location: str | None) -> tuple[str, str]:
    wiki_dir = store.directory("wiki", location=location)
    return (os.path.abspath(os.fspath(wiki_dir)), name)


def private_entries(
    store: StorageFacade, name: str, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """The entries of the list *name* that are about private notes (athenaeum#3174)."""
    from athenaeum.storage import local, raw_hold

    try:
        area, file = raw_hold.own_list(store, name, location)
        found = json.loads(area.read(file).decode("utf-8"))
    except (OSError, ValueError, TypeError, AttributeError, local.LocalRefusal):
        return {}
    if not isinstance(found, dict):
        return {}
    return {r: e for r, e in found.items() if r != _PARTIAL_LIST and isinstance(e, dict)}


#: A key of the private list that no raw file has: the list was made again by a write in the
#: middle of a run, so it may lack notes an earlier one named (athenaeum#4526).
_PARTIAL_LIST = ""


def _is_entry(entry: Any) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("failures"), int)


def has_private_list(store: StorageFacade, location: str | None = None) -> bool:
    """Whether this machine has its list of what runs found out about notes, also an empty one.
    A new machine, a cleared cache or a server with another cache folder has none. One that is
    damaged, in part or whole, or not yet made again by a finished run, does not count."""
    from athenaeum.storage import local, raw_hold

    try:
        area, file = raw_hold.own_list(store, STUCK_MANIFEST_NAME, location)
        found = json.loads(area.read(file).decode("utf-8"))
    except (OSError, ValueError, TypeError, AttributeError, local.LocalRefusal):
        return False
    return (
        isinstance(found, dict)
        and _PARTIAL_LIST not in found
        and all(map(_is_entry, found.values()))
    )


def start_private_list(store: StorageFacade, location: str | None = None) -> None:
    """Give this machine its list for :func:`has_private_list`, with the entries it can read."""
    from athenaeum.storage import raw_hold

    found = private_entries(store, STUCK_MANIFEST_NAME, location)
    area, file = raw_hold.own_list(store, STUCK_MANIFEST_NAME, location)
    area.put(file, json.dumps({r: e for r, e in found.items() if _is_entry(e)}).encode("utf-8"))


def without_private_entries(
    store: StorageFacade,
    name: str,
    entries: dict[str, dict[str, Any]],
    location: str | None = None,
) -> dict[str, dict[str, Any]]:
    """*entries* for the committed list *name*. Those about private notes are kept in the cache
    of this machine, where the notes are: a file name can say what a note is about."""
    from athenaeum.storage import raw_hold

    private = {ref: entry for ref, entry in entries.items() if entry.get("private")}
    if private != private_entries(store, name, location):
        area, file = raw_hold.own_list(store, name, location)
        partial = name == STUCK_MANIFEST_NAME and not has_private_list(store, location)
        written = {**private, _PARTIAL_LIST: {}} if partial else private
        area.put(file, json.dumps(written, indent=2, sort_keys=True).encode("utf-8"))
    return {ref: entry for ref, entry in entries.items() if ref not in private}


def _read_manifest(
    store: StorageFacade, name: str, location: str | None = None, *, strict: bool = False
) -> Any:
    """The parsed JSON of manifest *name* in the store's wiki (or a surface *location*).

    ``None`` when missing/unreadable.

    Every read failure (an absent file, a refused path, malformed JSON) degrades to
    ``None``: the callers' documented stance is that a corrupt ledger never wedges them.
    The version read is remembered for the write that follows (see :data:`_LOADED`).

    With *strict* (``athenaeum doctor``), a refused read raises
    :class:`~athenaeum.storage.AccessDenied` and a file that is there but holds no
    list raises ``ValueError``.
    """
    from athenaeum.storage import (
        AccessDenied,
        BackendKeyError,
        ConflictError,
        dir_view,
        local,
    )

    try:
        wiki_dir = store.directory("wiki", location=location)
    except (AttributeError, TypeError, ValueError):  # no usable store: no manifest
        return None
    key = _loaded_key(store, name, location)
    try:
        found = dir_view(wiki_dir).files.read_versioned(name)
    except (OSError, ValueError, local.LocalRefusal, BackendKeyError, ConflictError) as exc:
        if strict and isinstance(exc, AccessDenied):
            raise
        with _LOADED_LOCK:
            _LOADED.pop(key, None)
        return None
    with _LOADED_LOCK:
        _LOADED[key] = None if found is None else found[1]
    if found is None:
        return None
    try:
        data = json.loads(found[0].decode("utf-8"))
    except ValueError:
        if strict:
            raise
        return None
    if strict and not (isinstance(data, dict) and isinstance(data.get("files"), dict)):
        raise ValueError(f"{name} holds no list")
    return data


def _write_manifest(
    store: StorageFacade,
    name: str,
    ledger: dict[str, dict[str, Any]],
    location: str | None = None,
) -> bool:
    """Persist *ledger* as manifest *name* in the store's wiki (or a surface *location*).

    Removes the manifest instead when *ledger* is empty. ``False`` when the write was
    skipped.

    Replaces only the version this process last loaded. When the file changed since, the
    write is skipped with a warning and the other writer's file is kept: the ledger is
    advisory state (a missed update costs a stuck file one more retry), never worth
    discarding someone else's write for.
    """
    from athenaeum.clock import now_iso
    from athenaeum.storage import ANY, ConflictError, dir_view

    wiki_dir = store.directory("wiki", location=location)
    key = _loaded_key(store, name, location)
    with _LOADED_LOCK:
        expect: Any = _LOADED.get(key, ANY)
    files = dir_view(wiki_dir).files
    try:
        if not ledger:
            if expect is None:
                return True  # absent when loaded: nothing to remove
            files.delete(name, expect=expect)
            with _LOADED_LOCK:
                _LOADED[key] = None
            return True
        payload = {"updated": now_iso(), "files": ledger}
        version = files.put(
            name,
            (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            expect=expect,
        )
    except ConflictError:
        logging.getLogger(__name__).warning(
            "%s changed since it was loaded; not overwriting it (the next run rebuilds it)",
            name,
        )
        with _LOADED_LOCK:
            _LOADED.pop(key, None)
        return False
    with _LOADED_LOCK:
        _LOADED[key] = version
    return True


def _with_counts(entry: dict[str, Any]) -> dict[str, Any]:
    """*entry* with a ``waits`` or ``faults`` that is not a count read as ``0``."""
    bad: dict[str, Any] = {
        key: 0
        for key in ("waits", "faults")
        if key in entry and (type(entry[key]) is not int or entry[key] < 0)
    }
    return {**entry, **bad} if bad else entry


def request_errors_needing_a_person(
    ledger: dict[str, dict[str, Any]], after: int
) -> list[str]:
    """Refs whose requests failed *after* or more times in a row without counting.

    athenaeum#4222: a fault, or an error that is not about the request. They are
    never set aside and go on being retried, so only a person who reads about them
    will end it.
    """
    return sorted(
        ref
        for ref, entry in ledger.items()
        if isinstance(entry.get("faults"), int) and entry["faults"] >= after
    )


def load_stuck_ledger(
    store: StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the persistent stuck-file ledger (athenaeum#663). Missing/corrupt → empty.

    A corrupt ledger must never wedge a caller — a parse error is treated as
    "no stuck files known", so at worst a genuinely-stuck file gets one more
    retry (in the librarian) or is invisible to a status read, never a crash.

    Issue athenaeum#1597 AC1: an entry whose ``last_error`` names a retired
    class (:data:`_RETIRED_LAST_ERRORS`) is dropped here too — see that
    constant's comment for why a load-time drop, not a one-off migration
    script, is the right mechanism.
    """
    data = _read_manifest(store, STUCK_MANIFEST_NAME, location)
    files = data.get("files") if isinstance(data, dict) else None
    own = private_entries(store, STUCK_MANIFEST_NAME, location)
    files = {**files, **own} if isinstance(files, dict) else own
    # Keep only well-shaped entries; drop anything a future/older schema wrote,
    # and drop any entry escalated against a now-retired error class.
    kept: dict[str, dict[str, Any]] = {}
    for ref, entry in files.items():
        if not _is_entry(entry):
            continue
        if not _is_retired_entry(entry):
            kept[ref] = _with_counts(entry)
        elif any(mark in entry for mark in _MARKS):
            kept[ref] = _marks_only(entry)
    return kept


def write_stuck_ledger(
    store: StorageFacade, ledger: dict[str, dict[str, Any]], location: str | None = None
) -> None:
    """Persist the stuck-file ledger (athenaeum#663), or remove it when empty.

    Written beside the deferred manifest under wiki_root so it rides the run's
    git snapshot (it is durable cross-run state, exactly like the deferred
    manifest). An empty ledger removes the file so a corpus that has recovered
    leaves no stale stuck record behind. An error message can quote the note, so a fixed
    marker stands for each value a privacy rule flags in one."""
    config = storage.store_config(store)
    shared = without_private_entries(store, STUCK_MANIFEST_NAME, ledger, location)

    def shown(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            name: shown(value)
            if name == "no_model" and isinstance(value, dict)
            else storage.without_values(value, config)
            if name in ("detail", "last_error_detail") and isinstance(value, str)
            else value
            for name, value in entry.items()
        }

    _write_manifest(store, STUCK_MANIFEST_NAME, {r: shown(e) for r, e in shared.items()}, location)


def reap_orphaned_entries(
    ledger: dict[str, dict[str, Any]],
    store: StorageFacade,
    location: str | None = None,
) -> tuple[dict[str, dict[str, Any]], int]:
    """Drop ledger entries whose raw file no longer exists in the store's raw (athenaeum#1604).

    An entry is "orphaned" when the file it names is gone from disk — deleted,
    moved, or (for a cyclical source like ``drive``) simply never
    re-materialized on a later import pass. Such an entry can never again be
    retried: :func:`athenaeum.intake.discover_raw_files` will never return it,
    so it can never reach :func:`athenaeum.run_bookkeeping.hold_out_unworkable_raw`'s
    per-file loop, :func:`held_stuck_summary`'s ``held`` count, or a fresh
    attempt. Left in place it is pure ledger bloat that grows without bound as
    sources cycle documents through and abandon them, inflating the entry
    count an operator reads off ``_stuck_files.json`` relative to the CURRENT
    backlog (measured on the reference deployment 2026-09-10: 47 of 50
    ``BadRequestError`` entries, all orphaned — issue athenaeum#1604).

    ``ref`` is always ``"{source}/{filename}"`` (see :attr:`RawFile.ref`).
    Fails CLOSED, the deliberate exception to this module's usual
    fail-open-on-uncertainty stance: this is the one place where "not sure"
    must mean "keep it," because dropping a genuinely-stuck entry re-admits
    it to the retry loop. A ``ref`` that does not parse as a plain
    ``source/filename`` pair (missing a segment, or spelling ``..``) is left
    untouched rather than guessed at, and an ``OSError`` from the existence
    check (e.g. a transient permission error) also keeps the entry rather
    than dropping it. An entry is dropped only on a clean, confident "this
    resolves under the raw directory and is not there."

    Returns ``(reaped_ledger, n_dropped)`` — a new dict; the input is not
    mutated.
    """
    from athenaeum.storage import BackendKeyError, ConflictError, dir_view, local

    try:
        raw_dir = store.directory("raw", location=location)
    except (AttributeError, TypeError, ValueError):  # fail closed on ambiguity -- keep every entry
        return dict(ledger), 0
    raw_files = dir_view(raw_dir).files
    kept: dict[str, dict[str, Any]] = {}
    n_dropped = 0
    for ref, entry in ledger.items():
        parts = ref.split("/", 1) if isinstance(ref, str) else []
        if len(parts) != 2 or not parts[0] or not parts[1] or ".." in ref.split("/"):
            kept[ref] = entry
            continue
        try:
            exists = raw_files.meta(f"{parts[0]}/{parts[1]}") is not None
        except (OSError, local.LocalRefusal, BackendKeyError, ConflictError):
            exists = True  # fail closed on ambiguity -- keep the entry
        if exists:
            kept[ref] = entry
        else:
            n_dropped += 1
    return kept, n_dropped


def held_stuck_summary(
    ledger: dict[str, dict[str, Any]],
    raw_files: list[Any],
) -> dict[str, Any]:
    """Among *raw_files* (candidates on disk right now), how many are permanently
    held by the ledger, and by which ``last_error`` (athenaeum#1597 AC2/AC3).

    A raw file counts as "held" when the ledger has a matching, ``escalated``
    entry keyed on the SAME content hash — the identical predicate
    :func:`athenaeum.run_bookkeeping.hold_out_unworkable_raw` uses to exclude a file
    from the entity phase's intake window, duplicated here (not imported) so
    this stays a leaf ``status.py`` can read without pulling in ``librarian``.
    A file whose content changed since it was marked stuck (hash mismatch) is
    NOT counted as held — it is workable again, exactly like the librarian's
    own hold-out treats it.

    Returns ``{"considered": N, "held": M, "dominant_error": str | None,
    "dominant_error_count": int, "error_counts": {error: count}}``. Empty
    *raw_files* returns ``considered=0, held=0, dominant_error=None``.
    """
    considered = len(raw_files)
    held = 0
    error_counts: dict[str, int] = {}
    for raw in raw_files:
        entry = ledger.get(raw.ref)
        if not isinstance(entry, dict):
            continue
        if not entry.get("escalated"):
            continue
        if entry.get("hash") != stuck_content_hash(raw):
            continue
        held += 1
        error = entry.get("last_error")
        if isinstance(error, str) and error:
            error_counts[error] = error_counts.get(error, 0) + 1
    dominant_error: str | None = None
    dominant_error_count = 0
    if error_counts:
        dominant_error, dominant_error_count = max(
            error_counts.items(), key=lambda kv: (kv[1], kv[0])
        )
    return {
        "considered": considered,
        "held": held,
        "dominant_error": dominant_error,
        "dominant_error_count": dominant_error_count,
        "error_counts": error_counts,
    }


def record_model_access_failure(
    ledger: dict[str, dict[str, Any]], raw: Any, *, error: str, detail: str | None, at: str
) -> None:
    """Note that *raw* was not compiled because no model could be asked (athenaeum#4375).

    It is not a failure of the file: the count and any hold the file already has stay
    as they are, and a file without one gets none. ``athenaeum status`` reads the note.
    """
    content_hash = stuck_content_hash(raw)
    entry = ledger.get(raw.ref)
    if not isinstance(entry, dict) or entry.get("hash") != content_hash:
        entry = ledger[raw.ref] = {"hash": content_hash, "failures": 0, "escalated": False}
    guard = getattr(raw, "note_guard", None)
    if guard is not None and guard.restricted:
        detail = None  # athenaeum#4490: this list is committed
    entry["no_model"] = {"at": at, "error": error, "detail": detail}


def machine_failures(
    ledger: dict[str, dict[str, Any]], raw_files: list[Any]
) -> list[dict[str, Any]]:
    """The entries of notes in *raw_files* that the machine, not the note, kept from
    compiling at the last try; the newest first."""
    pending = {raw.ref for raw in raw_files}
    found = [
        entry
        for ref, entry in ledger.items()
        if ref in pending and "waits" in entry and _names_machine_failure(entry)
    ]
    return sorted(found, key=lambda entry: str(entry.get("last_failed", "")), reverse=True)


#: Marks of an entry that a later failure for another reason does not take away
#: (athenaeum#4526). They go when the note is compiled, or with its entry when its text
#: changes and it fails again. An entry that has one is kept on this machine only.
ABOUT_PRIVATE_PAGE = "about_private_page"
#: The private location, or a page, did not take the note or its line (athenaeum#4490).
NOT_PLACED = "not_placed"
_MARKS = (ABOUT_PRIVATE_PAGE, NOT_PLACED)
_NOT_PLACED_ERRORS = ("NotPlacedError", POINTER_REFUSED, PAGE_NOT_WRITTEN)


def mark_private_reason(entry: dict[str, Any], error: object) -> None:
    """Put on *entry* the mark that the ``last_error`` *error* asks for, if any."""
    if is_private_label(str(error)):
        entry[ABOUT_PRIVATE_PAGE] = True
    if error in _NOT_PLACED_ERRORS:
        entry[NOT_PLACED] = True


def _marks_only(entry: dict[str, Any]) -> dict[str, Any]:
    kept = {key: entry[key] for key in (*_MARKS, "private") if key in entry}
    return {"hash": entry.get("hash"), "failures": 0, "escalated": False, **kept}


def forget_failures(ledger: dict[str, dict[str, Any]], ref: str) -> bool:
    """Drop what the ledger says of *ref*, a note that stays in ``raw/``, but not its marks.
    Whether it had an entry."""
    entry = ledger.pop(ref, None)
    if entry is None:
        return False
    mark_private_reason(entry, entry.get("last_error"))
    if any(mark in entry for mark in _MARKS):
        ledger[ref] = _marks_only(entry)
    return True


def notes_not_placed(ledger: dict[str, dict[str, Any]]) -> frozenset[str]:
    """The refs of the notes that a private location or a page did not take at a try."""
    return frozenset(
        ref
        for ref, entry in ledger.items()
        if entry.get(NOT_PLACED) or entry.get("last_error") in _NOT_PLACED_ERRORS
    )


def notes_about_private_pages(ledger: dict[str, dict[str, Any]]) -> frozenset[str]:
    """The refs of the notes a run kept because they are about a page in a private store or
    of a private type, or need a private store that was not there (athenaeum#4486)."""
    return frozenset(
        ref
        for ref, entry in ledger.items()
        if entry.get(ABOUT_PRIVATE_PAGE) or is_private_label(str(entry.get("last_error")))
    )


def is_private_label(label: str | None) -> bool:
    """Whether *label* says that a note was found to belong in a private store."""
    return label is not None and label.endswith(_BELONGS_IN_A_PRIVATE_STORE)


def notes_waiting(
    ledger: dict[str, dict[str, Any]], raw_files: list[Any], label: str = PRIVATE_STORE_AWAY
) -> int:
    """How many notes in *raw_files* wait, by the end of their label: for a private store
    that was not there, or for a page to leave ``wiki/``."""
    pending = {raw.ref for raw in raw_files}
    return sum(
        ref in pending and str(entry.get("last_error")).endswith(label)
        for ref, entry in ledger.items()
    )


def _last_failure_of(entry: dict[str, Any]) -> tuple[str, Any, Any] | None:
    """``(when, error, detail)`` of the last attempt that failed, or ``None``."""
    found = []
    if isinstance(entry.get("last_failed"), str) and entry.get("last_error") != PAGE_CHANGED:
        found.append(
            (entry["last_failed"], entry.get("last_error"), entry.get("last_error_detail"))
        )
    note = entry.get("no_model")
    if isinstance(note, dict) and isinstance(note.get("at"), str):
        found.append((note["at"], note.get("error"), note.get("detail")))
    return max(found, key=lambda row: row[0], default=None)


def latest_failure(
    ledger: dict[str, dict[str, Any]],
    raw_files: list[Any],
) -> dict[str, Any] | None:
    """The most recent failure among *raw_files* still pending (athenaeum#2763).

    The ledger drops a file's entry once it compiles, so an entry whose raw is
    still on disk is a file whose LAST compile attempt failed. Returns
    ``{"ref", "failed_at", "error", "detail", "files_failing"}`` for the entry
    that failed last, or ``None`` when none is failing.
    """
    pending = {raw.ref for raw in raw_files}
    failing = [
        (ref, last)
        for ref, entry in ledger.items()
        if ref in pending and (last := _last_failure_of(entry)) is not None
    ]
    if not failing:
        return None
    ref, (failed_at, error, detail) = max(failing, key=lambda kv: kv[1][0])
    return {
        "ref": ref,
        "failed_at": failed_at,
        "error": error,
        "detail": detail,
        "files_failing": len(failing),
    }


# ---------------------------------------------------------------------------
# Never-ingest window hold-out ledger (issue athenaeum#2363 addendum).
# ---------------------------------------------------------------------------
#
# A never-ingest-matched raw (issue athenaeum#968) is retained on disk BY
# DESIGN -- refused idempotently every run, per athenaeum.never_ingest's own
# module docstring -- and is therefore deliberately excluded from the
# FAILURE half of the stuck-file ledger above (see
# athenaeum.models.ProcessingResult.retain_raw_by_design): it must never
# accrue toward the threshold/backoff that ledger drives.
#
# But that ledger was doing two jobs at once: failure accounting AND keeping
# an unworkable file out of the ``max_files`` intake window (athenaeum#1322,
# via athenaeum.run_bookkeeping.hold_out_unworkable_raw). Opting a never-ingest
# raw out of the ledger correctly opted it out of the first job -- and
# silently opted it out of the second too, so it was rediscovered and
# consumed a window slot every run, forever: the exact athenaeum#1322
# starvation pathology this module's own measured incident documents
# (50 permanently-stuck files filling a 50-slot window for six hours while
# 4,181 healthy records behind them starved), arriving through a different
# door.
#
# This sidecar ledger is the window-scheduling half, decoupled from failure
# accounting: a ref present here (with a matching content hash) is held out
# of the intake window by ``hold_out_unworkable_raw``, but it is never
# recorded as stuck, never surfaced in ``out_run_stats["stuck_files"]``, and
# never subject to the exponential backoff schedule above. Same cost
# discipline as the stuck ledger: only files already NAMED here are
# content-hashed at hold-out time, never the whole backlog.

NEVER_INGEST_HOLDOUT_MANIFEST_NAME = "_never_ingest_holdouts.json"


def check_manifest(store: StorageFacade, name: str) -> None:
    """Raise when manifest *name* cannot be read; the loaders call that empty.

    :class:`~athenaeum.storage.AccessDenied` for a refused read, ``ValueError``
    for a file that is there but holds no list.
    """
    _read_manifest(store, name, strict=True)


#: athenaeum#4190: pages created while their names could not be compared.
UNCOMPARED_NAMES_MANIFEST_NAME = "_uncompared_names.json"


def load_uncompared_names(
    store: StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """``uid -> {"name", "since"}`` of pages still to be compared. Missing/corrupt -> empty."""
    data = _read_manifest(store, UNCOMPARED_NAMES_MANIFEST_NAME, location)
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {uid: entry for uid, entry in files.items() if isinstance(entry, dict)}


def write_uncompared_names(
    store: StorageFacade, ledger: dict[str, dict[str, Any]], location: str | None = None
) -> bool:
    """Persist the pages still to be compared, or remove the file when there are none.

    ``False`` when the file changed since it was read, so nothing was written.
    """
    return _write_manifest(store, UNCOMPARED_NAMES_MANIFEST_NAME, ledger, location)


def load_never_ingest_holdouts(
    store: StorageFacade, location: str | None = None
) -> dict[str, dict[str, Any]]:
    """Load the never-ingest window-holdout ledger. Missing/corrupt -> empty.

    Same fail-open shape as :func:`load_stuck_ledger`: a parse error means
    "no holdouts known," so at worst a never-ingest file is rediscovered and
    re-classified (and re-recorded) on the very next run rather than
    wedging the caller -- never a crash, and never treated as stuck.
    """
    data = _read_manifest(store, NEVER_INGEST_HOLDOUT_MANIFEST_NAME, location)
    files = data.get("files") if isinstance(data, dict) else None
    own = private_entries(store, NEVER_INGEST_HOLDOUT_MANIFEST_NAME, location)
    files = {**files, **own} if isinstance(files, dict) else own
    return {
        ref: entry
        for ref, entry in files.items()
        if isinstance(entry, dict) and isinstance(entry.get("hash"), str)
    }


def write_never_ingest_holdouts(
    store: StorageFacade, ledger: dict[str, dict[str, Any]], location: str | None = None
) -> None:
    """Persist the never-ingest window-holdout ledger, or remove it when empty.

    Mirrors :func:`write_stuck_ledger`'s shape exactly: written beside the
    wiki root so it rides the run's git snapshot like every other durable
    cross-run sidecar here, removed when empty so a corpus with no
    never-ingest matches left leaves no stale file behind. Both transports write it here, so
    the entries of private notes are kept apart here too (:func:`without_private_entries`).
    """
    name = NEVER_INGEST_HOLDOUT_MANIFEST_NAME
    for ref, entry in ledger.items():
        entry.pop("private", None)
        if storage.note_is_private(store, ref, storage.raw_text(store, ref)):
            entry["private"] = True
    _write_manifest(store, name, without_private_entries(store, name, ledger, location), location)


def record_never_ingest_holdout(
    ledger: dict[str, dict[str, Any]],
    raw: Any,
    *,
    detail: str,
) -> None:
    """Record/refresh *raw*'s entry in *ledger* (mutates *ledger* in place).

    Called every time a transport's never-ingest gate refuses *raw* this
    run (both the synchronous entity loop and the batch assembly loop reach
    this, since each runs its own never-ingest check), so the ledger always
    reflects the LATEST matching detail and content hash. There is no
    failure count to accumulate here, unlike :func:`record_stuck_failure`
    (athenaeum.librarian) -- a never-ingest refusal is not a failure (issue
    athenaeum#2363); it is simply "still matches, still hold out."
    """
    ledger[raw.ref] = {"hash": stuck_content_hash(raw), "detail": detail}
