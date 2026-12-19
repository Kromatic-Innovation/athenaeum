# SPDX-License-Identifier: Apache-2.0
"""The shape of a store id — tier 0 foundation.

A store id is ``st_`` followed by 12 lowercase RFC 4648 base32 characters.
:mod:`athenaeum.store_access` mints them; :func:`is_store_id` checks the shape
for every module that reads one back, so it lives here, below all of them.
"""

from __future__ import annotations

import re

#: Lowercase RFC 4648 base32: ``a-z`` and ``2-7``. 32 symbols, so 12 characters
#: carry 60 random bits.
STORE_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
STORE_ID_LEN = 12
_STORE_ID_RE = re.compile(rf"^st_[{STORE_ID_ALPHABET}]{{{STORE_ID_LEN}}}$")


def is_store_id(value: object) -> bool:
    """True when *value* has the shape of a store id."""
    return isinstance(value, str) and _STORE_ID_RE.match(value) is not None


__all__ = ["STORE_ID_ALPHABET", "STORE_ID_LEN", "is_store_id"]
