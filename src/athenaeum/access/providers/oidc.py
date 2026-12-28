# SPDX-License-Identifier: Apache-2.0
"""The ``oidc`` identity provider (access epic athenaeum#3287).

Layering: tier 3, access group.

Reads the claims of a bearer token the network server has ALREADY verified, at
:attr:`~athenaeum.access.vocab.IdentityProof.TOKEN_VERIFIED`. The token-to-key
mapping is :func:`athenaeum.access.serve_auth.verified_asserter` fed to
:func:`athenaeum.models.asserter_identity_key`, so a token and an ``asserter``
block for the same person give equal keys. No role, group, audience or scope
claim is read. The client id comes from ``azp`` (else ``client_id``) and the
expiry from ``exp``.
"""

from __future__ import annotations

from athenaeum.access.providers.base import Authenticated, Evidence, _Principal
from athenaeum.access.serve_auth import verified_asserter
from athenaeum.access.vocab import IdentityProof
from athenaeum.models import asserter_identity_key

__all__ = ["OidcProvider"]


class OidcProvider(_Principal):
    """The principal of an already-verified bearer token."""

    def authenticate(self, evidence: Evidence) -> Authenticated | None:
        if not isinstance(evidence, Evidence) or evidence.claims is None:
            return None
        claims = evidence.claims
        key = tuple(asserter_identity_key(verified_asserter(claims)))
        if not key:
            return None
        client_id = next(
            (c for c in (claims.get("azp"), claims.get("client_id")) if isinstance(c, str) and c),
            None,
        )
        exp = claims.get("exp")
        expires_at = (
            float(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
        )
        return Authenticated(
            identity_key=key,
            identity_proof=IdentityProof.TOKEN_VERIFIED,
            client_id=client_id,
            expires_at=expires_at,
        )
