# SPDX-License-Identifier: Apache-2.0
"""Take back a ``coordinate`` answer: ``athenaeum decisions challenge-coordinate`` (athenaeum#4359).

An answer to a ``coordinate`` item writes values such as ``claimed_scope:`` into the
frontmatter of the pages it names, and :mod:`athenaeum.coordinate_record` records them. A
challenge (:func:`challenge_answer`) undoes that in this order:

1. **The values.** Each page is found by its name, then by its ``uid``, and its recorded
   writes are walked from the newest to the oldest. A field that still holds what the
   answer wrote gets its earlier value back, or is removed if there was none. If the earlier
   value came from another answer that has been challenged as well, the walk goes on to what
   was there before that one, so the order of two challenges does not matter. A page is
   compared by all fields of one dimension together with their ``field_sources`` entries, so
   a value that somebody has since given a source of its own is not taken away.
2. **What was made of them.** The ledger row of a verdict holds the coordinates it was
   decided on. Every verdict the engine reached on a value that is gone now is marked stale,
   whichever pair it is about. The relations it wrote are removed, its open question is
   withdrawn, and the contested flag that came with the question is lifted. A verdict that
   somebody gave by answering a question stands, and so does what rests on it. The same
   goes for a coordinate answer that keeps a pair apart by itself.
3. **The record.** A revocation row says what is settled. It comes after the pages, so a
   challenge that is interrupted can be run again.

Whatever could not be undone is named with the reason. A field that somebody changed since is
settled: it is theirs now. Anything else that is left makes the challenge ``partial``: the
same command goes on where it stopped, and does not touch what it has settled.

An earlier value is never put back when it may have been withdrawn in the meantime: an
erasure or a redaction of a page removes the undo copies filed under any of its names, and a
page without a ``uid``, which cannot be followed through a rename, gets no value back.

Layering: tier 6 (routines). The ledger step for the answer's own pairs stays in
:func:`athenaeum.verdicts.challenge_coordinate_answer`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.answers import parse_pending_questions
from athenaeum.clock import now_iso
from athenaeum.comparator import DECIDED_BY, VERDICT_DISTINCT, _json_safe_dates
from athenaeum.comparator_answers import lift_contested_flag
from athenaeum.config import StorageConfigError
from athenaeum.contact_patterns import is_pii_flagged
from athenaeum.coordinate_record import (
    DERIVED_KIND,
    WRITE_KIND,
    append_rows,
    coordinate_digest,
    is_challenge,
    key_name,
    page_meta,
    read_rows,
    relates_to,
    sources_of,
    state_digest,
    state_of,
    verdict_ref,
)
from athenaeum.decision_framing import is_coordinate_dismissal
from athenaeum.dimensions import coordinate_value, resolve_dimensions
from athenaeum.erasure import ErasureKeyError, key_source_from_config
from athenaeum.models import (
    ACCESS_LEVELS,
    aliases_of,
    is_tombstone,
    parse_access,
    parse_audience,
    parse_frontmatter,
    parse_superseded_by,
    render_frontmatter,
    slugify,
    tombstone_target,
)
from athenaeum.queue_tombstones import withdraw_items, withdraw_pairs
from athenaeum.resolution_claims import (
    CLAIM_KIND,
    RESOLUTION_CLAIMS_VERSION,
    REVOCATION_KIND,
    default_resolution_claims_path,
)
from athenaeum.triage_settled import Settled, append_reversed, read_settled, still_settled
from athenaeum.verdict_effects import parse_coordinate_batch_members
from athenaeum.verdicts import (
    challenge_coordinate_answer,
    iter_live_entries,
    mark_pairs_stale,
    page_id_for_path,
    select_stale_for_coordinate_challenged,
)

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from athenaeum.storage import RunLock, StorageFacade
    from athenaeum.verdicts import VerdictEntry

__all__ = ["ChallengeNotPossible", "challenge_answer", "release_settled"]

#: Bound on the re-plan loop when a page keeps changing under the write.
_ATTEMPTS = 5

# Why something was not undone. Fixed text: it may never carry a value.
_CHANGED = "changed since the answer"
_LATER_ANSWER = "a later answer wrote it"
_NO_PAGE = "the page was not found (removed or retired)"
_FOLDED = "the page has been folded into another page"
_AMBIGUOUS = "several pages carry its uid"
_COPY_GONE = "the copy of the earlier value is no longer in the undo area"
_WIDER = "more people may read the page now than when it held the earlier value"
_NO_UID = "the page has no uid, so a redaction under another name cannot be ruled out"
_NO_KEY = "the key that the record was made with was not found, so nothing can be compared"
_BUSY = "the page kept changing while it was being written"
_VOUCHED = "somebody has given this relation a source of its own"
_ANSWERED = "the question has an answer that is not applied yet; apply it, then run this again"
_UNRECORDED = (
    "nothing says who wrote this relation; remove it, or give `refines` an entry in "
    "`field_sources` if it is right"
)
_FOLDED_ON_IT = "folded on the challenged values; undo it with `athenaeum decisions unfold`"
_SUPERSEDED_ON_IT = "superseded on the challenged values; undo it with `athenaeum decisions unfold`"

#: What is left belongs to somebody else now. Anything else that is left can still be undone.
_SETTLED = frozenset({_CHANGED, _LATER_ANSWER})


class ChallengeNotPossible(RuntimeError):
    """The challenge cannot be carried out now; nothing was changed, so it can be repeated."""


class _Pages:
    """Finds the page a row is about, wherever it is now."""

    def __init__(self, store: StorageFacade, location: str | None) -> None:
        self._wiki = default_resolution_claims_path(store, location=location).parent
        listed = storage.dir_view(self._wiki).pages.list(hidden=True)
        self._paths = [
            path
            for path in sorted(self._wiki / meta.key.name for meta in listed)
            if not path.name.startswith("_")
        ]
        self._by_uid: dict[str, list[Path]] | None = None

    def uid(self, path: Path) -> str | None:
        """The uid on the page at *path*; ``None`` when there is no page to read."""
        data = storage.read_file(path)
        if data is None:
            return None
        return str(page_meta(data.decode("utf-8", errors="replace")).get("uid") or "")

    def meta(self, path: Path) -> dict[str, Any]:
        """The frontmatter of the page at *path* as it is now."""
        return page_meta((storage.read_file(path) or b"").decode("utf-8", errors="replace"))

    def find(self, page_id: str, uid: str) -> tuple[Path | None, str]:
        """``(path, "")``, or ``(None, reason)``."""
        for path in self._paths:
            # A page that had no uid can only be known by its name; it may have one by now.
            if page_id_for_path(path) == page_id and (not uid or self.uid(path) == uid):
                return path, ""
        if not uid:
            return None, _NO_PAGE
        if self._by_uid is None:
            self._by_uid = {}
            for path in self._paths:
                self._by_uid.setdefault(self.uid(path) or "", []).append(path)
        found = self._by_uid.get(uid, [])
        if len(found) == 1:
            return found[0], ""
        return None, _AMBIGUOUS if found else _NO_PAGE


def _wider(then: Mapping[str, Any], now: Mapping[str, Any]) -> bool:
    """Whether the page may be read by more people *now* than *then*; ``True`` when the two
    cannot be compared."""
    then_meta, now_meta = dict(then), dict(now)
    order = [ACCESS_LEVELS[0], "", *ACCESS_LEVELS[1:]]
    before, after = parse_access(then_meta), parse_access(now_meta)
    if then_meta.get("access") != now_meta.get("access"):
        if before not in order or after not in order:
            return True
        if order.index(after) < order.index(before):
            return True
    if is_pii_flagged(then_meta) and not is_pii_flagged(now_meta):
        return True
    if then_meta.get("embedded") is False and now_meta.get("embedded") is not False:
        return True
    public = before == ACCESS_LEVELS[0]
    return not public and not set(parse_audience(now_meta)) <= set(parse_audience(then_meta))


@dataclass(frozen=True)
class _Entry:
    """One recorded write, with what has become of its answer."""

    at: int  #: its place in the ledger
    row: dict[str, Any]
    mine: bool  #: written by the answer that is being challenged now
    challenged_at: int | None  #: the place of the challenge that settled it, if one has


def _walk_back(
    meta: Mapping[str, Any], history: list[_Entry], key: bytes | None
) -> tuple[dict[str, Any], str]:
    """Walk *history* (one page and dimension, oldest first) back from what *meta* holds.

    Returns ``(frontmatter to take the fields from, "")``, or ``({}, reason)`` when the
    fields must stay as they are.
    """
    fields = list(history[-1].row["fields"])
    current: dict[str, Any] = {name: meta[name] for name in fields if name in meta}
    current["field_sources"] = {k: v for k, v in sources_of(meta).items() if k in fields}
    #: The place of the last write that was taken back; ``None`` until one of ours is met.
    reached: int | None = None
    for entry in reversed(history):
        row = entry.row
        if key is None or row.get("key") != key_name(key):
            if reached is None:
                return {}, _NO_KEY
            break
        state = state_digest(state_of(current, fields), key, row)
        wrote, confirmed = state == row["after"], row["before"] == row["after"]
        if entry.mine:
            if not wrote and state != row["before"]:
                if reached is not None:
                    continue
                if any(
                    _went_past(entry, older, state_of(current, fields), key) for older in history
                ):
                    return dict(meta), ""  # an interrupted challenge had got this far
                return {}, _CHANGED
            reached = entry.at
        elif entry.challenged_at is None:
            if wrote and reached is None:
                return {}, _LATER_ANSWER
            if wrote:
                break  # an answer that still stands wrote this value
            continue
        elif not wrote or confirmed:
            continue
        elif reached is None:
            return {}, _CHANGED  # its own challenge left it, or somebody set it again
        elif entry.challenged_at < reached:
            break  # taken back before the later answer: the value came from elsewhere
        else:
            reached = entry.at
        if wrote and not confirmed:
            step = _earlier(row, fields, current)
            if step is None or state_digest(state_of(step, fields), key, row) != row["before"]:
                return {}, _COPY_GONE
            current = step
    return (current, "") if reached is not None else ({}, _CHANGED)


def _went_past(entry: _Entry, older: _Entry, state: Mapping[str, Any], key: bytes) -> bool:
    """Whether *state* is what taking back *entry* and then *older* leaves behind."""
    return (
        older.at < entry.at
        and older.challenged_at is not None
        and older.challenged_at > entry.at
        and older.row["before"] == state_digest(state, key, older.row)
    )


def _earlier(
    row: Mapping[str, Any], fields: list[str], current: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The frontmatter from before *row*, or ``None`` when its copy is gone."""
    absent = set(row.get("absent") or ())
    if absent >= set(fields):
        # Nothing but the absence is needed, so this works after the undo window too.
        return {
            "field_sources": sources_of(current),
            **{k: v for k, v in current.items() if k not in {*fields, "field_sources"}},
        }
    try:
        text = storage.read_undo(str(row.get("undo_id") or "")).decode("utf-8")
    except (storage.UndoError, OSError, UnicodeDecodeError, storage.local.LocalRefusal):
        return None
    return page_meta(text)


def _put_back(meta: dict[str, Any], fields: list[str], earlier: Mapping[str, Any]) -> None:
    """Set *fields* of *meta*, and their ``field_sources`` entries, as *earlier* has them."""
    sources = dict(sources_of(meta))
    old_sources = sources_of(earlier)
    for name in fields:
        for target, old in ((meta, earlier), (sources, old_sources)):
            if name in old:
                target[name] = old[name]
            else:
                target.pop(name, None)
    if sources:
        meta["field_sources"] = sources
    elif sources_of(meta):
        meta.pop("field_sources")


def _undo_page(
    path: Path, histories: list[list[_Entry]], key: bytes | None
) -> list[tuple[str, str]]:
    """Take back every dimension in *histories* on the page at *path*, in one write.

    Returns ``(outcome, reason)`` per dimension; the outcome is ``restored``, ``removed``,
    ``unchanged`` or ``kept``.
    """
    for _attempt in range(_ATTEMPTS):
        files = storage.dir_view(path.parent).files
        found = files.meta(path.name)
        data = files.read(path.name) if found is not None else None
        if found is None or data is None:
            return [("kept", _NO_PAGE)] * len(histories)
        parsed, body = parse_frontmatter(data.decode("utf-8"))
        meta = dict(parsed) if isinstance(parsed, dict) else {}
        if is_tombstone(meta):
            return [("kept", _FOLDED)] * len(histories)
        changed = dict(meta)
        results: list[tuple[str, str]] = []
        for history in histories:
            fields = list(history[-1].row["fields"])
            earlier, reason = _walk_back(meta, history, key)
            if reason:
                results.append(("kept", reason))
            elif state_of(earlier, fields) == state_of(meta, fields):
                results.append(("unchanged", ""))
            elif any(name in earlier for name in fields):
                # A redaction removes the copies of a page by its uid. A copy without one,
                # or of a page that has another uid now, may have escaped it.
                refused = (
                    _NO_UID
                    if not earlier.get("uid") or earlier.get("uid") != meta.get("uid")
                    else _WIDER
                    if _wider(earlier, meta)
                    else ""
                )
                if refused:
                    results.append(("kept", refused))
                    continue
                _put_back(changed, fields, earlier)
                results.append(("restored", ""))
            else:
                _put_back(changed, fields, earlier)
                results.append(("removed", ""))
        if changed == meta:
            return results
        try:
            files.put(
                path.name,
                (render_frontmatter(changed) + body).encode("utf-8"),
                expect=found.version,
            )
        except storage.ConflictError:
            continue  # the page changed since it was read: plan it again
        return results
    return [("kept", _BUSY)] * len(histories)


def _page_key(row: Mapping[str, Any]) -> str:
    """What a revocation row calls the page of *row*."""
    return str(row.get("uid") or row.get("page") or "")


@dataclass
class _Challenge:
    """One run of the command."""

    store: StorageFacade
    location: str | None
    answer_id: str
    config: dict[str, Any] | None
    rows: list[dict[str, Any]]
    key: bytes | None = None
    restored: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    unchanged: list[dict[str, Any]] = field(default_factory=list)
    withdrawn: list[dict[str, Any]] = field(default_factory=list)
    kept: list[dict[str, Any]] = field(default_factory=list)
    #: ``[page, field, ...]`` per page and dimension that this answer has no claim to now.
    settled: list[list[str]] = field(default_factory=list)
    #: The verdicts whose effects are taken back.
    verdicts: list[str] = field(default_factory=list)
    #: Those of them with a relation that could not be removed.
    unfinished: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.pages = _Pages(self.store, self.location)
        self.pending = (
            default_resolution_claims_path(self.store, location=self.location).parent
            / "_pending_questions.md"
        )
        #: The place of the last challenge of this answer that left nothing to do.
        self.done_at = max(
            (
                i
                for i, row in enumerate(self.rows)
                if is_challenge(row)
                and row.get("decision_id") == self.answer_id
                and row.get("complete")
            ),
            default=-1,
        )

    def _settled_at(self, place: int, row: Mapping[str, Any]) -> int | None:
        """The place of the first challenge that settled the write *row*."""
        name = [_page_key(row), *map(str, row.get("fields") or ())]
        for i in range(place + 1, len(self.rows)):
            later = self.rows[i]
            if (
                is_challenge(later)
                and later.get("decision_id") == row.get("decision_id")
                and (later.get("complete") or name in (later.get("settled") or ()))
            ):
                return i
        return None

    def entries(self) -> list[_Entry]:
        """Every recorded write, oldest first."""
        out = []
        for i, row in enumerate(self.rows):
            if row.get("kind") == WRITE_KIND and row.get("fields"):
                settled_at = self._settled_at(i, row)
                ours = row.get("decision_id") == self.answer_id and i > self.done_at
                out.append(_Entry(i, row, ours and settled_at is None, settled_at))
        return out

    def _name(self, page_id: str, path: Path | None) -> dict[str, Any]:
        now = page_id if path is None else page_id_for_path(path)
        return {"page": page_id} if now == page_id else {"page": page_id, "now": now}

    # -- the values -----------------------------------------------------------------------

    def take_back_values(self) -> None:
        """Undo the writes of the answer, page by page."""
        entries = self.entries()
        targets: dict[Path | str, tuple[str, str, Path | None, str]] = {}
        for entry in entries:
            if entry.mine:
                page_id, uid = str(entry.row.get("page") or ""), str(entry.row.get("uid") or "")
                path, reason = self.pages.find(page_id, uid)
                targets[path or _page_key(entry.row)] = (page_id, uid, path, reason)
        for page_id, uid, path, reason in targets.values():
            # The page may have been renamed, or been given a uid, between two answers.
            uids = {uid, self.pages.uid(path) or ""} - {""} if path is not None else {uid} - {""}
            names = {page_id} | {
                str(e.row.get("page")) for e in entries if e.row.get("uid") in uids
            }
            groups: dict[tuple[str, ...], list[_Entry]] = {}
            for entry in entries:
                row_uid = str(entry.row.get("uid") or "")
                if row_uid in uids if row_uid else entry.row.get("page") in names:
                    group = tuple(str(name) for name in entry.row["fields"])
                    groups.setdefault(group, []).append(entry)
            histories = [g for g in groups.values() if any(e.mine for e in g)]
            results = (
                [("kept", reason)] * len(histories)
                if path is None
                else _undo_page(path, histories, self.key)
            )
            for history, (outcome, why) in zip(histories, results, strict=True):
                fields = list(history[-1].row["fields"])
                item = {**self._name(page_id, path), "fields": fields}
                if why:
                    item["reason"] = why
                getattr(self, outcome).append(item)
                if outcome != "kept" or why in _SETTLED:
                    self.settled += [[_page_key(e.row), *fields] for e in history if e.mine]

    # -- what was made of them -------------------------------------------------------------

    def verdicts_on_gone_values(self, verdicts: list[VerdictEntry]) -> list[VerdictEntry]:
        """The verdicts in *verdicts* that were decided on a value the answer wrote and the
        page does not hold any more."""
        registry = resolve_dimensions(self.config)
        found: dict[int, VerdictEntry] = {}
        for i, row in enumerate(self.rows):
            if (
                i <= self.done_at
                or row.get("kind") != WRITE_KIND
                or row.get("decision_id") != self.answer_id
                or self.key is None
                or row.get("key") != key_name(self.key)
                or not row.get("coord")
            ):
                continue
            dimension = registry.get(str(row.get("dimension")))
            path, _reason = self.pages.find(str(row.get("page")), str(row.get("uid") or ""))
            if dimension is None or path is None:
                continue
            held = _json_safe_dates(coordinate_value(dimension, self.pages.meta(path)))
            if coordinate_digest(held, self.key, row) == row["coord"]:
                continue
            names = {row.get("page"), page_id_for_path(path)}
            for entry in verdicts:
                for side, coords in zip(entry.pair.split("+", 1), entry.basis.coords):
                    if (
                        side in names
                        and isinstance(coords, Mapping)
                        and coordinate_digest(coords.get(dimension.name), self.key, row)
                        == row["coord"]
                        and not self._stands(entry)
                    ):
                        found[id(entry)] = entry
        return list(found.values())

    def _stands(self, entry: VerdictEntry) -> bool:
        """Whether something else keeps the pages of *entry* apart: both still hold their
        values on a dimension that separated them, such as one from another answer. (The
        ledger step marks the verdicts that name the challenged answer itself.)"""
        if entry.verdict != VERDICT_DISTINCT:
            return False
        registry = resolve_dimensions(self.config)
        sides = [self.pages.find(page_id, "")[0] for page_id in entry.pair.split("+", 1)]
        for name in entry.separator:
            dimension = registry.get(name)
            if dimension is not None and all(
                path is not None
                and isinstance(coords, Mapping)
                and coords.get(name)
                == _json_safe_dates(coordinate_value(dimension, self.pages.meta(path)))
                for path, coords in zip(sides, entry.basis.coords)
            ):
                return True
        return False

    def take_back_effects(
        self, gone: list[VerdictEntry], current: dict[str, VerdictEntry]
    ) -> set[str]:
        """Undo what the engine did because of the verdicts *gone*; returns the pairs to
        compare again. *current* holds the verdict that counts for each pair: one a person
        gave leaves the pair alone, and a later one of the engine keeps its question."""
        ours = [entry for entry in gone if _follows_the_pages(current[entry.pair])]
        self.verdicts = sorted({verdict_ref(entry) for entry in ours})
        standing = {
            verdict_ref(entry)
            for entry in current.values()
            if not entry.stale and verdict_ref(entry) not in self.verdicts
        }
        reopen = self._take_back_relations(standing)
        pairs = sorted({entry.pair for entry in ours if current[entry.pair] is entry})
        self._name_retired_pages(pairs, ours)
        self._withdraw_questions(pairs)
        return reopen | set(pairs)

    def _take_back_relations(self, standing: set[str]) -> set[str]:
        """Remove the relations that only :attr:`verdicts` back, not one in *standing*.
        Returns the pairs they are about."""
        relations = [
            (i, row, (_page_key(row), row.get("field"), row.get("of")))
            for i, row in enumerate(self.rows)
            if row.get("kind") == DERIVED_KIND
        ]
        seen = {name for _i, row, name in relations if row.get("verdict") in standing}
        pairs: set[str] = set()
        for i, row, relation in relations:
            if row.get("verdict") not in self.verdicts or relation in seen:
                continue
            if any(
                is_challenge(later) and row["verdict"] in (later.get("verdicts") or ())
                for later in self.rows[i + 1 :]
            ):
                continue  # taken back before: what is there now was written since
            seen.add(relation)
            page_id, name, of = str(row["page"]), str(row["field"]), str(row["of"])
            path, reason = self.pages.find(page_id, str(row.get("uid") or ""))
            if path is not None:
                reason = _drop_relation(path, name, of)
            if reason == _CHANGED:
                pairs.add(str(row["pair"]))
                continue  # the page does not hold the relation any more
            item = {**self._name(page_id, path), "fields": [name], "of": of}
            if reason:
                self.kept.append({**item, "reason": reason})
                self.unfinished.add(row["verdict"])
            else:
                self.removed.append(item)
                pairs.add(str(row["pair"]))
        return pairs

    def name_unrecorded_relations(
        self, pairs: Iterable[str], current: dict[str, VerdictEntry]
    ) -> None:
        """Name each `refines:` between *pairs* that nothing accounts for. It decides the
        pair, and an earlier version may have written it because of the answer."""
        known = {
            (str(row.get("page")), str(row.get("of")))
            for row in self.rows
            if row.get("kind") == DERIVED_KIND
        }
        before = set()
        uids = {}
        for row in self.rows:
            if row.get("kind") == WRITE_KIND and row.get("decision_id") == self.answer_id:
                uids[str(row.get("page"))] = str(row.get("uid") or "")
                before |= {(str(row.get("page")), other) for other in row.get("related") or ()}
        for pair in sorted(set(pairs) - {""}):
            entry = current.get(pair)
            if entry is not None and (not _follows_the_pages(entry) or self._stands(entry)):
                continue
            sides = pair.split("+", 1)
            for page_id, other in zip(sides, reversed(sides)):
                path, _reason = self.pages.find(page_id, uids.get(page_id, ""))
                if path is None or (page_id, other) in known | before:
                    continue
                meta = self.pages.meta(path)
                if relates_to(meta, other) and "refines" not in sources_of(meta):
                    item = {**self._name(page_id, path), "fields": ["refines"], "of": other}
                    self.kept.append({**item, "reason": _UNRECORDED})

    def _name_retired_pages(self, pairs: list[str], stale: list[VerdictEntry]) -> None:
        """Name the pages that were folded or superseded on a value that is gone."""
        decided = {(entry.pair, entry.verdict) for entry in stale}
        for pair in pairs:
            sides = pair.split("+", 1)
            for page_id, other in zip(sides, reversed(sides)):
                path, _reason = self.pages.find(page_id, "")
                if path is None:
                    continue
                meta = self.pages.meta(path)
                if (pair, "duplicate") in decided and _names(tombstone_target(meta), other):
                    item = {"page": page_id, "fields": ["folded_into"], "reason": _FOLDED_ON_IT}
                elif (pair, "contradiction") in decided and _names(
                    parse_superseded_by(meta), other
                ):
                    item = {
                        "page": page_id,
                        "fields": ["superseded_by"],
                        "reason": _SUPERSEDED_ON_IT,
                    }
                else:
                    continue
                self.kept.append(item)

    def _withdraw_questions(self, pairs: list[str]) -> None:
        """Withdraw the open questions the engine asked about *pairs*, unless somebody has
        answered. The next comparison asks again if it has to."""
        sources = {f"comparator:{pair}": pair for pair in pairs}
        asked = [pq for pq in parse_pending_questions(self.pending) if pq.source.strip() in sources]
        withdraw = {}
        for pq in asked:
            pair = sources[pq.source.strip()]
            item = {"question": pq.id, "pair": pair}
            if pq.answered or self._has_answer_file(pq.id):
                self.kept.append({**item, "reason": _ANSWERED})
                continue
            if pq.conflict_type != "duplicate":
                sides = [(page, self.pages.find(page, "")[0]) for page in pair.split("+", 1)]
                # First the flag: once the question is gone, nothing leads to it.
                lift_contested_flag(sides, self.pending, except_for=pq.id)
            withdraw[pq.id] = "an answer that it rested on was challenged"
            self.withdrawn.append(item)
        if withdraw:
            withdraw_items(storage.dir_view(self.pending.parent), withdraw)
        self._withdraw_coordinate_questions(set(pairs))

    def _withdraw_coordinate_questions(self, pairs: set[str]) -> None:
        """The same for *pairs* in open coordinate items; a batch keeps its other pairs."""
        taken: dict[str, set[str]] = {}
        for pq in parse_pending_questions(self.pending):
            about = {str(m["pair"]) for m in parse_coordinate_batch_members(pq.description)}
            if pq.answered or not about & pairs:
                continue
            items = [{"question": pq.id, "pair": pair} for pair in sorted(about & pairs)]
            if self._has_answer_file(pq.id):
                self.kept += [{**item, "reason": _ANSWERED} for item in items]
            else:
                taken[pq.id] = about & pairs
                self.withdrawn += items
        if taken:
            withdraw_pairs(
                storage.dir_view(self.pending.parent),
                taken,
                "an answer that it rested on was challenged",
            )

    def _has_answer_file(self, question_id: str) -> bool:
        """Whether an answer to *question_id* is on its way. One that was challenged is not:
        its file stays on disk and is never applied again."""
        challenged = {
            f"answers/{row.get('answer_file')}"
            for row in self.rows
            if row.get("kind") == WRITE_KIND and row.get("decision_id") == self.answer_id
        }
        return any(
            name.startswith("answers/")
            and name not in challenged
            and question_id.encode("utf-8") in self.store.raw.read(name)
            for name in self.store.raw.names()
        )

    # -- the record ------------------------------------------------------------------------

    @property
    def left(self) -> int:
        """How much is left that the command could still undo."""
        return sum(1 for item in self.kept if item["reason"] not in _SETTLED)

    def record(self, pairs: set[str], *, complete: bool) -> None:
        """Add the revocation row, unless the last one of this answer says the same."""
        earlier = [
            r for r in self.rows if is_challenge(r) and r.get("decision_id") == self.answer_id
        ]
        open_one = earlier[-1] if earlier and not earlier[-1].get("complete") else None
        # What an earlier run settled is not looked at again, so it is carried along.
        settled = {tuple(x) for x in [*self.settled, *((open_one or {}).get("settled") or ())]}
        row = {
            "v": RESOLUTION_CLAIMS_VERSION,
            "kind": REVOCATION_KIND,
            "decision_id": self.answer_id,
            "reason": "coordinate answer challenged",
            "challenged_pairs": sorted(pairs - {""}),
            "answer_files": sorted(
                {
                    str(r.get("answer_file"))
                    for r in self.rows
                    if r.get("kind") == WRITE_KIND and r.get("decision_id") == self.answer_id
                }
            ),
            "complete": complete,
            "settled": [list(x) for x in sorted(settled)],
            "verdicts": [ref for ref in self.verdicts if ref not in self.unfinished],
        }
        if open_one and {k: v for k, v in open_one.items() if k != "revoked_at"} == row:
            return
        append_rows(self.store, self.location, [{**row, "revoked_at": now_iso()}])


def _names(value: str | None, page_id: str) -> bool:
    return bool(value) and slugify(str(value)) == slugify(page_id)


def _drop_relation(path: Path, name: str, of: str) -> str:
    """Remove *of* from the list field *name* of the page at *path*; ``""`` when it is
    done, or the reason why it stays (:data:`_CHANGED` when it was not there)."""
    for _attempt in range(_ATTEMPTS):
        files = storage.dir_view(path.parent).files
        found = files.meta(path.name)
        data = files.read(path.name) if found is not None else None
        if found is None or data is None:
            return _CHANGED
        meta, body = parse_frontmatter(data.decode("utf-8"))
        meta = dict(meta) if isinstance(meta, dict) else {}
        if is_tombstone(meta):
            return _FOLDED
        raw = meta.get(name)
        listed = [str(v) for v in raw] if isinstance(raw, list) else [str(raw)] if raw else []
        left = [value for value in listed if not _names(value, of)]
        if left == listed:
            return _CHANGED
        if name in sources_of(meta):
            return _VOUCHED
        if left:
            meta[name] = left
        else:
            del meta[name]
        try:
            files.put(
                path.name, (render_frontmatter(meta) + body).encode("utf-8"), expect=found.version
            )
        except storage.ConflictError:
            continue
        return ""
    return _BUSY


def _pairs_in(answers: list[str]) -> set[str]:
    """The pairs that the coordinate *answers*, as the ledger holds them, are about."""
    pairs: set[str] = set()
    for text in answers:
        try:
            pairs |= {str(item["pair"]) for item in json.loads(text)["answers"]}
        except (ValueError, TypeError, KeyError):
            continue
    return pairs


def _follows_the_pages(entry: VerdictEntry) -> bool:
    """Whether the verdict was read from the pages, and not ruled by a person."""
    return bool(entry.basis.coord_origins) or entry.decided_by == DECIDED_BY


def release_settled(
    store: StorageFacade,
    answer_id: str,
    result: Mapping[str, Any],
    config: dict[str, Any] | None = None,
) -> tuple[bool, list[str]]:
    """After a challenge with *result*: whether pages are still held because triage gave
    *answer_id* without a person, and what is left of it. They are free once nothing is
    (athenaeum#4361).

    A page that was folded is out of use, so there the page that was kept counts: it is free
    once it has none of the values, because they were removed or replaced.
    """
    try:
        answer = read_settled(store, taken_back=True).get(answer_id)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return True, [str(exc)]
    if answer is None:
        return False, []
    rows = [
        row
        for row in read_rows(store, None)
        if row.get("kind") == WRITE_KIND and row.get("decision_id") == answer_id
    ]
    pages = _Pages(store, None)
    kept_pages, missing = _kept_pages(pages, answer)
    folded = [row for row in rows if _is_folded(pages, row, kept_pages)]
    names = {str(row.get("page")) for row in folded}
    kept = [k for k in result["values"]["kept"] if k.get("page") not in names]
    in_use = [row for row in rows if row not in folded]
    left = _fields_left(pages, in_use) + missing
    left += _passed_on(store, pages, kept_pages, rows, config)
    done = result["values"]["status"] != "not-recorded" and not kept and not left
    if done and still_settled(store, answer_id):
        append_reversed(store, answer_id)
    return not done or still_settled(store, answer_id), left


def _kept_pages(pages: _Pages, answer: Settled) -> tuple[set[Path], list[str]]:
    """The pages a fold may have passed a value of *answer* on to, and those not found."""
    found: set[Path] = set()
    away: list[tuple[str, frozenset[str]]] = []
    for name, uids in answer.kept:
        here = [pages.find(name, "")[0], *(pages.find("", uid)[0] for uid in uids)]
        if any(here):
            found |= {path for path in here if path is not None}
        else:
            away.append((name, uids))
    merged = {uid for path in found for uid in _merged_uids(pages.meta(path))}
    return found, sorted({f"{name}: {_NO_PAGE}" for name, uids in away if not uids & merged})


def _is_folded(pages: _Pages, row: Mapping[str, Any], kept_pages: set[Path]) -> bool:
    """Whether the page of *row* is out of use now: a tombstone, or merged by ``dedupe``,
    which removes the page and notes its uid on the kept one. A record of a fold does not
    say so: a merge that creates a page leaves its sources live, and a fold can be refused."""
    uid = str(row.get("uid") or "")
    path, _reason = pages.find(str(row.get("page")), uid)
    if path is not None:
        return bool(kept_pages) and is_tombstone(pages.meta(path))
    return any(uid in _merged_uids(pages.meta(kept)) for kept in kept_pages)


def _merged_uids(meta: Mapping[str, Any]) -> set[str]:
    listed: set[str] = set()
    for name in ("merged_from", "merged_from_sources"):
        listed |= {str(uid) for uid in meta.get(name) or ()}
    return listed


def _fields_left(pages: _Pages, rows: list[dict[str, Any]]) -> list[str]:
    """``page: field`` for each field an answer added in *rows* that its page still has,
    whoever has set it since; also a page that is not found. An answer triage gave only ever
    adds, so with none of these left, and nothing in ``kept``, it is taken back."""
    left = []
    for row in rows:
        page_id = str(row.get("page"))
        path, reason = pages.find(page_id, str(row.get("uid") or ""))
        if path is None:
            left.append(f"{page_id}: {reason}")
            continue
        meta = pages.meta(path)
        left += [f"{page_id}: {name}" for name in row.get("absent") or () if name in meta]
    return sorted(set(left))


def _passed_on(
    store: StorageFacade,
    pages: _Pages,
    kept: set[Path],
    rows: list[dict[str, Any]],
    config: dict[str, Any] | None,
) -> list[str]:
    """``page: field`` for each value of *rows* that a page of *kept* has now, also as an
    alias, where a fold puts the subject that it does not choose."""
    if not kept:
        return []
    try:
        key = key_source_from_config(config, store).load()
    except (ErasureKeyError, StorageConfigError):
        key = None
    registry = resolve_dimensions(config)
    left = set()
    for path in kept:
        meta = pages.meta(path)
        for row in rows if not is_tombstone(meta) else ():
            dimension = registry.get(str(row.get("dimension")))
            value = _json_safe_dates(coordinate_value(dimension, meta)) if dimension else None
            known = key is not None and row.get("key") == key_name(key)
            # Without the key nobody can tell whose value it is, so it counts.
            if value is not None and (
                not known or key is None or coordinate_digest(value, key, row) == row["coord"]
            ):
                left.add(f"{path.stem}: {', '.join(row['fields'])}")
            if known and key is not None and any(
                coordinate_digest(alias, key, row) == row["coord"] for alias in aliases_of(meta)
            ):
                left.add(f"{path.stem}: aliases")
    return sorted(left)


def challenge_answer(
    store: StorageFacade,
    answer_id: str,
    *,
    lock: RunLock,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> dict[str, Any]:
    """Take back the coordinate answer *answer_id*: its values, then what was made of them.

    Returns what :func:`athenaeum.verdicts.challenge_coordinate_answer` returns, plus
    ``values``: ``status``, ``left`` (how much is left to undo) and the lists ``restored``,
    ``removed``, ``unchanged``, ``withdrawn`` and ``kept``. They name pages, fields and
    questions and never hold a value. ``ok`` is ``False`` when the answer still has an
    effect. ``status`` is

    - ``taken-back``: nothing of the answer is left, except fields in ``kept`` that somebody
      changed since;
    - ``partial``: something is left; see ``kept``, and run it again;
    - ``already-challenged``: an earlier challenge left nothing to do; nothing was changed;
    - ``not-recorded``: the answer was applied before its values were recorded, so only the
      verdicts are marked;
    - ``nothing-written``: the answer dismissed the item, so there is nothing to take back;
    - ``unknown``: nothing names this answer.

    The question is not queued here. The next comparison of the pair decides it afresh, and
    asks again if it still has to.
    """
    run = _Challenge(store, location, answer_id, config, read_rows(store, location))
    recorded = any(
        i > run.done_at and row.get("kind") == WRITE_KIND and row.get("decision_id") == answer_id
        for i, row in enumerate(run.rows)
    )
    verdicts = [entry for _, entry in iter_live_entries(store, location=location)]
    current = {entry.pair: entry for entry in verdicts}
    pairs = set(select_stale_for_coordinate_challenged(list(current.values()), answer_id))
    claims = [
        str(row.get("verdict") or "")
        for row in run.rows
        if row.get("kind") == CLAIM_KIND
        and row.get("decision_id") == answer_id
        and row.get("decision_type") == "coordinate"
    ]
    also_stale: dict[str, str] = {}
    if recorded:
        try:
            run.key = key_source_from_config(config, store).load()
        except (ErasureKeyError, StorageConfigError) as exc:
            # A key that is locked away now is not a key that is gone.
            raise ChallengeNotPossible(
                f"the key of the recorded writes cannot be read, so nothing was changed: {exc}"
            ) from exc
        run.take_back_values()
        gone = run.verdicts_on_gone_values(verdicts)
        reopen = run.take_back_effects(gone, current)
        also_stale = {
            pair: f"decided on a value of the challenged answer {answer_id!r}"
            for pair in reopen - pairs
            # A relation goes with its value, but what separates its pages by itself stays.
            if _follows_the_pages(current[pair]) and not run._stands(current[pair])
        }
        pairs |= set(also_stale) | {
            str(row.get("pair") or "")
            for row in run.rows
            if row.get("kind") == WRITE_KIND and row.get("decision_id") == answer_id
        }
        run.name_unrecorded_relations(pairs | {entry.pair for entry in gone}, current)
        status = "partial" if run.left else "taken-back"
    elif run.done_at >= 0:
        status = "already-challenged"
    elif claims and is_coordinate_dismissal(claims[-1]):
        status = "nothing-written"
    elif pairs or claims:
        status = "not-recorded"
        run.name_unrecorded_relations(pairs | _pairs_in(claims), current)
    else:
        status = "unknown"
    marked = mark_pairs_stale(store, also_stale, lock=lock, location=location)
    if status in ("taken-back", "partial", "not-recorded"):
        # After the pages: until this row is there, a second run finishes the first. Before
        # the answer's own verdicts: a question that is asked again has to see it.
        run.record(pairs, complete=status == "taken-back")
    result = challenge_coordinate_answer(store, answer_id, lock=lock, location=location)
    result["marked_stale"] += marked
    result["pairs"] = sorted({*result["pairs"], *also_stale})
    result["ok"] = status not in ("partial", "not-recorded")
    values = {
        "status": status,
        "left": run.left,
        "restored": run.restored,
        "removed": run.removed,
        "unchanged": run.unchanged,
        "withdrawn": run.withdrawn,
        "kept": run.kept,
    }
    return {**result, "values": values}
