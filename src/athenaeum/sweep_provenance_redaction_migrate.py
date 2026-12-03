# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` step 3: three cache-dir ledgers move into the store.

athenaeum#3662.

Releases before athenaeum#3662 kept the decay-sweep records
(``_decay_sweep_records.jsonl``) and the adapter provenance records
(``_adapter_provenance_records.jsonl``) in the machine cache directory, and kept the
redaction ledger (``_redaction_ledger.jsonl``) there under
``erasure.redaction_ledger: machine`` (and before athenaeum#3477). All three now live
in the ``ledgers`` namespace of the install's store. The redaction ledger may already
hold rows in the store (the default location since athenaeum#3477), so its cache rows
are merged into it. Each ledger is one location of the step:

* ``detect`` reports a ledger while its cache file exists. It reads nothing else, so a
  file whose rows are all in the store already (an apply interrupted after its commit)
  is reported again and its ``finish`` runs once more.
* ``move`` appends to the store ledger each cache line the store ledger does not
  already hold, counted line by line (a line the cache holds twice is kept twice). The
  match is on the exact line, never on a row id: two redaction rows written for one
  subject in one second share a ``record_id`` and are still two erasures. The store's
  existing bytes stay first and unchanged, the cache lines keep their order, and a
  line is copied as written. The one exception is a torn tail: a last line with no
  line end that is not JSON is a write the crash cut short, never a row, so it is
  left behind rather than written into the store's history. When nothing is missing
  it stages nothing. Before it
  stages any redaction row it refuses (``StorageConfigError``) a local erasure key
  inside a store location: the fingerprints must never land beside the key that
  links them.
* ``finish`` reads the store ledger back, checks it holds every cache line, and only
  then deletes the cache file. A check that fails raises and keeps the file.

The cache directory is per machine, not per store: the first store migrated on a
machine takes the files.

Layering: L4 routine. Reads and deletes the old files through the ``legacy_*`` kinds of
:mod:`athenaeum.storage.local`, writes the store through the transaction
:mod:`athenaeum.layout_migrate` opens. Takes the step types from
:mod:`athenaeum.layout_migrate_step`, so it does not import ``layout_migrate``.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from athenaeum.adapter_provenance import PROVENANCE_LEDGER_FILENAME
from athenaeum.decay_sweep import SWEEP_LEDGER_FILENAME
from athenaeum.erasure import REDACTION_LEDGER_FILENAME, refuse_local_key_inside_a_store
from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove
from athenaeum.storage import local
from athenaeum.storage import resolve as route

REDACTION_LOCATION = "redaction-ledger"

#: location -> (the ``storage.local`` kind of the cache file, the store ledger's name).
_LEDGERS: dict[str, tuple[str, str]] = {
    "decay-sweep-records-ledger": ("legacy_decay_sweep_records", SWEEP_LEDGER_FILENAME),
    "adapter-provenance-records": ("legacy_adapter_provenance", PROVENANCE_LEDGER_FILENAME),
    REDACTION_LOCATION: ("legacy_redaction_ledger", REDACTION_LEDGER_FILENAME),
}


def _lines(data: bytes) -> list[bytes]:
    """The non-blank lines of a ledger, without their line ends."""
    return [ln.rstrip(b"\r") for ln in data.split(b"\n") if ln.strip()]


def _legacy(ctx: MigrateContext, kind: str) -> list[bytes] | None:
    """The cache file's lines without a torn tail, or ``None`` when there is no file."""
    text = local.text(kind, cache_dir=ctx.cache_dir).read()
    if text is None:
        return None
    lines = _lines(text.encode("utf-8"))
    if lines and not text.endswith("\n"):
        try:
            json.loads(lines[-1])
        except ValueError:
            lines.pop()
    return lines


def _stored(store: Any, name: str) -> tuple[bytes, str | None]:
    """The store ledger's bytes and its version (``b""`` and ``None`` when absent)."""
    meta = store.ledgers.meta(name)
    if meta is None:
        return b"", None
    return store.ledgers.read(name), meta.version


def _missing(legacy: list[bytes], stored: bytes) -> list[bytes]:
    """The *legacy* lines *stored* does not hold, in order, counted line by line."""
    have = Counter(_lines(stored))
    out: list[bytes] = []
    for line in legacy:
        if have[line]:
            have[line] -= 1
        else:
            out.append(line)
    return out


def _detect(ctx: MigrateContext) -> list[PendingMove]:
    found = []
    for location, (kind, name) in _LEDGERS.items():
        legacy = _legacy(ctx, kind)
        if legacy is not None:
            found.append(
                PendingMove(
                    location=location,
                    summary=f"{len(legacy)} line(s) of the cache-dir {name} into the store ledger",
                )
            )
    return found


def _move(ctx: MigrateContext, txn: Any, pending: PendingMove) -> None:
    kind, name = _LEDGERS[pending.location]
    legacy = _legacy(ctx, kind)
    if not legacy:
        return
    stored, version = _stored(ctx.store, name)
    missing = _missing(legacy, stored)
    if not missing:
        return
    if pending.location == REDACTION_LOCATION:
        refuse_local_key_inside_a_store(
            ctx.config, knowledge_root=ctx.knowledge_root, cache_dir=ctx.cache_dir
        )
    head = stored if not stored or stored.endswith(b"\n") else stored + b"\n"
    # The location and key a ``store.ledgers`` call would use: the facade's own rule.
    ((location, key),) = route(ctx.store.ledgers.ref(name), config=ctx.config)
    txn.put(location, key, head + b"".join(line + b"\n" for line in missing), expect=version)


def _finish(ctx: MigrateContext, pending: PendingMove) -> None:
    kind, name = _LEDGERS[pending.location]
    legacy = _legacy(ctx, kind)
    if legacy is None:
        return
    stored, _ = _stored(ctx.store, name)
    left = _missing(legacy, stored)
    if left:
        raise RuntimeError(
            f"the store ledger {name} lacks {len(left)} line(s) of the cache-dir file after "
            "the move; the cache file is kept"
        )
    local.text(kind, cache_dir=ctx.cache_dir).delete()


STEP = MigrateStep(
    name="sweep-provenance-redaction-ledgers",
    version=3,
    description=(
        "move the decay-sweep records, the adapter provenance records and the redaction "
        "ledger from the cache dir into the store"
    ),
    detect=_detect,
    move=_move,
    finish=_finish,
)
