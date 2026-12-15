"""Compiled-exempt manifest — the per-file record of raw intake that must
never be compiled into the wiki (issue athenaeum#903, the `retain` disposition).

A `retain` disposition says: *this file is a long-lived SOURCE DOCUMENT, not
intake to be turned into prose.* A daily journal, an operator's running log.
It is not deleted (that is `drop`), and it is not compiled (that is `emit`) —
it stays exactly where it is, and discovery stops offering it to the reasoning
tiers on every subsequent run.

Decisions
---------

**Why a manifest under the knowledge root, and not the athenaeum#895 ingest
stamp.** The ingest stamp (``ingest-manifest.json``) is the obvious candidate —
it is already "the per-file manifest" and it already keys per raw file. It
lives under the CACHE dir, though, and that is disqualifying for this flag
specifically. The two records fail differently:

- Losing an ingest stamp row costs a re-read and a re-hash. Inconvenient.
- Losing a compiled-exempt row means a retained source document is discovered
  again, handed to the reasoning tiers, and **compiled into the wiki** — the
  exact outcome `retain` exists to prevent, arriving silently one cache wipe
  after the operator asked for the opposite.

"Discovery permanently skips it" (athenaeum#903 AC) cannot rest on a cache. So this
manifest lives in the knowledge git repo, next to the content it describes:
versioned, diffable, and recoverable from history like every other durable
decision athenaeum records.

**Why ``RawFile.ref`` as the key.** ``source/filename`` is stable across
absolute-path churn (a moved knowledge root, a test tmpdir) and is the same
identifier the audit ledger and footnotes already use, so an exempt row reads
against a ledger line without translation.

**Fails open, never fatal.** An absent, unreadable or malformed manifest yields
an EMPTY exempt set — discovery behaves exactly as it did before athenaeum#903. The
failure mode of a corrupt manifest is "a retained file is offered to the tiers
again", which is visible and recoverable; refusing to discover anything at all
would not be.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.storage import local

log = logging.getLogger(__name__)

#: Lives under ``knowledge_root`` (the knowledge git repo), NOT the cache dir —
#: see the module docstring's "Decisions" for why a cache is disqualifying.
COMPILED_EXEMPT_FILENAME = "compiled-exempt.json"

SCHEMA_VERSION = 1

#: Re-plan budget for a manifest that changes between the read and the write.
_ATTEMPTS = 5


def compiled_exempt_path(
    store: storage.StoreArg | None = None, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> Path:
    """The manifest path for the store's knowledge root."""
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    return storage.legacy_path(res, "knowledge_root") / COMPILED_EXEMPT_FILENAME


def _unreadable(path: Path) -> set[str]:
    log.warning(
        "compiled-exempt: %s is unreadable or malformed — treating the "
        "exempt set as empty for this run (issue athenaeum#903)",
        path,
    )
    return set()


def _load(
    store: storage.StoreArg | None = None, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> tuple[set[str], str | None | object]:
    """The exempt set and the manifest's version, read together.

    The version is ``None`` when the manifest is absent (create-only) and
    :data:`~athenaeum.storage.ANY` when it exists but cannot be read (it is then
    replaced, as before). The text is read after the version, so a manifest replaced
    in between makes the later ``put`` conflict instead of being overwritten.
    """
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    path = compiled_exempt_path(res.store)
    files = storage.dir_view(storage.legacy_path(res, "knowledge_root")).files
    try:
        found = files.meta(COMPILED_EXEMPT_FILENAME)
        data = None if found is None else files.read(COMPILED_EXEMPT_FILENAME)
    except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
        raise
    except (OSError, ValueError):
        return _unreadable(path), storage.ANY
    if found is None or data is None:
        return set(), None
    try:
        parsed = json.loads(data.decode("utf-8"))
    except ValueError:
        return _unreadable(path), found.version
    entries = parsed.get("exempt") if isinstance(parsed, dict) else None
    if not isinstance(entries, list):
        return set(), found.version
    return {str(e) for e in entries if isinstance(e, (str, int))}, found.version


def load_exempt(
    store: storage.StoreArg | None = None, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> set[str]:
    """Load the set of compiled-exempt ``RawFile.ref`` keys.

    Fails open: absent / unreadable / malformed => ``set()``. A storage refusal
    (``AccessDenied``, ``LocalRefusal``, ``BackendKeyError``) is not "unreadable" and
    propagates.
    """
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    return _load(res.store)[0]


def mark_exempt(
    store: storage.StoreArg | None,
    refs: list[str] | set[str],
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> set[str]:
    """Merge *refs* into the compiled-exempt manifest and persist it.

    Idempotent: re-marking an already-exempt ref is a no-op on disk. Returns the full
    exempt set after the merge.

    The manifest is stored under compare-and-swap: when it changed between the read and
    the write, the merge is planned again from a fresh read (never replayed from the
    stale set), up to :data:`_ATTEMPTS` times, then
    :class:`~athenaeum.storage.ConflictError` is raised.
    """
    res = storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root)
    files = storage.dir_view(storage.legacy_path(res, "knowledge_root")).files
    for _attempt in range(_ATTEMPTS):
        current, version = _load(res.store)
        merged = current | {str(r) for r in refs}
        if merged == current and version is not None:
            return merged
        payload: dict[str, Any] = {
            "version": SCHEMA_VERSION,
            "exempt": sorted(merged),
        }
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        try:
            files.put(COMPILED_EXEMPT_FILENAME, text.encode("utf-8"), expect=version)
        except storage.ConflictError:
            continue
        return merged
    manifest_dir = storage.legacy_path(res, "knowledge_root")
    raise storage.ConflictError(
        f"compiled-exempt manifest under {manifest_dir} kept changing; "
        f"gave up after {_ATTEMPTS} attempts"
    )
