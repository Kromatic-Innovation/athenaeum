# SPDX-License-Identifier: Apache-2.0
"""Signing a record of a separately held store (athenaeum#3300).

Split from :mod:`athenaeum.access.arrival` so the source-label stamper
(:mod:`athenaeum.access.source`) can sign without importing the arrival check, which
imports the stamper's label helpers and the writers registry (that would close an import
cycle). :mod:`athenaeum.access.arrival` re-exports these names and checks what this
module signs.

The core is ``store_id``, ``signed_at``, ``content_digest``, the full installation
fingerprint, ``writer_seq`` and ``request_id``; the signature is the installation key's
over :data:`RECORD_DOMAIN` plus the canonical JSON of the core. ``writer_seq`` is above
the counter kept here (a machine-local state file, one number per installation and store)
and above every number the first-seen writers registry observed under this installation's
own key in that store (:mod:`athenaeum.access.writers` keeps that ledger; it is read here
by its kind name, not imported, because that module imports the authorizer that imports the
stamper).

Layering: L3 (access). Imports the install key and :mod:`athenaeum.storage.local` only.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from athenaeum.access import install_key
from athenaeum.storage import local

_LOGGER = logging.getLogger(__name__)

__all__ = ["RECORD_DOMAIN", "canonical_core", "next_writer_seq", "sign_record"]

#: Prefix of the bytes a record core is signed over (after the install key's own prefix).
RECORD_DOMAIN = b"athenaeum-record-core-v1\0"

_SEQ_STATE = "access_writer_seq"
_SEQ_LOCK = "access_writer_seq_lock"
#: The clone ledger of :mod:`athenaeum.access.writers`: rows ``{type: seen, store, fp, seq, ...}``.
_CLONE_LEDGER = "writers_clone_ledger"


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _as_doc(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _observed_seqs(store_id: str, fingerprint: str, cache_dir: Path | str | None) -> list[int]:
    """Every ``writer_seq`` the clone ledger saw under *fingerprint* in *store_id*.

    Raises :class:`ValueError` (or ``OSError``) when the ledger cannot be read, so a caller
    that must not reuse a number fails closed.
    """
    return [
        int(r["seq"])
        for r in local.ledger(_CLONE_LEDGER, cache_dir=cache_dir).read()
        if isinstance(r, dict)
        and r.get("type") == "seen"
        and r.get("store") == store_id
        and r.get("fp") == fingerprint
        and isinstance(r.get("seq"), int)
    ]


def _next(remembered: int, observed: list[int]) -> int:
    """A number above *remembered* and every one in *observed*."""
    return max([remembered, *observed]) + 1


def canonical_core(core: Mapping[str, Any]) -> bytes:
    """The bytes a core is signed over (after :data:`RECORD_DOMAIN`): sorted, compact JSON."""
    return json.dumps(dict(core), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def next_writer_seq(store_id: str, *, cache_dir: Path | str | None = None) -> int:
    """The ``writer_seq`` the next signature in *store_id* would carry (1 on the first).

    Above the counter kept here and every number observed under this installation's key
    in the store. Read only: :func:`sign_record` is what advances the counter.
    """
    fp = install_key.installation_id(cache_dir)[1]
    current = local.state(_SEQ_STATE, cache_dir=cache_dir).get()
    return _next(
        _seq_of(current.value if current is not None else None, fp, store_id),
        _observed_seqs(store_id, fp, cache_dir),
    )


def _seq_of(doc: Any, fingerprint: str, store_id: str) -> int:
    entry = doc.get(fingerprint) if isinstance(doc, dict) else None
    value = entry.get(store_id) if isinstance(entry, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def sign_record(
    label: Mapping[str, Any], *, cache_dir: Path | str | None = None
) -> dict[str, Any] | None:
    """The ``signed`` block for *label* (a held store's label), or ``None`` when unsigned.

    The core copies ``store_id``, ``signed_at``, ``content_digest`` and ``request_id`` from
    *label* and adds the installation's full fingerprint and the next ``writer_seq`` for
    (this installation, ``store_id``). The counter is advanced only after the signature
    succeeded, under a lock. A revoked key, an unreadable key ledger or an unwritable
    counter gives ``None`` and a logged warning: the item is then written unsigned, which a
    receiver quarantines. It never raises.
    """
    try:
        store_id = label["store_id"]
        with local.lock(_SEQ_LOCK, cache_dir=cache_dir):
            fp = install_key.installation_id(cache_dir)[1]
            pub = install_key.public_key(cache_dir)
            state = local.state(_SEQ_STATE, cache_dir=cache_dir)
            current = state.get()
            doc = _as_doc(current.value if current is not None else None)
            # Above every number remembered here and every one observed under this key in the
            # store, so a number is never reused (athenaeum#3301).
            seq = _next(_seq_of(doc, fp, store_id), _observed_seqs(store_id, fp, cache_dir))
            core = {
                "store_id": store_id,
                "signed_at": label["signed_at"],
                "content_digest": label["content_digest"],
                "fingerprint": fp,
                "writer_seq": seq,
                "request_id": label["request_id"],
            }
            sig = install_key.sign(RECORD_DOMAIN + canonical_core(core), cache_dir)
            per_store = _as_doc(doc.get(fp))
            per_store[store_id] = seq
            state.put({**doc, fp: per_store}, expect=local.ANY)
    except (
        install_key.InstallKeyError,
        OSError,
        ValueError,
        KeyError,
        local.LocalRefusal,
    ) as exc:
        _LOGGER.warning(
            "raw item for a held store is written unsigned (%s): receivers will quarantine it",
            type(exc).__name__,
        )
        return None
    return {"core": core, "public_key": _b64(pub), "sig": _b64(sig)}
