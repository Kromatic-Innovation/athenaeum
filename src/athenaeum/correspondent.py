# SPDX-License-Identifier: Apache-2.0
"""What a raw note's own frontmatter says about its correspondent.

Below :mod:`athenaeum.compile_routing`, which resolves the address to a page and so needs
:mod:`athenaeum.corrections`: a module that corrections itself needs can ask only this.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from athenaeum.models import parse_frontmatter

if TYPE_CHECKING:  # pragma: no cover - typing only
    from athenaeum.models import RawFile

#: Raw-intake frontmatter key naming the correspondent a conversation-summary
#: note is about. This is the PRODUCER's key, not one invented here:
#: voltaire's shipped conversation-intake writer (``src/conversation-intake.ts``,
#: athenaeum#859's agreed submission shape) emits ``correspondent_email`` --
#: already trimmed and lowercased -- on the prose half of every triaged
#: conversation, alongside the ``.jsonl`` correction batch that targets the
#: same address as ``{"type": "person", "handle": {"email": ...}}``.
#:
#: Deliberately NOT a :data:`~athenaeum.registry.SOURCE_HANDLE_KEYS` member
#: and never written to a wiki page: the address's only home is the excluded
#: contacts surface (athenaeum#427/#437). See
#: :data:`athenaeum.corrections_registry.EMAIL_HANDLE_KEY` for the same argument on the
#: correction-target side.
CORRESPONDENT_EMAIL_KEY = "correspondent_email"

#: Companion display-name key from the same producer, optional on its side.
#: Used ONLY to disambiguate which of several created person pages is the
#: correspondent (issue athenaeum#1948) -- never written anywhere.
CORRESPONDENT_NAME_KEY = "correspondent_name"


@dataclass(frozen=True)
class CorrespondentRef:
    """What a raw note's own frontmatter says about its correspondent.

    All three fields empty for the overwhelming majority of raw files, which
    name no correspondent at all -- so this is never an error path, and
    :attr:`address` being empty is the signal to do nothing.
    """

    address: str = ""
    display_name: str = ""
    observed_at: str = ""


def correspondent_from_raw(raw: "RawFile | None") -> CorrespondentRef:
    """Read :data:`CORRESPONDENT_EMAIL_KEY` and friends off *raw*'s frontmatter.

    One parse for all three fields. Neither call can raise at a Tier-3 write
    boundary: ``RawFile.content`` is already cached by then (both transports
    parse it at the top of the file's own processing), and
    ``parse_frontmatter`` is itself fail-open on malformed YAML -- so a note
    whose frontmatter cannot be read yields blanks rather than an exception,
    same as every other frontmatter reader on this path.

    ``observed_at`` falls back to the raw file's own timestamp, then to today.
    The producer always writes ``observed_at`` (the RFC-3339 instant of the
    most recent contact in the cycle), so the first branch is the real one;
    the fallbacks exist so a hand-authored note still records a usable date
    rather than an empty string, which would read back as an unknown
    observation time.
    """
    if raw is None:
        return CorrespondentRef()
    meta, _ = parse_frontmatter(raw.content)
    if not isinstance(meta, dict):
        meta = {}

    def _scalar(key: str) -> str:
        value = meta.get(key)
        if isinstance(value, str):
            return value.strip()
        return str(value).strip() if value is not None else ""

    observed_at = _scalar("observed_at") or raw.timestamp or date.today().isoformat()
    return CorrespondentRef(
        address=_scalar(CORRESPONDENT_EMAIL_KEY),
        display_name=_scalar(CORRESPONDENT_NAME_KEY),
        observed_at=observed_at,
    )
