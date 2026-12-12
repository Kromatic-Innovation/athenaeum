# SPDX-License-Identifier: Apache-2.0
"""The filing context: what a note's submitter may do in a target store (athenaeum#3299).

The module is named ``filing`` so that its name does not shadow the facade
function ``athenaeum.access.filing_context``, which lives here.

A note is filed with the submitter's rights, never the librarian's. When the
routing routine (:func:`athenaeum.routing.file_note`) is about to file, it asks
:func:`filing_context` what the submitter holds in the target store *now*: the
grants are evaluated again against the current policy, so a grant removed after
the note arrived (a leaver) is not honoured by a note that was queued earlier.
The answer is capped at ``write`` and ``propose``: filing never needs more, and
an act (``approve``, ``compile``, ...) is never lent to a note.

``record.replayed`` is carried into the context, so a note that is filed again
from stored state is visible as such in the filing log.

Layering: L3 (access). Imports the access package's own modules only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from athenaeum.access.decision import AccessContext, decide
from athenaeum.access.policy import Policy, PolicyError
from athenaeum.access.vocab import Channel, IdentityProof, PrincipalKind, Reason, Right

__all__ = [
    "FILING_RIGHTS",
    "FilingContext",
    "FilingRecord",
    "filing_context",
    "is_local_channel",
    "is_publishing",
]

#: The only rights filing may carry: everything above them is an act or a read.
FILING_RIGHTS = frozenset({Right.WRITE, Right.PROPOSE})

_LOCAL = frozenset({Channel.CLI, Channel.STDIO, Channel.HAND_EDIT, Channel.SCHEDULED})
_NOT_PUBLISHING = frozenset({"", "false", "no", "none", "off"})


def is_local_channel(channel: Channel) -> bool:
    """Whether *channel* is a local one (the CLI, stdio, a hand edit, a scheduled run)."""
    return channel in _LOCAL


@dataclass(frozen=True)
class FilingRecord:
    """A note's submitter, as the caller resolved it when it filed.

    ``submitter`` is the principal id (``person:ada``); ``None`` is an anonymous
    submitter, who holds no filing right. ``groups`` is ``None`` when the
    directory could not answer (group grants then fail closed). ``replayed`` is
    true when the record is filed again from stored state rather than live.
    For an agent, the record names the person it acts for.
    """

    submitter: str | None
    kind: PrincipalKind = PrincipalKind.PERSON
    known: bool = True
    active: bool = True
    groups: tuple[str, ...] | None = ()
    is_owner: bool = False
    proof: IdentityProof = IdentityProof.LOCAL_ACCOUNT
    replayed: bool = False

    @property
    def intake(self) -> str:
        """The intake resource the note lands in before it is filed."""
        return f"intake:{self.submitter or 'anonymous'}"


@dataclass(frozen=True)
class FilingContext:
    """What the submitter may do in ``target``: ``rights`` is a subset of write and propose."""

    submitter: str | None
    target: str
    rights: frozenset[Right]
    replayed: bool
    #: Whether the store's ``auto_file_for`` names this submitter.
    auto_file: bool
    #: Whether the target is a publishing store.
    publishing: bool
    #: Whether the target accepts proposals (``propose: false`` turns them off).
    accepts_proposals: bool
    #: Whether the submitter also holds ``read`` on the target.
    can_read: bool
    policy_version: str | None
    reason: Reason

    @property
    def can_write(self) -> bool:
        return Right.WRITE in self.rights

    @property
    def can_propose(self) -> bool:
        return Right.PROPOSE in self.rights


def is_publishing(block: Mapping[str, object]) -> bool:
    """Whether a store block declares publishing (``publishing: true`` or a mode name)."""
    value = block.get("publishing")
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in _NOT_PUBLISHING
    return bool(value)


def _resource(target: str) -> str:
    return target if ":" in target else f"store:{target}"


def _auto_file_matches(block: Mapping[str, object], record: FilingRecord) -> bool:
    listed = block.get("auto_file_for")
    if listed is None:
        return False
    names = (listed,) if isinstance(listed, str) else tuple(str(v) for v in listed)  # type: ignore[attr-defined]
    held = {"anyone"}
    if record.known and record.active:
        held.add("everyone")
        if record.submitter:
            held.add(record.submitter)
        if record.is_owner:
            held.add("owner")
        for group in record.groups or ():
            held.add(group if group.startswith("group:") else f"group:{group}")
    return any(name in held for name in names)


def filing_context(
    record: FilingRecord, target: str, *, policy: Policy | PolicyError | None
) -> FilingContext:
    """Re-evaluate *record*'s submitter's grants on *target* now, capped at write and propose.

    *target* is a policy store name, ``store:<name>`` or ``loc:<location>``. A
    submitter who is unknown, inactive, anonymous or has no grant gets no rights.
    The evaluation uses the ``arrival`` channel and the record's own identity
    proof, so a store's ``identity.min`` condition still applies and no act can
    pass. It never evaluates as the librarian.
    """
    resource = _resource(target)
    ctx = AccessContext(
        policy=policy,
        principal_id=record.submitter,
        kind=record.kind,
        known=record.known,
        active=record.active,
        groups=record.groups,
        is_owner=record.is_owner,
        channel=Channel.ARRIVAL,
        proof=record.proof,
    )
    rights: set[Right] = set()
    reason = Reason.NO_GRANT
    version: str | None = None
    for right in (Right.WRITE, Right.PROPOSE):
        decision = decide(ctx, right, resource)
        version = decision.policy_version
        if decision.allowed:
            rights.add(right)
            reason = decision.reason
        elif not rights:
            reason = decision.reason
    can_read = decide(ctx, Right.READ, resource).allowed
    block: Mapping[str, object] = {}
    if isinstance(policy, Policy):
        kind, _, name = resource.partition(":")
        for store, entry in policy.stores.items():
            if (kind == "store" and store == name) or (
                kind == "loc" and entry.get("location") == name
            ):
                block = entry
                break
    return FilingContext(
        submitter=record.submitter,
        target=resource,
        rights=frozenset(rights) & FILING_RIGHTS,
        replayed=record.replayed,
        auto_file=_auto_file_matches(block, record),
        publishing=is_publishing(block),
        accepts_proposals=block.get("propose") is not False,
        can_read=can_read,
        policy_version=version,
        reason=reason,
    )
