# SPDX-License-Identifier: Apache-2.0
"""Queue live pages named after a generic heading for recompile (issue athenaeum#3538).

The create path (:func:`athenaeum.tiers.validate_create_name`) now refuses to
mint a page named ``Open Questions``, ``Summary`` and the like, but pages
minted before that gate may already exist, and each is a grab-bag of unrelated
sections. This module is the repair MECHANISM: it scans active pages for a
``name:`` that is a configured generic heading
(:func:`athenaeum.generic_headings.is_generic_heading_name`) and, on request,
sets ``needs_split: true`` on each. That flag is what
:func:`athenaeum.page_recompile.find_recompile_candidates` reads, so a flagged
page enters the ordinary page-recompile pipeline, whose move and attach
actions re-home each section onto the page it belongs to. Retiring the emptied
page, with inbound-link repointing, is the existing ``athenaeum retire`` step.

Read-only by default; :func:`flag_generic_heading_pages` is the only writer and
the caller must hold the run lock. Idempotent: an already-flagged page is
reported and not rewritten. Makes no LLM call.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from athenaeum.frontmatter_edit import set_frontmatter_scalar
from athenaeum.generic_headings import is_generic_heading_name
from athenaeum.models import has_unreadable_frontmatter, parse_frontmatter
from athenaeum.page_recompile import NEEDS_SPLIT_KEY, decode_page_text
from athenaeum.page_relations import is_inactive_relation_target
from athenaeum.storage import dir_view


@dataclass(frozen=True)
class GenericHeadingPage:
    """One active page whose name is a generic heading."""

    path: Path
    uid: str
    name: str
    already_flagged: bool


def find_generic_heading_pages(
    wiki_dir: str, config: dict[str, Any] | None = None
) -> list[GenericHeadingPage]:
    """Active pages whose ``name:`` is a configured generic heading, sorted by filename.

    *wiki_dir* is a plain string path: a ``Path`` here would put the function in the frozen
    cross-lane signature set.
    """
    wiki_root = Path(wiki_dir)
    found: list[GenericHeadingPage] = []
    view = dir_view(wiki_root)
    for fname in sorted(m.key.name for m in view.pages.list(hidden=True) if "/" not in m.key.name):
        raw = view.pages.read(fname)
        if raw is None:
            continue
        try:
            text = decode_page_text(raw)
        except UnicodeDecodeError:
            continue
        meta, _body = parse_frontmatter(text)
        if not isinstance(meta, dict) or is_inactive_relation_target(meta):
            continue
        name = meta.get("name")
        if not isinstance(name, str) or not is_generic_heading_name(name, config):
            continue
        found.append(
            GenericHeadingPage(
                path=wiki_root / fname,
                uid=str(meta.get("uid") or ""),
                name=name,
                already_flagged=meta.get(NEEDS_SPLIT_KEY) is True,
            )
        )
    return found


def flag_generic_heading_pages(pages: list[GenericHeadingPage]) -> int:
    """Set ``needs_split: true`` on each not-yet-flagged page; return how many were written.

    Rewrites only that one frontmatter line. The caller holds the run lock.
    """
    written = 0
    for page in pages:
        if page.already_flagged:
            continue
        view = dir_view(page.path.parent)
        raw = view.pages.read(page.path.name)
        if raw is None:
            continue
        text = decode_page_text(raw)
        if not text.startswith("---\n") or has_unreadable_frontmatter(text):
            continue
        end = text.find("\n---\n", 4)
        if end == -1:
            continue
        fm = set_frontmatter_scalar(text[4:end], NEEDS_SPLIT_KEY, "true")
        view.pages.put(page.path.name, (f"---\n{fm}{text[end:]}").encode("utf-8"))
        written += 1
    return written
