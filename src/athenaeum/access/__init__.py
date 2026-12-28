# SPDX-License-Identifier: Apache-2.0
"""The access package: every read, write and act decision (access epic athenaeum#3282).

Code outside this package imports only this facade (and the tier-0
:mod:`athenaeum.request_context`). The facade imports nothing at module scope:
a name resolves on first access, so importing the tier-0
:mod:`athenaeum.access.vocab` never pulls in configuration, policy or storage.

Exported:

* The closed vocabularies from :mod:`athenaeum.access.vocab`: :class:`Right`,
  :class:`IdentityProof`, :class:`Authorship`, :class:`PrincipalKind`,
  :class:`AsserterKind`, :class:`Channel` and :class:`Reason`.
* :func:`can`, the location-rights predicate, from
  :mod:`athenaeum.access.predicate` (it was the whole of ``athenaeum.access``
  before this package existed, and its callers are unchanged).
* The decision log from :mod:`athenaeum.access.audit`: :func:`append_decision`,
  :func:`log_decision`, :func:`should_log`, :func:`verify_chain`,
  :func:`export_head`, :class:`ChainVerification`, :class:`ChainBroken`,
  :class:`AuditUnwritable` and its
  subclass :class:`AuditRefused` (callers deny on :class:`AuditUnwritable`);
  :class:`AuditUnsealed`, :func:`reseal_chain`, :class:`Reseal`,
  :func:`log_status`, :class:`LogStatus` and :func:`run_log_report` for a log
  whose head record is behind (athenaeum#4160). :data:`TORN`,
  :func:`reseal_would_repair` and :func:`closed_stray` are what ``athenaeum doctor``
  needs to say what is wrong with such a log (athenaeum#3357).
* :class:`ServeAuth`, :func:`build_serve_auth`, :func:`fetch_discovery_document` and
  :data:`SIGNING_ALGORITHM` from :mod:`athenaeum.access.serve_auth`: bearer-token
  verification for the served transport. The refusal it raises,
  :class:`~athenaeum.serve_settings.ServeAuthError`, belongs to the settings module.
* :func:`record_tool_call` and :func:`resolve_audit_log_file` from
  :mod:`athenaeum.access.audit_log`: the log of remote tool calls, which is separate
  from the decision log above.
* :class:`Policy`, :class:`PolicyError`, :func:`compile_policy` and
  :func:`load_policy` from :mod:`athenaeum.access.policy`: the parsed and
  validated ``access:`` block.
* :func:`decide`, :class:`AccessContext` and :class:`Decision` from
  :mod:`athenaeum.access.decision`: the pure, policy-based decision function
  (athenaeum#3289). Not called from storage yet. It is separate from
  :func:`can`, which is unchanged.
* :func:`allowed_providers` from :mod:`athenaeum.access.decision`: the model
  providers a store's content may be sent to (its ``llm`` list; the
  intersection across stores). Routines ask it and pass the answer to the
  provider module, which imports no access code (athenaeum#3297).
* :func:`effective_source_token` and :func:`effective_source` from
  :mod:`athenaeum.access.effective_token`: the precedence token a claim ranks by
  in a given store (athenaeum#3294). Callers pass it to
  :func:`athenaeum.precedence.source_rank`, which stays a pure primitive.
* :func:`tool_listed`, :func:`obtainable_rights`, :func:`listing_rights` and
  :func:`rights_held` from :mod:`athenaeum.access.exposure`: whether an MCP server
  lists a tool, from the rights its policy could grant anyone (at construction) and
  the rights one caller holds (per ``tools/list`` request) (athenaeum#3296).
* :func:`filing_context`, :class:`FilingContext`, :class:`FilingRecord` and
  :func:`is_local_channel` from :mod:`athenaeum.access.filing` (named so that it
  does not shadow the facade function ``athenaeum.access.filing_context``): what
  a note's submitter may do in a target store at filing time, capped at write and
  propose. Only :func:`athenaeum.routing.file_note` may call it (athenaeum#3299).
* :mod:`athenaeum.access.install_key`, the per-installation Ed25519 key, as
  ``athenaeum.access.install_key`` (athenaeum#3290).
* :func:`authorizer`, :class:`AccessAuthorizer` and :func:`authorizing` from
  :mod:`athenaeum.access.authorization` (named so that it does not shadow the
  facade function ``athenaeum.access.authorizer``): the access module as the
  storage facade's authorizer (athenaeum#3292). Entry points run their work inside
  ``with acting_as(access.context.cli()), access.authorizing():`` (or the
  builder that fits them),
  so every store opened there asks :func:`decide` and logs the decision.
* :mod:`athenaeum.access.source`, the engine-written source label of every raw item
  and the stamper that writes it, as ``athenaeum.access.source`` (athenaeum#3293).
  :func:`authorizing` installs the stamper beside the authorizer.
* :mod:`athenaeum.access.xqueue`, the cross-store question queue, as
  ``athenaeum.access.xqueue``: a question about two stores that only readers of
  both may see (athenaeum#3302).
* :mod:`athenaeum.access.writers`, first-seen writers, deliberate acceptance by signed
  introduction, clone detection and links, as ``athenaeum.access.writers`` (athenaeum#3301).
* :mod:`athenaeum.access.acts`, the registry of acts (approve, manage-policy) and
  the rule that an act is accepted only from a local channel, as
  ``athenaeum.access.acts`` (athenaeum#3295).
* :mod:`athenaeum.access.admin`, break-glass: the time-boxed, audited, read-only
  emergency grant, and the four administration rights, as ``athenaeum.access.admin``
  (athenaeum#3298).
* :mod:`athenaeum.access.arrival`, signing on write and checking on arrival in a
  separately held store (a store with ``held: true`` in the local policy), as
  ``athenaeum.access.arrival`` (athenaeum#3300).
* :mod:`athenaeum.access.context`, the request-context builders for each entry
  point, as ``athenaeum.access.context`` (athenaeum#3292).
* :func:`startup_provider_name`, :func:`get_identity_provider`,
  :func:`register_identity_provider` and :func:`request_principal` from
  :mod:`athenaeum.access.providers.request`: which identity provider a process
  uses, chosen once at start-up, and the principal of a verified request.
* :func:`startup_refusal`, :func:`shared_reasons`, :func:`contact_details_choice`,
  :func:`contact_span_holders`, :func:`contact_policy_notice`,
  :class:`ContactDetails` and :data:`CONTACT_NOTICE` from
  :mod:`athenaeum.access.deployment`: the start-up refusals for a deployment that
  can admit more than one principal, and the ``contact_details`` choice
  (athenaeum#3304).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from athenaeum.access import (
        acts,
        admin,
        arrival,
        context,
        install_key,
        source,
        writers,
        xqueue,
    )
    from athenaeum.access.audit import (
        TORN,
        UNSEALED_CAUTION,
        ArchiveStatus,
        AuditRefused,
        AuditUnsealed,
        AuditUnwritable,
        ChainBroken,
        ChainVerification,
        LogStatus,
        Reseal,
        append_decision,
        archive_due,
        archive_status,
        closed_stray,
        export_head,
        log_decision,
        log_status,
        reseal_chain,
        reseal_would_repair,
        run_archive,
        run_log_report,
        should_log,
        verify_archives,
        verify_chain,
    )
    from athenaeum.access.audit_log import record_tool_call, resolve_audit_log_file
    from athenaeum.access.authorization import AccessAuthorizer, authorizer, authorizing
    from athenaeum.access.decision import (
        AccessContext,
        Decision,
        allowed_providers,
        decide,
        names_operator,
    )
    from athenaeum.access.deployment import (
        CONTACT_NOTICE,
        ContactDetails,
        contact_details_choice,
        contact_policy_notice,
        contact_span_holders,
        shared_reasons,
        startup_refusal,
    )
    from athenaeum.access.effective_token import effective_source, effective_source_token
    from athenaeum.access.exposure import (
        listing_rights,
        obtainable_rights,
        required_tool_right,
        rights_held,
        tool_listed,
    )
    from athenaeum.access.filing import (
        FilingContext,
        FilingRecord,
        filing_context,
        is_local_channel,
    )
    from athenaeum.access.policy import Policy, PolicyError, compile_policy, load_policy
    from athenaeum.access.predicate import can
    from athenaeum.access.principals import (
        LABELS_NOT_VERIFIES_SENTENCE,
        SUPPORTED_REGISTRY_VERSION,
        Link,
        Principal,
        PrincipalRegistry,
        PrincipalsError,
        WriterEntry,
        WriterRegistry,
        WriterRegistryError,
        load_configured_principals,
        load_principals,
        load_writer_registry,
        parse_principals,
        parse_writer_registry,
    )
    from athenaeum.access.providers.request import (
        get_identity_provider,
        register_identity_provider,
        request_principal,
        startup_provider_name,
    )
    from athenaeum.access.serve_auth import (
        SIGNING_ALGORITHM,
        ServeAuth,
        build_serve_auth,
        fetch_discovery_document,
    )
    from athenaeum.access.vocab import (
        AsserterKind,
        Authorship,
        Channel,
        IdentityProof,
        PrincipalKind,
        Reason,
        Right,
    )

__all__ = [
    "AccessAuthorizer",
    "authorizer",
    "authorizing",
    "context",
    "AccessContext",
    "Decision",
    "decide",
    "allowed_providers",
    "get_identity_provider",
    "register_identity_provider",
    "request_principal",
    "startup_provider_name",
    "effective_source",
    "effective_source_token",
    "FilingContext",
    "FilingRecord",
    "filing_context",
    "is_local_channel",
    "LABELS_NOT_VERIFIES_SENTENCE",
    "SUPPORTED_REGISTRY_VERSION",
    "AsserterKind",
    "AuditRefused",
    "AuditUnsealed",
    "AuditUnwritable",
    "Authorship",
    "Channel",
    "ChainBroken",
    "ChainVerification",
    "IdentityProof",
    "Link",
    "Principal",
    "PrincipalKind",
    "PrincipalRegistry",
    "PrincipalsError",
    "Reason",
    "Policy",
    "PolicyError",
    "Right",
    "WriterEntry",
    "WriterRegistry",
    "WriterRegistryError",
    "can",
    "listing_rights",
    "names_operator",
    "obtainable_rights",
    "required_tool_right",
    "rights_held",
    "tool_listed",
    "load_configured_principals",
    "load_principals",
    "load_writer_registry",
    "parse_principals",
    "parse_writer_registry",
    "LogStatus",
    "Reseal",
    "UNSEALED_CAUTION",
    "log_status",
    "reseal_chain",
    "run_log_report",
    "append_decision",
    "archive_due",
    "export_head",
    "log_decision",
    "should_log",
    "verify_chain",
    "verify_archives",
    "archive_status",
    "ArchiveStatus",
    "run_archive",
    "compile_policy",
    "load_policy",
    "acts",
    "admin",
    "arrival",
    "install_key",
    "source",
    "writers",
    "xqueue",
    "CONTACT_NOTICE",
    "ContactDetails",
    "contact_details_choice",
    "contact_policy_notice",
    "contact_span_holders",
    "shared_reasons",
    "startup_refusal",
    "SIGNING_ALGORITHM",
    "ServeAuth",
    "build_serve_auth",
    "fetch_discovery_document",
    "record_tool_call",
    "resolve_audit_log_file",
    "TORN",
    "closed_stray",
    "reseal_would_repair",
]

_PRINCIPALS_NAMES = frozenset(
    {
        "LABELS_NOT_VERIFIES_SENTENCE",
        "SUPPORTED_REGISTRY_VERSION",
        "Link",
        "Principal",
        "PrincipalRegistry",
        "PrincipalsError",
        "WriterEntry",
        "WriterRegistry",
        "WriterRegistryError",
        "load_configured_principals",
        "load_principals",
        "load_writer_registry",
        "parse_principals",
        "parse_writer_registry",
    }
)

_PROVIDER_NAMES = frozenset(
    {
        "get_identity_provider",
        "register_identity_provider",
        "request_principal",
        "startup_provider_name",
    }
)

_AUDIT_NAMES = frozenset(
    {
        "TORN",
        "UNSEALED_CAUTION",
        "AuditUnsealed",
        "closed_stray",
        "reseal_would_repair",
        "LogStatus",
        "Reseal",
        "log_status",
        "reseal_chain",
        "run_log_report",
        "AuditRefused",
        "AuditUnwritable",
        "ChainBroken",
        "ChainVerification",
        "append_decision",
        "archive_due",
        "export_head",
        "log_decision",
        "should_log",
        "verify_chain",
        "verify_archives",
        "archive_status",
        "ArchiveStatus",
        "run_archive",
    }
)

_AUDIT_LOG_NAMES = frozenset({"record_tool_call", "resolve_audit_log_file"})
_SERVE_AUTH_NAMES = frozenset(
    {"SIGNING_ALGORITHM", "ServeAuth", "build_serve_auth", "fetch_discovery_document"}
)
_VOCAB_NAMES = frozenset(
    {"AsserterKind", "Authorship", "Channel", "IdentityProof", "PrincipalKind", "Reason", "Right"}
)
_AUTHORIZER_NAMES = frozenset({"AccessAuthorizer", "authorizer", "authorizing"})
_DECIDE_NAMES = frozenset(
    {"AccessContext", "Decision", "allowed_providers", "decide", "names_operator"}
)
_EFFECTIVE_NAMES = frozenset({"effective_source", "effective_source_token"})
_EXPOSURE_NAMES = frozenset(
    {"listing_rights", "obtainable_rights", "required_tool_right", "rights_held", "tool_listed"}
)
_FILING_NAMES = frozenset({"FilingContext", "FilingRecord", "filing_context", "is_local_channel"})
_POLICY_NAMES = frozenset({"Policy", "PolicyError", "compile_policy", "load_policy"})
_DEPLOYMENT_NAMES = frozenset(
    {
        "CONTACT_NOTICE",
        "ContactDetails",
        "contact_details_choice",
        "contact_policy_notice",
        "contact_span_holders",
        "shared_reasons",
        "startup_refusal",
    }
)


def __getattr__(name: str) -> Any:
    if name in _VOCAB_NAMES:
        from athenaeum.access import vocab

        return getattr(vocab, name)
    if name in _PRINCIPALS_NAMES:
        from athenaeum.access import principals

        return getattr(principals, name)
    if name in _PROVIDER_NAMES:
        import importlib

        return getattr(importlib.import_module("athenaeum.access.providers.request"), name)
    if name in _AUDIT_NAMES:
        from athenaeum.access import audit

        return getattr(audit, name)
    if name in _AUDIT_LOG_NAMES:
        from athenaeum.access import audit_log

        return getattr(audit_log, name)
    if name in _SERVE_AUTH_NAMES:
        from athenaeum.access import serve_auth

        return getattr(serve_auth, name)
    if name in _DECIDE_NAMES:
        from athenaeum.access import decision

        return getattr(decision, name)
    if name in _EFFECTIVE_NAMES:
        from athenaeum.access import effective_token

        return getattr(effective_token, name)
    if name in _EXPOSURE_NAMES:
        from athenaeum.access import exposure

        return getattr(exposure, name)
    if name in _FILING_NAMES:
        from athenaeum.access import filing

        return getattr(filing, name)
    if name in _POLICY_NAMES:
        from athenaeum.access import policy

        return getattr(policy, name)
    if name in _DEPLOYMENT_NAMES:
        from athenaeum.access import deployment

        return getattr(deployment, name)
    if name in _AUTHORIZER_NAMES:
        from athenaeum.access import authorization

        return getattr(authorization, name)
    if name == "acts":
        import importlib

        return importlib.import_module("athenaeum.access.acts")
    if name == "admin":
        import importlib

        return importlib.import_module("athenaeum.access.admin")
    if name == "arrival":
        import importlib

        return importlib.import_module("athenaeum.access.arrival")
    if name == "install_key":
        import importlib

        return importlib.import_module("athenaeum.access.install_key")
    if name == "source":
        import importlib

        return importlib.import_module("athenaeum.access.source")
    if name == "writers":
        import importlib

        return importlib.import_module("athenaeum.access.writers")
    if name == "xqueue":
        import importlib

        return importlib.import_module("athenaeum.access.xqueue")
    if name == "context":
        import importlib

        return importlib.import_module("athenaeum.access.context")
    if name == "can":
        from athenaeum.access import predicate

        return predicate.can
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
