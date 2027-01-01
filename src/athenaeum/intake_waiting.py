# SPDX-License-Identifier: Apache-2.0
"""Why each raw file counted by ``ingest`` is still waiting (athenaeum#4159).

``ingest`` detects new or changed intake by hashing every ``*.md`` under the raw
root; the compile phases claim a narrower set. This module sorts the difference
by owner, so a file no phase will ever compile stops counting as work and one a
later phase handles is stamped when that phase has run.

Read-only: no file is moved, no ledger is written, no model is called.
"""

from __future__ import annotations

import functools
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from athenaeum import queue_file, storage, stuck_ledger
from athenaeum.intake import (
    AUTO_MEMORY_FILE_RE,
    RAW_FILE_RE,
    auto_memory_type_from_frontmatter,
    unsupported_format_key,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import STORE_RAW_DIRNAME, local
from athenaeum.store_ids import is_store_id

#: Owners of files that stay counted until the owning phase has handled them.
OWNER_ENTITY = "entity"
OWNER_AUTO_MEMORY = "auto-memory"
OWNER_STORE_INTAKE = "store-intake"

#: Reasons no phase will compile a file as it now stands. Not counted as work.
HELD_STUCK = "stuck"
HELD_NEVER_INGEST = "never-ingest"
#: Held for privacy, and nothing that decides about it has changed (athenaeum#4002).
HELD_PRIVACY = "privacy"
#: It has a question to ask, and the decision queue cannot be read (athenaeum#4534).
HELD_QUEUE = "decision-queue"
NO_SOURCE_DIRECTORY = "no-source-directory"
NESTED_TOO_DEEP = "nested-too-deep"
COMPILED_EXEMPT = "compiled-exempt"
UNSUPPORTED_FORMAT = "unsupported-format"
UNCLAIMED = "unclaimed"
#: Under an extra intake root, and not claimed by the auto-memory compile.
NOT_AUTO_MEMORY = "not-auto-memory"
#: Under ``raw/_stores/`` where the store dispatch does not read.
NOT_STORE_INTAKE = "not-store-intake"
#: An auto-memory file the current config or policy leaves out. Not stamped.
POLICY_EXCLUDED = "policy-excluded"


def held_raw_refs(
    wiki_store: storage.StorageFacade,
    raws: Iterable[Any],
    *,
    stuck_threshold: int,
    location: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, str]:
    """``ref -> reason`` for discovered raws the entity tier holds out for good.

    A raw is held while its content still hashes to the ledger entry that held
    it: stuck at *stuck_threshold* failures, or refused by a never-ingest class. One held
    for privacy waits until something that decides about it changes, and one with a question
    to ask while the decision queue cannot be read.
    Backoff and batch leases end on their own, so they are not listed.
    """
    stuck = stuck_ledger.load_stuck_ledger(wiki_store, location)
    refused = stuck_ledger.load_never_ingest_holdouts(wiki_store, location)
    memory = storage.HeldMemory(wiki_store, config, "")
    held: dict[str, str] = {}
    if not stuck and not refused and not memory:
        return held
    closed = (
        any(e.get("last_error") == stuck_ledger.QUEUE_UNREADABLE for e in stuck.values())
        and queue_file.problem(wiki_store.queue, location=location) is not None
    )
    for raw in raws:
        path = getattr(raw, "path", None)
        if path is not None and memory.held(
            raw.ref, functools.partial(storage.read_file, path), whoever=True
        ):
            held[raw.ref] = HELD_PRIVACY
            continue
        entry, never = stuck.get(raw.ref), refused.get(raw.ref)
        if entry is None and never is None:
            continue
        digest = stuck_ledger.stuck_content_hash(raw)
        if (
            entry is not None
            and entry.get("hash") == digest
            and int(entry.get("failures", 0)) >= stuck_threshold
        ):
            held[raw.ref] = HELD_STUCK
        elif (
            closed
            and entry is not None
            and entry.get("hash") == digest
            and entry.get("last_error") == stuck_ledger.QUEUE_UNREADABLE
        ):
            held[raw.ref] = HELD_QUEUE
        elif never is not None and never.get("hash") == digest:
            held[raw.ref] = HELD_NEVER_INGEST
    return held


def never_claimable_auto_memory(path: Path, extra_roots: Collection[Path]) -> bool:
    """Whether no config or policy could make auto-memory discovery claim *path*.

    True for a file not directly in a scope directory, an entity-named file
    there, and one with neither a typed name nor a declared type. Anything else
    was left out by a setting that can change.
    """
    for root in extra_roots:
        if path.is_relative_to(root):
            if len(path.relative_to(root).parts) != 2:
                return True
            break
    if AUTO_MEMORY_FILE_RE.match(path.name):
        return False
    if RAW_FILE_RE.match(path.name):
        return True
    try:
        data = storage.read_file(path)
    except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
        raise
    except OSError:
        return False
    if data is None:
        return False
    meta, _body = parse_frontmatter(data.decode("utf-8", errors="replace"))
    return auto_memory_type_from_frontmatter(meta) is None


def read_set_aside(cache_dir: Path) -> dict[str, str]:
    """``rel -> reason`` for the files the ingest stamp reports as set aside."""
    try:
        found = local.state("ingest_manifest", cache_dir=cache_dir).get()
    except (OSError, ValueError, KeyError, local.LocalRefusal):
        return {}
    value = None if found is None else found.value
    rows = value.get("set_aside") if isinstance(value, dict) else None
    return {str(k): str(v) for k, v in rows.items()} if isinstance(rows, dict) else {}


def batches_for_queue(rows: Mapping[str, str]) -> list[str]:
    """The correction batches among the set-aside *rows* that wait for the decision queue
    (athenaeum#4534). A note is in there too when it waits, but only as ``*.md``."""
    return [rel for rel, why in rows.items() if why == HELD_QUEUE and rel.endswith(".jsonl")]


def set_aside_summary(cache_dir: Path) -> tuple[dict[str, int], str]:
    """``({reason: count}, where the names are)`` for the ingest stamp's set-aside
    files; the counts are empty when there are none."""
    counts = Counter(read_set_aside(cache_dir).values())
    where = f"{cache_dir / 'ingest-manifest.json'} under set_aside"
    return dict(sorted(counts.items())), where


def classify_waiting(
    files: Mapping[str, tuple[Path, tuple[str, ...]]],
    *,
    claimable: Mapping[Path, str],
    held: Mapping[str, str],
    extra_roots: Collection[Path],
    exempt_refs: Collection[str],
) -> tuple[dict[str, str], dict[str, str]]:
    """Split *files* into ``(rel -> owner, rel -> reason set aside)``.

    *files* maps each counted file to its resolved path and its parts below
    the raw root (empty when it lies outside it). *claimable* maps the resolved
    path of every file the entity tier discovers to its ref; *held* is
    :func:`held_raw_refs` for those refs.
    """
    pending: dict[str, str] = {}
    set_aside: dict[str, str] = {}
    roots = [local.probe(r).resolved for r in extra_roots]
    for rel, (path, parts) in files.items():
        ref = claimable.get(path)
        if ref is not None:
            if ref in held:
                set_aside[rel] = held[ref]
            else:
                pending[rel] = OWNER_ENTITY
            continue
        if any(path.is_relative_to(root) for root in roots):
            pending[rel] = OWNER_AUTO_MEMORY
            continue
        if not parts:
            pending[rel] = OWNER_ENTITY  # outside the raw root: cannot tell
        elif parts[0] == STORE_RAW_DIRNAME:
            if (
                len(parts) > 2
                and is_store_id(parts[1])
                and not any(part.startswith(".") for part in parts[2:])
            ):
                pending[rel] = OWNER_STORE_INTAKE
            else:
                set_aside[rel] = NOT_STORE_INTAKE
        elif len(parts) == 1:
            set_aside[rel] = NO_SOURCE_DIRECTORY
        elif len(parts) > 3:
            set_aside[rel] = NESTED_TOO_DEEP
        elif f"{parts[0]}/{parts[-1]}" in exempt_refs:
            set_aside[rel] = COMPILED_EXEMPT
        elif unsupported_format_key(path) is not None:
            set_aside[rel] = UNSUPPORTED_FORMAT
        else:
            set_aside[rel] = UNCLAIMED
    return pending, set_aside
