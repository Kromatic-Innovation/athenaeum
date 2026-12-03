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

A quarantined file:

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

from athenaeum.drops import DROP_LEDGER_FILENAME, DROP_QUARANTINE_DIRNAME, quarantine_name
from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove
from athenaeum.storage import ScreeningError, local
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


def _legacy_ledger(ctx: MigrateContext) -> bytes | None:
    text = local.text(_LEGACY_LEDGER_KIND, cache_dir=ctx.cache_dir).read()
    return None if text is None else text.encode("utf-8")


def _stored_ledger(store: Any) -> tuple[bytes, str | None]:
    """The store ledger's bytes and its version (``b""`` and ``None`` when absent)."""
    meta = store.ledgers.meta(DROP_LEDGER_FILENAME)
    if meta is None:
        return b"", None
    return store.ledgers.read(DROP_LEDGER_FILENAME), meta.version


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
        found.append(
            PendingMove(
                location=quarantine_name(name),
                summary=f"the cache-dir quarantined file {name} into the store quarantine",
            )
        )
    return found


def _move_ledger(ctx: MigrateContext, txn: Any) -> None:
    legacy = _legacy_ledger(ctx)
    if not legacy:
        return
    stored, version = _stored_ledger(ctx.store)
    missing = _missing(_rows(legacy)[0], stored)
    if not missing:
        return
    head = stored if not stored or stored.endswith(b"\n") else stored + b"\n"
    # The location and key a ``store.ledgers`` call would use: the facade's own rule.
    ((location, key),) = route(ctx.store.ledgers.ref(DROP_LEDGER_FILENAME), config=ctx.config)
    txn.put(location, key, head + b"".join(line + b"\n" for line in missing), expect=version)


def _move_file(ctx: MigrateContext, txn: Any, name: str) -> None:
    area = _quarantine(ctx)
    if not area.present(_cache_name(name)):
        return
    if ctx.store.quarantine.meta(name) is not None:
        return  # never replace a store object; ``finish`` checks what is there
    data = area.read(_cache_name(name))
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
    stored, _ = _stored_ledger(ctx.store)
    left = _missing(_rows(legacy)[0], stored)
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
