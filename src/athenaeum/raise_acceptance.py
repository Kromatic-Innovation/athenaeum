# SPDX-License-Identifier: Apache-2.0
"""File a raised page for acceptance, asking every time (athenaeum#2939).

``docs/design/federation-raise-retract.md`` §4.4 (acceptance), §5.1 (what the
copy carries), §14 slice S7a. A raise is a ``raise`` message waiting in the
target store's raw intake. This module is what the target's compile role does
with it first:

:func:`submit_raise` runs the **rule checks** before anyone is asked (the
message parses, its ``target`` is this store, the proposer holds propose or
compile in the target's declaration now, the payload has no link, ``related``
row or ``parent``, the page has ``type`` and ``name``, the ``content_hash``
matches, the ``raise_id`` is not rejected), then the store's ``intake`` rules
on the payload's type and tags. A message that fails is recorded in the
acceptance ledger with its reason code (``held``) and, unless it is a
duplicate, raised as a decision. A message that passes is recorded ``held``
and becomes a ``raise`` decision in the store's own queue, showing the
payload. In this slice every raise that passes becomes a decision; accepting
without asking is raise S8.

**A page is never overwritten.** When the derived uid is already taken by a
page with a different ``raise_id``, or none, nothing is written: the raise is
held and a decision is raised. When the page at the uid already carries this
``raise_id`` the message is a duplicate (one ``raise_id`` gives one uid and so
one page, however often it is delivered).

**The compiling member's own relevance policy is never applied** to a waiting
message (athenaeum#2625 §4.5). Only the store's declared ``intake`` rules are
(:func:`athenaeum.store_intake.intake_accepts`); nothing here reads a relevance
policy.

**No precedence.** Nothing here ranks a raised copy against any other source;
no code may rely on it winning or losing a conflict (§5.1).

**Drops and holds (S7b, athenaeum#3002).** A later message for a ``raise_id``
the ledger records as ``rejected``, whatever its ``seq`` or kind, is **dropped by
rule**: recorded ``rejected`` with reason ``already_rejected`` and no decision
raised. A raise that is merely *held* is not rejected, so its later messages are
processed. A ``raise_held``
decision names the uid, the reason and the waiting message. Each message ends
in exactly one recorded disposition.

Out of scope here: the ``raise:`` declaration block and acceptance without
asking (S8).

The *store* a function takes is the install's own store (``storage.facade_for`` of
its knowledge root), whose ``ledgers`` namespace holds the acceptance ledger
(athenaeum#3660). It is not the target store at *target_root*.

Layering: L3 (service). Imports :mod:`athenaeum.raise_acceptance_ledger` (L3),
:mod:`athenaeum.store_decisions`, :mod:`athenaeum.store_intake`,
:mod:`athenaeum.store_rights`, :mod:`athenaeum.store_access`,
:mod:`athenaeum.raise_messages`, :mod:`athenaeum.raise_projection`,
:mod:`athenaeum.raise_provenance` (L2), :mod:`athenaeum.raise_filing_checks`
(L3), :mod:`athenaeum.models` and :mod:`athenaeum.storage.filestore` (L1).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.models import (
    parse_frontmatter,
)
from athenaeum.raise_acceptance_ledger import (
    DISPOSITION_HELD,
    DISPOSITION_REJECTED,
    AcceptanceRow,
    disposition_of,
    is_rejected,
    record_acceptance,
)
from athenaeum.raise_filing_checks import RaiseFilingResult
from athenaeum.raise_messages import (
    KIND_RAISE,
    Fallthrough,
    RaiseMessage,
    parse_message,
    render_message,
)
from athenaeum.raise_projection import (
    Projection,
    derived_uid,
    has_link,
    payload_hash,
    render,
)
from athenaeum.raise_provenance import (
    RaisedFromError,
    parse_raised_from,
)
from athenaeum.store_access import (
    StoreDeclaration,
    StoreDeclarationInvalid,
    load_store_declaration,
)
from athenaeum.store_decisions import (
    file_decision,
)
from athenaeum.store_intake import intake_accepts
from athenaeum.store_rights import resolve_rights

__all__ = [
    "DECISION_KIND_RAISE",
    "DECISION_KIND_HELD",
    "COMMIT_LINE_KEY",
    "Outcome",
    "RaiseAcceptRefused",
    "commit_line",
    "run_checks",
    "submit_raise",
]

#: The decision kind a raise that passed the checks is shown under.
DECISION_KIND_RAISE = "raise"
#: The decision kind for a message that failed a check, or whose derived uid is
#: taken. It names the uid, the reason and the waiting message (raise S7b).
DECISION_KIND_HELD = "raise_held"

#: The commit trailer key (§4.4).
COMMIT_LINE_KEY = "Athenaeum-Raise"

#: Outcome statuses.
ASKED = "asked"
HELD = "held"
DUPLICATE = "duplicate"
#: A message dropped because its ``raise_id`` is rejected (recorded, no decision).
DROPPED = "dropped"

_RIGHTS_TO_RAISE = ("propose", "compile")


class RaiseAcceptRefused(ValueError):
    """An accept that cannot proceed; nothing was written."""

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


@dataclass(frozen=True)
class Outcome:
    """What a call did. ``reason`` is a ledger reason code when the status is
    ``held`` or ``duplicate``."""

    status: str
    reason: str | None = None
    decision: dict | None = None
    row: AcceptanceRow | None = None
    uid: str | None = None
    commit: str | None = None
    #: The filing checks run on the copy after it was published (raise S21); never
    #: a reason the status differs. ``None`` when no copy was published.
    filing: RaiseFilingResult | None = None


def commit_line(raise_id: str, seq: int) -> str:
    """The one commit line of an acceptance: ids only (§4.4)."""
    return f"{COMMIT_LINE_KEY}: {raise_id} seq={seq} accept"


# -- the rule checks ---------------------------------------------------------


def _proposer_rights(
    declaration: StoreDeclaration | StoreDeclarationInvalid | None,
    proposer: dict[str, str],
) -> frozenset[str]:
    if not isinstance(declaration, StoreDeclaration):
        return frozenset()  # no declaration, or an invalid one: fail closed
    return resolve_rights(declaration, proposer)


def _payload_text(page: dict[str, Any], body: str) -> str:
    return render(Projection(meta=dict(page), body=body))


def _page_problem(msg: RaiseMessage) -> str | None:
    page = msg.page or {}
    for key in ("type", "name"):
        value = page.get(key)
        if not isinstance(value, str) or not value.strip():
            return f"the page has no {key}"
    if msg.via is not None and msg.via != "proposer" and not msg.via.startswith("review:"):
        return "a raised copy is raised by a proposer or a review"
    return None


def _check_message(
    msg: RaiseMessage,
    *,
    target_store_id: str,
    declaration: StoreDeclaration | StoreDeclarationInvalid | None,
    store: Any,
) -> str | None:
    """The reason code of the first rule check *msg* fails, in the order of §4.4."""
    if msg.target != target_store_id:
        return "target_mismatch"
    if not set(_proposer_rights(declaration, msg.proposer)) & set(_RIGHTS_TO_RAISE):
        return "proposer_lacks_right"
    page = msg.page or {}
    if "related" in page or "parent" in page or has_link(msg.body or ""):
        return "payload_has_link"
    if _page_problem(msg) is not None:
        return "page_invalid"
    if _payload_hash_of(msg) != msg.content_hash:
        return "hash_mismatch"
    assert msg.raise_id is not None
    if is_rejected(store, msg.raise_id):
        return "already_rejected"
    return None


def _payload_hash_of(msg: RaiseMessage) -> str:
    return payload_hash(_payload_text(msg.page or {}, msg.body or ""))


def run_checks(
    record: object,
    *,
    target_store_id: str,
    target_root: Path,
    store: Any,
) -> tuple[RaiseMessage | None, str | None]:
    """Run the rule checks of §4.4 on one decoded record.

    Returns ``(message, reason)``. ``reason`` is the code of the first check
    that fails, or ``None`` when every check passes. ``message`` is ``None``
    when the record does not parse (``unparseable``) or is not a ``raise``.
    Never raises on input.
    """
    parsed = parse_message(record)
    if isinstance(parsed, Fallthrough) or parsed.kind != KIND_RAISE:
        return None, "unparseable"
    declaration = load_store_declaration(target_root)
    return parsed, _check_message(
        parsed, target_store_id=target_store_id, declaration=declaration, store=store
    )


# -- the page at the derived uid --------------------------------------------


#: What a storage call on a file can raise short of a bug: the filesystem, a refusal by the
#: local face or a backend, and a name the view will not take.
#: Default of a parameter that has no default of its own; an explicit ``None`` is a value.
_MISSING: Any = object()

_STORAGE_ERRORS = (
    OSError,
    storage.local.LocalRefusal,
    storage.BackendError,
    storage.ConflictError,
)


def _read_text(path: Path | str) -> str:
    """The text of the file at *path*, as ``Path.read_text`` gave it (universal newlines).

    Raises :class:`FileNotFoundError` for a missing file and the errors of
    :data:`_STORAGE_ERRORS` or :class:`UnicodeDecodeError` otherwise.
    """
    raw = storage.read_file(path)
    if raw is None:
        raise FileNotFoundError(f"no such file: {path}")
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def mounted_store(mounts: Any, store_id: str) -> tuple[Path, storage.StorageFacade]:
    """The root *mounts* declares for *store_id*, and the store opened there.

    *mounts* is :func:`athenaeum.store_decisions.resolve_mounts`'s answer, so the root
    comes from this install's storage settings. The store is opened from the settings
    of the mounted root itself (athenaeum#3919). :class:`ValueError` when *store_id* is
    not mounted: nothing is read or written.
    """
    root = (mounts or {}).get(store_id)
    if root is None:
        raise ValueError(f"store {store_id!r} is not mounted on this install")
    root = Path(root)
    return root, storage.facade_for(root)


def _pages_at_uid(store: storage.StorageFacade, uid: str) -> list[Path]:
    """Every page of the mounted store *store* whose file stem is the uid or ``<uid>-<slug>``.

    A mounted surface holds its pages at its top.
    """
    found: list[Path] = []
    try:
        root = store.directory()
        for meta in storage.dir_view(root).pages.list(hidden=True):
            name = meta.key.name
            parts = name.split("/")
            if "_store" in parts[:-1] or not parts[-1].startswith(uid):
                continue
            stem = parts[-1][: -len(".md")]
            if stem == uid or stem.startswith(uid + "-"):
                found.append(root / name)
    except _STORAGE_ERRORS:
        return found
    return found


def _raise_id_of(path: Path) -> str | None:
    """The ``raise_id`` of the page at *path*, or ``None`` (no block, or a bad one)."""
    try:
        meta, _ = parse_frontmatter(_read_text(path))
        block = parse_raised_from(meta) if isinstance(meta, dict) else None
    except (*_STORAGE_ERRORS, UnicodeDecodeError, ValueError, RaisedFromError):
        return None
    return block.raise_id if block is not None else None


def _uid_state(target: storage.StorageFacade, uid: str, raise_id: str) -> str:
    """``free``, ``same`` (a copy of this raise exists) or ``taken`` (another page)."""
    pages = _pages_at_uid(target, uid)
    if not pages:
        return "free"
    return "same" if all(_raise_id_of(p) == raise_id for p in pages) else "taken"


# -- ledger and queue helpers -----------------------------------------------


def _record(store: Any, msg: RaiseMessage, target: str, location: str, **kw: Any) -> Any:
    """Append a ledger row; ``None`` when the message's own ids cannot form a row
    (for example an origin that is not a store id)."""
    assert msg.raise_id is not None and msg.seq is not None
    try:
        return record_acceptance(
            store,
            kind=msg.kind,
            raise_id=msg.raise_id,
            message_id=msg.message_id,
            seq=msg.seq,
            origin=msg.origin,
            target=target,
            proposer=msg.proposer,
            location=location,
            **kw,
        )
    except ValueError:
        return None


def _show(msg: RaiseMessage, intake_note: str) -> str:
    """The question text of a ``raise`` decision: the payload, as it would be filed."""
    page = msg.page or {}
    shown = _payload_text(page, msg.body or "")
    return (
        "A page was raised to this store. Accept it as it is, accept it with a different "
        "type or tags that this store's intake rules take, or reject it.\n"
        f"{intake_note}\n\n{shown}"
    )


def _file_held(
    queue_store: storage.StorageFacade,
    target_store_id: str,
    *,
    reason: str,
    msg: RaiseMessage | None,
    mounts: Any,
    asserter: Any,
    uid: str | None = None,
    location: str = "",
) -> dict:
    """File a ``raise_held`` decision: the reason, and (when the message parsed)
    the uid, the ids and the waiting message itself, so the decision can be
    answered reject, or accept once a taken uid is free."""
    detail: dict[str, Any] = {"reason": reason}
    if msg is not None:
        detail.update(raise_id=msg.raise_id, message_id=msg.message_id, seq=msg.seq)
        detail["message"] = _message_dict(msg)
        detail["location"] = location
        if uid is not None:
            detail["uid"] = uid
    question = f"A raised message could not be applied by rule (reason: {reason})."
    if reason == "uid_taken" and uid is not None:
        question = (
            f"A raised page cannot be filed: its uid {uid} belongs to another page, which is "
            "never overwritten (reason: uid_taken). Reject the raise, or accept it once the "
            "uid is free."
        )
    return file_decision(
        queue_store,
        store_id=target_store_id,
        question=question,
        kind=DECISION_KIND_HELD,
        mounts=mounts,
        asserter=asserter,
        detail=detail,
    )


def _intake_note(declaration: Any, msg: RaiseMessage) -> tuple[bool, str]:
    page = msg.page or {}
    verdict = intake_accepts(declaration, page.get("type"), tuple(page.get("tags") or ()))
    if verdict.accepted:
        return True, "This store's intake rules accept the type and tags as sent."
    return False, (
        "This store's intake rules refuse the type and tags as sent "
        f"({verdict.reason}); adjust them to something the rules accept, or reject."
    )


# -- step 1: submit ----------------------------------------------------------


def submit_raise(
    queue_store: storage.StorageFacade | None = None,
    record: object = _MISSING,
    *,
    target_store_id: str,
    store: Any,
    location: str,
    mounts: Any = None,
    asserter: Any = None,
) -> Outcome:
    """Run the rule checks on a waiting ``raise`` message and file the decision.

    *mounts* (``store_id`` to root) must hold *target_store_id*; the target is opened
    there (:func:`mounted_store`).

    A pass becomes a ``raise`` decision in the target's queue showing the
    payload (the ledger records the message ``held`` meanwhile). A failure is
    recorded with its reason code and, unless it is a duplicate, raised as a
    decision. Nothing is written to the store's pages.

    A message (of any kind) for a ``raise_id`` that is already rejected is
    dropped by rule: recorded, no decision (status ``dropped``).
    """
    if record is _MISSING:
        raise TypeError("submit_raise() missing the required argument: 'record'")
    if queue_store is None:
        raise TypeError("submit_raise() missing the required argument: 'queue_store'")
    parsed = parse_message(record)
    if isinstance(parsed, Fallthrough) or (
        parsed.kind != KIND_RAISE
        and not (parsed.raise_id is not None and is_rejected(store, parsed.raise_id))
    ):
        # No ids to record against: it goes up the ladder as a decision alone.
        decision = _file_held(
            queue_store, target_store_id, reason="unparseable", msg=None,
            mounts=mounts, asserter=asserter,
        )
        return Outcome(HELD, "unparseable", decision)
    msg = parsed
    assert msg.raise_id is not None
    target_root, target = mounted_store(mounts, target_store_id)
    uid = derived_uid(target_store_id, msg.raise_id)

    # A re-delivery: the message was already given a disposition, or its copy exists.
    earlier = disposition_of(store, msg.message_id)
    if earlier is not None or _uid_state(target, uid, msg.raise_id) == "same":
        row = _record(
            store, msg, target_store_id, location,
            disposition=DISPOSITION_HELD, reason="duplicate",
        )
        return Outcome(DUPLICATE, "duplicate", None, row, uid)

    # The drop rule (§4.4): a later message for a rejected raise_id, any seq and
    # any kind, is recorded and dropped; no decision is raised.
    if is_rejected(store, msg.raise_id):
        row = _record(
            store, msg, target_store_id, location,
            disposition=DISPOSITION_REJECTED, reason="already_rejected",
        )
        return Outcome(DROPPED, "already_rejected", None, row, uid)

    declaration = load_store_declaration(target_root)
    reason = _check_message(
        msg, target_store_id=target_store_id, declaration=declaration, store=store
    )
    if reason is None and _uid_state(target, uid, msg.raise_id) == "taken":
        reason = "uid_taken"
    if reason is not None:
        row = _record(
            store, msg, target_store_id, location,
            disposition=DISPOSITION_HELD, reason=reason,
        )
        decision = _file_held(
            queue_store, target_store_id, reason=reason, msg=msg,
            mounts=mounts, asserter=asserter, uid=uid, location=location,
        )
        return Outcome(HELD, reason, decision, row, uid)

    _, note = _intake_note(declaration, msg)
    decision = file_decision(
        queue_store,
        store_id=target_store_id,
        question=_show(msg, note),
        kind=DECISION_KIND_RAISE,
        mounts=mounts,
        asserter=asserter,
        detail={
            "message": _message_dict(msg),
            "location": location,
        },
    )
    row = _record(
        store, msg, target_store_id, location,
        disposition=DISPOSITION_HELD, payload_hash=msg.content_hash,
    )
    return Outcome(ASKED, None, decision, row, uid)


def _message_dict(msg: RaiseMessage) -> dict[str, Any]:
    return json.loads(render_message(msg))
