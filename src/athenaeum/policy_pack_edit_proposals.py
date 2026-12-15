# SPDX-License-Identifier: Apache-2.0
"""Policy-pack-edit proposal ledger reader (athenaeum#719 Plan step 6).

Policy-pack edits are proposal-only and never auto-applied: a policy change
is an irreversible-class decision. This module reads the
``wiki/_policy_pack_edit_proposals.jsonl`` sidecar so a pending proposal
surfaces in the decision queue (:mod:`athenaeum.decisions`).

Nothing in this codebase writes that ledger any more. The drafting entry
point and its ``librarian.policy_pack_edit_proposals_enabled`` switch were
removed (athenaeum#3380): no detector for the trigger ever existed, so the
drafter was reachable only from its own tests. A future detector would
re-add a drafter; the proposal diff is carried as plain data, never a live
:class:`athenaeum.erasure.RetentionPack`, and this module deliberately does
NOT import :mod:`athenaeum.erasure`.

Layering: L4 domain/pipeline module. Imports only :mod:`athenaeum.storage` at
module scope.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.ledger_records import resolved_ids as _resolved_ids
from athenaeum.storage import local as _local_storage

log = logging.getLogger(__name__)

#: Schema version stamped on every ledger record.
POLICY_PACK_EDIT_PROPOSALS_LEDGER_VERSION = 1

#: Sidecar filename under ``wiki_root``.
POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME = "_policy_pack_edit_proposals.jsonl"

#: Record kinds. This module only reads; nothing in this codebase writes the ledger.
PROPOSAL_KIND = "proposal"
APPROVE_KIND = "approve"
REJECT_KIND = "reject"


def default_policy_pack_edit_proposals_ledger_path(
    store: storage.StoreArg | None = None,
    *,
    wiki_root: storage.LegacyWikiRoot = None,
) -> Path:
    """Default ledger path: ``<wiki_root>/_policy_pack_edit_proposals.jsonl``."""
    wiki_dir = storage.legacy_path(
        storage.merge_legacy(store, kind="wiki_root", wiki_root=wiki_root), "wiki_root"
    )
    return Path(wiki_dir) / POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME


def read_policy_pack_edit_proposals_ledger(
    store: storage.StoreArg | None = None,
    *,
    ledger_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[dict[str, Any]]:
    """Read every well-formed ledger record, tolerating a torn trailing line."""
    target = (
        ledger_path
        if ledger_path is not None
        else default_policy_pack_edit_proposals_ledger_path(store, wiki_root=wiki_root)
    )
    try:
        raw_bytes = storage.read_file(target)
    except (OSError, _local_storage.LocalRefusal, storage.BackendKeyError):
        return []
    if raw_bytes is None:
        return []
    raw_text = raw_bytes.decode("utf-8")
    records: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def list_pending_policy_pack_edit_proposals(
    store: storage.StoreArg | None = None,
    *,
    ledger_path: Path | None = None,
    wiki_root: storage.LegacyWikiRoot = None,
) -> list[dict[str, Any]]:
    """Drafted policy-pack-edit proposals awaiting ratification."""
    records = read_policy_pack_edit_proposals_ledger(
        store, ledger_path=ledger_path, wiki_root=wiki_root
    )
    resolved = _resolved_ids(records)
    return [
        r for r in records if r.get("kind") == PROPOSAL_KIND and str(r.get("id")) not in resolved
    ]


__all__ = [
    "POLICY_PACK_EDIT_PROPOSALS_LEDGER_VERSION",
    "POLICY_PACK_EDIT_PROPOSALS_LEDGER_FILENAME",
    "PROPOSAL_KIND",
    "APPROVE_KIND",
    "REJECT_KIND",
    "default_policy_pack_edit_proposals_ledger_path",
    "read_policy_pack_edit_proposals_ledger",
    "list_pending_policy_pack_edit_proposals",
]
