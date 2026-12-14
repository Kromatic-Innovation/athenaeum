# SPDX-License-Identifier: Apache-2.0
"""Test-only setup: the state an accepted raise leaves behind.

Production has no accept path: nothing in the package called one
(athenaeum#3866). The supersede, retract and filing-check tests still need a
published, accepted copy to act on, so :func:`accept_raise` builds it: the copy at
the derived uid, committed with the ``Athenaeum-Raise`` line, the ``accepted``
ledger row, the decision resolved, then the filing checks.
"""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from typing import Any

from athenaeum import raise_acceptance as ra
from athenaeum import storage
from athenaeum.models import render_frontmatter, slugify
from athenaeum.raise_acceptance import (
    _STORAGE_ERRORS,
    DECISION_KIND_RAISE,
    Outcome,
    _pages_at_uid,
    _payload_text,
    commit_line,
)
from athenaeum.raise_acceptance_ledger import DISPOSITION_ACCEPTED, Adjustment
from athenaeum.raise_filing_checks import run_after_publish
from athenaeum.raise_messages import KIND_RAISE, RaiseMessage, parse_message
from athenaeum.raise_projection import PROJECTED_KEYS, derived_uid, payload_hash
from athenaeum.raise_provenance import RAISED_FROM_VERSION, raise_source_ref
from athenaeum.store_decisions import load_queue, resolve_decision

ACCEPTED = "accepted"


def _blob_id(repo: storage.Repository | None, path: Path) -> str:
    """The git blob id of the copy at *path*: the repository's, else git's own hash of its bytes."""
    if repo is not None:
        return repo.content_id(path)
    data = storage.read_file(path) or b""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def accept_raise(
    knowledge_root: Path,
    *,
    target_store_id: str,
    target_root: Path,
    store: Any,
    decision_id: str,
    type: str | None = None,
    tags: list[str] | None = None,
    mounts: Any = None,
    asserter: Any = None,
) -> Outcome:
    """Accept the pending ``raise`` decision *decision_id*; ``type`` and ``tags`` adjust it.

    A copy of this raise already at the uid (a crash after the commit, before the
    ledger row) is recorded, not rewritten.
    """
    (rec,) = [r for r in load_queue(knowledge_root, target_store_id) if r["id"] == decision_id]
    assert rec["kind"] == DECISION_KIND_RAISE and rec["disposition"] == "pending"
    detail = rec["detail"]
    msg = parse_message(detail["message"])
    assert isinstance(msg, RaiseMessage) and msg.kind == KIND_RAISE and msg.page is not None
    assert msg.raise_id is not None and msg.seq is not None
    location = str(detail.get("location", ""))
    uid = derived_uid(target_store_id, msg.raise_id)

    final_page = dict(msg.page)
    adjusted_type = type if type is not None and type != final_page.get("type") else None
    adjusted_tags = (
        tuple(tags)
        if tags is not None and list(tags) != list(final_page.get("tags") or [])
        else None
    )
    if adjusted_type is not None:
        final_page["type"] = adjusted_type
    if adjusted_tags is not None:
        final_page["tags"] = list(adjusted_tags)
    adjustment = (
        Adjustment(type=adjusted_type, tags=adjusted_tags)
        if adjusted_type is not None or adjusted_tags is not None
        else None
    )

    body = msg.body or ""
    meta: dict[str, Any] = {"uid": uid}
    for key in PROJECTED_KEYS:
        if key in final_page:
            meta[key] = final_page[key]
    meta["sources"] = [raise_source_ref(msg.raise_id)]
    meta["raised_from"] = {
        "v": RAISED_FROM_VERSION,
        "raise_id": msg.raise_id,
        "origin": msg.origin,
        "proposer": {"iss": msg.proposer["iss"], "sub": msg.proposer["sub"]},
        "via": msg.via,
        "content_hash": payload_hash(_payload_text(final_page, body)),
        "raised_on": date.fromisoformat(msg.sent_at[:10]),
        "seq": msg.seq,
        "watch": "active",
    }

    existing = _pages_at_uid(Path(target_root), uid)
    repo = storage.repository(Path(target_root))
    commit: str | None = None
    if existing:
        path = existing[0]
    else:
        slug = slugify(str(final_page["name"]))
        path = Path(target_root) / (f"{uid}-{slug}.md" if slug else f"{uid}.md")
        storage.write_file(
            path, (render_frontmatter(meta) + body).encode("utf-8"), expect=None, mode=0o644
        )
        try:
            if repo is not None:
                commit = repo.commit_paths(
                    [path],
                    f"Accept a raised page ({uid})\n\n{commit_line(msg.raise_id, msg.seq)}\n",
                )
        except (storage.HistoryError, *_STORAGE_ERRORS):
            storage.remove_file(path)  # no half-accept
            raise
    row = ra.record_acceptance(
        store,
        disposition=DISPOSITION_ACCEPTED,
        kind=KIND_RAISE,
        raise_id=msg.raise_id,
        message_id=msg.message_id,
        seq=msg.seq,
        origin=msg.origin,
        target=target_store_id,
        proposer=msg.proposer,
        location=location,
        payload_hash=msg.content_hash,
        adjustment=adjustment,
        blob_id=_blob_id(repo, path),
    )
    resolve_decision(
        knowledge_root, store_id=target_store_id, decision_id=decision_id, disposition="accepted"
    )
    filing = run_after_publish(
        knowledge_root,
        target_store_id=target_store_id,
        target_root=Path(target_root),
        copy_path=path,
        commit=commit or (repo.head() if repo is not None else None),
        raise_id=msg.raise_id,
        created=True,
        mounts=mounts,
        asserter=asserter,
    )
    return Outcome(ACCEPTED, None, rec, row, uid, commit, filing)
