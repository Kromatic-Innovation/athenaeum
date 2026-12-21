# SPDX-License-Identifier: Apache-2.0
"""Main store on files, a contact vault on memory: a routed field round-trips (athenaeum#3242).

The facade round trip of a routed field already passes (``tests/storage/test_mixed_backends.py``).
What is red is the pipeline: ``remember`` of a routed class must leave nothing of the vault
field on disk and make no direct disk or
process call outside ``athenaeum.storage``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.storage_wave.support import Guard, owner_caller, run_entry

pytestmark = pytest.mark.storage_wave

CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "contacts": {
                "backend": "memory",
                "surface_root": "contacts",
                "sensitive": True,
                "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
            }
        },
        "routes": [{"page_type": "contact", "fields": ["email"], "to": ["contacts"]}],
    }
}
SECRET = b"riley@example.invalid"


def test_routed_field_round_trips_through_remember_with_nothing_on_disk(tmp_path: Path) -> None:
    from athenaeum.mcp_server import remember_write
    from athenaeum.request_context import acting_as

    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    guard = Guard()

    def go() -> None:
        with acting_as(owner_caller()):
            remember_write(
                root / "raw",
                "---\ntype: contact\nemail: riley@example.invalid\n---\nRiley.\n",
                "e2e-session",
                wiki_store=root / "wiki",
                config=CONFIG,
                knowledge_store=root,
            )

    with guard.active():
        error = run_entry(go)
    leaked = [p for p in root.rglob("*") if p.is_file() and SECRET in p.read_bytes()]
    assert not leaked and not guard.disk and not guard.processes, (
        f"leaked={leaked[:3]} disk={guard.disk[:3]} processes={guard.processes[:3]} "
        f"(entry point raised: {error})"
    )
