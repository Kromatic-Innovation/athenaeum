# SPDX-License-Identifier: Apache-2.0
"""Start-up refusals for a deployment that can admit more than one principal (athenaeum#3304).

Layering: L3 (access). Imports configuration, the storage facade's public names
and :mod:`athenaeum.access.policy`.

A deployment is *shared* when it can admit more than one principal. Any one of
these makes it shared:

* it serves HTTP with an auth issuer configured (``serve.auth.*``). This
  counts even for a single-user install: a token-verified remote caller is a
  principal other than the local owner;
* it pins the server to an audience role (``--audience``, ``ATHENAEUM_AUDIENCE``
  or ``serve.audience``) other than ``owner``, so callers outside the owner read
  through it;
* its ``access:`` policy grants a right to anyone other than the owner.

A shared deployment refuses to start without an ``access:`` policy, and without
an explicit ``access.contact_details`` choice. The built-in contact-details
read policy (``{access: personal}`` on the ``pii`` class) is gone, so nothing
else decides who reads contact details: ``{protect: <location>}`` routes the
class to that vault location, whose grants then decide; ``readable`` leaves the
values where they are. Both refusals name ``athenaeum access migrate`` and the
locations that hold contact-class values today.

A single-user install is not refused. It shows a one-time notice that the
built-in policy was removed; nothing it reads changes, because the owner
already reads everything.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from athenaeum.access.policy import Policy, PolicyError, compile_policy
from athenaeum.config import (
    CONTACT_DETAILS_CLASS,
    resolve_contact_details,
    resolve_sensitivity_classes,
    resolve_sensitivity_routing,
)
from athenaeum.storage import (
    StorageConfigError,
    available_adapters,
    local,
    route_for,
    route_for_sensitivity_class,
)

__all__ = [
    "CONTACT_NOTICE",
    "ContactDetails",
    "contact_details_choice",
    "contact_policy_notice",
    "contact_span_holders",
    "shared_reasons",
    "startup_refusal",
]

#: The key the one-time notice is recorded under in the ``access_notices`` state.
_NOTICE_KEY = "contact-details-read-policy-removed"

#: The one-time notice a single-user install shows (athenaeum#3304).
CONTACT_NOTICE = (
    "[access] notice: the built-in read policy for contact details (sensitivity "
    f"class {CONTACT_DETAILS_CLASS!r}: email, phone, street address) was removed. "
    "Nothing changes for this install: it has one owner, who already reads "
    "everything. A deployment that can admit more than one principal must now "
    "choose with access.contact_details: `{protect: <location>}` routes contact "
    "details to that vault location, `readable` leaves them in place. This notice "
    "is shown once."
)


@dataclass(frozen=True)
class ContactDetails:
    """The ``access.contact_details`` choice: ``protect`` (a location), ``readable``, ``unset``."""

    choice: Literal["protect", "readable", "unset"]
    location: str | None = None

    def describe(self) -> str:
        """One line for ``status`` and the start-up log."""
        if self.choice == "protect":
            return f"protect (routed to location {self.location!r})"
        if self.choice == "readable":
            return "readable (left in place)"
        return "not chosen"


def contact_details_choice(config: Mapping[str, Any] | None) -> ContactDetails:
    """The deployment's ``access.contact_details`` choice.

    Raises :class:`ValueError` for a malformed value.
    """
    choice = resolve_contact_details(dict(config) if isinstance(config, Mapping) else None)
    if choice is None:
        return ContactDetails("unset")
    if choice[0] == "protect":
        return ContactDetails("protect", choice[1])
    return ContactDetails("readable")


def _policy(config: Mapping[str, Any] | None) -> Policy | None:
    """The compiled ``access:`` policy, or ``None`` when there is none.

    A block without ``version`` is not a policy: it is the principals-only block
    that predates the policy schema (``access.principals``), which ``athenaeum
    access migrate`` carries over. Raises :class:`PolicyError` for an invalid
    versioned block.
    """
    block = config.get("access") if isinstance(config, Mapping) else None
    if not isinstance(block, Mapping) or "version" not in block:
        return None
    return compile_policy(block)


def shared_reasons(
    config: Mapping[str, Any] | None,
    *,
    transport: str,
    authenticated: bool,
    audience_kind: str,
    policy: Policy | None = None,
) -> tuple[str, ...]:
    """Why this deployment can admit more than one principal; empty when it cannot.

    *audience_kind* is :func:`athenaeum.config.resolve_audience_choice`'s value
    (``unset``, ``owner`` or ``roles``). *policy* is the compiled ``access:``
    policy, or ``None`` when there is none.
    """
    reasons: list[str] = []
    if transport == "http" and authenticated:
        reasons.append("it serves HTTP with an auth issuer configured")
    if audience_kind == "roles":
        reasons.append("it serves an audience other than the owner")
    if policy is not None and any(grant.to != "owner" for grant in policy.grants):
        reasons.append("its access: policy grants rights beyond the owner")
    return tuple(reasons)


def contact_span_holders(config: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Where contact-class values are held under *config*, as short phrases.

    The locations value routing writes them to when it routes the contact
    class, or the pages themselves when it does not. Never raises: a
    configuration that cannot be read is named as such.
    """
    cfg = dict(config) if isinstance(config, Mapping) else None
    try:
        routing = resolve_sensitivity_routing(cfg)
    except ValueError as exc:
        return (f"unknown ({exc})",)
    classes = routing.get("classes", {})
    action = classes.get(CONTACT_DETAILS_CLASS, {}).get("action", "route")
    if routing.get("enabled", False) and action == "route":
        try:
            decision = route_for_sensitivity_class(CONTACT_DETAILS_CLASS, cfg) or route_for(
                CONTACT_DETAILS_CLASS, config=cfg
            )
        except StorageConfigError as exc:
            return (f"unknown ({exc})",)
        if decision.discarded:
            return ("nowhere (a storage.routes rule discards them)",)
        if decision.rule is not None and decision.targets:
            return tuple(f"location {name!r}" for name in decision.targets)
        return ("no location (routing is on but no rule places them)",)
    return ("the pages that mention them (contact details are not routed)",)


def _holders_text(config: Mapping[str, Any] | None) -> str:
    return (
        f"Contact-class values (sensitivity class {CONTACT_DETAILS_CLASS!r}) are held in: "
        + "; ".join(contact_span_holders(config))
        + "."
    )


def _protect_refusal(config: Mapping[str, Any] | None, location: str) -> str | None:
    """Refuse a ``protect`` location that is unknown or inside the corpus."""
    try:
        adapters = available_adapters(dict(config) if isinstance(config, Mapping) else None)
    except StorageConfigError as exc:
        return f"[access] refusing to start: the storage configuration is invalid: {exc}"
    adapter = adapters.get(location)
    if adapter is None:
        return (
            f"[access] refusing to start: access.contact_details.protect names location "
            f"{location!r}, which is not a known storage location; known locations: "
            f"{sorted(adapters)}."
        )
    if adapter.corpus_policy.in_corpus:
        return (
            f"[access] refusing to start: access.contact_details.protect names location "
            f"{location!r}, which is part of the corpus. Contact details are protected "
            "only in a location outside the corpus."
        )
    return None


def startup_refusal(
    config: Mapping[str, Any] | None,
    *,
    knowledge_root: Path,
    transport: str,
    authenticated: bool,
    audience_kind: str,
) -> str | None:
    """The message a deployment refuses to start with, or ``None`` when it may start.

    Refuses, in order: an invalid ``access:`` policy or ``contact_details``
    value; a ``protect`` location that is unknown or inside the corpus; a
    shared deployment (:func:`shared_reasons`) with no ``access:`` policy; and
    a shared deployment whose policy makes no ``contact_details`` choice. The
    last two messages name ``athenaeum access migrate`` and the locations that
    hold contact-class values (:func:`contact_span_holders`).
    """
    try:
        policy = _policy(config)
    except PolicyError as exc:
        return f"[access] refusing to start: the access: policy is invalid: {exc}"
    try:
        contact = contact_details_choice(config)
    except ValueError as exc:
        return f"[access] refusing to start: {exc}"
    if contact.choice == "protect" and contact.location is not None:
        refusal = _protect_refusal(config, contact.location)
        if refusal is not None:
            return refusal

    reasons = shared_reasons(
        config,
        transport=transport,
        authenticated=authenticated,
        audience_kind=audience_kind,
        policy=policy,
    )
    if not reasons:
        return None
    why = "; ".join(reasons)
    if policy is None:
        return (
            "[access] refusing to start: this deployment can admit more than one "
            f"principal ({why}) and athenaeum.yaml has no access: policy. Run "
            f"`athenaeum access migrate --path {knowledge_root}` to plan one from "
            "today's settings (a dry run; add --apply to write it), then add an "
            "access.contact_details choice. " + _holders_text(config)
        )
    if contact.choice == "unset":
        return (
            "[access] refusing to start: this deployment can admit more than one "
            f"principal ({why}) and its access: policy makes no contact_details "
            "choice. The built-in read policy for contact details was removed, so "
            "the policy must say where they live: add `contact_details: {protect: "
            "<location>}` to route them to that vault location, or `contact_details: "
            "readable` to leave them in place. `athenaeum access migrate` does not "
            "make this choice for you. " + _holders_text(config)
        )
    return None


def contact_policy_notice(
    config: Mapping[str, Any] | None, *, cache_dir: Path | None = None
) -> str | None:
    """The one-time notice for a single-user install, or ``None``.

    Returns :data:`CONTACT_NOTICE` the first time it is asked for an install
    whose configuration makes no ``contact_details`` choice and does not
    redefine the contact class itself (a redefinition carries its own read
    policy, which nothing removed), and records that it was shown under
    *cache_dir*. Every later call returns ``None``. When the record cannot be
    written the notice is returned anyway: shown again is better than never.
    """
    try:
        if contact_details_choice(config).choice != "unset":
            return None
    except ValueError:
        return None
    cfg = dict(config) if isinstance(config, Mapping) else None
    if CONTACT_DETAILS_CLASS in resolve_sensitivity_classes(cfg):
        return None
    store = local.state("access_notices", cache_dir=cache_dir)
    try:
        current = store.get()
    except (OSError, ValueError):
        return CONTACT_NOTICE
    seen = dict(current.value) if current is not None and isinstance(current.value, dict) else {}
    if _NOTICE_KEY in seen:
        return None
    try:
        store.put(
            {**seen, _NOTICE_KEY: datetime.now(UTC).isoformat(timespec="seconds")},
            expect=current.version if current is not None else None,
        )
    except local.VersionConflict:
        return None  # another process recorded (and showed) it first
    except OSError:
        pass
    return CONTACT_NOTICE
