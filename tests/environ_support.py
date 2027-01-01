# SPDX-License-Identifier: Apache-2.0
"""Compare environments without handing their values to an assertion (athenaeum#4559)."""

from __future__ import annotations

from collections.abc import Mapping


def changed_names(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """The names that were added, removed or given another value."""
    return sorted(k for k in {*before, *after} if before.get(k) != after.get(k))
