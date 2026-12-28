# SPDX-License-Identifier: Apache-2.0
"""Each name is embedded once, not once per check (athenaeum#4190).

The create-name gate compares a new name with every existing page name of its type
(:func:`athenaeum.entity_resolution.resolve_same_subject`). Embedding those names
again for each new name is the same work repeated, so :class:`NameVectorCache` wraps
the embedder: a text whose vector is already known is not embedded again.

Two layers. The in-memory one lasts as long as the object (one per compile run). The
stored one, a SQLite file in the cache dir, lasts across runs and is used only when
the caller supplies a way to open it. A stored row is keyed by a hash of the embedder
identity and the text, so a renamed page is a new key and a different embedder reads
none of the old rows. The file holds no names, only hashes and vectors. It is a cache:
any failure to read or write it means the text is embedded, never a failed check.

Filling the cache for a large type can take longer than a run has left, so the fill
stops at the deadlines set with :meth:`NameVectorCache.stop_at`, raising
:class:`NameCheckStopped`: an unfinished comparison has no result, and must never
be read as "no duplicate". What was embedded stays cached for the next run. The
per-file limit only cuts a fill whose progress is being stored: without a store,
a cut file would start over every run and never be decided.

Layering: L3, beside :mod:`athenaeum.search`.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import sqlite3
import time
from array import array
from contextlib import closing
from typing import Any, Callable, Sequence

from athenaeum import embedding, search

log = logging.getLogger(__name__)

#: The stored file's kind in :mod:`athenaeum.storage.local`.
KIND = "name_embeddings"

#: Bump to discard every stored vector when the key or blob format changes.
_SCHEMA = "v1"

#: Rows kept before the least recently used ones are dropped. A row used within
#: :data:`_KEEP_SECONDS` before the run is never dropped, so a store with more names
#: than this still keeps the ones its runs are using. Two days, so that a nightly
#: run starting late still finds last night's rows.
DEFAULT_MAX_ENTRIES = 100_000
_KEEP_SECONDS = 2 * 86_400

#: Vector length of the default model, part of its stored identity.
_DEFAULT_DIM = 384

_COLUMNS = ("key", "embedder", "used", "dim", "vec")

#: Texts embedded between two commits, so a run stopped part way keeps what it did.
#: Also how often the deadlines are looked at, so a small number.
_BATCH = 64

#: Seconds between two progress lines of a long fill (at least one a minute).
_HEARTBEAT_SECONDS = 30.0

#: Seconds before a stored cache that was locked is tried once more.
_RETRY_SECONDS = 60.0

#: Size of the row written and removed to see whether the store takes writes.
_PROBE_BYTES = 2 * _BATCH * _DEFAULT_DIM * 4

#: Keys per ``IN (...)`` lookup, under SQLite's bound-parameter limit.
_LOOKUP = 500

EmbedFn = Callable[["list[str]"], "Sequence[Sequence[float]] | None"]


class NameCheckStopped(Exception):
    """A deadline arrived before every name was embedded, so the check has no result.

    ``bound`` is ``"run"`` (the run or entity-phase deadline) or ``"file"`` (the
    per-file time limit). ``stored`` counts the names written to the store this
    run, out of ``total`` wanted by then; ``unavailable`` says why the store is not
    being used, or is ``None``.
    """

    def __init__(
        self,
        bound: str,
        done: int,
        total: int,
        *,
        stored: int = 0,
        unavailable: str | None = None,
    ) -> None:
        self.bound = bound
        self.stored = stored
        self.total = total
        self.unavailable = unavailable
        super().__init__(
            f"name check stopped at the {bound} deadline with {done} of {total} names embedded"
        )


class NameModelUnavailable(Exception):
    """The installed embedding model did not answer, so a new name cannot be checked."""


def embedder_installed() -> bool:
    """Whether the package behind the default embedder is installed at all.

    Without it a create-name check is a documented no-match; only an installed
    model that fails to answer is worth waiting for.
    """
    try:
        return importlib.util.find_spec("chromadb") is not None
    except (ImportError, ValueError):
        return False


def _key(embedder_id: str, text: str) -> str:
    h = hashlib.sha256()
    for part in (_SCHEMA, embedder_id, text):
        h.update(part.encode("utf-8", errors="surrogatepass"))
        h.update(b"\x00")
    return h.hexdigest()


def _pack(vec: Sequence[float]) -> "array[float]":
    """*vec* as 4-byte floats when that loses nothing (model output), else 8-byte."""
    narrow = array("f", vec)
    return narrow if narrow.tolist() == list(vec) else array("d", vec)


def _unpack(blob: bytes, dim: int) -> "array[float] | None":
    """The vector in *blob*, or ``None`` when its length does not match *dim*."""
    for code in ("f", "d"):
        vec: array[float] = array(code)
        if dim > 0 and len(blob) == dim * vec.itemsize:
            vec.frombytes(blob)
            return vec
    return None


class NameVectorCache:
    """Vectors of names already embedded, in memory and optionally stored.

    *connect* opens the stored cache and *set_aside* moves a damaged one out of the
    way; without *connect* nothing is written. Vectors are stored only under a known
    embedder identity: the real default embedder's, or *embedder_id* when given.
    """

    def __init__(
        self,
        *,
        connect: "Callable[[], sqlite3.Connection] | None" = None,
        set_aside: "Callable[[], Any] | None" = None,
        embedder_id: str | None = None,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        self._connect = connect
        self._set_aside = set_aside
        self._embedder_id = embedder_id
        self._max_entries = max_entries
        self._memory: dict[Any, dict[str, array[float]]] = {}
        self._started = int(time.time())
        self._off = False
        #: Why the stored layer is not being used, or ``None``.
        self.unavailable: str | None = None
        self._retry_at: float | None = None
        self._retried = False
        self._warned = False
        self._run_deadline: float | None = None
        self._file_deadline: float | None = None
        self._purged: set[str] = set()
        #: Seconds spent loading and embedding, so a caller can leave them out
        #: of a file's own time limit.
        self.fill_seconds = 0.0
        #: Names written to the store so far.
        self.stored = 0
        #: Batches the embedder has answered.
        self._answered = 0
        #: The embedder did not answer at least once, so a check may have
        #: found nothing only because it could not compare.
        self.failed = False

    def prefill(self, embed: EmbedFn, texts: list[str]) -> bool:
        """Embed *texts* into the stored cache ahead of the checks that need them.

        Only while there is a store that takes them: without one the work would
        be lost with the run, so each check fills what it needs instead. Raises
        :class:`NameCheckStopped` at the run deadline.

        Returns ``False`` when the embedder did not answer. When every vector was
        already known, one name is embedded again to find that out; with no page
        names, a fixed word is.
        """
        answered = self._answered
        if texts and self._identity(embed) is not None:
            known = self._memory.setdefault(embed, {})
            if not self._fill(embed, known, texts, read_stored=True, store_only=True):
                return False
        if self._answered != answered:
            return True
        began = time.monotonic()
        try:
            alive = embed(texts[:1] or ["name"]) is not None
            self.failed = self.failed or not alive
            return alive
        finally:
            self.fill_seconds += time.monotonic() - began

    def usable(self) -> bool:
        """Whether the stored cache takes a write of a few batches' size."""
        if self._connect is None:
            return False

        def work(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT OR REPLACE INTO name_vec VALUES ('probe', 'probe', 0, 0, zeroblob(?))",
                (_PROBE_BYTES,),
            )
            conn.execute("DELETE FROM name_vec WHERE key = 'probe'")

        return self._with_db(work)

    def stop_at(self, *, run: float | None = None, file: float | None = None) -> None:
        """Set the :func:`time.monotonic` instants at which a fill stops.

        *run* stops any embedding. *file*, the current file's limit, stops only a
        fill that has stored at least one batch and can go on storing, so every
        attempt at a file makes lasting progress. It does not stop a fill that
        began after the limit had passed: that file takes the normal over-budget
        path where it writes.
        """
        self._run_deadline = run
        self._file_deadline = file

    def embedder(self, embed: EmbedFn) -> EmbedFn:
        """*embed*, answering from the cache for every text it has seen.

        The vectors returned are the cache's own float arrays, not copies: making
        a list of every page's vector again for each name costs more than the
        comparison does. Callers read them and do not change them.
        """

        def cached(texts: list[str]) -> "list[array[float]] | None":
            known = self._memory.setdefault(embed, {})
            if not self._fill(embed, known, texts, read_stored=True):
                return None
            if len({len(known[t]) for t in texts}) > 1:
                # Another model filed rows under this identity: a vector of a
                # different length from the rest is no vector of this embedder.
                known.clear()
                if not self._fill(embed, known, texts, read_stored=False):
                    return None
            return [known[t] for t in texts]

        return cached

    def _fill(
        self,
        embed: EmbedFn,
        known: "dict[str, array[float]]",
        texts: list[str],
        *,
        read_stored: bool,
        store_only: bool = False,
    ) -> bool:
        """Put a vector for each of *texts* in *known*; ``False`` if *embed* cannot."""
        began = time.monotonic()
        try:
            wanted = [t for t in dict.fromkeys(texts) if t not in known]
            if not wanted:
                return True
            ident = self._identity(embed)
            if ident is not None and read_stored:
                known.update(self._load(ident, wanted))
                wanted = [t for t in wanted if t not in known]
            reported = time.monotonic()
            file_deadline = self._file_deadline
            if file_deadline is not None and reported >= file_deadline:
                file_deadline = None
            stored = 0
            for start in range(0, len(wanted), _BATCH):
                if store_only and self._off:
                    break
                now = time.monotonic()
                bound = None
                if self._run_deadline is not None and now >= self._run_deadline:
                    bound = "run"
                elif (
                    stored and not self._off and file_deadline is not None and now >= file_deadline
                ):
                    bound = "file"
                if bound is not None:
                    raise NameCheckStopped(
                        bound,
                        start,
                        self.stored - stored + len(wanted),
                        stored=self.stored,
                        unavailable=self.unavailable if self._off else None,
                    )
                if time.monotonic() - reported >= _HEARTBEAT_SECONDS:
                    reported = time.monotonic()
                    log.info(
                        "librarian-heartbeat phase=name-embeddings status=tick done=%d total=%d",
                        start,
                        len(wanted),
                    )
                batch = wanted[start : start + _BATCH]
                vectors = embed(batch)
                if vectors is None or len(vectors) != len(batch):
                    self.failed = True
                    return False
                self._answered += 1
                fresh = {t: _pack(v) for t, v in zip(batch, vectors)}
                known.update(fresh)
                if ident is not None:
                    self._save(ident, fresh)
                    if not self._off:
                        stored += len(fresh)
                        self.stored += len(fresh)
            return True
        finally:
            self.fill_seconds += time.monotonic() - began

    def _identity(self, embed: EmbedFn) -> str | None:
        """The name stored vectors are filed under; ``None``: do not store."""
        if self._connect is None:
            return None
        if self._embedder_id is not None:
            return self._embedder_id
        if embed is not embedding.embed_texts:
            return None
        model = search.DEFAULT_EMBEDDING_MODEL
        return f"{embedding.default_embedder_id()}:{model}:{_DEFAULT_DIM}"

    def _with_db(self, work: Callable[[sqlite3.Connection], None]) -> bool:
        """Run *work* in one transaction; a damaged file is replaced and retried once.

        After any other failure the stored layer is left alone for the rest of the
        run: a file another process holds costs one busy timeout, not one per name.
        A locked file is the exception: it is tried once more, a minute later.
        """
        assert self._connect is not None
        if self._off:
            if self._retry_at is None or time.monotonic() < self._retry_at:
                return False
            self._off = False
            self._retry_at = None
        for attempt in (1, 2):
            try:
                with closing(self._connect()) as conn, conn:
                    conn.execute(
                        "CREATE TABLE IF NOT EXISTS name_vec (key TEXT PRIMARY KEY, "
                        "embedder TEXT NOT NULL, used INTEGER NOT NULL, "
                        "dim INTEGER NOT NULL, vec BLOB NOT NULL)"
                    )
                    columns = conn.execute("PRAGMA table_info(name_vec)").fetchall()
                    if tuple(c[1] for c in columns) != _COLUMNS:
                        raise sqlite3.DatabaseError("name_vec has other columns")
                    work(conn)
                self.unavailable = None
                return True
            except Exception as exc:  # noqa: BLE001 - a cache never fails a check
                damaged = isinstance(exc, sqlite3.DatabaseError) and not isinstance(
                    exc, sqlite3.OperationalError
                )
                if damaged and attempt == 1 and self._set_aside is not None:
                    try:
                        self._set_aside()
                        continue
                    except OSError:
                        pass
                self._off = True
                self.unavailable = f"{type(exc).__name__}: {exc}"
                locked = isinstance(exc, sqlite3.OperationalError) and (
                    "locked" in str(exc) or "busy" in str(exc)
                )
                if locked and not self._retried:
                    self._retried = True
                    self._retry_at = time.monotonic() + _RETRY_SECONDS
                if not self._warned:
                    self._warned = True
                    log.warning("name embedding cache unavailable (%s); not using it for now", exc)
                return False
        return False

    def _load(self, ident: str, texts: list[str]) -> "dict[str, array[float]]":
        by_key = {_key(ident, t): t for t in texts}
        found: dict[str, array[float]] = {}

        def work(conn: sqlite3.Connection) -> None:
            keys = list(by_key)
            for start in range(0, len(keys), _LOOKUP):
                chunk = keys[start : start + _LOOKUP]
                marks = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT key, dim, vec FROM name_vec WHERE key IN ({marks})", chunk
                ).fetchall()
                for key, dim, blob in rows:
                    vec = _unpack(blob, dim)
                    if vec is not None:
                        found[by_key[key]] = vec
            conn.executemany(
                "UPDATE name_vec SET used = ? WHERE key = ?",
                [(int(time.time()), _key(ident, t)) for t in found],
            )

        self._with_db(work)
        return found

    def _save(self, ident: str, vectors: "dict[str, array[float]]") -> None:
        def work(conn: sqlite3.Connection) -> None:
            now = int(time.time())
            if ident not in self._purged:
                conn.execute("DELETE FROM name_vec WHERE embedder != ?", (ident,))
            conn.executemany(
                "INSERT OR REPLACE INTO name_vec VALUES (?, ?, ?, ?, ?)",
                [(_key(ident, t), ident, now, len(v), v.tobytes()) for t, v in vectors.items()],
            )
            (count,) = conn.execute("SELECT COUNT(*) FROM name_vec").fetchone()
            if count > self._max_entries:
                conn.execute(
                    "DELETE FROM name_vec WHERE key IN (SELECT key FROM name_vec "
                    "WHERE used < ? ORDER BY used LIMIT ?)",
                    (self._started - _KEEP_SECONDS, count - self._max_entries),
                )

        if self._with_db(work):
            self._purged.add(ident)
