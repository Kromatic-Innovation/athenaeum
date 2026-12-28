# SPDX-License-Identifier: Apache-2.0
"""Turn the context of a request into a principal (issue athenaeum#3171).

Layering: tier 3, access group (imports :mod:`athenaeum.config`, tier 2,
:mod:`athenaeum.models`, tier 1, and, through the provider modules,
:mod:`athenaeum.access.serve_auth`). Code outside the access package reaches the four public
functions through the :mod:`athenaeum.access` facade (``access.startup_provider_name``,
``access.get_identity_provider``, ``access.register_identity_provider``,
``access.request_principal``).

Design: ``docs/design/security-posture.md`` ("Identity providers").

An :class:`IdentityProvider` has one method, :meth:`~IdentityProvider.principal`,
which returns an identity key -- the tuple shape
:func:`athenaeum.models.asserter_identity_key` produces and
:func:`athenaeum.access.can` takes -- or ``None`` when the request carries no
identity. Two providers ship:

* ``local`` returns the install's owner: the key of ``owner.asserter``, or
  ``None`` when no owner is configured.
* ``oidc`` returns the principal of a bearer token the network server has
  ALREADY verified. The token-to-key mapping is
  :func:`athenaeum.access.serve_auth.verified_asserter` fed to
  :func:`~athenaeum.models.asserter_identity_key`, so a token and an
  ``asserter`` block for the same person give equal keys, for the ``(iss,
  sub)`` shape and for the Microsoft Entra tenant-scoped shape alike.

What a provider is not. It stores no credential, issues no token and calls no
identity provider's management interface; the network server stays a resource
server only. ``oidc`` reads the verified identity and no role, group, audience
or scope claim. It never sees an unverified token: the only way to build an
:class:`IdentityContext` carrying claims is :func:`request_principal`, which
takes the access token the verifier returned and does nothing for ``None``.

The provider is chosen once, at startup, by :func:`startup_provider_name` --
``oidc`` when the server is configured as a resource server, ``local``
otherwise (a stdio server and the command line). It is never a tool
parameter, so a caller cannot pick who it is.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from athenaeum.access import providers as _registry
from athenaeum.access.providers import Evidence
from athenaeum.access.providers.local import LocalProvider
from athenaeum.access.providers.oidc import OidcProvider

__all__ = [
    "BUILTIN_IDENTITY_PROVIDERS",
    "IdentityContext",
    "IdentityProvider",
    "LocalIdentityProvider",
    "OidcIdentityProvider",
    "get_identity_provider",
    "register_identity_provider",
    "request_principal",
    "startup_provider_name",
]

# The registry, the built-ins and the selection rule live in
# :mod:`athenaeum.access.providers`; this module is the ``principal``-method view
# of them that the network server uses.

#: What a provider may look at (the registry's :class:`~athenaeum.access.providers.Evidence`).
IdentityContext = Evidence

#: The built-in providers, under their earlier class names.
LocalIdentityProvider = LocalProvider
OidcIdentityProvider = OidcProvider


@runtime_checkable
class IdentityProvider(Protocol):
    """One method: the identity key of the request's principal, or ``None``."""

    def principal(self, context: IdentityContext) -> tuple[str, ...] | None: ...


class _PrincipalAdapter:
    """Gives a provider that only has ``authenticate`` the ``principal`` method."""

    def __init__(self, inner: _registry.IdentityProvider) -> None:
        self._inner = inner

    def authenticate(self, evidence: Evidence) -> _registry.Authenticated | None:
        return self._inner.authenticate(evidence)

    def principal(self, context: IdentityContext) -> tuple[str, ...] | None:
        found = self._inner.authenticate(context)
        return found.identity_key if found is not None else None


class _AuthenticateAdapter:
    """Lets a ``principal``-only provider sit in the registry (proof: ``declared``)."""

    def __init__(self, inner: IdentityProvider) -> None:
        self._inner = inner

    def principal(self, context: IdentityContext) -> tuple[str, ...] | None:
        return self._inner.principal(context)

    def authenticate(self, evidence: Evidence) -> _registry.Authenticated | None:
        from athenaeum.access.vocab import IdentityProof

        key = self._inner.principal(evidence)
        if not key:
            return None
        return _registry.Authenticated(tuple(key), IdentityProof.DECLARED)


#: Names a registration can never take over.
BUILTIN_IDENTITY_PROVIDERS: tuple[str, ...] = _registry.BUILTIN_PROVIDER_NAMES


def register_identity_provider(name: str, provider: IdentityProvider) -> None:
    """Register *provider* under *name*.

    Raises ``ValueError`` for a built-in name (``local``, ``oidc``) or an empty
    one; re-registering a non-built-in name replaces it.
    """
    if not isinstance(provider, IdentityProvider):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("identity provider name must be a non-empty string")
        if name in BUILTIN_IDENTITY_PROVIDERS:
            raise ValueError(f"identity provider {name!r} is built in and cannot be replaced")
        raise ValueError(f"identity provider {name!r} has no principal(context) method")
    _registry.register_provider(name, _AuthenticateAdapter(provider))


def get_identity_provider(name: str) -> IdentityProvider:
    """The provider registered, declared by entry point, or built in under *name*."""
    provider = _registry.get_provider(name)
    if isinstance(provider, _AuthenticateAdapter):
        return provider._inner
    if isinstance(provider, IdentityProvider):
        return provider
    return _PrincipalAdapter(provider)


def startup_provider_name(*, resource_server: bool, config: dict[str, Any] | None = None) -> str:
    """The provider a process uses, decided once when it starts.

    The ``access.identity.provider`` config key when set; otherwise ``oidc`` for
    a network server configured as an OAuth resource server and ``local`` for
    everything else: a stdio server and the command line.
    """
    return _registry.select_provider_name(config, resource_server=resource_server)


def request_principal(
    provider: IdentityProvider,
    access_token: Any | None,
    *,
    config: dict[str, Any] | None = None,
) -> tuple[str, ...] | None:
    """The principal of one request, asking *provider* only about verified tokens.

    *access_token* is what the verifier handed back for the request (an object
    with a ``claims`` mapping), or ``None`` when the token failed verification
    or the request carried none. ``None`` never reaches the provider's
    ``claims``: the provider is handed a context with no claims. A provider is
    therefore never given the claims of a token that failed verification.
    """
    claims = getattr(access_token, "claims", None) if access_token is not None else None
    return provider.principal(IdentityContext(claims=claims, config=config))
