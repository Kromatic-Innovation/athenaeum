# SPDX-License-Identifier: Apache-2.0
"""What the search index still owes: pages changed and the index does not know yet.

A command that changes pages leaves a mark before the first change, and the refresh that
follows removes it. A refresh that was busy, failed or was killed leaves it in place, and
the next ``athenaeum ingest`` sees it, even when that tick has nothing else to do. Without
it a compile that was killed before its refresh would stay unseen: its notes are gone, so
no later tick finds work.

A command marks once, however many pages it goes on to change, so a refresh by another
process leaves the mark of a writer that still runs. The mark goes with that writer's own
refresh, or with the first one after it died. A server marks every change instead, and
any refresh that began after a mark removes it.

The file also says when the vector index was left behind on purpose, because catching up
would embed too many pages. No tick acts on that; ``athenaeum doctor`` reports it, and the
next complete refresh clears it.

It lives at ``<cache_dir>/index-refresh-owed.json``, beside the index, and names the
knowledge folder of each mark, as one cache can serve two. It is advisory: ``run``,
``session-end`` and ``reindex`` compare the index with the pages themselves.

Layering: L2 leaf. Imports :mod:`athenaeum.storage` and :mod:`athenaeum.clock` only.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from athenaeum.clock import now_iso
from athenaeum.storage import ANY, local, page_changes

log = logging.getLogger(__name__)

#: File name of the marks under the index cache dir.
MARK_NAME = "index-refresh-owed.json"

#: Times an update reads and plans again when another process changed the file.
_ATTEMPTS = 8


def _root(root: Path) -> str:
    return str(local.probe(root).resolved)


def _read(cache_dir: Path) -> tuple[dict[str, Any], Any]:
    """The marks by token under ``marks`` and the version; ``ANY`` replaces a bad file."""
    if not local.probe(cache_dir / MARK_NAME).exists:
        return {"marks": {}}, None
    try:
        found = local.state("index_refresh_owed", cache_dir=cache_dir).get()
    except (OSError, ValueError, local.LocalRefusal):
        return {"marks": {}}, ANY
    if found is None:
        return {"marks": {}}, None
    held = found.value if isinstance(found.value, dict) else {}
    marks = held.get("marks")
    return {**held, "marks": marks if isinstance(marks, dict) else {}}, found.version


def _update(cache_dir: Path, plan: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """Store what *plan* makes of the current state. Never raises: this stops no command."""
    try:
        for _ in range(_ATTEMPTS):
            held, version = _read(cache_dir)
            wanted = plan(held)
            if wanted == held:
                return
            local.ensure_cache_root(cache_dir)
            try:
                local.state("index_refresh_owed", cache_dir=cache_dir).put(wanted, expect=version)
            except local.VersionConflict:
                continue
            return
        log.warning("the index-refresh mark kept changing; it was not updated")
    except (OSError, ValueError, local.LocalRefusal) as exc:
        log.warning("could not update the index-refresh mark: %s", exc)


def _runs(pid: object) -> bool:
    """Whether the process that left a mark still runs; a server's mark names none."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True  # another user's process
    except OSError:
        return False
    return True


def record(cache_dir: Path, root: Path, *, every: bool = False) -> None:
    """Leave a mark for the knowledge folder *root*; *every* when each change leaves one."""
    where, token = _root(root), uuid.uuid4().hex
    mark = {"root": where, "pid": 0 if every else os.getpid(), "since": now_iso()}

    def plan(held: dict[str, Any]) -> dict[str, Any]:
        # A server's newer mark stands for its earlier ones.
        kept = {
            k: v
            for k, v in held["marks"].items()
            if not (every and v.get("pid") == 0 and v.get("root") == where)
        }
        return {**held, "marks": {**kept, token: mark}}

    _update(cache_dir, plan)


def seen(cache_dir: Path, root: Path) -> frozenset[str]:
    """The marks of *root* as they are now; read them before a refresh begins."""
    where = _root(root)
    return frozenset(k for k, v in _read(cache_dir)[0]["marks"].items() if v.get("root") == where)


def settle(
    cache_dir: Path, root: Path, before: frozenset[str], *, vector_left: str | None = None
) -> None:
    """The index was compared with the pages of *root* after *before* was read.

    A mark that is not in *before* belongs to a later change and stays, and so does that
    of another process that is still running. *vector_left* says why the vector index was
    not brought up to date with the rest.
    """
    marks = _read(cache_dir)[0]["marks"]
    done = {
        token
        for token in before & marks.keys()
        if marks[token].get("pid") == os.getpid() or not _runs(marks[token].get("pid"))
    }
    if any(marks[token].get("pid") == os.getpid() for token in done):
        page_changes.settled()

    def plan(held: dict[str, Any]) -> dict[str, Any]:
        kept = {k: v for k, v in held["marks"].items() if k not in done}
        rest = {k: v for k, v in held.items() if k not in ("marks", "vector_left")}
        if vector_left is not None:
            since = (held.get("vector_left") or {}).get("since") or now_iso()
            rest["vector_left"] = {"since": since, "reason": vector_left}
        return {**rest, "marks": kept}

    _update(cache_dir, plan)


def vector_left(cache_dir: Path) -> tuple[str, str] | None:
    """Since when, and why, the vector index was left behind; ``None`` when it was not."""
    left = _read(cache_dir)[0].get("vector_left")
    if not isinstance(left, dict):
        return None
    return str(left.get("since")), str(left.get("reason"))
