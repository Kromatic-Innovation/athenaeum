# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` step 2: the drop ledger and quarantine move (athenaeum#3661).

Releases before athenaeum#3661 kept the drop ledger (``_drops.jsonl``) and the
``librarian.drop_action: quarantine`` directory (``drop-quarantine/``) in the
machine cache directory. The ledger now lives in the ``ledgers`` namespace of the
install's store and each quarantined file in its ``quarantine`` namespace, under
``drop-quarantine/<source>/<filename>`` (:func:`athenaeum.drops.quarantine_name`).
This step moves an older install's data. The ledger is one location of the step,
and so is each quarantined file.

The ledger:

* ``detect`` reports it while its cache file exists, so a file whose rows are all
  in the store already (an apply interrupted after its commit) is reported again
  and its ``finish`` runs once more.
* ``move`` appends to the store ledger each cache row the store ledger does not
  already hold, counted row by row, keeping their order; the store's existing
  bytes stay first and unchanged. A row is matched by every field except
  ``excerpt`` and ``reason``: those are the ledger's free-text fields, which the
  store's privacy screening may rewrite as it stores them, so matching whole lines
  would copy a screened row again on every run. A line that is not a JSON object is
  not carried (the readers skip it already; the dry run counts it).
* ``finish`` reads the store ledger back, checks it holds every cache row, and only
  then deletes the cache file. A check that fails raises and keeps the file.
* A row that names a note which belongs in a private place, or may, gets an id and no text
  (:mod:`athenaeum.note_names`). What it said stays in the cache of this machine, where
  ``athenaeum drops restore`` finds it.

A quarantined file (a private note stays in the cache too):

* ``detect`` reports each file in the cache directory.
* ``move`` writes it into the store quarantine unless the store already holds that
  name; it never replaces a store object.
* ``finish`` reads the store copy back and deletes the cache file only when the copy
  holds the same bytes, or when the store's screening rewrites the cache bytes and
  leaves the copy as it is (the copy is the screened form). Anything else (no copy,
  or a different file under that name) raises and keeps the cache file for the
  operator to compare.

The cache directory is per machine, not per store: the first store migrated on a
machine takes the files.

Layering: L4 routine. Reads and deletes the old data through the ``legacy_drop_*``
kinds of :mod:`athenaeum.storage.local`, writes the store through the transaction
:mod:`athenaeum.layout_migrate` opens. Takes the step types from
:mod:`athenaeum.layout_migrate_step`, so it does not import ``layout_migrate``.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from athenaeum import note_names
from athenaeum.drops import (
    DROP_LEDGER_FILENAME,
    DROP_QUARANTINE_DIRNAME,
    quarantine_name,
    row_is_open,
)
from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove
from athenaeum.migrate_ledger_merge import appended, stored_ledger
from athenaeum.storage import ScreeningError, local, note_is_private
from athenaeum.storage import resolve as route

#: The step's location for the ledger. A quarantined file's location is its store name,
#: which starts with ``drop-quarantine/``, so the two never collide.
LEDGER_LOCATION = "drop-ledger"

_LEGACY_LEDGER_KIND = "legacy_drop_ledger"
_LEGACY_QUARANTINE_KIND = "legacy_drop_quarantine"

#: The drop ledger's free-text fields (its ``LEDGER_FREE_TEXT`` entry in the storage
#: registry): the store's screening may rewrite them, so a row is matched without them.
_FREE_TEXT = frozenset({"excerpt", "reason"})

_Key = tuple[tuple[str, str], ...]


def _rows(data: bytes) -> tuple[list[tuple[_Key, bytes]], int]:
    """The ledger's rows as ``(match key, line as written)``, and how many lines were not rows."""
    rows: list[tuple[_Key, bytes]] = []
    skipped = 0
    for line in data.split(b"\n"):
        line = line.rstrip(b"\r")
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(obj, dict):
            skipped += 1
            continue
        key = tuple(
            sorted(
                (k, json.dumps(v, sort_keys=True)) for k, v in obj.items() if k not in _FREE_TEXT
            )
        )
        rows.append((key, line))
    return rows, skipped


def _public_line(ctx: MigrateContext, line: bytes) -> tuple[bytes, tuple[str, str, str] | None]:
    """What the wiki gets for the row *line*, and ``(ref, time, excerpt)`` of the row when it
    names a note that belongs in a private place, or may: an id then stands for the note."""
    row = json.loads(line)
    ref, text = str(row.get("raw_ref") or ""), str(row.get("excerpt") or "")
    if not row_is_open(ctx.store, ref, text):
        return line, None
    shown = {
        **{key: row[key] for key in ("v", "ts", "run_id", "stage") if key in row},
        "raw_ref": note_names.new_id(ctx.store, ref),
        "reason": None,
        "excerpt": note_names.WITHHELD_TEXT,
    }
    return json.dumps(shown, sort_keys=True).encode("utf-8"), (ref, str(row.get("ts") or ""), text)


def _public_rows(
    ctx: MigrateContext, legacy: bytes, stored: bytes
) -> tuple[list[tuple[_Key, bytes]], list[tuple[str, str, str]]]:
    """The *legacy* rows that *stored* does not hold as they are, as the wiki gets them, and
    what these leave out."""
    rows, kept = [], []
    for line in _missing(_rows(legacy)[0], stored):
        shown, left_out = _public_line(ctx, line)
        rows.extend(_rows(shown)[0])
        if left_out is not None:
            kept.append(left_out)
    return rows, kept


def _legacy_ledger(ctx: MigrateContext) -> bytes | None:
    text = local.text(_LEGACY_LEDGER_KIND, cache_dir=ctx.cache_dir).read()
    return None if text is None else text.encode("utf-8")


def _missing(legacy: list[tuple[_Key, bytes]], stored: bytes) -> list[bytes]:
    """The *legacy* lines whose row *stored* does not hold, in order, counted row by row."""
    have = Counter(key for key, _ in _rows(stored)[0])
    out: list[bytes] = []
    for key, line in legacy:
        if have[key]:
            have[key] -= 1
        else:
            out.append(line)
    return out


def _quarantine(ctx: MigrateContext) -> Any:
    return local.area(_LEGACY_QUARANTINE_KIND, cache_dir=ctx.cache_dir)


def _cache_name(location: str) -> str:
    """The cache-dir name of the quarantined file whose store name is *location*."""
    return location[len(DROP_QUARANTINE_DIRNAME) + 1 :]


def _stays_here(ctx: MigrateContext, cache_name: str, data: bytes) -> bool:
    """Whether the quarantined note *cache_name* belongs in a private place, or may. The store
    quarantine is a folder of the wiki."""
    return note_is_private(ctx.store, cache_name, data.decode("utf-8", "replace"))


def _detect(ctx: MigrateContext) -> list[PendingMove]:
    found = []
    legacy = _legacy_ledger(ctx)
    if legacy is not None:
        rows, skipped = _rows(legacy)
        unreadable = f" ({skipped} unreadable line(s) are not carried)" if skipped else ""
        found.append(
            PendingMove(
                location=LEDGER_LOCATION,
                summary=f"{len(rows)} row(s) of the cache-dir {DROP_LEDGER_FILENAME} into "
                f"the store ledger{unreadable}",
            )
        )
    area = _quarantine(ctx)
    for name in area.list():
        if not area.present(name):
            continue  # a link or a vanished entry: never a regular file this step moves
        goes = "into the store quarantine"
        if _stays_here(ctx, name, area.read(name)):
            goes = "into the list of private notes of this machine, not into the store"
        found.append(
            PendingMove(
                location=quarantine_name(name),
                summary=f"the cache-dir quarantined file {name} {goes}",
            )
        )
    return found


def _move_ledger(ctx: MigrateContext, txn: Any) -> None:
    legacy = _legacy_ledger(ctx)
    if not legacy:
        return
    stored, version = stored_ledger(ctx.store, DROP_LEDGER_FILENAME)
    rows, left_out = _public_rows(ctx, legacy, stored)
    missing = _missing(rows, stored)
    if not missing:
        return
    note_names.keep_rows(ctx.store, left_out)  # first: the cache file goes at the end
    # The location and key a ``store.ledgers`` call would use: the facade's own rule.
    ((location, key),) = route(ctx.store.ledgers.ref(DROP_LEDGER_FILENAME), config=ctx.config)
    txn.put(location, key, appended(stored, missing), expect=version)


def _move_file(ctx: MigrateContext, txn: Any, name: str) -> None:
    area = _quarantine(ctx)
    if not area.present(_cache_name(name)):
        return
    if ctx.store.quarantine.meta(name) is not None:
        return  # never replace a store object; ``finish`` checks what is there
    data = area.read(_cache_name(name))
    if _stays_here(ctx, _cache_name(name), data):
        note_names.keep_note(ctx.store, _cache_name(name), data.decode("utf-8", "replace"))
        return
    ((location, key),) = route(ctx.store.quarantine.ref(name), config=ctx.config)
    try:
        txn.put(location, key, data, expect=None)
    except ScreeningError as exc:
        # The store will never take these bytes (not UTF-8, or a private value no rule
        # places), so every apply would stop here: name the file so the operator can act.
        raise RuntimeError(
            f"the store's privacy screening refuses the cache-dir quarantined file "
            f"{_cache_name(name)} ({exc}); it is kept. Move it out of the cache dir's "
            "drop-quarantine directory (keep it elsewhere if you want it), then run the "
            "migration again"
        ) from exc


def _move(ctx: MigrateContext, txn: Any, pending: PendingMove) -> None:
    if pending.location == LEDGER_LOCATION:
        _move_ledger(ctx, txn)
    else:
        _move_file(ctx, txn, pending.location)


def _finish_ledger(ctx: MigrateContext) -> None:
    legacy = _legacy_ledger(ctx)
    if legacy is None:
        return
    stored, _ = stored_ledger(ctx.store, DROP_LEDGER_FILENAME)
    left = _missing(_public_rows(ctx, legacy, stored)[0], stored)
    if left:
        raise RuntimeError(
            f"the store ledger {DROP_LEDGER_FILENAME} lacks {len(left)} row(s) of the "
            "cache-dir file after the move; the cache file is kept"
        )
    local.text(_LEGACY_LEDGER_KIND, cache_dir=ctx.cache_dir).delete()


def _finish_file(ctx: MigrateContext, name: str) -> None:
    area = _quarantine(ctx)
    cache_name = _cache_name(name)
    if not area.present(cache_name):
        return
    data = area.read(cache_name)
    store = ctx.store
    if store.quarantine.meta(name) is None and _stays_here(ctx, cache_name, data):
        note_names.keep_note(store, cache_name, data.decode("utf-8", "replace"))
        area.delete(cache_name)
        return
    if store.quarantine.meta(name) is None:
        raise RuntimeError(
            f"the store quarantine lacks {name} after the move; the cache file is kept"
        )
    held = store.quarantine.read(name)
    ref = store.quarantine.ref(name)
    if held != data and not (store.rewrites(ref, data) and not store.rewrites(ref, held)):
        raise RuntimeError(
            f"the store quarantine already holds a different {name}; the cache-dir file is "
            "kept. Compare the two and remove the one you do not want, then run the "
            "migration again"
        )
    area.delete(cache_name)


def _finish(ctx: MigrateContext, pending: PendingMove) -> None:
    if pending.location == LEDGER_LOCATION:
        _finish_ledger(ctx)
    else:
        _finish_file(ctx, pending.location)


STEP = MigrateStep(
    name="drops",
    version=2,
    description="move the drop ledger and the drop quarantine from the cache dir into the store",
    detect=_detect,
    move=_move,
    finish=_finish,
)
