# SPDX-License-Identifier: Apache-2.0
"""Answers that no pass could ever apply, closed with a reason (athenaeum#4242).

One row per closed answer in ``wiki/_answers_closed.jsonl``. The answered
block is in the pending-questions archive; this is what the digest lists, so a
closed answer is never silent.

Layering: L3; imports the storage seam and the clock only.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from athenaeum import storage

ANSWERS_CLOSED_LEDGER_FILENAME = "_answers_closed.jsonl"

#: How long a closed answer stays in the digest.
LISTED_DAYS = 7


def record_closed_answer(
    wiki_dir: Path, *, answer_id: str, entity: str, reason: str, closed_at: str
) -> None:
    """Append one closed answer. A repeat of an id is dropped on read."""
    row = {"id": answer_id, "entity": entity, "reason": reason, "closed_at": closed_at}
    storage.append_file(
        wiki_dir / ANSWERS_CLOSED_LEDGER_FILENAME,
        (json.dumps(row, sort_keys=True) + "\n").encode("utf-8"),
        whole_lines=True,
    )


def read_closed_answers(wiki_dir: Path) -> list[dict[str, Any]]:
    """Every closed answer, each id once, oldest first."""
    raw = storage.read_file(wiki_dir / ANSWERS_CLOSED_LEDGER_FILENAME)
    if raw is None:
        return []
    rows: dict[str, dict[str, Any]] = {}
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
            rows.setdefault(str(row["id"]), row)
        except (ValueError, KeyError, TypeError):
            continue  # a torn line
    return list(rows.values())


def recent(rows: list[dict[str, Any]], *, now: datetime) -> list[dict[str, Any]]:
    """Those of *rows* closed in the last :data:`LISTED_DAYS`."""
    since = (now - timedelta(days=LISTED_DAYS)).date().isoformat()
    return [r for r in rows if str(r.get("closed_at", ""))[:10] >= since]
