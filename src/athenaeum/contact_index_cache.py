# SPDX-License-Identifier: Apache-2.0
"""A persisted, HMAC-keyed, erasure-reachable cache for :class:`~athenaeum.pii.ExcludedRecordIndex`.

athenaeum#2179 built :class:`~athenaeum.pii.ExcludedRecordIndex` as a
single-pass, in-memory-only index over the excluded contacts surface,
deliberately NOT persisted: "a cache of it would be a copy of excluded PII
that the erasure cascade does not reach." This module is the persisted cache
athenaeum#2182 builds anyway, closing exactly that gap rather than reopening
it:

- **Never a raw address on disk.** The cache stores, per contact-record
  file: its ``uid`` (an opaque 8- or 16-char-hex id — :data:`athenaeum.models.generate_uid`
  — never itself erasure-class content) and the HMAC-SHA256 digest of every
  address the record lists, keyed under the SAME per-corpus
  ``_erasure_hmac_key`` :mod:`athenaeum.erasure` already mints and purges
  (:func:`athenaeum.erasure.load_or_create_erasure_key`). No plaintext
  address is ever written to the cache file. Purging that key (
  :func:`athenaeum.erasure.purge_erasure_key`) makes every digest in an
  existing cache file permanently unmatchable against a freshly-computed
  one — the SAME "purge renders it inert" property :mod:`athenaeum.erasure`
  already documents for its own AC1 hashes, inherited here rather than
  reinvented. A cache file whose ``key_fingerprint`` header no longer
  matches the current key (because the key rotated or was purged and
  re-minted) is treated as fully invalid and rebuilt from scratch under the
  new key — reusing an old digest under a new key would silently answer
  wrong, never merely slow.
- **In the erasure cascade's delete set.** :func:`erase_contact_record`
  deletes the record file AND drops its entry from the persisted cache, in
  one call — never two steps a caller could complete only the first of.
  When handed the caller's already-loaded index too, it also
  :meth:`~athenaeum.pii.ExcludedRecordIndex.unregister`\\ s the path from
  it, so a lookup made immediately afterward in the SAME process — no
  reload — already cannot resolve the erased address. No production caller
  deletes a contact record for erasure purposes yet in this repo (mirroring
  :mod:`athenaeum.erasure`'s own precedent: its module docstring states "No
  production caller was migrated onto this module in THIS slice" for the
  classification logic, with live wiring deferred to a later, store-
  dependent issue). This function is that same shape: the erasure-delete
  primitive, fully implemented and fully tested now, with wiring a future
  GDPR/right-to-erasure caller onto it left for when that caller exists.
- **Invalidation discipline copied from :mod:`athenaeum.entity_index_cache`**,
  not reinvented: every record is ``stat``-ed on every load
  (``(st_mtime_ns, st_ctime_ns, st_size, st_ino)``); a cache entry is
  reused only when its stamp still matches; anything else is re-read
  through :func:`athenaeum.pii.read_bounce_record`, the same function the
  unindexed scan uses; a corrupt, wrong-version, wrong-root or
  wrong-key-fingerprint cache is discarded wholesale and rebuilt; writes are
  atomic (temp file + ``os.replace``, via :func:`athenaeum.storage.filestore.atomic_write_text`);
  records are applied in :func:`athenaeum.pii.iter_contact_records`'s own
  sorted order, preserving first-match-wins. The cache can only cost a
  re-parse, never change an answer (AC1). Examining the surface is one ``stat``
  per file and nothing else; it is listed record by record only when it holds a
  symlink (athenaeum#4229).
- **Modes at least as tight as the PII store it caches.** ``0600`` inside a
  ``0700`` directory, on create AND on rewrite (the rewrite path narrows an
  unexpectedly-wide existing file before replacing it — see :func:`_write_cache`
  — because :func:`athenaeum.storage.filestore.atomic_write_text` otherwise
  preserves whatever mode the file already had).
- **Writer coherence (the athenaeum#850 staleness concern, restated for the
  persisted layer).** See `docs/design/contact-index-writer-coherence.md`
  for the full analysis; the short version is that nothing changes for
  :func:`athenaeum.pii.mark_bounced`'s existing one-shot-load-plus-explicit-
  ``register`` discipline — this module only changes how the *initial* load
  is populated (from the persisted cache instead of a fresh scan), never
  what ``register``/``unregister`` do, which stay purely in-memory exactly
  as :class:`~athenaeum.pii.ExcludedRecordIndex` already defines them.

**A corrupt or unavailable erasure key never falls back to an unkeyed
hash.** If :func:`athenaeum.erasure.load_or_create_erasure_key` raises (a
corrupt key file, or an unwritable cache dir), :func:`load_with_stats`
catches it, logs a warning, and returns a plain, uncached
:class:`~athenaeum.pii.ExcludedRecordIndex` for THIS call only (no reads or
writes to the cache file at all) — mirroring :mod:`athenaeum.entity_index_cache`'s
"the cache can only cost a rebuild, never a wrong answer" contract, extended
to cover the key as well as the index file.

Opt-in, exactly like :mod:`athenaeum.entity_index_cache`: nothing builds a
cached index unless the caller passes a cache dir.
``pii.ExcludedRecordIndex(contacts_root)`` is unchanged.

Layering: L3, peer to :mod:`athenaeum.pii` and :mod:`athenaeum.erasure` (both
imported at module scope — this module's whole job is joining them), plus
:mod:`athenaeum.storage.filestore` (L0).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from athenaeum import contact_patterns, pii, storage
from athenaeum.erasure import (
    ErasureKeyError,
    ErasureKeySource,
    LocalFileKeySource,
    erasure_content_hash,
)
from athenaeum.request_context import AccessDenied
from athenaeum.storage import local, remove_file, scan_checks

log = logging.getLogger(__name__)

#: Bump when the on-disk shape changes, so an old cache is discarded instead
#: of being read under new rules. 2: a valueless ``uid`` is kept as absent.
#: 3: each record keeps whether it holds a do-not-email mark.
#: 4: one without a uid keeps whom it may be about.
CACHE_FORMAT = 4

#: Subdirectory of the athenaeum cache dir that holds the cache files.
CACHE_SUBDIR = "contact-index"

#: Fixed marker HMAC'd under the live erasure key to fingerprint it, so a
#: cache file can detect "this was built under a DIFFERENT key" (rotation or
#: purge-and-remint) without ever storing the key itself. Never used for
#: anything but this comparison.
_KEY_FINGERPRINT_MARKER = "athenaeum.contact_index_cache.key-fingerprint.v1"

#: A valid HMAC-SHA256 hex digest shape — defense in depth against a hand-
#: edited or truncated cache file smuggling a non-digest string through.
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

_Stamp = tuple[int, int, int, int]


@dataclass(frozen=True)
class _CachedRecord:
    """What is kept, per contact-record file, between loads."""

    uid: str | None
    #: ``None`` when the record was read without the key: its digests are still to be
    #: built, by the next load that has the key (athenaeum#4295).
    identifier_hmacs: tuple[str, ...] | None
    #: Whether the record holds a do-not-email mark (athenaeum#4229).
    do_not_email: bool = False
    #: :func:`athenaeum.pii.named_for` of a record without a uid: ``""`` when it is broken.
    named: str | None = None


@dataclass(frozen=True)
class LoadStats:
    """What one :func:`load_with_stats` call did (for tests and timing)."""

    records: int
    reparsed: int
    removed: int
    cache_was_valid: bool
    wrote: bool
    #: True iff the erasure key could not be loaded/minted at all, in which
    #: case *records*/*reparsed*/*removed* are always ``0`` and no cache was
    #: read or written — the call answered from a fresh, uncached
    #: :class:`~athenaeum.pii.ExcludedRecordIndex` instead.
    key_unavailable: bool = False
    #: ``(uid, record)`` of each record read that holds a do-not-email mark.
    marked: tuple[tuple[str, Path], ...] = ()


def _refreshed(
    fpath: Path,
    key: bytes | None,
    stop: Callable[[], bool] | None,
    skipped: Callable[[Path, Exception], None] | None,
) -> _CachedRecord | None:
    """:func:`_build_record`, or ``None`` for a record to leave for another load.

    That is one not reached before *stop*, or one that could not be read and was handed
    to *skipped*. With neither, this is :func:`_build_record`. A refusal of the caller
    is never skipped.
    """
    if stop is not None and stop():
        return None
    try:
        return _build_record(fpath, key)
    except (AccessDenied, storage.NoCallerError):
        raise
    except (OSError, ValueError, RecursionError) as exc:
        if skipped is None:
            raise
        skipped(fpath, exc)
        return None


def cache_path(contacts_root: Path, cache_dir: Path) -> Path:
    """The cache file for *contacts_root*: one file per resolved surface root."""
    return _area(cache_dir).locate(_cache_name(contacts_root))


def _resolved(path: Path | str) -> Path:
    """*path* made absolute with its symlinks followed (it need not exist)."""
    return local.probe(path).resolved


def _area(cache_dir: Path) -> local.Area:
    return local.area("contact_index", cache_dir=cache_dir)


def _cache_name(contacts_root: Path) -> str:
    digest = hashlib.sha256(str(_resolved(contacts_root)).encode("utf-8")).hexdigest()[:16]
    return f"{digest}.json"


def _stamp(path: Path) -> _Stamp | None:
    """What identifies this state of the file at *path*; ``None`` when it cannot be examined."""
    found = local.probe(path)
    if not found.exists:
        return None
    assert found.mtime_ns is not None and found.ctime_ns is not None
    assert found.size is not None and found.ino is not None
    return (found.mtime_ns, found.ctime_ns, found.size, found.ino)


def _examined(
    contacts_root: Path, skipped: Callable[[Path, Exception], None] | None = None
) -> Iterator[tuple[Path, str, _Stamp]]:
    """``(path, cache key, stamp)`` of each record, in the order the full scan reads them.

    One ``stat`` per file (:func:`athenaeum.pii.contact_record_stamps`). A surface a
    ``stat`` cannot answer for (a symlink in it) is listed and examined file by file.
    """
    unreadable = None
    if skipped is not None:

        def unreadable(folder: str, exc: OSError) -> None:
            skipped(contacts_root / folder, exc)

    stamps = pii.contact_record_stamps(contacts_root, unreadable)
    if stamps is not None:
        for fpath, name in sorted((contacts_root / name, name) for name in stamps):
            yield fpath, name, stamps[name]
        return
    for fpath in pii.iter_contact_records(contacts_root):
        stamp = _stamp(fpath)
        # Unstat-able (broken symlink, racing delete): the full scan's read would
        # fail too and skip it. Not cached, retried next load.
        if stamp is not None:
            yield fpath, _record_key(contacts_root, fpath), stamp


def _key_fingerprint(key: bytes) -> str:
    return erasure_content_hash(_KEY_FINGERPRINT_MARKER, key=key)


def _record_key(contacts_root: Path, record_path: Path) -> str:
    """*record_path* rendered relative to *contacts_root*, POSIX-style.

    The dict key both :func:`load_with_stats` and :func:`invalidate_cached_record`
    use to identify one record — the same string either way, because both
    resolve through this one function. Falls back to the bare filename for a
    path outside *contacts_root* entirely (should not happen in practice;
    never raises).
    """
    root = _resolved(contacts_root)
    try:
        return _resolved(record_path).relative_to(root).as_posix()
    except ValueError:
        return Path(record_path).name


def _read_cache(
    cache_dir: Path,
    contacts_root: Path,
    key_fingerprint: str | None,
    found: list[str] | None = None,
    unreadable: list[bool] | None = None,
) -> dict[str, tuple[_Stamp, _CachedRecord]] | None:
    """Parse the cache file, or ``None`` when missing, malformed, or built under a different key.

    With *key_fingerprint* ``None`` the key is not compared, and the fingerprint the file
    was written under is appended to *found*; only its uids may be used that way. A file
    that is there and could not be read appends to *unreadable*.
    """
    path = cache_path(contacts_root, cache_dir)
    try:
        raw = json.loads(_area(cache_dir).read(_cache_name(contacts_root)).decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        log.warning("contact index cache %s unreadable (%s); rebuilding", path, exc)
        if unreadable is not None and isinstance(exc, OSError):
            unreadable.append(True)
        return None
    try:
        if (
            raw["format"] != CACHE_FORMAT
            or raw["contacts_root"] != str(_resolved(contacts_root))
            or (key_fingerprint is not None and raw["key_fingerprint"] != key_fingerprint)
        ):
            return None
        if found is not None:
            found.append(str(raw["key_fingerprint"]))
        records: dict[str, tuple[_Stamp, _CachedRecord]] = {}
        for rel, entry in raw["records"].items():
            stamp_raw, uid_raw, hmacs_raw, marked_raw, named_raw = entry
            if not isinstance(marked_raw, bool):
                raise ValueError("bad mark")
            if not isinstance(named_raw, str) or (named_raw and uid_raw):
                raise ValueError("bad name")
            if not isinstance(rel, str):
                raise ValueError("bad key")
            stamp = tuple(int(v) for v in stamp_raw)
            if len(stamp) != 4:
                raise ValueError("bad stamp")
            # A record with no uid is written as "". A null is never written, so it
            # means the file was damaged, and it is rebuilt (athenaeum#4229).
            if not isinstance(uid_raw, str):
                raise ValueError("bad uid")
            if hmacs_raw is not None and not (
                isinstance(hmacs_raw, list)
                and all(isinstance(h, str) and _HEX64_RE.match(h) for h in hmacs_raw)
            ):
                raise ValueError("bad hmacs")
            records[rel] = (
                (stamp[0], stamp[1], stamp[2], stamp[3]),
                _CachedRecord(
                    uid_raw or None,
                    None if hmacs_raw is None else tuple(hmacs_raw),
                    marked_raw,
                    None if uid_raw else named_raw,
                ),
            )
        return records
    # AttributeError too: a cache file whose `records` is null, a list or a
    # string reaches `.items()` and raises it, which would crash a read where
    # the issue requires "a corrupt or missing index is rebuilt" (Seer review
    # on PR athenaeum#2274).
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        log.warning("contact index cache %s malformed (%s); rebuilding", path, exc)
        return None


def has_records(contacts_root: Path, cache_dir: Path) -> bool:
    """Whether the persisted cache lists a record of *contacts_root*, under whatever key."""
    return bool(_read_cache(cache_dir, contacts_root, None, []))


def _write_cache(
    cache_dir: Path,
    contacts_root: Path,
    key_fingerprint: str,
    records: dict[str, tuple[_Stamp, _CachedRecord]],
) -> bool:
    payload: dict[str, Any] = {
        "format": CACHE_FORMAT,
        "contacts_root": str(_resolved(contacts_root)),
        "key_fingerprint": key_fingerprint,
        "records": {
            rel: [
                list(stamp),
                rec.uid or "",
                None if rec.identifier_hmacs is None else list(rec.identifier_hmacs),
                rec.do_not_email,
                rec.named or "",
            ]
            for rel, (stamp, rec) in records.items()
        },
    }
    path = cache_path(contacts_root, cache_dir)
    try:
        # A private area narrows its directory (0o700) and writes the file 0o600 on every call,
        # new or rewritten: "never wider, including on rewrite".
        _area(cache_dir).put(
            _cache_name(contacts_root), json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        return True
    except OSError as exc:
        log.warning("contact index cache %s not written (%s)", path, exc)
        return False


def _build_record(fpath: Path, key: bytes | None) -> _CachedRecord:
    """Read *fpath* fresh and reduce it to what the cache keeps: uid + HMAC digests.

    Reads exactly the fields :class:`~athenaeum.pii.ExcludedRecordIndex._index_record`
    reads (``uid``, and :func:`athenaeum.pii.identifiers_on_record`) so a
    cached answer and a freshly-scanned one are built from the same facts.
    Deduplicates digests (a record cannot usefully list the same address
    twice) but preserves first-seen order, matching the normalize-then-append
    discipline :func:`athenaeum.pii.identifiers_on_record` callers rely on.
    """
    meta = pii.read_bounce_record(fpath)
    uid = pii._normalize_frontmatter_uid(meta.get("uid")) or None
    digests: list[str] = []
    seen: set[str] = set()
    for identifier in pii.identifiers_on_record(meta) if key is not None else ():
        normalized = contact_patterns.normalize_identifier(identifier)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        digests.append(erasure_content_hash(normalized, key=key or b""))
    marked = pii.do_not_email_state(meta).marked
    return _CachedRecord(uid, tuple(digests), marked, pii.named_for(fpath, meta))


class CachedExcludedRecordIndex(pii.ExcludedRecordIndex):
    """An :class:`~athenaeum.pii.ExcludedRecordIndex` answered from the persisted cache.

    Never built directly — :func:`load_with_stats` constructs it from a
    just-validated cache plus whatever records needed re-parsing. Every
    accessor below is overridden to read the HMAC-digest-keyed cache maps
    instead of the base class's plaintext ``_by_uid``/``_by_identifier``
    (which stay EMPTY here at construction — ``_loaded`` is pre-set so the
    base class's expensive :meth:`~athenaeum.pii.ExcludedRecordIndex._ensure_loaded`
    scan never runs). :meth:`register` is intentionally NOT overridden: it
    is inherited unchanged, and continues to populate the base class's
    plaintext maps in memory exactly as it always has — see
    `docs/design/contact-index-writer-coherence.md`. Every accessor below
    therefore reads BOTH the pre-loaded cache maps and whatever ``register``
    has since added, cache-first, de-duplicated by path, which preserves
    first-match-wins (the cache was itself built in
    :func:`athenaeum.pii.iter_contact_records` order; anything ``register``
    adds is logically later).
    """

    def __init__(
        self,
        contacts_root: Path,
        by_uid: dict[str, list[Path]],
        by_digest: dict[str, list[Path]],
        erasure_key: bytes | None,
        named: dict[Path, str] | None = None,
    ) -> None:
        super().__init__(contacts_root)
        for path, whom in (named or {}).items():
            self._name(path, whom)
        self._loaded = True  # the cache already did the scan.
        self._cached_by_uid = by_uid
        self._cached_digest = by_digest
        self._erasure_key = erasure_key

    def by_uid(self, uid: str) -> Path | None:
        wanted = str(uid).strip()
        if not wanted:
            return None
        cached = self._cached_by_uid.get(wanted) or []
        extra = self._by_uid.get(wanted) or []
        combined = cached + [p for p in extra if p not in cached]
        return combined[0] if combined else None

    def all_by_uid(self, uid: str) -> list[Path]:
        wanted = str(uid).strip()
        if not wanted:
            return []
        cached = [p for p in (self._cached_by_uid.get(wanted) or ()) if local.probe(p).exists]
        extra = [
            p for p in (self._by_uid.get(wanted) or ()) if local.probe(p).exists and p not in cached
        ]
        return cached + extra

    def all_by_identifier(self, identifier: str) -> list[Path]:
        key = contact_patterns.normalize_identifier(identifier)
        if not key:
            return []
        if self._erasure_key is None:
            raise RuntimeError("an index loaded for uid lookups answers no identifier")
        digest = erasure_content_hash(key, key=self._erasure_key)
        cached = list(self._cached_digest.get(digest) or ())
        extra = [p for p in (self._by_identifier.get(key) or ()) if p not in cached]
        return cached + extra

    def uids(self) -> list[str]:
        seen = list(self._cached_by_uid)
        seen += [u for u in self._by_uid if u not in self._cached_by_uid]
        return seen

    def uid_map(self) -> dict[str, Path]:
        result = {u: ps[0] for u, ps in self._cached_by_uid.items() if ps}
        for u, ps in self._by_uid.items():
            if u not in result and ps:
                result[u] = ps[0]
        return result

    def unregister(self, path: Path) -> None:
        """Drop *path* from BOTH the cached maps and whatever ``register`` added.

        The erasure-cascade counterpart to ``register`` (issue athenaeum#2182):
        a caller erasing a record calls this so an index already held across
        the erasure stops resolving through it immediately, with no reload.
        """
        super().unregister(path)
        target = Path(path)
        for mapping in (self._cached_by_uid, self._cached_digest):
            for key in list(mapping):
                if target in mapping[key]:
                    kept = [p for p in mapping[key] if p != target]
                    if kept:
                        mapping[key] = kept
                    else:
                        del mapping[key]


def _load_key(cache_dir: Path, key_source: ErasureKeySource | None) -> bytes:
    """The erasure key, through *key_source* (the configured one) or, with none, the local file."""
    source = key_source if key_source is not None else LocalFileKeySource(cache_dir=cache_dir)
    return source.load_or_create()


def _load_for_uids(
    contacts_root: Path,
    cache_dir: Path,
    key_source: ErasureKeySource | None,
    stop: Callable[[], bool] | None = None,
    skipped: Callable[[Path, Exception], None] | None = None,
    once: dict[Any, Any] | None = None,
) -> tuple[pii.ExcludedRecordIndex, LoadStats] | bytes:
    """The index a uid lookup needs (athenaeum#4229); it never creates an erasure key.

    A uid is kept in the cache as it is, so over unchanged records no key is loaded.
    After a change the key already held, if any, is returned for the caller to refresh
    the cache with. With none held, the cache is written with uids only, under no key;
    a later identifier lookup rebuilds it. A source that fails leaves a cache that holds
    digests alone. A missing or damaged cache, one in another format and one already
    holding uids only have nothing to keep and are written all the same, so that an
    unchanged surface asks for no key. A file that could not be read for now may hold
    digests, so it is never written with uids only.

    With no *key_source* nothing is asked for a key (athenaeum#4295). A cache written
    under a key keeps its fingerprint and the digests of the unchanged records, and a
    changed record is kept without digests until a load that has the key.
    """
    found: list[str] = []
    unreadable: list[bool] = []
    cached = _read_cache(cache_dir, contacts_root, None, found, unreadable)
    old = cached or {}
    present: list[tuple[Path, str, _Stamp]] = [
        (fpath, rel, stamp)
        for fpath, rel, stamp in _examined(contacts_root, skipped)
        if stamp is not None
    ]
    changed = [p for p in present if p[1] not in old or old[p[1]][0] != p[2]]
    removed = len(set(old) - {rel for _, rel, _ in present})

    failed = False
    keyed = key_source is None and bool(found) and found[0] != ""
    if key_source is not None and (cached is None or changed or removed):
        try:
            held = key_source.load()
        except (OSError, ErasureKeyError, ValueError) as exc:
            log.warning("contact index cache: erasure key unavailable (%s)", exc)
            held, failed = None, True
        if held is not None:
            return held

    once = {} if once is None else once
    fresh: dict[str, tuple[_Stamp, _CachedRecord]] = {}
    by_uid: dict[str, list[Path]] = {}
    marked: list[tuple[str, Path]] = []
    named: dict[Path, str] = {}
    reparsed = 0
    for fpath, rel, stamp in present:
        prior = old.get(rel)
        if prior is not None and prior[0] == stamp:
            record = prior[1]
        else:
            with scan_checks(once):
                built = _refreshed(fpath, None, stop, skipped)
            if built is None:
                continue
            record = built
            reparsed += 1
        uid = record.uid
        if not keyed:
            digests: tuple[str, ...] | None = ()
        elif prior is not None and prior[0] == stamp:
            digests = prior[1].identifier_hmacs
        else:
            digests = None
        fresh[rel] = (stamp, replace(record, identifier_hmacs=digests))
        if record.named is not None:
            named[fpath] = record.named
        if uid:
            by_uid.setdefault(uid, []).append(fpath)
            if record.do_not_email:
                marked.append((uid, fpath))
        elif record.named is not None and record.do_not_email:
            marked.append((record.named, fpath))
    wrote = False
    if not unreadable and (
        cached is None or ((changed or removed) and (not failed or found == [""]))
    ):
        wrote = _write_cache(cache_dir, contacts_root, found[0] if keyed else "", fresh)
    index = CachedExcludedRecordIndex(contacts_root, by_uid, {}, None, named)
    return index, LoadStats(
        records=len(fresh),
        reparsed=reparsed,
        removed=removed,
        cache_was_valid=cached is not None,
        wrote=wrote,
        key_unavailable=failed,
        marked=tuple(marked),
    )


def load_with_stats(
    contacts_root: Path,
    cache_dir: Path,
    *,
    key_source: ErasureKeySource | None = None,
    uid_only: bool = False,
    ask_key: bool = True,
    stop: Callable[[], bool] | None = None,
    skipped: Callable[[Path, Exception], None] | None = None,
    once: dict[Any, Any] | None = None,
) -> tuple[pii.ExcludedRecordIndex, LoadStats]:
    """Build an :class:`~athenaeum.pii.ExcludedRecordIndex` over *contacts_root*.

    Re-parses only records whose ``stat`` changed since the last call. *key_source* is the
    configured erasure key source (:func:`athenaeum.erasure.key_source_from_config`); with
    none the key is the local file in *cache_dir*. *uid_only* is for a read that looks up
    a uid: see :func:`_load_for_uids`. Its index answers no identifier unless a key was
    loaded to refresh it. With *ask_key* false, which is for *uid_only* alone, no key
    source is asked at all. *once* is the memory of the caller's own
    scan (:func:`athenaeum.storage.scan_checks`) that the reads made here are part of.
    """
    contacts_root = Path(contacts_root)
    held: bytes | None = None
    if uid_only:
        source: ErasureKeySource | None = None
        if ask_key:
            source = key_source or LocalFileKeySource(cache_dir=cache_dir)
        answered = _load_for_uids(contacts_root, cache_dir, source, stop, skipped, once)
        if not isinstance(answered, bytes):
            return answered
        held = answered
    try:
        key = held if held is not None else _load_key(cache_dir, key_source)
    # ValueError covers UnicodeDecodeError, which `load_or_create_erasure_key`
    # lets escape on a key file holding non-UTF-8 bytes; without it the
    # documented fall-back-to-uncached never happens (Seer review on PR
    # athenaeum#2274).
    except (OSError, ErasureKeyError, ValueError) as exc:
        log.warning(
            "contact index cache: erasure key unavailable (%s); answering uncached", exc
        )
        return pii.ExcludedRecordIndex(contacts_root), LoadStats(
            records=0, reparsed=0, removed=0, cache_was_valid=False, wrote=False,
            key_unavailable=True,
        )

    fingerprint = _key_fingerprint(key)
    cached = _read_cache(cache_dir, contacts_root, fingerprint)
    cache_was_valid = cached is not None
    old = cached or {}

    fresh: dict[str, tuple[_Stamp, _CachedRecord]] = {}
    by_uid: dict[str, list[Path]] = {}
    by_digest: dict[str, list[Path]] = {}
    marked: list[tuple[str, Path]] = []
    named: dict[Path, str] = {}
    reparsed = 0
    once = {} if once is None else once  # the records to re-parse are one scan of the surface
    for fpath, rel, stamp in _examined(contacts_root, skipped):
        prior = old.get(rel)
        if prior is not None and prior[0] == stamp and prior[1].identifier_hmacs is not None:
            record = prior[1]
        else:
            with scan_checks(once):
                built = _refreshed(fpath, key, stop, skipped)
            if built is None:
                continue
            record = built
            reparsed += 1
        fresh[rel] = (stamp, record)
        if record.uid:
            by_uid.setdefault(record.uid, []).append(fpath)
            if record.do_not_email:
                marked.append((record.uid, fpath))
        elif record.named is not None:
            named[fpath] = record.named
            if record.do_not_email:
                marked.append((record.named, fpath))
        for digest in record.identifier_hmacs or ():
            by_digest.setdefault(digest, []).append(fpath)

    removed = len(set(old) - set(fresh))
    wrote = False
    if not cache_was_valid or reparsed or removed:
        wrote = _write_cache(cache_dir, contacts_root, fingerprint, fresh)

    uid_collisions = sum(1 for paths in by_uid.values() if len(paths) > 1)
    address_collisions = sum(1 for paths in by_digest.values() if len(paths) > 1)
    pii._log_collision_summary(uid_collisions, address_collisions)

    index = CachedExcludedRecordIndex(contacts_root, by_uid, by_digest, key, named)
    return index, LoadStats(
        records=len(fresh),
        reparsed=reparsed,
        removed=removed,
        cache_was_valid=cache_was_valid,
        wrote=wrote,
        marked=tuple(marked),
    )


def record_for_uid(contacts_root: Path, uid: str, *, cache_dir: Path) -> Path | None:
    """:func:`athenaeum.pii.resolve_contact_record_for_uid`, parsing only what changed.

    Reads through the persisted uid index, which asks for no erasure key, as the caller:
    :func:`athenaeum.pii.vault_page_path` runs it as a listing. The file it names is read
    and its uid compared; when none it names carries the uid, the location is scanned.
    The look-up is one scan in the ledgers (athenaeum#4295).
    """
    wanted = pii._normalize_frontmatter_uid(uid)
    if not wanted:
        return None
    once: dict[Any, Any] = {}
    with scan_checks(once):
        index, _ = load_with_stats(
            contacts_root, cache_dir, uid_only=True, ask_key=False, once=once
        )
        path = pii._indexed_record_for_uid(index, uid)
        if path is not None or not index.all_by_uid(wanted):
            return path
    return pii.resolve_contact_record_for_uid(contacts_root, uid)


class PersistedUidIndex(pii.ExcludedRecordIndex):
    """:meth:`~athenaeum.pii.ExcludedRecordIndex.by_uid` answered from the persisted cache.

    For a join that only looks uids up (``recall``), so it parses the records that changed
    rather than all of them (athenaeum#4295). Like the plain index it reads nothing until
    the first lookup, which is made through the base class's ``by_uid``, so the surface is
    opened at the same point and as the same caller. It answers uids only, and a load that
    fails is tried again rather than read as an empty surface.
    """

    def __init__(self, contacts_root: Path, cache_dir: Path) -> None:
        super().__init__(contacts_root)
        self._cache_dir = cache_dir

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        found, _ = load_with_stats(
            self.contacts_root, self._cache_dir, uid_only=True, ask_key=False
        )
        self._by_uid = {uid: found.all_by_uid(uid) for uid in found.uids()}
        for path, whom in found._named.items():
            self._name(path, whom)
        self._loaded = True

    def all_by_identifier(self, identifier: str) -> list[Path]:
        raise RuntimeError("an index loaded for uid lookups answers no identifier")


def load_contact_index(contacts_root: Path, cache_dir: Path) -> pii.ExcludedRecordIndex:
    """:func:`load_with_stats` without the stats (local-file key)."""
    return load_with_stats(contacts_root, cache_dir)[0]


def invalidate_cached_record(contacts_root: Path, cache_dir: Path, record_path: Path) -> bool:
    """:func:`invalidate_with_key_source` with the local-file key (frozen signature)."""
    return invalidate_with_key_source(contacts_root, cache_dir, record_path, None)


def invalidate_with_key_source(
    contacts_root: Path,
    cache_dir: Path,
    record_path: Path,
    key_source: ErasureKeySource | None,
) -> bool:
    """Drop *record_path*'s entry from the persisted cache file, atomically.

    *key_source* is the configured erasure key source; ``None`` is the local file in
    *cache_dir*. The cache is only readable under the key that wrote it, so an erasure
    must pass the same source the loads use.

    Called by :func:`erase_contact_record` so the cache never outlives a
    deleted record. Returns ``True`` iff the cache file was rewritten.
    ``False`` is not an error: no cache file, an unreadable/corrupt one, an
    unavailable erasure key, or one that never carried this record all mean
    there is nothing stale to remove — the next :func:`load_with_stats` call
    starts from (or rebuilds) a cache that already reflects the record's
    absence, since the live directory listing it re-globs every time no
    longer lists a deleted file.
    """
    found: list[str] = []
    uids_only = _read_cache(cache_dir, contacts_root, None, found)
    if uids_only is not None and found == [""]:  # written under no key: no key needed
        if uids_only.pop(_record_key(contacts_root, record_path), None) is None:
            return False
        return _write_cache(cache_dir, contacts_root, "", uids_only)
    try:
        key = _load_key(cache_dir, key_source)
    # ValueError (hence UnicodeDecodeError) as above. Here it matters for
    # erasure integrity, not just robustness: this runs AFTER the record file
    # is unlinked, so an escaping exception would leave the in-memory index
    # still holding the erased identifiers.
    except (OSError, ErasureKeyError, ValueError):
        return False
    cached = _read_cache(cache_dir, contacts_root, _key_fingerprint(key))
    if cached is None:
        return False
    rel = _record_key(contacts_root, record_path)
    if rel not in cached:
        return False
    del cached[rel]
    return _write_cache(cache_dir, contacts_root, _key_fingerprint(key), cached)


def erase_contact_record(
    contacts_root: "storage.Destination | Path",
    record_path: Path,
    *,
    cache_dir: Path,
    index: "pii.ExcludedRecordIndex | None" = None,
    key_source: ErasureKeySource | None = None,
) -> bool:
    """Delete *record_path* and invalidate the persisted cache, in one call.

    The erasure-cascade primitive issue athenaeum#2182 requires: "An erasure
    must purge, or atomically invalidate, the persisted index in the SAME
    operation that deletes the records." The file is unlinked first, then
    the cache entry is dropped (:func:`invalidate_cached_record`) — ordered
    so a crash between the two steps leaves, at worst, a stale cache entry
    pointing at an already-deleted file, which the next load silently drops
    (it is never re-read as present, since ``iter_contact_records`` would no
    longer list it and :meth:`~athenaeum.pii.ExcludedRecordIndex.all_by_uid`-style
    callers already filter on existence). Both steps run unconditionally,
    even when the file was already gone, so a stale cache entry left by an
    out-of-band delete is still cleaned up.

    *index*: an already-loaded index (persisted or plain) to invalidate
    in-memory too, via :meth:`~athenaeum.pii.ExcludedRecordIndex.unregister` —
    so a caller holding *index* across this call sees the drop immediately,
    with NO reload (the hard requirement: an erased address must be
    unresolvable through the index right after this call returns). Omit it
    and only the on-disk cache is updated now; any live in-memory index
    (this process's or another's) catches up at its own next reload.

    *contacts_root* is the place the store issued for the contact records
    (:func:`athenaeum.storage.record_destination`) or, for a caller holding an explicit
    override, a path.

    Returns ``True`` iff *record_path* existed and was deleted.
    """
    if isinstance(contacts_root, storage.Destination):
        if not storage.is_issued(contacts_root):
            raise TypeError("a Destination must be issued by the store (athenaeum.storage.place)")
        contacts_root = contacts_root.root
    record_path = Path(record_path)
    existed = remove_file(record_path)
    invalidate_with_key_source(contacts_root, cache_dir, record_path, key_source)
    if index is not None:
        index.unregister(record_path)
    return existed
