# SPDX-License-Identifier: Apache-2.0
"""Apply an operator's answer to a comparator-raised question (athenaeum#4158).

A question the comparator raises carries ``comparator:<pair>`` as its source,
which names two pages and no file, so there is nothing to write an answer back
to. The answer is applied to the pages instead, and recorded in the verdict
ledger so the pair is not raised again while both pages are unchanged:

- "no conflict" records ``distinct``;
- "A supersedes B" (or the reverse) retires a side through
  :func:`athenaeum.supersession.enact_supersession`, the path automatic
  supersession uses;
- "A" / "B" to a direction question writes ``refines:`` on that side.

:func:`athenaeum.answer_ingest.ingest_answers` is handed
:func:`apply_comparator_answer` by its caller: this module imports the effect
layer, which ``answers`` must not.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol

import yaml

from athenaeum import storage
from athenaeum.answers import PendingQuestion, answer_body, parse_pending_questions
from athenaeum.comparator import (
    AGENT_RULING_VERSION,
    COEXIST_SEPARATOR,
    HUMAN_RULING_VERSION,
    VERDICT_CONTRADICTION,
    VERDICT_DISTINCT,
    VERDICT_SPECIALIZATION,
    ComparatorPage,
    CompareOutcome,
    asked_fingerprint,
    ledger_outcome,
    page_from_path,
    passages_located,
    ruling_hash,
)
from athenaeum.contact_patterns import (
    is_pii_flagged,
)
from athenaeum.models import (
    aliases_of,
    has_unreadable_frontmatter,
    is_retired,
    is_tombstone,
    parse_refines,
    slugify,
    tombstone_target,
)
from athenaeum.page_labels import labels_of
from athenaeum.storage import RunLock
from athenaeum.supersession import (
    SUPERSESSION_APPLIED,
    SUPERSESSION_LEDGER_NAME,
    SupersessionDecision,
    claim_for,
    records_between,
)
from athenaeum.verdict_effects import (
    CONTRADICTION_STATUS_FLAGGED,
    TEXT_HIDDEN,
    _enact_applied_supersession,
    _rewrite_frontmatter,
    passages_of,
    write_refines_declaration,
)
from athenaeum.verdicts import (
    content_hash,
    iter_live_entries,
    make_pair_key,
    page_id_for_path,
    read_history_entries,
)

log = logging.getLogger(__name__)

_PREFIX = "comparator:"

_SIDE_RE = re.compile(r"^Side (?P<side>[AB]): (?P<id>\S+)\s*$", re.MULTILINE)
# The variant raised when the specific side is known but its path was not.
_NAMED_SPECIFIC_RE = re.compile(
    r"Side [ab] is the more specific claim \(general: (?P<general>[^)\s]+)\)"
)

# The first line of an answer, normalised by :func:`_first_line`. Closed on
# purpose: an answer outside it is held, never guessed at. An answer that writes
# to a page must be the whole line, so "A supersedes B only for contractors"
# retires nothing.
_NO_CONFLICT_RE = re.compile(r"^(?:no|not a) (?:conflict|contradiction)[.!]?$")
_SUPERSEDES_RE = re.compile(r"^(?:side )?([ab]) supersedes (?:side )?([ab])[.!]?$")
_DIRECTION_RE = re.compile(
    r"^(?:side )?([ab])(?: is (?:the )?(?:more )?specific(?: claim| side)?"
    r"| refines (?:side )?([ab]))?[.!]?$"
)
_CONFIRM_RE = re.compile(r"^(?:ratify|approve|yes|done|added)[.!]?$")
# The tag triage appended to a free-text verdict (athenaeum#1995).
_AGENT_TAG_RE = re.compile(r"\s*\(decided_by: agent:(?P<agent>[^)\n]+)\)\s*$")
# A guard result, not a reason: the question has to be put again.
_ASK_AGAIN = "ask-again"
_ONE_LINE_REASON = "answer on one line only; a second line may qualify or withdraw the first"
# athenaeum#4242: an answer in words is applied only as the bare verdict, or the
# verdict followed by ``because`` and one plain sentence. No list of words can
# catch every way of taking a verdict back, so anything else is asked again.
_NEITHER_RE = re.compile(
    r"^neither(?: side)?(?: (?:is )?(?:the )?more specific(?: claim| one)?)?[.!]?$"
)
# Plain ASCII words, with at most the closing full stop.
_PLAIN_SENTENCE_RE = re.compile(r"^[a-z]+(?: [a-z]+)*\.?$")
# Words that could take the verdict back, or ask for something to be done.
_TURNS_IT_RE = re.compile(
    r"\b(?:no|not|wrong|actually|maybe|but|except|only|doubt|a|b|moot|neither|supersedes"
    r"|unless|if|dont|doesnt|didnt|isnt|arent|wasnt|cant|wont"
    r"|other way|side [ab]|no conflict)\b"
    r"|\b(?:set|use|ask|keep|please)(?:s|d|ed|ing)?\b"
    r"|\b(?:delet|remov|merg|fold|renam|mov|updat|chang|archiv|retir|ignor|revers"
    r"|opposit|incorrect)[a-z]*"
)


def _plain_reason(reason: str) -> str | None:
    """*reason* without its full stop, or ``None`` when it may say more than why."""
    if not _PLAIN_SENTENCE_RE.match(reason) or _TURNS_IT_RE.search(reason):
        return None
    return reason.rstrip(".")


def moot_reason(body: str) -> str | None:
    """Why *body*, on one line, says there is nothing to decide, or ``None``."""
    lines = [line for line in body.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    answer = _first_line(body)
    if answer.rstrip(".!") == "moot":
        return "nothing to apply"
    if not answer.startswith("moot because "):
        return None
    return _plain_reason(answer.removeprefix("moot because "))


class _PageNames(Protocol):
    def names_of(self, view: Any, page_id: str) -> list[str]: ...

    def link_owners(
        self, build: Callable[[], dict[str, set[str]]]
    ) -> dict[str, set[str]]: ...


@dataclass(frozen=True)
class _Side:
    page_id: str
    path: Path | None
    page: ComparatorPage | None


def _first_line(answer_body: str) -> str:
    for line in answer_body.splitlines():
        if line.strip():
            return " ".join(line.strip().strip("*\"'`").replace("_", " ").split()).lower()
    return ""


def _opening_form(answer: str, *, direction: bool) -> tuple[str, str]:
    """*answer* as ``(verdict, the reason given for it)``.

    A verdict that retires a page takes no reason. Returns ``(answer, "")`` when
    there is no reason to set aside; the exact forms then decide.
    """
    if direction and _NEITHER_RE.match(answer):
        return "no conflict", ""
    verdict, because, rest = answer.partition(" because ")
    reason = _plain_reason(rest) if because else None
    if reason is None:
        return answer, ""
    if _NO_CONFLICT_RE.match(verdict) or (direction and _NEITHER_RE.match(verdict)):
        return "no conflict", reason
    if (direction and _DIRECTION_RE.match(verdict)) or _CONFIRM_RE.match(verdict):
        return verdict, reason
    return answer, ""


#: What :class:`AnswerReading` can say.
ANSWER_MOOT = "moot"
ANSWER_NO_CONFLICT = "no-conflict"
ANSWER_SUPERSEDES = "supersedes"
ANSWER_SPECIFIC = "specific"
ANSWER_CONFIRMED = "confirmed"

#: The two shapes :func:`question_shape` names.
SHAPE_CONTRADICTION = "contradiction"
SHAPE_DIRECTION = "direction"


@dataclass(frozen=True)
class AnswerReading:
    """What an answer to a comparator question says, before any page is looked at.

    ``verdict`` is one of the ``ANSWER_*`` words, or ``""`` when the question
    does not accept the answer. ``side`` indexes :func:`pair_ids`: the winner of
    a supersession, or the more specific side. ``detail`` is the reason given.
    """

    verdict: str = ""
    side: int = -1
    detail: str = ""
    one_line: bool = True


def question_shape(description: str) -> str:
    """Which closed question *description* asks, or ``""`` for another one."""
    if "actually conflict" in description:
        return SHAPE_CONTRADICTION
    return SHAPE_DIRECTION if _is_direction_write(description) else ""


def pair_ids(source: str, description: str) -> list[str]:
    """The pair's page ids, A first when the Side lines say which page was A."""
    ids = source.removeprefix(_PREFIX).strip().split("+")
    if len(ids) != 2 or not all(ids):
        return ids
    # The pair key is sorted; only the Side lines say which page was A.
    named = {m.group("side"): m.group("id") for m in _SIDE_RE.finditer(description)}
    return [named["A"], named["B"]] if set(named) == {"A", "B"} else ids


def read_answer(source: str, description: str, body: str) -> AnswerReading:
    """Read *body* as an answer to the comparator question *description*.

    The applier and the triage answer class both read through this, so they
    cannot disagree.
    """
    if tag := _AGENT_TAG_RE.search(body):
        body = body[: tag.start()]
    if why := moot_reason(body):
        return AnswerReading(ANSWER_MOOT, detail=why)
    # A second line may take the first one back, so it blocks any write.
    one_line = len([line for line in body.splitlines() if line.strip()]) == 1
    is_direction = "Which side is the more specific claim?" in description
    answer, reason = _opening_form(_first_line(body), direction=is_direction)

    if _NO_CONFLICT_RE.match(answer) and " supersedes " not in answer:
        return AnswerReading(ANSWER_NO_CONFLICT, detail=reason, one_line=one_line)

    if question_shape(description) == SHAPE_CONTRADICTION:
        match = _SUPERSEDES_RE.match(answer)
        if match and match.group(1) != match.group(2):
            side = "ab".index(match.group(1))
            return AnswerReading(ANSWER_SUPERSEDES, side, reason, one_line)
    elif is_direction:
        match = _DIRECTION_RE.match(answer)
        if match and match.group(1) != match.group(2):
            side = "ab".index(match.group(1))
            return AnswerReading(ANSWER_SPECIFIC, side, reason, one_line)
    elif (named := _NAMED_SPECIFIC_RE.search(description)) and _CONFIRM_RE.match(answer):
        ids = pair_ids(source, description)
        if named.group("general") in ids:
            side = 1 - ids.index(named.group("general"))
            return AnswerReading(ANSWER_CONFIRMED, side, reason, one_line)
    return AnswerReading(one_line=one_line)


def _find_sides(
    pending_path: Path, page_ids: list[str], pages: _PageNames | None = None
) -> list[_Side]:
    """The live page behind each id, among the pages beside the pending file.

    A missing, retired or folded page has no path. *pages* is a listing the
    caller shares between questions (athenaeum#4164).
    """
    view = storage.dir_view(pending_path.parent)
    by_id: dict[str, list[str]] = {}
    if pages is None:
        for info in view.pages.list(hidden=True):
            by_id.setdefault(page_id_for_path(Path(info.key.name)), []).append(info.key.name)
    else:
        by_id = {page_id: pages.names_of(view, page_id) for page_id in page_ids}
    found: dict[str, tuple[Path, ComparatorPage]] = {}
    for page_id in page_ids:
        for name in by_id.get(page_id, []):
            path = pending_path.parent / name
            page = page_from_path(path)
            if not (is_retired(page.meta) or is_tombstone(page.meta)):
                found[page_id] = (path, page)
                break
    return [_Side(i, *found.get(i, (None, None))) for i in page_ids]


def _is_direction_write(description: str) -> bool:
    """Whether *description* asks a question whose answer writes ``refines:``."""
    return (
        "Which side is the more specific claim?" in description
        or _NAMED_SPECIFIC_RE.search(description) is not None
    )


def _pages_now(sides: list[_Side]) -> str:
    """The ``**Pages as asked**:`` value for *sides* as they read now."""
    pages = sorted((s.page for s in sides if s.page is not None), key=lambda p: p.id)
    return " ".join(f"{page.id}={asked_fingerprint(page)}" for page in pages)


def _folded_to(old: str, new: str, pending_path: Path, pages: _PageNames | None) -> bool:
    """Whether folds alone lead from the page *old* to the page *new*."""
    seen = {old}
    while old != new:
        page = _find_folded(pending_path, old, pages)
        target = tombstone_target(page.meta) if page else None
        if page and not target:
            # A fold rewrites links to the canonical page's name, not its file name.
            return slugify(str(page.meta.get("name") or "")) == new and not _owned_elsewhere(
                pending_path, new, page.id, pages
            )
        old = slugify(target or "")
        if not old or old in seen:
            return False
        seen.add(old)
    return True


# A page that cannot be read, listed as a possible owner under this mark.
_UNREADABLE = "?"
# Where a page whose name cannot be read is listed: no slug is empty.
_ANY_NAME = ""
_UID_PREFIX_RE = re.compile(r"^[0-9a-f]{6,}-")


class _UnreadableNamesake(Exception):
    """A page that cannot be read may answer to the same name."""


def _recorded_names(raw: bytes) -> list[str] | None:
    """The ``name:`` and ``aliases:`` of a page that will not parse as a whole.

    Each field is parsed on its own, so a quoted or folded value is read as
    written. ``None`` when the name cannot be read: it could be any name.
    """
    if b"\x00" in raw:  # not a text this reads (UTF-16)
        return None
    lines = raw.decode("utf-8-sig", errors="replace").splitlines()
    if lines and lines[0].strip() == "---":
        ends = [i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"]
        lines = lines[1 : ends[0]] if ends else lines[1:]
    names: list[str] = []
    named = False
    for start, line in enumerate(lines):
        if line[:1] in (" ", "\t"):
            continue
        key = line.partition(":")[0].strip().strip("\"'")
        if key not in ("name", "aliases"):
            continue
        end = start + 1
        while end < len(lines) and lines[end][:1] in (" ", "\t", "-"):
            end += 1
        fragment = "\n".join(lines[start:end])
        try:
            value = yaml.safe_load(fragment)[key]
        except (yaml.YAMLError, TypeError, KeyError):
            return None
        values = value if isinstance(value, list) else [value]
        if "\ufffd" in fragment or not all(isinstance(v, str | int) for v in values):
            return None
        names += [str(v) for v in values]
        named = named or key == "name"
    return names if named else None


def _link_owners(pending_path: Path) -> dict[str, set[str]]:
    """Each link text to the live pages that answer to it. Reads every page.

    A page that cannot be read is listed, marked, under its file name and any
    name it can still be seen to record.
    """
    view = storage.dir_view(pending_path.parent)
    owners: dict[str, set[str]] = {}
    for info in view.pages.list(hidden=True):
        name = info.key.name
        if name.startswith("_"):
            continue
        page_id = page_id_for_path(Path(name))
        names = [page_id]
        try:
            page = page_from_path(pending_path.parent / name)
            unreadable = has_unreadable_frontmatter(page.text)
        except (OSError, UnicodeDecodeError) as exc:
            log.warning("comparator answers: cannot read %s: %s", name, exc)
            page, unreadable = None, True
        if unreadable:
            try:
                raw = view.pages.read(name)
            except OSError:
                raw = None
            recorded = None if raw is None else _recorded_names(raw)
            names += [_UID_PREFIX_RE.sub("", page_id)]
            names += recorded or []
            page_id = _UNREADABLE + name
            if recorded is None:
                owners.setdefault(_ANY_NAME, set()).add(page_id)
        elif page is not None:
            if is_retired(page.meta) or tombstone_target(page.meta):
                continue
            names += [str(page.meta.get("name") or ""), *aliases_of(page.meta)]
        for text in names:
            if slug := slugify(text):
                owners.setdefault(slug, set()).add(page_id)
    return owners


def _owned_elsewhere(
    pending_path: Path, slug: str, page_id: str, pages: _PageNames | None
) -> bool:
    """Whether a live page other than *page_id* also answers to the link *slug*.

    A link to a name two pages share may mean either one. The wiki is read only
    when a link changed to a page's name, and once per pass.
    """

    def build() -> dict[str, set[str]]:
        return _link_owners(pending_path)

    owners = pages.link_owners(build) if pages is not None else build()
    found = (owners.get(slug, set()) | owners.get(_ANY_NAME, set())) - {page_id}
    if any(not owner.startswith(_UNREADABLE) for owner in found):
        return True
    if found:
        raise _UnreadableNamesake(", ".join(sorted(o.removeprefix(_UNREADABLE) for o in found)))
    return False


def _find_folded(
    pending_path: Path, page_id: str, pages: _PageNames | None
) -> ComparatorPage | None:
    view = storage.dir_view(pending_path.parent)
    names = (
        pages.names_of(view, page_id)
        if pages is not None
        else [
            info.key.name
            for info in view.pages.list(hidden=True)
            if page_id_for_path(Path(info.key.name)) == page_id
        ]
    )
    if len(names) != 1:
        return None
    page = page_from_path(pending_path.parent / names[0])
    return None if is_retired(page.meta) else page


def _reads_as_asked(
    asked: str, page: ComparatorPage, pending_path: Path, pages: _PageNames | None
) -> bool:
    """Whether *page* still says what its ``**Pages as asked**:`` value records."""
    then, _, then_links = asked.partition(":")
    now, _, now_links = asked_fingerprint(page).partition(":")
    before, after = then_links.split(","), now_links.split(",")
    return (
        then == now
        and len(before) == len(after)
        and all(
            a == b or _folded_to(a, b, pending_path, pages) for a, b in zip(before, after)
        )
    )


def _unchanged_since_asked(
    pq: PendingQuestion,
    pages: list[ComparatorPage],
    store: storage.StorageFacade,
    location: str | None,
) -> bool:
    """Whether the verdict ledger shows both pages as they read when *pq* was asked.

    The comparison that raised a question ledgers both content hashes first.
    One entry has to date from then (a day either side: the ledger and the header
    may count days differently), and every entry from then on has to match the
    pages as they are. A later entry alone proves nothing.
    """
    try:
        asked_on = date.fromisoformat(pq.created_at)
        since = (asked_on - timedelta(days=1)).isoformat()
        until = (asked_on + timedelta(days=1)).isoformat()
    except ValueError:
        return False
    key = make_pair_key(pages[0].id, pages[1].id)
    entries = [e for _, e in iter_live_entries(store, location=location)]
    entries += read_history_entries(store, location=location)
    recent = [e for e in entries if e.pair == key and e.at >= since]
    now = {
        ruled: sorted(ruling_hash(p) if ruled else content_hash(p.text) for p in pages)
        for ruled in (False, True)
    }
    return any(e.at <= until for e in recent) and all(
        sorted(e.basis.content_hashes, key=str)
        == now[e.basis.comparator_version in (HUMAN_RULING_VERSION, AGENT_RULING_VERSION)]
        for e in recent
    )


def _state_guard(
    pq: PendingQuestion,
    sides: list[_Side],
    store: storage.StorageFacade,
    location: str | None,
    pending_path: Path,
    listing: _PageNames | None,
) -> str:
    """Why a direction answer no longer holds for these pages, or ``""``."""
    if not _is_direction_write(pq.description):
        return ""
    pages = [side.page for side in sides if side.page is not None]
    asked = dict(part.partition("=")[::2] for part in pq.pages_as_asked.split())
    if not asked:
        return "" if _unchanged_since_asked(pq, pages, store, location) else _ASK_AGAIN
    try:
        same = all(
            _reads_as_asked(asked.get(page.id, ""), page, pending_path, listing)
            for page in pages
        )
    except _UnreadableNamesake as exc:
        return f"cannot tell which page a link names: {exc} cannot be read"
    return "" if same else _ASK_AGAIN


def _guard(
    pq: PendingQuestion,
    sides: list[_Side],
    store: storage.StorageFacade,
    location: str | None,
    pending_path: Path,
    listing: _PageNames | None,
) -> str:
    """Why a ruling must not touch these two live pages, or ``""``."""
    pages = [side.page for side in sides]
    assert pages[0] is not None and pages[1] is not None
    # The refusal ``record_comparison`` makes: nothing about such a page goes
    # into an in-git ledger.
    if any(is_pii_flagged(page.meta) for page in pages if page is not None):
        return "erasure-class (pii-flagged) page: nothing is written to the in-git ledgers"
    # The answer was given about the passages shown, so both must still be there.
    passages = passages_of(pq.description)
    if passages and not passages_located(passages, pages[0].body, pages[1].body):
        return "page changed since the question was raised"
    return _state_guard(pq, sides, store, location, pending_path, listing)


def _refused(reason: str, sides: list[_Side]) -> tuple[str, str]:
    """What a guard's *reason* does to the answer."""
    if reason == _ASK_AGAIN:
        return "reask", _pages_now(sides)
    return "held", reason


def direction_pages_as_asked(
    pq: PendingQuestion, *, pending_path: Path, pages: _PageNames | None = None
) -> str:
    """The ``**Pages as asked**:`` value to add to an open direction question.

    For one queued before the line existed. An answer given from here on is
    about the pages as they read from here on. ``""`` when there is nothing to
    add: another kind of question, a page gone, or an erasure-class page.
    """
    ids = pq.source.removeprefix(_PREFIX).strip().split("+")
    if not (
        pq.source.startswith(_PREFIX)
        and _is_direction_write(pq.description)
        and len(ids) == 2
        and all(ids)
    ):
        return ""
    try:
        sides = _find_sides(pending_path, ids, pages)
        if any(s.page is None or is_pii_flagged(s.page.meta) for s in sides):
            return ""
        return _pages_now(sides)
    except Exception:  # a page that cannot be read is tried again next run
        log.warning("comparator question %s: could not read its pages", pq.id, exc_info=True)
        return ""


def _clear_contested(pq: PendingQuestion, sides: list[_Side], pending_path: Path) -> None:
    """Lift the contested flag from each side no other open question still names."""
    lift_contested_flag(
        [(side.page_id, side.path) for side in sides], pending_path, except_for=pq.id
    )


def lift_contested_flag(
    pages: list[tuple[str, Path | None]], pending_path: Path, *, except_for: str
) -> None:
    """Lift the contested flag from each ``(page id, path)`` that no open question names,
    apart from the question *except_for*."""

    def _clear(meta: dict[str, Any]) -> None:
        meta.pop("contradictions_detected", None)
        if meta.get("status") == CONTRADICTION_STATUS_FLAGGED:
            del meta["status"]

    for _page_id, path in _flags_to_lift(pages, pending_path, except_for=except_for):
        _rewrite_frontmatter(path, _clear)


def contested_flag_of(meta: Mapping[str, Any]) -> list[str]:
    """The fields of *meta* that say the page is contested, in the order they are in."""
    return [
        name
        for name, value in meta.items()
        if name == "contradictions_detected"
        or (name == "status" and value == CONTRADICTION_STATUS_FLAGGED)
    ]


def _flags_to_lift(
    pages: list[tuple[str, Path | None]], pending_path: Path, *, except_for: str
) -> list[tuple[str, Path]]:
    """Those of *pages* that :func:`lift_contested_flag` has something to do on."""
    open_blocks = [
        other.raw_block
        for other in parse_pending_questions(pending_path)
        if not other.answered and other.id != except_for and other.conflict_type != "duplicate"
        and not other.source.startswith("coordinate-batch:")
    ]
    found: list[tuple[str, Path]] = []
    for page_id, path in pages:
        if path is None:
            continue
        named = re.compile(rf"(?<![\w-]){re.escape(page_id)}(?![\w-])")
        if any(named.search(block) for block in open_blocks):
            continue
        if contested_flag_of(page_from_path(path).meta):
            found.append((page_id, path))
    return found


def _lifted_with(pq: PendingQuestion, sides: list[_Side], pending_path: Path) -> dict[str, Any]:
    """What applying *pq* is about to lift, for the supersession ledger.

    Per page the fields of the contested flag and the field each comes after, so that
    ``decisions unfold`` can put them back where they were. The value of ``status`` is
    always the same; the other one is a yes or no, and any other value is left out.
    """
    lifted: dict[str, Any] = {}
    pages = [(side.page_id, side.path) for side in sides]
    for page_id, path in _flags_to_lift(pages, pending_path, except_for=pq.id):
        meta = page_from_path(path).meta
        names = list(meta)
        lifted[page_id] = [
            {
                "field": name,
                "value": meta[name] if name == "status" or meta[name] in (True, False) else None,
                "after": names[names.index(name) - 1] if names.index(name) else "",
            }
            for name in contested_flag_of(meta)
        ]
    return lifted


def _record(
    store: storage.StorageFacade,
    sides: list[_Side],
    outcome: CompareOutcome,
    *,
    pq: PendingQuestion,
    lock: RunLock,
    location: str | None,
) -> None:
    """Ledger the ruling against the pages as they read AFTER the edits."""
    pages = [page_from_path(s.path) for s in sides if s.path is not None]
    agent = pq.answered_by_agent
    # An answer not known to be a person's is not ledgered as one.
    who = "agent" if agent else "unknown" if pq.answerer_unknown else "human"
    outcome.comparator_version = (
        HUMAN_RULING_VERSION if who == "human" else AGENT_RULING_VERSION
    )
    ledger_outcome(
        store,
        pages[0],
        pages[1],
        outcome,
        lock=lock,
        authority_basis=f"human:{pq.id}" if who == "human" else f"{who}-answer:{pq.id}",
        decided_by=f"agent:{agent}" if agent else f"{who}:{pq.id}",
        location=location,
    )


def apply_comparator_answer(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    pending_path: Path,
    lock: RunLock,
    location: str | None = None,
    pages: _PageNames | None = None,
) -> tuple[str, str]:
    """Apply one answered comparator question. Never raises.

    Returns ``("applied", what_was_done)``, ``("held", why_not)``, or
    ``("reask", pages_line)`` for a direction question whose pages cannot be shown
    to read as they did when it was asked.
    """
    try:
        return _apply(
            pq,
            store,
            pending_path=pending_path,
            lock=lock,
            location=location,
            pages=pages,
        )
    except Exception as exc:
        log.exception("comparator question %s: could not apply the answer", pq.id)
        return "held", f"unexpected error: {type(exc).__name__}: {exc}"


def _apply(
    pq: PendingQuestion,
    store: storage.StorageFacade,
    *,
    pending_path: Path,
    lock: RunLock,
    location: str | None,
    pages: _PageNames | None,
) -> tuple[str, str]:
    ids = pair_ids(pq.source, pq.description)
    if len(ids) != 2 or not all(ids):
        return "held", f"malformed pair reference {pq.source!r}"
    sides = _find_sides(pending_path, ids, pages)
    missing = [s.page_id for s in sides if s.path is None]
    body = answer_body(pq)
    reading = read_answer(pq.source, pq.description, body)
    if tag := _AGENT_TAG_RE.search(body):
        pq = replace(pq, answered_by_agent=pq.answered_by_agent or tag.group("agent").strip())

    specific_named = _NAMED_SPECIFIC_RE.search(pq.description)
    is_direction = "Which side is the more specific claim?" in pq.description
    is_contradiction = question_shape(pq.description) == SHAPE_CONTRADICTION
    if reading.verdict == ANSWER_MOOT:
        return "closed", f"answered moot: {reading.detail}"
    one_line = reading.one_line
    because = f"; reason: {reading.detail}" if reading.detail else ""

    accepted = ['"no conflict"']
    if is_contradiction:
        accepted += ['"A supersedes B"', '"B supersedes A"']
    elif is_direction:
        accepted += ['"A"', '"B" (the more specific side)']
    elif specific_named:
        accepted += ['"yes" (write the declaration)']
    accepted += ['"moot" (nothing to decide any more)']
    bare = '"no conflict"' if is_contradiction else '"A", "B" or "no conflict"'
    words = (
        f"{' or '.join(accepted)}; {bare} or \"moot\" may be followed by "
        '"because" and one plain sentence, and nothing else'
    )

    if reading.verdict == ANSWER_NO_CONFLICT:
        if missing:
            return "applied", f"no conflict; {', '.join(missing)} is gone, so nothing to record"
        if not one_line:
            return "reword", f"{_ONE_LINE_REASON}; answer {words}"
        if reason := _guard(pq, sides, store, location, pending_path, pages):
            return _refused(reason, sides)
        _clear_contested(pq, sides, pending_path)
        _record(
            store,
            sides,
            CompareOutcome(verdict=VERDICT_DISTINCT, separator=[COEXIST_SEPARATOR]),
            pq=pq,
            lock=lock,
            location=location,
        )
        return "applied", (
            "no conflict; recorded, and not raised again while both pages are unchanged"
            + because
        )

    winner = reading.side if reading.verdict == ANSWER_SUPERSEDES else None
    specific = (
        reading.side if reading.verdict in (ANSWER_SPECIFIC, ANSWER_CONFIRMED) else None
    )

    if winner is None and specific is None:
        return "reword", (
            f"the answer is not one this question accepts; answer {words}"
        )
    if not one_line:
        return "reword", f"{_ONE_LINE_REASON}; answer {words}"
    if missing:
        return "held", f"page {', '.join(missing)} no longer exists"
    if reason := _guard(pq, sides, store, location, pending_path, pages):
        return _refused(reason, sides)

    if specific is not None:
        general_side = sides[1 - specific]
        target = sides[specific]
        assert target.path is not None and target.page is not None
        assert general_side.page is not None
        names = {
            slugify(n)
            for n in (target.page_id, str(target.page.meta.get("name") or ""))
            if n
        }
        if names & {slugify(r) for r in parse_refines(general_side.page.meta)}:
            return "held", (
                f"{general_side.page_id} already refines {target.page_id}, and two pages "
                "cannot refine each other; remove that declaration first, or answer the "
                "other side"
            )
        write_refines_declaration(target.path, general_side.page_id)
        _clear_contested(pq, sides, pending_path)
        _record(
            store,
            sides,
            CompareOutcome(verdict=VERDICT_SPECIALIZATION),
            pq=pq,
            lock=lock,
            location=location,
        )
        return "applied", f"{target.page_id} now refines {general_side.page_id}"

    assert winner is not None
    passages = passages_of(pq.description)
    loser = sides[1 - winner]
    winning = sides[winner].page
    assert loser.page is not None and winning is not None
    if TEXT_HIDDEN in pq.description:
        # Asked again without its passages: they are in the record of the first time.
        made = records_between(store, loser.page, winning, action=None, location=location)
        known = [
            found
            for row in reversed(made)
            if isinstance(found := row.get("located_passages"), list)
            and found
            and all(isinstance(p, str) for p in found)
        ]
        if not known:
            return "held", f"its passages are missing from {SUPERSESSION_LEDGER_NAME}"
        passages = next(
            (p for p in known if passages_located(p, loser.page.body, winning.body)), []
        )
        if not passages:
            return "held", "page changed since the question was raised"
    decision = SupersessionDecision(
        action=SUPERSESSION_APPLIED,
        winner_id=sides[winner].page_id,
        loser_id=loser.page_id,
        located_passages=passages,
        conditions={},
        blocked_by=[],
        reason=(
            f"agent:{pq.answered_by_agent} answer to question {pq.id}"
            if pq.answered_by_agent
            else f"unidentified answerer's answer to question {pq.id}"
            if pq.answerer_unknown
            else f"operator answer to question {pq.id}"
        ),
    )
    page_a, page_b = sides[0].page, sides[1].page
    assert page_a is not None and page_b is not None
    _enacted, failure, unrecorded = _enact_applied_supersession(
        decision,
        page_a,
        page_b,
        sides[0].path,
        sides[1].path,
        undo={"question": pq.id, "lifted": _lifted_with(pq, sides, pending_path)},
        store=store,
        location=location,
        now=None,
        by_person=not (pq.answered_by_agent or pq.answerer_unknown),
    )
    if failure is not None and not unrecorded:
        return "held", f"supersession of {loser.page_id} failed: {failure}"
    _clear_contested(pq, sides, pending_path)
    _record(
        store,
        sides,
        CompareOutcome(verdict=VERDICT_CONTRADICTION, conflicting_passages=passages),
        pq=pq,
        lock=lock,
        location=location,
    )
    detail = f"{sides[winner].page_id} supersedes {loser.page_id}"
    if unrecorded:
        detail += f" (the supersession ledger row was not written: {failure})"
    labels = labels_of(storage.root_config(store))
    stored = claim_for(loser.page.meta, loser.page.body, winning.meta, passages, labels=labels)
    if stored != passages:
        detail += (
            f"; the passage of {sides[winner].page_id} is not stored on {loser.page_id}, "
            "which more people may read"
        )
    return "applied", detail
