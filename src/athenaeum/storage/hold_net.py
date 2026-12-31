# SPDX-License-Identifier: Apache-2.0
"""The last check before a page others may read is written (athenaeum#4002).

The detectors of the privacy rules run on the page's body. A value they flag may be
written when the page there now already has it, when a person said it is not private
(:mod:`athenaeum.storage.clears`), or when it is the name of the page. Anything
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
import unicodedata
from collections import Counter, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from athenaeum.clock import now_iso
from athenaeum.config_core import ConfigFileError, StorageConfigError
from athenaeum.contact_patterns import normalize_identifier
from athenaeum.models import (
    aliases_of,
    is_dot_page,
    is_surface_page,
    parse_frontmatter,
    resolve_page_type,
    slugify,
)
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
    BY_OPERATOR,
    CLEARS_FILENAME,
    OUTCOME_REVOKED,
    Clears,
    ClearsUnreadable,
    allowlist_rows,
    clear_page_ref,
    read_clears,
    rule_revision,
)
from athenaeum.storage.flagged import flagged_spans, page_links
from athenaeum.storage.screen import ScreeningError
from athenaeum.storage.value_key import ValueKey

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
    "shown_page",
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
#: Stands for the rule when a setting stores such a value nowhere.
STORED_NOWHERE = "stored-nowhere"
#: Said for a page whose name may have the value in it.
UNNAMED_PAGE = "(a page whose name is not shown)"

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
    never taken for a disk that fails. *more* is a sentence on what the owner can do here.
    """

    def __init__(self, page: str, held: Sequence[Held], more: str = "") -> None:
        self.page = page
        self.held = tuple(held)
        super().__init__(". ".join(filter(None, [describe(page, held), more])))


def describe(page: str, held: Sequence[Held]) -> str:
    """One sentence on a hold, with the command that settles it."""
    flagged = [h for h in held if h.rule != UNREADABLE]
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
    renamed = "" if page == UNNAMED_PAGE or page.startswith("name:") else (
        f". If a value is in its name, 'athenaeum entity rename --uid {page} --name \"...\" "
        "--reslug --drop-old-name --apply' gives it another"
    )
    return (
        start + "nobody has decided about them. A page from before may have some too, "
        "because the rules now find more. "
        f"If the page exists, 'athenaeum privacy settle {named}' decides about what is on it"
        + renamed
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
    """The flagged values the text of the page has now, and that of a page it is written
    anew from (:func:`shown_openly`). Whole values: ``ann@..`` is not in ``joann@..``."""
    texts = [parts[1] for data in (stored,) if data is not None and (parts := _parts(data))]
    texts += [p[1] for _, data, text in _SHOWN.get() if text and (p := _parts(data))]
    return {
        _identity(text[s.start : s.end], s.detector)
        for text in texts
        for s in flagged_spans(rules, text, None, config).spans
    }


#: The pages of :func:`shown_openly`: the file name, the page, and whether its text counts.
_SHOWN: ContextVar[tuple[tuple[str, bytes, bool], ...]] = ContextVar("_SHOWN", default=())


@contextmanager
def shown_openly(*pages: tuple[str, bytes], same_page: bool = False) -> Iterator[None]:
    """For the writes inside: what others can see already on *pages*, each a file name and a
    page, is nothing new in the name of another page (athenaeum#4000).

    For a step that takes several pages, as a merge does, or writes a page under another file
    name. With *same_page* it is that very page, so what its text has is not new in a text.
    """
    more = tuple((name, data, same_page) for name, data in pages)
    token = _SHOWN.set((*_SHOWN.get(), *more))
    try:
        yield
    finally:
        _SHOWN.reset(token)


def _in_a_name(value: str) -> str:
    """*value* so that it is the same in a name and in the file name made from it."""
    text = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", value).casefold())
    bare = "".join(c for c in text if c.isalnum())
    return bare[1:] if len(bare) == 11 and bare.isdigit() and bare[0] == "1" else bare


def _names_shown_now(
    rules: Sequence[PrivacyRule], name: str, stored: bytes | None, config: dict[str, Any] | None
) -> set[str]:
    """The flagged values others can see now, on the page *name* or one of
    :func:`shown_openly`."""
    pages = [(name, stored)] if stored is not None else []
    pages += [(file, data) for file, data, _ in _SHOWN.get()]
    found = set()
    for file, data in pages:
        if (parts := _parts(data)) is None:
            continue
        stem = PurePosixPath(file).name.removesuffix(".md")
        for text in (parts[1], *_names(parts[0]), *_file_names(parts[0], stem)):
            spans = flagged_spans(rules, text, None, config).spans
            found |= {_in_a_name(text[s.start : s.end]) for s in spans}
    return found


#: The fields besides the aliases that others see a page by.
_NAMES = ("name", "preferred_name", "description")


def _names(meta: Mapping[str, Any]) -> tuple[str, ...]:
    """What others see of a page without opening it: its names, its summary and its aliases."""
    named = [str(meta.get(key) or "").strip() for key in _NAMES]
    return tuple(filter(None, dict.fromkeys([*named, *aliases_of(meta)])))


def _file_names(meta: Mapping[str, Any], stem: str) -> list[str]:
    """The file name of a page, with dashes, as a detector knows a number, and in words with
    capitals, as it knows a street.

    Nothing when it is made from the name, which is looked at as it is: an entry of the
    allowlist is written like that.
    """
    given = stem.removeprefix(f"{str(meta.get('uid') or '').strip()}-")
    if given == slugify(str(meta.get("name") or "")):
        return []
    return [given, given.replace("-", " ").title()]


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
    same_body = before is not None and before[1] == body
    stem = PurePosixPath(name).name.removesuffix(".md")
    had = () if before is None else _names(before[0])
    new_names = [n for n in _names(meta) if n not in had]
    if before is None:
        new_names += _file_names(meta, stem)
    if same_body and not new_names:
        return Checked("", ())
    uid = str(meta.get("uid") or "").strip()
    # A uid of that form is the name of another page's clears.
    ref = clear_page_ref("" if uid.startswith("name:") else uid, stem)
    try:
        rules = (
            awake_rules(config)
            if routed
            else tuple(rule for rule in active_rules(config) if rule.detectors)
        )
        page_type = resolve_page_type(dict(meta)) or None
        looked = [] if same_body else [(body, flagged_spans(rules, body, page_type, config))]
        linked = page_links(store, body) if any(f.spans for _, f in looked) else []
        found = [
            (t[s.start : s.end], s)
            for t, flags in looked
            for s in flags.spans
            if not any(a <= s.start and s.end <= b for a, b in linked)
        ]
        if found:
            public = _public_values(rules, stored, config)
            found = [(t, s) for t, s in found if _identity(t, s.detector) not in public]
        # Each name for itself, and only when this write brings it.
        named = [(n, flagged_spans(rules, n, page_type, config)) for n in new_names]
        new = [(n[s.start : s.end], s) for n, flags in named for s in flags.spans]
        if new:
            shown = _names_shown_now(rules, name, stored, config)
            found += [(n, s) for n, s in new if _in_a_name(n) not in shown]
        looked += named
    except ConfigFileError:
        raise  # no decision about this page: nothing can be written
    except READ_ERRORS:
        return Checked(shown_page(ref, ()), unreadable)
    held: list[Held] = []
    if any(flags.failed for _, flags in looked):
        held.append(Held(UNREADABLE, UNREADABLE))
    spellings: dict[tuple[str, str, tuple[bool, str]], list[str]] = {}
    for text, span in found:
        same = _identity(text, span.detector)
        if span.rule is not None and span.dropped is None:
            spellings.setdefault((span.rule, span.detector, same), []).append(text)
    values = [
        _Value(rule, detector, tuple(dict.fromkeys(spelled)))
        for (rule, detector, _), spelled in spellings.items()
    ]
    # A setting stores these nowhere, so no clear lets them stay, of whichever rule.
    dropped = {_identity(text, s.detector) for text, s in found if s.dropped is not None}
    decided = _Decided.load(store, config, rules, ref) if values or dropped else None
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
    held += [Held(rule, detector, count) for (rule, detector), count in sorted(counts.items())]
    shown_as = shown_page(ref, (s for v in values for s in v.spellings))
    state = None if decided is None or not held else decided.state_for(shown_as)
    return Checked(shown_as, tuple(held), state)


def shown_page(ref: str, values: Iterable[str]) -> str:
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
        key: ValueKey,
        clears: Clears,
        allowed: Allowed,
        said: Clears,
    ) -> None:
        self._store, self._config, self._ref = store, config, ref
        self._rules = {rule.name: rule for rule in rules}
        self._key, self._clears, self._patterns = key, clears, allowed.patterns
        self._allowed, self._said = allowed, said

    @classmethod
    def load(
        cls,
        store: StorageFacade,
        config: dict[str, Any] | None,
        rules: Sequence[PrivacyRule],
        ref: str,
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
        with_rows = Clears([*clears, *rows])
        return cls(store, config, rules, ref, key, with_rows, allowed, clears)

    def state_for(self, shown: str) -> str | None:
        """What was read about the page, hashed (:func:`decisions_state`)."""
        return decisions_state(self._config, self._said, self._allowed, shown)

    def lets_stay(self, value: _Value) -> bool:
        rule = self._rules[value.rule]
        slot = (self._ref, value.rule, self._key.of(value.spellings[0]))
        own = self._clears.last(*slot)
        if own is not None and own.by == BY_OPERATOR and own.outcome == OUTCOME_REVOKED:
            return False
        rev = rule_revision(rule)
        if self._clears.standing(*slot, rev) is not None:
            return True
        return any(allowlist_matches(s, self._patterns) for s in value.spellings)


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
