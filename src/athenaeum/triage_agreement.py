# SPDX-License-Identifier: Apache-2.0
"""How often a triage researcher matches the operator, and the bar (athenaeum#4360).

:func:`agreement` is the only code that says how many answers count for a kind
of item, how many agree, and whether that meets the bar. Its rows come from
``wiki/_triage_agreement.jsonl``, written by :mod:`athenaeum.triage_measure`,
and from the overturned audits of the calibration ledger, read where they are
so that an overturn counts at once.

Every doubt goes against the researcher:

- One item counts once, however many rows it has, and a disagreement outweighs
  any agreement.
- An answer given after a recommendation existed never counts as agreement. It
  counts as a disagreement when it differs.
- A disagreement whose class, confidence or merge safety is not known counts in
  every figure it could belong to.
- An answer that another researcher version was measured on first does not count as
  agreement with this one, so nobody gains by changing a setting and measuring again. The
  operator can accept a version by name after seeing both results (athenaeum#4361).
- A line that cannot be read may be a disagreement, and an overturn that cannot
  be traced to a kind and a version may belong to any figure, so no bar is met
  while there is one. A person can say what such an overturn was about
  (:func:`placement_row`); it then counts as a disagreement there.

A row holds an id, a kind, classes, a researcher version, flags and dates, or
it records an acceptance or a placement. It holds no page text, no question text
and no answer text.

Layering: tier 4 (records). Imports nothing from :mod:`athenaeum.triage`, which
is to call it.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from athenaeum.calibration import (
    AUDIT_KIND,
    CALIBRATION_LEDGER_FILENAME,
    REVIEW_KIND,
    TRIAGE_TIER_NAME,
)
from athenaeum.clock import now_iso
from athenaeum.triage_settings import (
    resolve_triage_min_agreement,
    resolve_triage_min_answers,
)

if TYPE_CHECKING:
    from athenaeum.storage import StorageFacade

#: Ledger filename under the wiki directory.
AGREEMENT_FILENAME = "_triage_agreement.jsonl"

# How a row's two answers compare.
AGREE = "agree"
DISAGREE = "disagree"
#: The researcher looked and recommended nothing.
DECLINED = "declined"
#: The two answers cannot be compared: free text, or no recommendation to compare.
NOT_MEASURABLE = "not-measurable"
#: The operator's answer behind an earlier agreement no longer stands.
WITHDRAWN = "withdrawn"
#: A labelled answer no run has measured yet, and one the operator left out of the
#: labels file. Neither counts; both are shown.
UNMEASURED = "unmeasured"
LEFT_OUT = "left-out"
OUTCOMES = (AGREE, DISAGREE, DECLINED, NOT_MEASURABLE, WITHDRAWN, UNMEASURED, LEFT_OUT)

# Where a row comes from.
SOURCE_LABELS = "labels"
SOURCE_LIVE = "live"
SOURCES = (SOURCE_LABELS, SOURCE_LIVE)

#: The outcomes that say a version was measured on an answer.
_MEASURED = (AGREE, DISAGREE, DECLINED, NOT_MEASURABLE)

#: Why an agreement was withdrawn, for a row from before the reason was kept.
REASON_NOT_RECORDED = "not_recorded"

_TEXT_FIELDS = (
    "at",
    "source",
    "id",
    "kind",
    "researcher_version",
    "answer_class",
    "confidence",
    "outcome",
    "answered_at",
)
_FLAG_FIELDS = ("seen_before_answering", "names_a_person")


def agreement_row(
    *,
    at: str,
    source: str,
    decision_id: str,
    kind: str,
    researcher_version: str,
    outcome: str,
    answered_at: str,
    seen_before_answering: bool,
    names_a_person: bool,
    answer_class: str = "",
    confidence: str = "",
    small_and_safe: bool | None = None,
) -> dict[str, Any]:
    """One ledger row. ``answer_class`` is the class the researcher recommended.

    ``small_and_safe`` is for a merge, and ``None`` when that was not judged.
    """
    return {
        "at": at,
        "source": source,
        "id": decision_id,
        "kind": kind,
        "researcher_version": researcher_version,
        "answer_class": answer_class,
        "confidence": confidence,
        "outcome": outcome,
        "answered_at": answered_at,
        "seen_before_answering": seen_before_answering,
        "names_a_person": names_a_person,
        "small_and_safe": small_and_safe,
    }


def acceptance_row(version: str) -> dict[str, Any]:
    """The operator accepts *version*: what it was measured on before this row counts."""
    return {"at": now_iso(), "accepted_version": version}


def placement_row(audit_id: str, *, kind: str, researcher_version: str) -> dict[str, Any]:
    """A person says what the overturned audit *audit_id* was about."""
    return {
        "at": now_iso(),
        "placed_audit": audit_id,
        "item_kind": kind,
        "researcher_version": researcher_version,
    }


def append_agreement(store: StorageFacade, row: Mapping[str, Any]) -> None:
    line = json.dumps(dict(row), sort_keys=True, ensure_ascii=False) + "\n"
    store.ledgers.append(AGREEMENT_FILENAME, line.encode("utf-8"), whole_lines=True)


def _well_formed(row: Any) -> bool:
    return (
        isinstance(row, dict)
        and all(isinstance(row.get(name), str) for name in _TEXT_FIELDS)
        and all(isinstance(row.get(name), bool) for name in _FLAG_FIELDS)
        and row.get("small_and_safe") in (True, False, None)
        and row["outcome"] in OUTCOMES
        and row["source"] in SOURCES
    )


@dataclass(frozen=True)
class Evidence:
    """Everything :func:`agreement` counts from, read once.

    ``overturned`` are the sampled triage answers a person overturned, and
    ``confirmed`` the number confirmed per kind. ``unattributed`` counts
    overturns whose sample is gone, or does not say its kind and researcher
    version, and ``unplaced`` maps their audit ids to what their samples say.
    ``damaged`` counts lines that cannot be read. ``accepted`` says how many of
    ``rows`` were there when the operator last accepted a version.
    """

    rows: tuple[Mapping[str, Any], ...] = ()
    overturned: tuple[Mapping[str, Any], ...] = ()
    confirmed: Mapping[str, int] = field(default_factory=dict)
    unattributed: int = 0
    damaged: int = 0
    unplaced: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    accepted: Mapping[str, int] = field(default_factory=dict)


def ledger_lines(store: StorageFacade, name: str) -> list[str]:
    """The non-empty lines of the ledger *name*; ``[]`` only when there is none.

    A ledger that is there and cannot be read raises: taken for an empty one, it
    would hide what counts against the researcher.
    """
    if store.ledgers.meta(name) is None:
        return []
    text = store.ledgers.read(name).decode("utf-8", errors="replace")
    return [line for line in text.splitlines() if line.strip()]


def _parsed(line: str) -> Any:
    try:
        return json.loads(line)
    except (ValueError, RecursionError):
        return None


def read_evidence(store: StorageFacade, *, unsaved: Iterable[Mapping[str, Any]] = ()) -> Evidence:
    """The rows and audits of *store*, and *unsaved* rows not in its ledger yet."""
    rows: list[Mapping[str, Any]] = []
    accepted: dict[str, int] = {}
    placements: dict[str, dict[str, str]] = {}
    damaged = 0
    for line in ledger_lines(store, AGREEMENT_FILENAME):
        row = _parsed(line)
        if _well_formed(row):
            rows.append(row)
        elif isinstance(row, dict) and row.keys() == {"at", "accepted_version"}:
            accepted[str(row["accepted_version"])] = len(rows)
        elif isinstance(row, dict) and row.get("placed_audit"):
            placements[str(row["placed_audit"])] = {
                name: str(row.get(name) or "") for name in ("item_kind", "researcher_version")
            }
        else:
            damaged += 1
    audits: dict[str, Mapping[str, Any]] = {}
    reviewed: dict[str, bool] = {}
    for line in ledger_lines(store, CALIBRATION_LEDGER_FILENAME):
        record = _parsed(line)
        if not isinstance(record, dict):
            damaged += 1  # what is left of it need not say that it was an overturn
        elif record.get("tier") != TRIAGE_TIER_NAME:
            continue
        elif record.get("kind") == AUDIT_KIND:
            audits[str(record.get("id"))] = record
        elif record.get("kind") == REVIEW_KIND and not record.get("not_applicable"):
            # Any overturn stands, whatever a later line says.
            audit_id = str(record.get("id"))
            reviewed[audit_id] = reviewed.get(audit_id, False) or bool(record.get("overturned"))
    placed: list[Mapping[str, Any]] = []
    unplaced: dict[str, Mapping[str, Any]] = {}
    for audit_id in (i for i, against in reviewed.items() if against):
        sample = audits.get(audit_id, {})
        # What the sample itself says is never replaced.
        audit = {
            "proposal_id": f"audit {audit_id}",
            **sample,
            **{k: v for k, v in placements.get(audit_id, {}).items() if not sample.get(k)},
        }
        if audit.get("item_kind") and audit.get("researcher_version"):
            placed.append(audit)
        else:
            unplaced[audit_id] = sample
    confirmed = Counter(
        str(audits.get(i, {}).get("item_kind") or "")
        for i, against in reviewed.items()
        if not against
    )
    return Evidence(
        rows=(*rows, *unsaved),
        overturned=tuple(placed),
        confirmed=dict(confirmed),
        unattributed=len(unplaced),
        damaged=damaged,
        unplaced=unplaced,
        accepted=accepted,
    )


@dataclass(frozen=True)
class Agreement:
    """``counted`` answers, how many ``agreed``, and whether that is enough.

    ``held_back`` more agreed, but another version was measured on them first.
    """

    counted: int
    agreed: int
    met: bool
    held_back: int = 0


def _withdrawn(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], str]:
    """``{(id, answered_at): reason}`` of the agreements that no longer stand."""
    return {
        (r["id"], r["answered_at"]): str(r.get("reason") or REASON_NOT_RECORDED)
        for r in rows
        if r["outcome"] == WITHDRAWN
    }


def _measured_before(evidence: Evidence, version: str) -> set[int]:
    """The places of *version*'s rows about an answer another version was measured on first,
    without those the operator has accepted."""
    seen: set[str] = set()
    found: set[int] = set()
    for place, row in enumerate(evidence.rows):
        if row["source"] != SOURCE_LABELS or row["outcome"] not in _MEASURED:
            continue
        if row["researcher_version"] != version:
            seen.add(row["id"])
        elif row["id"] in seen and place >= evidence.accepted.get(version, 0):
            found.add(place)
    return found


def agreement(
    evidence: Evidence,
    *,
    researcher_version: str,
    kind: str,
    answer_class: str,
    confidence: str,
    small_and_safe: bool = False,
    config: Mapping[str, Any] | None = None,
) -> Agreement:
    """The operator's answers that count for exactly this figure, and the bar.

    Counted are the answers measured from a labels file that were given before
    any recommendation existed, every answer that differed from the
    recommendation, and every overturned audit. *answer_class* is the class the
    researcher recommended. *confidence* is one band; no other band counts.
    *small_and_safe* narrows a merge figure to small and safe merges.
    """

    def in_figure(row_class: str, band: str, *, against: bool) -> bool:
        # What a disagreement does not say cannot be used to leave it out.
        unknown = ("",) if against else ()
        return row_class in (answer_class, *unknown) and band in (confidence, *unknown)

    gone = _withdrawn(evidence.rows)
    before = _measured_before(evidence, researcher_version)
    agreed: set[str] = set()
    held_back: set[str] = set()
    differed: set[str] = set()
    for place, row in enumerate(evidence.rows):
        if row["researcher_version"] != researcher_version or row["kind"] != kind:
            continue
        against = row["outcome"] == DISAGREE
        if not in_figure(row["answer_class"], row["confidence"], against=against):
            continue
        safe = row["small_and_safe"]
        if small_and_safe and safe is not True and not (against and safe is None):
            continue
        if against:
            differed.add(row["id"])
        elif (
            row["outcome"] == AGREE
            and row["source"] == SOURCE_LABELS
            and not row["seen_before_answering"]
            and (row["id"], row["answered_at"]) not in gone
        ):
            (held_back if place in before else agreed).add(row["id"])
    for audit in evidence.overturned:
        if (
            audit.get("researcher_version") == researcher_version
            and audit.get("item_kind") == kind
            and in_figure(
                str(audit.get("answer_class") or ""),
                str(audit.get("confidence") or ""),
                against=True,
            )
        ):
            differed.add(str(audit.get("proposal_id")))
    agreed -= differed
    counted = len(agreed) + len(differed)
    # Exact, so that 38 of 40 is 95%.
    share = Fraction(str(resolve_triage_min_agreement(config)))
    met = (
        not evidence.damaged
        and not evidence.unattributed
        and counted >= resolve_triage_min_answers(config)
        and len(agreed) >= share * counted
    )
    return Agreement(counted, len(agreed), met, len(held_back - agreed - differed))


def _version_figures(
    evidence: Evidence, version: str, config: Mapping[str, Any] | None
) -> dict[str, Any]:
    """The ``figures`` and ``kinds`` of one researcher version.

    ``figures`` has one entry per kind, answer class and confidence with a row
    or an overturned audit; ``kinds`` counts per kind what belongs to no class.
    """
    rows = [r for r in evidence.rows if r["researcher_version"] == version]
    audits = [a for a in evidence.overturned if a.get("researcher_version") == version]
    compared = [r for r in rows if r["outcome"] in (AGREE, DISAGREE)]
    gone = _withdrawn(evidence.rows)
    keys = {(r["kind"], r["answer_class"], r["confidence"]) for r in compared} | {
        (
            str(a.get("item_kind") or ""),
            str(a.get("answer_class") or ""),
            str(a.get("confidence") or ""),
        )
        for a in audits
    }
    figures = []
    for kind, answer_class, confidence in sorted(keys):
        mine = [
            r
            for r in compared
            if (r["kind"], r["answer_class"], r["confidence"]) == (kind, answer_class, confidence)
        ]

        def figure(*, small: bool) -> dict[str, Any]:
            found = agreement(
                evidence,
                researcher_version=version,
                kind=kind,
                answer_class=answer_class,
                confidence=confidence,
                small_and_safe=small,
                config=config,
            )
            return {
                "counted": found.counted,
                "agreed": found.agreed,
                "met": found.met,
                "agreed_but_measured_before": found.held_back,
            }

        withdrawn = {
            (r["id"], r["answered_at"])
            for r in mine
            if r["outcome"] == AGREE and (r["id"], r["answered_at"]) in gone
        }
        entry = {
            "kind": kind,
            "answer_class": answer_class,
            "confidence": confidence,
            **figure(small=False),
            "withdrawn": dict(sorted(Counter(gone[key] for key in withdrawn).items())),
            "seen_before_answering": len({r["id"] for r in mine if r["seen_before_answering"]}),
            "names_no_person": len({r["id"] for r in mine if not r["names_a_person"]}),
        }
        if any(r["small_and_safe"] is not None for r in mine):
            entry["small_and_safe"] = figure(small=True)
        figures.append(entry)

    def items(kind: str, outcome: str) -> int:
        return len({r["id"] for r in rows if r["kind"] == kind and r["outcome"] == outcome})

    # What the last row of a labelled item says of it.
    last = {(r["id"], r["kind"]): r["outcome"] for r in rows if r["source"] == SOURCE_LABELS}

    def waiting(kind: str, outcome: str) -> int:
        return sum(of == kind and said == outcome for (_, of), said in last.items())

    return {
        "researcher_version": version,
        "accepted": version in evidence.accepted,
        "figures": figures,
        "kinds": {
            kind: {
                "declined": items(kind, DECLINED),
                "not_measurable": items(kind, NOT_MEASURABLE),
                "unmeasured": waiting(kind, UNMEASURED),
                "left_out": waiting(kind, LEFT_OUT),
            }
            for kind in sorted({r["kind"] for r in rows})
        },
    }


def agreement_report(
    evidence: Evidence, *, researcher_version: str, config: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The figures of *researcher_version*, and of every other version, for
    ``athenaeum triage report``."""
    others = {str(r["researcher_version"]) for r in evidence.rows} | {
        str(a.get("researcher_version") or "") for a in evidence.overturned
    }
    others.discard(researcher_version)
    return {
        **_version_figures(evidence, researcher_version, config),
        "min_agreement": resolve_triage_min_agreement(config),
        "min_answers": resolve_triage_min_answers(config),
        "other_versions": [_version_figures(evidence, v, config) for v in sorted(others)],
        "audits_confirmed": dict(sorted(evidence.confirmed.items())),
        "audits_overturned_unattributed": evidence.unattributed,
        "audits_to_place": sorted(evidence.unplaced),
        "rows_of_other_versions": sum(
            r["researcher_version"] != researcher_version for r in evidence.rows
        ),
        "damaged_lines": evidence.damaged,
    }


__all__ = [
    "AGREE",
    "AGREEMENT_FILENAME",
    "Agreement",
    "DECLINED",
    "DISAGREE",
    "Evidence",
    "LEFT_OUT",
    "NOT_MEASURABLE",
    "OUTCOMES",
    "SOURCE_LABELS",
    "SOURCE_LIVE",
    "UNMEASURED",
    "WITHDRAWN",
    "acceptance_row",
    "agreement",
    "agreement_report",
    "agreement_row",
    "append_agreement",
    "ledger_lines",
    "placement_row",
    "read_evidence",
]
