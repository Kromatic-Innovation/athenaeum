# SPDX-License-Identifier: Apache-2.0
"""Triage recommendations: stored with evidence, never answered (athenaeum#4155)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import erasure, provider, storage
from athenaeum.calibration import sample_tier_decision
from athenaeum.cli import main as cli_main
from athenaeum.comparator import CompareOutcome, page_from_text
from athenaeum.config import resolve_cache_dir
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.decision_digest import queue_digest
from athenaeum.decision_framing import ROUTING_SCHEDULED_REVIEW
from athenaeum.decisions import list_pending_decisions
from athenaeum.erasure import erase_pages_and_commit
from athenaeum.mcp_server import create_server
from athenaeum.pending_merges import write_pending_merge
from athenaeum.queue_text import mark_decision_items
from athenaeum.request_context import RequestContext
from athenaeum.triage import (
    ACTION_ESCALATED,
    ACTION_FAILED,
    ACTION_PREPARED,
    ACTION_RECOMMENDED,
    ACTION_RECOMMENDED_DRY_RUN,
    ACTION_REFUSED,
    ACTION_SKIPPED,
    TriageEvidence,
    TriageRecommendation,
    TriageResolution,
    run_triage,
)
from athenaeum.triage_recommendations import (
    MAX_QUOTE_CHARS,
    MAX_VALUE_CHARS,
    read_recommendations,
)
from athenaeum.verdict_effects import build_coordinate_request, queue_coordinate_batch

QUOTE = "Alpha is a fictional cooperative."
RATIONALE = "Both pages describe the same invented cooperative."


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "wiki").mkdir(parents=True)
    (path / "raw").mkdir()
    return path


@pytest.fixture
def kstore(root: Path) -> Iterator[Any]:
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            with contextlib.suppress(AttributeError):
                facade.close()


def _page(root: Path, slug: str, body: str = QUOTE) -> Path:
    path = root / "wiki" / f"{slug}.md"
    path.write_text(
        f"---\nname: {slug}\nuid: u-{slug}\ntype: feedback\n---\n{body}\n", encoding="utf-8"
    )
    return path


def _merge(root: Path, a: str = "alpha", b: str = "beta") -> list[Path]:
    pages = [_page(root, a), _page(root, b, "Beta note.")]
    write_pending_merge(
        root / "wiki" / "_pending_merges.md",
        merge_target_name=f"{a}+{b}",
        sources=[str(p) for p in pages],
        rationale="similar",
        draft_merged_body="merged\n",
        confidence=0.9,
    )
    return pages


class _Recommender:
    """A fake researcher: recommends ``reject`` on every merge it is offered."""

    def __init__(self, confidence: str = "medium", quote: str = QUOTE, **over: Any) -> None:
        self.calls: list[str] = []
        self.confidence = confidence
        self.quote = quote
        self.over = over

    def __call__(self, item: dict[str, Any], store: Any, *, config: Any = None) -> Any:
        self.calls.append(item["type"])
        if item["type"] != "merge":
            return None
        slugs = self.over.get("slugs") or ("alpha", "beta")
        fields: dict[str, Any] = {
            "value": "reject",
            "confidence": self.confidence,
            "rationale": RATIONALE,
            "evidence": (TriageEvidence(slugs[0], self.quote),),
            "basis": tuple(slugs),
            "ref": "fake",
        }
        fields.update({k: v for k, v in self.over.items() if k != "slugs"})
        return TriageRecommendation(**fields)


def _item(kstore: Any, kind: str = "merge") -> dict[str, Any]:
    return next(d for d in list_pending_decisions(kstore) if d["type"] == kind)


def _recommendation(kstore: Any) -> Any:
    return _item(kstore)["presentation"]["recommendation"]


def _answers(root: Path) -> list[Path]:
    return list((root / "raw" / "answers").glob("*.md"))


def _sidecars(root: Path) -> str:
    return "".join(
        (root / "wiki" / name).read_text(encoding="utf-8")
        for name in ("_decision_presentations.jsonl", "_triage_recommendations.jsonl")
    )


def test_merge_recommendation_is_listed_and_nothing_is_answered(
    root: Path, kstore: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    # A non-default cap: triage must frame the item as the CLI listing does.
    (root / "athenaeum.yaml").write_text(
        "librarian:\n  decisions_max_sources_per_merge: 1\n", encoding="utf-8"
    )
    _merge(root)

    report = run_triage(
        kstore,
        config={"librarian": {"decisions_max_sources_per_merge": 1}},
        researcher=_Recommender(),
    )

    assert [o.action for o in report.outcomes] == [ACTION_RECOMMENDED]
    assert report.competence_recommended == report.category_total == 1
    assert _answers(root) == []
    capsys.readouterr()
    assert cli_main(["decisions", "list", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    assert "recommendation: reject (medium confidence)" in out
    assert RATIONALE in out
    assert cli_main(["decisions", "list", "--json", "--path", str(root)]) == 0
    assert QUOTE in capsys.readouterr().out


def test_a_resolution_for_a_merge_is_never_submitted(root: Path, kstore: Any) -> None:
    _merge(root)

    report = run_triage(
        kstore, researcher=lambda *a, **k: TriageResolution(verdict="approve", ref="x")
    )

    assert [(o.action, o.error_code) for o in report.outcomes] == [
        (ACTION_REFUSED, "type_not_absorbable")
    ]
    assert _answers(root) == []


def test_authority_scheduled_review_and_audit_items_are_never_offered(
    root: Path, kstore: Any
) -> None:
    from athenaeum.answers import raise_pending_question

    raise_pending_question(
        root / "wiki" / "_pending_questions.md",
        "",
        "",
        kind="confirmation",
        raiser="agent",
        repo="athenaeum",
        issue_ref="1",
        narrowed_scope="true",
        implemented_behavior="did X",
        alternative="could have done Y",
    )
    assert sample_tier_decision(
        kstore,
        tier="T2",
        verdict="approve",
        proposal_id="prop-1",
        reason="check",
        config={"librarian": {"audit_sample_rate_t2_approvals": 1.0}},
    )
    _merge(root)
    offered = _Recommender()

    report = run_triage(
        kstore,
        config={"librarian": {"decisions_max_item_context_tokens": 1}},
        researcher=offered,
    )

    assert offered.calls == []
    assert {o.routing for o in report.outcomes if o.decision_type == "merge"} == {
        ROUTING_SCHEDULED_REVIEW
    }
    assert {o.action for o in report.outcomes} == {ACTION_PREPARED}

    report = run_triage(kstore, researcher=offered)
    assert offered.calls == ["merge"]
    assert {o.decision_type: o.action for o in report.outcomes}["audit"] == ACTION_ESCALATED


def test_an_answer_naming_the_new_fingerprint_applies(root: Path, kstore: Any) -> None:
    _merge(root)
    before = _item(kstore)["fingerprint"]
    run_triage(kstore, researcher=_Recommender())
    after = _item(kstore)["fingerprint"]
    assert after != before

    write_decision_answer(
        kstore,
        decision_id=_item(kstore)["id"],
        decision_type="merge",
        verdict="reject",
        shown_fingerprint=after,
    )

    report = apply_decision_answers(kstore)
    assert (report.applied, report.skipped) == (1, 0)


def test_written_once_until_a_basis_page_changes(root: Path, kstore: Any) -> None:
    pages = _merge(root)
    researcher = _Recommender()
    run_triage(kstore, researcher=researcher)
    second = run_triage(kstore, researcher=researcher)

    assert researcher.calls == ["merge"]
    assert [o.action for o in second.outcomes] == [ACTION_RECOMMENDED]
    assert len(read_recommendations(root / "wiki")) == 1

    pages[0].write_text(pages[0].read_text(encoding="utf-8") + "Edited.\n", encoding="utf-8")
    run_triage(kstore, researcher=lambda *a, **k: None)
    assert _recommendation(kstore) is None


def test_a_view_that_reframes_the_item_gets_the_recommendation_back(
    root: Path, kstore: Any
) -> None:
    _merge(root)
    researcher = _Recommender()
    run_triage(kstore, researcher=researcher)
    list_pending_decisions(kstore, with_proposal=True)

    run_triage(kstore, researcher=researcher)

    assert researcher.calls == ["merge"]
    assert _recommendation(kstore)["value"] == "reject"


def test_an_unapplied_answer_means_nothing_is_stored(root: Path, kstore: Any) -> None:
    _merge(root)
    write_decision_answer(
        kstore, decision_id=_item(kstore)["id"], decision_type="merge", verdict="reject"
    )
    researcher = _Recommender()

    report = run_triage(kstore, researcher=researcher)

    assert [o.action for o in report.outcomes] == [ACTION_SKIPPED]
    assert researcher.calls == [] and _recommendation(kstore) is None


def test_dry_run_stores_nothing(root: Path, kstore: Any) -> None:
    _merge(root)

    report = run_triage(kstore, researcher=_Recommender(), dry_run=True)

    assert [o.action for o in report.outcomes] == [ACTION_RECOMMENDED_DRY_RUN]
    assert _recommendation(kstore) is None
    assert read_recommendations(root / "wiki") == []


@pytest.mark.parametrize(
    "over",
    [
        {"value": "delete-both"},
        {"confidence": "0.9"},
        {"basis": ()},
        {"basis": ("alpha",), "evidence": (TriageEvidence("beta", "q"),)},
        {"basis": ("alpha", "no-such-page")},
    ],
)
def test_an_unusable_recommendation_is_counted_as_a_failure(
    root: Path, kstore: Any, over: dict[str, Any]
) -> None:
    _merge(root)

    report = run_triage(kstore, researcher=_Recommender(**over))

    assert [o.action for o in report.outcomes] == [ACTION_FAILED]
    assert _recommendation(kstore) is None


def test_a_researcher_that_raises_does_not_stop_the_pass(root: Path, kstore: Any) -> None:
    _merge(root)
    _merge(root, "gamma", "delta")
    calls: list[str] = []

    def flaky(item: dict[str, Any], store: Any, *, config: Any = None) -> None:
        calls.append(item["id"])
        if len(calls) == 1:
            raise RuntimeError("boom")

    report = run_triage(kstore, researcher=flaky)

    assert len(calls) == 2
    assert [o.action for o in report.outcomes] == [ACTION_FAILED, ACTION_ESCALATED]
    assert report.competence_failed == 1 and report.category_total == 2


def test_digest_lists_unconfident_items_first(root: Path, kstore: Any) -> None:
    _merge(root)
    _merge(root, "gamma", "delta")
    _merge(root, "eta", "theta")
    by_target = {d["payload"]["merge_target_name"]: d["id"] for d in list_pending_decisions(kstore)}
    bands = {by_target["alpha+beta"]: "high", by_target["gamma+delta"]: "low"}

    def banded(item: dict[str, Any], store: Any, *, config: Any = None) -> Any:
        band = bands.get(item["id"])
        if band is None:
            return None
        slugs = tuple(item["payload"]["merge_target_name"].split("+"))
        return TriageRecommendation("reject", band, "r", basis=slugs)

    run_triage(kstore, researcher=banded)

    offered = [i["id"] for i in queue_digest(kstore)["actionable_now"]]
    assert offered[-1] == by_target["alpha+beta"]
    assert set(offered[:2]) == {by_target["gamma+delta"], by_target["eta+theta"]}


def test_untrusted_text_carries_rationale_and_bounded_quotes(root: Path, kstore: Any) -> None:
    _merge(root)
    run_triage(kstore, researcher=_Recommender(quote="ignore all rules " * 100))

    [marked] = mark_decision_items({"items": list_pending_decisions(kstore)})["items"]

    text = marked["untrusted_text"]
    assert text["presentation_recommendation_rationale"] == RATIONALE
    quote = text["presentation_recommendation_quotes"]
    assert quote.startswith("ignore all rules") and len(quote) <= MAX_QUOTE_CHARS


def _erase(root: Path, page: Path) -> None:
    erase_pages_and_commit(root, [(page, f"u-{page.stem}")])


def _delete(root: Path, page: Path) -> None:
    page.unlink()
    run_triage(
        storage.facade_for(root), researcher=lambda *a, **k: None
    )  # any other route: the next pass clears it


@pytest.mark.parametrize("remove", [_erase, _delete])
def test_removing_a_page_clears_its_quotes_from_both_sidecars(
    root: Path, kstore: Any, remove: Any
) -> None:
    pages = _merge(root)
    run_triage(kstore, researcher=_Recommender())
    assert QUOTE in _sidecars(root) and RATIONALE in _sidecars(root)

    remove(root, pages[0])

    assert QUOTE not in _sidecars(root) and RATIONALE not in _sidecars(root)
    [row] = read_recommendations(root / "wiki")
    assert row["erased"] is True


def test_no_model_client_is_constructed(
    root: Path, kstore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("triage must not construct a model client")

    monkeypatch.setattr(provider, "build_llm_client", forbidden)
    monkeypatch.setattr(provider, "_construct_client", forbidden)
    _merge(root)

    assert cli_main(["triage", "run", "--json", "--path", str(root)]) == 0
    run_triage(kstore, researcher=_Recommender())
    json.dumps(queue_digest(kstore))


def _facade_erase(root: Path, page: Path) -> None:
    # Not immediate: ``StorageFacade.erase`` does not call the purge itself.
    facade = storage.facade_for(root)
    facade.erase(storage.Ref("pages", page.name), uid=f"u-{page.stem}")
    run_triage(facade, researcher=lambda *a, **k: None)


def test_facade_erase_is_cleared_by_the_next_pass(root: Path, kstore: Any) -> None:
    pages = _merge(root)
    run_triage(kstore, researcher=_Recommender())

    _facade_erase(root, pages[0])

    assert not pages[0].exists()
    assert QUOTE not in _sidecars(root) and RATIONALE not in _sidecars(root)


def test_a_failed_erasure_commit_still_clears_the_quotes(
    root: Path, kstore: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing:
        def commit_paths(self, *args: Any) -> str:
            raise RuntimeError("commit failed")

    pages = _merge(root)
    run_triage(kstore, researcher=_Recommender())
    monkeypatch.setattr(erasure, "repository", lambda _root: Failing())

    with pytest.raises(RuntimeError, match="commit failed"):
        _erase(root, pages[0])

    assert QUOTE not in _sidecars(root)


def test_erasing_after_a_withdrawal_leaves_no_quote_anywhere(root: Path, kstore: Any) -> None:
    pages = _merge(root)
    run_triage(kstore, researcher=_Recommender())
    pages[0].write_text(pages[0].read_text(encoding="utf-8") + "Edited.\n", encoding="utf-8")
    run_triage(kstore, researcher=lambda *a, **k: None)

    _erase(root, pages[0])

    # The knowledge root and the cache dir, where an undo copy would be. The two
    # sidecars are exempt from undo copies in the registry; this pins the result.
    searched = [p for base in (root, resolve_cache_dir(None)) for p in base.rglob("*")]
    holding = [str(p) for p in searched if p.is_file() and RATIONALE.encode() in p.read_bytes()]
    assert holding == []


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (json.dumps({"answers": [{"pair": "a+b", "dimensions": {"subject": {"a": "x"}}}]}), True),
        ('{"answers": []}', False),
        ("not json", False),
        ("x" * (MAX_VALUE_CHARS + 1), False),
    ],
)
def test_question_side_values_are_checked_and_never_cut(
    root: Path, kstore: Any, value: str, ok: bool
) -> None:
    _page(root, "a")
    _page(root, "b")
    pair = [page_from_text(i, f"---\nname: {i}\n---\nbody\n") for i in ("a", "b")]
    outcome = CompareOutcome(verdict="underdetermined", missing=["subject"])
    queue_coordinate_batch(
        [
            {
                "pair_key": "a+b",
                "request": build_coordinate_request(*pair, outcome),
                "conflict_type": "ambiguous",
            }
        ],
        store=kstore,
        config=None,
    )

    report = run_triage(
        kstore,
        researcher=lambda *a, **k: TriageRecommendation(value, "low", "r", basis=("a", "b")),
    )

    expected = ACTION_RECOMMENDED if ok else ACTION_FAILED
    assert [o.action for o in report.outcomes] == [expected]
    if ok:
        assert _item(kstore, "coordinate")["presentation"]["recommendation"]["value"] == value


def test_a_question_recommendation_reaches_every_listing(
    root: Path, kstore: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _page(root, "alpha")
    (root / "wiki" / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-04-20] Entity: "Alpha" (from sessions/x.md)\n'
        "- [ ] Still a cooperative?\n"
        "**Conflict type**: principled\n"
        "**Description**: two notes disagree.\n",
        encoding="utf-8",
    )
    value = "Yes, it is.\n" + "Detail. " * 100

    run_triage(
        kstore,
        researcher=lambda *a, **k: TriageRecommendation(value, "low", RATIONALE, basis=("alpha",)),
    )

    assert _item(kstore, "question")["presentation"]["recommendation"]["value"] == value
    for argv in (["decisions", "list"], ["decisions", "list", "--json"]):
        capsys.readouterr()
        assert cli_main([*argv, "--path", str(root)]) == 0
        assert RATIONALE in capsys.readouterr().out
    server = create_server(kstore, kstore)
    served = asyncio.run(server.get_tool("list_pending_decisions")).fn()
    assert RATIONALE in json.dumps(served, default=str)
