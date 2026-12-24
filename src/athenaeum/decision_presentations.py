# SPDX-License-Identifier: Apache-2.0
"""Persisted presentation store for the decision queue (athenaeum#2528).

Design athenaeum#2489 section 2.1: the framing a reader is shown for a queue
item is STORED with the item, so every host sees the same wording and a
fingerprint can name exactly what was shown. This module owns the sidecar --
``_decision_presentations.jsonl`` under the knowledge root's wiki directory, a
runtime corpus file -- and nothing else. It never frames anything; that is
:func:`athenaeum.decision_framing.frame_decision`.

One JSON object per line: ``{"id", "state_digest", "presentation"}``. An
entry is valid only for its exact ``(id, state_digest)``; when a
decision-relevant field changes the digest changes, the entry no longer
matches, and the item is re-framed. At most one entry is kept per id.

Writes are fail-soft and atomic, like the unified queue store this sits
beside: a read-only store degrades persistence, never the read.

Layering: L4 domain module, sibling of :mod:`athenaeum.decision_framing`;
imports only :mod:`athenaeum.storage.filestore` (L0) and stdlib.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from athenaeum import storage

log = logging.getLogger(__name__)

#: Filename under the knowledge root's wiki directory.
PRESENTATIONS_FILENAME = "_decision_presentations.jsonl"

#: Bounded retries for the read-merge-put in :func:`save_presentations`.
_SAVE_ATTEMPTS = 5


def load_presentations(
    store: storage.StorageFacade | None = None,
    *,
    location: str | None = None,
) -> dict[str, dict[str, Any]]:
    """``{id: {"state_digest", "presentation"}}``; ``{}`` when absent.

    Malformed lines are skipped: a damaged sidecar re-frames, it never breaks
    the read.
    """
    if store is None:
        raise TypeError("a store is required (athenaeum#3940)")
    wiki_dir = store.directory("wiki", location=location)
    try:
        raw = storage.dir_view(wiki_dir).files.read(PRESENTATIONS_FILENAME)
    except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
        return {}
    if raw is None:
        return {}
    return _parse(raw.decode("utf-8"))


def _parse(text: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(rec, dict)
            and isinstance(rec.get("id"), str)
            and isinstance(rec.get("state_digest"), str)
            and isinstance(rec.get("presentation"), dict)
        ):
            out[rec["id"]] = {
                "state_digest": rec["state_digest"],
                "presentation": rec["presentation"],
            }
    return out


def stored_presentation(
    stored: dict[str, dict[str, Any]], item_id: Any, state_digest: str
) -> dict[str, Any] | None:
    """The stored presentation for ``item_id`` iff it was framed at ``state_digest``."""
    rec = stored.get(item_id) if isinstance(item_id, str) else None
    if rec is not None and rec["state_digest"] == state_digest:
        return rec["presentation"]
    return None


def drop_presentations(wiki_dir: Path, drop: Callable[[dict[str, Any]], bool]) -> int:
    """Redact away every entry whose presentation *drop* accepts (athenaeum#4155).

    For erasure: unlike :func:`save_presentations`, no undo copy of the removed
    text is kept, and a failure raises. Returns how many entries went.
    """
    files = storage.dir_view(wiki_dir).files
    for attempt in range(_SAVE_ATTEMPTS):
        meta = files.meta(PRESENTATIONS_FILENAME)
        raw = None if meta is None else files.read(PRESENTATIONS_FILENAME)
        if meta is None or raw is None:
            return 0
        current = _parse(raw.decode("utf-8"))
        kept = {k: v for k, v in current.items() if not drop(v["presentation"])}
        if len(kept) == len(current):
            return 0
        try:
            storage.redact_file(
                wiki_dir / PRESENTATIONS_FILENAME, _render(kept), expect=meta.version
            )
        except storage.ConflictError:
            if attempt == _SAVE_ATTEMPTS - 1:
                raise
            continue
        return len(current) - len(kept)
    return 0


def _render(entries: dict[str, dict[str, Any]]) -> bytes:
    return "".join(
        json.dumps(
            {"id": k, "state_digest": v["state_digest"], "presentation": v["presentation"]},
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
        for k, v in sorted(entries.items())
    ).encode("utf-8")


def save_presentations(
    store: storage.StorageFacade,
    stored: dict[str, dict[str, Any]],
    updates: dict[str, dict[str, Any]],
    *,
    prune: bool,
    live_ids: set[str],
    location: str | None = None,
) -> bool:
    """Merge ``updates`` into ``stored`` and rewrite the sidecar if it changed.

    ``prune`` drops entries whose id is not in ``live_ids`` (only safe when the
    caller saw the whole queue). Returns ``True`` when the file is current,
    ``False`` when the write failed (logged, never raised).
    """
    wiki_dir = store.directory("wiki", location=location)
    files = storage.dir_view(wiki_dir).files
    for _attempt in range(_SAVE_ATTEMPTS):
        # Re-plan on every attempt against a fresh read: a writer that landed
        # between our read and our put is merged with, never overwritten.
        read_failed = False
        try:
            meta = files.meta(PRESENTATIONS_FILENAME)
            raw = files.read(PRESENTATIONS_FILENAME) if meta is not None else None
            if raw is not None:
                raw.decode("utf-8")
        except (OSError, UnicodeDecodeError, storage.BackendKeyError, storage.local.LocalRefusal):
            # Unreadable store: overwrite it (below) rather than conflict forever.
            meta, raw, read_failed = None, None, True
        current = _parse(raw.decode("utf-8")) if raw is not None else dict(stored)
        merged = dict(current)
        merged.update(updates)
        if prune:
            merged = {k: v for k, v in merged.items() if k in live_ids}
        if merged == current:
            return True
        try:
            files.put(
                PRESENTATIONS_FILENAME,
                _render(merged),
                expect=(
                    storage.ANY
                    if read_failed
                    else (None if meta is None or raw is None else meta.version)
                ),
            )
        except storage.ConflictError:
            continue
        except OSError as exc:
            if isinstance(exc, storage.AccessDenied):
                raise
            log.warning(
                "decisions: failed to persist presentation store %s: %s",
                wiki_dir / PRESENTATIONS_FILENAME,
                exc,
            )
            return False
        return True
    log.warning(
        "decisions: presentation store %s kept changing; not persisted this run",
        wiki_dir / PRESENTATIONS_FILENAME,
    )
    return False
