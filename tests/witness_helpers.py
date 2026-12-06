# SPDX-License-Identifier: Apache-2.0
"""Test-only access to ``athenaeum_witness`` internals (issue athenaeum#3307).

athenaeum's SOURCE may use only ``athenaeum_witness.__all__``
(``tests/test_witness_public_api_only.py``). Tests are allowed further in,
because building a ledger in a given shape (a hand-made anchor line, a line
signed under a certificate claiming a chosen tier, a tampered partition)
needs the package's own writer. Every such reach goes through this module,
so a change to those internals is fixed in one place.
"""

from __future__ import annotations

import base64
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from athenaeum_witness import anchor, canon, signing
from athenaeum_witness import ledger as _ledger
from athenaeum_witness.harness import claude_code

__all__ = [
    "HOOK_VERSION",
    "anchor",
    "append_line",
    "canon",
    "claude_code",
    "device_key",
    "iter_lines",
    "key_registry",
    "list_partitions",
    "registry_entry",
    "Segment",
    "signed_turn",
    "unprotected",
]

#: ``hook_version`` for hand-built lines.
HOOK_VERSION = "athenaeum-witness 0.2.0rc1"

iter_lines = _ledger._iter_lines
list_partitions = _ledger.list_partitions


def append_line(d: Path, **kwargs: Any) -> Any:
    """``athenaeum_witness.ledger.append_line`` accepting the v1 keyword
    names (``harness``/``harness_version``) as well as ``host_app``/
    ``host_version``, with ``host_version``/``hook_version`` defaulted."""
    if "harness" in kwargs:
        kwargs.setdefault("host_app", kwargs.pop("harness"))
    if "harness_version" in kwargs:
        kwargs.setdefault("host_version", kwargs.pop("harness_version"))
    kwargs.setdefault("host_app", "claude-code")
    kwargs.setdefault("host_version", "")
    kwargs.setdefault("hook_version", HOOK_VERSION)
    return _ledger.append_line(d, **kwargs)


def unprotected(monkeypatch: Any) -> None:
    """Stop new partitions from being marked append-only, so a tamper test
    can rewrite one in place on every host."""
    monkeypatch.setattr(
        _ledger, "_apply_append_only_protection", lambda _p: {"protection": "unsupported"}
    )


def device_key() -> Any:
    """A fresh in-memory Ed25519 device key provider."""
    return signing.RawEd25519KeyProvider(os.urandom(32))


def signed_turn(
    d: Path,
    *,
    device: Any,
    tier: str = "file",
    session: str = "s1",
    not_before: datetime | None = None,
    **turn_kwargs: Any,
) -> Any:
    """Append a ``turn`` line signed by a fresh session key whose
    certificate *device* signed and which claims storage *tier* — the
    record-format-v2 shape the hook writes (``key.cert.storage.tier``)."""
    session_key = signing.RawEd25519KeyProvider(os.urandom(32))
    cert = signing._issue_session_cert(
        device,
        session_key.public_key(),
        session=session,
        ledger_id=_ledger.ensure_ledger_id(d),
        not_before=not_before or datetime.now(UTC),
        tier=tier,
    )
    turn_kwargs.setdefault("kind", "turn")
    return append_line(d, key_provider=session_key, key_cert=cert, session=session, **turn_kwargs)


def registry_entry(device: Any, strength: str) -> dict[str, str]:
    """One ``librarian.witness.keys`` entry enrolling *device* at *strength*."""
    return {
        "public_key": base64.b64encode(device.public_key()).decode("ascii"),
        "strength": strength,
    }


def key_registry(device: Any, strength: str) -> dict[str, Any]:
    """A config dict whose ``librarian.witness.keys`` enrols *device*."""
    return {
        "librarian": {"witness": {"keys": {device.key_id(): registry_entry(device, strength)}}}
    }


clear_append_only_protection_under = _ledger.clear_append_only_protection_under

Segment = _ledger.Segment
