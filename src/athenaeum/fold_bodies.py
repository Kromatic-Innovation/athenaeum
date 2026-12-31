# SPDX-License-Identifier: Apache-2.0
"""Where a folded page's body goes: the shared undo area (athenaeum#3619, epic athenaeum#3582).

A fold (:func:`athenaeum.merge_resolution._apply_fold_into_existing`) tombstones each
folded-away source page. The tombstone is a redirect: ``status: folded`` and
``folded_into`` are metadata a correct recall result depends on. The page's *body* is
content, so it does not stay in the wiki tree. Before the stub is written, the whole
page goes to the shared undo area (:func:`athenaeum.storage.undo.put_undo`), and the
stub records the entry id under :data:`FOLD_BODY_UNDO_FIELD`. ``athenaeum decisions
unfold`` reads the entry back within the window. After the window the entry is purged
and the body is recovered through the storage medium (``git log`` for a git store, the
service's version history for a synced folder). A plain directory has none.

Policy: ``docs/design/undo-window.md`` ("What counts as an undo copy"). Nothing here asks
whether the store is git: the copy is written first, on every medium, and when it cannot
be written the caller must leave the page's body where it is.

Layering: records tier. Imports the storage seam and :mod:`athenaeum.config` only, so
:mod:`athenaeum.merge_resolution` (the fold writer) and :mod:`athenaeum.unfold` (the undo)
share one definition.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum.config import resolve_undo_window_days
from athenaeum.storage import (
    HeldPublicWrite,
    UndoError,
    load_config,
    open_facade,
    put_undo,
    put_undo_for_path,
    read_undo,
    restore_undo,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

__all__ = [
    "FOLD_BODY_MIGRATED_FIELD",
    "FOLD_BODY_UNDO_FIELD",
    "FoldBodyAgedOut",
    "FoldBodyUndoError",
    "check_restorable",
    "is_body_stripped",
    "restore_page",
    "stash_page",
    "stub_meta",
    "window_days",
]

#: Stub frontmatter key holding the undo-area entry id of the page's pre-stub bytes.
FOLD_BODY_UNDO_FIELD = "fold_body_undo"

#: Stub frontmatter key stamped by ``athenaeum fold-migrate`` on a stub it stripped, so its
#: ``--restore`` mode finds exactly the pages the migration changed (a stub a new fold wrote
#: carries only :data:`FOLD_BODY_UNDO_FIELD`).
FOLD_BODY_MIGRATED_FIELD = "fold_body_migrated"


class FoldBodyUndoError(Exception):
    """The undo copy could not be written. The caller must keep the body in place."""


class FoldBodyAgedOut(Exception):
    """The undo entry is gone (older than the window, or never written)."""


def window_days(store: StorageFacade) -> int:
    """The shared undo window in days, as configured for *store*."""
    try:
        return resolve_undo_window_days(load_config(store.directory()))
    except Exception:  # noqa: BLE001 - a broken config must not hide the window from a message
        return resolve_undo_window_days(None)


def _open(store: StorageFacade, cache_dir: Path | None) -> Any:
    root = store.directory()
    return open_facade(load_config(root), root, cache_dir=cache_dir)


def stash_page(
    store: StorageFacade,
    page_path: Path,
    cache_dir: Path | None,
    *,
    namespace: str = "pages",
) -> str:
    """Copy the page at *page_path* into the undo area and return the entry id.

    *namespace* is the store namespace of a file directly under the wiki: ``"pages"``, or
    ``"queue"`` for the merge-archive sidecar (athenaeum#3919).

    Raises :class:`FoldBodyUndoError` for any failure (an unmapped path, an unreadable
    page, an area that cannot be written): the caller then leaves the body in the tree.
    """
    try:
        opened = _open(store, cache_dir)
        # A page of the wiki is named by its place under it, which the store accepts
        # directly; a path outside the wiki is mapped by the undo area, which refuses
        # one no namespace owns (athenaeum#3919).
        absolute = Path(page_path).absolute()
        if absolute.parent == store.directory() / "wiki":
            ref = getattr(opened, namespace).ref(absolute.name)
            return put_undo(opened, ref, cache_dir=cache_dir)
        return put_undo_for_path(opened, absolute, cache_dir=cache_dir, refuse_outside=True)
    except Exception as exc:
        raise FoldBodyUndoError(
            f"could not write the undo copy of {Path(page_path).name} "
            f"({type(exc).__name__}: {exc}); its body was left in place"
        ) from exc


def _aged_out(store: StorageFacade, exc: UndoError) -> FoldBodyAgedOut:
    days = window_days(store)
    return FoldBodyAgedOut(
        f"the body of this folded page is no longer in the undo area ({exc}). "
        f"The undo window is {days} day(s) (librarian.undo_window_days); after it, "
        "recover the body through your storage medium: `git log` and `git checkout` "
        "for a git store, the service's version history for a synced folder. "
        "Nothing was changed."
    )


def check_restorable(store: StorageFacade, undo_id: str, cache_dir: Path | None) -> None:
    """Raise :class:`FoldBodyAgedOut` when :func:`restore_page` would; writes nothing."""
    try:
        read_undo(undo_id, cache_dir=cache_dir)
    except UndoError as exc:
        raise _aged_out(store, exc) from exc


def restore_page(
    store: StorageFacade,
    undo_id: str,
    cache_dir: Path | None,
) -> None:
    """Write undo entry *undo_id* back over the page it was taken from.

    Raises :class:`FoldBodyAgedOut` when the entry is gone, with the window and the way to
    recover through the storage medium in the message. Raises
    :class:`~athenaeum.storage.HeldPublicWrite` when the page is gone or changed and the copy
    would bring a value back to it that nobody has cleared; the message says what the owner
    can do.
    """
    opened = _open(store, cache_dir)
    try:
        restore_undo(opened, undo_id, cache_dir=cache_dir)
    except UndoError as exc:
        raise _aged_out(store, exc) from exc
    except HeldPublicWrite as exc:
        raise HeldPublicWrite(
            exc.page,
            exc.held,
            "The undo copy has the value and is kept until it ages out. To restore the page as it "
            "was, list the value in wiki/_pii-allowlist.yml and restore again; that lets it stand "
            "on every page. If it is private, write the page anew without it",
        ) from exc


def stub_meta(meta: Mapping[str, object], undo_id: str) -> dict[str, object]:
    """*meta* (a stamped tombstone) with the undo entry id recorded."""
    stamped = dict(meta)
    stamped[FOLD_BODY_UNDO_FIELD] = undo_id
    return stamped


def is_body_stripped(meta: Mapping[str, object] | None, body: str) -> bool:
    """Whether a tombstone is a stub: it names an undo entry and holds no body."""
    if not meta:
        return False
    undo_id = meta.get(FOLD_BODY_UNDO_FIELD)
    return isinstance(undo_id, str) and bool(undo_id) and not body.strip()
