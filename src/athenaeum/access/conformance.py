# SPDX-License-Identifier: Apache-2.0
"""A conformance kit for identity providers (access epic athenaeum#3287).

Layering: tier 3, access group. Imports no test framework: the checks are
plain methods with ``assert``, so a pytest or unittest runner collects them
from a subclass.

A third party tests a provider by subclassing and filling in four members::

    class TestMyProvider(ProviderConformanceTests):
        expected_proof = IdentityProof.HOLDER_ATTESTED

        def make_provider(self):
            return MyProvider()

        def good_evidence(self):
            return Evidence(claims={"iss": "https://idp.example.org", "sub": "u1"})

        def bad_evidence(self):
            return [Evidence(), Evidence(claims={})]

The kit checks that a provider takes verified evidence only (anything that is
not an :class:`~athenaeum.access.providers.Evidence`, a raw token string
included, yields ``None``), returns a well-shaped key, reports the proof level
it declares, and answers ``None`` to bad evidence.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from athenaeum.access.providers.base import Authenticated, Evidence, IdentityProvider
from athenaeum.access.vocab import IdentityProof

__all__ = ["ProviderConformanceTests"]


class ProviderConformanceTests:
    """Subclass, set :attr:`expected_proof`, and override the three factories."""

    #: The proof level the provider reports for good evidence.
    expected_proof: IdentityProof

    def make_provider(self) -> IdentityProvider:
        raise NotImplementedError("override make_provider()")

    def good_evidence(self) -> Evidence:
        raise NotImplementedError("override good_evidence()")

    def bad_evidence(self) -> Sequence[Any]:
        raise NotImplementedError("override bad_evidence()")

    def _good(self) -> Authenticated:
        found = self.make_provider().authenticate(self.good_evidence())
        assert found is not None, "good evidence must authenticate"
        return found

    def test_conforms_to_the_protocol(self) -> None:
        assert isinstance(self.make_provider(), IdentityProvider)

    def test_good_evidence_returns_authenticated(self) -> None:
        assert isinstance(self._good(), Authenticated)

    def test_identity_key_shape(self) -> None:
        key = self._good().identity_key
        assert isinstance(key, tuple) and len(key) >= 2
        assert all(isinstance(part, str) and part.strip() for part in key)

    def test_identity_proof_value(self) -> None:
        proof = self._good().identity_proof
        assert isinstance(proof, IdentityProof)
        assert proof is self.expected_proof

    def test_optional_fields_are_well_typed(self) -> None:
        found = self._good()
        assert found.client_id is None or isinstance(found.client_id, str)
        assert found.client_type is None or isinstance(found.client_type, str)
        assert isinstance(found.scopes, tuple) and all(isinstance(s, str) for s in found.scopes)
        assert found.expires_at is None or isinstance(found.expires_at, (int, float))

    def test_bad_evidence_returns_none(self) -> None:
        bad = list(self.bad_evidence())
        assert bad, "bad_evidence() must supply at least one example"
        for evidence in bad:
            assert self.make_provider().authenticate(evidence) is None

    def test_only_verified_evidence_is_accepted(self) -> None:
        provider = self.make_provider()
        for raw in ("a-raw-bearer-token", b"bytes", {"iss": "x", "sub": "y"}, None):
            assert provider.authenticate(raw) is None  # type: ignore[arg-type]
