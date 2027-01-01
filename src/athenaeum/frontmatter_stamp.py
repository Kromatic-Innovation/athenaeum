# SPDX-License-Identifier: Apache-2.0
"""Compare-and-swap frontmatter stamps on a stored memory file.

:func:`stamp_in_place` rewrites one file from a plan, re-planning when the file
changes underneath it. :func:`persist_witnessed_source` uses it to write a
``witnessed`` source back onto the memory a receipt proved (issue athenaeum#2159).
The text edits themselves are :mod:`athenaeum.frontmatter_edit`'s, which does no I/O.

Layering: tier 4, records. Intake and the receipt ledger both stamp memory files, and
the ledger sits below intake (athenaeum#3353).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from athenaeum import storage
from athenaeum.frontmatter_edit import (
    DEFAULTED_INFERRED_SOURCE,
    apply_frontmatter_scalars,
    witnessed_source_fields,
)
from athenaeum.models import has_unreadable_frontmatter, match_frontmatter, parse_frontmatter
from athenaeum.storage import RunLock, local

log = logging.getLogger(__name__)


#: How many times an in-place frontmatter stamp re-plans against a fresh read when
#: another writer replaced the file between its read and its write.
_STAMP_ATTEMPTS = 3


def stamp_in_place(path: Path, plan: Callable[[str], str | None]) -> bool:
    """Rewrite *path* with ``plan(text)`` under compare-and-swap; ``True`` iff written.

    *plan* maps the file's current text to its replacement, or ``None`` for "leave it".
    The version is read before the text and handed back to ``put``: a file replaced in
    between is a ``ConflictError``, and the stamp is PLANNED AGAIN against a fresh read
    (never replayed from the stale text), up to :data:`_STAMP_ATTEMPTS` times. A read
    that fails, or a file that is gone, is ``False``; a refusal (``AccessDenied``,
    ``LocalRefusal``) on the read or the write propagates.
    """
    files = storage.dir_view(path.parent).files
    for _attempt in range(_STAMP_ATTEMPTS):
        try:
            found = files.meta(path.name)
            data = files.read(path.name)
            text = None if data is None else data.decode("utf-8")
        except (storage.AccessDenied, local.LocalRefusal):
            raise
        except (OSError, UnicodeDecodeError, storage.BackendKeyError):
            return False
        if found is None or text is None:
            return False
        updated = plan(text)
        if updated is None or updated == text:
            return False
        try:
            files.put(path.name, updated.encode("utf-8"), expect=found.version)
        except storage.ConflictError:
            continue
        return True
    log.warning(
        "%s kept changing under a frontmatter stamp; left unstamped this run", path
    )
    return False


class WitnessedSourceWriteNotLocked(RuntimeError):
    """Raised by :func:`persist_witnessed_source` when called without an
    acquired :class:`athenaeum.storage.runlock.RunLock` (issue athenaeum#2159).

    The sibling of :class:`athenaeum.intake.OriginSessionWriteNotLocked`, and raised for the
    same reason: this module reuses :mod:`athenaeum.storage.runlock` rather than
    inventing a second lock, and enforces the single-appender requirement at
    the API boundary instead of leaving it an unstated convention.
    """


def _witnessed_rewrite_eligible(existing: object) -> bool:
    """Whether a member's current ``source`` may be rewritten to ``witnessed:``.

    Exactly two shapes qualify (issue athenaeum#2159):

    * the DEFAULTED ``claude:inferred`` scalar
      (:data:`athenaeum.frontmatter_edit.DEFAULTED_INFERRED_SOURCE`) — the
      same "the agent never declared a source" selector
      ``repair --backfill-sources`` has used since issue athenaeum#328, matched
      EXACTLY and not by prefix;
    * a ``user:`` source — already tier 1, so adding the harness witness
      records strictly more provenance at the SAME rank, never a promotion.

    Everything else is a caller-DECLARED, non-default, non-``user:`` source
    and is never rewritten, including an absent ``source`` key (there is no
    claim to corroborate) and a non-string value.
    """
    if not isinstance(existing, str):
        return False
    if existing == DEFAULTED_INFERRED_SOURCE:
        return True
    return existing.startswith("user:")


def persist_witnessed_source(
    path: Path,
    *,
    session_id: str,
    origin_turn: int | None,
    witness_ref: str | None,
    lock: RunLock,
) -> bool:
    """Persist the ``witnessed`` source rewrite onto *path*'s frontmatter.

    Issue athenaeum#2159: a ``witnessed`` RECEIPT (issue athenaeum#2158)
    changes nothing the resolver sees, because source precedence keys on the
    memory's ``source:`` SCALAR, not on the receipt ledger. This writes the
    ranked token back onto the memory so a tier-1 ``witnessed:`` claim
    actually wins a comparison the way the taxonomy says it should.

    Writes the four fields :func:`athenaeum.frontmatter_edit.
    witnessed_source_fields` composes — ``source`` / ``source_type`` /
    ``source_ref`` / ``witness_ref`` — the SAME mapping
    ``repair --backfill-sources`` writes, from the same function, so the two
    cannot drift (AC 5). ``source``'s ``#turn<N>`` is the MEMORY's
    *origin_turn*, never the witness ledger's own per-session counter, which
    reaches the file only as *witness_ref*'s ``seq`` segment (AC 6).

    Mirrors :func:`athenaeum.intake.persist_recovered_origin_session_id` throughout —
    keyword-only *lock*, textual surgery over the existing block rather than
    a ``parse_frontmatter`` -> ``render_frontmatter`` round trip (so every
    byte this edit does not name survives verbatim), ``atomic_write_text``,
    and ``True`` iff the file was rewritten. ``False`` for every no-op:

    * an empty *session_id* (nothing to cite — a skip, never a blank ref).
    * *path* has no YAML frontmatter block at all (never synthesize one).
    * the existing ``source`` is not rewrite-eligible (see
      :func:`_witnessed_rewrite_eligible`) — a caller-declared,
      non-default, non-``user:`` source is NEVER second-guessed (AC 4).
    * the rewrite is a no-op (idempotent: a memory already carrying these
      exact values is byte- and mtime-identical on a second call).
    * the read fails (``OSError``/``UnicodeDecodeError``) — best-effort, the
      same tolerance every other per-file read in this module applies.

    Requires an ALREADY-ACQUIRED *lock* — raises
    :class:`WitnessedSourceWriteNotLocked` otherwise, checked FIRST, before
    any of the no-op conditions above, so a caller that passes an unacquired
    lock learns it is misusing the API even on an input that would have been
    a no-op anyway (AC 4). This function does not itself call
    :meth:`RunLock.acquire`: a second, independent acquire from within an
    already-locked run would deadlock on the same-process ``flock``.
    """
    if not getattr(lock, "acquired", False):
        raise WitnessedSourceWriteNotLocked(
            "persisting a witnessed source rewrite requires an "
            "acquired RunLock (issue athenaeum#2159); the caller must hold "
            "the same lock the mutating command acquired, not a fresh, "
            "unacquired RunLock instance."
        )
    if not session_id:
        return False

    def plan(text: str) -> str | None:
        match = match_frontmatter(text)
        if match is None or has_unreadable_frontmatter(text):
            return None
        meta, _body = parse_frontmatter(text)
        if not _witnessed_rewrite_eligible(meta.get("source")):
            return None
        block_start, block_end = match.start(1), match.end(1)
        block = text[block_start:block_end]
        new_block = apply_frontmatter_scalars(
            block,
            witnessed_source_fields(
                session_id=session_id,
                origin_turn=origin_turn,
                witness_ref=witness_ref,
            ),
        )
        if new_block == block:
            return None
        return text[:block_start] + new_block + text[block_end:]

    return stamp_in_place(path, plan)
