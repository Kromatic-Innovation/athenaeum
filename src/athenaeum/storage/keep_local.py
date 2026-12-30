# SPDX-License-Identifier: Apache-2.0
"""Which private files a commit leaves out: attribution files, and withheld values.

The attribution files are the hash key and the parked contact values under
``_attribution/``, and the ledgers beside it (:data:`LEDGERS`). Two folders of a store can
hold ones that must not be committed:

* ``excluded``, the built-in location they go to when no private location is configured.
  Nobody chose it, so nothing there is committed: a file git already tracks keeps its last
  committed version, and neither a change nor a deletion is committed.
* ``wiki``, where earlier versions wrote them. A file that is there is held; one that is
  gone is not, so the commit after the move records the deletion.

**The hold fails closed.** A folder so named is held unless :func:`set_place_of`'s answer
is that the store's own, readable settings choose that very folder for private records.
No answer, no settings, settings nobody can read and an error all hold. Nothing in the
folder releases it: an ignore file can be deleted, stashed or replaced by a sync.

**Withheld values.** The cards of :mod:`athenaeum.storage.withheld`, under
``sensitivity/<name>/``, hold plain values too. In ``excluded`` they are held unless the
store's settings choose that folder for what *name*, a privacy rule or a sensitivity
class, keeps (:func:`set_cards_chosen`). The answer is per name: one setting can place one
kind there on purpose while another kind is there only for want of a place. Only the files
athenaeum writes are held (:func:`is_card_file`).

The ignore file (:func:`athenaeum.storage.attribution_files.mark`) is there only for what
athenaeum does not do itself: a commit made by hand, ``git clean``, a status check.

Layering: tier 3, storage group. Imports nothing of the package at module scope, so
:mod:`athenaeum.storage.backends.git` can import it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from enum import Enum
from pathlib import Path

__all__ = [
    "CARDS_FOLDER",
    "CARDS_MARK",
    "DEFAULT_LOCATION",
    "FALLBACK_NAME",
    "FOLDER",
    "IGNORE_FILE",
    "LEDGERS",
    "MARK",
    "OWN_FILE_PATTERN",
    "PATTERNS",
    "PlaceOf",
    "card_names",
    "card_patterns",
    "cards_held",
    "files_in",
    "held_paths",
    "holds",
    "ignore_bytes",
    "ignore_files",
    "ignore_text",
    "private_paths",
    "is_attribution_name",
    "is_card_file",
    "is_card_path",
    "is_marked",
    "set_cards_chosen",
    "set_place_of",
]

#: The folder of the key and the parked values, and the ledgers beside it, one JSON row a
#: line. A user's own ``_attribution-notes.md`` is none of these.
FOLDER = "_attribution"
LEDGERS: tuple[str, ...] = (
    "_attribution_log.jsonl",
    "_attribution_memo.jsonl",
    "_attribution_observe_report_acks.jsonl",
    "_attribution_observe_reports.jsonl",
)

#: The folder of the cards (``screen.VAULT_RECORD_DIR``; a test holds the two equal).
CARDS_FOLDER = "sensitivity"

#: What is in it for one name: ``<record id>.md`` and the index, and what a killed write of
#: either left (``<file>.<8 characters>.tmp``, with or without a leading dot).
_CARD_FILE = re.compile(
    r"\.?(?:[0-9a-f]{32}\.md|_index\.jsonl)(?:\.[a-z0-9_]+\.tmp)?", re.IGNORECASE
)

#: The folder names a hold can apply to.
FALLBACK_NAME = "excluded"
_WIKI_NAME = "wiki"

#: The location whose rights decide on an attribution file in the fallback
#: (``routing.DEFAULT_ADAPTER_NAME``).
DEFAULT_LOCATION = "wiki-markdown-embedded"

#: The first line of the block in a marked folder's ignore file, and what marks the folder.
MARK = "# athenaeum: these files stay on this machine; `athenaeum doctor` says why."

#: Where the block goes, and the patterns below :data:`MARK`: the files (a ledger with
#: whatever a killed write left beside it), and the ignore file itself when nobody else
#: wrote one.
IGNORE_FILE = ".gitignore"
PATTERNS: tuple[str, ...] = (
    f"/{FOLDER}/",
    *(f"/{dot}{name}*" for name in LEDGERS for dot in ("", ".")),
)
OWN_FILE_PATTERN = f"/{IGNORE_FILE}"

#: The line above the patterns for the cards of one name. A block of its own, so that no
#: line somebody else wrote can be taken for one of these.
CARDS_MARK = "# athenaeum: values taken off a page; no setting names a place for this rule."


def card_patterns(name: str) -> list[str]:
    """The patterns below :data:`CARDS_MARK` for the cards of *name*, and for no other file."""
    files = ("_index.jsonl", f"{'?' * 32}.md")
    return [
        f"/{CARDS_FOLDER}/{name}/{shape}"
        for file in files
        for shape in (file, f"{file}.*.tmp", f".{file}.*.tmp")
    ]


class PlaceOf(Enum):
    """What a store's settings say about a folder that may hold attribution files."""

    #: The settings choose this folder: its files are committed like any others.
    CHOSEN = "chosen"
    #: The settings choose another folder: files here are left over and are moved.
    ELSEWHERE = "elsewhere"
    #: The settings choose none and this is the ``excluded`` folder used instead, under
    #: whatever name (it may be a link to a repository of its own).
    FALLBACK = "fallback"
    #: There is no answer.
    UNKNOWN = "unknown"


_PLACE_OF: Callable[[Path], PlaceOf] | None = None


def set_place_of(answer: Callable[[Path], PlaceOf] | None) -> None:
    """Install what tells a chosen folder from the fallback; the module that can read a
    store's settings does (:mod:`athenaeum.storage.routing`). ``None``: hold everything."""
    global _PLACE_OF
    _PLACE_OF = answer


_CARDS_CHOSEN: Callable[[Path, str], bool] | None = None


def set_cards_chosen(answer: Callable[[Path, str], bool] | None) -> None:
    """Install what says whether the settings choose a folder for the cards of a name
    (:mod:`athenaeum.storage.withheld` does). ``None``: hold every card."""
    global _CARDS_CHOSEN
    _CARDS_CHOSEN = answer


def cards_held(folder: Path, name: str) -> bool:
    """Whether the cards of *name* in the location *folder* stay out of commits."""
    if _named(folder) != FALLBACK_NAME and _place_of(folder) is not PlaceOf.FALLBACK:
        return False
    try:
        return _CARDS_CHOSEN is None or not _CARDS_CHOSEN(folder, name)
    except Exception:  # noqa: BLE001 - as in _place_of
        return True


def _place_of(folder: Path) -> PlaceOf:
    if _PLACE_OF is None:
        return PlaceOf.UNKNOWN
    try:
        return _PLACE_OF(folder)
    except Exception:  # noqa: BLE001 - whatever went wrong, nobody said to commit them
        return PlaceOf.UNKNOWN


def is_attribution_name(name: str) -> bool:
    """Whether *name*, directly below a location, is the folder or a ledger, or what a
    killed write of a ledger left (``<ledger>.<random>.tmp``, with or without a leading
    dot)."""
    if name == FOLDER:
        return True
    plain = name.removeprefix(".")
    return any(name == x or plain.startswith(f"{x}.") for x in LEDGERS)


def _named(folder: Path) -> str | None:
    """:data:`FALLBACK_NAME` or ``wiki`` when *folder* is so named, by any spelling: on a
    disk that ignores case, ``Wiki/`` is the store's ``wiki/``."""
    for name in (folder.name, os.path.basename(os.path.realpath(folder))):
        if name.casefold() in (FALLBACK_NAME, _WIKI_NAME):
            return name.casefold()
    return None


def holds(folder: Path) -> bool:
    """Whether attribution files that are in *folder* stay out of commits."""
    return _hold_on(folder) is not None


def _hold_on(folder: Path) -> str | None:
    """``"all"`` when every attribution path of *folder* is held, ``"present"`` when only a
    file that is there is, ``None`` when none is."""
    named, place = _named(folder), _place_of(folder)
    if place is PlaceOf.FALLBACK or (named == FALLBACK_NAME and place is PlaceOf.UNKNOWN):
        return "all"
    return None if named is None or place is PlaceOf.CHOSEN else "present"


def ignore_text(folder: Path) -> str | None:
    """The text of *folder*'s ignore file, ``None`` when there is none. Git reads it as
    bytes, so one that is not UTF-8 is as good as any: its bytes survive the round trip
    (:func:`ignore_bytes`)."""
    try:
        return (folder / IGNORE_FILE).read_bytes().decode("utf-8", "surrogateescape")
    except (FileNotFoundError, NotADirectoryError):
        return None


def ignore_bytes(text: str) -> bytes:
    """The bytes :func:`ignore_text` read *text* from."""
    return text.encode("utf-8", "surrogateescape")


def is_marked(folder: Path) -> bool:
    """Whether *folder*'s ignore file has the block; ``False`` when it cannot be read. It
    decides nothing about a commit athenaeum makes."""
    try:
        text = ignore_text(folder)
    except OSError:
        return False
    return text is not None and MARK in text.splitlines()


def _splits(rel: str) -> list[tuple[str, str]]:
    """``(folder, rest)`` for each part of a repository-relative path that has an attribution
    name, the last first: a store can lie below a folder that is only called the same."""
    parts = rel.split("/")
    return [
        ("/".join(parts[:at]), "/".join(parts[at:]))
        for at in range(len(parts) - 1, -1, -1)
        if is_attribution_name(parts[at])
    ]


def is_card_file(filename: str) -> bool:
    """Whether *filename* is one athenaeum writes for the cards of a name: a card, the
    index, or what a killed write of either left."""
    return _CARD_FILE.fullmatch(filename) is not None


def _split_card(rel: str) -> tuple[str, str] | None:
    """``(folder, name)`` of a repository-relative path of a card or its index. Read from the
    end, as in :func:`_splits`; any other file in a :data:`CARDS_FOLDER` is the user's own."""
    parts = rel.split("/")
    if len(parts) < 3 or parts[-3].casefold() != CARDS_FOLDER or not is_card_file(parts[-1]):
        return None
    return "/".join(parts[:-3]), parts[-2]


def is_card_path(rel: str) -> bool:
    """Whether *rel* is a file :func:`is_card_file` knows, where the cards are."""
    return _split_card(rel) is not None


def _held_cards(repo: Path, listed: Iterable[str]) -> dict[str, str]:
    """The paths in *listed* of cards that stay out of commits, on disk or not, and the
    location each is in."""
    asked: dict[tuple[str, str], bool] = {}
    held = {}
    for rel in listed:
        split = _split_card(rel)
        if split is not None:
            if split not in asked:
                asked[split] = cards_held(repo / split[0], split[1])
            if asked[split]:
                held[rel] = split[0]
    return held


def _held_in(repo: Path, listed: Iterable[str], *, gone: bool) -> dict[str, str]:
    """The paths in *listed* that stay out of commits, and the location each is in. *gone*:
    also those of a folder in which only a file that is there is held."""
    listed = list(listed)
    cards = _held_cards(repo, listed)
    held: dict[str, str] = {}
    asked: dict[str, str | None] = {}
    for rel in listed:
        if rel in cards:
            held[rel] = cards[rel]
            continue
        for where, _rest in _splits(rel):
            if where not in asked:
                asked[where] = _hold_on(repo / where)
            hold = asked[where]
            if hold == "all" or (
                hold == "present" and (gone or os.path.lexists(repo / rel))
            ):
                held[rel] = where
                break
    return held


def held_paths(repo: Path, changed: Iterable[str]) -> list[str]:
    """The repository-relative paths in *changed* that a commit in *repo* leaves out."""
    return list(_held_in(repo, changed, gone=False))


def private_paths(repo: Path, listed: Iterable[str]) -> list[str]:
    """The paths in *listed* of attribution files and cards that stay out of commits in
    *repo*, on disk or not: for paths read from history."""
    return list(_held_in(repo, listed, gone=True))


def files_in(repo: Path) -> list[str]:
    """Every attribution file and card on disk that :func:`held_paths` holds, whatever git says of
    it: the ones directly in *repo*, and in its ``excluded`` and ``wiki`` folders."""
    found: list[str] = []
    try:
        inside = [name for name in os.listdir(repo) if _named(repo / name) is not None]
    except OSError:
        inside = []
    for where in ("", *inside):
        folder = repo / where
        try:
            names = [
                name
                for name in os.listdir(folder)
                if is_attribution_name(name) or name.casefold() == CARDS_FOLDER
            ]
        except OSError:
            continue
        for name in names:
            prefix = f"{where}/{name}" if where else name
            if (folder / name).is_dir():
                for directory, _dirs, files in os.walk(folder / name):
                    below = Path(directory).relative_to(folder / name).as_posix()
                    inner = prefix if below == "." else f"{prefix}/{below}"
                    found += [f"{inner}/{file}" for file in files]
            else:
                found.append(prefix)
    return held_paths(repo, sorted(found))


def ignore_files(repo: Path, held: Iterable[str]) -> set[str]:
    """The ignore files, repository-relative, of the locations the *held* paths are in."""
    where = set(_held_in(repo, held, gone=True).values())
    return {f"{folder}/{IGNORE_FILE}" if folder else IGNORE_FILE for folder in where}


def card_names(folder: Path) -> set[str]:
    """The names that have cards in the location *folder*, of those a rule or class can have."""
    found = set()
    for directory, _dirs, files in os.walk(folder / CARDS_FOLDER):
        path = Path(directory)
        if path.parent == folder / CARDS_FOLDER and any(map(is_card_file, files)):
            found.add(path.name)
    return {name for name in found if re.fullmatch(r"[A-Za-z0-9_-]+", name)}
