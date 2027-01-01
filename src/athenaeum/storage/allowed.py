# SPDX-License-Identifier: Apache-2.0
"""What a person has said is not private: the allowlist and the "not PII" verdicts.

Two records hold it: ``wiki/_pii-allowlist.yml`` (:func:`stored_allowlist`) and the
verdicts of :mod:`athenaeum.pii_verdicts`. :func:`allowed_values` reads both. The decision
step (athenaeum#3999) and the check before a page is written (athenaeum#4002) ask it, so
they cannot disagree. An entry that cannot be read allows nothing.

The allowlist's parser was in :mod:`athenaeum.pii`, which still offers its names.

Layering: the storage seam (tier 3).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from athenaeum.contact_patterns import is_joined_address
from athenaeum.pii_classification_decision import CLEARING_CLASSES
from athenaeum.privacy_rules import PrivacyRule, detect
from athenaeum.request_context import AccessDenied
from athenaeum.storage import local
from athenaeum.storage.backend import BackendKeyError, ConflictError
from athenaeum.storage.clears import ANY_PAGE, ClearsUnreadable, rule_revision
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view

log = logging.getLogger("athenaeum")

#: The open store. Not imported by its type, because the facade imports this module.
StorageFacade = Any

__all__ = [
    "Allowed",
    "ALLOWLIST_FILENAME",
    "AllowlistEntry",
    "allowed_values",
    "allowlist_matches",
    "allowlist_reason",
    "parse_allowlist",
    "stored_allowlist",
    "unusable_allowlist_lines",
]

_READ_ERRORS = (OSError, local.LocalRefusal, BackendKeyError, ConflictError)
_VERDICTS = "_verdicts/"
_VERDICT_HISTORY = "_verdicts_history.jsonl"


def _text(data: bytes) -> str:
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


#: Conventional filename of the adjudicated allowlist, resolved under the wiki
#: root. `_`-prefixed so it sorts with the corpus's other bookkeeping files;
#: overridable via ``lint-pii --allowlist`` (athenaeum#936 / athenaeum#437).
ALLOWLIST_FILENAME = "_pii-allowlist.yml"


@dataclass(frozen=True)
class AllowlistEntry:
    """One adjudicated entry: "this token (or shape of token) is not PII".

    Exactly one of ``value``/``pattern`` is set (issue athenaeum#2007) — never
    both, never neither; :func:`load_pii_allowlist` enforces this at parse
    time and :func:`allowlist_matches` is the single place that interprets
    either form. ``value`` is the original exact-match form (equality only,
    no case-folding, no substring match). ``pattern`` is a regex matched via
    ``re.fullmatch`` against a whole candidate token — e.g. a domain-level
    entry like ``[^@]+@example\\.invalid`` adjudicates every localpart at
    that domain with one entry instead of one per address.
    """

    reason: str
    value: str | None = None
    pattern: str | None = None


class AllowlistUnreadable(ClearsUnreadable):
    """The allowlist may be there and cannot be read. It is a record of what was decided, so
    nothing may be taken for allowed, or for no longer allowed, without it."""


def stored_allowlist(
    store: StorageFacade, *, location: str | None = None
) -> tuple[list[AllowlistEntry], list[str]]:
    """What :func:`athenaeum.pii.load_pii_allowlist` gives, for the allowlist of *store*.

    Raises:
        AllowlistUnreadable: the file, or its folder, cannot be read.
    """
    name = f"wiki/{ALLOWLIST_FILENAME}"
    try:
        if store.config.meta(name, location=location) is None:
            there = local.probe(
                store.directory("wiki", location=location) / ALLOWLIST_FILENAME
            )
            if there.exists or there.is_symlink:
                raise AllowlistUnreadable(f"{name} is not a file that can be read")
            return [], []
        data = store.config.read(name, location=location)
    except AccessDenied:
        raise
    except _READ_ERRORS as exc:
        raise AllowlistUnreadable(f"{name} cannot be read ({type(exc).__name__})") from None
    return parse_allowlist(lambda: _text(data), name)


def unusable_allowlist_lines(
    store: StorageFacade, *, location: str | None = None
) -> list[int]:
    """The line of each entry of the allowlist of *store* that cannot be used, never a value.

    A file that cannot be read as a list of entries counts as its first line.
    """
    errors = stored_allowlist(store, location=location)[1]
    if not errors:
        return []
    import yaml

    try:
        name = f"wiki/{ALLOWLIST_FILENAME}"
        node = yaml.compose(_text(store.config.read(name, location=location)))
        entries = node.value if isinstance(node, yaml.SequenceNode) else []
    except (yaml.YAMLError, *_READ_ERRORS, UnicodeDecodeError):
        entries = []
    found = []
    for error in errors:
        at = re.search(r": entry (\d+)", error)
        found.append(
            entries[int(at[1])].start_mark.line + 1
            if at and int(at[1]) < len(entries)
            else 1
        )
    return sorted(found)


def parse_allowlist(
    read: Callable[[], str], path: str
) -> tuple[list[AllowlistEntry], list[str]]:
    """The entries of the allowlist text *read* gives; *path* names it in the errors."""
    import yaml

    errors: list[str] = []
    try:
        raw = yaml.safe_load(read())
    except (yaml.YAMLError, *_READ_ERRORS, UnicodeDecodeError) as exc:
        return [], [f"{path}: unreadable or malformed YAML -- {exc}"]
    if raw is None:
        return [], errors
    if not isinstance(raw, list):
        return [], [
            f"{path}: top-level YAML must be a list of entries, got {type(raw).__name__}"
        ]

    entries: list[AllowlistEntry] = []
    seen_values: set[str] = set()
    seen_patterns: set[str] = set()
    for i, item in enumerate(raw):
        where = f"{path}: entry {i}"
        if not isinstance(item, dict):
            errors.append(f"{where}: must be a mapping, got {type(item).__name__}")
            continue
        value = item.get("value")
        pattern = item.get("pattern")
        reason = item.get("reason")
        has_value = isinstance(value, str) and bool(value.strip())
        has_pattern = isinstance(pattern, str) and bool(pattern.strip())
        if has_value and has_pattern:
            errors.append(
                f"{where}: entry must have exactly one of 'value'/'pattern', got both"
            )
            continue
        if not has_value and not has_pattern:
            errors.append(f"{where}: missing a non-empty 'value' or 'pattern'")
            continue
        if not isinstance(reason, str) or not reason.strip():
            # A value cannot be tolerated by omission: an entry with no stated
            # reason adjudicates nothing, so its value stays unexplained.
            label = value if has_value else pattern
            errors.append(f"{where} ({label!r}): missing a non-empty 'reason'")
            continue
        if has_value:
            assert isinstance(value, str)  # narrowed by has_value, for mypy
            if value in seen_values:
                errors.append(f"{where} ({value!r}): duplicate value")
                continue
            seen_values.add(value)
            entries.append(AllowlistEntry(value=value, reason=reason.strip()))
        else:
            assert isinstance(pattern, str)  # narrowed by has_pattern, for mypy
            if pattern in seen_patterns:
                errors.append(f"{where} ({pattern!r}): duplicate pattern")
                continue
            try:
                re.compile(pattern)
            except re.error as exc:
                errors.append(f"{where} ({pattern!r}): invalid regex -- {exc}")
                continue
            seen_patterns.add(pattern)
            entries.append(AllowlistEntry(pattern=pattern, reason=reason.strip()))
    return entries, errors


def allowlist_reason(value: str, allowlist: Iterable[AllowlistEntry]) -> str | None:
    """The adjudicating entry's reason for *value*, or ``None`` if unadjudicated.

    Shared lookup behind :func:`allowlist_matches`: an exact-``value`` entry
    matches by equality only — no case-folding, no substring match — and a
    ``pattern`` entry matches via ``re.fullmatch`` against the WHOLE value
    (issue athenaeum#2007). Exposed separately (not just the boolean) because a
    caller that reports *why* a value was skipped — ``migrate-pii``'s
    per-page allowlist-skip report, :func:`recompare.identify_pii_hazards`'s
    hazard exclusion — needs the matched reason, not only whether a match
    occurred.
    """
    for entry in allowlist:
        if entry.value is not None:
            if entry.value == value:
                return entry.reason
        elif (
            entry.pattern is not None
            and not is_joined_address(value)
            and re.fullmatch(entry.pattern, value)
        ):
            return entry.reason
    return None


def allowlist_matches(value: str, allowlist: Iterable[AllowlistEntry]) -> bool:
    """True when *value* is adjudicated by any entry in *allowlist* (issue athenaeum#2007).

    An exact-``value`` entry matches by equality only — no case-folding, no
    substring match, mirroring :func:`adjudicate_corpus_pii`'s pre-existing
    contract. A ``pattern`` entry matches via ``re.fullmatch`` against the
    WHOLE value — a pattern that only matches a prefix or suffix of *value*
    is not a match. Single source of truth for "is this token adjudicated"
    so every caller that consults the allowlist — :func:`lint-pii`'s
    :func:`adjudicate_corpus_pii`, ``migrate-pii``'s
    :func:`athenaeum.storage_migrate.plan_pii_migration`, and
    :func:`athenaeum.recompare.identify_pii_hazards` (issue athenaeum#2042) —
    can never disagree about what counts.
    """
    return allowlist_reason(value, allowlist) is not None


@dataclass(frozen=True)
class Allowed:
    """``pairs`` are ``(page, value)``; ``patterns`` are entries that name no one value."""

    pairs: frozenset[tuple[str, str]]
    patterns: tuple[AllowlistEntry, ...]
    #: How many entries of the allowlist cannot be used.
    unusable: int = 0

    def wanted(
        self, rules: Iterable[PrivacyRule], key: ValueKey
    ) -> Mapping[tuple[str, str, str], str]:
        """The clears the pairs stand for, as :func:`~.clears.reconcile_allowlist` takes them."""
        listed = list(rules)
        return {
            (page, rule.name, key.of(value)): rule_revision(rule)
            for page, value in self.pairs
            for rule in listed
            if detect([rule], value)
        }


def allowed_values(store: StorageFacade, *, location: str | None = None) -> Allowed:
    """Everything a person has said is not private in *store*, as it stands now."""
    entries, errors = stored_allowlist(store, location=location)
    pairs = {(ANY_PAGE, e.value) for e in entries if e.value is not None}
    for row in _live_verdicts(store, location=location):
        separator = row.get("separator")
        if row.get("verdict") not in CLEARING_CLASSES or not isinstance(separator, list):
            continue
        if not separator:
            continue
        value, pair = str(separator[0]), str(row.get("pair") or "")
        # The pair is ``<page>+<value>`` in sorted order (athenaeum.verdicts.make_pair_key).
        page = pair.removeprefix(f"{value}+").removesuffix(f"+{value}")
        if page and page != pair:
            pairs.add((page, value))
    patterns = tuple(e for e in entries if e.pattern is not None)
    if errors:
        lines = ", ".join(map(str, unusable_allowlist_lines(store, location=location)))
        log.warning(
            "wiki/%s: an entry that cannot be used clears nothing (line %s); "
            "athenaeum doctor says what an entry needs",
            ALLOWLIST_FILENAME,
            lines,
        )
    return Allowed(frozenset(pairs), patterns, len(errors))


def _live_verdicts(store: StorageFacade, *, location: str | None) -> list[dict[str, Any]]:
    """The rows of the live verdict partitions; a line that is no row is passed over."""
    files = dir_view(store.directory("wiki", location=location)).files
    rows: list[dict[str, Any]] = []
    for listed in files.list(_VERDICTS, recursive=False, pattern="*.jsonl"):
        if listed.key.name == f"{_VERDICTS}{_VERDICT_HISTORY}":
            continue
        for line in _text(files.read(listed.key.name) or b"").splitlines():
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return rows
