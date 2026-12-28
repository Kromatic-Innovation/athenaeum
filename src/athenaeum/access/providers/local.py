# SPDX-License-Identifier: Apache-2.0
"""The ``local`` identity provider (access epic athenaeum#3287).

Layering: tier 3, access group.

Returns the installation identity when one exists, else the key of
``owner.asserter`` (what the provider returned before installation keys), at
:attr:`~athenaeum.access.vocab.IdentityProof.LOCAL_ACCOUNT`; ``None`` when
neither is present. The installation lookup is injectable; by default it calls
``athenaeum.access.install_key.installation_id_if_present`` when that module
exists and treats its absence as "no installation identity".
"""

from __future__ import annotations

import importlib
from collections.abc import Callable

from athenaeum.access.providers.base import Authenticated, Evidence, _Principal
from athenaeum.access.vocab import IdentityProof
from athenaeum.models import asserter_identity_key
from athenaeum.owner_settings import resolve_owner_asserter

__all__ = ["LocalProvider", "default_installation_lookup"]

InstallationLookup = Callable[[], "tuple[str, str] | None"]


def default_installation_lookup() -> tuple[str, str] | None:
    """The installation identity, or ``None`` (no module, no function, no key)."""
    try:
        module = importlib.import_module("athenaeum.access.install_key")
    except ModuleNotFoundError as exc:
        # Only the module itself being absent means "no installation key"; a
        # dependency missing inside it must surface, not silently swap identity.
        if exc.name != "athenaeum.access.install_key":
            raise
        return None
    lookup = getattr(module, "installation_id_if_present", None)
    if lookup is None:
        return None
    found = lookup()
    return (str(found[0]), str(found[1])) if found else None


class LocalProvider(_Principal):
    """The install's own identity."""

    def __init__(self, installation_lookup: InstallationLookup | None = None) -> None:
        self._lookup = installation_lookup or default_installation_lookup

    def authenticate(self, evidence: Evidence) -> Authenticated | None:
        if not isinstance(evidence, Evidence):
            return None
        installed = self._lookup()
        if installed:
            return Authenticated(tuple(installed), IdentityProof.LOCAL_ACCOUNT)
        key = tuple(asserter_identity_key(resolve_owner_asserter(evidence.config)))
        if not key:
            return None
        return Authenticated(key, IdentityProof.LOCAL_ACCOUNT)
