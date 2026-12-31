# SPDX-License-Identifier: Apache-2.0
"""The ids a remote caller sees in the review queue.

The id a remote caller sees is made from the stored one with the store's own key, and says
nothing about the item (:class:`RemoteIds`). It stands in the fields the engine fills with an
id. In a text there is one fixed marker for every id (:mod:`athenaeum.shown_text`). Files and
local output keep the stored ids.

:func:`athenaeum.decision_ids.stored_id` finds the stored id for a shown one, for an answer.

Without a key no id is shown. A read never makes the key.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from typing import Any

from athenaeum import pii_attribution, storage
from athenaeum.shown_text import ID_WITHHELD, text_view

log = logging.getLogger(__name__)

__all__ = [
    "SHOWN_ID",
    "RemoteIds",
    "make_key",
    "open_remote_ids",
]

#: Letters only, so that no detector takes a part of it for a number.
SHOWN_ID = re.compile(r"rid-[a-p]{24}")
_LETTERS = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
#: The fields of an item, and of its ``payload``, that the engine fills with an id.
_ITEM_IDS = frozenset({"id", "decision_id", "merge_id", "proposal_id"})
#: The same for a hash of a value or a text. It is not shown.
_ITEM_HASHES = frozenset({"key_fingerprint", "content_hash", "hash"})
#: Fields of an item that are made from what the caller is shown of it, or that name a page.
_AS_IT_IS = frozenset({"fingerprint", "digest_id", "uid"})
class RemoteIds:
    """Turns stored ids into the ones a remote caller sees. Never shows the key."""

    def __init__(self, secret: bytes | None) -> None:
        self._secret = secret

    def of(self, stored: str) -> str | None:
        """What stands for *stored*, or ``None`` without a key. A shown id stays as it is."""
        if SHOWN_ID.fullmatch(stored):
            return stored
        if self._secret is None:
            return None
        text = f"queue-id\0{stored}".encode("utf-8", "surrogateescape")
        digest = hmac.new(self._secret, text, hashlib.sha256).hexdigest()
        return "rid-" + digest[:24].translate(_LETTERS)

    def shown(self, node: Any) -> Any:
        """One item of a listing, or a text of one, as a remote caller is shown it.

        Only the fields the engine fills with an id get a keyed one. No id is looked for in
        a text: what a caller typed comes back changed by the text alone.
        """
        if not isinstance(node, dict):
            return text_view(node)

        def fields(part: dict[Any, Any]) -> dict[Any, Any]:
            out = text_view(part)
            for name, value in part.items():
                if not isinstance(value, str) or not value:
                    continue
                if name in _ITEM_IDS:
                    out[name] = self.of(value)
                elif name in _ITEM_HASHES:
                    out[name] = ID_WITHHELD
                elif name in _AS_IT_IS:
                    out[name] = value
            return out

        shown = fields(node)
        if isinstance(node.get("payload"), dict):
            shown["payload"] = fields(node["payload"])
        return shown


def open_remote_ids(store: storage.StorageFacade, config: dict[str, Any] | None) -> RemoteIds:
    """The :class:`RemoteIds` of *store*, for a caller who may read its key. Reads only."""
    return RemoteIds(pii_attribution.stored_key(store, config))


def make_key(store: storage.StorageFacade, config: dict[str, Any] | None) -> None:
    """Make the key of *store* when it has none, for a step that may write there: the start
    of a server, or a question raised from elsewhere. A failure is logged, and then a remote
    caller is shown no ids."""
    try:
        pii_attribution.value_context(store, config)
    except (OSError, ValueError, storage.local.LocalRefusal, storage.AttributionKeyError) as exc:
        log.warning(
            "queue ids: this store has no usable key (%s); a remote caller sees no ids",
            type(exc).__name__,
        )
