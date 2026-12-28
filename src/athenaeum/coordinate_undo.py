# SPDX-License-Identifier: Apache-2.0
"""Take back what a ``coordinate`` answer wrote (athenaeum#4359).

An answer to a ``coordinate`` item writes values such as ``claimed_scope:`` into the
frontmatter of the pages it names. ``athenaeum decisions challenge-coordinate`` has to put
back what was there before, so that the next comparison does not read the challenged
values.

**What is recorded, and where.** :func:`record_answer_writes` runs just before the answer
writes a pair. It copies each page into the shared undo area
(``docs/design/undo-window.md``) and appends one row per page and dimension to
``_resolution_claims.jsonl``, the ledger that already holds the answer itself. A row names
the answer, the page and the frontmatter fields, says which fields were absent, and holds
the id of the undo copy and a keyed hash
(:func:`athenaeum.erasure.erasure_content_hash`) of the fields before and after. It never
holds a value: an earlier value may be private, and the ledger is read more widely than the
page. The earlier values are only in the undo copy, which an erasure of the page removes
and which is purged after ``librarian.undo_window_days``.

**What a challenge does.** :func:`challenge_answer` finds each page (by its name, then by
its ``uid``) and walks the page's rows from the newest to the oldest:

- A field that still holds what the answer wrote gets its earlier value back, or is removed
  if there was none. If that earlier value came from another answer that has been
  challenged as well, the walk goes on to what was there before that one, so the order of
  two challenges does not matter.
- Anything else is left alone and named with the reason: changed since, written by a later
  answer, page folded or gone, undo copy purged, or a page that more people may read now
  than when the value was on it.

Then a revocation row records the challenge, and the verdicts are marked stale as before.
That row comes last of the page work, so a challenge that is interrupted can be run again:
a field that already holds its earlier value counts as done.

A page is compared by the state of all fields of one dimension, together with their
``field_sources`` entries, so a value that somebody has since given a source of its own is
not taken away.

Layering: tier 6 (routines). The ledger step stays in
:func:`athenaeum.verdicts.challenge_coordinate_answer`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.comparator import DECIDED_BY
from athenaeum.config import StorageConfigError
from athenaeum.erasure import ErasureKeyError, erasure_content_hash, key_source_from_config
from athenaeum.models import (
    ACCESS_LEVELS,
    is_tombstone,
    parse_access,
    parse_audience,
    parse_frontmatter,
    render_frontmatter,
)
from athenaeum.pending_merges import _write_coordinate
from athenaeum.pii import is_pii_flagged
from athenaeum.resolution_claims import (
    CLAIM_KIND,
    RESOLUTION_CLAIMS_VERSION,
    REVOCATION_KIND,
    default_resolution_claims_path,
)
from athenaeum.verdicts import (
    challenge_coordinate_answer,
    iter_live_entries,
    mark_pairs_stale,
    page_id_for_path,
    select_stale_for_coordinate_challenged,
)

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from athenaeum.dimensions import Dimension
    from athenaeum.storage import RunLock, StorageFacade
    from athenaeum.verdicts import VerdictEntry

__all__ = [
    "WRITE_KIND",
    "ChallengeNotPossible",
    "PageWrite",
    "WriteNotRecorded",
    "challenge_answer",
    "challenged_pairs",
    "is_challenged_file",
    "pairs_to_ask_again",
    "record_answer_writes",
]

#: The ``kind`` of a row that says what one answer wrote into one page.
WRITE_KIND = "coordinate-write"

#: Bound on the re-plan loop when a page keeps changing under the write.
_ATTEMPTS = 5

# Why a field was not put back. Fixed text: it may never carry a value.
_CHANGED = "changed since the answer"
_LATER_ANSWER = "a later answer wrote it"
_NO_PAGE = "the page was not found (removed or retired)"
_FOLDED = "the page has been folded into another page"
_AMBIGUOUS = "several pages carry its uid"
_COPY_GONE = "the copy of the earlier value is no longer in the undo area"
_WIDER = "more people may read the page now than when it held the earlier value"
_NO_KEY = "the key that the record was made with is gone, so a later change cannot be ruled out"
_BUSY = "the page kept changing while it was being written"


class ChallengeNotPossible(RuntimeError):
    """The challenge cannot be carried out now; nothing was changed, so it can be repeated."""


class WriteNotRecorded(RuntimeError):
    """What an answer is about to write cannot be recorded, so it must not write it."""


@dataclass(frozen=True)
class PageWrite:
    """One page an answer is about to write: its text before and after."""

    page_id: str
    path: Path
    before: str
    after: str
    dimensions: tuple[Dimension, ...]


def _fields_of(dimension: Dimension) -> tuple[str, ...]:
    """The frontmatter fields the coordinate of *dimension* is written to."""
    if dimension.name == "valid-time":
        return ("valid_from", "valid_until")
    probe: dict[str, Any] = {}
    _write_coordinate(probe, dimension, "x")
    return tuple(probe)


def _meta(text: str) -> dict[str, Any]:
    meta, _body = parse_frontmatter(text)
    return dict(meta) if isinstance(meta, dict) else {}


def _sources(meta: Mapping[str, Any]) -> Mapping[str, Any]:
    found = meta.get("field_sources")
    return found if isinstance(found, Mapping) else {}


def _state(meta: Mapping[str, Any], fields: Iterable[str]) -> dict[str, list[Any]]:
    """What *meta* says about *fields*: value and ``field_sources`` entry, absent left out."""
    sources = _sources(meta)
    state: dict[str, list[Any]] = {}
    for name in fields:
        if name in meta or name in sources:
            value = [meta[name]] if name in meta else []
            state[name] = [value, sources.get(name)]
    return state


def _digest(state: Mapping[str, Any], key: bytes) -> str:
    return erasure_content_hash(json.dumps(state, sort_keys=True, default=str), key=key)


def _key_name(key: bytes) -> str:
    """Tells a record made with another key from a page that changed."""
    return erasure_content_hash("coordinate-write key", key=key)[:16]


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


def _rows(store: StorageFacade, location: str | None) -> list[dict[str, Any]]:
    """Every row of the ledger. A ledger that cannot be read raises: taken for an empty
    one, it would report that an answer has no record."""
    raw = storage.read_file(default_resolution_claims_path(store, location=location))
    rows: list[dict[str, Any]] = []
    for line in (raw or b"").decode("utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # torn last line
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _append(store: StorageFacade, location: str | None, rows: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows)
    storage.append_file(
        default_resolution_claims_path(store, location=location),
        text.encode("utf-8"),
        whole_lines=True,
    )


def record_answer_writes(
    store: StorageFacade,
    *,
    decision_id: str,
    answer_file: str,
    pair: str,
    writes: Iterable[PageWrite],
    config: dict[str, Any] | None,
    location: str | None = None,
) -> None:
    """Record what an answer is about to write, before it writes it.

    Call it inside :func:`athenaeum.storage.undo_operation`, together with the page writes,
    so that the copy filed here is the one copy of each page. Raises
    :class:`WriteNotRecorded` when the record cannot be made; the caller then writes
    nothing, because the answer could not be taken back.

    A field the answer sets to the value it already had is recorded too: the value now
    rests on this answer as well, so challenging an earlier one must not remove it.
    """
    try:
        key = key_source_from_config(config, store).load_or_create()
        rows = [
            {
                "v": RESOLUTION_CLAIMS_VERSION,
                "kind": WRITE_KIND,
                "decision_id": decision_id,
                "answer_file": answer_file,
                "pair": pair,
                **row,
                "written_at": now_iso(),
            }
            for write in writes
            for row in _write_rows(store, write, key)
        ]
        if rows:
            _append(store, location, rows)
    except storage.ConflictError:
        raise  # the caller reads the pages again and starts over
    except (
        ErasureKeyError,
        StorageConfigError,
        storage.UndoError,
        storage.local.LocalRefusal,
        OSError,
    ) as exc:
        raise WriteNotRecorded(f"{type(exc).__name__}: {exc}") from exc


def _write_rows(store: StorageFacade, write: PageWrite, key: bytes) -> list[dict[str, Any]]:
    """The part of a row that is about the page: one per dimension of *write*."""
    before, after = _meta(write.before), _meta(write.after)
    undo_id = ""
    rows: list[dict[str, Any]] = []
    for dimension in write.dimensions:
        fields = _fields_of(dimension)
        old, new = _state(before, fields), _state(after, fields)
        absent = [name for name in fields if name not in before]
        # An absence needs no copy: the row itself says it.
        needs_copy = old != new and len(absent) < len(fields)
        if needs_copy and not undo_id:
            undo_id = storage.put_undo_for_path(store, write.path)
        rows.append(
            {
                "page": write.page_id,
                "uid": str(before.get("uid") or ""),
                "fields": list(fields),
                "absent": absent,
                "before": _digest(old, key),
                "after": _digest(new, key),
                "key": _key_name(key),
                "undo_id": undo_id if needs_copy else "",
            }
        )
    return rows


def _challenge_row(row: Mapping[str, Any]) -> bool:
    return row.get("kind") == REVOCATION_KIND and row.get("challenged_pairs") is not None


def challenged_pairs(
    store: StorageFacade, pairs: Iterable[str], *, location: str | None = None
) -> dict[str, str]:
    """Those of *pairs* that a challenged answer was about, each with the id of the last one.

    A question that is asked again names that answer, which also gives it an id of its own:
    under the old id, the challenged answer file would be applied to it (athenaeum#4359).
    """
    wanted = set(pairs)
    return {
        str(pair): str(row.get("decision_id") or "")
        for row in _rows(store, location)
        if _challenge_row(row)
        for pair in row["challenged_pairs"] or ()
        if pair in wanted
    }


def pairs_to_ask_again(
    store: StorageFacade, pairs: Iterable[str], *, location: str | None = None
) -> set[str]:
    """Those of *pairs* whose last challenge no later answer has followed.

    Only for these does a new question replace the open ones. An answer that is being
    applied has already recorded its writes, so the follow-up it raises never replaces the
    item that is being answered.
    """
    waiting: set[str] = set()
    for row in _rows(store, location):
        if _challenge_row(row):
            waiting |= {str(pair) for pair in row["challenged_pairs"] or ()}
        elif row.get("kind") == WRITE_KIND:
            waiting.discard(str(row.get("pair") or ""))
    return waiting & set(pairs)


def is_challenged_file(
    store: StorageFacade, decision_id: str, answer_file: str, *, location: str | None = None
) -> bool:
    """Whether the answer in *answer_file* has been challenged.

    An answer that was interrupted after its page writes leaves its question open, so a
    challenge of it would otherwise be undone by the next pass over the answer files.
    """
    return any(
        row.get("decision_id") == decision_id and answer_file in (row.get("answer_files") or ())
        for row in _rows(store, location)
        if _challenge_row(row)
    )


# ---------------------------------------------------------------------------
# The challenge
# ---------------------------------------------------------------------------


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

    def _uid(self, path: Path) -> str | None:
        """The uid on the page at *path*; ``None`` when there is no page to read."""
        data = storage.read_file(path)
        if data is None:
            return None
        return str(_meta(data.decode("utf-8", errors="replace")).get("uid") or "")

    def find(self, page_id: str, uid: str) -> tuple[Path | None, str]:
        """``(path, "")``, or ``(None, reason)``."""
        for path in self._paths:
            # A page that has no uid can only be known by its name.
            if page_id_for_path(path) == page_id and self._uid(path) == uid:
                return path, ""
        if not uid:
            return None, _NO_PAGE
        if self._by_uid is None:
            self._by_uid = {}
            for path in self._paths:
                self._by_uid.setdefault(self._uid(path) or "", []).append(path)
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
    challenged_at: int | None  #: the place of the earlier challenge of its answer


def _walk_back(
    meta: Mapping[str, Any], history: list[_Entry], key: bytes | None
) -> tuple[dict[str, Any], str]:
    """Walk *history* (one page and dimension, oldest first) back from what *meta* holds.

    Returns ``(frontmatter to take the fields from, "")``, or ``({}, reason)`` when the
    fields must stay as they are.
    """
    fields = list(history[-1].row["fields"])
    current: dict[str, Any] = {name: meta[name] for name in fields if name in meta}
    current["field_sources"] = {k: v for k, v in _sources(meta).items() if k in fields}
    #: The place of the last write that was taken back; ``None`` until one of ours is met.
    reached: int | None = None
    for entry in reversed(history):
        row = entry.row
        if key is None or row.get("key") != _key_name(key):
            if reached is None:
                return {}, _NO_KEY
            break
        state = _digest(_state(current, fields), key)
        wrote, confirmed = state == row["after"], row["before"] == row["after"]
        if entry.mine:
            if not wrote and state != row["before"]:
                if reached is not None:
                    continue
                if any(_went_past(entry, older, state) for older in history):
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
            if step is None or _digest(_state(step, fields), key) != row["before"]:
                return {}, _COPY_GONE
            current = step
    return (current, "") if reached is not None else ({}, _CHANGED)


def _went_past(entry: _Entry, older: _Entry, state: str) -> bool:
    """Whether *state* is what taking back *entry* and then *older* leaves behind."""
    return (
        older.at < entry.at
        and older.challenged_at is not None
        and older.challenged_at > entry.at
        and older.row["before"] == state
    )


def _earlier(
    row: Mapping[str, Any], fields: list[str], current: Mapping[str, Any]
) -> dict[str, Any] | None:
    """The frontmatter from before *row*, or ``None`` when its copy is gone."""
    absent = set(row.get("absent") or ())
    if absent >= set(fields):
        # Nothing but the absence is needed, so this works after the undo window too.
        return {
            "field_sources": _sources(current),
            **{k: v for k, v in current.items() if k not in {*fields, "field_sources"}},
        }
    try:
        text = storage.read_undo(str(row.get("undo_id") or "")).decode("utf-8")
    except (storage.UndoError, OSError, UnicodeDecodeError, storage.local.LocalRefusal):
        return None
    return _meta(text)


def _put_back(meta: dict[str, Any], fields: list[str], earlier: Mapping[str, Any]) -> None:
    """Set *fields* of *meta*, and their ``field_sources`` entries, as *earlier* has them."""
    sources = dict(_sources(meta))
    old_sources = _sources(earlier)
    for name in fields:
        for target, old in ((meta, earlier), (sources, old_sources)):
            if name in old:
                target[name] = old[name]
            else:
                target.pop(name, None)
    if sources:
        meta["field_sources"] = sources
    elif _sources(meta):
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
            elif _state(earlier, fields) == _state(meta, fields):
                results.append(("unchanged", ""))
            elif any(name in earlier for name in fields):
                if _wider(earlier, meta):
                    results.append(("kept", _WIDER))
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


def _page_of(row: Mapping[str, Any]) -> tuple[str, str]:
    """What makes two rows be about one page: the uid, or the name when it has none."""
    uid = str(row.get("uid") or "")
    return ("uid", uid) if uid else ("page", str(row.get("page") or ""))


def _take_back(
    store: StorageFacade,
    location: str | None,
    entries: list[_Entry],
    key: bytes | None,
) -> dict[str, list[dict[str, Any]]]:
    """Undo the writes of the challenged answer; the outcome of each page and field."""
    out: dict[str, list[dict[str, Any]]] = {
        "restored": [],
        "removed": [],
        "unchanged": [],
        "kept": [],
    }
    by_page: dict[tuple[str, str], dict[tuple[str, ...], list[_Entry]]] = {}
    for entry in entries:
        fields = tuple(str(name) for name in entry.row["fields"])
        by_page.setdefault(_page_of(entry.row), {}).setdefault(fields, []).append(entry)
    pages = _Pages(store, location)
    for groups in by_page.values():
        histories = [g for g in groups.values() if any(entry.mine for entry in g)]
        if not histories:
            continue
        latest = next(e.row for e in reversed(histories[0]) if e.mine)
        page_id = str(latest.get("page") or "")
        path, reason = pages.find(page_id, str(latest.get("uid") or ""))
        results = (
            [("kept", reason)] * len(histories)
            if path is None
            else _undo_page(path, histories, key)
        )
        for history, (outcome, why) in zip(histories, results, strict=True):
            item: dict[str, Any] = {"page": page_id, "fields": list(history[-1].row["fields"])}
            if path is not None and page_id_for_path(path) != page_id:
                item["now"] = page_id_for_path(path)
            if why:
                item["reason"] = why
            out[outcome].append(item)
    return out


def _follows_the_pages(entry: VerdictEntry) -> bool:
    """Whether the verdict was read from the pages, and not ruled by a person."""
    return bool(entry.basis.coord_origins) or entry.decided_by == DECIDED_BY


def challenge_answer(
    store: StorageFacade,
    answer_id: str,
    *,
    lock: RunLock,
    config: dict[str, Any] | None = None,
    location: str | None = None,
) -> dict[str, Any]:
    """Take back the coordinate answer *answer_id*: its values, then its verdicts.

    Returns what :func:`athenaeum.verdicts.challenge_coordinate_answer` returns, plus
    ``values``: ``status`` and the lists ``restored``, ``removed``, ``unchanged`` and
    ``kept`` of ``{page, fields[, now][, reason]}``. They name pages and fields and never
    hold a value. ``status`` is

    - ``taken-back``: the record of the answer was followed (``kept`` may not be empty);
    - ``unfinished``: a page kept changing while it was written; run it again;
    - ``already-challenged``: nothing was changed;
    - ``not-recorded``: the answer was applied before the values were recorded, so only the
      verdicts are marked;
    - ``unknown``: nothing names this answer.

    The question is not queued here. The next comparison of the pair decides it afresh, and
    asks again if it still has to.
    """
    rows = _rows(store, location)
    last = max(
        (i for i, r in enumerate(rows) if _challenge_row(r) and r.get("decision_id") == answer_id),
        default=-1,
    )

    def challenged_at(place: int, decision_id: object) -> int | None:
        return next(
            (
                i
                for i in range(place + 1, len(rows))
                if _challenge_row(rows[i]) and rows[i].get("decision_id") == decision_id
            ),
            None,
        )

    entries = [
        _Entry(
            at=i,
            row=row,
            mine=row.get("decision_id") == answer_id and i > last,
            challenged_at=challenged_at(i, row.get("decision_id")),
        )
        for i, row in enumerate(rows)
        if row.get("kind") == WRITE_KIND and row.get("fields")
    ]
    mine = [entry for entry in entries if entry.mine]
    current = {entry.pair: entry for _, entry in iter_live_entries(store, location=location)}
    pairs = set(select_stale_for_coordinate_challenged(list(current.values()), answer_id))
    answered = any(
        row.get("kind") == CLAIM_KIND
        and row.get("decision_id") == answer_id
        and row.get("decision_type") == "coordinate"
        for row in rows
    )
    values: dict[str, Any] = {"restored": [], "removed": [], "unchanged": [], "kept": []}
    also_stale: dict[str, str] = {}
    if mine:
        try:
            key = key_source_from_config(config, store).load()
        except (ErasureKeyError, StorageConfigError) as exc:
            # A key that is locked away now is not a key that is gone.
            raise ChallengeNotPossible(
                f"the key of the recorded writes cannot be read, so nothing was changed: {exc}"
            ) from exc
        values = dict(_take_back(store, location, entries, key))
        busy = any(item.get("reason") == _BUSY for item in values["kept"])
        status = "unfinished" if busy else "taken-back"
        settled = {
            item["page"] for name in ("restored", "removed", "unchanged") for item in values[name]
        }
        # A later answer about the same pair decided it on this answer's values as well,
        # and its verdict does not name this answer.
        rests_on_it = {
            str(entry.row.get("pair") or "") for entry in mine if entry.row.get("page") in settled
        } - pairs
        also_stale = {
            pair: f"values of the challenged coordinate answer {answer_id!r} were taken back"
            for pair in rests_on_it
            if pair in current and _follows_the_pages(current[pair])
        }
        pairs |= {str(entry.row.get("pair") or "") for entry in mine}
    elif last >= 0:
        status = "already-challenged"
    elif pairs or answered:
        status = "not-recorded"
    else:
        status = "unknown"
    marked = mark_pairs_stale(store, also_stale, lock=lock, location=location)
    if status in ("taken-back", "not-recorded"):
        # After the pages: until this row is there, a second run finishes the first. Before
        # the verdicts: a question that is asked again has to see it.
        _append(
            store,
            location,
            [
                {
                    "v": RESOLUTION_CLAIMS_VERSION,
                    "kind": REVOCATION_KIND,
                    "decision_id": answer_id,
                    "reason": "coordinate answer challenged",
                    "challenged_pairs": sorted(pairs - {""}),
                    "answer_files": sorted({str(e.row.get("answer_file")) for e in mine}),
                    "revoked_at": now_iso(),
                }
            ],
        )
    result = challenge_coordinate_answer(store, answer_id, lock=lock, location=location)
    result["marked_stale"] += marked
    result["pairs"] = sorted({*result["pairs"], *also_stale})
    return {**result, "values": {"status": status, **values}}
