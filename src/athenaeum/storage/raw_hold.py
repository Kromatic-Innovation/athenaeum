# SPDX-License-Identifier: Apache-2.0
"""The hold that keeps unscreened raw files out of whole-directory commits (athenaeum#3178).

:func:`make_raw_hold` builds the hold the git backend consults. It reads the
ledger of screened files that :mod:`athenaeum.raw_screening` writes, and the
scope rules both share. Whether a configuration asks for a hold at all is
:func:`athenaeum.storage.routing.hold_active`.

This module sits below :mod:`athenaeum.storage.routing`, which registers the hold
while it builds a store, so it must not import it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from athenaeum.config_core import StorageConfigError, resolve_cache_dir
from athenaeum.intake_settings import resolve_non_intake_sources
from athenaeum.page_labels import held_back
from athenaeum.privacy_rules import PrivacyRule, awake_rules, detect, own_rules
from athenaeum.storage import local
from athenaeum.storage.backend import BackendKeyError, ConflictError
from athenaeum.storage.backends.git import RawHold
from athenaeum.storage.wiki_dir import DirView
from athenaeum.storage_settings import resolve_hold_unscreened_raw

__all__ = [
    "ANSWERS_SOURCE",
    "EXTRA_RAW_ROOTS",
    "NOTE_FLAGGED",
    "NOTE_UNSCREENED",
    "RAW_DIRNAME",
    "STORAGE_ERRORS",
    "STORE_RAW_DIRNAME",
    "RawHold",
    "in_scope",
    "is_engine_file",
    "STATE_HELD",
    "ledger_entries",
    "ledger_object_at",
    "own_list",
    "make_raw_hold",
    "note_screen",
    "out_of_scope_sources",
    "parse_ledger",
    "prefixes_at",
    "raw_name_of",
    "read_ledger_bytes",
    "sha",
]

RAW_DIRNAME = "raw"

#: Where a note that broke a limit on several runs is parked, at the path it had in ``raw/``.
PARKED_DIRNAME = "_quarantine"

ANSWERS_SOURCE = "answers"

#: Directory under ``raw/`` holding one raw-intake directory per store a single
#: compiling install compiles (``raw/_stores/<store_id>/``; intake routing S15,
#: ``docs/design/federation-intake-routing.md`` §8.1). It is raw intake of that
#: store, never an indexed surface.
STORE_RAW_DIRNAME = "_stores"

#: What a read or write through the storage package can refuse besides ``OSError``.
STORAGE_ERRORS = (OSError, local.LocalRefusal, BackendKeyError, ConflictError)

#: Raw roots other than ``<knowledge root>/raw`` that a run was pointed at with
#: ``--raw-root`` and that sit inside the knowledge root, by resolved knowledge
#: root. Set by
#: :func:`athenaeum.raw_screening.register_raw_root`, read by every scope check.
EXTRA_RAW_ROOTS: dict[Path, set[str]] = {}


#: The ledger state of a raw file whose values are set aside and which a privacy rule may
#: still keep private as a whole: known to the store, and in no commit (athenaeum#4486).
STATE_HELD = "held"


def is_engine_file(name: str) -> bool:
    """Whether *name*, below the raw root, is one of the engine's own working files, such as
    ``_librarian-clusters.jsonl``: no note, so no page is made of it."""
    return "/" not in name and name.startswith("_")


def ledger_object_at(knowledge_dir: Path, cache_dir: Path | None) -> tuple[local.Area, str]:
    """The raw-screened area and ledger name for the store whose folder is *knowledge_dir*."""
    key = hashlib.sha256(
        str(local.probe(Path(knowledge_dir)).resolved).encode("utf-8")
    ).hexdigest()[:16]
    return local.area("raw_screened", cache_dir=resolve_cache_dir(cache_dir)), f"{key}.json"


def own_list(store: Any, name: str, location: str | None = None) -> tuple[local.Area, str]:
    """The place in the cache of this machine for what the list *name* in the wiki leaves out."""
    area, key = ledger_object_at(store.directory("wiki", location=location), None)
    return area, f"{key.removesuffix('.json')}-{name.strip('_')}"


def ledger_entries(area: local.Area, name: str) -> dict[str, dict[str, str]]:
    try:
        raw = read_ledger_bytes(area, name)
    except (OSError, local.LocalRefusal):
        return {}
    return parse_ledger(raw)


def parse_ledger(raw: bytes | None) -> dict[str, dict[str, str]]:
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return {}
    return {
        rel: entry
        for rel, entry in files.items()
        if isinstance(entry, dict) and isinstance(entry.get("sha"), str)
    }


def read_ledger_bytes(area: local.Area, name: str) -> bytes | None:
    try:
        return area.read(name)
    except FileNotFoundError:
        return None


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def out_of_scope_sources(config: dict[str, Any] | None) -> frozenset[str]:
    return frozenset({ANSWERS_SOURCE, STORE_RAW_DIRNAME, *resolve_non_intake_sources(config)})


def prefixes_at(knowledge_dir: Path) -> list[str]:
    """The raw roots of the store whose folder is *knowledge_dir*."""
    return [
        RAW_DIRNAME,
        *sorted(EXTRA_RAW_ROOTS.get(local.probe(Path(knowledge_dir)).resolved, ())),
    ]


def in_scope(rel: str, excluded: frozenset[str], prefixes: list[str]) -> bool:
    for prefix in prefixes:
        if not rel.startswith(prefix + "/"):
            continue
        rest = rel[len(prefix) + 1 :].split("/")
        # A file directly in the raw root has no source directory; it is still intake.
        return len(rest) == 1 or rest[0] not in excluded
    return False


def _switch_on(config: dict[str, Any] | None) -> bool:
    """``librarian.hold_unscreened_raw``; an unreadable value reads as on."""
    try:
        return resolve_hold_unscreened_raw(config)
    except StorageConfigError:
        return True


def raw_name_of(rel: str) -> str:
    """The path under ``raw/`` a file parked in ``wiki/_quarantine/`` came from.

    A parked note was moved there unread, so it is held as it was in ``raw/``: its text is
    not in a commit because it is somewhere else now. Any other path is its own.
    """
    parked = f"wiki/{PARKED_DIRNAME}/"
    return f"{RAW_DIRNAME}/{rel[len(parked) :]}" if rel.startswith(parked) else rel


#: What :func:`note_screen` says of a raw file that is not committed.
NOTE_FLAGGED = "flagged"
NOTE_UNSCREENED = "unscreened"


def note_screen(config: dict[str, Any] | None) -> Callable[[bytes], str]:
    """What the privacy rules of *config* say of the bytes of a raw file (athenaeum#4561).

    :data:`NOTE_FLAGGED` for one with a value a rule flags, :data:`NOTE_UNSCREENED` for one
    that cannot be screened (it is no UTF-8 text, a detector failed, or the rules cannot be
    read), ``""`` for one to commit. Always ``""`` in a store without rules of its own.
    """
    if not own_rules(config):
        return lambda _data: ""
    try:
        rules = awake_rules(config)
    except StorageConfigError:
        return lambda _data: NOTE_UNSCREENED
    seen: dict[str, str] = {}  # every commit asks again about the files it finds

    def screen(data: bytes) -> str:
        digest = sha(data)
        if digest not in seen:
            seen[digest] = _screened(rules, data)
        return seen[digest]

    return screen


def _screened(rules: tuple[PrivacyRule, ...], data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return NOTE_UNSCREENED
    hits = detect(rules, text)
    if any(hit.span is None for hit in hits):
        return NOTE_UNSCREENED
    return NOTE_FLAGGED if hits else ""


def make_raw_hold(
    root_view: Callable[[], DirView],
    config: dict[str, Any] | None,
) -> RawHold:
    """The hold :mod:`athenaeum.storage.filestore` consults before a whole-directory commit.

    Given the repository root and the changed paths under ``raw/``, and those parked from
    there (:func:`raw_name_of`), returns those that are in scope and whose current bytes
    are neither marked screened nor marked processed. Reads only the files git reports as changed.

    *root_view* gives a directory view of the knowledge root. It is called on every
    commit: the hold is registered with the storage layer while a store is being built,
    and outlives every store of that root, so it holds none (athenaeum#3919).
    """
    excluded = out_of_scope_sources(config)
    # athenaeum#4490: a stricter note is held whatever librarian.hold_unscreened_raw says;
    # with that switch off, nothing else is.
    switch = _switch_on(config)
    flagged = note_screen(config)  # athenaeum#4561: nor does the switch let these through

    def hold(repo: Path, rel_paths: list[str]) -> list[str]:
        # *repo* is the place this hold is registered for (the git backend looks a hold
        # up by directory identity), so it is the view's folder: read it through the view
        # rather than the path the backend handed in (athenaeum#3919).
        view = root_view()
        ledger = ledger_entries(*ledger_object_at(view.root, None))
        prefixes = prefixes_at(view.root)
        held: list[str] = []
        for rel in rel_paths:
            as_raw = raw_name_of(rel)
            if not in_scope(as_raw, excluded, prefixes):
                continue
            here = local.probe(Path(repo) / rel)
            if here.is_symlink or not here.is_file:
                continue
            try:
                data = view.files.read(rel)
                if data is None:
                    raise FileNotFoundError(rel)
                digest = sha(data)
            except STORAGE_ERRORS:
                held.append(rel)  # cannot prove it screened
                continue
            if held_back(config, data.decode("utf-8", "replace")) or flagged(data):
                held.append(rel)
                continue
            if not switch:
                continue
            entry = ledger.get(as_raw)
            if entry is None or entry.get("sha") != digest or entry.get("state") == STATE_HELD:
                held.append(rel)
        return held

    return hold
