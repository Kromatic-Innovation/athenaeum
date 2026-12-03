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

from collections import Counter
from typing import Any

from athenaeum.layout_migrate_step import MigrateContext, MigrateStep, PendingMove
from athenaeum.raise_acceptance_ledger import ACCEPTANCE_LEDGER_FILENAME
from athenaeum.raise_ledger import RAISE_LEDGER_FILENAME
from athenaeum.storage import local
from athenaeum.storage import resolve as route

#: location -> (the ``storage.local`` kind of the cache file, the store ledger's name).
_LEDGERS: dict[str, tuple[str, str]] = {
    "raise-ledger": ("legacy_raise_ledger", RAISE_LEDGER_FILENAME),
    "raise-acceptance-ledger": ("legacy_raise_acceptance_ledger", ACCEPTANCE_LEDGER_FILENAME),
}


def _lines(data: bytes) -> list[bytes]:
    """The non-blank lines of a ledger, without their line ends."""
    return [ln.rstrip(b"\r") for ln in data.split(b"\n") if ln.strip()]


def _legacy(ctx: MigrateContext, kind: str) -> list[bytes] | None:
    """The cache file's lines, or ``None`` when there is no file."""
    text = local.text(kind, cache_dir=ctx.cache_dir).read()
    return None if text is None else _lines(text.encode("utf-8"))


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
    name="raise-ledgers",
    version=1,
    description="move the raise and raise-acceptance ledgers from the cache dir into the store",
    detect=_detect,
    move=_move,
    finish=_finish,
)
