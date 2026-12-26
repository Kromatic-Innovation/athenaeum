# SPDX-License-Identifier: Apache-2.0
"""Whether the thing an answer is about is really gone (athenaeum#4242).

Closing an answer, or sending a lost note's text back into intake, cannot be
taken back, and a file that is not where it was is usually not gone: a volume is
away, a folder is half synced, a page was renamed. So nothing is called gone
until the same absence has been seen on two passes at least
:data:`SIGHTING_HOURS` apart while every place it could be still holds nearly
everything it held the first time. Anything that cannot be seen clearly is
unknown, which never counts.

The first sighting is written into the held line of the answer itself.

Layering: L3; imports storage, models, the settings and the store boundary.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from athenaeum import storage
from athenaeum.config import resolve_extra_intake_roots
from athenaeum.models import aliases_of, has_unreadable_frontmatter, parse_frontmatter, slugify
from athenaeum.storage import local
from athenaeum.storage.routing import EXCLUDED, available_adapters
from athenaeum.store_boundary import extra_surface_roots

SIGHTING_HOURS = 24
#: The share of the files a place held at the first sighting it must still hold.
KEPT_SHARE = 0.9

_SIGHTING_RE = re.compile(r"seen missing since (?P<since>\S+) \(files (?P<counts>[^)]*)\)")
_UID_SLUG_RE = re.compile(r"^(?P<uid>[0-9a-f]{6,})-(?P<rest>.+)$")
# Where the engine's own notes go: they grow, so they say nothing about loss.
_ENGINE_FOLDERS = ("answers/", "question-answers/")
_UNREADABLE = (storage.BackendKeyError, local.LocalRefusal, OSError, UnicodeDecodeError)


class Places:
    """Everywhere an answer's subject could be, as it stood before the pass wrote.

    *raw* and *wiki* are the store's two folders. Whether each place is there is
    decided now, once; what it holds is listed only if something is missing.
    """

    def __init__(
        self,
        store: storage.StorageFacade,
        config: dict[str, Any] | None,
        *,
        raw: Path,
        wiki: Path,
        location: str | None = None,
    ) -> None:
        self.raw, self.wiki = raw, wiki
        roots = {"raw": raw, "wiki": wiki}
        for number, root in enumerate(extra_surface_roots(store, config, location=location)):
            roots[f"surface{number}"] = root
        for number, root in enumerate(resolve_extra_intake_roots(raw.parent, config)):
            roots[f"intake{number}"] = root
        self.intake = [root for name, root in roots.items() if name.startswith("intake")]
        # (the place it matters to, what to call it)
        self._away = [(name, name) for name, root in roots.items() if not _listable(root)]
        for root in resolve_extra_intake_roots(raw.parent, config, include_missing=True):
            # A folder inside raw/ that is not there yet is normal; one outside it
            # that cannot be read may hold the note (a volume that is away).
            if raw not in root.parents and not _listable(root):
                self._away.append(("raw", f"the intake folder {root.name}"))
        # A declared surface that is not indexed is still a place a page can be.
        # The pages of a sensitive one are never read, only their file names.
        sensitive: set[str] = set()
        for adapter_name, adapter in available_adapters(config).items():
            root = adapter.resolve_root(raw.parent)
            if root == wiki or wiki in root.parents:
                continue
            name = next((n for n, r in roots.items() if r == root), f"surface-{adapter_name}")
            if adapter.sensitive:
                sensitive.add(name)
                if adapter_name == EXCLUDED.name and not local.probe(root).exists:
                    continue  # the built-in one is only made when first used
            if name not in roots:
                roots[name] = root
                if not _listable(root):
                    self._away.append((name, name))
        self._sensitive = sensitive
        self._roots = roots
        self._files: dict[str, list[str]] = {}
        self._counted: dict[str, list[str]] = {}
        self._pages: tuple[set[str], set[str], str] | None = None

    def every_file(self, name: str) -> list[str]:
        """The relative paths of every file under the place called *name*."""
        if name not in self._files:
            root = self._roots.get(name)
            found: list[str] = []
            if root is not None and _listable(root):
                try:
                    listed = storage.dir_view(root).files.list(recursive=True)
                    found = [meta.key.name for meta in listed]
                except (storage.AccessDenied, local.LocalRefusal, storage.BackendKeyError):
                    raise
                except OSError:
                    # A folder under it cannot be listed, so nothing is missing.
                    self._away.append((name, f"part of {name}"))
            self._files[name] = found
        return self._files[name]

    def files(self, name: str) -> list[str]:
        """:meth:`every_file`, without what comes and goes of the engine's own accord."""
        if name not in self._counted:
            found = self.every_file(name)
            if name == "raw":
                found = [f for f in found if not f.startswith(_ENGINE_FOLDERS)]
            elif name == "wiki" or name.startswith("surface"):
                found = [f for f in found if f.endswith(".md") and not f.startswith("_")]
            self._counted[name] = found
        return self._counted[name]

    def _places_of(self, pages: bool) -> list[str]:
        """The places a page, or else a note, could be."""
        if pages:
            return [n for n in self._roots if n == "wiki" or n.startswith("surface")]
        return list(self._roots)

    def unclear(self, *, pages: bool) -> str:
        """Why nothing can be called missing just now, or ``""``.

        A page is looked for in the wiki and the surfaces; a note everywhere.
        """
        wanted = self._places_of(pages)
        for name in wanted:  # listing is what finds a folder that cannot be listed
            self.every_file(name)
        if away := [said for place, said in self._away if place in wanted]:
            return f"{', '.join(away)} cannot be read"
        needed = "wiki" if pages else "raw"
        return "" if self.files(needed) else f"{needed} is empty"

    def note_state(self, refs: list[str], roots: list[Path]) -> str:
        """``""`` when every ref is absent everywhere, else why it may not be."""
        if why := self.unclear(pages=False):
            return why
        names = set()
        for ref in (Path(r.strip()) for r in refs if r.strip()):
            names.add(ref.name)
            bases = [*roots, *self.intake]
            for candidate in [ref] if ref.is_absolute() else [base / ref for base in bases]:
                if why := _path_unclear(candidate):
                    return why
        if not names:
            return "it names no file"
        wanted = names | {f".{name}.icloud" for name in names}
        for place in self._roots:
            for found in self.every_file(place):
                if place == "raw" and found.startswith(_ENGINE_FOLDERS):
                    continue
                last = found.rsplit("/", 1)[-1]
                if last in wanted or any(last.endswith(f"__{name}") for name in names):
                    return f"a file of that name is at {found}"
        return ""

    def _page_index(self) -> tuple[set[str], set[str], str]:
        """What every page could be found by, built once.

        ``(ids, names, why_not)``: each file stem and frontmatter ``uid`` with
        every ``-`` prefix of a stem; the slugs of stems, names and aliases; and
        why a page could be among them unseen, or ``""``.
        """
        if self._pages is None:
            ids: set[str] = set()
            names: set[str] = set()
            why_not = ""
            for place in self._places_of(pages=True):
                view = storage.dir_view(self._roots[place])
                for found in self.files(place):
                    stem = Path(found).stem
                    parts = stem.split("-")
                    ids.update("-".join(parts[:n]) for n in range(1, len(parts) + 1))
                    names.add(slugify(stem))
                    if place in self._sensitive:
                        # A name carrying no id could be any page renamed.
                        if not _UID_SLUG_RE.match(stem):
                            why_not = f"{place} holds a page that may be it and is not read"
                        continue
                    try:
                        raw = view.files.read(found)
                        text = None if raw is None else raw.decode("utf-8")
                    except _UNREADABLE:
                        text = None
                    if text is None or has_unreadable_frontmatter(text):
                        why_not = "a page cannot be read, and it may be that one"
                        continue
                    meta, _ = parse_frontmatter(text)
                    if uid := str(meta.get("uid") or "").strip():
                        ids.add(uid)
                    names.update(
                        slugify(n) for n in [str(meta.get("name") or ""), *aliases_of(meta)] if n
                    )
            self._pages = ids, names, why_not
        return self._pages

    def page_state(self, wanted: str) -> str:
        """``""`` when no page anywhere could be *wanted* (a uid or a fold id)."""
        if why := self.unclear(pages=True):
            return why
        split = _UID_SLUG_RE.match(wanted)
        uid = split.group("uid") if split else wanted
        slugs = {slugify(wanted), slugify(split.group("rest"))} if split else {slugify(wanted)}
        ids, names, why_not = self._page_index()
        if uid in ids:
            return f"a page of id {uid} may be it"
        if slugs & names:
            return "a page still answers to its name"
        return why_not

    def judge(
        self, raw_block: str, what: str, unclear: str, now: str, *, pages: bool
    ) -> tuple[bool, str]:
        """``(gone, reason)`` for *what*, given what was said before in *raw_block*.

        *unclear* is why it may not be missing (``""`` when it is). *reason* is
        written into the held line, or says why it is now called gone.
        """
        if unclear:
            return False, f"cannot tell whether {what} is gone: {unclear}"
        counts = {name: len(self.files(name)) for name in self._places_of(pages)}
        held = [line for line in raw_block.splitlines() if line.startswith("**Write-back**: held")]
        seen = _SIGHTING_RE.search("\n".join(held))
        if seen:
            first = dict(part.split("=") for part in seen.group("counts").split(","))
            since = _when(seen.group("since"))
            kept = all(counts.get(n, 0) >= KEPT_SHARE * int(c) for n, c in first.items())
            if kept and since is not None:
                if _when(now) - since >= timedelta(hours=SIGHTING_HOURS):  # type: ignore[operator]
                    return True, f"{what} has been missing since {seen.group('since')}"
                return False, _waiting(what, seen.group("since"), seen.group("counts"))
        said = ",".join(f"{name}={count}" for name, count in counts.items())
        return False, _waiting(what, now, said)


def _waiting(what: str, since: str, counts: str) -> str:
    return (
        f"{what} is not found; seen missing since {since} (files {counts}); closed if "
        f"still missing after {SIGHTING_HOURS} hours"
    )


def _when(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def _listable(root: Path) -> bool:
    try:
        return local.probe(root, listable=True).listable is True
    except (local.LocalRefusal, storage.AccessDenied, storage.BackendKeyError):
        raise
    except OSError:
        return False


def _path_unclear(path: Path) -> str:
    """Why *path* cannot be called absent, or ``""``."""
    try:
        for part in [path, *path.parents]:
            seen = local.probe(part)
            if seen.is_symlink and not seen.exists:
                return f"{part.name} is a link that leads nowhere"
        if local.probe(path).exists:
            return f"{path.name} is there"
        folder = path.parent
        while not local.probe(folder).exists and folder != folder.parent:
            folder = folder.parent
        if not _listable(folder):
            return f"the folder {folder.name} cannot be listed"
    except (local.LocalRefusal, storage.AccessDenied, storage.BackendKeyError):
        raise
    except OSError:
        return f"{path.name} cannot be looked at"
    return ""
