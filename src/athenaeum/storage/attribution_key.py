# SPDX-License-Identifier: Apache-2.0
"""Reading the key that protects the hashes of contact values, and never making one.

:mod:`athenaeum.storage.attribution_files` decides where the key is kept and moves an old
one there; :mod:`athenaeum.pii_attribution` makes it. This module only reads, so the check
before a page is written (:mod:`athenaeum.storage.hold_net`) can ask it. It is apart from
the first because that one is built on the facade, which has the check.

Layering: tier 3, storage group.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.request_context import AccessDenied
from athenaeum.storage import keep_local, local
from athenaeum.storage.backend import BackendKeyError
from athenaeum.storage.config_file import settings_in_file
from athenaeum.storage.routing import EXCLUDED, WIKI_MARKDOWN_EMBEDDED, chosen_private_root
from athenaeum.storage.wiki_dir import dir_view, in_memory

__all__ = ["KEY_NAME", "AttributionKeyError", "read_attribution_key", "stored_attribution_key"]

KEY_NAME = f"{keep_local.FOLDER}/_key"
_KEY_BYTES = 32


class AttributionKeyError(Exception):
    """The key that protects the hashes of the set-aside values is there and cannot be used.

    Never answered by making another: the set-aside values and the logged hashes match
    the old key only.
    """

    def __init__(self, key: Path, why: str) -> None:
        super().__init__(
            f"{key} is the key behind the hashes of the values set aside, and {why}. No new key "
            "was made, because the values set aside so far would not match it. Restore the "
            "file from a backup, or give this user the right to read and move it, and run "
            "the command again. If the key is lost, move the file out of the store: the next "
            "run makes a new key, and values set aside before then no longer match"
        )


def read_attribution_key(root: Path) -> bytes | None:
    """The key in the folder *root*, ``None`` when there is none.

    Raises:
        AttributionKeyError: a file is there and cannot be read, or does not hold a key.
        AccessDenied: this caller may not read it, as for any other file.
    """
    files = dir_view(root).files
    path = Path(root) / KEY_NAME
    try:
        raw = files.read(KEY_NAME) if files.meta(KEY_NAME) is not None else None
    except AccessDenied:
        raise
    except (OSError, BackendKeyError, local.LocalRefusal) as exc:
        raise AttributionKeyError(path, f"it cannot be read ({type(exc).__name__})") from exc
    if raw is None:
        return None
    try:
        key = bytes.fromhex(raw.decode("utf-8").strip())
    except ValueError:
        key = b""
    if len(key) != _KEY_BYTES:
        raise AttributionKeyError(path, "what it holds is not a key")
    return key


def stored_attribution_key(knowledge_root: Path, config: dict[str, Any] | None) -> bytes | None:
    """The key of the store at *knowledge_root*, ``None`` when it has none.

    Looks where :func:`~athenaeum.storage.attribution_files.attribution_place` would put
    it, then where an earlier version or an earlier setting left it, if nothing has moved
    it yet. Makes, moves and writes nothing.

    Raises: as :func:`read_attribution_key`.
    """
    settings = config or settings_in_file(knowledge_root)
    fallback = EXCLUDED.resolve_root(knowledge_root)
    place = chosen_private_root(settings, knowledge_root) or fallback
    for folder in dict.fromkeys(
        (place, WIKI_MARKDOWN_EMBEDDED.resolve_root(knowledge_root), fallback)
    ):
        # Not asked for where there is none: the caller may have no right on that location.
        if in_memory(folder) or local.probe(folder / KEY_NAME).exists:
            key = read_attribution_key(folder)
            if key is not None:
                return key
    return None
