# SPDX-License-Identifier: Apache-2.0
"""One-time move of a machine-local ledger out of the wiki directory (athenaeum#2469).

The batch-reservation and batch-reconcile ledgers used to live under the wiki root and
now live in the cache dir. :func:`migrate_legacy_ledger` merges a populated leftover
into the cache-dir file and removes it.

Layering: storage. The claim, read and delete happen inside a knowledge root, so they
are storage's job; the ledgers' own modules ask for them through
:meth:`athenaeum.storage.facade.StorageFacade.migrate_legacy_ledger`. The facade imports
this module, never the reverse, so the store opener arrives as an argument.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

from athenaeum.request_context import current_caller
from athenaeum.storage import local
from athenaeum.storage.backend import BackendError
from athenaeum.storage.wiki_dir import dir_view

__all__ = ["migrate_legacy_ledger"]

log = logging.getLogger(__name__)


def _has_migrated_content(path: Path) -> bool:
    """``True`` only when *path* exists AND carries at least one byte.

    Bare ``exists()`` (issue athenaeum#1512) treats a stray ``touch``, a
    partially-written file from a crashed run, or an empty file some other
    process created as proof of a completed migration — permanently
    repointing every subsequent read/write away from a populated legacy
    ledger with no rows actually moved.
    ``is_file()`` (not ``exists()``) so a *directory* at the path, which
    ``stat().st_size`` reports as non-zero on most filesystems, is not
    mistaken for rows.
    """
    try:
        stamp = dir_view(path.parent).files.stamp(path.name)
    except (OSError, BackendError, local.LocalRefusal):
        return False
    return stamp is not None and stamp.size > 0


def _ledger_kind_for(path: Path) -> str:
    """The registered cache ledger kind whose file is named like *path*."""
    for name, registered in local.kinds().items():
        if (
            registered.anchor == "cache"
            and registered.shape == "file"
            and "ledger" in registered.apis
            and registered.relpath == path.name
        ):
            return name
    raise local.LocalRefusal(f"no registered ledger kind for {path.name!r}")


def migrate_legacy_ledger(
    legacy_path: Path, new_path: Path, *, open_store: Callable[[str], object]
) -> None:
    """One-time, concurrency-safe migration of *legacy_path*'s records into
    *new_path* (issue athenaeum#2469).

    Called from a ledger's own path resolver on every resolution, through
    :meth:`athenaeum.storage.facade.StorageFacade.migrate_legacy_ledger`, which
    passes the store opener as *open_store*. The common
    case — no legacy file, or a previous call already migrated and removed
    it — is a single :func:`_has_migrated_content` check (``is_file`` +
    ``stat``), which gates everything below it; this is a no-op whenever that
    check is ``False``.

    **Concurrency.** Two processes racing this function at the same instant
    must neither lose nor duplicate a record. The exclusivity primitive is
    ``os.rename`` within *legacy_path*'s own directory, which POSIX
    guarantees is atomic: at most one of two concurrent ``rename`` calls can
    see *legacy_path* still present, because whichever succeeds first removes
    it out from under the other. The loser's ``rename`` raises ``OSError``
    (typically ``FileNotFoundError``) and returns immediately, trusting the
    winner (or, if the winner crashed mid-migration, a future attempt once a
    legacy file reappears) to finish the merge. Each line of the claimed file
    is appended individually through
    :func:`athenaeum.storage.filestore.append_line_durable` — the same ``O_APPEND`` +
    ``fsync`` primitive every ledger writer already uses — so a
    record a live writer appends to *new_path* at the same moment interleaves
    safely instead of being lost or overwritten. The claimed file is removed
    only after every line has been appended.

    This function copies LINES, not records: it never parses JSON. A legacy
    file holding no parseable records — a non-empty file whose lines are not
    valid ledger rows, or a lone header/blank line — costs nothing extra and
    raises nothing; every reader of these ledgers already tolerates an
    unparseable line (see e.g.
    :func:`athenaeum.batch_state.read_reconcile_ledger`). A zero-byte file is
    excluded upfront by :func:`_has_migrated_content` and is left in place,
    untouched. For the same reason the read uses ``errors="replace"``: one
    corrupt byte must not strand the whole file in the knowledge root
    forever, which is precisely what this issue exists to prevent, and a
    replaced character is a line those readers already skip.

    **Failure paths** (raised as a bug prediction on PR athenaeum#2511).
    The claimed file is never left under a name nothing looks at again when
    that is avoidable: a read failure hands the claim BACK to *legacy_path*
    intact, so a later call retries it. A failure part-way through the
    append loop cannot be handed back — a retry would duplicate the lines
    already written — so the claim stays put, intact and named, and is
    logged loudly. Either way this function does not raise: it sits on the
    read path of every ledger access, so a migration that cannot finish
    degrades to "the cache dir is still the answer" rather than breaking
    the caller.
    """
    if not _has_migrated_content(legacy_path):
        return
    claim_path = legacy_path.with_name(legacy_path.name + ".migrating")
    # athenaeum#3865: the steps below run under the open store of the knowledge
    # root (the wiki root's parent), so they are gated and screened. Only reached
    # when a populated legacy file exists; the common no-op path above never opens
    # a store. Behaviour is unchanged, so no store is opened where opening one
    # would make this migration fail where it used to succeed: with no ambient
    # caller the store refuses every call, and a cache dir inside the knowledge
    # root cannot share it with an open store (a machine-local ledger may not
    # live inside a store location). There the steps run as they always did.
    knowledge_root = os.path.abspath(legacy_path.parent.parent)
    if current_caller() is not None and not os.path.abspath(new_path).startswith(
        knowledge_root + os.sep
    ):
        try:
            open_store(knowledge_root)
        except (OSError, BackendError, local.LocalRefusal, ValueError) as exc:
            log.warning(
                "could not open the store for the legacy ledger %s (%s: %s) — "
                "migrating without one",
                legacy_path,
                type(exc).__name__,
                exc,
            )
    files = dir_view(legacy_path.parent).files
    try:
        files.move(legacy_path.name, claim_path.name, overwrite=True)
    except (OSError, BackendError, local.LocalRefusal):
        # Lost the race to another process, or nothing left to claim.
        return
    try:
        claimed = files.read(claim_path.name)
        if claimed is None:
            raise FileNotFoundError(f"{claim_path} vanished after it was claimed")
        text = claimed.decode("utf-8", errors="replace")
    except (OSError, BackendError, local.LocalRefusal) as exc:
        # Nothing has been appended yet, so the claim can be handed back
        # intact and a later call will retry it. Renaming it back is what
        # keeps a transient read error from stranding the records under a
        # `.migrating` name no code path ever looks at again.
        log.warning(
            "could not read the claimed legacy ledger %s during migration "
            "(%s: %s) — returning it to %s for a later attempt",
            claim_path,
            type(exc).__name__,
            exc,
            legacy_path,
        )
        try:
            files.move(claim_path.name, legacy_path.name, overwrite=True)
        except (OSError, BackendError, local.LocalRefusal) as undo_exc:
            log.warning(
                "could not return the claimed legacy ledger %s to %s "
                "(%s: %s) — its records are intact at %s and need moving by hand",
                claim_path,
                legacy_path,
                type(undo_exc).__name__,
                undo_exc,
                claim_path,
            )
        return
    try:
        destination = local.ledger(_ledger_kind_for(new_path), cache_dir=new_path.parent)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            destination.append_line(line + "\n")
    except (OSError, local.LocalRefusal) as exc:
        # A partial append has already happened, so the claim CANNOT be
        # handed back — a retry would duplicate the lines already written.
        # Leave it where it is, intact and named, and say so loudly. This
        # resolver is on the read path of every ledger access, so it must
        # not raise: a migration that cannot finish degrades to "the new
        # path is still the answer", never to a broken caller.
        log.warning(
            "could not finish migrating %s into %s (%s: %s) — the remaining "
            "records are intact at %s; it is left in place rather than "
            "retried, because a retry would duplicate what was already "
            "appended",
            legacy_path,
            new_path,
            type(exc).__name__,
            exc,
            claim_path,
        )
        return
    try:
        files.delete(claim_path.name)
    except (OSError, BackendError, local.LocalRefusal) as exc:
        log.warning(
            "migrated %s into %s but could not remove the claimed legacy "
            "file %s (%s: %s)",
            legacy_path,
            new_path,
            claim_path,
            type(exc).__name__,
            exc,
        )
