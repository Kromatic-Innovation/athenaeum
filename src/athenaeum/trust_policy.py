# SPDX-License-Identifier: Apache-2.0
"""The trust-policy interface: the questions, the answers and the loader.

Layering: tier 2, policy. Imports :mod:`athenaeum.trust_graph` (tier 0) and
:mod:`athenaeum.trust_policy_settings` (tier 1).

A trust policy is a small object that answers questions about sources.
athenaeum's own rules are the built-in policy. A deployment can install another
one as a Python package and select it by name (athenaeum#4175).

athenaeum asks one question so far (:data:`ASKED_QUESTIONS`): ``compare``, from
the corrections applier, through :class:`TrustPolicyRun`, which holds the time
limit and counts the failures (athenaeum#4177).

Every method of :class:`TrustPolicy` is optional. A missing method, a ``None``
answer, an empty mapping or an empty sequence all mean "no opinion", and
athenaeum's own rule stands. Answers are read by attribute name, so a policy
imports nothing from athenaeum.

Registration is the entry-point group :data:`ENTRY_POINT_GROUP` and nothing
else. Configuration can only NAME something already installed: a store's
``athenaeum.yaml`` can be cloned with the store, and a setting that pointed at
code would run that code on every clone.

The contract for policy authors is ``docs/extending/trust-policy.md``;
:mod:`athenaeum.trust_policy_conformance` holds it as tests.
"""

from __future__ import annotations

import contextvars
import copy
import importlib.metadata
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from athenaeum.trust_graph import COMPARISON_RELATIONS
from athenaeum.trust_policy_settings import (
    BUILTIN_TRUST_POLICY,
    DEFAULT_TRUST_POLICY_MODE,
    configured_trust_policy_mode,
    resolve_trust_policy_mode,
    resolve_trust_policy_options,
    resolve_trust_policy_provider,
)

__all__ = [
    "ASKED_QUESTIONS",
    "COMPARE_TIME_LIMIT_SECONDS",
    "COMPARISON_RELATIONS",
    "ENTRY_POINT_GROUP",
    "INTERFACE_VERSION",
    "MAX_LABEL_CHARS",
    "MAX_LATE_CALLS",
    "MAX_NOTES_PER_PAGE",
    "MAX_REASON_CHARS",
    "MAX_VALUE_CHARS",
    "POLICY_METHODS",
    "SUPPORTED_INTERFACE_VERSIONS",
    "AnswererQuestion",
    "CompareReply",
    "InvalidTrustPolicyAnswer",
    "LoadedTrustPolicy",
    "Note",
    "RecallHit",
    "RecallQuestion",
    "SourceAnswer",
    "SourceQuestion",
    "TrustPolicy",
    "TrustPolicyLoadError",
    "TrustPolicyRun",
    "implemented_methods",
    "load_trust_policy",
    "load_trust_policy_run",
]

log = logging.getLogger(__name__)

#: The version of the shapes below. A new optional method, or a new question
#: field with a default, keeps the number. Any other change raises it.
INTERFACE_VERSION = 1

#: The versions this athenaeum can load.
SUPPORTED_INTERFACE_VERSIONS = frozenset({1})

#: The entry-point group a package declares its trust policy in.
ENTRY_POINT_GROUP = "athenaeum.trust_policies"

#: The methods a policy may implement.
POLICY_METHODS: tuple[str, ...] = ("compare", "recall_notes", "suggest_answerers")

#: The methods this version of athenaeum calls.
ASKED_QUESTIONS: tuple[str, ...] = ("compare",)

#: How long athenaeum waits for one ``compare`` call.
COMPARE_TIME_LIMIT_SECONDS = 2.0

#: After this many late calls, a run stops asking.
MAX_LATE_CALLS = 3

#: Limits on what a policy answers. Each text is one line.
MAX_REASON_CHARS = 200
MAX_NOTES_PER_PAGE = 4
MAX_LABEL_CHARS = 30
MAX_VALUE_CHARS = 80


# Question 1: how do two sources compare?
@dataclass(frozen=True)
class SourceQuestion:
    """Two sources disagree about one field. How do they compare?

    It carries no field value and no ``correction_id``: a value may be one the
    deployment keeps out of tracked files, and the id would let a reader confirm
    a guess at it (:func:`athenaeum.corrections.correction_ref`).
    """

    #: Source of the new value: ``"<type>:<ref>"``, or a mapping with those keys.
    incoming: str | dict[str, Any]
    #: Source of the value on the page; ``None`` if it has none.
    existing: str | dict[str, Any] | None
    #: The page's ``type:``.
    entity_type: str | None
    #: The field being corrected.
    field: str
    #: The kind of evidence behind the new value; ``"unknown"`` when not known.
    evidence_kind: str
    #: ``"set"`` or ``"remove"``.
    operation: str
    page_uid: str | None
    #: The engine's name for this record, ``<batch_id>#<ordinal>``; ``None``
    #: when the position is not known.
    reference: str | None
    #: athenaeum's own decision: ``"apply"``, ``"defer"`` or ``"escalate"``.
    engine_outcome: str
    #: True when nothing will be written.
    dry_run: bool


@dataclass(frozen=True)
class SourceAnswer:
    """How the incoming source compares with the existing one."""

    #: One of :data:`COMPARISON_RELATIONS`, read from the incoming source's side.
    relation: str
    #: One line of at most :data:`MAX_REASON_CHARS` characters, with no field value.
    reason: str


# Question 2: what should be shown beside a recalled page?
@dataclass(frozen=True)
class RecallHit:
    """One recalled page."""

    page_uid: str
    entity_type: str | None
    source: str | dict[str, Any] | None
    updated: str | None


@dataclass(frozen=True)
class RecallQuestion:
    """The pages one recall returned."""

    hits: tuple[RecallHit, ...]
    #: A :func:`time.monotonic` value. A later answer is not used.
    deadline: float


@dataclass(frozen=True)
class Note:
    """A short fact shown beside a recalled page."""

    label: str
    value: str


# Question 3: who could answer a pending question?
@dataclass(frozen=True)
class AnswererQuestion:
    """One pending item, and who may already answer it."""

    item_id: str
    item_type: str
    store_id: str
    page_uids: tuple[str, ...]
    #: The principals already allowed to answer.
    candidates: tuple[str, ...]


class TrustPolicy(Protocol):
    """What a policy looks like. Each method is optional.

    A policy need not inherit from this class. For one that does, a method it
    does not override counts as missing.
    """

    interface_version: int

    def compare(self, q: SourceQuestion) -> SourceAnswer | None:
        """How the incoming source compares with the existing one."""
        ...

    def recall_notes(self, q: RecallQuestion) -> Mapping[str, Sequence[Note]]:
        """Notes to show beside recalled pages, by page uid."""
        ...

    def suggest_answerers(self, q: AnswererQuestion) -> Sequence[str]:
        """Some of the question's candidates, in order of preference."""
        ...


class TrustPolicyLoadError(ValueError):
    """The ``trust_policy`` configuration cannot be honoured.

    ``mode`` is the configured mode, accepted or not, so a caller can decide
    what to do; ``None`` when the configuration gives no text for it. ``fix``
    says what to change.
    """

    def __init__(self, message: str, *, mode: str | None, fix: str) -> None:
        super().__init__(message)
        self.mode = mode
        self.fix = fix


@dataclass(frozen=True)
class LoadedTrustPolicy:
    """A named policy that loaded."""

    name: str
    policy: Any
    mode: str
    interface_version: int
    #: The members of :data:`POLICY_METHODS` the policy implements.
    methods: frozenset[str]


def _entry_points() -> list[Any]:
    """The installed policies, without the reserved name ``builtin``."""
    return [
        entry
        for entry in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        if entry.name != BUILTIN_TRUST_POLICY
    ]


def implemented_methods(policy: Any) -> frozenset[str]:
    """The members of :data:`POLICY_METHODS` that *policy* implements.

    A subclass of :class:`TrustPolicy` inherits stubs that answer nothing. Those
    do not count, or a misspelt method name would go unnoticed.
    """
    return frozenset(
        name
        for name in POLICY_METHODS
        if callable(getattr(policy, name, None))
        and getattr(type(policy), name, None) is not getattr(TrustPolicy, name)
    )


def load_trust_policy(config: Mapping[str, Any] | None) -> LoadedTrustPolicy | None:
    """The configured policy, or ``None`` for ``builtin`` (athenaeum's own rules).

    For ``builtin`` no entry point is looked up. For a named policy the entry
    point's factory is called once with the ``options`` mapping. Raises
    :class:`TrustPolicyLoadError` when the configuration cannot be honoured.
    """
    mode = configured_trust_policy_mode(config)

    def refuse(message: str, fix: str) -> TrustPolicyLoadError:
        return TrustPolicyLoadError(message, mode=mode, fix=fix)

    try:
        name = resolve_trust_policy_provider(config)
    except ValueError as exc:
        raise refuse(
            str(exc),
            "in athenaeum.yaml, make trust_policy a mapping and set trust_policy.provider "
            "to 'builtin' or to the name of an installed policy",
        ) from exc
    if name == BUILTIN_TRUST_POLICY:
        return None
    try:
        accepted_mode = resolve_trust_policy_mode(config)
    except ValueError as exc:
        raise refuse(
            str(exc), "set trust_policy.mode to shadow or active in athenaeum.yaml"
        ) from exc
    try:
        options = resolve_trust_policy_options(config)
    except ValueError as exc:
        raise refuse(
            str(exc), "make trust_policy.options a mapping in athenaeum.yaml, or remove it"
        ) from exc

    installed = _entry_points()
    entry = next((e for e in installed if e.name == name), None)
    if entry is None:
        names = ", ".join(sorted({e.name for e in installed})) or "none"
        raise refuse(
            f"trust_policy.provider names {name!r}, but no installed package declares it in "
            f"the entry-point group {ENTRY_POINT_GROUP}. Installed: {names}",
            f"install the package that provides {name!r} into the environment that runs "
            "athenaeum, or change trust_policy.provider in athenaeum.yaml",
        )

    where = f"trust policy {name!r} ({entry.value})"
    try:
        policy = entry.load()(options)
    except Exception as exc:
        # The type only: a factory's message may quote its options.
        raise refuse(
            f"{where} could not be loaded: importing it or calling its factory raised "
            f"{type(exc).__name__}",
            f"check trust_policy.options against what the package that provides {name!r} "
            "expects, or repair or reinstall that package",
        ) from exc

    try:
        version = getattr(policy, "interface_version", None)
        methods = implemented_methods(policy)
    except Exception as exc:  # a property of the policy's own may raise
        raise refuse(
            f"{where} could not be inspected: reading its attributes raised {type(exc).__name__}",
            f"repair or reinstall the package that provides {name!r}",
        ) from exc
    supported = ", ".join(str(v) for v in sorted(SUPPORTED_INTERFACE_VERSIONS))
    version_fix = (
        f"install a version of the package that provides {name!r} whose policy states a "
        f"supported interface_version ({supported}), or a version of athenaeum that "
        "supports the policy's"
    )
    if not isinstance(version, int) or isinstance(version, bool):
        raise refuse(f"{where} has no integer interface_version", version_fix)
    if version not in SUPPORTED_INTERFACE_VERSIONS:
        raise refuse(
            f"{where} has interface_version {version}; this athenaeum supports {supported}",
            version_fix,
        )
    if not methods:
        expected = ", ".join(POLICY_METHODS)
        raise refuse(
            f"{where} implements none of {expected}. The usual cause is a misspelt method name",
            f"correct the method name in the package that provides {name!r}: a policy "
            f"implements at least one of {expected}",
        )
    return LoadedTrustPolicy(
        name=name,
        policy=policy,
        mode=accepted_mode,
        interface_version=version,
        methods=methods,
    )


class InvalidTrustPolicyAnswer(Exception):
    """``compare`` returned something that is not a :class:`SourceAnswer`."""


@dataclass(frozen=True)
class CompareReply:
    """What one ``compare`` question came back with."""

    #: ``None`` for "no opinion", and for a failed call.
    answer: SourceAnswer | None = None
    #: The type of the error for a failed call, else ``None``.
    failed: str | None = None


def _checked_answer(answer: Any) -> SourceAnswer | None:
    """*answer* as a :class:`SourceAnswer` with a one-line reason, or ``None``."""
    if answer is None:
        return None
    relation = getattr(answer, "relation", None)
    reason = getattr(answer, "reason", None)
    if not isinstance(relation, str) or relation not in COMPARISON_RELATIONS:
        raise InvalidTrustPolicyAnswer
    if not isinstance(reason, str):
        raise InvalidTrustPolicyAnswer
    return SourceAnswer(relation, " ".join(reason.split())[:MAX_REASON_CHARS])


class TrustPolicyRun:
    """One run's use of a loaded policy: the time limit and the counts.

    Each call runs on a daemon thread, so a late one cannot keep the process
    alive. Python cannot stop it: athenaeum stops waiting and drops its answer.
    """

    def __init__(self, loaded: LoadedTrustPolicy) -> None:
        self.mode = loaded.mode
        #: ``asked``: calls started. ``failed``: questions that got no usable
        #: answer, including those not sent because of a late call. ``late``:
        #: calls that went over the limit.
        self.counts = {"asked": 0, "failed": 0, "late": 0}
        self._loaded = loaded
        self._time_limit = COMPARE_TIME_LIMIT_SECONDS
        self._late_call: threading.Thread | None = None

    def _failure(self, error: str) -> CompareReply:
        self.counts["failed"] += 1
        return CompareReply(failed=error)

    def compare(self, q: SourceQuestion) -> CompareReply:
        """Ask ``compare``. Never raises for anything the policy does."""
        if "compare" not in self._loaded.methods:
            return CompareReply()
        if self.counts["late"] >= MAX_LATE_CALLS or (
            self._late_call is not None and self._late_call.is_alive()
        ):
            return self._failure(TimeoutError.__name__)
        # Copies, so that nothing the policy does (even late) reaches athenaeum.
        q = replace(q, incoming=copy.deepcopy(q.incoming), existing=copy.deepcopy(q.existing))
        replies: list[CompareReply] = []

        def call() -> None:
            try:
                replies.append(CompareReply(_checked_answer(self._loaded.policy.compare(q))))
            except BaseException as exc:  # noqa: BLE001 — every failure is a reply
                replies.append(CompareReply(failed=type(exc).__name__))

        # The copied context keeps the ambient caller (request_context).
        worker = threading.Thread(target=contextvars.copy_context().run, args=(call,), daemon=True)
        self.counts["asked"] += 1
        worker.start()
        worker.join(self._time_limit)
        if worker.is_alive():
            self._late_call = worker
            self.counts["late"] += 1
            log.warning(
                "trust policy %r: compare took longer than %s seconds",
                self._loaded.name,
                self._time_limit,
            )
            if self.counts["late"] == MAX_LATE_CALLS:
                log.warning("trust policy %r: not asked again in this run", self._loaded.name)
            return self._failure(TimeoutError.__name__)
        reply = replies[0]
        if reply.failed is not None:
            log.warning("trust policy %r: compare failed: %s", self._loaded.name, reply.failed)
            return self._failure(reply.failed)
        return reply


def load_trust_policy_run(config: Mapping[str, Any] | None) -> TrustPolicyRun | None:
    """The policy for one run, or ``None`` for athenaeum's own rules.

    A policy that cannot be loaded under ``mode: shadow`` (or no ``mode``) logs
    one warning and gives ``None``. Every other refusal raises
    :class:`TrustPolicyLoadError`.
    """
    try:
        loaded = load_trust_policy(config)
    except TrustPolicyLoadError as exc:
        if exc.mode != DEFAULT_TRUST_POLICY_MODE:
            raise
        log.warning("trust policy not loaded, so athenaeum's own rules apply: %s", exc)
        return None
    return None if loaded is None else TrustPolicyRun(loaded)
