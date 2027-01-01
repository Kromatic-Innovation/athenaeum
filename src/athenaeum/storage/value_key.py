# SPDX-License-Identifier: Apache-2.0
"""The keyed hash that stands for a value in a record that must not hold it (athenaeum#3999).

The key of the hash is the one the attribution log already uses. This module does not
decide where that key is kept: the caller hands in the function that loads it, because
that function is above this package. A key that cannot be read, or is not a key, gives
``None``, and the caller then treats every value as undecided.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Callable

from athenaeum.contact_patterns import normalize_identifier

__all__ = ["ValueKey", "check_of", "open_value_key"]

_KEY_BYTES = 32


def _digest(secret: bytes, value: str) -> str:
    return hmac.new(secret, normalize_identifier(value).encode("utf-8"), hashlib.sha256).hexdigest()


class ValueKey:
    """Turns a value into its keyed hash. Never shows the key.

    *stored* is false for a stand-in made because the store's key cannot be used: its
    hashes mean nothing to a later run, so they are not written down.
    """

    __slots__ = ("_secret", "stored")

    def __init__(self, secret: bytes, *, stored: bool = True) -> None:
        self._secret = secret
        self.stored = stored

    def __repr__(self) -> str:
        return "ValueKey(...)"

    def of(self, value: str) -> str:
        """The hash of *value*: the same one ``pii_attribution.value_key_for`` gives."""
        return _digest(self._secret, value)

    def exact(self, value: str) -> str:
        """A hash of *value* as it is written, for text that must be given back unchanged."""
        text = b"exact\0" + value.encode("utf-8")
        return hmac.new(self._secret, text, hashlib.sha256).hexdigest()

    def page_id(self, *about: object) -> str:
        """The repeatable id of a page made from *about*, such as a uid that was flagged."""
        return self.exact("\0".join(["page", *map(str, about)]))[:16]

    def seal(self, text: str) -> str:
        """A seal only who has the key can make for *text*. It is another function than the
        hashes above: those of values a note brings are written down for everybody to read."""
        return hashlib.blake2b(
            text.encode("utf-8"), key=self._secret, digest_size=32, person=b"clears-seal"
        ).hexdigest()


def open_value_key(load: Callable[[], bytes]) -> ValueKey | None:
    """The store's :class:`ValueKey`, or ``None`` when *load* gives no usable key."""
    try:
        secret = load()
    except (OSError, ValueError):
        return None
    if not isinstance(secret, bytes) or len(secret) != _KEY_BYTES:
        return None
    return ValueKey(secret)


def check_of(record_id: str, value: str) -> str:
    """A hash of *value* that only means something beside the card *record_id*.

    It lets a card find its value in a contact record without the store's key. It is
    written to the card only, which lies in the same private place as the value.
    """
    return _digest(record_id.encode("utf-8"), value)
