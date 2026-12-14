# SPDX-License-Identifier: Apache-2.0
"""A decision queue per store, and the join that lists them (athenaeum#2934).

Layering: L2 (imports :mod:`athenaeum.store_access`, :mod:`athenaeum.store_rights`,
L2, and :mod:`athenaeum.storage`, :mod:`athenaeum.models`, :mod:`athenaeum.storage.filestore`,
L1 and below).

Design: ``docs/design/federation-store-access.md`` §7 (the compile role and the
decision queue), §12 slice S7.

* **A decision belongs to exactly one store**, the store whose page it would
  change. :func:`file_decision` appends it to that store's own queue file
  (``_store_decisions/<store_id>.jsonl`` under the knowledge root, local state:
  nothing here is committed to, or shared through, a store). The queues are
  separate files, so reading one never reads another.
* **An item quotes only its owning store's pages.** Every page handed to
  :func:`file_decision` is a :class:`PageQuote` carrying its own ``store_id``.
  Those of the owning store are quoted (uid, title, gist, path relative to the
  store root). Every other is reduced, at write time, to ``{store_id, uid}``:
  no text, no title, no path. The reduction is in the writer, so no caller can
  forget it.
* **Other stores' pages are filled in on display** (:func:`render_item`), from
  the viewer's own mounts and only when the viewer holds ``read`` there. A page
  the viewer cannot read is shown only as an unreadable page.
* **Only an install that holds compile files a decision** about a store's
  pages (a store with a declaration; an install whose rights resolve to anything
  less is refused).
* **One listing.** :func:`collect_store_decisions` returns the items of every
  mounted store on which the owner holds ``answer``. A store on which the owner
  does not hold it contributes nothing. :mod:`athenaeum.decisions` joins this
  with the personal store's queue; the personal queue keeps its own existing
  files and is labelled :data:`PERSONAL_STORE_ID`.

Single compiling install only. Answering from a second install (the bench) is
access S9 and is not built here.
"""

from __future__ import annotations

import contextlib
import gc
import json
import logging
import re
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.models import parse_frontmatter
from athenaeum.storage import available_adapters
from athenaeum.store_access import StoreDeclaration, is_store_id, load_store_declaration
from athenaeum.store_rights import resolve_rights

__all__ = [
    "PERSONAL_STORE_ID",
    "QUEUE_DIRNAME",
    "ITEM_TYPE",
    "ANSWER_ACCEPT",
    "ANSWER_REJECT",
    "answers_for",
    "PageQuote",
    "PageRef",
    "StoreDecisionRefused",
    "open_store_scope",
    "resolve_mounts",
    "queue_path",
    "file_decision",
    "load_queue",
    "resolve_decision",
    "render_item",
    "collect_store_decisions",
]

log = logging.getLogger(__name__)

#: The ``store_id`` the listing gives items of the personal store (the default
#: wiki and its existing queue files). It is not ``st_``-shaped, so it can never
#: collide with a declared store.
PERSONAL_STORE_ID = "personal"

#: Directory under the knowledge root holding one queue file per store.
QUEUE_DIRNAME = "_store_decisions"

#: ``type`` of an item built from a per-store queue record.
ITEM_TYPE = "store-decision"

#: A uid is a filename stem prefix; refuse anything that could widen a glob or
#: leave the store root.
_UID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_.\-]*$")

_GIST_LIMIT = 160

#: The answers a person can give a decision of a kind that is settled by
#: accepting or rejecting a waiting message (athenaeum#3002).
ANSWER_ACCEPT = "accept"
ANSWER_REJECT = "reject"

#: ``held`` reason of a ``raise_held`` decision that may also be answered accept
#: (once the derived uid is free). Every other held reason can only be rejected.
_ACCEPTABLE_HELD_REASON = "uid_taken"


def answers_for(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The answers a person may give *record*, or ``()`` for a kind with none here.

    A ``raise`` decision is answered accept or reject. A ``raise_held`` decision
    is answered reject, or accept when its reason is ``uid_taken`` (the accept
    goes through only once the uid is free). The kind names are those of
    :mod:`athenaeum.raise_acceptance`, which does the answering.
    """
    kind = record.get("kind")
    if kind == "raise":
        return (ANSWER_ACCEPT, ANSWER_REJECT)
    if kind == "raise_held":
        detail = record.get("detail") or {}
        if detail.get("reason") == _ACCEPTABLE_HELD_REASON:
            return (ANSWER_ACCEPT, ANSWER_REJECT)
        return (ANSWER_REJECT,)
    return ()


class StoreDecisionRefused(ValueError):
    """A decision could not be filed with the store it names."""


@dataclass(frozen=True)
class PageQuote:
    """A page a decision involves, with the text that may be quoted.

    ``store_id`` is the store the page lives in. The text is quoted only when
    that is the decision's owning store.
    """

    store_id: str
    uid: str
    title: str = ""
    gist: str = ""
    path: str = ""


@dataclass(frozen=True)
class PageRef:
    """A page of another store, by ``store_id`` and uid alone."""

    store_id: str
    uid: str


def _check_uid(uid: str) -> str:
    if not isinstance(uid, str) or not _UID_RE.match(uid):
        raise StoreDecisionRefused(f"not a usable page uid: {uid!r}")
    return uid


def _one_line(text: str) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _GIST_LIMIT else flat[: _GIST_LIMIT - 1].rstrip() + "…"


def _relative(path: str) -> str:
    """A path as stored: never absolute, never climbing."""
    if not path:
        return ""
    p = Path(path)
    if p.is_absolute() or ".." in p.parts:
        return ""
    return p.as_posix()


# -- mounts -----------------------------------------------------------------


def resolve_mounts(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> dict[str, Path]:
    """The stores this install holds: ``store_id`` to the root of the surface.

    A surface counts when its root is a directory carrying a declaration that
    validated. Where two surfaces declare the same ``store_id`` the first by
    surface name wins, so the answer does not depend on iteration order. A bad
    storage config yields no mounts rather than raising: this runs on a read.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    mounts: dict[str, Path] = {}
    try:
        adapters = available_adapters(config)
    except Exception as exc:  # noqa: BLE001 - a read must not fail on config
        log.warning("store decisions: storage config unusable (%s)", type(exc).__name__)
        return mounts
    for name in sorted(adapters):
        root = adapters[name].resolve_root(knowledge_dir)
        if not storage.dir_view(root).present():
            continue
        declaration = load_store_declaration(root)
        if isinstance(declaration, StoreDeclaration):
            mounts.setdefault(declaration.store_id, root)
    return mounts


def _rights(
    store_id: str,
    mounts: Mapping[str, Path],
    asserter: Mapping[str, object] | None,
) -> frozenset[str]:
    """What the owner holds on a mounted store; empty when it is not mounted."""
    root = mounts.get(store_id)
    if root is None:
        return frozenset()
    declaration = load_store_declaration(root)
    if not isinstance(declaration, StoreDeclaration):
        return frozenset({"read"})  # an invalid declaration resolves as a reader
    return resolve_rights(declaration, asserter)


# -- the per-store queue ----------------------------------------------------


def queue_path(
    store: storage.StoreArg, store_id: str, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> Path:
    """The queue file of one store. Refuses a value that is not a store id."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not is_store_id(store_id):
        raise StoreDecisionRefused(f"not a store id: {store_id!r}")
    return Path(knowledge_dir) / QUEUE_DIRNAME / f"{store_id}.jsonl"


def _queue_name(store_id: str) -> str:
    """The queue file's name under the knowledge root (what :func:`queue_path` joins)."""
    return f"{QUEUE_DIRNAME}/{store_id}.jsonl"


def load_queue(
    store: storage.StoreArg, store_id: str, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> list[dict]:
    """Every record of one store's queue (``[]`` when it has none).

    Reads that one file and no other. A line that does not parse is skipped.
    A resolution line (written by :func:`resolve_decision`) is folded into the
    record it names: that record's ``disposition`` becomes the resolution's.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    queue_path(knowledge_dir, store_id)  # refuses a value that is not a store id
    raw = storage.dir_view(knowledge_dir).files.read(_queue_name(store_id))
    if raw is None:
        return []
    records: list[dict] = []
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    resolved = {r["resolves"]: r["disposition"] for r in records if "resolves" in r}
    return [
        {**r, "disposition": resolved.get(r.get("id"), r.get("disposition"))}
        for r in records
        if "resolves" not in r
    ]


@contextlib.contextmanager
def open_store_scope(
    store: storage.StoreArg,
    config: dict[str, Any] | None = None,
    *,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> Iterator[None]:
    """Hold an open store on *knowledge_root* for the writes made inside the block.

    The queue, review and sync writes are gated and screened by the store that owns
    them (athenaeum#3864). The facade is private to the block and dropped when it ends:
    a live facade gates every repository operation that touches its locations, and the
    sync's own commits must stay gated exactly as before, not by a handle left open.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    facade = storage.open_facade(
        config if config is not None else storage.load_config(knowledge_dir),
        knowledge_dir,
    )
    try:
        yield
    finally:
        del facade
        gc.collect()


def resolve_decision(
    store: storage.StoreArg | None = None,
    *,
    store_id: str,
    decision_id: str,
    disposition: str,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> None:
    """Mark one decision of *store_id* settled, by appending a resolution line.

    The queue is never rewritten (:func:`file_decision`), so a settled decision
    is a second line that :func:`load_queue` folds into the first. A settled
    decision is no longer listed as pending.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if not disposition or disposition == "pending":
        raise StoreDecisionRefused("a resolution needs a disposition other than pending")
    line = json.dumps({"resolves": decision_id, "disposition": disposition}, sort_keys=True)
    queue_path(knowledge_dir, store_id)  # refuses a value that is not a store id
    storage.dir_view(knowledge_dir).files.append(
        _queue_name(store_id), (line + "\n").encode("utf-8")
    )


def file_decision(
    store: storage.StoreArg | None = None,
    *,
    store_id: str,
    question: str,
    pages: Iterable[PageQuote | PageRef] = (),
    kind: str = "question",
    mounts: Mapping[str, Path] | None = None,
    asserter: Mapping[str, object] | None = None,
    created_at: str | None = None,
    detail: Mapping[str, Any] | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> dict:
    """File one decision with the store whose page it would change.

    Pages of *store_id* are quoted; a page of any other store is stored as its
    ``store_id`` and uid only. A :class:`PageRef` may name only another store.

    When *mounts* is given the store must be mounted and the owner (*asserter*)
    must hold ``compile`` on it: only a compiling install raises decisions about
    a store's pages. *detail* is an optional JSON-able mapping kept on the record
    for the kind's own use (a ``raise`` decision keeps its waiting message there).
    Returns the stored record.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    if mounts is not None and "compile" not in _rights(store_id, mounts, asserter):
        raise StoreDecisionRefused(
            f"this install does not hold compile on {store_id}; it raises no decision about it"
        )
    queue_path(knowledge_dir, store_id)
    quoted: list[dict[str, str]] = []
    others: list[dict[str, str]] = []
    seen_other: set[tuple[str, str]] = set()
    for page in pages:
        uid = _check_uid(page.uid)
        if not is_store_id(page.store_id):
            raise StoreDecisionRefused(f"not a store id: {page.store_id!r}")
        if page.store_id == store_id:
            if isinstance(page, PageRef):
                raise StoreDecisionRefused(
                    "a PageRef names a page of another store; quote the owning store's page"
                )
            quoted.append(
                {
                    "uid": uid,
                    "title": _one_line(page.title),
                    "gist": _one_line(page.gist),
                    "path": _relative(page.path),
                }
            )
        elif (page.store_id, uid) not in seen_other:
            seen_other.add((page.store_id, uid))
            others.append({"store_id": page.store_id, "uid": uid})
    record: dict[str, Any] = {
        "id": f"{store_id}-{uuid.uuid4().hex[:8]}",
        "store_id": store_id,
        "kind": str(kind),
        "question": str(question),
        "created_at": created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "disposition": "pending",
        "pages": quoted,
        "other_pages": others,
    }
    if detail is not None:
        record["detail"] = dict(detail)
    # One O_APPEND write per record (review on PR athenaeum#2980): concurrent
    # filers never overwrite each other, and a torn trailing line is skipped by
    # :func:`load_queue`.
    storage.dir_view(knowledge_dir).files.append(
        _queue_name(store_id), (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    )
    return record


# -- display ----------------------------------------------------------------


def _find_page(store: storage.StoreArg, uid: str) -> str | None:
    """The name (under *root*) of the page whose filename is ``<uid>.md`` or ``<uid>-<slug>.md``."""
    root = storage.legacy_path(storage.merge_legacy(store, kind="wiki_root"), "wiki_root")
    try:
        names = sorted(
            (m.key.name for m in storage.dir_view(root).pages.list(hidden=True)),
            key=lambda n: Path(n).parts,
        )
    except (OSError, storage.BackendKeyError, storage.local.LocalRefusal):
        return None
    for name in names:
        hit = Path(name)
        if not hit.name.startswith(uid) or "_store" in hit.parts:
            continue
        if hit.stem == uid or hit.stem.startswith(uid + "-"):
            return name
    return None


def _fill(store: storage.StoreArg, uid: str) -> dict[str, str] | None:
    root = storage.legacy_path(storage.merge_legacy(store, kind="wiki_root"), "wiki_root")
    page = _find_page(root, uid)
    if page is None:
        return None
    try:
        raw = storage.dir_view(root).pages.read(page)
        if raw is None:
            return None
        meta, body = parse_frontmatter(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, storage.local.LocalRefusal):
        return None
    title = str(meta.get("name") or "") if isinstance(meta, dict) else ""
    gist = str(meta.get("description") or "") if isinstance(meta, dict) else ""
    if not gist:
        gist = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    return {"title": _one_line(title or Path(page).stem), "gist": _one_line(gist)}


def render_item(
    record: Mapping[str, Any],
    mounts: Mapping[str, Path],
    asserter: Mapping[str, object] | None,
) -> dict:
    """The listing item for one stored record, as the viewer is entitled to see it.

    Each other-store page is filled in from the viewer's own mount of that store
    when the viewer holds ``read`` there. Otherwise it is reported as
    ``readable: False`` with its ``store_id`` and uid and nothing else.
    """
    shown: list[dict[str, Any]] = []
    for ref in record.get("other_pages", []):
        entry: dict[str, Any] = {"store_id": ref["store_id"], "uid": ref["uid"], "readable": False}
        if "read" in _rights(ref["store_id"], mounts, asserter):
            filled = _fill(mounts[ref["store_id"]], ref["uid"])
            if filled is not None:
                entry.update(filled)
                entry["readable"] = True
        shown.append(entry)
    payload: dict[str, Any] = {
        "kind": record.get("kind", "question"),
        "pages": [dict(p) for p in record.get("pages", [])],
        "other_pages": shown,
    }
    if "detail" in record:
        payload["detail"] = record["detail"]
    answers = answers_for(record)
    if answers:
        payload["answers"] = list(answers)
    return {
        "type": ITEM_TYPE,
        "id": record["id"],
        "store_id": record["store_id"],
        "created_at": record.get("created_at"),
        "summary": record.get("question", ""),
        "confidence": None,
        "payload": payload,
    }


def collect_store_decisions(
    store: storage.StoreArg,
    config: dict[str, Any] | None,
    asserter: Mapping[str, object] | None,
    *,
    mounts: Mapping[str, Path] | None = None,
    knowledge_root: storage.LegacyKnowledgeRoot = None,
) -> list[dict]:
    """Pending items of every mounted store on which the owner holds ``answer``.

    A store without that right is not even read: its queue file is never opened.
    """
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    held = dict(mounts) if mounts is not None else resolve_mounts(knowledge_dir, config)
    items: list[dict] = []
    for store_id in sorted(held):
        if "answer" not in _rights(store_id, held, asserter):
            continue
        for rec in load_queue(knowledge_dir, store_id):
            if rec.get("disposition") == "pending" and rec.get("store_id") == store_id:
                items.append(render_item(rec, held, asserter))
    return items


def stores_with_queue(
    store: storage.StoreArg | None = None, *, knowledge_root: storage.LegacyKnowledgeRoot = None
) -> Sequence[str]:
    """Store ids that have a queue file (for diagnostics and tests)."""
    knowledge_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="knowledge_root", knowledge_root=knowledge_root),
        "knowledge_root",
    )
    found = storage.dir_view(knowledge_dir).files.list(
        f"{QUEUE_DIRNAME}/", recursive=False, pattern="st_*.jsonl"
    )
    return sorted(Path(m.key.name).stem for m in found)
