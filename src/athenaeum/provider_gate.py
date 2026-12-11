# SPDX-License-Identifier: Apache-2.0
"""Which model providers a routine may send the compiled store's content to (athenaeum#3297).

The provider module imports no access code, so a routine that builds a client
asks here and passes the answer as ``allowed_providers=`` to
:func:`athenaeum.provider.build_llm_client`. One helper, so every routine
resolves the store the same way: the store at the default storage location.

Layering: L4 (records). Imports the access facade, the provider module's
provider list and the storage facade.
"""

from __future__ import annotations

from typing import Any

from athenaeum import storage as _storage
from athenaeum.provider import VALID_PROVIDERS

__all__ = ["store_allowed_providers"]


def store_allowed_providers(config: dict[str, Any] | None) -> tuple[str, ...]:
    """The providers the compiled store's content may be sent to.

    The store at the default storage location: its ``llm`` list, every provider
    when it has none, when no ``access:`` block names the location, or for an
    install with no ``access:`` block at all.
    """
    from athenaeum import access

    return access.allowed_providers(
        f"loc:{_storage.DEFAULT_ADAPTER_NAME}", universe=VALID_PROVIDERS, config=config
    )
