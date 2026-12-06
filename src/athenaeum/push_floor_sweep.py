# SPDX-License-Identifier: Apache-2.0
"""Offline push-floor sweep: what each relevance floor would keep and drop
(athenaeum#3738, tooling for slice S4 of ``docs/design/push-self-contained-prompts.md``).

Given a recall-metrics gold set (:func:`athenaeum.recall_metrics.load_gold_set`)
and push-ledger rows, :func:`sweep_push_floors` replays each recorded push
under a grid of candidate floors and reports, per backend, per population and
per floor:

* **required-page coverage** -- gold "required" pages kept / gold "required"
  pages, per task;
* **pushed-irrelevant share** -- kept pushed items whose page is not labelled
  relevant (``required`` or ``helpful``) for the task / kept pushed items,
  split by cause when a cause-label file is given, otherwise one bucket;
* **pushed tokens** -- kept ``token_cost`` per recorded push.

Each comes with a session-cluster bootstrap interval
(:func:`athenaeum.recall_metrics.cluster_bootstrap_interval`), and the two
proportions also with a Wilson interval, via
:func:`athenaeum.recall_metrics._estimate`.

**Same keep/drop test as the live floor.** An item is kept at floor ``f`` iff
:func:`athenaeum.search.meets_relevance_floor` says its recorded ``score``
clears ``f`` for the row's ``backend``, so the sweep and the push path cannot
disagree about direction or the boundary (a score exactly at the floor is
kept).

**Join rules** are those of :func:`athenaeum.recall_metrics.observe_gold_set`:
a task is observed through the ledger rows whose ``session_id`` equals the
task's ``session_id``; a task without one, or whose session wrote no push row,
is unobserved and counted, never scored as zero. Skip rows are not pushes.

**Rows without per-item scores** (written before athenaeum#3731 added
``score``, or by a writer that records none) are counted and excluded; an
absent score is never read as zero. A row with an unrecognised backend is
counted and excluded the same way.

**Strictest lossless floor.** For each backend the report names the strictest
floor, among the grid and the exact score of the weakest delivered required
page, at which every gold "required" page the unfloored push delivered is
still delivered, across all populations. Because that exact score is always
swept, such a floor exists whenever a required page was delivered; the report
says no useful floor exists when even the strictest one drops no pushed item
(:data:`LOSSLESS_INERT`), and that none can be named when no required page
was delivered (:data:`LOSSLESS_NO_EVIDENCE`).
"Strictest" is read off :func:`~athenaeum.search.meets_relevance_floor`
itself, so for ``fts5`` and ``vector`` (lower is better) it is the lowest
value and for ``keyword`` the highest.

**Population** is the interactive/headless split read from each session's
transcript ``entrypoint`` (:func:`populations_from_transcripts`, reusing
:mod:`athenaeum.follow_through`); a session whose transcript is not found is
``unknown``.

**Output is counts, rates and floor values only** -- no page id, query text,
session id, task id or prompt text -- so a report can be committed as is.

Layering: tier 7 orchestration, beside :mod:`athenaeum.recall_metrics`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from athenaeum import follow_through, push_metrics, recall_metrics, transcript_verify
from athenaeum.push_used_scoring import DEFAULT_CONFIDENCE_LEVEL
from athenaeum.search import meets_relevance_floor
from athenaeum.storage import local

SWEEP_VERSION = 1
CAUSE_LABELS_VERSION = 1

POPULATION_ALL = "all"
POPULATION_INTERACTIVE = follow_through.CHANNEL_INTERACTIVE
POPULATION_HEADLESS = follow_through.CHANNEL_HEADLESS
POPULATION_UNKNOWN = follow_through.CHANNEL_UNKNOWN

#: Bucket name for the pushed-irrelevant share when no cause file is given.
CAUSE_ALL = "all"
#: Bucket for an irrelevant pushed page the cause file does not label.
CAUSE_UNLABELLED = "unlabelled"

SUPPORTED_BACKENDS = ("fts5", "keyword", "vector")

#: Default grid: these quantiles of the backend's observed item scores.
DEFAULT_GRID_QUANTILES = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0)

#: The strictest lossless floor drops at least one pushed item.
LOSSLESS_FOUND = "found"
#: Every floor that loses no delivered required page also drops nothing, so
#: no floor is worth setting: the strictest one is reported but is inert.
LOSSLESS_INERT = "no-lossless-floor-drops-anything"
#: The unfloored push delivered no required page, so nothing can be measured.
LOSSLESS_NO_EVIDENCE = "no-required-page-delivered"


class CauseLabelsError(ValueError):
    """The cause-label file does not match the documented schema."""


# ------------------------------------------------------------------- inputs


def parse_cause_labels(data: object) -> dict[str, str]:
    """Validate a loaded cause-label mapping: ``{version: 1, labels: {page id: cause}}``.

    A cause is any non-empty string (the irrelevant-push measurement uses
    ``a`` to ``f``, ``d1`` and ``d2``); the page id is the id form the push
    ledger records, as in the gold set.
    """
    if not isinstance(data, Mapping):
        raise CauseLabelsError("cause labels must be a mapping")
    if data.get("version") != CAUSE_LABELS_VERSION:
        raise CauseLabelsError(f"'version' must be {CAUSE_LABELS_VERSION}")
    labels = data.get("labels")
    if not isinstance(labels, Mapping):
        raise CauseLabelsError("'labels' must be a mapping of page id to cause")
    out: dict[str, str] = {}
    for key, value in labels.items():
        if not isinstance(key, str) or not key.strip():
            raise CauseLabelsError("every page id in 'labels' must be a non-empty string")
        if not isinstance(value, str) or not value.strip():
            raise CauseLabelsError("every cause in 'labels' must be a non-empty string")
        if value.strip() == CAUSE_UNLABELLED:
            raise CauseLabelsError(f"'{CAUSE_UNLABELLED}' is reserved for unlabelled pages")
        out[key] = value.strip()
    return out


def load_cause_labels(path: Path) -> dict[str, str]:
    """Read and validate a cause-label YAML (or JSON) file."""
    return parse_cause_labels(yaml.safe_load(local.export(path).read().decode("utf-8")))


def read_ledger_file(path: Path) -> list[dict[str, Any]]:
    """Every row of a caller-given push-ledger JSONL file, skip rows included.

    The file may be a copy under any name (the cache-dir ledger reader only
    accepts the canonical one). A torn or non-object line is skipped, as the
    ledger reader skips it.
    """
    rows: list[dict[str, Any]] = []
    for line in local.export(path).read().decode("utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def populations_from_transcripts(
    gold: recall_metrics.GoldSet, *, projects_root: Path | None = None
) -> dict[str, str]:
    """``session_id -> interactive | headless | unknown`` for every gold session."""
    root = projects_root or transcript_verify.default_projects_root()
    out: dict[str, str] = {}
    for task in gold.tasks:
        sid = task.session_id
        if not sid or sid in out:
            continue
        located = push_metrics._find_session_transcript(sid, root)
        records = transcript_verify._iter_session_records(located[0], sid) if located else []
        out[sid] = (
            follow_through._session_channel_bucket(records) if records else POPULATION_UNKNOWN
        )
    return out


# ---------------------------------------------------------------- observation


@dataclass(frozen=True)
class _Item:
    id: str
    score: float
    tokens: int


@dataclass
class _TaskRows:
    """One observed task's scored push rows for one backend."""

    task: recall_metrics.GoldTask
    session_id: str
    population: str
    rows: list[list[_Item]] = field(default_factory=list)


@dataclass
class _Observed:
    by_backend: dict[str, list[_TaskRows]]
    tasks_total: int
    tasks_unobserved: int
    rows_matched: int
    rows_excluded_unscored: dict[str, int]
    rows_excluded_unsupported_backend: int
    rows_with_live_floor: int


def _number(value: object) -> float | None:
    """A finite non-bool number as ``float``, else ``None`` (never a zero)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(float(value)) else None


def _row_items(row: Mapping[str, Any]) -> list[_Item] | None:
    """The row's items, or ``None`` when any item lacks a usable score."""
    raw_items = row.get("items")
    if not isinstance(raw_items, list):
        return None
    items: list[_Item] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            return None
        pid = raw.get("id")
        score = _number(raw.get("score"))
        if not isinstance(pid, str) or score is None:
            return None
        tokens = _number(raw.get("token_cost"))
        items.append(_Item(pid, score, int(tokens) if tokens is not None else 0))
    return items


def _observe(
    gold: recall_metrics.GoldSet,
    rows: Iterable[Mapping[str, Any]],
    populations: Mapping[str, str],
) -> _Observed:
    sessions = {t.session_id for t in gold.tasks if t.session_id}
    by_session: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("skip_reason"):
            continue
        sid = row.get("session_id")
        if isinstance(sid, str) and sid in sessions:
            by_session.setdefault(sid, []).append(row)

    unscored: dict[str, int] = {}
    unsupported = 0
    live_floor = 0
    matched = 0
    parsed: dict[str, list[tuple[str, list[_Item]]]] = {}
    for sid, session_rows in by_session.items():
        for row in session_rows:
            matched += 1
            backend = str(row.get("backend", ""))
            if backend not in SUPPORTED_BACKENDS:
                unsupported += 1
                continue
            items = _row_items(row)
            if items is None:
                unscored[backend] = unscored.get(backend, 0) + 1
                continue
            withheld = row.get("withheld")
            if isinstance(withheld, list) and any(
                isinstance(w, Mapping) and w.get("reason") == push_metrics.WITHHELD_BELOW_FLOOR
                for w in withheld
            ):
                live_floor += 1
            parsed.setdefault(sid, []).append((backend, items))

    by_backend: dict[str, list[_TaskRows]] = {}
    unobserved = 0
    for task in gold.tasks:
        sid = task.session_id
        if not sid or sid not in by_session:
            unobserved += 1
            continue
        population = populations.get(sid, POPULATION_UNKNOWN)
        per_backend: dict[str, _TaskRows] = {}
        for backend, items in parsed.get(sid, []):
            entry = per_backend.setdefault(backend, _TaskRows(task, sid, population))
            entry.rows.append(items)
        for backend, entry in per_backend.items():
            by_backend.setdefault(backend, []).append(entry)
    return _Observed(
        by_backend=by_backend,
        tasks_total=len(gold.tasks),
        tasks_unobserved=unobserved,
        rows_matched=matched,
        rows_excluded_unscored=unscored,
        rows_excluded_unsupported_backend=unsupported,
        rows_with_live_floor=live_floor,
    )


# -------------------------------------------------------------------- floors


def _higher_is_stricter(backend: str) -> bool:
    """Read the floor's direction off the live comparison, never restated."""
    return not meets_relevance_floor(backend, 0.0, 1.0)


def _stricter_first(backend: str, floors: Iterable[float]) -> list[float]:
    return sorted(set(floors), reverse=_higher_is_stricter(backend))


def _quantile(sorted_vals: Sequence[float], q: float) -> float:
    idx = q * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def default_grid(scores: Sequence[float]) -> list[float]:
    """Deciles of the observed item scores, rounded as the ledger rounds them."""
    if not scores:
        return []
    ordered = sorted(scores)
    return sorted(
        {push_metrics._round_score(_quantile(ordered, q)) for q in DEFAULT_GRID_QUANTILES}
    )


def _kept_ids(task_rows: _TaskRows, backend: str, floor: float | None) -> set[str]:
    return {
        it.id
        for row in task_rows.rows
        for it in row
        if meets_relevance_floor(backend, it.score, floor)
    }


def _required(task: recall_metrics.GoldTask) -> frozenset[str]:
    return task.relevant_ids(include_helpful=False)


def _required_lost(tasks: Sequence[_TaskRows], backend: str, floor: float | None) -> int:
    """Required pages the unfloored push delivered that *floor* would drop."""
    lost = 0
    for tr in tasks:
        req = _required(tr.task)
        delivered = req & _kept_ids(tr, backend, None)
        lost += len(delivered - _kept_ids(tr, backend, floor))
    return lost


def _lossless_candidate(tasks: Sequence[_TaskRows], backend: str) -> float | None:
    """The score of the weakest delivered required page, at its best push.

    The strictest floor that keeps every delivered required page is exactly
    this value; ``None`` when no required page was delivered.
    """
    stricter_high = _higher_is_stricter(backend)
    weakest: float | None = None
    for tr in tasks:
        req = _required(tr.task)
        best: dict[str, float] = {}
        for row in tr.rows:
            for it in row:
                if it.id not in req:
                    continue
                prev = best.get(it.id)
                if prev is None or (it.score > prev if stricter_high else it.score < prev):
                    best[it.id] = it.score
        for score in best.values():
            if weakest is None or (score < weakest if stricter_high else score > weakest):
                weakest = score
    return weakest


# ------------------------------------------------------------------- report


@dataclass(frozen=True)
class FloorRow:
    """One (floor, population) cell. Counts and estimates only."""

    floor: float | None
    population: str
    n_tasks: int
    n_sessions: int
    required_coverage: recall_metrics.Estimate
    required_lost: int
    pushed_irrelevant: dict[str, recall_metrics.Estimate]
    pushed_items: int
    pushed_tokens: recall_metrics.Estimate

    def to_dict(self) -> dict[str, Any]:
        return {
            "floor": self.floor,
            "population": self.population,
            "n_tasks": self.n_tasks,
            "n_sessions": self.n_sessions,
            "required_coverage": self.required_coverage.to_dict(),
            "required_lost": self.required_lost,
            "pushed_items": self.pushed_items,
            "pushed_irrelevant": {k: v.to_dict() for k, v in self.pushed_irrelevant.items()},
            "pushed_tokens_per_push": self.pushed_tokens.to_dict(),
        }


@dataclass(frozen=True)
class BackendSweep:
    backend: str
    floors: list[float]
    rows: list[FloorRow]
    required_delivered_unfloored: int
    strictest_lossless_floor: float | None
    lossless_status: str
    rows_excluded_unscored: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "floors": list(self.floors),
            "higher_is_stricter": _higher_is_stricter(self.backend),
            "rows_excluded_unscored": self.rows_excluded_unscored,
            "required_delivered_unfloored": self.required_delivered_unfloored,
            "strictest_lossless_floor": self.strictest_lossless_floor,
            "lossless_status": self.lossless_status,
            "rows": [r.to_dict() for r in self.rows],
        }


@dataclass(frozen=True)
class FloorSweepReport:
    confidence: float
    tasks_total: int
    tasks_unobserved: int
    rows_matched: int
    rows_excluded_unscored: int
    rows_excluded_unsupported_backend: int
    rows_with_live_floor: int
    cause_labels: bool
    backends: list[BackendSweep]

    def to_dict(self) -> dict[str, Any]:
        """Counts, rates and floor values only."""
        return {
            "v": SWEEP_VERSION,
            "confidence": self.confidence,
            "tasks_total": self.tasks_total,
            "tasks_unobserved": self.tasks_unobserved,
            "rows_matched": self.rows_matched,
            "rows_excluded_unscored": self.rows_excluded_unscored,
            "rows_excluded_unsupported_backend": self.rows_excluded_unsupported_backend,
            "rows_with_live_floor": self.rows_with_live_floor,
            "cause_labels": self.cause_labels,
            "backends": [b.to_dict() for b in self.backends],
        }


def _cell(
    tasks: Sequence[_TaskRows],
    backend: str,
    floor: float | None,
    population: str,
    causes: Mapping[str, str] | None,
    buckets: Sequence[str],
    *,
    confidence: float,
    resamples: int,
    seed: int,
) -> FloorRow:
    # One cluster per session: pages within a session are not independent.
    cov: dict[str, list[int]] = {}
    irr: dict[str, dict[str, int]] = {}
    tok: dict[str, list[int]] = {}
    kept_total: dict[str, int] = {}
    for tr in tasks:
        sid = tr.session_id
        req = _required(tr.task)
        relevant = tr.task.relevant_ids()
        kept = _kept_ids(tr, backend, floor)
        c = cov.setdefault(sid, [0, 0])
        c[0] += len(req & kept)
        c[1] += len(req)
        t = tok.setdefault(sid, [0, 0])
        t[1] += len(tr.rows)
        counts = irr.setdefault(sid, dict.fromkeys(buckets, 0))
        for row in tr.rows:
            for it in row:
                if not meets_relevance_floor(backend, it.score, floor):
                    continue
                kept_total[sid] = kept_total.get(sid, 0) + 1
                t[0] += it.tokens
                if it.id in relevant:
                    continue
                if causes is None:
                    bucket = CAUSE_ALL
                else:
                    bucket = causes.get(it.id, CAUSE_UNLABELLED)
                counts[bucket] = counts.get(bucket, 0) + 1
    sessions = sorted(cov)
    coverage = recall_metrics._estimate(
        [(cov[s][0], cov[s][1]) for s in sessions],
        confidence=confidence,
        resamples=resamples,
        seed=seed,
    )
    irrelevant = {
        b: recall_metrics._estimate(
            [(irr[s].get(b, 0), kept_total.get(s, 0)) for s in sessions],
            confidence=confidence,
            resamples=resamples,
            seed=seed,
        )
        for b in buckets
    }
    token_pairs = [(tok[s][0], tok[s][1]) for s in sessions if tok[s][1] > 0]
    tok_num = sum(p[0] for p in token_pairs)
    tok_den = sum(p[1] for p in token_pairs)
    tokens = recall_metrics.Estimate(
        tok_num,
        tok_den,
        len(token_pairs),
        tok_num / tok_den if tok_den else None,
        None,
        recall_metrics.cluster_bootstrap_interval(
            token_pairs, confidence=confidence, resamples=resamples, seed=seed
        )
        if tok_den
        else None,
    )
    return FloorRow(
        floor=floor,
        population=population,
        n_tasks=len(tasks),
        n_sessions=len(sessions),
        required_coverage=coverage,
        required_lost=_required_lost(tasks, backend, floor),
        pushed_irrelevant=irrelevant,
        pushed_items=sum(kept_total.values()),
        pushed_tokens=tokens,
    )


def sweep_push_floors(
    gold: recall_metrics.GoldSet,
    push_rows: Iterable[Mapping[str, Any]],
    *,
    causes: Mapping[str, str] | None = None,
    populations: Mapping[str, str] | None = None,
    grids: Mapping[str, Sequence[float]] | None = None,
    confidence: float = DEFAULT_CONFIDENCE_LEVEL,
    resamples: int = recall_metrics.DEFAULT_BOOTSTRAP_RESAMPLES,
    seed: int = recall_metrics.DEFAULT_BOOTSTRAP_SEED,
) -> FloorSweepReport:
    """Sweep candidate push floors over *gold* and *push_rows*.

    *populations* maps a session id to ``interactive``/``headless``/``unknown``
    (:func:`populations_from_transcripts`); a session it does not name is
    ``unknown``. *grids* gives the floors to try per backend; a backend it does
    not name gets :func:`default_grid` over its observed scores. Either way the
    exact score of the weakest delivered required page is added, so the
    strictest lossless floor is exact rather than a grid neighbour.
    """
    obs = _observe(gold, push_rows, populations or {})
    buckets: list[str]
    if causes is None:
        buckets = [CAUSE_ALL]
    else:
        buckets = sorted(set(causes.values())) + [CAUSE_UNLABELLED]
    backends: list[BackendSweep] = []
    for backend in sorted(obs.by_backend):
        tasks = obs.by_backend[backend]
        scores = [it.score for tr in tasks for row in tr.rows for it in row]
        grid = list(grids[backend]) if grids and backend in grids else default_grid(scores)
        candidate = _lossless_candidate(tasks, backend)
        if candidate is not None:
            grid.append(candidate)
        floors = _stricter_first(backend, grid)
        delivered = sum(
            len(_required(tr.task) & _kept_ids(tr, backend, None)) for tr in tasks
        )
        lossless = [f for f in floors if _required_lost(tasks, backend, f) == 0]
        strictest: float | None = None
        if delivered == 0 or not lossless:
            status = LOSSLESS_NO_EVIDENCE
        else:
            strictest = lossless[0]
            drops = any(
                not meets_relevance_floor(backend, it.score, strictest)
                for tr in tasks
                for row in tr.rows
                for it in row
            )
            status = LOSSLESS_FOUND if drops else LOSSLESS_INERT
        present = {tr.population for tr in tasks}
        pops = [POPULATION_ALL, POPULATION_INTERACTIVE, POPULATION_HEADLESS]
        if POPULATION_UNKNOWN in present:
            pops.append(POPULATION_UNKNOWN)
        rows: list[FloorRow] = []
        for floor in [None, *floors]:
            for pop in pops:
                subset = (
                    tasks if pop == POPULATION_ALL else [t for t in tasks if t.population == pop]
                )
                rows.append(
                    _cell(
                        subset,
                        backend,
                        floor,
                        pop,
                        causes,
                        buckets,
                        confidence=confidence,
                        resamples=resamples,
                        seed=seed,
                    )
                )
        backends.append(
            BackendSweep(
                backend=backend,
                floors=floors,
                rows=rows,
                required_delivered_unfloored=delivered,
                strictest_lossless_floor=strictest,
                lossless_status=status,
                rows_excluded_unscored=obs.rows_excluded_unscored.get(backend, 0),
            )
        )
    for backend, count in sorted(obs.rows_excluded_unscored.items()):
        if backend not in obs.by_backend:
            backends.append(
                BackendSweep(backend, [], [], 0, None, LOSSLESS_NO_EVIDENCE, count)
            )
    return FloorSweepReport(
        confidence=confidence,
        tasks_total=obs.tasks_total,
        tasks_unobserved=obs.tasks_unobserved,
        rows_matched=obs.rows_matched,
        rows_excluded_unscored=sum(obs.rows_excluded_unscored.values()),
        rows_excluded_unsupported_backend=obs.rows_excluded_unsupported_backend,
        rows_with_live_floor=obs.rows_with_live_floor,
        cause_labels=causes is not None,
        backends=backends,
    )


# ------------------------------------------------------------------ rendering


def _fmt_floor(floor: float | None) -> str:
    return "none" if floor is None else f"{floor:g}"


def _fmt_est(est: dict[str, Any], *, digits: int = 3) -> str:
    rate = est["rate"]
    if rate is None:
        return "n/a"
    text = f"{rate:.{digits}f} ({est['numerator']}/{est['denominator']})"
    boot = est["bootstrap"]
    if boot:
        text += f" [{boot[0]:.{digits}f}, {boot[1]:.{digits}f}]"
    return text


def _fmt_tokens(est: dict[str, Any]) -> str:
    rate = est["rate"]
    if rate is None:
        return "n/a"
    text = f"{rate:.1f} ({est['numerator']}/{est['denominator']})"
    boot = est["bootstrap"]
    if boot:
        text += f" [{boot[0]:.1f}, {boot[1]:.1f}]"
    return text


def render_markdown(report: dict[str, Any]) -> str:
    """Render :meth:`FloorSweepReport.to_dict` as Markdown (counts only)."""
    lines = [
        "# Push floor sweep",
        "",
        f"Tasks: {report['tasks_total']} ({report['tasks_unobserved']} unobserved: no "
        "session id, or no push row for it).",
        f"Push rows matched to gold sessions: {report['rows_matched']}.",
        f"Rows excluded, no per-item score: {report['rows_excluded_unscored']}.",
        f"Rows excluded, unsupported backend: {report['rows_excluded_unsupported_backend']}.",
        f"Rows already floored at push time (a below-floor withheld item): "
        f"{report['rows_with_live_floor']}.",
        "",
        "Rates show (numerator/denominator) and the session-cluster bootstrap "
        f"interval at {report['confidence']:.0%}. Pushed tokens are per recorded push.",
    ]
    for b in report["backends"]:
        lines += ["", f"## Backend `{b['backend']}`", ""]
        direction = "higher" if b["higher_is_stricter"] else "lower"
        lines.append(f"A {direction} floor is stricter.")
        lines.append(
            "Rows excluded for this backend, no per-item score: "
            f"{b['rows_excluded_unscored']}."
        )
        lines.append(
            "Gold required pages the unfloored push delivered: "
            f"{b['required_delivered_unfloored']}."
        )
        if b["lossless_status"] == LOSSLESS_FOUND:
            lines.append(
                f"**Strictest floor losing zero delivered required pages: "
                f"{_fmt_floor(b['strictest_lossless_floor'])}.**"
            )
        elif b["lossless_status"] == LOSSLESS_INERT:
            lines.append(
                "**No floor that loses zero delivered required pages drops any pushed "
                f"item; the strictest such floor, {_fmt_floor(b['strictest_lossless_floor'])}, "
                "keeps everything.**"
            )
        else:
            lines.append(
                "**No floor can be named: the unfloored push delivered no required page.**"
            )
        if not b["rows"]:
            continue
        causes = list(b["rows"][0]["pushed_irrelevant"])
        header = ["floor", "population", "tasks", "sessions", "required coverage", "required lost"]
        header += [f"irrelevant share ({c})" for c in causes]
        header += ["pushed items", "tokens per push"]
        lines += ["", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
        for r in b["rows"]:
            cells = [
                _fmt_floor(r["floor"]),
                r["population"],
                str(r["n_tasks"]),
                str(r["n_sessions"]),
                _fmt_est(r["required_coverage"]),
                str(r["required_lost"]),
            ]
            cells += [_fmt_est(r["pushed_irrelevant"][c]) for c in causes]
            cells += [str(r["pushed_items"]), _fmt_tokens(r["pushed_tokens_per_push"])]
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def parse_floor_specs(specs: Sequence[str]) -> dict[str, list[float]]:
    """``["fts5=-9,-5", "keyword=10"]`` -> ``{"fts5": [-9.0, -5.0], "keyword": [10.0]}``."""
    out: dict[str, list[float]] = {}
    for spec in specs:
        backend, sep, values = spec.partition("=")
        backend = backend.strip()
        if not sep or backend not in SUPPORTED_BACKENDS:
            raise ValueError(
                f"--floor must be BACKEND=V[,V...] with BACKEND one of {SUPPORTED_BACKENDS}"
            )
        try:
            floats = [float(v) for v in values.split(",") if v.strip()]
        except ValueError as exc:
            raise ValueError(f"--floor {spec!r}: {exc}") from exc
        if not floats or not all(math.isfinite(f) for f in floats):
            raise ValueError(f"--floor {spec!r}: give at least one finite value")
        out.setdefault(backend, []).extend(floats)
    return out
