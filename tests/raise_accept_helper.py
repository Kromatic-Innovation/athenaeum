# SPDX-License-Identifier: Apache-2.0
"""Test-only acceptance of a waiting raise.

Production no longer carries an accept path: nothing in the package called it
(athenaeum#3866). The supersede, retract and filing-check tests still need a
published, accepted copy to act on, so this module builds one the way the
removed acceptance did: exclusive create, commit with the ``Athenaeum-Raise``
line, ledger row, then the filing checks.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from pathlib import Path
from typing import Any

from athenaeum import raise_acceptance as ra
from athenaeum import storage
from athenaeum.models import asserter_identity_key, render_frontmatter, slugify
from athenaeum.raise_acceptance import (
    _RIGHTS_TO_RAISE,
    _STORAGE_ERRORS,
    DECISION_KIND_HELD,
    DECISION_KIND_RAISE,
    HELD,
    Outcome,
    RaiseAcceptRefused,
    _check_message,
    _file_held,
    _pages_at_uid,
    _payload_text,
    _record,
    _uid_state,
    commit_line,
    consume_raw_file,
)
from athenaeum.raise_acceptance_ledger import (
    DISPOSITION_ACCEPTED,
    DISPOSITION_HELD,
    Adjustment,
    disposition_of,
)
from athenaeum.raise_filing_checks import run_after_publish
from athenaeum.raise_messages import KIND_RAISE, Fallthrough, parse_message
from athenaeum.raise_projection import PROJECTED_KEYS, derived_uid, payload_hash
from athenaeum.raise_provenance import RAISED_FROM_VERSION, raise_source_ref
from athenaeum.store_access import StoreDeclaration, load_store_declaration
from athenaeum.store_decisions import (
    ANSWER_ACCEPT,
    answers_for,
    load_queue,
    resolve_decision,
)
from athenaeum.store_intake import intake_accepts
from athenaeum.store_rights import StaticDirectory

ACCEPTED = "accepted"


def _proposer_name(
    declaration: StoreDeclaration, proposer: dict[str, str]
) -> str | dict[str, str]:
    """How the copy names the proposer (operator ruling 1): a person if the
    store's access list names people, a group if it names groups."""
    identity = asserter_identity_key(dict(proposer))
    directory = StaticDirectory(declaration)
    group_name: str | None = None
    for role in declaration.roles:
        if not set(role.rights) & set(_RIGHTS_TO_RAISE):
            continue
        for member in role.members:
            if member.kind == "principal" and member.principal is not None:
                if identity and member.principal.key == identity:
                    return {"iss": proposer["iss"], "sub": proposer["sub"]}
            elif member.kind == "group" and member.group is not None:
                found = directory.members(member.group)
                if found is not None and identity in found and group_name is None:
                    group_name = member.group
    if group_name is not None:
        return f"group:{group_name}"
    return {"iss": proposer["iss"], "sub": proposer["sub"]}


def _create_exclusive(path: Path, text: str) -> None:
    """Create *path* and fail rather than replace an existing file."""
    try:
        storage.write_file(path, text.encode("utf-8"), expect=None, mode=0o644)
    except storage.ConflictError:
        raise FileExistsError(str(path)) from None


def _blob_id(repo: storage.Repository | None, path: Path) -> str:
    """The git blob id of the copy at *path*: the repository's, else git's own hash of its bytes."""
    if repo is not None:
        return repo.content_id(path)
    data = storage.read_file(path) or b""
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _find_decision(knowledge_root: Path, store_id: str, decision_id: str) -> dict:
    for rec in load_queue(knowledge_root, store_id):
        if rec.get("id") == decision_id:
            return rec
    raise RaiseAcceptRefused("no_decision", f"no decision {decision_id} in {store_id}'s queue")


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
    now: datetime | None = None,
) -> Outcome:
    """Accept the waiting raise named by *decision_id*, optionally adjusting
    ``type`` and ``tags``.

    Also answers a ``raise_held`` decision whose reason is ``uid_taken``: accept
    once the uid is free. While the uid is still taken, or a rule check still
    fails, :class:`RaiseAcceptRefused` is raised (reason ``uid_taken`` or the
    check's code), nothing is written and the decision stays pending.

    Raises :class:`RaiseAcceptRefused` (nothing written) when the decision is
    not a pending ``raise`` decision, or when the type and tags that would be
    filed are refused by the store's ``intake`` rules (reason
    ``store_refuses``). When a rule check no longer passes or the derived uid is
    taken, nothing is written: the message is held and a decision is raised.
    """
    rec = _find_decision(knowledge_root, target_store_id, decision_id)
    is_held_kind = rec.get("kind") == DECISION_KIND_HELD
    if (
        rec.get("kind") not in (DECISION_KIND_RAISE, DECISION_KIND_HELD)
        or rec.get("disposition") != "pending"
    ):
        raise RaiseAcceptRefused("not_pending", f"{decision_id} is not a pending raise decision")
    if is_held_kind and ANSWER_ACCEPT not in answers_for(rec):
        raise RaiseAcceptRefused(
            "not_acceptable",
            f"{decision_id} was held for a reason that only a rejection settles",
        )
    detail = rec.get("detail") or {}
    parsed = parse_message(detail.get("message"))
    if isinstance(parsed, Fallthrough) or parsed.kind != KIND_RAISE:
        raise RaiseAcceptRefused("unparseable", f"{decision_id} carries no parseable raise")
    msg = parsed
    location = str(detail.get("location", ""))
    assert msg.raise_id is not None and msg.seq is not None and msg.page is not None
    current = disposition_of(store, msg.message_id)
    if current is not None and current.disposition == DISPOSITION_ACCEPTED:
        raise RaiseAcceptRefused("already_accepted", f"{msg.message_id} is already accepted")

    declaration = load_store_declaration(target_root)
    uid = derived_uid(target_store_id, msg.raise_id)

    # The right is read at the time the compile role acts (§4.4).
    reason = _check_message(
        msg, target_store_id=target_store_id, declaration=declaration, store=store
    )
    if reason is None and _uid_state(target_root, uid, msg.raise_id) == "taken":
        reason = "uid_taken"
    if reason is not None and is_held_kind:
        # Already held and asked about: nothing new to record or raise.
        raise RaiseAcceptRefused(reason, f"{decision_id} cannot be accepted yet ({reason})")
    if reason is not None:
        row = _record(
            store, msg, target_store_id, location,
            disposition=DISPOSITION_HELD, reason=reason,
        )
        held = _file_held(
            knowledge_root, target_store_id, reason=reason, msg=msg,
            mounts=mounts, asserter=asserter, uid=uid, location=location,
            source=detail.get("source"),
        )
        resolve_decision(
            knowledge_root, store_id=target_store_id, decision_id=decision_id, disposition="held"
        )
        return Outcome(HELD, reason, held, row, uid)
    assert isinstance(declaration, StoreDeclaration)

    # The adjustment: only what differs from the payload is an adjustment.
    final_page = dict(msg.page)
    adjusted_type: str | None = None
    adjusted_tags: tuple[str, ...] | None = None
    if type is not None and type != final_page.get("type"):
        if not isinstance(type, str) or not type.strip():
            raise RaiseAcceptRefused("page_invalid", "an adjusted type must be a non-empty string")
        adjusted_type = type
        final_page["type"] = type
    if tags is not None and list(tags) != list(final_page.get("tags") or []):
        adjusted_tags = tuple(tags)
        final_page["tags"] = list(tags)
    adjustment = (
        Adjustment(type=adjusted_type, tags=adjusted_tags)
        if adjusted_type is not None or adjusted_tags is not None
        else None
    )
    verdict = intake_accepts(
        declaration, final_page.get("type"), tuple(final_page.get("tags") or ())
    )
    if not verdict.accepted:
        raise RaiseAcceptRefused(
            "store_refuses",
            "this store's intake rules refuse that type and tags "
            f"({verdict.reason}); adjust them to something the rules accept, or reject",
        )

    body = msg.body or ""
    copy_hash = payload_hash(_payload_text(final_page, body))
    raised_on = date.fromisoformat(msg.sent_at[:10])
    meta: dict[str, Any] = {"uid": uid}
    for key in PROJECTED_KEYS:
        if key in final_page:
            meta[key] = final_page[key]
    meta["sources"] = [raise_source_ref(msg.raise_id)]
    meta["raised_from"] = {
        "v": RAISED_FROM_VERSION,
        "raise_id": msg.raise_id,
        "origin": msg.origin,
        "proposer": _proposer_name(declaration, msg.proposer),
        "via": msg.via,
        "content_hash": copy_hash,
        "raised_on": raised_on,
        "seq": msg.seq,
        "watch": "active",
    }
    text = render_frontmatter(meta) + body

    existing = _pages_at_uid(Path(target_root), uid)
    repo = storage.repository(Path(target_root))
    commit: str | None = None
    if existing:
        # A copy of this very raise is already there (a crash after the commit,
        # before the ledger row): record it, write nothing.
        path = existing[0]
    else:
        slug = slugify(str(final_page["name"]))
        path = Path(target_root) / (f"{uid}-{slug}.md" if slug else f"{uid}.md")
        try:
            _create_exclusive(path, text)
        except FileExistsError:
            # Lost a race to another writer of the same path: never overwrite.
            if is_held_kind:
                raise RaiseAcceptRefused(
                    "uid_taken", f"{decision_id} cannot be accepted yet (uid_taken)"
                ) from None
            row = _record(
                store, msg, target_store_id, location,
                disposition=DISPOSITION_HELD, reason="uid_taken",
            )
            held = _file_held(
                knowledge_root, target_store_id, reason="uid_taken", msg=msg,
                mounts=mounts, asserter=asserter, uid=uid, location=location,
                source=detail.get("source"),
            )
            return Outcome(HELD, "uid_taken", held, row, uid)
        try:
            if repo is not None:
                commit = repo.commit_paths(
                    [path],
                    f"Accept a raised page ({uid})\n\n{commit_line(msg.raise_id, msg.seq)}\n",
                )
        except (storage.HistoryError, *_STORAGE_ERRORS):
            storage.remove_file(path)  # we created it a moment ago; no half-accept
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
        now=now,
    )
    resolve_decision(
        knowledge_root, store_id=target_store_id, decision_id=decision_id, disposition="accepted"
    )
    # §6.2: a raw intake file goes once every message in it has its final disposition.
    if detail.get("source"):
        consume_raw_file(detail["source"], store)
    # The copy is published and its acceptance recorded; only now do the filing
    # checks run (S21). They never change this outcome.
    filing = run_after_publish(
        knowledge_root,
        target_store_id=target_store_id,
        target_root=Path(target_root),
        copy_path=path,
        commit=commit or (repo.head() if repo is not None else None),
        raise_id=msg.raise_id,
        created=True,  # also after a crash: the copy found at the uid is this raise's
        mounts=mounts,
        asserter=asserter,
    )
    return Outcome(ACCEPTED, None, rec, row, uid, commit, filing)
