# SPDX-License-Identifier: Apache-2.0
"""``athenaeum storage migrate`` step 1: the raise ledgers move into the store (athenaeum#3660).

Releases before athenaeum#3660 kept the raise ledger (``_raise_ledger.jsonl``) and
the raise-acceptance ledger (``_raise_acceptance.jsonl``) in the machine cache
directory. They now live in the ``ledgers`` namespace of the install's store. This
step moves an older install's files. Each ledger is one location of the step:

* ``detect`` reports a ledger while its cache file exists. It reads nothing else,
  so a file whose rows are all in the store already (an apply interrupted after
  its commit) is reported again and its ``finish`` runs once more.
* ``move`` appends to the store ledger each cache line the store ledger does not
  already hold, counted line by line (a line the cache holds twice is kept twice).
  The store's existing bytes stay first and unchanged, the cache lines keep their
  order, and a line is copied as written, a malformed one too (the readers skip
  those). When nothing is missing it stages nothing.
* ``finish`` reads the store ledger back, checks it holds every cache line, and
  only then deletes the cache file. A check that fails raises and keeps the file.

The cache directory is per machine, not per store: the first store migrated on a
machine takes the file.

Layering: L4 routine. Reads and deletes the old file through the
``legacy_*`` kinds of :mod:`athenaeum.storage.local`, writes the store through the
transaction :mod:`athenaeum.layout_migrate` opens. Takes the step types from
:mod:`athenaeum.layout_migrate_step`, so it does not import ``layout_migrate``.
"""

from __future__ import annotations

from typing import Any

from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove
from athenaeum.migrate_ledger_merge import (
    appended,
    legacy_lines,
    missing_lines,
    stored_ledger,
)
from athenaeum.raise_acceptance_ledger import ACCEPTANCE_LEDGER_FILENAME
from athenaeum.raise_ledger import RAISE_LEDGER_FILENAME
from athenaeum.storage import local
from athenaeum.storage import resolve as route

#: location -> (the ``storage.local`` kind of the cache file, the store ledger's name).
_LEDGERS: dict[str, tuple[str, str]] = {
    "raise-ledger": ("legacy_raise_ledger", RAISE_LEDGER_FILENAME),
    "raise-acceptance-ledger": ("legacy_raise_acceptance_ledger", ACCEPTANCE_LEDGER_FILENAME),
}


def _detect(ctx: MigrateContext) -> list[PendingMove]:
    found = []
    for location, (kind, name) in _LEDGERS.items():
        legacy = legacy_lines(ctx, kind)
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
    legacy = legacy_lines(ctx, kind)
    if not legacy:
        return
    stored, version = stored_ledger(ctx.store, name)
    missing = missing_lines(legacy, stored)
    if not missing:
        return
    # The location and key a ``store.ledgers`` call would use: the facade's own rule.
    ((location, key),) = route(ctx.store.ledgers.ref(name), config=ctx.config)
    txn.put(location, key, appended(stored, missing), expect=version)


def _finish(ctx: MigrateContext, pending: PendingMove) -> None:
    kind, name = _LEDGERS[pending.location]
    legacy = legacy_lines(ctx, kind)
    if legacy is None:
        return
    stored, _ = stored_ledger(ctx.store, name)
    left = missing_lines(legacy, stored)
    if left:
        raise RuntimeError(
            f"the store ledger {name} lacks {len(left)} line(s) of the cache-dir file after "
            "the move; the cache file is kept"
        )
    local.text(kind, cache_dir=ctx.cache_dir).delete()


STEP = MigrateStep(
    name="raise-ledgers",
    version=1,
    description="move the raise and raise-acceptance ledgers from the cache dir into the store",
    detect=_detect,
    move=_move,
    finish=_finish,
)
