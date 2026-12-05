# SPDX-License-Identifier: Apache-2.0
"""The append-only merge the ``athenaeum storage migrate`` ledger steps share (athenaeum#3679).

A step that moves a cache-dir ledger into the store's ``ledgers`` namespace reads the
cache file's lines, reads the store ledger, appends the lines the store lacks, and later
checks that nothing is missing before it deletes the cache file. The whole-line form of
that merge lives here, used by :mod:`athenaeum.raise_ledgers_migrate` and
:mod:`athenaeum.sweep_provenance_redaction_migrate`; :mod:`athenaeum.drops_migrate`
matches rows by field and reuses only :func:`stored_ledger` and :func:`appended`.

The rule, unchanged from the steps it was lifted out of: lines are counted (a line the
cache holds twice is kept twice), the store's existing bytes stay first and unchanged,
the missing lines keep their order and are copied as written.

Layering: L4 routine. Takes the step types from :mod:`athenaeum.layout_migrate_step`,
so it does not import ``layout_migrate``.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from athenaeum.layout_migrate_step import MigrateContext
from athenaeum.storage import local


def lines(data: bytes) -> list[bytes]:
    """The non-blank lines of a ledger, without their line ends."""
    return [ln.rstrip(b"\r") for ln in data.split(b"\n") if ln.strip()]


def legacy_lines(ctx: MigrateContext, kind: str) -> list[bytes] | None:
    """The cache file's lines, or ``None`` when there is no file."""
    text = local.text(kind, cache_dir=ctx.cache_dir).read()
    return None if text is None else lines(text.encode("utf-8"))


def stored_ledger(store: Any, name: str) -> tuple[bytes, str | None]:
    """The store ledger's bytes and its version (``b""`` and ``None`` when absent)."""
    meta = store.ledgers.meta(name)
    if meta is None:
        return b"", None
    return store.ledgers.read(name), meta.version


def missing_lines(legacy: list[bytes], stored: bytes) -> list[bytes]:
    """The *legacy* lines *stored* does not hold, in order, counted line by line."""
    have = Counter(lines(stored))
    out: list[bytes] = []
    for line in legacy:
        if have[line]:
            have[line] -= 1
        else:
            out.append(line)
    return out


def appended(stored: bytes, missing: list[bytes]) -> bytes:
    """*stored* followed by the *missing* lines (a torn last line of *stored* is ended first)."""
    head = stored if not stored or stored.endswith(b"\n") else stored + b"\n"
    return head + b"".join(line + b"\n" for line in missing)
