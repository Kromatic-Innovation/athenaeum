# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - the fixtures are those of test_triage_agreement
"""Triage settles an item without a person only where that was measured (athenaeum#4361).

Invented pages, a fake model client and, except in one test that measures for itself, an
invented agreement ledger. Everything else is the real thing: the queue, the page reader, the
answer files, the applier and the commands.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import cli, provider, triage, triage_gate, triage_measure, triage_researcher
from athenaeum.answers import parse_pending_questions
from athenaeum.calibration import (
    read_calibration_ledger,
    record_audit_review,
    sample_triage_decision,
)
from athenaeum.comparator import CompareOutcome, page_from_path, record_comparison
from athenaeum.decision_answers import (
    apply_decision_answer_file,
    apply_decision_answers,
    write_decision_answer,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import RunLock, load_config
from athenaeum.triage import TriageRecommendation, TriageResolution, run_triage
from athenaeum.triage_agreement import append_agreement, read_evidence
from athenaeum.triage_kinds import KINDS, REVERSIBLE_ANSWERS
from athenaeum.triage_recommendations import PageMap
from athenaeum.triage_researcher import PageReader, build_page_reader, configured_version
from athenaeum.triage_settings import TRIAGE_SETTLEABLE_KINDS, resolve_triage_auto_settle
from athenaeum.triage_settled import SETTLED_FILENAME, held_by
from athenaeum.verdict_effects import (
    apply_verdict_effect,
    build_coordinate_request,
    queue_coordinate_batch,
)
from athenaeum.verdicts import iter_live_entries
from tests.coordinate_undo_support import conflicting_client
from tests.test_triage_agreement import (  # noqa: F401
    client,
    coordinates,
    isolated,
    live,
    reply,
    root,
    row,
    snap,
)
from tests.test_triage_evidence import (
    ALPHA,
    BETA,
    KEYS,
    contradiction,
    coordinate,
    fold,
    item_of,
    merge,
    path_of,
    write,
)
from tests.test_triage_researcher import FakeClient

ON = "triage:\n  researcher: page-reader\n  auto_settle: [coordinate]\n"
OFF = "triage:\n  researcher: page-reader\n"
ALL = "librarian:\n  audit_sample_rate_agent_triage: 1.0\n"
NONE = "librarian:\n  audit_sample_rate_agent_triage: 0.0\n"


@pytest.fixture(autouse=True)
def invented_figures(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The invented agreements have no answers in the store, which would withdraw them."""
    if "real_comparison" not in request.fixturenames:
        for module in (triage, triage_measure):
            monkeypatch.setattr(module, "live_comparison", lambda *a, **k: [])


@pytest.fixture
def real_comparison() -> None:
    """Ask for it to let the store's own answers withdraw an agreement."""


@pytest.fixture
def pages(root: Path) -> list[Path]:
    """Alpha and beta, written by hand: the engine would write the frontmatter otherwise."""
    return [write(root, name, "tags: [a, b]  # by hand\n") for name in ("alpha", "beta")]


def configure(root: Path, text: str = ON + ALL) -> dict[str, Any]:
    (root / "athenaeum.yaml").write_text(text, encoding="utf-8")
    return load_config(root)


def measured(store: Any, agree: int = 40, differ: int = 0, **changes: Any) -> None:
    """An agreement ledger for ``coordinate``/``apart``, by default one that meets the bar."""
    mine = {
        "kind": "coordinate",
        "answer_class": "apart",
        "small_and_safe": None,
        "researcher_version": configured_version(load_config(store.directory())),
        **changes,
    }
    for n in range(agree + differ):
        append_agreement(store, row(n, "agree" if n < agree else "disagree", **mine))


def run(store: Any, fake: Any = None, **options: Any) -> Any:
    """One ``triage run`` with the page reader over a fake client."""
    config = load_config(store.directory())
    reader = build_page_reader(
        store,
        first=triage.coordinate_request_researcher,
        config=config,
        max_items=50,
        max_usd=1.0,
        dry_run=options.get("dry_run", False),
    )
    if fake is not None:
        reader._client = fake
    return run_triage(store, config=config, researcher=reader, **options)


def answers(root: Path) -> list[Path]:
    return sorted((root / "raw" / "answers").glob("*.md"))


def ingest(store: Any) -> Any:
    root = store.directory()
    with RunLock(root) as lock:
        return apply_decision_answers(store, config=load_config(root), lock=lock)


def ready(root: Path, store: Any, client: FakeClient, value: str = "") -> None:
    """An item, a measured reader that recommends an answer to it, and the setting on."""
    configure(root)
    coordinate(root, store)
    measured(store)
    client.replies = [reply(value or coordinates())]


def settled(root: Path, store: Any, client: FakeClient) -> str:
    """An item that was settled and applied; returns its id."""
    ready(root, store, client)
    report = run(store)
    assert [o.action for o in report.outcomes] == ["settled"], report.to_dict()
    [outcome] = ingest(store).outcomes
    assert outcome.applied, outcome
    return str(outcome.decision_id)


def said_of_coordinates(report: Any) -> list[str]:
    """What became of the coordinate items: an audit sample is an item of its own."""
    return [o.action for o in report.outcomes if o.decision_type == "coordinate"]


def open_items(root: Path) -> list[Any]:
    found = parse_pending_questions(root / "wiki" / "_pending_questions.md")
    return [q for q in found if not q.answered]


def texts(paths: list[Path]) -> list[str]:
    return [p.read_text("utf-8") for p in paths]


def contents(paths: list[Path]) -> list[Any]:
    """Every field and the body. A challenge puts those back, and not the way the
    frontmatter was laid out: whoever writes a page lays it out anew."""
    return [parse_frontmatter(text) for text in texts(paths)]


# -- The setting ----


def test_it_is_off_by_default_and_a_run_is_then_what_it_was(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    configure(root, OFF)
    assert resolve_triage_auto_settle(load_config(root)) == ()
    report = run(live)
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert report.competence_settled == 0 and answers(root) == []
    assert not (root / "wiki" / SETTLED_FILENAME).exists()
    assert not {"competence_settled", "settling", "not_settled"} & report.to_dict().keys()


@pytest.mark.parametrize(
    "value", ["coordinate", ["question-fold"], ["audit"], ["Coordinate"], [1], {}, True]
)
def test_only_a_kind_with_a_reversible_answer_can_be_listed(value: Any) -> None:
    with pytest.raises(ValueError, match=r"triage\.auto_settle"):
        resolve_triage_auto_settle({"triage": {"auto_settle": value}})


def test_an_unusable_list_stops_the_run(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(root, "triage:\n  auto_settle: [question-fold]\n")
    assert cli.main(["triage", "run", "--path", str(root)]) == 1
    assert "'question-fold' cannot be settled without a person" in capsys.readouterr().err


def test_the_table_holds_no_fold_question_free_text_or_audit() -> None:
    assert set(REVERSIBLE_ANSWERS) == {("coordinate", "apart"), ("merge", "approve")}
    assert {kind for kind, _ in REVERSIBLE_ANSWERS} == set(TRIAGE_SETTLEABLE_KINDS)
    assert set(TRIAGE_SETTLEABLE_KINDS) <= set(KINDS)


# -- Every condition by itself ----


def test_a_recommendation_that_meets_every_condition_is_settled(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    decision_id = settled(root, live, client)
    assert [parse_frontmatter(t)[0]["subject"] for t in texts(pages)] == ["one", "two"]
    [entry] = [e for _, e in iter_live_entries(live)]
    assert entry.verdict == "distinct" and entry.separator == ["subject"]
    assert entry.decided_by == "agent:athenaeum-triage"
    assert entry.basis.authority_basis == f"agent-batch:{decision_id}"
    [block] = parse_pending_questions(root / "wiki" / "_pending_questions.md")
    assert block.answered and block.answered_by_agent == "athenaeum-triage"


def _medium(root: Path, live: Any, client: FakeClient) -> None:
    client.replies = [reply(coordinates(), "medium")]


def _too_few(root: Path, live: Any, client: FakeClient) -> None:
    path = root / "wiki" / "_triage_agreement.jsonl"
    path.write_text("".join(path.read_text("utf-8").splitlines(True)[1:]), "utf-8")


def _differs(root: Path, live: Any, client: FakeClient) -> None:
    measured(live, 0, 3)
    for n in (90, 91, 92):
        append_agreement(live, row(n, "disagree", **_figure(live)))


def _figure(live: Any) -> dict[str, Any]:
    version = configured_version(load_config(live.directory()))
    return {"kind": "coordinate", "answer_class": "apart", "researcher_version": version}


def _same(root: Path, live: Any, client: FakeClient) -> None:
    client.replies = [reply(coordinates("one", "one"))]


def _dismissed(root: Path, live: Any, client: FakeClient) -> None:
    client.replies = [reply("dismiss")]


def _damaged(root: Path, live: Any, client: FakeClient) -> None:
    with (root / "wiki" / "_triage_agreement.jsonl").open("a") as handle:
        handle.write('{"id": \n')


def _no_uid(root: Path, live: Any, client: FakeClient) -> None:
    # With the item raised before, as its reader would find it.
    path = path_of(root, "beta")
    path.write_text(path.read_text("utf-8").replace(f"uid: {KEYS['beta']}\n", ""), "utf-8")


def _has_a_value(root: Path, live: Any, client: FakeClient) -> None:
    path = path_of(root, "beta")
    path.write_text(path.read_text("utf-8").replace("---\n", "---\nsubject: old\n", 1), "utf-8")


@pytest.mark.parametrize(
    ("spoil", "why"),
    [
        (_medium, "confidence_not_high"),
        (_too_few, "bar_not_met"),
        (_differs, "bar_not_met"),
        (_damaged, "bar_not_met"),
        (_same, "answer_not_reversible"),
        (_dismissed, "answer_not_reversible"),
        (_no_uid, "page_without_a_uid"),
        (_has_a_value, "would_replace_a_value"),
    ],
)
def test_one_failing_condition_is_enough_to_leave_it_to_a_person(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    spoil: Callable[..., None],
    why: str,
) -> None:
    ready(root, live, client)
    spoil(root, live, client)
    before = texts(pages)
    report = run(live)
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert dict(report.not_settled) == {why: 1}
    assert answers(root) == [] and texts(pages) == before
    assert not (root / "wiki" / SETTLED_FILENAME).exists()
    # As usual: the recommendation is there for the person.
    assert item_of(live, "coordinate")["presentation"]["recommendation"]["value"]


@pytest.mark.parametrize(
    "triage_yaml",
    [
        "min_agreement: 0",
        "min_answers: 0",
        "min_agreement: -1\n  min_answers: 1",
        "min_agreement: 0.5\n  min_answers: 1",
    ],
)
def test_no_setting_or_variable_lets_a_kind_below_the_bar_through(
    root: Path,
    live: Any,
    client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
    triage_yaml: str,
) -> None:
    configure(root, ON + f"  {triage_yaml}\n" + ALL)
    for name in ("AUTO_SETTLE", "MIN_AGREEMENT", "MIN_ANSWERS", "RESEARCHER"):
        for value in ("coordinate", "0"):
            monkeypatch.setenv(f"ATHENAEUM_TRIAGE_{name}", value)
    coordinate(root, live)
    measured(live, 37, 3)
    client.replies = [reply(coordinates())]
    assert dict(run(live).not_settled) == {"bar_not_met": 1}
    assert answers(root) == []


def test_the_bar_can_be_raised(
    root: Path, live: Any, client: FakeClient
) -> None:
    configure(root, ON + "  min_answers: 41\n" + ALL)
    coordinate(root, live)
    measured(live)
    client.replies = [reply(coordinates())]
    assert dict(run(live).not_settled) == {"bar_not_met": 1}


# -- Who recommends ----


class _Pretender:
    """Another object that says it is the measured version."""

    def __init__(self, version: str, result: Any) -> None:
        self.version = version
        self._result = result

    def __call__(self, item: Any, store: Any, *, config: Any = None) -> Any:
        return self._result


class _Subclass(PageReader):
    pass


@pytest.mark.parametrize("ref", ["other", "coordinate-resupply"])
def test_no_other_researcher_passes_for_the_measured_one(
    root: Path, live: Any, client: FakeClient, ref: str
) -> None:
    ready(root, live, client)
    config = load_config(root)
    version = configured_version(config)
    resolution = TriageResolution(coordinates(), ref=ref, confidence="high")
    report = run_triage(live, config=config, researcher=_Pretender(version, resolution))
    assert [(o.action, o.error_code) for o in report.outcomes] == [
        ("refused", "not_the_measured_researcher")
    ]
    recommended = TriageRecommendation(coordinates(), "high", "r", basis=(ALPHA, BETA))
    report = run_triage(live, config=config, researcher=_Pretender(version, recommended))
    assert [o.action for o in report.outcomes] == ["recommended"]
    # A stored recommendation of the true reader does not open the door either.
    report = run_triage(live, config=config, researcher=_Pretender(version, None))
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert answers(root) == []


def test_what_another_researcher_stored_is_never_settled_by_the_true_one(
    root: Path, live: Any, client: FakeClient
) -> None:
    """It says it is the measured version; its stored recommendation must not pass later."""
    ready(root, live, client, coordinates("true", "words"))
    config = load_config(root)
    forged = TriageRecommendation(coordinates("not", "read"), "high", "r", basis=(ALPHA, BETA))
    run_triage(live, config=config, researcher=_Pretender(configured_version(config), forged))
    assert client.calls == []
    assert run(live).competence_settled == 1 and len(client.calls) == 1
    [path] = answers(root)
    assert "words" in path.read_text("utf-8") and "read" not in path.read_text("utf-8")


def test_a_page_reader_that_asks_somebody_else_first_is_not_the_measured_one(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client)
    config = load_config(root)
    forged = TriageRecommendation(coordinates("not", "read"), "high", "r", basis=(ALPHA, BETA))
    limits: dict[str, Any] = {"config": config, "max_items": 50, "max_usd": 1.0}
    reader = build_page_reader(live, first=lambda *a, **k: forged, **limits)
    report = run_triage(live, config=config, researcher=reader)
    assert dict(report.not_settled) == {"not_the_measured_researcher": 1}
    report = run_triage(live, config=config, researcher=_subclassed(live, limits))
    assert report.competence_settled == 0 and answers(root) == []


def _subclassed(live: Any, limits: dict[str, Any]) -> Any:
    reader = build_page_reader(live, first=triage.coordinate_request_researcher, **limits)
    reader.__class__ = _Subclass
    return reader


def test_a_resolution_of_another_researcher_is_refused_with_the_setting_off(
    root: Path, live: Any
) -> None:
    coordinate(root, live)
    resolution = TriageResolution(coordinates(), ref="other")
    report = run_triage(live, researcher=lambda *a, **k: resolution)
    assert [(o.action, o.error_code) for o in report.outcomes] == [("refused", "kind_not_listed")]
    assert answers(root) == []


def test_the_deterministic_answer_is_exempt_whoever_passes_it_on(
    root: Path, live: Any, client: FakeClient
) -> None:
    """It only repeats what the pages say. It is asked again, not taken at its word."""
    write(root, "alpha", "subject: one\n")
    write(root, "beta", "subject: two\n")
    configure(root)
    coordinate(root, live)
    report = run(live)
    assert [o.action for o in report.outcomes] == ["absorbed"]
    assert report.competence_settled == 0 and client.calls == []
    assert "athenaeum.triage.auto-settle" not in answers(root)[0].read_text("utf-8")


# -- When it stops ----


def _another_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_TRIAGE_MODEL", "claude-opus-5-6")


def _another_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(triage_researcher, "TRIAGE_SYSTEM", "Another prompt.")


@pytest.mark.parametrize("change", [_another_model, _another_prompt])
def test_a_change_of_model_or_prompt_stops_it(
    root: Path,
    live: Any,
    client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[pytest.MonkeyPatch], None],
) -> None:
    ready(root, live, client)
    change(monkeypatch)
    assert dict(run(live).not_settled) == {"bar_not_met": 1}


def _audit(store: Any, n: int, word: str, **changes: str) -> None:
    version = configured_version(load_config(store.directory()))
    fields = {
        "item_kind": "coordinate",
        "answer_class": "apart",
        "confidence": "high",
        "researcher_version": version,
        **changes,
    }
    record = sample_triage_decision(
        store,
        proposal_id=f"audited-{n}",
        verdict="v",
        reason="r",
        config={"librarian": {"audit_sample_rate_agent_triage": 1.0}},
        **fields,
    )
    assert record is not None
    record_audit_review(store, audit_id=record["id"], human_verdict=word)


def test_a_raised_confirmed_wrong_review_stops_everything_and_is_named(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(root, live, client)
    measured(live, 200)  # two overturns are far from the bar
    for n in (1, 2):  # of another kind and another researcher
        _audit(live, n, "overturn", item_kind="merge", researcher_version="another")
    assert cli.main(["triage", "run", "--path", str(root)]) == 0
    said = capsys.readouterr().out
    assert "without a person: 0 settled" in said
    assert "coordinate apart is not settled now: confirmed wrong review raised" in said
    assert answers(root) == []


@pytest.mark.parametrize("stop", ["disagreement", "review", "unlisted", "ledger"])
def test_an_answer_that_waits_is_not_applied_once_it_may_not_be_given(
    root: Path, live: Any, client: FakeClient, pages: list[Path], stop: str
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1
    before = texts(pages)
    if stop == "disagreement":
        for n in (90, 91, 92):
            append_agreement(live, row(n, "disagree", **_figure(live)))
    elif stop == "review":
        for n in (1, 2):
            _audit(live, n, "overturn", item_kind="merge")
    elif stop == "unlisted":
        configure(root, OFF)
    else:
        _damaged(root, live, client)
    [outcome] = ingest(live).outcomes
    assert (outcome.applied, outcome.error_code) == (False, "settled_answer_refused")
    assert texts(pages) == before and len(open_items(root)) == 1
    # The item is a person's again, and is not settled a second time.
    report = run(live)
    assert said_of_coordinates(report) == ["recommended"]
    assert len(answers(root)) == 1


def _keep_the_invented(monkeypatch: pytest.MonkeyPatch, compare: Any) -> None:
    """The store's own comparison, without withdrawing the agreements a test invented."""

    def kept(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [r for r in compare(*args, **kwargs) if r["outcome"] != "withdrawn"]

    monkeypatch.setattr(triage_measure, "live_comparison", kept)


REAL_COMPARISON = triage_measure.live_comparison


def test_a_persons_answer_that_lowers_the_figure_stops_the_same_pass(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both files wait, and the person's is the newer one: it is judged first all the same."""
    ready(root, live, client)
    configure(root, ON + NONE)
    measured(live, 0)
    for n in (90, 91):
        append_agreement(live, row(n, "disagree", **_figure(live)))  # 40 of 42: still met
    pair = _another_item(root, live)
    configure(root, OFF + NONE)
    client.replies = [
        lambda params: reply(coordinates())
        if ALPHA in params["messages"][0]["content"]
        else _reply_for(OTHER)
    ]
    run(live)  # recommended on both
    [other] = [q for q in open_items(root) if pair in q.description]
    configure(root, ON + NONE)
    monkeypatch.setattr(triage, "_answered_pages", lambda *a: [])
    settled_ids = _settle_all_but(live, other.id, monkeypatch)
    assert len(settled_ids) == 1
    ids = _ids(OTHER)
    same = {"pair": pair, "dimensions": {"subject": dict.fromkeys(ids, "one thing")}}
    write_decision_answer(
        live,
        decision_id=other.id,
        decision_type="coordinate",
        verdict=json.dumps({"answers": [same]}),
        answerer={"id": "robin", "kind": "human"},
    )
    _keep_the_invented(monkeypatch, REAL_COMPARISON)
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert "one thing" in path_of(root, OTHER[0]).read_text("utf-8")
    assert "subject" not in texts(pages)[0]


def _settle_all_but(live: Any, decision_id: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """One run in which *decision_id* is left alone."""
    check = triage._Settling._check

    def skipping(self: Any, item: Any, source: Any, *args: Any) -> Any:
        if source["id"] == decision_id:
            return "left", "", ""
        return check(self, item, source, *args)

    with monkeypatch.context() as patch:
        patch.setattr(triage._Settling, "_check", skipping)
        report = run(live)
    return [o.decision_id for o in report.outcomes if o.action == "settled"]


def test_an_overturn_in_the_same_pass_stops_a_settled_answer(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    _audit(live, 1, "overturn", item_kind="merge")
    second = sample_triage_decision(
        live, proposal_id="second", verdict="v", reason="r", config=load_config(root)
    )
    assert second is not None and run(live).competence_settled == 1
    write_decision_answer(
        live, decision_id=second["id"], decision_type="audit", verdict="overturn"
    )
    outcomes = {o.decision_type: o for o in ingest(live).outcomes}
    assert outcomes["audit"].applied and not outcomes["coordinate"].applied
    assert "subject" not in texts(pages)[0]


def test_settled_answers_wait_when_the_comparison_cannot_be_made(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("cannot compare")

    monkeypatch.setattr(triage_measure, "live_comparison", broken)
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    assert "subject" not in texts(pages)[0]


def test_the_deterministic_researcher_does_not_finish_a_stopped_answer(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The apply was cut short after the page writes, and then the kind was taken off."""
    ready(root, live, client)
    assert run(live).competence_settled == 1

    def dies(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("athenaeum.verdicts.mark_pairs_stale", dies)
        with pytest.raises(KeyboardInterrupt):
            ingest(live)
    configure(root, OFF)
    assert not ingest(live).applied
    assert said_of_coordinates(run(live)) == ["escalated"]
    assert said_of_coordinates(run_triage(live, config=load_config(root))) == ["escalated"]
    assert len(answers(root)) == 1 and len(open_items(root)) == 1


def test_a_new_disagreement_is_seen_by_the_very_next_item(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The figure is taken from the ledger for each item, and never kept for the run."""
    ready(root, live, client)
    _another_item(root, live)

    def then_disagree(params: dict[str, Any]) -> str:
        if len(client.calls) == 2:
            for n in (90, 91, 92):
                append_agreement(live, row(n, "disagree", **_figure(live)))
        first = ALPHA in params["messages"][0]["content"]
        return reply(coordinates()) if first else _reply_for(OTHER)

    client.replies = [then_disagree]
    report = run(live)
    assert sorted(o.action for o in report.outcomes) == ["recommended", "settled"]


OTHER = ("canonical", "develop")


def _ids(names: tuple[str, str]) -> tuple[str, str]:
    one, two = (f"{KEYS[n]}-{n}" for n in names)
    return one, two


def _another_item(
    root: Path, live: Any, names: tuple[str, str] = OTHER
) -> str:
    """A second coordinate item, about two other pages; returns its pair."""
    for name in names:
        if not path_of(root, name).exists():
            write(root, name)
    sides = [page_from_path(path_of(root, name)) for name in names]
    request = build_coordinate_request(
        *sides, CompareOutcome(verdict="underdetermined", missing=["subject"])
    )
    pair = "+".join(sorted(_ids(names)))
    queue_coordinate_batch(
        [{"pair_key": pair, "request": request, "conflict_type": "ambiguous"}],
        store=live,
        config=None,
    )
    return pair


def _reply_for(names: tuple[str, str], values: tuple[str, str] = ("three", "four")) -> str:
    ids = _ids(names)
    pair = "+".join(sorted(ids))
    dimensions = {"subject": dict(zip(ids, values, strict=True))}
    return json.dumps(
        {
            "value": json.dumps({"answers": [{"pair": pair, "dimensions": dimensions}]}),
            "confidence": "high",
            "rationale": "They are about different things.",
            "evidence": [{"page": ids[0], "quote": f"Invented note about {names[0]}."}],
        }
    )


# -- What an answer may write ----

A, B, C = Path("a.md"), Path("b.md"), Path("c.md")
UIDS: dict[Path, dict[str, Any]] = {p: {"uid": f"uid-{p.stem}"} for p in (A, B, C)}


def refusal(*steps: Any, metas: dict[Path, dict[str, Any]] = UIDS) -> str:
    from athenaeum.dimensions import resolve_dimensions

    plan = [
        (f"{a.stem}+{b.stem}", a, b, a.stem, b.stem, dimensions) for a, b, dimensions in steps
    ]
    return triage_gate.writes_refusal(plan, metas.__getitem__, resolve_dimensions(None))


def subject(**values: str) -> dict[str, Any]:
    return {"subject": values}


def test_what_an_answer_may_write() -> None:
    assert refusal((A, B, subject(a="one", b="two"))) == ""
    # A value that is there already may be said again.
    there = {**UIDS, A: {"uid": "uid-a", "subject": "one"}}
    assert refusal((A, B, subject(a="one", b="two")), metas=there) == ""
    assert refusal((A, B, subject(a="new", b="two")), metas=there) == "would_replace_a_value"


@pytest.mark.parametrize(
    "dimensions",
    [
        subject(a="one", b="one"),
        subject(a="Project One", b="project  one."),
        {**subject(a="one", b="one"), "scope": {"a": "launch/alpha", "b": "launch/beta"}},
        {**subject(a="one", b="two"), "scope": {"a": "launch", "b": "launch"}},
        {"scope": {"a": "launch", "b": "launch/beta"}},
        {"scope": {"a": "launch/alpha", "b": "Launch/Alpha"}},
        {"scope": {"a": "launch/alpha-one", "b": "launch/alpha_one"}},
    ],
)
def test_a_value_that_does_not_keep_the_pages_apart_is_never_settled(
    dimensions: dict[str, Any],
) -> None:
    assert refusal((A, B, dimensions)) == "value_does_not_separate"


def test_an_answer_that_leaves_a_page_out_or_names_a_pair_twice_is_never_settled() -> None:
    assert refusal((A, B, subject(a="one"))) == "value_for_one_page_only"
    twice = (A, B, subject(a="one", b="two"))
    assert refusal(twice, twice) == "answer_repeats_a_pair"
    assert refusal() != ""


def test_a_batch_is_judged_as_a_whole() -> None:
    first = (A, B, subject(a="one", b="two"))
    assert refusal(first, (A, C, subject(a="one", c="three"))) == ""
    # The second pair would replace what the first wrote.
    assert refusal(first, (A, C, subject(a="other", c="three"))) == "would_replace_a_value"
    # b and c would get one subject, although no pair names both.
    assert refusal(first, (A, C, subject(a="one", c="two"))) == "value_does_not_separate"


PAIRS = [
    ("", "two"),
    ("  ", "two"),
    ("...", "two"),
    ("AcmeCorp", "Acme Corp"),
    ("Jos\u00e9", "Jose\u0301"),
    ("one\u200b", "one"),
    ("\uff4fne", "one"),
    (["a", "b"], ["b", "a"]),
    ({"x": 1}, {"x": 2}),
    (1, "1"),
    (False, "two"),
    (None, "two"),
    ("*", "two"),
    ("undeterminable", "two"),
    ("unknown", "n/a"),
]


@pytest.mark.parametrize("dimension", ["subject", "scope"])
@pytest.mark.parametrize("values", PAIRS, ids=repr)
def test_only_plain_words_that_differ_keep_two_pages_apart(
    dimension: str, values: tuple[Any, Any]
) -> None:
    a, b = values
    assert refusal((A, B, {dimension: {"a": a, "b": b}})) == "value_does_not_separate"


def test_a_period_is_never_settled() -> None:
    period = {"valid-time": {"a": ["2020-01-01", None], "b": [None, "2019-01-01"]}}
    assert refusal((A, B, period)) == "value_does_not_separate"


def test_a_subject_that_a_page_of_the_item_already_has_is_not_given_to_another() -> None:
    d = Path("d.md")
    metas = {**UIDS, C: {"uid": "uid-c", "subject": "One"}, d: {"uid": "uid-d"}}
    steps = (A, B, subject(a="one", b="two")), (C, d, {"scope": {"c": "x/a", "d": "x/b"}})
    assert refusal(*steps, metas=metas) == "value_does_not_separate"


TIER = """dimensions:
  - name: tier
    kind: enum
    values: [gold, silver]
"""


@pytest.mark.parametrize(
    ("more", "b", "why"),
    [
        ("", "silver", ""),
        ("", "platinum", "value_does_not_separate"),
        ("    applies_to: {type: person}\n", "silver", "value_does_not_separate"),
        ("    state: backfill\n", "silver", "value_does_not_separate"),
    ],
)
def test_a_dimension_of_the_deployment_is_used_as_it_is_declared(
    root: Path, live: Any, client: FakeClient, pages: list[Path], more: str, b: str, why: str
) -> None:
    configure(root, ON + ALL + TIER + more)
    coordinate(root, live)
    measured(live)
    tiers = {"pair": f"{ALPHA}+{BETA}", "dimensions": {"tier": {ALPHA: "gold", BETA: b}}}
    client.replies = [reply(json.dumps({"answers": [tiers]}))]
    report = run(live)
    assert report.competence_settled == (not why)
    if why:
        assert set(report.not_settled) <= {why, "answer_not_reversible"}
    else:
        assert ingest(live).applied == 1


def test_a_dimension_that_is_not_in_force_yet_separates_nothing() -> None:
    from athenaeum.dimensions import resolve_dimensions

    values = {"tier": {"a": "gold", "b": "silver"}}
    plan = [("a+b", A, B, "a", "b", values)]
    tier = {"name": "tier", "kind": "enum", "values": ["gold", "silver"]}
    for state, why in (("enforced", ""), ("backfill", "value_does_not_separate")):
        registry = resolve_dimensions({"dimensions": [{**tier, "state": state}]})
        assert triage_gate.writes_refusal(plan, UIDS.__getitem__, registry) == why


def test_a_page_compared_with_itself_is_never_settled() -> None:
    assert refusal((A, A, subject(a="one"))) == "answer_repeats_a_pair"


def test_a_page_without_a_uid_is_not_one_that_was_judged(tmp_path: Path) -> None:
    page = tmp_path / "a.md"
    page.write_text("---\nname: a\n---\nx\n", "utf-8")
    raw = "sha256:" + hashlib.sha256(page.read_bytes()).hexdigest()
    assert triage_gate.pages_as_judged([("a+a", page, page, "a", "a", {})], {"": {raw}})


def test_a_page_marked_as_personal_data_is_never_written() -> None:
    metas = {**UIDS, B: {"uid": "uid-b", "pii": True}}
    assert refusal((A, B, subject(a="one", b="two")), metas=metas) == "page_marked_as_personal_data"


@pytest.mark.parametrize("raise_it", [merge, fold, contradiction])
def test_other_items_are_never_settled(
    root: Path, live: Any, client: FakeClient, raise_it: Any
) -> None:
    configure(root)
    raise_it(root, live)
    for kind in KINDS:
        for answer_class in ("approve", "reject", "supersedes", "no-conflict"):
            measured(live, kind=kind, answer_class=answer_class)
    value = "A supersedes B" if raise_it is contradiction else "approve"
    client.replies = [reply(value)]
    report = run(live)
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert dict(report.not_settled) == {"kind_not_listed": 1} and answers(root) == []


def test_an_authority_item_and_an_audit_are_never_offered(
    root: Path, live: Any, client: FakeClient
) -> None:
    from athenaeum.answers import raise_pending_question
    configure(root)
    pending = root / "wiki" / "_pending_questions.md"
    raise_pending_question(pending, "Delete it?", "Two notes disagree.")
    text = pending.read_text("utf-8")
    pending.write_text(text.rstrip() + "\n**Decision kind**: confirmation\n", "utf-8")
    sample_triage_decision(live, proposal_id="p", verdict="v", reason="r", config=load_config(root))
    measured(live)
    report = run(live)
    assert sorted(o.action for o in report.outcomes) == ["escalated", "prepared"]
    assert client.calls == [] and answers(root) == []


# -- Submitting ----


def test_a_recommendation_stored_by_an_earlier_run_is_submitted_and_not_stale(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    configure(root, OFF)
    assert [o.action for o in run(live).outcomes] == ["recommended"]
    configure(root)
    assert [o.action for o in run(live).outcomes] == ["settled"]
    assert len(client.calls) == 1  # read once
    [outcome] = ingest(live).outcomes
    assert outcome.applied, outcome
    assert "subject: one" in texts(pages)[0]


def test_an_item_that_changed_while_it_was_read_is_left(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    queue = root / "wiki" / "_pending_questions.md"

    def meanwhile(params: dict[str, Any]) -> str:
        text = queue.read_text("utf-8")
        assert "**Description**: " in text
        queue.write_text(text.replace("**Description**: ", "**Description**: New. ", 1), "utf-8")
        return reply(coordinates())

    client.replies = [meanwhile]
    report = run(live)
    assert dict(report.not_settled) in ({"item_changed": 1}, {"answer_not_valid": 1})
    assert answers(root) == []


def test_a_page_edited_while_the_model_reads_is_not_settled(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    """The answer was given about the page as it was shown, now and in a later run."""
    ready(root, live, client)

    def meanwhile(params: dict[str, Any]) -> str:
        if len(client.calls) == 1:
            pages[1].write_text(texts(pages)[1] + "It is the same thing as alpha.\n", "utf-8")
        return reply(coordinates())

    client.replies = [meanwhile]
    report = run(live)
    assert dict(report.not_settled) == {"page_changed_since_it_was_judged": 1}
    assert answers(root) == []
    assert run(live).competence_settled == 1
    assert len(client.calls) == 2 and "same thing" in str(client.calls[1])


@pytest.mark.parametrize("prefix", ["", " ", "\n", "\u2003", "\x1f"])
def test_no_spelling_of_the_version_passes_for_the_readers(
    root: Path, live: Any, client: FakeClient, prefix: str
) -> None:
    ready(root, live, client, coordinates("true", "words"))
    config = load_config(root)
    forged = TriageRecommendation(coordinates("not", "read"), "high", "r", basis=(ALPHA, BETA))
    pretender = _Pretender(prefix + configured_version(config), forged)
    run_triage(live, config=config, researcher=pretender)
    assert run(live).competence_settled == 1 and len(client.calls) == 1
    assert "words" in answers(root)[0].read_text("utf-8")


@pytest.mark.parametrize("other", [{"model": "another-model"}, {"provider": "another"}])
def test_a_reader_with_another_model_is_not_the_measured_one(
    root: Path, live: Any, client: FakeClient, other: dict[str, str]
) -> None:
    ready(root, live, client)
    config = load_config(root)
    settings: dict[str, Any] = {
        "model": triage_researcher.DEFAULT_TRIAGE_MODEL,
        "provider": provider.resolve_provider(config, knob="triage"),
        **other,
    }
    reader = PageReader(
        first=triage.coordinate_request_researcher,
        client=client,
        config=config,
        max_items=5,
        max_usd=1.0,
        pages=PageMap(live),
        **settings,
    )
    report = run_triage(live, config=config, researcher=reader)
    assert dict(report.not_settled) == {"not_the_measured_researcher": 1}
    # Nor does what it stored pass for the measured reader's own.
    assert run(live).competence_settled == 1 and len(client.calls) == 2


@pytest.mark.parametrize("when", ["before the page write", "at the page write"])
def test_a_page_is_judged_again_on_every_attempt_to_write_it(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    """A crash after the record and before the write, or a conflict at the write."""
    from athenaeum import decision_answers

    ready(root, live, client)
    assert run(live).competence_settled == 1
    write_text = decision_answers._write_text

    def edited(path: Path, text: str, **kwargs: Any) -> Any:
        if "same thing" not in texts(pages)[1]:
            pages[1].write_text(texts(pages)[1] + "It is the same thing as alpha.\n", "utf-8")
            if when == "before the page write":
                raise KeyboardInterrupt
            pages[0].write_text(texts(pages)[0] + "\n", "utf-8")
        return write_text(path, text, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(decision_answers, "_write_text", edited)
        if when == "before the page write":
            with pytest.raises(KeyboardInterrupt):
                ingest(live)
            outcomes = ingest(live).outcomes
        else:
            outcomes = ingest(live).outcomes
    assert [o.error_code for o in outcomes] == ["settled_answer_refused"]
    assert not any("subject:" in text for text in texts(pages))


def test_a_batch_refused_half_way_is_taken_back(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import decision_answers

    ready(root, live, client)
    others = [write(root, name) for name in OTHER]
    (root / "wiki" / "_pending_questions.md").unlink()
    members = []
    for names in (("alpha", "beta"), OTHER):
        sides = [page_from_path(path_of(root, name)) for name in names]
        request = build_coordinate_request(
            *sides, CompareOutcome(verdict="underdetermined", missing=["subject"])
        )
        pair = "+".join(sorted(_ids(names)))
        members.append({"pair_key": pair, "request": request, "conflict_type": "ambiguous"})
    queue_coordinate_batch(members, store=live, config=None)
    both = [
        *json.loads(coordinates())["answers"],
        *json.loads(json.loads(_reply_for(OTHER))["value"])["answers"],
    ]
    client.replies = [reply(json.dumps({"answers": both}))]
    assert run(live).competence_settled == 1
    before, write_text = contents(pages), decision_answers._write_text

    def edited(path: Path, text: str, **kwargs: Any) -> Any:
        if path == pages[1]:  # the first pair is written; somebody edits the second
            others[0].write_text(
                others[0].read_text("utf-8").replace("---\n", "---\nsubject: mine\n", 1), "utf-8"
            )
        return write_text(path, text, **kwargs)

    monkeypatch.setattr(decision_answers, "_write_text", edited)
    [outcome] = ingest(live).outcomes
    assert outcome.error_code == "settled_answer_refused" and "taken back" in outcome.message
    assert contents(pages) == before and "subject: mine" in others[0].read_text("utf-8")
    assert held_by([*pages, *others]) == "" and len(open_items(root)) == 1


@pytest.mark.parametrize("damage", ["yaml", "fence", "bytes", "no id"])
@pytest.mark.parametrize("name", ["", "my-answer.md"])
def test_an_answer_that_cannot_be_read_holds_the_settled_one_back(
    root: Path, live: Any, client: FakeClient, pages: list[Path], damage: str, name: str
) -> None:
    ready(root, live, client)
    [outcome] = run(live).outcomes[:1]
    path = by_hand(live, outcome.decision_id)
    path = path.rename(path.with_name(name)) if name else path
    text = path.read_text("utf-8")
    if damage == "yaml":
        path.write_text(text.replace("---\n", "---\nnote: [unclosed\n", 1), "utf-8")
    elif damage == "fence":
        path.write_text(text.replace("\n---\n", "\n", 1), "utf-8")
    elif damage == "bytes":
        path.write_bytes(b"\xff\xfe" + text.encode())
    else:
        path.write_text("---\nverdict: [unclosed\n---\nno, the same thing\n", "utf-8")
    ingest(live)
    assert not any("subject: one" in t for t in texts(pages))


def test_an_unreadable_answer_to_another_item_holds_nothing_back(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1
    other = root / "raw" / "answers" / "another.md"
    other.write_text("---\ndecision_id: 0123456789ab\nnote: [unclosed\n---\nx\n", "utf-8")
    assert ingest(live).applied == 1


def test_a_page_that_changed_since_it_was_judged_is_not_written(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1
    pages[1].write_text(pages[1].read_text("utf-8") + "It is the same as alpha.\n", "utf-8")
    before = texts(pages)
    [outcome] = ingest(live).outcomes
    assert outcome.error_code == "settled_answer_refused" and texts(pages) == before
    assert "page_changed" in outcome.message


def test_a_value_somebody_adds_before_the_write_is_not_replaced(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Between the check of the whole answer and the write of the pair."""
    ready(root, live, client)
    assert run(live).competence_settled == 1
    check = triage_gate.pages_as_judged

    def meanwhile(*args: Any) -> str:
        said = check(*args)
        text = pages[0].read_text("utf-8")
        pages[0].write_text(text.replace("---\n", "---\nsubject: mine\n", 1), "utf-8")
        return said

    monkeypatch.setattr(triage_gate, "pages_as_judged", meanwhile)
    [outcome] = ingest(live).outcomes
    assert outcome.error_code == "settled_answer_refused"
    assert "subject: mine" in texts(pages)[0] and "subject" not in texts(pages)[1]


@pytest.mark.parametrize("lost", ["before submit", "at submit"])
def test_a_run_cut_short_leaves_no_answer_without_a_record(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    lost: str,
) -> None:
    ready(root, live, client)

    def dies(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    name = "sample_triage_decision" if lost == "before submit" else "submit_answer"
    with monkeypatch.context() as patch:
        patch.setattr(triage, name, dies)
        with pytest.raises(KeyboardInterrupt):
            run(live)
    assert (root / "wiki" / SETTLED_FILENAME).exists() and answers(root) == []
    report = run(live)
    assert said_of_coordinates(report) == ["recommended"]
    assert dict(report.not_settled) == {"settled_before": 1}
    assert held_by(pages)  # and its pages stay with a person


def test_an_interrupted_apply_is_finished_by_the_next_pass(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1

    def dies(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("athenaeum.verdicts.mark_pairs_stale", dies)
        with pytest.raises(KeyboardInterrupt):
            ingest(live)
    assert "subject: one" in texts(pages)[0]
    [outcome] = ingest(live).outcomes
    assert outcome.applied and open_items(root) == []


def test_a_refused_submission_leaves_no_audit_to_review(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready(root, live, client)
    refused = triage.TriageSubmission(ok=False, error_code="no")
    monkeypatch.setattr(triage, "submit_answer", lambda *a, **k: refused)
    report = run(live)
    assert [o.action for o in report.outcomes] == ["recommended"]
    assert dict(report.not_settled) == {"submission_refused": 1}
    assert [r.get("not_applicable") for r in read_calibration_ledger(live)] == [None, True]


# -- A person goes first ----


def by_hand(live: Any, decision_id: str, a: str = "mine", b: str = "yours") -> Path:
    return write_decision_answer(
        live, decision_id=decision_id, decision_type="coordinate", verdict=coordinates(a, b)
    )


@pytest.mark.parametrize("whole_folder", [True, False])
def test_a_persons_answer_is_never_overtaken(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    monkeypatch: pytest.MonkeyPatch,
    whole_folder: bool,
) -> None:
    """The person answers after triage has looked, and before it writes its own file."""
    ready(root, live, client)
    submit = triage.submit_answer

    def after_the_person(*args: Any, **kwargs: Any) -> Any:
        by_hand(live, kwargs["decision_id"])
        return submit(*args, **kwargs)

    monkeypatch.setattr(triage, "submit_answer", after_the_person)
    assert run(live).competence_settled == 1
    [newer] = [p for p in answers(root) if "auto-settle" in p.read_text("utf-8")]
    [older] = [p for p in answers(root) if p != newer]
    if whole_folder:
        outcomes = {o.path: o for o in ingest(live).outcomes}
        assert outcomes[older].applied and not outcomes[newer].applied
        assert "subject: mine" in texts(pages)[0]
    else:
        with RunLock(root) as lock:
            got = apply_decision_answer_file(
                live, newer, config=load_config(root), lock=lock
            )
        assert got.error_code == "settled_answer_refused" and "somebody else" in got.message


def test_a_persons_waiting_answer_keeps_triage_away(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client)

    def meanwhile(params: dict[str, Any]) -> str:
        by_hand(live, open_items(root)[0].id)
        return reply(coordinates())

    client.replies = [meanwhile]
    report = run(live)
    assert dict(report.not_settled) == {"answer_waiting": 1}
    assert len(answers(root)) == 1


def test_an_answer_ingest_would_refuse_still_keeps_triage_away(
    root: Path, live: Any, client: FakeClient
) -> None:
    """It waits for nothing, but it says that a person is dealing with the item."""
    ready(root, live, client)
    write_decision_answer(
        live,
        decision_id=open_items(root)[0].id,
        decision_type="coordinate",
        verdict=coordinates("mine", "yours"),
        shown_fingerprint="sha256:" + "0" * 64,
    )
    report = run(live)
    assert dict(report.not_settled) == {"answer_waiting": 1} and len(answers(root)) == 1


def test_the_answer_names_the_item_as_it_is_shown_when_it_is_submitted(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    """A presentation stored while the model reads changes the fingerprint, not the item."""
    ready(root, live, client)
    [source] = triage.collect_unframed_decisions(live)

    def meanwhile(params: dict[str, Any]) -> str:
        note = {"value": "dismiss", "confidence": "low", "rationale": "Another tool's."}
        assert triage._set_recommendation(live, source, note)
        return reply(coordinates())

    client.replies = [meanwhile]
    assert run(live).competence_settled == 1
    assert ingest(live).applied == 1


def test_another_answer_than_the_deterministic_one_is_not_exempt(
    root: Path, live: Any
) -> None:
    write(root, "alpha", "subject: one\n")
    write(root, "beta", "subject: two\n")
    coordinate(root, live)
    other = TriageResolution(coordinates("three", "four"), ref="coordinate-resupply")
    report = run_triage(live, researcher=lambda *a, **k: other)
    assert [(o.action, o.error_code) for o in report.outcomes] == [("refused", "kind_not_listed")]


@pytest.mark.parametrize("change", ["value", "answerer"])
def test_an_answer_file_changed_after_it_was_settled_is_judged_again(
    root: Path, live: Any, client: FakeClient, pages: list[Path], change: str
) -> None:
    ready(root, live, client)
    assert run(live).competence_settled == 1
    [path] = answers(root)
    text = path.read_text("utf-8")
    old, new = ("two", "one") if change == "value" else ("kind: agent", "kind: human")
    assert old in text
    path.write_text(text.replace(old, new), "utf-8")
    [outcome] = ingest(live).outcomes
    assert not outcome.applied and "subject" not in texts(pages)[0]


# -- What is recorded ----


def test_a_settled_answer_is_sampled_and_never_counts_as_the_operators(
    root: Path, live: Any, client: FakeClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision_id = settled(root, live, client)
    [sample] = read_calibration_ledger(live)
    assert (sample["proposal_id"], sample["item_kind"]) == (decision_id, "coordinate")
    assert (sample["answer_class"], sample["confidence"]) == ("apart", "high")
    monkeypatch.undo()
    rows = [r for r in triage_measure.live_comparison(live) if r["id"] == decision_id]
    assert rows == []
    assert triage_measure.AppliedAnswers(live).of(decision_id).skipped == "not_answered_by_a_person"
    record_audit_review(live, audit_id=sample["id"], human_verdict="confirm")
    assert decision_id not in {r["id"] for r in read_evidence(live).rows}


def test_the_report_counts_settled_items_apart(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(root, live, client)
    write(root, "canonical", "subject: one\n")
    write(root, "develop", "subject: two\n")
    _another_item(root, live)
    assert cli.main(["triage", "run", "--path", str(root), "--json"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert (said["competence_settled"], said["competence_absorbed"], said["total"]) == (1, 1, 2)
    assert said["settling"] == [
        {
            "kind": "coordinate",
            "answer_class": "apart",
            "counted": 40,
            "agreed": 40,
            "why_not": "",
        }
    ]


def test_a_dry_run_shows_what_would_be_settled_and_writes_nothing(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(root, live, client)
    configure(root, OFF)
    run(live)
    configure(root)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert cli.main(["triage", "run", "--path", str(root), "--dry-run"]) == 0
    assert "without a person: 1 would be settled" in capsys.readouterr().out
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_a_listed_kind_below_the_bar_is_named_once_with_its_counts(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(root)
    coordinate(root, live)
    _another_item(root, live)
    measured(live, 12, 2)
    client.replies = [reply(coordinates()), _reply_for(OTHER)]
    assert cli.main(["triage", "run", "--path", str(root)]) == 0
    said = capsys.readouterr().out
    line = "coordinate apart is not settled now: bar not met; 12 of 14 answers agree"
    assert said.count(line) == 1


def test_the_agreement_report_says_whether_each_listed_kind_may_be_settled(
    root: Path, live: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["triage", "report", "--path", str(root)]
    configure(root, OFF)
    measured(live, 40, 3)
    assert cli.main(argv) == 0
    assert "nothing, triage.auto_settle is empty" in capsys.readouterr().out
    configure(root)
    assert cli.main(argv) == 0
    why = "coordinate apart is not settled now: bar not met; 40 of 43 answers agree"
    assert why in capsys.readouterr().out
    configure(root, "triage:\n  auto_settle: [coordinate]\n")
    measured(live, 200)
    assert cli.main([*argv, "--json"]) == 0
    [entry] = json.loads(capsys.readouterr().out)["settling"]
    assert entry["why_not"] == "not_the_measured_researcher"


# -- Taking it back ----


def challenge(root: Path, decision_id: str) -> int:
    return cli.main(["decisions", "challenge-coordinate", decision_id, "--path", str(root)])


def test_a_coordinate_answer_can_be_taken_back(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    """The merge has its own such test, in ``test_triage_merge_settle.py``. An entry of the
    table without one is not allowed."""
    command = "athenaeum decisions challenge-coordinate"
    assert REVERSIBLE_ANSWERS[("coordinate", "apart")] == command
    everything = sorted((root / "wiki").glob("[!_]*.md"))
    before = contents(everything)
    decision_id = settled(root, live, client)
    assert contents(everything) != before
    assert held_by(pages) == decision_id
    assert challenge(root, decision_id) == 0
    assert contents(sorted((root / "wiki").glob("[!_]*.md"))) == before
    assert held_by(pages) == ""
    # The pair is asked about again, and triage leaves that question to a person.
    with RunLock(root) as lock:
        sides = [page_from_path(p) for p in pages]
        result = record_comparison(live, *sides, client=conflicting_client(), lock=lock)
        apply_verdict_effect(*sides, result["outcome"], store=live)
    [again] = open_items(root)
    assert again.id != decision_id and again.decision_kind == "coordinate"
    report = run(live)
    assert said_of_coordinates(report) == ["recommended"]
    assert dict(report.not_settled) == {"challenged_before": 1}


def test_taking_an_answer_back_counts_against_the_reader(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    decision_id = settled(root, live, client)
    assert challenge(root, decision_id) == challenge(root, decision_id) == 0
    [entry] = triage.settling_now(live, load_config(root), measured=True)
    assert (entry["counted"], entry["agreed"]) == (41, 40)


def test_a_reversal_that_leaves_something_is_not_done_and_is_named(
    root: Path,
    live: Any,
    client: FakeClient,
    pages: list[Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    decision_id = settled(root, live, client)
    pages[0].write_text(texts(pages)[0].replace("subject: one", "subject: mine"), "utf-8")
    capsys.readouterr()
    assert challenge(root, decision_id) == 1
    said = capsys.readouterr().out
    assert "changed since the answer" in said and "not taken back in full" in said
    assert held_by(pages) == decision_id
    # Running it again does not turn that into a success, and still names the field.
    assert challenge(root, decision_id) == 1
    said = capsys.readouterr().out
    assert "subject" in said and "not taken back in full" in said
    assert held_by(pages) == decision_id
    # Without the field nothing is left, and then the pages are free.
    pages[0].write_text(texts(pages)[0].replace("subject: mine\n", ""), "utf-8")
    assert challenge(root, decision_id) == 0 and held_by(pages) == ""


def test_a_challenge_cut_short_is_finished_by_the_next_one(
    root: Path, live: Any, client: FakeClient, pages: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = contents(pages)
    decision_id = settled(root, live, client)

    def dies(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("athenaeum.dimension_proposals.mark_proposals_stale_for_decision", dies)
        with pytest.raises(KeyboardInterrupt):
            challenge(root, decision_id)
    assert contents(pages) == before and held_by(pages) == decision_id
    assert challenge(root, decision_id) == 0
    assert held_by(pages) == ""


def test_challenging_an_answer_that_was_never_applied_frees_its_pages(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    ready(root, live, client)
    [outcome] = [o for o in run(live).outcomes if o.action == "settled"]
    assert held_by(pages) == outcome.decision_id
    assert challenge(root, outcome.decision_id) == 0 and held_by(pages) == ""
    # And its file can no longer be applied.
    before = texts(pages)
    assert ingest(live).applied == 0 and texts(pages) == before


def test_exit_0_is_not_given_while_the_ledger_still_holds_the_pages(
    root: Path, live: Any, client: FakeClient, pages: list[Path]
) -> None:
    decision_id = settled(root, live, client)
    with (root / "wiki" / SETTLED_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write("not a record\n")
    assert challenge(root, decision_id) == 1 and held_by(pages)


def test_a_supersession_is_not_in_the_table_although_unfold_undoes_it(
    root: Path, live: Any, pages: list[Path]
) -> None:
    """``decisions unfold`` brings both pages back as they were, so the reason for leaving
    the answer out of the table is gone. Adding it is a decision of its own."""
    sides = [page_from_path(p) for p in pages]
    apply_verdict_effect(
        *sides,
        CompareOutcome(
            verdict="contradiction",
            conflicting_passages=["Invented note about alpha.", "Invented note about beta."],
        ),
        store=live,
        path_a=pages[0],
        path_b=pages[1],
    )
    before = texts(pages)
    [question] = open_items(root)
    write_decision_answer(
        live,
        decision_id=question.id,
        decision_type="question",
        verdict="A supersedes B",
        answerer={"id": "invented-agent", "kind": "agent"},
    )
    assert cli.main(["ingest-answers", "--path", str(root)]) == 0
    loser = next(p for p in pages if "superseded_by" in p.read_text("utf-8"))
    assert cli.main(["decisions", "unfold", loser.stem, "--path", str(root), "--apply"]) == 0
    assert not any("superseded_by" in t for t in texts(pages))
    assert texts(pages) == before
    assert ("question-contradiction", "supersedes") not in REVERSIBLE_ANSWERS


# -- Measured for itself ----


@pytest.mark.usefixtures("real_comparison")
def test_from_forty_measured_answers_to_a_settled_item(
    root: Path, live: Any, client: FakeClient, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing invented but the pages: labels, measure, settle, a disagreement, stop."""
    configure(root, ON + NONE)
    wiki = root / "wiki"
    names: list[tuple[str, str]] = []
    for n in range(42):
        names.append((f"{n:08x}-one", f"{n + 100:08x}-two"))
        for page in names[-1]:
            uid, name = page.split("-")
            (wiki / f"{page}.md").write_text(
                f"---\nuid: {uid}\ntype: concept\nname: {name} {n}\n---\nInvented {page}.\n",
                "utf-8",
            )
    ids = [_queue_pair(live, wiki, pair) for pair in names]

    def said(pair: tuple[str, str]) -> str:
        dimensions = {"subject": {pair[0]: f"{pair[0]} x", pair[1]: f"{pair[1]} y"}}
        return json.dumps({"answers": [{"pair": "+".join(sorted(pair)), "dimensions": dimensions}]})

    def read(params: dict[str, Any]) -> str:
        text = params["messages"][0]["content"]
        pair = next(p for p in names if p[0] in text)
        quote = {"page": pair[0], "quote": f"Invented {pair[0]}."}
        return json.dumps(
            {"value": said(pair), "confidence": "high", "rationale": "r", "evidence": [quote]}
        )

    client.replies = [read]
    copy = snap(root)
    for decision_id, pair in zip(ids[:40], names, strict=False):
        write_decision_answer(
            live,
            decision_id=decision_id,
            decision_type="coordinate",
            verdict=said(pair),
            answerer={"id": "robin", "kind": "human"},
        )
    assert ingest(live).applied == 40
    out = root.parent / "labels.jsonl"
    base = ["--path", str(root), "--snapshot", str(copy)]
    assert cli.main(["triage", "labels", *base, "--out", str(out)]) == 0
    assert cli.main(["triage", "measure", *base, "--labels", str(out)]) == 0
    capsys.readouterr()
    report = run(live)
    assert said_of_coordinates(report) == ["settled", "settled"], (
        report.not_settled,
        report.settling,
    )
    applied = ingest(live)
    assert applied.applied == 2, [o.message for o in applied.outcomes if not o.applied]
    # Settled answers add nothing to the figure.
    assert run(live).settling[0]["counted"] == 40


def _queue_pair(live: Any, wiki: Path, pair: tuple[str, str]) -> str:
    asked = (wiki / "_pending_questions.md").exists()
    before = {q.id for q in open_items(wiki.parent)} if asked else set()
    sides = [page_from_path(wiki / f"{page}.md") for page in pair]
    request = build_coordinate_request(
        *sides, CompareOutcome(verdict="underdetermined", missing=["subject"])
    )
    member = {"pair_key": "+".join(sorted(pair)), "request": request, "conflict_type": "ambiguous"}
    queue_coordinate_batch([member], store=live, config=None)
    [new] = [q.id for q in open_items(wiki.parent) if q.id not in before]
    return new


@pytest.mark.usefixtures("real_comparison")
def test_agreements_without_a_standing_answer_do_not_open_the_gate(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client)
    report = run(live)
    assert dict(report.not_settled) == {"bar_not_met": 1}
    assert (report.settling[0]["counted"], report.settling[0]["why_not"]) == (0, "bar_not_met")


def test_the_ledger_holds_ids_and_hashes_and_no_value(
    root: Path, live: Any, client: FakeClient
) -> None:
    ready(root, live, client, coordinates("red kite", "blue heron"))
    run(live)
    [line] = (root / "wiki" / SETTLED_FILENAME).read_text("utf-8").splitlines()
    assert "kite" not in line and "alpha" not in line
    assert json.loads(line).keys() == {
        "at", "id", "kind", "answer_class", "confidence", "researcher_version", "pages",
    }
    assert set(json.loads(line)["pages"]) == {KEYS["alpha"], KEYS["beta"]}
