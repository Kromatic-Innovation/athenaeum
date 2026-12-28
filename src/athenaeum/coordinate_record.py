# SPDX-License-Identifier: Apache-2.0
"""What a ``coordinate`` answer wrote, and what verdicts made of it (athenaeum#4359).

Rows in ``_resolution_claims.jsonl``, the ledger that already holds the answer itself, so
that :mod:`athenaeum.coordinate_undo` can take an answer back:

- ``coordinate-write``: one per page and dimension, made just before an answer writes it.
  It names the answer, the page and the frontmatter fields, says which were absent, and
  holds the id of the undo copy of the page.
- ``derived-write``: a relation the engine wrote because of a verdict, with the id of that
  verdict (:func:`verdict_ref`). The verdict's own ledger row says which coordinates it
  read, so a relation can be traced to a value.
- ``revocation``: a challenge, and how far it came.

No row holds a value of a page. An earlier value may be private, and the ledger is read more
widely than the page: the values are only in the undo copy (``docs/design/undo-window.md``),
and the rows hold keyed hashes (:func:`athenaeum.erasure.erasure_content_hash`). Each hash
also covers the answer, the page and the fields, so equal values on two pages do not show.

Layering: tier 6 (routines).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from athenaeum import storage
from athenaeum.clock import now_iso
from athenaeum.comparator import _json_safe_dates
from athenaeum.config_core import StorageConfigError
from athenaeum.dimensions import coordinate_value
from athenaeum.erasure import ErasureKeyError, erasure_content_hash, key_source_from_config
from athenaeum.merge_resolution import write_coordinate
from athenaeum.models import parse_frontmatter, slugify
from athenaeum.resolution_claims import (
    RESOLUTION_CLAIMS_VERSION,
    REVOCATION_KIND,
    default_resolution_claims_path,
)

if TYPE_CHECKING:  # pragma: no cover - type-checking only
    from athenaeum.dimensions import Dimension
    from athenaeum.storage import StorageFacade
    from athenaeum.verdicts import VerdictEntry

__all__ = [
    "DERIVED_KIND",
    "WRITE_KIND",
    "PageWrite",
    "WriteNotRecorded",
    "append_rows",
    "challenged_pairs",
    "coordinate_digest",
    "is_challenge",
    "is_challenged_file",
    "key_name",
    "page_meta",
    "pairs_to_ask_again",
    "read_rows",
    "record_answer_writes",
    "record_derived_relation",
    "relates_to",
    "sources_of",
    "state_digest",
    "state_of",
    "verdict_ref",
]

#: The ``kind`` of a row that says what one answer wrote into one page.
WRITE_KIND = "coordinate-write"

#: The ``kind`` of a row that says which verdict a relation on a page came from.
DERIVED_KIND = "derived-write"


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
    write_coordinate(probe, dimension, "x")
    return tuple(probe)


def page_meta(text: str) -> dict[str, Any]:
    meta, _body = parse_frontmatter(text)
    return dict(meta) if isinstance(meta, dict) else {}


def sources_of(meta: Mapping[str, Any]) -> Mapping[str, Any]:
    found = meta.get("field_sources")
    return found if isinstance(found, Mapping) else {}


def state_of(meta: Mapping[str, Any], fields: Iterable[str]) -> dict[str, list[Any]]:
    """What *meta* says about *fields*: value and ``field_sources`` entry, absent left out."""
    sources = sources_of(meta)
    state: dict[str, list[Any]] = {}
    for name in fields:
        if name in meta or name in sources:
            value = [meta[name]] if name in meta else []
            state[name] = [value, sources.get(name)]
    return state


def _bound(row: Mapping[str, Any]) -> list[Any]:
    """What a hash of *row* covers besides the value: the answer, the page, the fields."""
    return [row.get("decision_id"), row.get("uid") or row.get("page"), row.get("fields")]


def state_digest(state: Mapping[str, Any], key: bytes, row: Mapping[str, Any]) -> str:
    """The keyed hash of *state* (:func:`state_of`) as *row* holds it."""
    text = json.dumps([*_bound(row), state], sort_keys=True, default=str)
    return erasure_content_hash(text, key=key)


def coordinate_digest(value: Any, key: bytes, row: Mapping[str, Any]) -> str:
    """The keyed hash of a coordinate as a verdict's ledger row holds it; ``""`` for none."""
    if value is None:
        return ""
    text = json.dumps([*_bound(row), "coordinate", value], sort_keys=True, default=str)
    return erasure_content_hash(text, key=key)


def verdict_ref(entry: VerdictEntry) -> str:
    """An id for *entry*: the same when it is read again, also after it was marked stale."""
    text = json.dumps(
        [entry.pair, entry.verdict, entry.at, entry.decided_by, entry.basis.to_dict()],
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def key_name(key: bytes) -> str:
    """Tells a record made with another key from a page that changed."""
    return erasure_content_hash("coordinate-write key", key=key)[:16]


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


def read_rows(store: StorageFacade, location: str | None) -> list[dict[str, Any]]:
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


def append_rows(store: StorageFacade, location: str | None, rows: list[dict[str, Any]]) -> None:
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
            row
            for write in writes
            for row in _write_rows(
                store, write, key, decision_id=decision_id, answer_file=answer_file, pair=pair
            )
        ]
        if rows:
            append_rows(store, location, rows)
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


def _write_rows(
    store: StorageFacade, write: PageWrite, key: bytes, **answer: str
) -> list[dict[str, Any]]:
    """One row per dimension of *write*."""
    before, after = page_meta(write.before), page_meta(write.after)
    undo_id = ""
    rows: list[dict[str, Any]] = []
    for dimension in write.dimensions:
        fields = _fields_of(dimension)
        old, new = state_of(before, fields), state_of(after, fields)
        absent = [name for name in fields if name not in before]
        # An absence needs no copy: the row itself says it.
        needs_copy = old != new and len(absent) < len(fields)
        if needs_copy and not undo_id:
            undo_id = storage.put_undo_for_path(store, write.path)
        row = {
            "v": RESOLUTION_CLAIMS_VERSION,
            "kind": WRITE_KIND,
            **answer,
            "page": write.page_id,
            "uid": str(before.get("uid") or ""),
            "dimension": dimension.name,
            "fields": list(fields),
            "absent": absent,
            # A relation to the other page that this answer had no part in.
            "related": sorted(
                other
                for other in answer["pair"].split("+", 1)
                if other != write.page_id and relates_to(before, other)
            ),
        }
        held = _json_safe_dates(coordinate_value(dimension, after))
        row.update(
            before=state_digest(old, key, row),
            after=state_digest(new, key, row),
            coord=coordinate_digest(held, key, row),
            key=key_name(key),
            undo_id=undo_id if needs_copy else "",
            written_at=now_iso(),
        )
        rows.append(row)
    return rows


def record_derived_relation(
    store: StorageFacade,
    entry: VerdictEntry,
    *,
    page_id: str,
    path: Path,
    field: str,
    target: str,
    location: str | None = None,
) -> None:
    """Record that the engine is about to add *target* to *field* of the page at *path*
    because of the verdict *entry*.

    A relation the page has already is recorded only if the engine wrote it: then it rests on
    this verdict as well. One that somebody else wrote is not the engine's to take back."""
    meta = page_meta((storage.read_file(path) or b"").decode("utf-8", errors="replace"))
    uid = str(meta.get("uid") or "")
    # By slug, as the writer of the relation and its removal compare: an entry somebody
    # spelled in another way is theirs, and the writer adds nothing next to it.
    wanted = slugify(target)
    if wanted in {slugify(name) for name in _listed(meta.get(field))} and not any(
        row.get("kind") == DERIVED_KIND
        and (row.get("uid"), row.get("field")) == (uid, field)
        and slugify(str(row.get("of"))) == wanted
        and (uid or row.get("page") == page_id)
        for row in read_rows(store, location)
    ):
        return
    append_rows(
        store,
        location,
        [
            {
                "v": RESOLUTION_CLAIMS_VERSION,
                "kind": DERIVED_KIND,
                "verdict": verdict_ref(entry),
                "pair": entry.pair,
                "page": page_id,
                "uid": uid,
                "field": field,
                "of": target,
                "written_at": now_iso(),
            }
        ],
    )


def relates_to(meta: Mapping[str, Any], page_id: str) -> bool:
    """Whether the page says that it refines *page_id*, however that is spelled."""
    return slugify(page_id) in {slugify(name) for name in _listed(meta.get("refines"))}


def _listed(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else [str(value)] if value else []


def is_challenge(row: Mapping[str, Any]) -> bool:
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
        for row in read_rows(store, location)
        if is_challenge(row)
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
    for row in read_rows(store, location):
        if is_challenge(row):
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
        for row in read_rows(store, location)
        if is_challenge(row)
    )
