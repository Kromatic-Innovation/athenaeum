# SPDX-License-Identifier: Apache-2.0
"""Create the owner's person page and record the owner in config (athenaeum#2652).

Contract: :func:`set_owner` is the ONE code path behind both
``athenaeum owner set`` and ``athenaeum init --owner-name``. It is idempotent
and non-interactive: it creates the owner's person page (through
:class:`athenaeum.models.WikiEntity`, the same writer model the librarian
uses, uid from :func:`athenaeum.models.generate_uid`), then records
``owner.uid`` and the aliases in ``athenaeum.yaml`` via
:func:`write_owner_config`. A second run with the same
arguments writes nothing; a new alias adds only that alias.

Deliberately NOT written: email addresses or phone numbers. Contact data
stays on the excluded surface; this module neither asks for nor stores it.
The page defaults to the ``personal`` access level.

Layering: L3 service. Imports the settings modules (L2),
:mod:`athenaeum.config_core` (L1),
:mod:`athenaeum.models` (L1) and :mod:`athenaeum.storage.filestore` (L0).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from athenaeum import storage
from athenaeum.config_core import _find_top_level_block
from athenaeum.models import (
    WikiEntity,
    generate_uid,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.owner_settings import resolve_owner
from athenaeum.storage import ConflictError, dir_view, load_config, local, read_file

OWNER_PAGE_ACCESS = "personal"

#: Attempts at creating or updating the page when it changes between the read and the write.
_ATTEMPTS = 3


@dataclass
class OwnerSetResult:
    uid: str
    page_path: Path
    page_created: bool = False
    page_aliases_added: list[str] = field(default_factory=list)
    config_changed: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.page_created or bool(self.page_aliases_added) or self.config_changed


def single_word_alias_warning(alias: str) -> str:
    return (
        f"alias {alias!r} is a single word: the owner name matcher ignores "
        "single-word aliases for display-name matching (it only matches an "
        "explicit handle or process-author field), so it will not bind pages "
        "named by it. Use a full name (two or more words) for name matching."
    )


def _find_page(store: storage.StorageFacade, uid: str) -> Path | None:
    wiki = store.directory("wiki")
    # Direct children only: the nested pages of a ``wiki/`` sub-directory are not matches.
    names = sorted(
        meta.key.name
        for meta in dir_view(wiki).pages.list(f"{uid}-", hidden=True)
        if "/" not in meta.key.name
    )
    return wiki / names[0] if names else None


def _read_versioned(path: Path) -> tuple[str, str]:
    """``(text, version)`` of *path*; the text is what ``Path.read_text(encoding="utf-8")``
    returned (universal newlines), and the version is read before the bytes so a write
    that names it never replaces a page that changed in between. A missing file raises
    :class:`FileNotFoundError`."""
    files = dir_view(path.parent).files
    meta = files.meta(path.name)
    data = files.read(path.name)
    if meta is None or data is None:
        raise FileNotFoundError(f"no such file: {path}")
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), meta.version


def write_owner_config(
    knowledge_dir: Path, *, uid: str, aliases: list[str] | None = None
) -> bool:
    """Record ``owner.uid`` and union *aliases* into ``athenaeum.yaml``'s
    top-level ``owner:`` block (issue athenaeum#2652), surgically.

    Same single-block edit as
    :func:`athenaeum.dimension_admin.write_dimensions_config`: only the live
    ``owner:`` block's own line span is replaced (an absent block, or one
    present only as the commented example, is appended at EOF), so every
    comment and every other key elsewhere in the file stays byte-identical.
    Other keys INSIDE an existing ``owner:`` block (``google_contact``,
    ``emails``, ``asserter``) are carried through; only ``uid`` and
    ``aliases`` are touched. An already-set ``uid`` is never replaced, and an
    alias already present is not repeated, so a re-run is a no-op.

    Returns ``True`` when the file was written, ``False`` when it already
    held everything asked for (nothing is written in that case).
    """
    text = local.read_config(knowledge_dir) or ""
    lines = text.splitlines(keepends=True)
    span = _find_top_level_block(lines, "owner")

    current: dict[str, Any] = {}
    if span is not None:
        parsed = yaml.safe_load("".join(lines[span[0] : span[1]]))
        if isinstance(parsed, dict) and isinstance(parsed.get("owner"), dict):
            current = dict(parsed["owner"])

    updated = dict(current)
    if not str(updated.get("uid") or "").strip():
        updated["uid"] = uid
    existing = updated.get("aliases")
    merged = [str(a) for a in existing] if isinstance(existing, list) else []
    for alias in aliases or []:
        if alias.strip() and alias not in merged:
            merged.append(alias)
    if merged:
        updated["aliases"] = merged

    if updated == current:
        return False

    block = yaml.safe_dump(
        {"owner": updated}, sort_keys=False, allow_unicode=True, default_flow_style=False
    )
    if span is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] = lines[-1] + "\n"
        new_text = "".join(lines)
        if new_text and not new_text.endswith("\n\n"):
            new_text += "\n"
        new_text += block
    else:
        new_text = "".join(lines[: span[0]]) + block + "".join(lines[span[1] :])
    local.write_config(knowledge_dir, new_text)
    return True


def set_owner(
    store: storage.StorageFacade,
    name: str,
    aliases: list[str] | None = None,
) -> OwnerSetResult:
    """Create/refresh the owner page and ``owner:`` config block. Idempotent."""
    root = store.directory()
    name = " ".join(name.split())
    if not name:
        raise ValueError("owner name must not be empty")
    extra: list[str] = []
    for a in aliases or []:
        a = " ".join(a.split())
        if a and a != name and a not in extra:
            extra.append(a)

    wiki_root = root / "wiki"
    dir_view(wiki_root).ensure_dir()

    # ``load_config`` tolerates a malformed ``athenaeum.yaml`` (it falls back to
    # defaults), which here would read as "no owner yet" and mint a fresh uid
    # and person page on every run, orphaning the previous one. Refuse before
    # writing anything instead (Seer review on PR athenaeum#2677).
    config_path = root / "athenaeum.yaml"
    config_bytes = read_file(config_path)
    if config_bytes is not None:
        import yaml

        try:
            yaml.safe_load(config_bytes.decode("utf-8"))
        except yaml.YAMLError as exc:
            raise ValueError(
                f"{config_path} is not valid YAML ({exc.__class__.__name__}); "
                "fix it before running `athenaeum owner set` -- nothing was written"
            ) from exc
    owner = resolve_owner(load_config(root))
    uid = (owner or {}).get("uid") or generate_uid()
    warnings = [single_word_alias_warning(a) for a in [name, *extra] if len(a.split()) < 2]

    result = OwnerSetResult(uid=uid, page_path=wiki_root, warnings=warnings)
    for _ in range(_ATTEMPTS):
        page = _find_page(store, uid)
        result.page_path = page or wiki_root
        if page is None:
            private = storage.private_page_with(store, load_config(root), uid)
            if private is not None:
                result.page_path = private
                result.warnings.append(
                    "your page is in a private store; a changed name or alias is recorded in "
                    "athenaeum.yaml only, so add it to the page yourself"
                )
                break
            today = date.today().isoformat()
            entity = WikiEntity(
                uid=uid,
                type="person",
                name=name,
                aliases=extra,
                access=OWNER_PAGE_ACCESS,
                created=today,
                updated=today,
                body=f"# {name}\n\nThe owner of this knowledge base.\n",
                source="manual:athenaeum-owner-set",
            )
            # The page is labelled "personal"; a privacy rule may keep such pages elsewhere.
            meta, _ = parse_frontmatter(entity.render())
            place = storage.place_of_new_page(store, load_config(root), meta)
            if place is not None and not place.private:
                place = None  # a searched store may have other readers; this page is personal
            folder = wiki_root if place is None else place.root
            opaque = place is not None and place.opaque_filenames
            entity = dataclasses.replace(entity, opaque_filename=opaque)
            page = folder / entity.filename
            try:
                # Create only: a page that appeared since the lookup is found again.
                dir_view(folder).files.put(
                    entity.filename, entity.render().encode("utf-8"), expect=None
                )
            except ConflictError:
                continue
            result.page_path = page
            result.page_created = True
            break
        result.page_path = page
        versioned = _read_versioned(page)
        meta, body = parse_frontmatter(versioned[0])
        have = meta.get("aliases")
        have_list = [str(a) for a in have] if isinstance(have, list) else []
        missing = [a for a in extra if a not in have_list]
        if not missing:
            break
        meta["aliases"] = have_list + missing
        meta["updated"] = date.today().isoformat()
        try:
            dir_view(wiki_root).files.put(
                page.name,
                (render_frontmatter(meta) + "\n" + body.lstrip("\n")).encode("utf-8"),
                expect=versioned[1],
            )
        except ConflictError:
            continue
        result.page_aliases_added = missing
        break
    else:
        raise ConflictError(f"the owner page for {uid} kept changing; nothing more was written")

    result.config_changed = write_owner_config(root, uid=uid, aliases=[name, *extra])
    return result
