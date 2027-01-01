# SPDX-License-Identifier: Apache-2.0
"""Raw-intake discovery + tier-0 passthrough primitives (issue athenaeum#545).

These three functions — :func:`discover_raw_files`, :func:`discover_auto_memory_files`,
and :func:`tier0_passthrough` — were previously module-level in
:mod:`athenaeum.librarian` (the L4 run-loop hub). Because they are shared
*inputs* to the run loop rather than part of it, the SCC siblings that need
them (``merge``, ``tiers``, ``batch``, ``status``, ``drain``) had to reach
BACK into ``librarian`` via function-local (deferred) imports — the
load-bearing back-edges that formed the librarian-centered import cycle.

Hoisting them DOWN to this leaf module lets every SCC sibling import them at
TOP level from here, so those deferred back-edges become unnecessary and are
removed (see issue athenaeum#545). :mod:`athenaeum.vecmath` (issue athenaeum#542) is the
precedent for this "hoist a shared primitive to a lower layer to dissolve a
cycle" move.

Layering: L2 primitive. Imports only leaf/service modules that do NOT import
any SCC member back — :mod:`athenaeum.models`, :mod:`athenaeum.config`,
:mod:`athenaeum.ephemeral`, :mod:`athenaeum._lint`, :mod:`athenaeum.schemas`,
:mod:`athenaeum.storage.filestore`, (issue athenaeum#797)
:mod:`athenaeum.corrections_envelope`, a stdlib-only leaf, (issue athenaeum#1452)
:mod:`athenaeum.session_recovery`, a stdlib-only L0/L1 primitive, and (issue athenaeum#2038)
:mod:`athenaeum.storage.runlock`, which imports only :mod:`athenaeum.storage.filestore` (L0/L1)
and never any SCC member, and (issue athenaeum#2159)
:mod:`athenaeum.frontmatter_edit`, an L1 leaf whose only athenaeum import is
:mod:`athenaeum.transcript_verify` (also L1). It must NEVER import ``librarian``, ``merge``,
``tiers``, ``pending_merges``, ``batch``, ``status``, ``retire``, or
``wiki_dedupe`` (that would re-introduce the cycle this module exists to
break). ``librarian`` re-exports these three names for backward compatibility,
so existing ``from athenaeum.librarian import discover_raw_files`` call sites
(and the public ``athenaeum.discover_raw_files`` re-export) keep working.

Issue athenaeum#797 (`docs/design/field-corrections.md` §3.1): a field-correction batch is
a `.jsonl` file living in the ORDINARY `raw/<source>/` tree — no reserved
subtree, no second discovery walk. :func:`discover_raw_files` recognizes one
by shape (its first line parses as a valid batch envelope, per
:func:`athenaeum.corrections_envelope.parse_batch_envelope`) and skips it — claimed by
the correction phase, which reads it directly rather than through this
function. Every OTHER `.jsonl` (malformed batch, unknown `schema_version`,
or a file that never claimed to be a batch at all) is ordinary intake,
exactly like a `.md` file — this is the only correction-shape knowledge this
function carries, and it must not carry any more than that (§3.1: "There is
no reserved subtree and no separate discovery function").
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

from athenaeum import storage
from athenaeum._lint import (
    _strip_self_reference,
    _strip_self_reference_merge_rejected_with,
)
from athenaeum.compiled_exempt import load_exempt
from athenaeum.config import extra_intake_entries, resolve_extra_intake_roots
from athenaeum.config_core import resolve_cache_dir
from athenaeum.corrections_envelope import KNOWN_SCHEMA_VERSIONS, parse_batch_envelope
from athenaeum.dimensions import stamp_recorded_time, validate_intake_temporal
from athenaeum.ephemeral import classify_ephemeral
from athenaeum.frontmatter_stamp import stamp_in_place
from athenaeum.intake_settings import (
    resolve_ephemeral_scopes,
    resolve_non_intake_sources,
    resolve_operational_markers,
    resolve_raw_file_max_bytes,
    resolve_raw_retention_max_file_bytes,
    resolve_raw_retention_max_source_bytes,
)
from athenaeum.models import (
    AI_ATTRIBUTED_SOURCE_TYPES,
    AutoMemoryFile,
    ContentReader,
    EntityIndex,
    RawFile,
    WikiEntity,
    coerce_source_type,
    has_unreadable_frontmatter,
    match_frontmatter,
    note_blocks,
    opens_frontmatter,
    parse_asserter,
    parse_bucket,
    parse_claim_kind,
    parse_deprecated,
    parse_frontmatter,
    parse_merge_rejected_with,
    parse_model,
    parse_on_behalf_of,
    parse_refines,
    parse_superseded_by,
    parse_supersedes,
    refuse_folder_as_store,
    render_frontmatter,
    safe_source_ref,
    slugify,
    validity_bound_str,
)
from athenaeum.note_progress import progress_of
from athenaeum.note_rights import rights_of
from athenaeum.page_names import (
    page_uid,
    public_links,
    public_name,
    repeatable_id,
    uid_is_not_looked_up,
    with_cut_values,
    without_slugs,
)
from athenaeum.person_registry import PERSON_TYPE, PersonRegistry, PersonRegistryEntry
from athenaeum.privacy_decide import settle_note
from athenaeum.recovery_yield import evaluate as evaluate_recovery_yield
from athenaeum.recovery_yield import resolve_threshold as resolve_recovery_yield_threshold
from athenaeum.recovery_yield import write_state as write_recovery_yield_state
from athenaeum.schemas import validate_wiki_meta
from athenaeum.session_recovery import (
    BASIS_TIME_WINDOW,
    BASIS_WRITE_CITED,
    SessionRecoverer,
    default_projects_root,
    written_at_from_frontmatter,
)
from athenaeum.storage import (
    AUTO_MEMORY_SKIP_NAMES,
    STORE_RAW_DIRNAME,
    RunLock,
    load_config,
    local,
    out_of_scope_sources,
)
from athenaeum.store_ids import is_store_id
from athenaeum.store_links import admit_page_write

log = logging.getLogger(__name__)

#: Matches an existing (but falsy -- null or empty-string) ``originSessionId``
#: key line within the frontmatter block, so a backfill can REPLACE it rather
#: than append a second key (athenaeum#2044 review finding): the
#: ``existing is not None and str(existing).strip()`` check below only
#: short-circuits on a non-empty value, so ``originSessionId: null`` /
#: ``originSessionId: ""`` both fall through to the write path, and a blind
#: end-of-block append would otherwise leave two ``originSessionId:`` lines
#: in the same block.
_ORIGIN_SESSION_KEY_LINE_RE = re.compile(r"^originSessionId\s*:[^\r\n]*", re.MULTILINE)


class OriginSessionWriteNotLocked(RuntimeError):
    """Raised by :func:`persist_recovered_origin_session_id` when called
    without an acquired :class:`athenaeum.storage.runlock.RunLock` (issue athenaeum#2038).

    Mirrors :mod:`athenaeum.verdicts`'s ``_require_lock`` / ``LockNotHeld``
    single-appender guard (issue athenaeum#712): this module reuses
    :mod:`athenaeum.storage.runlock` rather than inventing a second lock, and enforces
    the requirement at the API boundary rather than leaving it an unstated
    convention.
    """


#: Errors that make a best-effort read "fail": the caller skips the file. This includes
#: ``AccessDenied`` (a ``PermissionError``); only ``frontmatter_stamp.stamp_in_place``, whose read
#: precedes a write, lets ``AccessDenied`` and ``LocalRefusal`` propagate.
_READ_ERRORS = (OSError, UnicodeDecodeError, local.LocalRefusal, storage.BackendKeyError)


def _is_dir(path: Path) -> bool:
    return local.probe(path).is_dir


#: What a store's reader raises for a file behind a link it was not told of.
_LINK_REFUSALS = (storage.BackendKeyError, PermissionError)


def _resolved(path: Path) -> Path:
    """*path* with symlinks followed and made absolute (``Path.resolve``)."""
    return local.probe(path).resolved


def _raw_view(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
) -> storage.DirView:
    """A view of the raw tree. A scope directory under an intake root is ordinarily a
    symlink into the Claude Code projects directory: the view follows links that lead
    there, and only there."""
    raw_dir = store.directory("raw", location=location)
    return storage.dir_view(raw_dir, external_roots=[default_projects_root()])


def _read_first_line(path: Path) -> str | None:
    """The first line of *path* (a bounded read, widened until a line end shows), or
    ``None`` when the file is absent. Read failures raise ``_READ_ERRORS``."""
    files = storage.dir_view(path.parent).files
    data: bytes | None = b""
    for limit in (64 * 1024, 1024 * 1024, None):
        data = files.read(path.name, limit)
        if data is None:
            return None
        if limit is None or b"\n" in data or len(data) < limit:
            break
    assert data is not None
    return data.split(b"\n", 1)[0].decode("utf-8")


#: Prose raw files may declare ``intake_format: <int>`` in frontmatter (athenaeum#3316).
#: Absent means ``1``. This is the set of versions this build accepts: the current
#: version is ``1`` and there is no previous one. A file declaring any other value is
#: set aside by discovery, never compiled on a guess. The corrections-batch counterpart
#: is :data:`athenaeum.corrections_envelope.KNOWN_SCHEMA_VERSIONS`.
PROSE_FORMAT_VERSIONS: tuple[int, ...] = (1,)

#: The one frontmatter key that is the engine's own: dropped, and nothing else, before
#: a compiled page is written.
INTAKE_FORMAT_KEY = "intake_format"

#: Bounded head read when looking for ``intake_format`` (widened if the frontmatter
#: block is not closed within it).
_FORMAT_PROBE_LIMITS = (64 * 1024, 1024 * 1024, None)


def _accepted_version(value: object, accepted: Iterable[int]) -> bool:
    # bool is an int subclass; exclude it explicitly.
    return isinstance(value, int) and not isinstance(value, bool) and value in set(accepted)


def _declared_prose_format(path: Path) -> tuple[bool, object]:
    """``(declared, value)`` for ``intake_format`` in the frontmatter of the ``.md`` *path*."""
    files = storage.dir_view(path.parent).files
    for limit in _FORMAT_PROBE_LIMITS:
        data = files.read(path.name, limit)
        if data is None:
            return False, None
        text = data.decode("utf-8", errors="replace")
        if not opens_frontmatter(text):
            return False, None
        closed = match_frontmatter(text) is not None
        if closed or limit is None or len(data) < limit:
            if not closed or INTAKE_FORMAT_KEY.encode() not in data:
                return False, None
            meta, _body = parse_frontmatter(text)
            # Non-mapping YAML parses to a non-dict: no declaration (version 1).
            if not isinstance(meta, dict) or INTAKE_FORMAT_KEY not in meta:
                return False, None
            return True, meta[INTAKE_FORMAT_KEY]
    return False, None  # pragma: no cover - the last limit is None


def unsupported_format_key(path: Path) -> str | None:
    """The key (``"intake_format"`` or ``"schema_version"``) by which *path* declares a
    format version this build does not accept, else ``None`` (athenaeum#3316).

    The ONE rule discovery, ``status``, backlog counts and ``athenaeum intake check``
    share. A ``.jsonl`` declares when its first line is a JSON object with a
    ``schema_version`` key whose value is not in
    :data:`athenaeum.corrections_envelope.KNOWN_SCHEMA_VERSIONS` and which declares itself a
    batch header (``record == "batch"``, as
    :func:`~athenaeum.corrections_envelope.parse_batch_envelope` requires); a ``.md``
    declares when its frontmatter carries ``intake_format`` with a value not in
    :data:`PROSE_FORMAT_VERSIONS` (a null or non-integer value is not accepted). A
    file that cannot be read is not unsupported: it falls through to ordinary intake.
    A valid batch header is never unsupported.
    """
    suffix = path.suffix.lower()
    try:
        if suffix == ".jsonl":
            first_line = _read_first_line(path)
            if first_line is None or not first_line.strip():
                return None
            try:
                obj = json.loads(first_line)
            except ValueError:
                return None
            # Only a line that declares itself a batch header (the same `record`
            # test `parse_batch_envelope` makes) can be an unsupported batch; any
            # other `.jsonl` (an event log, say) is ordinary prose intake.
            if (
                not isinstance(obj, dict)
                or obj.get("record") != "batch"
                or "schema_version" not in obj
            ):
                return None
            if _accepted_version(obj["schema_version"], KNOWN_SCHEMA_VERSIONS):
                return None
            return "schema_version"
        if suffix == ".md":
            declared, value = _declared_prose_format(path)
            if declared and not _accepted_version(value, PROSE_FORMAT_VERSIONS):
                return INTAKE_FORMAT_KEY
    except (*_READ_ERRORS, ValueError):
        return None
    return None


def persist_recovered_origin_session_id(
    path: Path, session_id: str, *, lock: RunLock
) -> bool:
    """Back-fill ``originSessionId: <session_id>`` into *path*'s frontmatter.

    Issue athenaeum#2038: :func:`discover_auto_memory_files` RECOVERS an origin
    session for a memory file that declares none, but (before this function
    existed) kept the recovered value in memory only -- nothing wrote it back
    to disk, so the ``correct_*`` provenance gate
    (:func:`athenaeum.resolutions._member_origin_and_claim`) read the
    file's own frontmatter on the NEXT run and found nothing there again,
    refusing with "no origin session recorded" even though the transcript
    that would authorize it still existed.

    Mirrors :func:`athenaeum.memory_class_backfill.insert_memory_class`'s
    textual-insertion approach rather than a ``parse_frontmatter`` ->
    :func:`athenaeum.models.render_frontmatter` round trip: the latter would
    reflow key order/quoting on every OTHER key in the block, so a second run
    would differ from the first on bytes this function never meant to touch.
    The new key is appended as a single plain (unquoted) ``key: value`` line
    at the end of the existing block -- every other byte, including the body,
    is untouched.

    Returns ``True`` iff the file was rewritten, ``False`` for every
    no-op case:

    * *path* has no YAML frontmatter block at all (never synthesize one).
    * The text between the ``---`` lines is no set of fields: it is the writer's
      own, or a block that cannot be read, and no key goes into it (athenaeum#4543).
    * *path* already carries a non-empty ``originSessionId`` (idempotent --
      the file's own existing claim always outranks a re-recovered one, and a
      file that already has the key is never rewritten -- byte- and
      mtime-identical on a second call).
    * The read fails (``OSError``/``UnicodeDecodeError``) -- best-effort,
      same tolerance :func:`discover_auto_memory_files` already applies to
      every other per-file read in this module.

    Requires an ALREADY-ACQUIRED *lock* -- raises
    :class:`OriginSessionWriteNotLocked` otherwise, checked FIRST, before any
    of the no-op conditions above, so a caller that passes an unacquired lock
    learns that it is misusing the API even on an input that would have been
    a no-op anyway. This function does not itself call :meth:`RunLock.acquire`
    (mirrors :mod:`athenaeum.verdicts`'s writers) -- a second, independent
    acquire from within an already-locked run would deadlock on the same-
    process ``flock`` (see ``runlock.py``'s own module docstring).
    """
    if not getattr(lock, "acquired", False):
        raise OriginSessionWriteNotLocked(
            "intake: persisting a recovered originSessionId requires an "
            "acquired RunLock (issue athenaeum#2038); the caller must hold "
            "the same lock the mutating command acquired, not a fresh, "
            "unacquired RunLock instance."
        )

    def plan(text: str) -> str | None:
        if has_unreadable_frontmatter(text):
            return None
        meta, _body = parse_frontmatter(text)
        existing = meta.get("originSessionId")
        if existing is not None and str(existing).strip():
            return None
        match = match_frontmatter(text)
        if match is None:
            return None
        newline = "\r\n" if "\r\n" in text[: match.end()] else "\n"
        block_start, block_end = match.start(1), match.end(1)
        block = text[block_start:block_end]
        key_match = _ORIGIN_SESSION_KEY_LINE_RE.search(block)
        if key_match is not None:
            # A falsy key (null/empty) is already present in the block -- replace
            # that line in place instead of appending a duplicate key.
            new_block = (
                block[: key_match.start()]
                + f"originSessionId: {session_id}"
                + block[key_match.end() :]
            )
            return text[:block_start] + new_block + text[block_end:]
        return f"{text[:block_end]}{newline}originSessionId: {session_id}{text[block_end:]}"

    return stamp_in_place(path, plan)


# Raw file naming: {timestamp}-{uuid8}.md or (issue athenaeum#797) {timestamp}-{uuid8}.jsonl
# -- the same filename convention a correction batch uses
# (docs/design/field-corrections.md §3.1), widened here so a batch's timestamp/uuid
# still parse like any other raw-intake file. The extension is NOT what
# decides whether a .jsonl is claimed by the correction phase -- shape
# (parse_batch_envelope on the first line) decides that, in the caller below.
RAW_FILE_RE = re.compile(r"^(\d{8}T\d{6}Z?)-([0-9a-f]{8})\.(?:md|jsonl)$", re.IGNORECASE)

# Auto-memory file naming: <prefix>_<slug>.md where prefix is one of
# feedback|project|reference|user|Recall. Slug is underscore-separated
# lowercase, but the regex only constrains the prefix — typo bodies
# (e.g. project_foo_bar.md) must still match so C2 clustering
# can dedupe them downstream. The ``Recall`` prefix is capitalized in
# production (see raw/auto-memory/.../Recall_architecture.md); lowercase
# ``recall_`` is also accepted defensively.
AUTO_MEMORY_FILE_RE = re.compile(
    r"^(feedback|project|reference|user|Recall|recall)_(.+)\.md$"
)

#: Auto-memory types accepted from a file's OWN FRONTMATTER when its filename
#: misses :data:`AUTO_MEMORY_FILE_RE`. Same closed vocabulary as that regex's
#: prefix group -- the frontmatter fallback widens WHERE the type may be
#: declared, never WHICH types are legal.
#:
#: Claude Code's memory writer names files ``<kebab-slug>.md`` and records the
#: type as ``metadata.type`` in frontmatter rather than as a filename prefix.
#: Measured on the live store 2026-08-25: 2 of 188 files carried a conforming
#: filename, so 186 real memories were silently invisible to every discovery
#: path -- the exact failure athenaeum#836's audit exists to surface, and the
#: count grew every session.
_AUTO_MEMORY_FRONTMATTER_TYPES: frozenset[str] = frozenset(
    {"feedback", "project", "reference", "user", "recall"}
)


def auto_memory_type_from_frontmatter(meta: dict[str, Any] | None) -> str | None:
    """Return the auto-memory type declared in *meta*, or ``None``.

    Reads ``metadata.type`` (the shape Claude Code's memory writer emits),
    falling back to a top-level ``memory_type``. Returns ``None`` for any
    value outside :data:`_AUTO_MEMORY_FRONTMATTER_TYPES`, so an arbitrary
    ``type:`` (``person``, ``company``, ...) never turns an entity-schema
    page into auto-memory intake.

    Shared by :func:`discover_auto_memory_files` and
    :mod:`athenaeum.intake_audit` so discovery and the audit that backstops
    it cannot drift apart on what counts as claimed.
    """
    if not isinstance(meta, dict):
        return None
    block = meta.get("metadata")
    if isinstance(block, dict):
        declared = block.get("type")
    elif isinstance(block, str):
        # Observed in the live store: a handful of files collapse the block to
        # a scalar (`metadata: feedback`) instead of `metadata: {type: ...}`.
        declared = block
    else:
        declared = None
    if declared is None:
        declared = meta.get("memory_type")
    if not isinstance(declared, str):
        return None
    value = declared.strip().lower()
    return value if value in _AUTO_MEMORY_FRONTMATTER_TYPES else None

# Filenames to skip in auto-memory scope scan. ``MEMORY.md`` is the
# per-scope curated index generated by build-per-scope-memory-index.py
# (mirrors search.py's _INTAKE_SKIP_NAMES contract). Non-.md files are
# already filtered by the glob, but ``_migration-log.jsonl`` lives at
# raw/auto-memory/ root — excluded by the directory-only iteration below.
_AUTO_MEMORY_SKIP_NAMES: frozenset[str] = AUTO_MEMORY_SKIP_NAMES


def _raise_if_knowledge_root_is_actually_raw_root(
    store: storage.StorageFacade,
    config: dict[str, object] | None,
) -> None:
    """Raise ``ValueError`` naming ``knowledge_root`` when *knowledge_root*
    looks like it is actually ``knowledge_root/raw`` -- the raw-intake
    root itself -- one level too deep (issue athenaeum#1134).

    Every ``recall.extra_intake_roots`` entry (default ``raw/auto-memory``)
    is resolved RELATIVE TO ``knowledge_root``. Pass the raw root
    (``knowledge_root/raw``) where ``knowledge_root`` is expected and every
    entry resolves one level too deep (``raw_root/raw/auto-memory`` instead
    of the real ``raw_root/auto-memory``), so :func:`resolve_extra_intake_roots`
    finds nothing and warns -- indistinguishable, to a caller, from "no
    extra intake configured" (this is exactly the ``raw_root``-passed-as-
    ``knowledge_root`` mistake the issue's retro traces).

    Detected by noticing an entry's LAST path segment (e.g.
    ``auto-memory``) sitting directly under *knowledge_root* while the
    full configured relative entry (``raw/auto-memory``) does not exist
    there -- the one-level shift the mistake produces. Only called on the
    already-empty-roots fallback path, and only inspects MULTI-SEGMENT
    relative entries (a single-segment entry, e.g. ``auto-memory``, or an
    absolute path has no "shift" to detect). A knowledge root that simply
    has not been populated yet (no matching directory at either depth)
    triggers nothing here and falls through to the ordinary "nothing
    configured" empty-list return -- this guard flags a *positive* sign of
    misuse, never the mere absence of one.
    """
    knowledge_dir = store.directory()
    resolved_config = config if config is not None else load_config(knowledge_dir)
    recall_cfg = resolved_config.get("recall") if isinstance(resolved_config, dict) else None
    raw_entries = recall_cfg.get("extra_intake_roots") if isinstance(recall_cfg, dict) else None
    if not isinstance(raw_entries, list):
        return
    for item in raw_entries:
        if not isinstance(item, str) or not item.strip():
            continue
        entry = Path(item)
        if entry.is_absolute() or len(entry.parts) < 2:
            continue  # nothing to shift for a single-segment or absolute entry
        shifted = knowledge_dir / entry.name
        intended = knowledge_dir / entry
        if _is_dir(shifted) and not _is_dir(intended):
            raise ValueError(
                f"knowledge_root={knowledge_dir!r} looks like the raw-intake "
                f"root itself, not the knowledge root: found "
                f"'{entry.name}/' directly inside it but no '{entry}/'. Pass "
                "the knowledge root (raw_root.parent), not raw_root, as "
                "knowledge_root."
            )


def _raise_if_raw_root_is_actually_knowledge_root(
    store: storage.StorageFacade,
    *,
    param_name: str,
    location: str | None = None,
) -> None:
    """Raise ``ValueError`` naming *param_name* when *raw_root* is not a
    plausible raw-intake root but the knowledge root one level up instead
    (issue athenaeum#1134).

    A knowledge root's own two top-level children are ``wiki/`` and
    ``raw/`` (see this module's docstring and e.g.
    ``tests/test_librarian_auto_memory.py``'s fixtures). A raw-intake
    root's own children are SOURCE directories (``sessions``,
    ``auto-memory``, ``answers``, ...) -- no production source and no test
    fixture in this repo names one ``wiki`` or ``raw``. So either name
    appearing as a direct child of *raw_root* is the adjacent-wrong-root
    mistake this guards against: the caller passed the knowledge root
    (whose ``raw/`` child is the value this function actually wants)
    instead of ``knowledge_root / "raw"`` itself.

    Only fires when *raw_root* already exists as a directory -- a
    not-yet-created or genuinely empty raw root is a legitimate,
    empty-backlog call that existing callers rely on returning ``[]``,
    never raising.
    """
    raw_dir = store.directory("raw", location=location)
    if not _is_dir(raw_dir):
        return
    for marker in ("wiki", "raw"):
        if _is_dir(raw_dir / marker):
            raise ValueError(
                f"{param_name}={raw_dir!r} looks like a knowledge_root (it "
                f"has a '{marker}/' child) -- pass the raw-intake directory "
                f"itself (knowledge_root / 'raw'), not its parent, as "
                f"{param_name}."
            )


def _record_recovery_yield(
    config: "dict | None",
    *,
    uncited: int,
    recovered: int,
    write_cited: int,
    time_window: int,
) -> None:
    """Persist the recovery-yield signal for one pass and alarm on a breach.

    Issue athenaeum#1453. Called from EVERY exit of
    :func:`discover_auto_memory_files` — both the ordinary pass end and the
    early return taken when no intake root is configured. That completeness is
    the point: :mod:`athenaeum.recovery_yield` documents the record as written
    unconditionally so a reader is never looking at a stale prior pass, and an
    exit that skipped the write would leave a previous pass's breach standing
    (with only its ``updated`` stamp to disclose the staleness) for as long as
    the roots stayed unconfigured.

    Never raises and never signals failure to its caller: an unwritable cache
    dir, an unreadable config, or any other error resolving/writing/evaluating
    the signal is swallowed and logged at debug. Observability must not be able
    to fail discovery — the same tolerance the ephemeral-drop and per-file
    recovery paths already apply to their own failure modes.
    """
    try:
        cache_dir = _resolved(resolve_cache_dir())
        write_recovery_yield_state(
            cache_dir,
            uncited=uncited,
            recovered=recovered,
            write_cited=write_cited,
            time_window=time_window,
        )
        threshold = resolve_recovery_yield_threshold(config)
        evaluation = evaluate_recovery_yield(
            {
                "uncited": uncited,
                "recovered": recovered,
                "write_cited": write_cited,
                "time_window": time_window,
            },
            threshold,
        )
        if evaluation.verdict == "breach":
            log.warning(
                "auto-memory: recovery yield %.3f is below threshold %.3f "
                "(recovered %d of %d; write-cited=%d, time-window=%d) "
                "(issue athenaeum#1453)",
                evaluation.rate,
                threshold,
                recovered,
                uncited,
                write_cited,
                time_window,
            )
    except Exception:  # observability must never break discovery
        log.debug(
            "auto-memory: failed to persist/evaluate the recovery-yield signal "
            "(issue athenaeum#1453)",
            exc_info=True,
        )


def _held_paths(
    store: storage.StorageFacade, raw_dir: Path, config: dict[str, Any] | None
) -> set[Path]:
    """The dropped files under *raw_dir* that discovery leaves alone (athenaeum#3293).

    No principal is named for them, so a phase that took one could not write to it.
    """
    return {_resolved(raw_dir / name) for name in store.raw.held(config)}


def _leave_linked(
    store: storage.StorageFacade,
    config: dict[str, Any] | None,
    folder: str,
    where: Path,
    asked: dict[Path, bool],
    *others: str,
) -> bool:
    """Whether the files of *where*, a folder behind a link, are left alone.

    Such a file is never labelled, so it is taken only when ``access: drops:`` gives
    *folder*, its name under ``raw/``, to the owner, and every one of *others*, the
    further names it is configured by. Asked once a folder, with an ordinary name:
    a ``_`` name is no drop, and would answer for the whole folder.
    """
    if where not in asked:
        held = next(
            (n for n in (folder, *others) if store.raw.would_hold(f"{n}/x.md", config)),
            None,
        )
        asked[where] = held is not None
        if asked[where]:
            log.warning(
                "intake: %s is left: it is behind a link, so its files get no label, "
                "and access: drops: does not give %s to the owner",
                where,
                held,
            )
    return asked[where]


def _behind_link(path: Path, top: Path) -> bool:
    """Whether *path*, or a folder above it up to but not *top*, is a symlink."""
    below = [p for p in path.parents if top in p.parents]
    return any(local.probe(p).is_symlink for p in (path, *below))


def _intake_root_names(
    knowledge_dir: Path, config: dict[str, Any] | None
) -> dict[Path, tuple[tuple[str, ...], bool]]:
    """Each extra intake root: its names under ``raw/``, and whether a link leads there.

    Keyed by the resolved folder, which is what discovery walks. A root outside the
    knowledge folder has the name the store gives it, and counts as linked: nothing
    there can be labelled.
    """
    raw_home = _resolved(knowledge_dir / "raw")
    names: dict[Path, tuple[tuple[str, ...], bool]] = {}
    for entry in extra_intake_entries(config):
        place = Path(entry).expanduser()
        if not place.is_absolute():
            place = knowledge_dir / place
        at = _resolved(place)
        # ``..`` is taken out before the name is read, unless that would name
        # another folder than the one walked.
        plain = Path(os.path.normpath(place))
        if _resolved(plain) == at:
            place = plain
        if knowledge_dir / "raw" in place.parents:
            name = place.relative_to(knowledge_dir / "raw").as_posix()
            linked = _behind_link(place, knowledge_dir)
        elif raw_home in at.parents:
            name, linked = at.relative_to(raw_home).as_posix(), False
        else:
            name = storage.extra_intake_name(os.path.abspath(place)).removeprefix("raw/")
            linked = True
        before, was_linked = names.get(at, ((), False))
        names[at] = (*before, name), linked or was_linked
    return names


def memory_kind(name: str, meta: dict[str, Any] | None) -> str | None:
    """The kind of the memory file *name* in a scope folder; ``None`` for a file that is
    none, such as an entity note parked there."""
    if name in _AUTO_MEMORY_SKIP_NAMES:
        return None
    named = AUTO_MEMORY_FILE_RE.match(name)
    if named is not None:
        return named.group(1).lower()
    # The filename misses the convention -- fall back to the type the file declares about
    # ITSELF. A file that declares no recognised type is still skipped, so this widens the
    # claim predicate without loosening it.
    return None if RAW_FILE_RE.match(name) else auto_memory_type_from_frontmatter(meta)


def memory_is_picked(
    config: dict[str, Any] | None, name: str, meta: dict[str, Any] | None, text: str
) -> bool:
    """Whether a privacy rule for whole pages picks a memory file (athenaeum#4486), or a type
    it says is kept outside the index (athenaeum#3174).

    What memory files say is compiled into public pages that no rule moves, so such a file
    is compiled into none and stays in ``raw/``, out of commits."""
    from athenaeum.strict_notes import memory_location

    kind = memory_kind(name, meta)
    if kind is None:
        return False
    if storage.raw_file_rules(storage.label_rules(config), name, text):
        return True
    try:
        ref = f"auto-memory/{name}"
        if memory_location(text, kind, config, ref) is not None:
            return True
        # A type that is routed nowhere: no page of it is made, so no memory page quotes it.
        said = {*storage.raw_file_types(ref, text)[0], storage.fold_type(kind)}
        return not storage.whole_page_types(config).isdisjoint(said)
    except storage.StorageConfigError:
        return False  # settings that cannot be read are reported elsewhere


def memories_left_out(
    knowledge_dir: Path, config: dict[str, Any] | None
) -> tuple[int, list[str], list[str]]:
    """For ``athenaeum doctor``: how many memory files stay in ``raw/`` because of
    :func:`memory_is_picked`, the names of those left out of the compile because their
    frontmatter cannot be read, and of the others whose frontmatter cannot be read. Of the
    second, the first counts those a rule picks by what it could read."""
    picked = 0
    unread: list[str] = []
    compiled: list[str] = []
    try:
        ruled = bool(storage.label_rules(config) or storage.whole_page_types(config))
    except storage.StorageConfigError:
        ruled = False
    for root in resolve_extra_intake_roots(knowledge_dir, config=config):
        view = storage.dir_view(root, external_roots=[default_projects_root()])
        for scope in view.files.dirs() if view.present() else ():
            for each in view.files.list(f"{scope}/", recursive=False, pattern="*.md"):
                try:
                    data = view.files.read(each.key.name)
                except _READ_ERRORS:
                    continue
                said = (data or b"").decode("utf-8", "replace")
                name = each.key.name.rpartition("/")[2]
                meta = parse_frontmatter(said)[0]
                out = ruled and memory_is_picked(config, name, meta, said)
                broken = name not in _AUTO_MEMORY_SKIP_NAMES and note_blocks(said)[1] is not None
                if broken and (out or memory_kind(name, meta) is None):
                    unread.append(each.key.name)
                    # Picked only when a rule could tell, not because nobody can.
                    out = ruled and bool(
                        storage.raw_file_rules(storage.label_rules(config), name, said)
                    )
                elif broken:
                    compiled.append(each.key.name)
                picked += out
    return picked, sorted(unread), sorted(compiled)


def discover_auto_memory_files(
    store: storage.StorageFacade,
    config: dict[str, object] | None = None,
    projects_root: Path | None = None,
    lock: RunLock | None = None,
    staged_import: bool = False,
    *,
    reader: ContentReader,
) -> list[AutoMemoryFile]:
    """Find all auto-memory intake files under ``raw/auto-memory/<scope>/``.

    Athenaeum#3486: every returned :class:`AutoMemoryFile` reads its bytes through
    *reader* (a store's ``content_reader()``), which is required and has no default.

    Uses :func:`resolve_extra_intake_roots` to pick up the auto-memory
    root from config (``recall.extra_intake_roots``) — does NOT hard-code
    the path. This keeps the config surface single-sourced with the
    recall index builder.

    Returns a list of :class:`AutoMemoryFile` records sorted by
    ``(scope, filename)``. ``MEMORY.md`` files and non-directory entries
    at the auto-memory root (e.g. ``_migration-log.jsonl``) are excluded.
    The ``_unscoped/`` directory is included as a scope alongside named
    scopes — its files are first-class memories, not metadata.

    *store*'s knowledge root must be the KNOWLEDGE root (the parent of ``wiki/``
    and ``raw/``), never the raw root itself -- the two are adjacent
    folders, and a store built over the wrong one used to
    fail open (issue athenaeum#1134): it silently returned ``[]``, reading
    exactly like a truthful "nothing here" instead of the caller error it
    is. When the ordinary resolution finds no extra intake roots, this
    function now additionally checks for that specific mistake (see
    :func:`_raise_if_knowledge_root_is_actually_raw_root`) and raises
    ``ValueError`` naming ``knowledge_root`` when it detects it, rather
    than falling through.

    ``config`` distinguishes two DIFFERENT callers (issue athenaeum#1134 AC3):

    - ``config=None`` (the default) loads the store's
      ``athenaeum.yaml`` merged with the code defaults (see
      :func:`athenaeum.storage.load_config`) -- the default
      ``recall.extra_intake_roots`` is ``["raw/auto-memory"]``, so a caller
      who passes nothing gets the normal, populated behavior.
    - ``config={}`` (or any dict with no ``recall`` key) is taken
      LITERALLY, exactly like every other ``resolve_*`` helper in
      :mod:`athenaeum.config` treats an explicit config dict -- it is
      NEVER merged with disk/defaults. An empty (or ``recall``-less) dict
      therefore means "this config explicitly configures zero extra
      intake roots," and this function returns ``[]``, the same as a
      correctly-identified root that genuinely has nothing configured
      (AC2's bypass). This is a real behavioral difference from
      ``config=None``, not a bug -- see
      ``TestConfigNoneVersusEmptyDict`` in
      ``tests/test_intake_root_guard.py`` for both directions pinned.

    ``projects_root`` is the Claude Code transcript/memory home used to
    RECOVER an ``originSessionId`` the native memory writer never wrote
    (issue athenaeum#1452). Claude Code's native writer emits no
    ``originSessionId`` and no ``sources[]``, which left ``merge``'s
    ``_am_as_implicit_source`` fallback dead on arrival and compiled those
    memories into wiki pages carrying ``sources: []``. When a file's
    frontmatter declares no session, :class:`~athenaeum.session_recovery.SessionRecoverer`
    resolves one from the scope's own transcripts — exactly, when a transcript
    shows a writing tool-use naming the file; otherwise from a unique
    write-time window; and ``None`` when neither is unambiguous, which is
    simply today's behavior. Recovery NEVER touches ``source_type``: a
    recovered session is an origin, not a verification, so the claim keeps its
    honest ``inferred`` default until
    :func:`athenaeum.transcript_verify.verify_user_stated` confirms it against
    the transcript. Defaults to ``~/.claude/projects`` (honoring
    ``CLAUDE_CONFIG_DIR``); inject a temp dir in tests.

    ``lock`` (issue athenaeum#2038) is the caller's already-acquired
    :class:`athenaeum.storage.runlock.RunLock`, when it holds one. ``None`` (the
    default, preserving the pre-athenaeum#2038 call signature) means a
    recovered origin session is kept in memory only, exactly as before --
    nothing on disk changes. When a RECOVERY succeeds (see above) AND ``lock``
    is not ``None``, the recovered session id is additionally persisted into
    the file's own frontmatter via
    :func:`persist_recovered_origin_session_id`, so the ``correct_*``
    provenance gate can read it directly on the NEXT run instead of refusing
    with "no origin session recorded" while the transcript that would
    authorize it still exists. Persisting is best-effort with respect to
    filesystem errors (the same tolerance this loop already applies to every
    other per-file read) but NOT with respect to a caller-supplied lock that
    is not actually acquired -- that is a caller bug and is allowed to raise
    (see :func:`persist_recovered_origin_session_id`).

    ``staged_import`` (issue athenaeum#2736) is True for a run whose intake was
    staged by ``athenaeum import-memory``. Those files are verbatim copies of
    native memory files and have no originating session transcript in this
    run's scope, so an unrecovered one is expected, not a recovery failure:
    it is left out of the recovery-yield denominator (``uncited``). A
    RECOVERED one still counts, so a genuine recovery is still credited.
    """
    knowledge_dir = store.directory()

    # resolve_extra_intake_roots returns absolute paths for every
    # configured intake root; in the default config the only entry is
    # raw/auto-memory but callers can configure more, so we iterate all.
    roots = resolve_extra_intake_roots(knowledge_dir, config=config)
    if not roots:
        _raise_if_knowledge_root_is_actually_raw_root(store, config)
        # Issue athenaeum#1453: this pass recovered nothing because there was
        # nothing to scan -- which is a truthful reading (`uncited=0` evaluates
        # to "no-data", never a breach), and recording it is what stops a
        # PREVIOUS pass's breach from standing indefinitely once the intake
        # roots are unconfigured. Written after the misconfiguration guard
        # above so a genuinely wrong knowledge_root still raises.
        _record_recovery_yield(
            config, uncited=0, recovered=0, write_cited=0, time_window=0
        )
        return []

    # Issue athenaeum#278: resolve the ephemeral/operational classifier inputs once.
    # An ephemeral-scope OR ``ephemeral: true``-flagged intake is dropped
    # HERE -- the cleanest choke point -- so it is never clustered or
    # materialized into a durable ``wiki/auto-*.md`` page. Drops are logged
    # with their reason; the raw file stays on disk (the move-then-retire
    # pass only touches members that landed in a wiki entry), so a dropped
    # file is simply re-evaluated (and re-dropped) idempotently next run.
    resolved_config = config if config is not None else load_config(knowledge_dir)
    ephemeral_scopes = resolve_ephemeral_scopes(resolved_config)
    operational_markers = resolve_operational_markers(resolved_config)
    dropped_ephemeral = 0
    picked = 0

    # Issue athenaeum#1452: one recoverer per pass, so a scope's transcripts are
    # scanned once no matter how many of its memories need a session.
    recoverer = SessionRecoverer(projects_root)
    # A scope directory under an intake root is ordinarily a symlink into the Claude
    # Code projects directory: the view follows links that lead there, and only there.
    external_roots = [projects_root if projects_root is not None else default_projects_root()]
    recovered_origins = 0
    uncited = 0
    # Issue athenaeum#1453: basis split of `recovered_origins` — which rung
    # (`session_recovery.BASIS_WRITE_CITED` vs `BASIS_TIME_WINDOW`) resolved
    # each recovery, retained (not just logged) so `recovery_yield.write_state`
    # can persist a signal an operator/probe can read across runs.
    recovered_write_cited = 0
    recovered_time_window = 0

    # Issue athenaeum#2148: lazy import -- keeps `transcript_verify` off
    # `intake`'s module-scope import graph (neither module is in
    # `tests/test_import_budget.py::PINNED_IMPORTS` today, but a
    # function-local import keeps it that way if one is ever added).
    from athenaeum.transcript_verify import _best_effort_ref

    files: list[AutoMemoryFile] = []
    undeclared: set[str] = set()
    left: dict[Path, bool] = {}  # per linked folder: whether it is left
    root_names = _intake_root_names(knowledge_dir, resolved_config)
    held = _held_paths(store, knowledge_dir / "raw", config)
    for root in roots:
        root_view = storage.dir_view(root, external_roots=external_roots)
        if not root_view.present():
            continue
        # the root's names under raw/, which are what access: drops: goes by
        folders, root_is_linked = root_names.get(_resolved(root), (("auto-memory",), False))
        # Directory-only iteration at the root level. This is how we
        # skip _migration-log.jsonl and any other non-scope sibling
        # files without relying on the .md glob alone.
        for scope in sorted(root_view.files.dirs()):
            scope_dir = root / scope
            scope_names = sorted(
                m.key.name.rpartition("/")[2]
                for m in root_view.files.list(f"{scope}/", recursive=False, pattern="*.md")
            )
            for fpath in (scope_dir / name for name in scope_names):
                if fpath.name in _AUTO_MEMORY_SKIP_NAMES:
                    continue
                if held and _resolved(fpath) in held:
                    continue
                if RAW_FILE_RE.match(fpath.name):
                    # Entity-schema file (<timestamp>-<uuid8>.md) parked in a
                    # scope dir -- a deliberate silent fall-through, claimed
                    # by the entity tier's own discovery, not auto-memory's.
                    continue
                try:
                    data = root_view.files.read(f"{scope}/{fpath.name}")
                    text = None if data is None else data.decode("utf-8")
                except _READ_ERRORS:
                    continue
                if text is None:
                    continue
                meta, _body = parse_frontmatter(text)
                memory_type = memory_kind(fpath.name, meta)
                if memory_type is None:
                    continue
                # Issue athenaeum#278: drop ephemeral/operational intake before it can
                # be clustered + merged into a permanent wiki entity.
                drop_reason = classify_ephemeral(
                    scope,
                    meta,
                    _body,
                    ephemeral_scopes=ephemeral_scopes,
                    operational_markers=operational_markers,
                )
                if drop_reason is not None:
                    dropped_ephemeral += 1
                    log.info(
                        "auto-memory: dropping ephemeral intake %s - %s",
                        fpath,
                        drop_reason,
                    )
                    continue
                if memory_is_picked(resolved_config, fpath.name, meta, text):
                    picked += 1
                    continue
                name = str(meta.get("name", "")) if meta else ""
                description = str(meta.get("description", "")) if meta else ""
                origin_session_id = meta.get("originSessionId") if meta else None
                if origin_session_id is not None:
                    origin_session_id = str(origin_session_id)
                origin_turn_raw = meta.get("originTurn") if meta else None
                origin_turn: int | None
                try:
                    # origin_turn_raw is an arbitrary YAML scalar (object);
                    # int() rejects that statically even though at runtime
                    # it accepts str/float/bool/etc. Any type mismatch not
                    # covered by int()'s overloads still raises TypeError,
                    # caught below exactly as before.
                    origin_turn = (
                        int(cast(str, origin_turn_raw))
                        if origin_turn_raw is not None
                        else None
                    )
                except (TypeError, ValueError):
                    origin_turn = None
                sources_raw = meta.get("sources") if meta else None
                if isinstance(sources_raw, list):
                    sources = [str(s) for s in sources_raw]
                else:
                    sources = []
                # Issue athenaeum#1452: Claude Code's NATIVE memory writer emits
                # neither ``sources[]`` nor ``originSessionId``, so both of the
                # librarian's provenance paths were dead for the memories it
                # writes -- ``merge._am_as_implicit_source`` bails on a missing
                # session id, and the page compiles with ``sources: []``.
                # Recover the session here, from the scope's own transcripts,
                # for exactly the files that declare no provenance at all: a
                # file WITH ``sources[]`` already cites its origin (that list is
                # merge's source of truth, and overriding an unrelated absent
                # session id could only add noise), and a file that already
                # declares ``originSessionId`` is left verbatim -- the file's
                # own claim always outranks an inferred one. Failure is
                # unremarkable: ``None`` leaves the record exactly as it was
                # before this existed.
                if origin_session_id is None and not sources:
                    if not staged_import:
                        uncited += 1
                    recovered = recoverer.recover(
                        fpath,
                        scope,
                        written_at=written_at_from_frontmatter(meta),
                    )
                    if recovered is not None:
                        if staged_import:
                            uncited += 1  # athenaeum#2736: credit a real recovery
                        origin_session_id = recovered.session_id
                        # ``origin_turn`` stays None on purpose: the native
                        # writer stamps no turn and inventing an index would
                        # emit a WRONG ``#turnN`` ref. A bare session ref is
                        # the honest citation (transcript_verify._best_effort_ref).
                        recovered_origins += 1
                        # Issue athenaeum#1453: retain which rung resolved this
                        # one, for the recovery-yield basis split.
                        if recovered.basis == BASIS_WRITE_CITED:
                            recovered_write_cited += 1
                        elif recovered.basis == BASIS_TIME_WINDOW:
                            recovered_time_window += 1
                        log.debug(
                            "auto-memory: recovered origin session %s for %s (%s)",
                            recovered.session_id,
                            fpath,
                            recovered.basis,
                        )
                        # Issue athenaeum#2038: persist the recovery onto disk so
                        # the correct_* gate can read it on the NEXT run instead
                        # of refusing "no origin session recorded" forever.
                        # Only under an ALREADY-ACQUIRED lock -- a caller with
                        # no lock (``lock=None``, the default) gets exactly the
                        # pre-athenaeum#2038 in-memory-only behavior; an
                        # unacquired lock instance is a caller bug and raises
                        # (see persist_recovered_origin_session_id).
                        if lock is not None:
                            persist_recovered_origin_session_id(
                                fpath, recovered.session_id, lock=lock
                            )
                # Issue athenaeum#260 (slice A of athenaeum#259): origin-traced provenance.
                # Missing source_type defaults to ``inferred``; source_ref is
                # the ultimate reference and is never this file's own name.
                source_type = coerce_source_type(
                    meta.get("source_type") if meta else None
                )
                # Guard the explicit path: a frontmatter source_ref that is a
                # raw filename (or any ``.md``) is rejected to "" rather than
                # cited as the ultimate source (athenaeum#260 invariant).
                source_ref = safe_source_ref(
                    meta.get("source_ref") if meta else None, ""
                )
                # Lane 1 / athenaeum#167: declared refines/supersedes relationships.
                # Malformed entries raise — surfacing the bad file rather
                # than silently dropping the declaration.
                try:
                    refines = parse_refines(meta if meta else None)
                    supersedes = parse_supersedes(meta if meta else None)
                    merge_rejected_with = parse_merge_rejected_with(
                        meta if meta else None
                    )
                except ValueError as exc:
                    log.warning(
                        "auto-memory %s: invalid refines/supersedes/"
                        "merge_rejected_with (%s); treating as empty",
                        fpath,
                        exc,
                    )
                    refines = []
                    supersedes = []
                    merge_rejected_with = []
                # Issue athenaeum#173 / athenaeum#181: drop refines/supersedes self-references.
                refines, supersedes = _strip_self_reference(
                    name, refines, supersedes, fpath
                )
                # Issue athenaeum#715: same self-reference lint for merge_rejected_with.
                merge_rejected_with = _strip_self_reference_merge_rejected_with(
                    name, merge_rejected_with, fpath
                )
                # Issue athenaeum#191: non-destructive inactive markers.
                meta_for_markers = meta if meta else None
                # Issue athenaeum#2148: AI-attributed defaults (`agent-observed`/
                # `inferred`/`model-prior`) that declare no `model:` get one
                # filled HERE, in memory only -- raw stays write-once on this
                # path, same as every other field this loop derives rather
                # than writes back. Three-rung fallback, cheapest first:
                #   1. the model on the assistant record that WROTE this file
                #      (`recoverer.model_for_write`);
                #   2. failing that, the origin session's own first assistant
                #      turn (`recoverer.model_for_session`);
                #   3. the honest "unknown".
                # Both rungs reuse the SAME per-scope index `recoverer`
                # already builds/caches for origin-session recovery above, so
                # calling them here -- for every AI-attributed file, not just
                # the uncited ones `.recover()` handles -- adds no transcript
                # read beyond the one each transcript already gets per scope
                # per pass (athenaeum#2048 budget; pinned in
                # tests/test_inferred_provenance_stamping.py).
                model = parse_model(meta_for_markers)
                if not model and source_type in AI_ATTRIBUTED_SOURCE_TYPES:
                    model = recoverer.model_for_write(fpath, scope)
                    if not model and origin_session_id:
                        model = recoverer.model_for_session(scope, origin_session_id)
                    model = model or "unknown"
                    # Fill an empty source_ref the same way -- a session-
                    # anchored best-effort ref, never the raw filename.
                    if not source_ref and origin_session_id:
                        source_ref = _best_effort_ref(origin_session_id, origin_turn)
                # A link into the raw folder that ``storage.intake_roots`` does not
                # declare: the listing follows it and the store's reader refuses it,
                # which ended the run. Keep the text just read, and say so.
                # Only a linked scope or file is asked: a reader over another store
                # refuses an ordinary path of this one, which is not this case.
                kept: str | None = None
                # An intake root reached by a link is listed where it leads.
                linked = root_is_linked or any(
                    local.probe(p).is_symlink for p in (fpath, scope_dir)
                )
                # A file behind a link is never labelled, and the listing of raw files
                # may not show it, so it is asked by name, once a folder. That it can
                # be read says nothing: a later run reads links an earlier one recorded.
                if linked:
                    named = [f"{folder}/{scope}" for folder in folders]
                    if _leave_linked(store, config, named[0], scope_dir, left, *named[1:]):
                        continue
                refused = False
                try:
                    if linked:
                        reader.size(fpath)
                except storage.AccessDenied:
                    raise  # the caller's refusal, not the link's
                except _LINK_REFUSALS:
                    refused = True
                if refused:
                    kept = text
                    if scope not in undeclared:
                        undeclared.add(scope)
                        log.warning(
                            "auto-memory: %s is a link that storage.intake_roots does "
                            "not declare; its files are read as they are. Declare it "
                            "there.",
                            scope_dir,
                        )
                files.append(
                    AutoMemoryFile(
                        _content=kept,
                        path=fpath,
                        origin_scope=scope,
                        memory_type=memory_type,
                        name=name,
                        description=description,
                        origin_session_id=origin_session_id,
                        origin_turn=origin_turn,
                        sources=sources,
                        refines=refines,
                        supersedes=supersedes,
                        merge_rejected_with=merge_rejected_with,
                        superseded_by=parse_superseded_by(meta_for_markers),
                        deprecated=parse_deprecated(meta_for_markers),
                        source_type=source_type,
                        source_ref=source_ref,
                        # Issue athenaeum#326: channel-split provenance annotations.
                        # Issue athenaeum#2148 fills `model` above when empty
                        # and the channel is AI-attributed.
                        model=model,
                        on_behalf_of=parse_on_behalf_of(meta_for_markers),
                        asserter=parse_asserter(meta_for_markers),
                        # Issue athenaeum#327: epistemic claim kind (fail-open when
                        # absent/unrecognized → "" unclassified).
                        claim_kind=parse_claim_kind(meta_for_markers),
                        # Issue athenaeum#308: claim-level temporal validity bounds.
                        valid_from=validity_bound_str(meta_for_markers, "valid_from"),
                        valid_until=validity_bound_str(meta_for_markers, "valid_until"),
                        # Issue athenaeum#904: optional decay bucket, set at intake by
                        # ``remember()`` or a shape rule. Fail-open read — an
                        # invalid on-disk value is treated as unset, never
                        # crashes discovery (rejection happens at write time).
                        bucket=parse_bucket(meta_for_markers),
                        reader=reader,
                    )
                )
    if uncited:
        log.info(
            "auto-memory: recovered an origin session for %d of %d file(s) that "
            "declared no provenance (issue athenaeum#1452)",
            recovered_origins,
            uncited,
        )
    # Issue athenaeum#1453: persist + evaluate the recovery-yield signal for
    # this pass. Shares one helper with the no-intake-roots early return
    # above, so BOTH exits from this function leave a truthful record.
    _record_recovery_yield(
        resolved_config,
        uncited=uncited,
        recovered=recovered_origins,
        write_cited=recovered_write_cited,
        time_window=recovered_time_window,
    )
    if dropped_ephemeral:
        log.info(
            "auto-memory: dropped %d ephemeral/operational intake file(s) "
            "before clustering (issue athenaeum#278)",
            dropped_ephemeral,
        )
    if picked:
        log.warning(
            "auto-memory: %d file(s) that a privacy rule picks, or whose type is kept outside "
            "the index, stay in raw/ and are compiled into no page",
            picked,
        )
    return files


def _is_claimed_correction_batch(fpath: Path) -> bool:
    """True when *fpath* is a `.jsonl` whose first line is a valid batch
    envelope (issue athenaeum#797, `docs/design/field-corrections.md` §3.1) — claimed by
    the correction phase, which reads it directly, rather than by this
    discovery function.

    Only the FIRST LINE is read (a batch may carry thousands of records;
    reading the whole file just to decide visibility defeats the streaming
    point of the format). Any read failure (permission error, bad encoding)
    or an empty first line (a zero-byte file) means "not a valid envelope" —
    conservatively falls through to ordinary intake, never silently
    disappears.
    """
    try:
        first_line = _read_first_line(fpath)
    except _READ_ERRORS:
        return False
    if first_line is None or not first_line.strip():
        return False
    return parse_batch_envelope(first_line) is not None


def _discover_raw_files_in_dir(
    scan_view: storage.DirView,
    *,
    source: str,
    exempt_refs: Iterable[str] | None,
    raw_file_max_bytes: int | None,
    reader: ContentReader,
    unsupported: list[str] | None = None,
) -> list[RawFile]:
    """Glob `*.md`/`*.jsonl` directly inside *scan_dir* and return the
    resulting :class:`RawFile` list, tagged with *source* (the OWNING
    `raw/<source>/` directory name — never *scan_dir* itself, so a nested
    subdirectory's files still carry the same `source` a top-level file in
    the same source would, and `match.source`/non-intake exclusion continue
    to key off that one name regardless of how deep a file actually sits).

    Shared by :func:`discover_raw_files` for both the source directory
    itself and (issue athenaeum#974) each of its direct subdirectories — the
    candidate-filtering logic (`.gitkeep`, compiled-exempt, claimed
    correction batch, filename parse) must stay IDENTICAL at both depths, so
    it lives here once rather than being duplicated per call site.
    """
    files: list[RawFile] = []
    scan_dir = scan_view.root
    candidates = sorted(
        {
            scan_dir / m.key.name
            for pattern in ("*.md", "*.jsonl")
            for m in scan_view.files.list(recursive=False, pattern=pattern)
        }
    )
    for fpath in candidates:
        if fpath.name == ".gitkeep":
            continue
        # Issue athenaeum#903 (`retain`): compiled-exempt — a preserved source
        # document. Still on disk, never offered to the tiers again. The key
        # is ``RawFile.ref`` (``source/filename``), the same identifier the
        # audit ledger uses.
        if exempt_refs and f"{source}/{fpath.name}" in exempt_refs:
            continue
        if fpath.suffix.lower() == ".jsonl" and _is_claimed_correction_batch(fpath):
            # Claimed by the correction phase (§3.1) -- not ordinary
            # intake, and NOT a second discovery walk: the correction
            # phase reads this exact file directly by path/shape, it is
            # simply not appended to the list this function returns.
            continue
        # athenaeum#3316: a file declaring a format version this build does not
        # accept is left in place and reported, never compiled and never counted
        # as backlog. The rule lives in ONE place (`unsupported_format_key`).
        if unsupported_format_key(fpath) is not None:
            if unsupported is not None:
                unsupported.append(f"{source}/{fpath.name}")
            continue
        m = RAW_FILE_RE.match(fpath.name)
        if m:
            files.append(
                RawFile(
                    path=fpath,
                    source=source,
                    timestamp=m.group(1),
                    uuid8=m.group(2),
                    max_content_bytes=raw_file_max_bytes,
                    reader=reader,
                )
            )
        else:
            files.append(
                RawFile(
                    path=fpath,
                    source=source,
                    timestamp="",
                    uuid8="",
                    max_content_bytes=raw_file_max_bytes,
                    reader=reader,
                )
            )
    return files


def store_raw_dir(
    store: storage.StorageFacade,
    store_id: str,
    *,
    location: str | None = None,
) -> Path:
    """The raw intake directory of store *store_id*: ``raw/_stores/<store_id>/``.

    Intake routing S15 (``docs/design/federation-intake-routing.md`` §8.1): the
    place a single compiling install keeps what is addressed to a store it
    compiles. Raises ``ValueError`` for a *store_id* that is not a valid one, so
    a caller can never build a path out of an arbitrary name.
    """
    raw_dir = store.directory("raw", location=location)
    if not is_store_id(store_id):
        raise ValueError(f"not a store id: {store_id!r}")
    return raw_dir / STORE_RAW_DIRNAME / store_id


def discover_store_raw_dirs(
    store: storage.StorageFacade,
    *,
    location: str | None = None,
) -> tuple[dict[str, Path], list[str]]:
    """``({store_id: directory}, [invalid directory names])`` under ``raw/_stores/``.

    A directory whose name is not a valid ``store_id`` is reported (second
    element) and never read; a stray file directly under ``_stores`` is ignored.
    Sorted, so the answer does not depend on directory order.
    """
    raw_dir = store.directory("raw", location=location)
    stores: dict[str, Path] = {}
    invalid: list[str] = []
    base = raw_dir / STORE_RAW_DIRNAME
    if not _is_dir(base):
        return stores, invalid
    for entry in sorted(storage.dir_view(base).files.dirs()):
        if is_store_id(entry):
            stores[entry] = base / entry
        else:
            invalid.append(entry)
    return stores, invalid


def discover_raw_files(
    store: storage.StorageFacade,
    config: dict[str, Any] | None = None,
    *,
    reader: ContentReader,
    unsupported: list[str] | None = None,
    location: str | None = None,
    raw_folder: str | None = None,
) -> list[RawFile]:
    """Find all raw intake files, sorted by timestamp.

    Athenaeum#3316: a file declaring a format version this build does not accept
    (``intake_format`` on a prose file, ``schema_version`` on a batch's first line;
    see :func:`unsupported_format_key`) is excluded from the result, so every
    caller's work list, backlog and ``status`` count leaves it out. It stays on
    disk untouched. When *unsupported* is a list, the ``source/filename`` ref of each
    such file is appended to it, for the run summary.

    Athenaeum#3486: every returned :class:`RawFile` reads its bytes through
    *reader* (a store's ``content_reader()``), which is required and has no default.

    Issue athenaeum#843: ``config`` threads the operator's
    ``librarian.non_intake_sources`` exclusion list (mirrors how
    :func:`athenaeum.tiers.tier1_programmatic_match` already takes ``config``
    for its own operator-tuned exclusion list). A source directory named
    there is skipped WHOLE, before any glob work — the general form of the
    hardcoded ``answers`` skip below. ``None`` (the default, preserving the
    pre-athenaeum#843 call signature) excludes nothing.

    Issue athenaeum#797 (`docs/design/field-corrections.md` §3.1): globs `*.jsonl` in
    addition to `*.md` so a correction batch — which lives in this SAME
    ordinary `raw/<source>/` tree, no reserved subtree — is visible at all.
    A `.jsonl` is skipped (claimed by the correction phase instead of being
    appended here) ONLY when its first line is a valid batch envelope
    (:func:`athenaeum.corrections_envelope.parse_batch_envelope`); a `.jsonl` whose
    first line declares a `schema_version` this build does not accept is set
    aside (athenaeum#3316, see above); every other `.jsonl` — not JSON, valid
    JSON but not `record: "batch"`, a header that fails for any other reason,
    or a zero-byte file — is ordinary intake, appended below exactly like a
    `.md` file. This is deliberate: a malformed batch must still reach
    ordinary intake (reasoning classifies its raw text), never disappear.

    Issue athenaeum#898: every returned :class:`RawFile` carries
    ``max_content_bytes`` resolved from ``config`` via
    :func:`athenaeum.intake_settings.resolve_raw_file_max_bytes` (env > yaml >
    default), so a first read of ``.content`` anywhere downstream enforces
    the per-file byte bound uniformly — this is the ONE place that resolves
    it, not a per-call-site knob.

    Issue athenaeum#974: after globbing *directly* inside `raw/<source>/`,
    also glob inside each of its direct subdirectories — ONE level below the
    source directory, never deeper (the issue's own wording: "records one
    level below a source directory"). This lets a source that organises its
    own drops into subfolders (e.g. `raw/hestia/<lane>/`) still be
    discovered, without turning discovery into an unbounded recursive walk.
    A nested file's `RawFile.source` is still the TOP-LEVEL source directory
    name — not `<source>/<subdir>` — so `match.source` and
    `non_intake_sources` keep meaning exactly what they meant before this
    issue: "which `raw/<source>/` tree", not "which exact directory".

    The one exception: a source directory that is itself a configured
    ``recall.extra_intake_roots`` entry (default ``raw/auto-memory``) is
    NEVER descended into for this new subdir walk. That tree already has
    its OWN dedicated discovery function
    (:func:`discover_auto_memory_files`) and its own frontmatter schema
    (``name``/``type``/... rather than the entity schema's ``uid``/``name``)
    — every one of its real records lives one level below
    `raw/auto-memory/` (`raw/auto-memory/<scope>/<file>.md`), so this
    function's new subdir descent would otherwise start silently
    double-discovering every auto-memory file as if it were an ordinary
    entity raw file, feeding it through the WRONG schema and the WRONG
    tier ladder. Its own top-level (non-subdir) scan is untouched — it
    already finds nothing there today, since auto-memory never places a
    file directly at its root — so this guard changes nothing about
    pre-athenaeum#974 behaviour, it only stops this issue's new code from
    reaching into a tree a sibling function already owns.

    The raw intake read is *store*'s raw directory (the raw directory of the
    surface at *location*, when that is not its default one). It must be the
    raw-intake root (``knowledge_root / "raw"``), never the knowledge root itself --
    issue athenaeum#1134: a store built over the wrong folder used to silently mis-scan
    ``wiki/`` and ``raw/`` as if they were ordinary source directories rather than
    raising. Raises ``ValueError`` naming ``raw_root`` when that directory
    exists and has a ``wiki/`` or ``raw/`` child of its own (see
    :func:`_raise_if_raw_root_is_actually_knowledge_root`) -- the shape
    only the knowledge root, never a genuine raw root, ever has.
    """
    refuse_folder_as_store("discover_raw_files", store)
    raw_dir = store.directory("raw", location=location)
    files: list[RawFile] = []
    raw_view = _raw_view(store, location=location)
    if not raw_view.present():
        return files
    _raise_if_raw_root_is_actually_knowledge_root(store, param_name="raw_root", location=location)

    skipped = out_of_scope_sources(config)
    raw_file_max_bytes = resolve_raw_file_max_bytes(config)
    # Issue athenaeum#903: a `retain`-dispositioned file is a long-lived SOURCE
    # DOCUMENT, marked compiled-exempt in the manifest under the knowledge root.
    # Filtering here — inside discovery itself rather than at any one call site
    # — is what makes "skipped by discovery on EVERY subsequent run" true for
    # the entity loop, the drain backlog count and `status` alike, without
    # touching a single caller. Fails open to an empty set.
    exempt_refs = load_exempt(store)
    # Issue athenaeum#974: resolved once, same `raw_root.parent`-as-knowledge-root
    # convention `load_exempt` above already uses in this function -- the
    # trees this function's new subdir descent must never enter (see
    # docstring). Fails open to an empty set (a half-initialized knowledge
    # base with no configured extras, or none of the extras existing on
    # disk yet, excludes nothing new).
    extra_intake_roots = {
        _resolved(p) for p in resolve_extra_intake_roots(raw_dir.parent, config)
    }

    for source in sorted(raw_view.files.dirs()):
        source_dir = raw_dir / source
        # Issue athenaeum#843: an operator-excluded source dir holds a tool's
        # own operational artifacts, not memory content. Skip it at the source
        # level like `answers` below — before any glob/regex work, so a
        # directory of multi-megabyte logs costs one set lookup, not a walk.
        # Skipped whole: the configured non-intake folders (athenaeum#843);
        # answer records (athenaeum#414: resolution output, which would re-raise
        # settled questions); and a store's own raw intake (athenaeum#2625 §8.1),
        # which has its own handler and never reaches the classify path.
        if source in skipped:
            continue
        if local.within_folder(source_dir, raw_dir, raw_folder):
            files.extend(
                _discover_raw_files_in_dir(
                    storage.dir_view(source_dir),
                    source=source,
                    exempt_refs=exempt_refs,
                    raw_file_max_bytes=raw_file_max_bytes,
                    reader=reader,
                    unsupported=unsupported,
                )
            )
        # Issue athenaeum#974: a source directory that is itself a dedicated
        # extra-intake-root (default: `raw/auto-memory`) already has its OWN
        # nested-subdirectory discovery function -- see the docstring's
        # "one exception" paragraph. Never descend into it here.
        if _resolved(source_dir) in extra_intake_roots:
            continue
        # Issue athenaeum#974: one level below the source directory -- direct
        # subdirectories only, never a recursive walk. Each subdirectory is
        # scanned with the SAME candidate-filtering rules as the source
        # directory itself (`.gitkeep`, compiled-exempt, claimed correction
        # batch, filename parse), via the shared helper above.
        #
        # `os.scandir` rather than `Path.iterdir()` + `Path.is_dir()`: a
        # source directory ordinarily holds mostly ORDINARY FILES (the
        # existing top-level raw files), and `DirEntry.is_dir()` reads the
        # directory-type bit the OS already returned from `readdir` instead
        # of issuing a fresh `stat()` per entry -- so this loop costs
        # (in the common case) zero extra syscalls beyond the directory read
        # itself, rather than one wasted `stat()` per ordinary file just to
        # learn "not a directory".
        for subdir in (raw_dir / name for name in sorted(raw_view.files.dirs(source))):
            if not local.within_folder(subdir, raw_dir, raw_folder):
                continue
            files.extend(
                _discover_raw_files_in_dir(
                    storage.dir_view(subdir),
                    source=source,
                    exempt_refs=exempt_refs,
                    raw_file_max_bytes=raw_file_max_bytes,
                    reader=reader,
                    unsupported=unsupported,
                )
            )
    default = location in (None, storage.DEFAULT_ADAPTER_NAME)
    if not default:
        return files
    held = _held_paths(store, raw_dir, config)
    asked: dict[Path, bool] = {}
    return [
        f
        for f in files
        if _resolved(f.path) not in held
        and not (
            _behind_link(f.path, raw_dir)
            and _leave_linked(
                store,
                config,
                f.path.parent.relative_to(raw_dir).as_posix(),
                f.path.parent,
                asked,
            )
        )
    ]


def round_robin_by_source(
    files: Sequence[RawFile],
    limit: int,
    *,
    priority_sources: Sequence[str] = (),
) -> list[RawFile]:
    """Fill a window of *limit* slots by taking from each source in turn (athenaeum#1291).

    :func:`discover_raw_files` returns its result grouped by source directory
    in ``sorted()`` order, and the run loop used to fill its ``max_files``
    window by head-truncating that list. Because the list is ordered by source
    NAME and cut from the HEAD, the window could only ever advance past a
    source once that source's own backlog dropped below the cap -- so a large,
    alphabetically-early, continuously-refilled source (``raw/auto-memory/``
    on the deployment that surfaced this) starved every lexicographically
    later source INDEFINITELY. Observed: ~2,200 records in
    ``raw/mural-board-summary/`` frozen across at least 8 consecutive runs
    while ``auto-memory`` alone exceeded the whole per-run budget.

    Round-robin bounds the worst-case wait. While ``limit`` is at least the
    number of sources, every source gets at least one slot EVERY run. Below
    that, *priority_sources* (see the turn-order bullet) rotates the head so
    each source is scheduled within ``ceil(n_sources / limit)`` runs. Either
    way the wait is bounded by the source COUNT alone -- never by any other
    source's backlog, and never by its own name's sort position. That is the
    athenaeum#1291 AC1 guarantee, and it is the smallest change to the
    existing shape (the alternatives the issue lists -- a per-source floor,
    or oldest-first across sources -- bound the wait equally but reshape more
    of the path).

    Contract:

    * **Within-source ordering is preserved exactly.** Each source's files are
      taken from the front of its own queue in discovery order, so the
      oldest-first property discovery already gives a source survives.
    * **Source turn order is first-appearance order** in *files* -- i.e. the
      ``sorted()`` source-directory order discovery produced -- EXCEPT that
      any source named in *priority_sources* takes its turn first, in the
      order given. Deterministic, so the same input always yields the same
      window.

      *priority_sources* is what makes AC1 hold when ``limit`` is smaller than
      the number of sources. Round-robin alone bounds the wait only while
      every source gets at least one slot per run; below that, a FIXED turn
      order means the same trailing sources get zero slots on every run
      forever -- starvation by sort position again, merely at a different
      threshold. The librarian passes
      :func:`athenaeum.run_summary_log.read_combined_starvation_priority`
      here — the previous run's zero-slot sources (athenaeum#1291), LONGEST-
      STARVED FIRST, THEN (athenaeum#1295) any source that received slots but
      processed zero files, longest-STALL-streak-first, appended after —
      both recovered from the athenaeum#1102 run-summary ledger so this needs
      no new state. That aging is load-bearing, not cosmetic: rotating by
      name alone lets a source keep losing its turn to sources starved only
      once and still wait unboundedly, while a rank that rises every skipped
      run reaches the head within ``ceil(n_sources / limit)`` runs. A source
      named here that has no pending files this run is simply absent from
      ``by_source`` and costs nothing.
    * **The window is interleaved, not re-concatenated.** A source's first
      file is scheduled before any source's second file, so a run that trips
      its wall-clock deadline part-way through the window has still touched
      every source rather than only the earliest ones.
    * **Budget semantics are untouched** (athenaeum#1291 AC4): this decides
      WHICH files fill the window, never how many. ``len(result) ==
      min(len(files), limit)`` always, and ``limit <= 0`` yields an empty
      window.
    """
    if limit <= 0:
        return []
    if len(files) <= limit:
        # Everything fits: no scheduling decision to make, and returning the
        # input order verbatim keeps a single-source or under-cap corpus
        # byte-identical to its pre-athenaeum#1291 behaviour.
        return list(files)
    # dict preserves insertion order, so `queues` is in first-appearance
    # (== discovery `sorted()`) source order without a second sort.
    by_source: dict[str, list[RawFile]] = {}
    for raw in files:
        by_source.setdefault(raw.source, []).append(raw)
    # Sources starved last run go first; everything else keeps discovery
    # order behind them. `dict.fromkeys` de-duplicates *priority_sources*
    # while preserving the caller's order.
    head = [s for s in dict.fromkeys(priority_sources) if s in by_source]
    order = head + [s for s in by_source if s not in set(head)]
    queues = [by_source[s] for s in order]
    cursors = [0] * len(queues)
    selected: list[RawFile] = []
    while len(selected) < limit:
        progressed = False
        for i, queue in enumerate(queues):
            if cursors[i] >= len(queue):
                continue
            selected.append(queue[cursors[i]])
            cursors[i] += 1
            progressed = True
            if len(selected) >= limit:
                break
        if not progressed:  # pragma: no cover - unreachable while limit < len(files)
            break
    return selected


def discover_shape_rule_extra_intake_files(
    store: storage.StorageFacade,
    config: dict[str, Any] | None = None,
    *,
    reader: ContentReader,
    location: str | None = None,
    raw_folder: str | None = None,
) -> list[RawFile]:
    """Find raw files one level below each ``recall.extra_intake_roots``
    entry (default ``raw/auto-memory``), for the SHAPE-RULE PHASE only
    (issue athenaeum#1096).

    :func:`discover_raw_files` deliberately never descends into a source
    directory that is itself a configured extra-intake root -- see its
    docstring's "one exception" paragraph. That tree already has its own
    dedicated INTAKE discovery function (:func:`discover_auto_memory_files`)
    and its own frontmatter schema, and letting ordinary intake discovery
    also walk it would double-discover every auto-memory file as if it were
    an ordinary entity raw file, through the wrong schema and the wrong
    tier ladder. That reasoning is specific to *intake*.

    `run_shape_rule_phase` (:mod:`athenaeum.rules`) is not intake -- it
    classifies candidates against operator-authored shape rules (a
    `match:` predicate on `source`/`format`/regex) and, for a `preserve`
    rule, records a disposition without compiling anything into wiki
    prose. Nothing about that phase requires or benefits from staying
    blind to a tree like `raw/auto-memory/hestia-lanes/` -- where hestia
    writes lane-log records one level below the extra-intake root
    (`writeLaneRecord`, hestia's `src/lane-record.ts`) -- so a `preserve`
    rule targeting that tree can never match today, only because its
    candidates never reach shape-rule evaluation at all.

    Mirrors :func:`discover_raw_files`'s own one-level-below subdir walk --
    same candidate-filtering logic, via the shared
    :func:`_discover_raw_files_in_dir` helper, same bound of exactly ONE
    level, never deeper -- but INVERTS its exemption: this function visits
    ONLY a source directory that IS a configured extra-intake root, and
    only that source's direct subdirectories. It does not re-walk the
    extra-intake root's own top level (:func:`discover_raw_files` already
    scans it, and finds nothing there by construction -- see that
    function's docstring), and it does not visit any non-extra-intake
    source (already covered by :func:`discover_raw_files` itself).

    A nested file's ``RawFile.source`` is still the TOP-LEVEL source
    directory name (e.g. ``auto-memory``, never ``auto-memory/<scope>``),
    matching :func:`discover_raw_files`'s own convention, so a shape rule's
    `match.source` keeps meaning "which `raw/<source>/` tree" here too.

    Intentionally a SEPARATE function, not a parameter added to
    :func:`discover_raw_files`, and not called from any intake call site --
    the only caller is :func:`athenaeum.rules.run_shape_rule_phase`, so
    ordinary intake discovery (compile, drain, status, merge, ...) is
    provably unchanged by this function's existence.

    *store*'s raw directory (at *location*) must be the raw-intake root, never the
    knowledge root itself -- same adjacent-wrong-root mistake documented on
    :func:`discover_raw_files` (issue athenaeum#1134); raises ``ValueError``
    naming ``raw_root`` under the same condition.
    """
    raw_dir = store.directory("raw", location=location)
    files: list[RawFile] = []
    raw_view = _raw_view(store, location=location)
    if not raw_view.present():
        return files
    _raise_if_raw_root_is_actually_knowledge_root(store, param_name="raw_root", location=location)

    non_intake = resolve_non_intake_sources(config)
    raw_file_max_bytes = resolve_raw_file_max_bytes(config)
    exempt_refs = load_exempt(store)
    extra_intake_roots = {
        _resolved(p) for p in resolve_extra_intake_roots(raw_dir.parent, config)
    }

    for source in sorted(raw_view.files.dirs()):
        source_dir = raw_dir / source
        if source in non_intake:
            continue
        if source == "answers":
            continue
        if _resolved(source_dir) not in extra_intake_roots:
            continue
        for subdir in (raw_dir / name for name in sorted(raw_view.files.dirs(source))):
            if not local.within_folder(subdir, raw_dir, raw_folder):
                continue
            files.extend(
                _discover_raw_files_in_dir(
                    storage.dir_view(subdir),
                    source=source,
                    exempt_refs=exempt_refs,
                    raw_file_max_bytes=raw_file_max_bytes,
                    reader=reader,
                )
            )
    return files


def discover_raw_backlog_bytes(
    store: storage.StorageFacade,
    config: dict[str, Any] | None = None,
    *,
    reader: ContentReader,
    location: str | None = None,
) -> int:
    """Sum on-disk byte size of the pending raw-intake backlog (issue athenaeum#909).

    Literal disk bytes, not a cost/token estimate: ``sum(path.stat().st_size
    for path in discover_raw_files(store, config))``. Companion to
    :func:`discover_raw_files`'s existing file-COUNT backlog usage (``len(...)``,
    e.g. ``drain.py``/``_cmd_drain.py``/``status.py``) — this is the "M bytes"
    half of the athenaeum#909 backlog-depth trigger
    (:func:`athenaeum.run_settings.resolve_reasoning_trigger_backlog_bytes`).

    Tolerant of a file vanishing between discovery and stat (races with a
    concurrent compile/retire pass): a per-file ``OSError`` is skipped rather
    than raising, mirroring :func:`athenaeum.models.RawFile.content`'s own
    stat-failure tolerance.

    Delegates entirely to :func:`discover_raw_files` for discovery, so the
    adjacent-wrong-root guard on the raw directory (issue athenaeum#1134) applies
    here too, transitively -- no separate check needed.
    """
    total = 0
    for raw in discover_raw_files(store, config, reader=reader, location=location):
        size = local.probe(raw.path).size
        if size is not None:
            total += size
    return total


def check_raw_retention(
    store: storage.StorageFacade,
    config: dict[str, Any] | None = None,
    *,
    location: str | None = None,
    raw_folder: str | None = None,
) -> dict[str, Any]:
    """Report raw-intake files/sources exceeding configured size ceilings
    (issue athenaeum#1269) — detect and report ONLY, never act.

    Two independent, DEFAULT-NONE dimensions, both resolved from *config*
    via :func:`athenaeum.intake_settings.resolve_raw_retention_max_file_bytes` /
    :func:`resolve_raw_retention_max_source_bytes`:

    - **Per file**: any single file anywhere under a `raw/<source>/` tree
      at or above ``max_file_bytes``.
    - **Per source**: the SUM of every file's on-disk size anywhere under
      one `raw/<source>/` tree, at or above ``max_source_bytes`` — this is
      the dimension that catches many individually-small files aggregating
      past a ceiling that no single one of them would trip (the corpus that
      motivated this issue: 943 MB across 2,247 files, ~420 KB average).

    Deliberately walks the raw filesystem tree directly
    (:func:`os.walk`, every regular file, any extension) rather than
    delegating to :func:`discover_raw_files` — this is a storage-hygiene
    concern about literal bytes committed to a git repository, independent
    of whether a given file's extension or shape makes it something the
    entity tiers would ever offer to a rule or a reasoning pass. The mural
    corpus above is `.json`, which `discover_raw_files` never globs at all;
    a check built on top of it would silently never see the files it exists
    to report on. Also independent of `librarian.non_intake_sources` and the
    `answers` skip `discover_raw_files` applies for the same reason: those
    exclusions are about intake CLASSIFICATION, not repository size.

    Returns a summary dict, unconditionally carrying the two counters this
    issue names plus the offending paths/sources — never raises, never
    writes, never touches `discover_raw_files`'s compiled-exempt/claimed-
    correction-batch bookkeeping::

        {
            "raw-oversize-file": <int count>,
            "raw-oversize-source": <int count>,
            "oversize_files": [{"path": "<source>/<relpath>", "bytes": <int>}, ...],
            "oversize_sources": [{"source": "<source>", "bytes": <int>}, ...],
        }

    With BOTH thresholds unset (the default) this returns the all-zero
    summary immediately, without walking the filesystem at all — a fresh
    install pays no cost for a check it never armed. the raw directory need not
    exist (mirrors :func:`discover_raw_files`'s tolerance of a
    not-yet-created raw tree): returns the all-zero summary rather than
    raising. Tolerant of a file vanishing mid-walk (race with a concurrent
    compile/retire pass), same as :func:`discover_raw_backlog_bytes`.
    """
    summary: dict[str, Any] = {
        "raw-oversize-file": 0,
        "raw-oversize-source": 0,
        "oversize_files": [],
        "oversize_sources": [],
    }
    max_file_bytes = resolve_raw_retention_max_file_bytes(config)
    max_source_bytes = resolve_raw_retention_max_source_bytes(config)
    if max_file_bytes is None and max_source_bytes is None:
        return summary
    raw_dir = store.directory("raw", location=location)
    # Plain view: ``os.walk`` never entered a symlinked directory, so neither does this.
    raw_view = storage.dir_view(raw_dir)
    if not raw_view.present():
        return summary
    _raise_if_raw_root_is_actually_knowledge_root(store, param_name="raw_root", location=location)

    for source in sorted(raw_view.files.dirs()):
        source_total = 0
        for found in raw_view.files.list(f"{source}/"):
            if not local.within_folder((raw_dir / found.key.name).parent, raw_dir, raw_folder):
                continue
            size = found.size
            source_total += size
            if max_file_bytes is not None and size >= max_file_bytes:
                summary["oversize_files"].append({"path": found.key.name, "bytes": size})
        if max_source_bytes is not None and source_total >= max_source_bytes:
            summary["oversize_sources"].append({"source": source, "bytes": source_total})

    summary["raw-oversize-file"] = len(summary["oversize_files"])
    summary["raw-oversize-source"] = len(summary["oversize_sources"])
    return summary


@dataclass(frozen=True)
class Tier0Outcome:
    """What a Tier 0 step did with a file it took."""

    #: The page it changed; empty when there was nothing to change on a page.
    uid: str = ""
    #: A read-only surface refused the write, so the file is kept.
    refusal: Exception | None = None


def tier0_passthrough(
    raw: RawFile,
    index: EntityIndex,
    store: storage.StorageFacade,
    valid_types: list[str],
    dry_run: bool = False,
    *,
    person_registry: "PersonRegistry | None" = None,
    location: str | None = None,
) -> WikiEntity | None:
    """Promote a pre-structured raw-intake file to wiki/ verbatim.

    Some upstream producers (e.g. ``generate_warm_wiki.py``, contact-sync
    scripts) emit raw-intake markdown that is *already* in valid wiki
    schema — has ``uid``, ``type``, ``name``, plus rich custom-namespace
    frontmatter (``relationship:``, ``exclude:``, ``apollo_*``,
    ``current_title``, ``linkedin_url``, etc.). Sending such files through
    Tier 2/3 is wasteful (one Haiku + one Sonnet call per file) AND lossy:
    the LLM-driven path rebuilds frontmatter from a fixed allowlist and
    drops any field outside it.

    This passthrough writes the raw frontmatter + body to ``wiki/``
    byte-for-byte, only stamping ``created`` (if missing) and ``updated``
    to today. No classification runs; the index is updated so later raw
    files in the same pipeline can match against it.

    Returns the new :class:`WikiEntity` on success, or ``None`` if the
    raw is unstructured / ineligible (caller should fall through to
    Tier 1/2/3). Eligibility gate: frontmatter parses, ``uid``/``type``/
    ``name`` are non-empty, ``type`` is in the schema's allowlist, and the
    uid is not already present in the index (idempotent re-runs).

    *person_registry* (issue athenaeum#1183, keyword-only, ``None`` default):
    when supplied AND the raw declares ``type: person``, this passthrough
    targets :class:`~athenaeum.person_registry.PersonRegistry` instead of
    the general wiki/*index* — the new person page is written under
    ``person_registry.root`` (which defaults to the wiki itself, see
    :func:`athenaeum.recall_settings.resolve_person_registry_root`, so an unmigrated
    corpus sees byte-identical placement) and registered into *that*
    registry rather than *index*, so it never gains a NAME-keyed entry in
    *index* (:meth:`~athenaeum.models.EntityIndex.register` also guards this
    independently — see its docstring). ``None`` (every pre-athenaeum#1183
    caller) leaves a ``type: person`` raw on the ORIGINAL wiki/*index*
    path, byte-for-byte unchanged.

    A page a privacy rule selects (athenaeum#4486), or one of a type that is kept whole in a
    private location (athenaeum#3174), is written there at once and is in no index; the
    entity returned for it has no name, because callers log it. A note for a page that is in
    a private store starts nothing and gives ``None``:
    :func:`athenaeum.structured_upsert.tier0_structured_upsert`, the next step on both
    transports, then keeps the note.

    No LLM client is imported by this
    function or by :mod:`athenaeum.person_registry`, so this branch cannot
    make a provider call regardless of *person_registry*.
    """
    from athenaeum.strict_notes import declared_location

    wiki_dir = store.directory("wiki", location=location)
    meta, body = parse_frontmatter(raw.content)
    if not meta:
        return None
    uid = str(meta.get("uid", "") or "").strip()
    etype = str(meta.get("type", "") or "").strip()
    name = str(meta.get("name", "") or "").strip()
    if not uid or not etype or not name:
        return None
    if etype not in valid_types:
        return None
    if uid_is_not_looked_up(raw, storage.store_config(store)):
        return None  # tier0_structured_upsert, the next step, keeps it

    target_registry = person_registry if etype == PERSON_TYPE else None
    if target_registry is not None:
        if target_registry.get_by_uid(uid) is not None:
            return None
        target_root = target_registry.root
    else:
        if index.get_by_uid(uid) is not None:
            return None
        target_root = wiki_dir
    # A page made for this uid while it was flagged is its page also after the address
    # was listed (athenaeum#4490).
    try:
        made_for = page_uid(
            uid,
            lambda wanted: (target_registry or index).get_by_uid(wanted) is not None,
            store=store,
            config=storage.store_config(store),
            location=location,
            private_too=True,
        )
    except storage.ReadOnlySurfaceError:
        return None  # kept by the step that keeps notes of private pages
    if made_for != uid:
        return None
    place = None
    if location in (None, storage.DEFAULT_ADAPTER_NAME):
        try:
            place = storage.place_of_new_page(store, storage.store_config(store), meta)
        except storage.ReadOnlySurfaceError:
            return None
    private = place if place is not None and place.private else None
    if private is None and declared_location(raw.content, storage.store_config(store)):
        return None  # it also says it is of a private type: tier0_structured_upsert keeps it
    if place is not None:
        if index.get_by_uid(uid) is not None:
            return None  # a person page is looked for in the registry only, above
        target_root, target_registry = place.root, None
    if private is None:
        config = storage.store_config(store)
        cut: list[str] = []
        # The uid starts the file name, so a flagged value in it is left out like one in a name.
        named = public_name(
            uid, page_id=uid, store=store, config=config, page_type=etype, location=location
        )
        # Digits alone are another system's identifier, and its joins need it.
        if named.count and not re.fullmatch(r"[0-9]+", uid):
            uid = repeatable_id(store, config, "uid", uid)
            meta["uid"] = uid
            cut += named.cut
            registry = target_registry
            if (registry.get_by_uid(uid) if registry else index.get_by_uid(uid)) is not None:
                return None
            if location in (None, storage.DEFAULT_ADAPTER_NAME):
                try:
                    if storage.private_page_with(store, config, uid) is not None:
                        return None  # kept by the step that keeps notes of private pages
                except storage.ReadOnlySurfaceError:
                    return None
        for field in ("name", "preferred_name"):
            named = public_name(
                str(meta.get(field) or "").strip(),
                page_id=uid,
                store=store,
                config=config,
                page_type=etype,
                location=location,
            )
            if named.count:
                meta[field] = named.name
                cut += named.cut

        def is_page(target: str) -> bool:
            return (
                index.lookup(target) is not None
                or storage.dir_view(wiki_dir).files.meta(f"{target}.md") is not None
            )

        for field, value in list(meta.items()):
            if field not in ("uid", "type", "name", "preferred_name"):
                meta[field], linked = public_links(
                    value, cut, store=store, config=config, is_page=is_page, location=location
                )
                cut += linked
        body = re.sub(r"\[\[[^\[\]]+", lambda link: without_slugs(link[0], cut), body)
        body = with_cut_values(body, cut, config=config, page_type=etype)
        name = str(meta["name"]).strip()

    # athenaeum#3316: `intake_format` is the engine's own key; drop exactly it.
    meta.pop(INTAKE_FORMAT_KEY, None)

    today = date.today().isoformat()
    if not meta.get("created"):
        meta["created"] = today
    meta["updated"] = today

    filename = f"{uid}-{slugify(name)}.md"
    if place is not None and place.opaque_filenames:
        filename = f"{uid}.md"
    out_path = target_root / filename
    target_view = storage.dir_view(target_root)
    if target_view.files.meta(filename) is not None:
        # Filename collision with a different uid would be a real bug,
        # but a same-uid existing file is already covered by the index
        # check above. Defer to Tier 1/2/3 rather than overwrite blindly.
        return None

    aliases_raw = meta.get("aliases") or []
    tags_raw = meta.get("tags") or []
    # meta is dict[str, object] (arbitrary YAML scalars). aliases/tags are
    # documented as list-shaped frontmatter fields, but the prior runtime
    # behavior tolerated any iterable (e.g. a bare string would iterate
    # per-character) and only raised TypeError for genuinely non-iterable
    # truthy values. Narrow to Iterable (not list) to keep that behavior
    # exactly; each element is coerced via str() below regardless.
    assert isinstance(aliases_raw, Iterable)
    assert isinstance(tags_raw, Iterable)
    entity = WikiEntity(
        uid=uid,
        type=etype,
        name=name,
        aliases=[str(a) for a in aliases_raw if a],
        access=str(meta.get("access", "internal")),
        tags=[str(t) for t in tags_raw if t],
        created=str(meta.get("created", today)),
        updated=str(meta.get("updated", today)),
        body=body,
    )

    # Validate frontmatter against the Pydantic schema before write. This
    # is the schema gate for the byte-for-byte passthrough — malformed
    # custom-namespace fields are still accepted (extra="allow"), but the
    # uid/type/name contract is enforced. Raises pydantic.ValidationError
    # on failure; caller treats that as a real bug, not a fall-through.
    try:
        validate_wiki_meta(meta, declared_types=valid_types)
    except ValueError:
        if private is None:
            raise
        return None  # the message may quote the page; tier0_structured_upsert keeps the note

    # Issue athenaeum#714 intake AC: "intake rejects observed_at later than
    # recorded_at". THIS is the intake boundary the AC names, so the anchor
    # is supplied explicitly here rather than left to the schema validator.
    # ``schemas.WikiBase``'s model validator runs on every ``validate_wiki_meta``
    # caller — including read/merge paths over pages already on disk
    # (``librarian.merge``, ``corrections``, ``batch``) — so it can only soft-flag
    # a page that carries no ``recorded_at`` of its own; rejecting there would
    # break existing data on the very paths that could repair it. A NEW page
    # entering the corpus is anchored to now, exactly as
    # ``WikiEntity.__post_init__`` would stamp it, so the hard reject lands here
    # where it belongs. ``meta`` is NOT mutated: tier 0 is a byte-for-byte
    # passthrough and must not gain a frontmatter key it was not given.
    validate_intake_temporal(
        observed_at=meta.get("observed_at"),
        recorded_at=entity.recorded_at or stamp_recorded_time(),
    )

    nameless = WikiEntity(uid=uid, type=etype, name="a page in a private store")
    if dry_run:
        return entity if private is None else nameless

    # athenaeum#4002: nothing else decides about a flagged value of this text. One that
    # stays undecided holds the page: the write raises and the raw file is kept.
    if private is None:  # a page that starts in a private store is asked about nowhere
        meta, body = settle_note(
            meta,
            body,
            store=store,
            page=uid,
            page_type=etype,
            page_name=name,
            source_ref=raw.ref,
            entity_index=index,
            writer=rights_of(raw),
        )
        entity.body = body
    text = render_frontmatter(meta) + "\n" + body
    if place is not None and private is None:
        # Another searched store may have other readers, so its links are checked as those
        # of a page compile makes there (athenaeum#2619).
        entity = dataclasses.replace(entity, opaque_filename=place.opaque_filenames)
        config = storage.store_config(store)
        if not admit_page_write(
            store, out_path, text, index=index, config=config, source="tier0-passthrough"
        ):
            return None
    # A note that stays after this is merged into its page by the next run (athenaeum#4562).
    progress = progress_of(raw, store, location)
    progress.writing(out_path, text)
    target_view.pages.put(filename, text.encode("utf-8"))
    progress.wrote(out_path)
    if private is not None:
        storage.note_vault_page(private.location)
        return nameless
    if target_registry is not None:
        target_registry.register(
            PersonRegistryEntry(
                uid=uid, path=out_path, name=name, aliases=tuple(entity.aliases)
            )
        )
    else:
        index.register(entity, root=None if place is None else place.root)
    return entity


#: Hard cap, per raw file per run, on how many hint-derived
#: :class:`~athenaeum.models.EntityAction` (``from_person_hint=True``) the
#: entity phase's action-building step may build (issue athenaeum#1866).
#:
#: Originally (issue athenaeum#1716) this bounded how many DISTINCT person
#: pages the now-removed ``attribute_person_observation`` deterministic
#: write could touch per file — that LLM-free path prepended a bounded
#: excerpt straight to a person page's ``## Notes`` with no reasoning tier
#: in the loop at all. athenaeum#1866 deleted that path entirely: a tier-0
#: person-registry hit is now a CANDIDATE passed to the tier-2 classifier
#: (see ``athenaeum.compile_file.process_one``'s tier-0 block, which builds and
#: caps the candidate list itself against a separate, larger
#: ``PERSON_HINT_MAX_CANDIDATES``), and only a candidate the classifier
#: affirms with a claim becomes an action at all. This constant's JOB
#: carries over unchanged even though its call site moved: still the same
#: "one memo can name a whole team" fan-out bound (issue athenaeum#1716),
#: now applied to the built ACTIONS (``athenaeum.compile_file.process_one``'s
#: action-building loop) rather than to raw excerpt writes, and logging
#: anything over the cap instead of dropping it silently, exactly as
#: before.
PERSON_OBSERVATION_MAX_FANOUT = 5



def is_structured_jsonl_raw_file(raw: RawFile) -> bool:
    """True when *raw* is a `.jsonl` file shaped as structured JSON records
    rather than prose (issue athenaeum#1684) — the content-shape gate that
    keeps a machine-record file (the contact-sync ``semantic.jsonl`` shape
    that pasted 1,072 blocks across 950 person pages) from ever reaching
    :func:`athenaeum.identity_resolution.match_person_mentions` /
    :func:`attribute_person_observation` at all. Called from
    :func:`athenaeum.compile_file.process_one`, ahead of the
    ``match_person_mentions`` call.

    The test: extension must be ``.jsonl`` (a ``.md`` file is always prose
    for this gate's purpose — never excluded here, regardless of content),
    AND the first non-blank line must parse as a JSON value. That second
    half is the actual "structured records, not prose" test — it is what
    stops this gate from just being an extension check in disguise: a
    ``.jsonl``-suffixed file whose content is genuinely prose (unusual, but
    not ruled out by the name alone) is NOT excluded by this gate and
    reaches ordinary attribution.

    Deliberately conservative in every AMBIGUOUS direction (issue
    athenaeum#1684's remedy choice): a read failure (permission error, bad
    encoding), an empty file, or a blank first line all return ``True``
    (excluded) rather than ``False`` — the file's shape could not be
    positively confirmed as prose, so it is treated as a machine record and
    kept out of person attribution. This deliberately inverts
    :func:`_is_claimed_correction_batch`'s OWN failure default (that
    function falls through to ordinary intake on any failure, because
    silently disappearing a real raw file is the failure mode it must
    avoid) — here, the failure mode this gate exists to avoid is the
    OPPOSITE one (an unbounded paste onto a wiki page), so an unreadable or
    ambiguous ``.jsonl`` errs toward exclusion instead.
    """
    if raw.path.suffix.lower() != ".jsonl":
        return False
    try:
        first_line = _read_first_line(raw.path)
    except _READ_ERRORS:
        return True
    if first_line is None:
        return True
    stripped = first_line.strip()
    if not stripped:
        return True
    try:
        json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return False
    return True
