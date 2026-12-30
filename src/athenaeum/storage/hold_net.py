# SPDX-License-Identifier: Apache-2.0
"""The last check before a page others may read is written (athenaeum#4002).

The detectors of the privacy rules run on the page's body. A value they flag may be
written when the page there now already has it, when a person said it is not private, or
when the librarian cleared it for this page (:mod:`athenaeum.storage.clears`). Anything
else holds the write: :class:`HeldPublicWrite` is raised, the page stays as it was, and
whoever wrote keeps its source. The check never changes a byte.

What cannot be read holds too: a page that is not text, a detector that fails, a clears
ledger, a key or a rule that cannot be used. An ``athenaeum.yaml`` that cannot be used is
no hold: it stops the write by itself, with its own error.

Only the body is looked at. Frontmatter fields are placed by the placement table.

Each hold is one row per rule and detector in the machine-local ledger ``privacy_holds``
and one log line. Neither has the value.

Layering: the storage seam (tier 3). :class:`~athenaeum.storage.facade.StorageFacade` is
the one caller.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from athenaeum.clock import now_iso
from athenaeum.config_core import ConfigFileError, StorageConfigError
from athenaeum.contact_patterns import normalize_identifier
from athenaeum.models import is_dot_page, is_surface_page, parse_frontmatter, resolve_page_type
from athenaeum.privacy_rules import (
    SCRUBBED_DETECTORS,
    PrivacyRule,
    active_rules,
    awake_rules,
)
from athenaeum.sensitivity import SensitivityConfigError
from athenaeum.storage import local
from athenaeum.storage.allowed import (
    ALLOWLIST_FILENAME,
    Allowed,
    allowed_values,
    allowlist_matches,
)
from athenaeum.storage.attribution_key import AttributionKeyError, stored_attribution_key
from athenaeum.storage.backend import BackendKeyError, ConflictError
from athenaeum.storage.backends.files import wiki_class
from athenaeum.storage.clears import (
    ANY_PAGE,
    BY_LIBRARIAN,
    BY_NAME_FIELD,
    BY_OPERATOR,
    CLEARS_FILENAME,
    OUTCOME_CLEAR,
    OUTCOME_REVOKED,
    Clears,
    ClearsUnreadable,
    allowlist_rows,
    clear_page_ref,
    read_clears,
    rule_revision,
)
from athenaeum.storage.flagged import flagged_spans
from athenaeum.storage.routing import available_adapters
from athenaeum.storage.screen import VAULT_RECORD_DIR, ScreeningError
from athenaeum.storage.value_key import ValueKey
from athenaeum.storage.wiki_dir import dir_view, in_memory
from athenaeum.storage.withheld import STATE_MATCHED, card_from, card_location

#: The open store. Not imported by its type, because the facade imports this module.
StorageFacade = Any

__all__ = [
    "Checked",
    "Held",
    "HeldPublicWrite",
    "READ_ERRORS",
    "UNNAMED_PAGE",
    "decisions_state",
    "hold_counts",
    "hold_rows",
    "is_public_page",
    "recent_holds",
    "record_hold",
    "stored_key",
    "uncleared",
]

log = logging.getLogger(__name__)

HOLDS_KIND = "privacy_holds"

#: Stands for the rule or detector when what stopped the check is not one of them.
UNREADABLE = "unreadable"
#: Stands for the detector beside :data:`UNREADABLE` when it is the recorded decisions that
#: cannot be read. Its count is 0: the values are counted under their rules.
DECISIONS = "recorded-decisions"
#: The same when a decision was made and could not be written down.
NOT_RECORDED = "decision-not-recorded"
#: Stands for the rule when a setting stores such a value nowhere.
STORED_NOWHERE = "stored-nowhere"
#: Said for a page whose name may have the value in it.
UNNAMED_PAGE = "(a page whose name is not shown)"

#: The index :mod:`athenaeum.storage.cards` keeps beside the cards of a rule.
_CARD_INDEX = "_index.jsonl"
_SAFE_REF = re.compile(r"(?:name:)?[A-Za-z0-9._-]{1,200}\Z")
#: What reading the records of a decision may raise. A denied read is an ``OSError``.
READ_ERRORS = (
    OSError,
    ValueError,
    BackendKeyError,
    ConflictError,
    ClearsUnreadable,
    SensitivityConfigError,
    StorageConfigError,
    local.LocalRefusal,
)


@dataclass(frozen=True)
class Held:
    """How many values one detector of one rule flagged that nobody cleared."""

    rule: str
    detector: str
    count: int = 1

    @property
    def decisions_unreadable(self) -> bool:
        """Whether this says that the recorded decisions could not be read."""
        return self.detector == DECISIONS


class Checked(NamedTuple):
    """What the check of one page found: its name in a report and what is held on it.

    ``state`` is :func:`decisions_state` of the records the check itself read. ``None``: one
    could not be read, so the same page may be let through next time.
    """

    page: str
    held: tuple[Held, ...]
    state: str | None = None


def decisions_state(
    config: dict[str, Any] | None, clears: Clears, allowed: Allowed, page: str
) -> str:
    """What the rules, *clears* and *allowed* say about *page*, hashed.

    Of the records only those about this page or every page, so that a run that decides
    about other pages does not count as a change. For :data:`UNNAMED_PAGE`, all of them.
    """
    pages = None if page == UNNAMED_PAGE else {page, ANY_PAGE}
    said = [
        [[rule.name, rule_revision(rule)] for rule in active_rules(config)],
        sorted(
            (c.page, c.rule, c.rev, c.key, c.outcome, c.by)
            for c in clears
            if pages is None or c.page in pages
        ),
        sorted(p for p in allowed.pairs if pages is None or p[0] in pages),
        sorted(str(entry.pattern) for entry in allowed.patterns),
    ]
    return hashlib.sha256(json.dumps(said).encode("utf-8")).hexdigest()


class HeldPublicWrite(ScreeningError, OSError):
    """A page was not written, because it has a value nobody decided about.

    Names the page and the rules, never a value. Also an ``OSError``, as
    :class:`~athenaeum.storage.screen.HeldFileError` is: a pass that leaves a page it
    cannot write and goes on must do the same for this one. It has no ``errno``, so it is
    never taken for a disk that fails.
    """

    def __init__(self, page: str, held: Sequence[Held]) -> None:
        self.page = page
        self.held = tuple(held)
        super().__init__(describe(page, held))


def describe(page: str, held: Sequence[Held]) -> str:
    """One sentence on a hold, with the command that settles it."""
    flagged = [h for h in held if h.rule != UNREADABLE]
    if any(h.detector == NOT_RECORDED for h in held):
        return (
            f"page {page} was not written: a decision about a value in it could not be written "
            "down, so it does not count"
        )
    if not flagged:
        return f"page {page} was not written: the privacy check could not read what it needs"
    rules = ", ".join(sorted({h.rule for h in flagged}))
    count = sum(h.count for h in flagged)
    start = f"page {page} was not written: {count} value(s) in it look private ({rules}) and "
    if any(h.decisions_unreadable for h in held):
        return (
            start + "the decisions recorded about such values cannot be read, so none counts. "
            "The log says which record it is"
        )
    named = page.removeprefix("name:") if page != UNNAMED_PAGE else "--all"
    return (
        start + "nobody has decided about them. A page from before may have some too, "
        "because the rules now find more. "
        f"If the page exists, 'athenaeum privacy settle {named}' decides about what is on it"
    )


def is_public_page(namespace: str, name: str, *, in_wiki: bool) -> bool:
    """Whether an object of a location others may read is a page.

    In the wiki the engine's own files (``_index.md``) are told apart by name. Any other
    location has the rule search has for it, so what search can show is checked.
    """
    if namespace != "pages":
        return False
    if in_wiki:
        return wiki_class(name) == "pages" or is_dot_page(name)
    return is_surface_page(name)


@dataclass(frozen=True)
class _Value:
    """One flagged value: every way it is written, and what flagged it."""

    rule: str
    detector: str
    spellings: tuple[str, ...]

    @property
    def exact(self) -> bool:
        return self.detector not in SCRUBBED_DETECTORS


def _identity(text: str, detector: str) -> tuple[bool, str]:
    """What makes two flagged texts one value: any spelling of an address or number."""
    if detector in SCRUBBED_DETECTORS:
        return True, normalize_identifier(text)
    return False, text


def _parts(data: bytes) -> tuple[Mapping[str, Any], str] | None:
    """The frontmatter and body of a page. What is not a mapping counts as body."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    meta, body = parse_frontmatter(text)
    return (meta, body) if isinstance(meta, dict) else ({}, text)


def _public_values(
    rules: Sequence[PrivacyRule], stored: bytes | None, config: dict[str, Any] | None
) -> set[tuple[bool, str]]:
    """The flagged values the page has now. Whole values: ``ann@..`` is not in ``joann@..``."""
    parts = None if stored is None else _parts(stored)
    if parts is None:
        return set()
    meta, body = parts
    spans = flagged_spans(rules, body, None, config).spans
    return {_identity(body[s.start : s.end], s.detector) for s in spans}


def uncleared(
    store: StorageFacade,
    config: dict[str, Any] | None,
    name: str,
    data: bytes,
    stored: bytes | None,
    *,
    routed: bool,
) -> Checked:
    """How the page is named in a report, and what in *data* nobody cleared.

    *name* is the page's name and *stored* what it has now. *routed* says that the
    store's screen replaces what a sensitivity class finds, so those detectors are left out.
    """
    unreadable = (Held(UNREADABLE, UNREADABLE),)
    parts = _parts(data)
    if parts is None:
        return Checked(UNNAMED_PAGE, unreadable)
    before = None if stored is None else _parts(stored)
    meta, body = parts
    if before is not None and before[1] == body:
        return Checked("", ())
    stem = PurePosixPath(name).name.removesuffix(".md")
    uid = str(meta.get("uid") or "").strip()
    # A uid of that form is the name of another page's clears.
    ref = clear_page_ref("" if uid.startswith("name:") else uid, stem)
    try:
        rules = (
            awake_rules(config)
            if routed
            else tuple(rule for rule in active_rules(config) if rule.detectors)
        )
        flags = flagged_spans(rules, body, resolve_page_type(dict(meta)) or None, config)
        public = _public_values(rules, stored, config) if flags.spans else set()
    except ConfigFileError:
        raise  # no decision about this page: nothing can be written
    except READ_ERRORS:
        return Checked(_shown(ref, ()), unreadable)
    held: list[Held] = []
    if flags.failed:
        held.append(Held(UNREADABLE, UNREADABLE))
    spellings: dict[tuple[str, str, tuple[bool, str]], list[str]] = {}
    for span in flags.spans:
        text = body[span.start : span.end]
        same = _identity(text, span.detector)
        if span.rule is not None and span.dropped is None and same not in public:
            spellings.setdefault((span.rule, span.detector, same), []).append(text)
    values = [
        _Value(rule, detector, tuple(dict.fromkeys(texts)))
        for (rule, detector, _), texts in spellings.items()
    ]
    # A setting stores these nowhere, so no clear lets them stay, of whichever rule.
    dropped = {
        same
        for s in flags.spans
        if s.dropped is not None
        and (same := _identity(body[s.start : s.end], s.detector)) not in public
    }
    decided = _Decided.load(store, config, rules, ref, meta) if values or dropped else None
    open_values = [
        v
        for v in values
        if decided is None or not decided.lets_stay(v)
    ]
    counts = Counter((v.rule, v.detector) for v in open_values)
    if dropped:
        counts[(STORED_NOWHERE, STORED_NOWHERE)] += len(dropped)
    if values and decided is None:
        held.append(Held(UNREADABLE, DECISIONS, 0))
    elif decided is not None and decided.unreadable:
        held.append(Held(UNREADABLE, DECISIONS, 0))
    held += [Held(rule, detector, count) for (rule, detector), count in sorted(counts.items())]
    shown = _shown(ref, (s for v in values for s in v.spellings))
    state = None if decided is None or not held else decided.state_for(shown)
    return Checked(shown, tuple(held), state)


def _shown(ref: str, values: Iterable[str]) -> str:
    """*ref* as a report may show it: not when a flagged value may be in it."""

    def squeezed(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.casefold())

    if not _SAFE_REF.match(ref) or any(s and s in squeezed(ref) for s in map(squeezed, values)):
        return UNNAMED_PAGE
    return ref


def stored_key(store: StorageFacade, config: dict[str, Any] | None) -> ValueKey | None:
    """The store's key, or ``None`` when it has none. Read only: none is made, or moved.

    Raises:
        ValueError: a key is there and cannot be used.
        AccessDenied: this caller may not read it.
    """
    try:
        secret = stored_attribution_key(store.directory(), config)
    except AttributionKeyError as exc:
        log.warning("privacy: %s", exc)
        raise ValueError("the key cannot be used") from exc
    return None if secret is None else ValueKey(secret)


class _Decided:
    """The decisions about one page's values, read once for one write."""

    def __init__(
        self,
        store: StorageFacade,
        config: dict[str, Any] | None,
        rules: Sequence[PrivacyRule],
        ref: str,
        names: str,
        key: ValueKey,
        clears: Clears,
        allowed: Allowed,
        said: Clears,
    ) -> None:
        self._store, self._config, self._ref = store, config, ref
        self._rules = {rule.name: rule for rule in rules}
        self._names = names
        self._key, self._clears, self._patterns = key, clears, allowed.patterns
        self._allowed, self._said = allowed, said
        #: Whether a record could not be read after all, so that the value was held.
        self.unreadable = False
        self._cards: dict[tuple[str, str], _CardFolder] = {}

    @classmethod
    def load(
        cls,
        store: StorageFacade,
        config: dict[str, Any] | None,
        rules: Sequence[PrivacyRule],
        ref: str,
        meta: Mapping[str, Any],
    ) -> _Decided | None:
        """``None`` when any record of a decision cannot be read: then nothing is decided."""
        record = "the key of the value hashes"
        try:
            key = stored_key(store, config)
            record = CLEARS_FILENAME
            clears = read_clears(store)
            if key is None:
                if any(True for _ in clears):
                    log.warning(
                        "privacy: the key of the value hashes is missing, so the rows of %s "
                        "cannot be used",
                        CLEARS_FILENAME,
                    )
                    return None  # rows that cannot be matched, one of which may forbid it
                # Nothing is on record, so any key serves to compare what the allowlist says.
                key = ValueKey(os.urandom(32), stored=False)
            record = f"{ALLOWLIST_FILENAME} or the verdicts in _verdicts/"
            allowed = allowed_values(store)
            # An entry taken off the allowlist no longer counts, though no run has said so
            # in the ledger yet, and a new one counts at once.
            rows = allowlist_rows(clears, allowed.wanted(active_rules(config), key))
        except ConfigFileError:
            raise
        except READ_ERRORS as exc:
            # Only this error is known to have no text of the record in it.
            why = str(exc) if isinstance(exc, ClearsUnreadable) else type(exc).__name__
            log.warning("privacy: %s cannot be used: %s", record, why)
            return None
        names = "\n".join(str(meta.get(field) or "") for field in ("name", "preferred_name"))
        with_rows = Clears([*clears, *rows])
        return cls(store, config, rules, ref, names, key, with_rows, allowed, clears)

    def state_for(self, shown: str) -> str | None:
        """What was read about the page, hashed (:func:`decisions_state`); ``None`` when a
        record could not be read."""
        if self.unreadable:
            return None
        return decisions_state(self._config, self._said, self._allowed, shown)

    def lets_stay(self, value: _Value) -> bool:
        rule = self._rules[value.rule]
        slot = (self._ref, value.rule, self._key.of(value.spellings[0]))
        own = self._clears.last(*slot)
        if own is not None and own.by == BY_OPERATOR and own.outcome == OUTCOME_REVOKED:
            return False
        rev = rule_revision(rule)
        standing = self._clears.standing(*slot, rev)
        if standing is not None and standing.by != BY_LIBRARIAN:
            return True
        if any(allowlist_matches(s, self._patterns) for s in value.spellings):
            return True
        if (
            own is not None
            and (own.by, own.outcome, own.rev) == (BY_NAME_FIELD, OUTCOME_CLEAR, rev)
            and self._is_the_name(rule, value)
        ):
            return True
        return standing is not None and not self._is_withheld(rule, value)

    def _is_the_name(self, rule: PrivacyRule, value: _Value) -> bool:
        """Whether the page still has *value* as its name, which is what the row rests on."""
        named = {
            _identity(self._names[s.start : s.end], s.detector)
            for s in flagged_spans([rule], self._names, None, self._config).spans
            if s.rule is not None
        }
        return _identity(value.spellings[0], value.detector) in named

    def _is_withheld(self, rule: PrivacyRule, value: _Value) -> bool:
        """Whether the librarian also matched *value* for this page, as after a merge.

        The decision step then takes it off the page, so a clear does not let it back on.
        """
        try:
            location = card_location(rule, rule.field_of(value.detector), self._config)
            slot = (location, rule.name)
            if slot not in self._cards:  # read once for all values of this write
                root = available_adapters(self._config)[location].resolve_root(
                    self._store.directory()
                )
                self._cards[slot] = _CardFolder(root, rule.name, self._key)
            by = self._key.exact if value.exact else self._key.of
            keys = {by(s) for s in value.spellings}
            return self._cards[slot].holds(keys, self._ref)
        except ConfigFileError:
            raise
        except READ_ERRORS as exc:
            self.unreadable = True
            log.warning(
                "privacy: the withheld values of rule %s cannot be used: %s",
                rule.name,
                type(exc).__name__,
            )
            return True


#: The cards of a folder that its index does not name, as :meth:`_CardFolder._unnamed` last
#: read them, and what they were read under. Kept while the process runs.
_UNNAMED: dict[str, tuple[tuple[Any, ...], dict[str, set[str]]]] = {}
#: How long a folder must be unchanged before a reading of it is kept: two changes in one
#: tick of a coarse clock look like one.
_SETTLED_NS = 2_000_000_000


class _CardFolder:
    """The withheld values of one rule in one location, read once for one write.

    The index file is read each time. Listing the folder for the cards it does not name
    takes long when there are thousands, so that is done again only after the folder, the
    index or the key has changed. Every way the store writes a card changes the folder.
    """

    def __init__(self, root: Path, rule: str, key: ValueKey) -> None:
        self._files, self._rule, self._key = dir_view(root).files, rule, key
        self._folder = f"{VAULT_RECORD_DIR}/{rule}/"
        raw = self._files.read(f"{self._folder}{_CARD_INDEX}")
        named, self._ids = _indexed(raw)
        found = local.probe(root / self._folder)
        stamp = (
            found.mtime_ns,
            found.ctime_ns,
            found.ino,
            hashlib.sha256(raw or b"").digest(),
            key.exact(""),
        )
        slot = str(root / self._folder)
        kept = _UNNAMED.get(slot)
        if found.mtime_ns is None or in_memory(root):
            self._unnamed_pages = self._unnamed(named)
        elif kept is not None and kept[0] == stamp:
            self._unnamed_pages = kept[1]
        else:
            settled = time.time_ns() - found.mtime_ns > _SETTLED_NS
            self._unnamed_pages = self._unnamed(named)
            if settled:
                _UNNAMED[slot] = (stamp, self._unnamed_pages)

    def _unnamed(self, named: set[str]) -> dict[str, set[str]]:
        """The pages of each matched card that is not in *named*, by the hash of its value."""
        pages: dict[str, set[str]] = {}
        for listed in self._files.list(self._folder, recursive=False, pattern="*.md"):
            if listed.key.name.removeprefix(self._folder).removesuffix(".md") in named:
                continue  # the index says what it holds
            try:
                text = (self._files.read(listed.key.name) or b"").decode("utf-8")
                card = card_from(text, self._rule)
            except ValueError:
                continue  # as the writer of the cards passes it over
            if card is None or card.state != STATE_MATCHED:
                continue
            if card.held_in is not None:
                keys = {card.held_in.key}
            else:
                value = card.value
                keys = set() if value is None else {self._key.of(value), self._key.exact(value)}
            for one in keys:
                pages.setdefault(one, set()).update(card.pages)
        return pages

    def holds(self, keys: set[str], page: str) -> bool:
        """Whether a value with one of *keys* was matched for *page*.

        Raises:
            ValueError: a card the index names for it is missing or damaged, so nobody knows.
        """
        if any(page in self._unnamed_pages.get(key, ()) for key in keys):
            return True
        for record_id in {i for key in keys for i in self._ids.get(key, ())}:
            raw = self._files.read(f"{self._folder}{record_id}.md")
            card = None if raw is None else card_from(raw.decode("utf-8"), self._rule)
            if card is None:
                raise ValueError("a card the index names cannot be read")
            if card.state == STATE_MATCHED and page in card.pages:
                return True
        return False


def _indexed(raw: bytes | None) -> tuple[set[str], dict[str, set[str]]]:
    """The cards the index file names, and which of them it names for each hash.

    None at all when a line is damaged: every card is then read.
    """
    try:
        rows = [json.loads(line) for line in (raw or b"").decode("utf-8").splitlines() if line]
        ids: dict[str, set[str]] = {}
        for row in rows:
            ids.setdefault(str(row["key"]), set()).add(str(row["id"]))
        return {i for named in ids.values() for i in named}, ids
    except (ValueError, KeyError, TypeError, RecursionError):
        return set(), {}


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------

_HELD_THIS_RUN: Counter[str] = Counter()
_RECENT: deque[Checked] = deque(maxlen=100)


def record_hold(
    page: str,
    held: Sequence[Held],
    *,
    writer: str,
    cache_dir: Path | str | None,
    state: str | None = None,
    counted: bool = True,
) -> None:
    """Count, log and write down one hold. A row that cannot be written stops nothing.

    *state* is that of :class:`Checked`, for :func:`recent_holds`. Not *counted*: it says
    more about a hold that was counted already.
    """
    log.warning("privacy: %s", describe(page, held))
    _HELD_THIS_RUN["pages"] += counted
    _RECENT.append(Checked(page, tuple(held), state))
    try:
        ledger = local.ledger(HOLDS_KIND, cache_dir=cache_dir)
        for item in held:
            ledger.append(
                {
                    "at": now_iso(),
                    "page": page,
                    "rule": item.rule,
                    "detector": item.detector,
                    "count": item.count,
                    "writer": writer,
                }
            )
    except (OSError, local.LocalRefusal) as exc:
        log.warning("privacy: a hold could not be recorded (%s)", type(exc).__name__)


def recent_holds(*, reset: bool = False) -> tuple[Checked, ...]:
    """The pages this process held since the last reset, and what on them. For a run that
    has to know which note a hold belongs to: some writers only report that they skipped."""
    found = tuple(dict.fromkeys(_RECENT))
    if reset:
        _RECENT.clear()
    return found


def hold_counts(*, reset: bool = False) -> int:
    """How many page writes this process held since the last reset."""
    count = _HELD_THIS_RUN["pages"]
    if reset:
        _HELD_THIS_RUN.clear()
    return count


def hold_rows(cache_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Every row of the ledger, oldest first; a torn line is passed over."""
    return local.ledger(HOLDS_KIND, cache_dir=cache_dir).read(tolerant=True)
