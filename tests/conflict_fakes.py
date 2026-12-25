# SPDX-License-Identifier: Apache-2.0
"""A fake Gate-2 backend whose ``conflicting`` answers are substantiated."""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import MagicMock

_PAGE_RE = re.compile(r"<page>\s*(.*?)\s*</page>", re.DOTALL)


def conflict_client(payload_json: str) -> MagicMock:
    """Like a plain canned response, except that a ``conflicting`` one states both
    claims and, when it names no passages, quotes the two pages it was shown: a
    conflict that does not is not believed (athenaeum#4158)."""

    def _create(**kwargs: Any) -> MagicMock:
        text = payload_json
        try:
            payload = json.loads(payload_json)
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("content_relation") == "conflicting":
            payload.setdefault("claim_a", "claim of A")
            payload.setdefault("claim_b", "claim of B")
            payload.setdefault("why_incompatible", "one denies the other")
            if not payload.get("conflicting_passages"):
                payload["conflicting_passages"] = _PAGE_RE.findall(
                    kwargs["messages"][0]["content"]
                )
            text = json.dumps(payload)
        response = MagicMock()
        response.content = [MagicMock(text=text)]
        return response

    client = MagicMock()
    client.messages.create.side_effect = _create
    return client
