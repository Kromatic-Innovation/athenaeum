# SPDX-License-Identifier: Apache-2.0
"""The wiki index page, ``wiki/_index.md``: one scan of the pages, one write.

A routine that adds or removes pages calls :func:`rebuild_index` afterwards. It lives
here, below :mod:`athenaeum.librarian`, so that such a routine need not import the
orchestrator (athenaeum#3330). The search index is a different thing:
:func:`athenaeum.librarian.reindex` rebuilds that one.

Layering: tier 6 routine.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from athenaeum import storage as _storage
from athenaeum.models import RETIRED_STATUS, parse_frontmatter_selective
from athenaeum.storage import MISSING, root_arg
from athenaeum.storage import local as _storage_local

__all__ = ["rebuild_index"]

from athenaeum.stricter_note import label_rule

log = logging.getLogger(__name__)

_STORAGE_REFUSALS = (
    _storage.BackendKeyError,
    _storage.ConflictError,
    _storage_local.LocalRefusal,
)


def _read_text(path: Path) -> str:
    """The text of the page at *path* (UTF-8, universal newlines); ``OSError`` if none."""
    try:
        data = _storage.read_file(path)
    except _STORAGE_REFUSALS as exc:
        raise OSError(str(exc)) from exc
    if data is None:
        raise FileNotFoundError(2, "No such file or directory", str(path))
    text = data.decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def rebuild_index(
    store: _storage.StorageFacade = MISSING,
    *,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> None:
    """Rebuild _index.md from all entity pages in the wiki."""
    wiki_root = root_arg(store, "wiki_root", location=location)
    from datetime import date

    # athenaeum#4490: this list is one file for every reader, so it does not name a
    # page whose label is stricter than text with none.
    rule = label_rule(config, wiki_root.parent)
    by_type: dict[str, list[tuple[str, str, str]]] = {}
    for _listed in _storage.dir_view(wiki_root).files.list(
        "", recursive=False, pattern="*.md"
    ):
        fpath = wiki_root / _listed.key.name
        if fpath.name.startswith("_"):
            continue
        try:
            text = _read_text(fpath)
        except (OSError, UnicodeDecodeError):
            continue
        # Issue athenaeum#2178: only uid/name/type feed this scan (unlike
        # EntityIndex, this reads meta["type"] directly rather than through
        # resolve_page_type, so "metadata" is deliberately not requested) --
        # a selective parse skips constructing every other frontmatter key.
        if rule is not None and rule.restricts(rule.read(text)):
            continue
        meta, _ = parse_frontmatter_selective(text, {"uid", "name", "type", "status"})
        if not meta or not meta.get("name"):
            continue
        # Issue athenaeum#3560: a reversibly retired page leaves the index.
        if meta.get("status") == RETIRED_STATUS:
            continue
        etype = str(meta.get("type", "unknown"))
        uid = str(meta.get("uid", ""))
        name = str(meta.get("name", fpath.stem))
        by_type.setdefault(etype, []).append((name, uid, fpath.name))

    lines = [
        "# Knowledge Wiki Index",
        "",
        "Auto-maintained by the knowledge librarian. Lists all entity pages",
        "grouped by type.",
        "",
        f"_Last updated: {date.today().isoformat()}_",
        f"_Total entities: {sum(len(v) for v in by_type.values())}_",
        "",
    ]
    for etype in sorted(by_type.keys()):
        lines.append(f"## {etype.title()}")
        lines.append("")
        for name, uid, filename in sorted(by_type[etype], key=lambda x: x[0].lower()):
            label = f"`{uid}` " if uid else ""
            lines.append(f"- {label}[{name}]({filename})")
        lines.append("")

    from athenaeum.store_decisions import open_store_scope

    # The run-level file write is gated by the open store of the knowledge root, the
    # parent of the wiki directory (athenaeum#3859).
    with open_store_scope(wiki_root.parent, config):
        _storage.dir_view(wiki_root).files.put("_index.md", "\n".join(lines).encode("utf-8"))
    log.info(
        "Rebuilt _index.md with %d entities", sum(len(v) for v in by_type.values())
    )
