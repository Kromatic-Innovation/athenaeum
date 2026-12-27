# SPDX-License-Identifier: Apache-2.0
"""Field stewards: an example trust policy for athenaeum.

A short table says which source is responsible for a field (its steward), whom to
ask, and, where a field has been handed over, the date the new steward took over.
``README.md`` describes the table and how to install the policy.

This package imports nothing from athenaeum: athenaeum reads the answers by
attribute name.
"""

from __future__ import annotations

import datetime
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["FieldStewards", "factory"]

_log = logging.getLogger(__name__)

# athenaeum's limits on what a policy answers.
_MAX_REASON = 200
_MAX_VALUE = 80
_MAX_NOTES = 4

_ROW_KEYS = {"field", "entity_type", "source", "person", "since"}

#: The parts of a ``compare`` question the log keeps: all of them but ``dry_run``.
_LOGGED = (
    "incoming",
    "existing",
    "entity_type",
    "field",
    "evidence_kind",
    "operation",
    "page_uid",
    "reference",
    "engine_outcome",
)

#: What athenaeum does with each relation in active mode, as an ``engine_outcome``.
_LEADS_TO = {"outranks": "apply", "outranked": "defer", "incomparable": "escalate"}


@dataclass(frozen=True)
class Answer:
    relation: str
    reason: str


@dataclass(frozen=True)
class Note:
    label: str
    value: str


@dataclass(frozen=True)
class Row:
    """One row of the table."""

    field: str
    source: str
    entity_type: str | None = None
    person: str | None = None
    since: datetime.date | None = None


def _today() -> datetime.date:
    return datetime.date.today()


def _one_line(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit]


def _source_name(source: Any) -> str | None:
    """*source* as ``<type>:<ref>``, whichever of its two forms it came in."""
    if isinstance(source, Mapping):
        return f"{source.get('type')}:{source.get('ref')}"
    return source


def _read_date(value: Any) -> datetime.date | None:
    """*value* as a date, or ``None`` when it is not one."""
    if isinstance(value, str):
        try:
            return datetime.date.fromisoformat(value)
        except ValueError:
            return None
    # A datetime is a date to isinstance, but cannot be compared with one.
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value
    return None


def _read_row(number: int, raw: Any) -> Row:
    where = f"stewards row {number}"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{where} is not a mapping")
    unknown = sorted(str(key) for key in raw if key not in _ROW_KEYS)
    if unknown:
        raise ValueError(f"{where} has keys that are not known: {', '.join(unknown)}")
    for key in ("field", "source"):
        if raw.get(key) is None:
            raise ValueError(f"{where} has no {key}")
    for key in ("field", "source", "entity_type", "person"):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{where}: {key} must be text that is not empty")
    kind, _, ref = raw["source"].partition(":")
    if not kind.strip() or not ref.strip():
        raise ValueError(f"{where}: source must be written <type>:<ref>")
    since = raw.get("since")
    if since is not None:
        since = _read_date(since)
        if since is None:
            raise ValueError(f"{where}: since must be a date, such as 2027-01-01")
    return Row(raw["field"], raw["source"], raw.get("entity_type"), raw.get("person"), since)


def _read_table(raw: Any) -> list[Row]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("options.stewards must be a list with at least one row")
    rows: list[Row] = []
    for number, item in enumerate(raw, start=1):
        row = _read_row(number, item)
        for earlier, other in enumerate(rows, start=1):
            if (row.field, row.entity_type, row.since) == (
                other.field,
                other.entity_type,
                other.since,
            ):
                raise ValueError(
                    f"stewards row {number} names the same field, page type and start "
                    f"as row {earlier}"
                )
        rows.append(row)
    return rows


class FieldStewards:
    """The policy. athenaeum calls its three methods; each may have no opinion."""

    interface_version = 1

    def __init__(self, rows: Sequence[Row], today: datetime.date, log: Path | None = None) -> None:
        self._log_path = log
        self._log_failed = False
        #: Everyone in the table, each once, in table order.
        self._people = list(dict.fromkeys(row.person for row in rows if row.person))
        #: The steward of each field and page type on the run date. It is worked out
        #: once, so the answers do not change during a run.
        self._stewards: dict[tuple[str, str | None], Row] = {}
        for row in rows:
            if row.since is not None and row.since > today:
                continue
            key = (row.field, row.entity_type)
            current = self._stewards.get(key)
            if current is None or (
                row.since is not None and (current.since is None or row.since > current.since)
            ):
                self._stewards[key] = row

    # -- how do two sources compare? ----------------------------------------

    def compare(self, q: Any) -> Answer | None:
        # A row for this page type comes before a row for any page type.
        row = self._stewards.get((q.field, q.entity_type)) or self._stewards.get((q.field, None))
        if row is None:
            return None
        incoming = _source_name(q.incoming) == row.source
        existing = _source_name(q.existing) == row.source
        if incoming and existing:
            return None
        if incoming or existing:
            relation = "outranks" if incoming else "outranked"
            reason = f"field steward: {row.source} is the steward of {q.field}"
        else:
            relation = "incomparable"
            reason = f"field steward: neither source is the steward of {q.field}"
        answer = Answer(relation, _one_line(reason, _MAX_REASON))
        if not q.dry_run and _LEADS_TO[relation] != q.engine_outcome:
            self._write_row(q, relation)
        return answer

    def _write_row(self, q: Any, relation: str) -> None:
        """Log one record whose decision this answer would have changed."""
        if self._log_path is None:
            return
        row = {name: getattr(q, name) for name in _LOGGED}
        # A mapping may hold more than the source's name, so only its name is kept.
        row["incoming"], row["existing"] = _source_name(q.incoming), _source_name(q.existing)
        row["relation"] = relation
        try:
            with self._log_path.open("a", encoding="utf-8") as file:
                file.write(json.dumps(row, default=str) + "\n")
        except (OSError, ValueError) as exc:
            if not self._log_failed:
                self._log_failed = True
                _log.warning(
                    "field stewards: the difference log %s cannot be written (%s); "
                    "the answers are not affected",
                    self._log_path,
                    type(exc).__name__,
                )

    # -- what should be shown beside a recalled page? ------------------------

    def recall_notes(self, q: Any) -> dict[str, list[Note]]:
        notes = {hit.page_uid: self._notes_for(hit) for hit in q.hits}
        return {uid: found for uid, found in notes.items() if found}

    def _notes_for(self, hit: Any) -> list[Note]:
        updated = _read_date(hit.updated[:10]) if isinstance(hit.updated, str) else None
        notes = []
        for (field, entity_type), row in self._stewards.items():
            if entity_type is None or entity_type != hit.entity_type:
                continue
            value = _one_line(f"{field}: {row.source}", _MAX_VALUE)
            suffixes = []
            if _source_name(hit.source) == row.source:
                suffixes.append(" (page source)")
            if row.since is not None and updated is not None and updated < row.since:
                suffixes.append(f" (since {row.since}; page is older)")
            for suffix in suffixes:
                if len(value) + len(suffix) <= _MAX_VALUE:
                    value += suffix
            notes.append(Note("Steward", value))
        return notes[:_MAX_NOTES]

    # -- who could answer a pending question? --------------------------------

    def suggest_answerers(self, q: Any) -> list[str] | None:
        if q.item_type != "question":
            return None
        return [person for person in self._people if person in q.candidates]


def factory(options: Mapping[str, Any]) -> FieldStewards:
    """Build the policy from ``trust_policy.options``. A table it cannot use raises
    :class:`ValueError` naming the row."""
    log = options.get("log")
    if log is not None and (not isinstance(log, str) or not log.strip()):
        raise ValueError("options.log must be the path of a file")
    path = None if log is None else Path(log).expanduser()
    return FieldStewards(_read_table(options.get("stewards")), _today(), path)
