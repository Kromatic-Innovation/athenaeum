# SPDX-License-Identifier: Apache-2.0
"""File a note into stores with the submitter's rights (access epic athenaeum#3282, athenaeum#3299).

A note lands in ``intake:<submitter>`` first. :func:`file_note` then decides
where it goes, using what the *submitter* may do, never what the librarian
may do:

1. **Rights.** Every policy store the submitter may write or propose to is
   found through :func:`athenaeum.access.filing_context`. A submitter who
   holds nothing (a leaver, an unknown or inactive principal) files nothing,
   and the note is not even classified.
2. **Provider.** The classifier is handed only the model providers that every
   store the submitter can see allows (:func:`athenaeum.access.allowed_providers`):
   every store they can write to, propose to or read, because any of those can
   come back as a filing or a suggestion. When that leaves none, the classifier
   gets an empty tuple and uses rules only. A store the submitter cannot see at
   all is never a candidate and is left out. As defence in depth, a candidate
   whose ``llm`` list excludes any offered provider is dropped, not filed and
   not suggested.
3. **Automatic filing** happens only into a store whose ``auto_file_for`` names
   the submitter and where the submitter holds ``write``, and never into a
   publishing store: widening readership needs a confirmation.
4. **Suggestions.** Any other candidate the submitter may write to becomes a
   private suggestion, shown to the submitter alone. A suggestion is confirmed
   with ``confirmed={store: Confirmation(...)}``, whose actor must be the
   submitter or the operator. A publishing store needs the confirmation to
   arrive through ``cli``, ``stdio`` or ``hand-edit``; a ``scheduled`` run
   counts only when it replays a recorded hand-edit confirmation that carries
   that actor, and a confirmation over HTTP leaves it a suggestion.
5. **Propose only.** A submitter who holds only ``propose`` on a candidate has a
   proposal filed; a proposal is never accepted content.

A candidate store the submitter cannot write to, propose to or read is
dropped without a trace, so its existence is not shown to the submitter.

This is the only routine allowed to call ``filing_context``;
``tests/test_access_routing.py`` checks that by scanning the source.

Layering: L6 (routines). Imports the access facade only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from athenaeum import access
from athenaeum.access import Channel, FilingContext, FilingRecord, Policy, PolicyError

__all__ = [
    "Classifier",
    "Confirmation",
    "FilingResult",
    "FilingSink",
    "Suggestion",
    "file_note",
]

#: ``classify(note, providers)`` returns candidate store names. ``providers`` is
#: the only set of model providers it may send the note to; empty means rules only.
Classifier = Callable[[str, tuple[str, ...]], Sequence[str]]


class FilingSink(Protocol):
    """Where :func:`file_note` puts its decisions. Each method receives the store name."""

    def accept(self, store: str, note: str, ctx: FilingContext) -> None: ...

    def propose(self, store: str, note: str, ctx: FilingContext) -> None: ...

    def suggest(self, submitter: str | None, suggestion: Suggestion) -> None: ...


@dataclass(frozen=True)
class Confirmation:
    """A recorded confirmation to file a suggested note: who gave it and how it arrived.

    ``replays_hand_edit`` is true for a ``scheduled`` run that replays a
    confirmation an actor recorded by hand edit.
    """

    channel: Channel
    actor: str | None
    replays_hand_edit: bool = False


_CONFIRMING_CHANNELS = frozenset({Channel.CLI, Channel.STDIO, Channel.HAND_EDIT})


def _confirms(
    conf: Confirmation | None, record: FilingRecord, policy: Policy, *, publishing: bool
) -> bool:
    if conf is None or conf.actor is None:
        return False
    if conf.actor != record.submitter and conf.actor != policy.operator:
        return False
    if not publishing:
        return True
    if conf.channel in _CONFIRMING_CHANNELS:
        return True
    return conf.channel is Channel.SCHEDULED and conf.replays_hand_edit


@dataclass(frozen=True)
class Suggestion:
    """A private suggestion for the submitter: the note could be filed into ``store``."""

    store: str
    #: The store publishes, so confirming it needs a local channel.
    needs_local_confirmation: bool
    #: Why this is a suggestion and not a filing.
    reason: str


@dataclass(frozen=True)
class FilingResult:
    """What :func:`file_note` decided."""

    intake: str
    #: The providers the classifier was allowed to use (empty: rules only).
    providers: tuple[str, ...]
    accepted: tuple[str, ...] = ()
    proposed: tuple[str, ...] = ()
    suggestions: tuple[Suggestion, ...] = ()
    #: The submitter holds no filing right anywhere; nothing was classified or filed.
    refused: bool = False
    replayed: bool = False

    @property
    def rules_only(self) -> bool:
        return not self.providers


def _store_names(policy: Policy | PolicyError | None) -> tuple[str, ...]:
    return tuple(policy.stores) if isinstance(policy, Policy) else ()


def file_note(
    record: FilingRecord,
    note: str,
    *,
    policy: Policy | PolicyError | None = None,
    config: Mapping[str, Any] | None = None,
    universe: Sequence[str],
    classify: Classifier,
    sink: FilingSink | None = None,
    confirmed: Mapping[str, Confirmation] | None = None,
) -> FilingResult:
    """Classify and file *note* with *record*'s submitter's rights. See the module docstring.

    *universe* lists the model providers the caller can use. *confirmed* maps a
    store name to the recorded :class:`Confirmation`.
    """
    if policy is None:
        try:
            policy = access.load_policy(config)
        except PolicyError as exc:
            policy = exc
    intake = record.intake
    stores = _store_names(policy)

    held: dict[str, FilingContext] = {}  # every store the submitter can see
    for name in stores:
        ctx = access.filing_context(record, name, policy=policy)
        if ctx.rights or ctx.can_read:
            held[name] = ctx

    live = isinstance(policy, Policy) and bool(record.submitter) and record.known and record.active
    if not live or (stores and not held):
        return FilingResult(intake, (), refused=True, replayed=record.replayed)

    providers = (
        access.allowed_providers(*held, universe=universe, policy=policy)
        if held
        else tuple(p.strip().lower() for p in universe)
    )
    candidates = tuple(dict.fromkeys(classify(note, providers)))

    accepted: list[str] = []
    proposed: list[str] = []
    suggestions: list[Suggestion] = []
    confirmations = confirmed or {}
    for name in candidates:
        if name not in held:
            continue  # unknown, or a store the submitter cannot see: never a candidate
        if (
            providers
            and access.allowed_providers(name, universe=providers, policy=policy) != providers
        ):
            continue  # its llm list excludes a provider the note was offered to
        ctx = held[name]
        if ctx.can_write:
            conf = confirmations.get(name)
            assert isinstance(policy, Policy)
            if (ctx.auto_file and not ctx.publishing) or _confirms(
                conf, record, policy, publishing=ctx.publishing
            ):
                accepted.append(name)
                if sink is not None:
                    sink.accept(name, note, ctx)
                continue
            reason = (
                "confirmation not accepted (actor or channel)"
                if conf is not None
                else "not an automatic filing for this submitter"
                if not ctx.auto_file
                else "a publishing store needs a confirmation"
            )
            suggestion = Suggestion(name, ctx.publishing, reason)
        elif ctx.can_propose and ctx.accepts_proposals:
            proposed.append(name)
            if sink is not None:
                sink.propose(name, note, ctx)
            continue
        elif ctx.can_read:
            suggestion = Suggestion(name, ctx.publishing, "no right to file into this store")
        else:
            continue
        suggestions.append(suggestion)
        if sink is not None:
            sink.suggest(record.submitter, suggestion)

    return FilingResult(
        intake,
        providers,
        accepted=tuple(accepted),
        proposed=tuple(proposed),
        suggestions=tuple(suggestions),
        replayed=record.replayed,
    )
