# SPDX-License-Identifier: Apache-2.0
"""Item contract v1 for the decision queue (athenaeum#2528, design athenaeum#2489 section 2).

Every item gains ``contract_version``, ``state``/``hold_reason``,
``answerable``, a stored ``presentation``, ``fingerprint`` and ``priority``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.decision_framing import (
    _JOB_UNKNOWN,
    _TYPE_FRAMING,
    CONTRACT_VERSION,
    answerable_as,
    fingerprint_for,
    frame_decision,
    response_schema_for_item,
    state_digest_for,
    template_presentation,
)
from athenaeum.decision_presentations import PRESENTATIONS_FILENAME, load_presentations

ALL_TYPES = tuple(_TYPE_FRAMING)

_WIDEN = 'Pick one. Candidate values (answer with exactly one): ["alpha", "beta"]'


def _item(decision_type: str, **payload: Any) -> dict:
    return {
        "type": decision_type,
        "id": f"id-{decision_type}",
        "created_at": "2026-10-01",
        "summary": f"A plainly-phrased {decision_type} question?",
        "confidence": None,
        "payload": dict(payload),
    }


def test_every_framed_type_has_a_job_template() -> None:
    # The design counted 13 types; page-recompile (athenaeum#2547) made it 14.
    from athenaeum.decision_framing import _JOB

    assert len(ALL_TYPES) >= 13
    assert set(ALL_TYPES) == set(_JOB)


@pytest.mark.parametrize("decision_type", ALL_TYPES)
class TestEveryTypeCarriesTheContract:
    def test_fields_present_alongside_todays(self, decision_type: str) -> None:
        framed = frame_decision(_item(decision_type), max_context_tokens=1500)

        assert framed["contract_version"] == CONTRACT_VERSION == 1
        assert framed["state"] == "pending"
        assert framed["hold_reason"] is None
        assert isinstance(framed["answerable"], bool)
        assert framed["fingerprint"].startswith("sha256:")
        assert 0.0 <= framed["priority"]["score"] <= 1.0
        assert isinstance(framed["priority"]["reasons"], list)
        # nothing in today's framing is dropped
        for key in (
            "summary",
            "context_bundle",
            "reversibility",
            "routing",
            "proposed_default",
            "response_schema",
            "escalation_rationale",
        ):
            assert key in framed

    def test_answerable_is_exactly_answerable_as(self, decision_type: str) -> None:
        framed = frame_decision(_item(decision_type), max_context_tokens=1500)
        assert framed["answerable"] is (answerable_as(decision_type) is not None)

    def test_presentation_template(self, decision_type: str) -> None:
        item = _item(decision_type)
        pres = frame_decision(item, max_context_tokens=1500)["presentation"]

        assert pres["context"].strip()
        assert pres["job"].strip()
        assert pres["job"] != _JOB_UNKNOWN  # a real per-type job, not the fallback
        assert pres["framed_by"]["method"] == "template"
        assert pres["framed_by"]["model"] is None
        assert pres["framed_by"]["framed_at"]
        # options come from the response schema's verdict enum; free text has none
        enum = response_schema_for_item(item)["properties"]["verdict"].get("enum")
        assert [o["value"] for o in pres["options"]] == (enum or [])
        for opt in pres["options"]:
            assert opt["label"].strip()
            assert opt["pros"] and opt["cons"]
        values = {o["value"] for o in pres["options"]}
        rec = pres["recommendation"]
        assert rec is None or rec["value"] in values

    def test_no_basis_means_no_recommendation(self, decision_type: str) -> None:
        pres = frame_decision(_item(decision_type), max_context_tokens=1500)["presentation"]
        assert pres["recommendation"] is None


def test_answerable_and_unanswerable_types_differ() -> None:
    assert frame_decision(_item("merge"), max_context_tokens=1500)["answerable"] is True
    for t in ("retraction", "tier-movement-proposal", "policy-pack-edit"):
        assert frame_decision(_item(t), max_context_tokens=1500)["answerable"] is False


def test_recommendation_is_taken_from_an_item_signal_and_stays_an_option() -> None:
    good = frame_decision(_item("merge", recommended_verdict="reject"), max_context_tokens=1500)
    assert good["presentation"]["recommendation"]["value"] == "reject"
    # a signal that is not one of the options is never promoted
    bad = frame_decision(_item("merge", recommended_verdict="nonsense"), max_context_tokens=1500)
    assert bad["presentation"]["recommendation"] is None
    # free-text items have no options, so no recommendation can exist
    free = frame_decision(_item("audit", recommended_verdict="approve"), max_context_tokens=1500)
    assert free["presentation"]["recommendation"] is None


def test_widen_question_options_are_its_candidates() -> None:
    item = _item("question", description=_WIDEN, conflict_type="widen")
    pres = frame_decision(item, max_context_tokens=1500)["presentation"]
    assert [o["value"] for o in pres["options"]] == ["alpha", "beta"]


def test_fingerprint_is_stable_and_ignores_framed_at() -> None:
    item = _item("merge")
    a = template_presentation(item, framed_at="2026-01-01T00:00:00Z")
    b = template_presentation(item, framed_at="2027-01-01T00:00:00Z")
    digest = state_digest_for(item)
    assert fingerprint_for(item, a, digest) == fingerprint_for(item, b, digest)


def test_decision_relevant_change_changes_digest_and_fingerprint() -> None:
    base = _item("merge", rationale="r1")
    changed = _item("merge", rationale="r2")
    assert state_digest_for(base) != state_digest_for(changed)
    f1 = frame_decision(base, max_context_tokens=1500)["fingerprint"]
    f2 = frame_decision(changed, max_context_tokens=1500)["fingerprint"]
    assert f1 != f2
    # created_at is not decision-relevant
    moved = dict(base, created_at="2020-01-01")
    assert state_digest_for(moved) == state_digest_for(base)


def test_framing_makes_no_llm_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every backend/provider seam is patched to raise; framing must not touch one."""
    import athenaeum.decision_provider as dp

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an LLM/backend call was made while framing")

    for name in dir(dp):
        obj = getattr(dp, name)
        if callable(obj) and not name.startswith("_") and name[0].islower():
            monkeypatch.setattr(dp, name, boom)
    import anthropic

    monkeypatch.setattr(anthropic.Anthropic, "__init__", boom)
    for t in ALL_TYPES:
        pres = frame_decision(_item(t), max_context_tokens=1500)["presentation"]
        assert pres["framed_by"] == {
            "method": "template",
            "model": None,
            "framed_at": pres["framed_by"]["framed_at"],
        }


class TestStoredThroughTheReadPath:
    def _wiki(self, tmp_path: Path) -> Path:
        from athenaeum.answers import raise_pending_question

        wiki = tmp_path / "wiki"
        wiki.mkdir(exist_ok=True)
        source = wiki / "feedback_subject.md"
        source.write_text("---\nname: Subject\n---\n\nbody\n", encoding="utf-8")
        raise_pending_question(
            wiki / "_pending_questions.md",
            "Which figure holds?",
            "The two notes disagree.",
            entity="Subject",
            source=str(source),
        )
        return wiki

    def test_unframed_item_is_templated_in_process_and_persisted(
        self, store: Any, tmp_path: Path
    ) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki = self._wiki(tmp_path)
        assert not (wiki / PRESENTATIONS_FILENAME).exists()

        (item,) = list_pending_decisions(store)

        assert item["contract_version"] == 1
        assert item["presentation"]["framed_by"]["method"] == "template"
        rows = [json.loads(x) for x in (wiki / PRESENTATIONS_FILENAME).read_text().splitlines()]
        assert [r["id"] for r in rows] == [item["id"]]
        assert rows[0]["state_digest"].startswith("sha256:")
        assert rows[0]["presentation"] == item["presentation"]

    def test_stored_framing_is_reused_verbatim(self, store: Any, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki = self._wiki(tmp_path)
        (first,) = list_pending_decisions(store)
        path = wiki / PRESENTATIONS_FILENAME
        before = path.read_text()
        (second,) = list_pending_decisions(store)

        assert second["presentation"] == first["presentation"]  # same framed_at too
        assert second["fingerprint"] == first["fingerprint"]
        assert path.read_text() == before  # unchanged reads do not rewrite

    def test_a_stored_presentation_is_what_is_served(self, store: Any, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki = self._wiki(tmp_path)
        (first,) = list_pending_decisions(store)
        path = wiki / PRESENTATIONS_FILENAME
        row = json.loads(path.read_text())
        row["presentation"]["job"] = "Stored wording that hosts must not re-word."
        path.write_text(json.dumps(row) + "\n")

        (second,) = list_pending_decisions(store)

        assert second["presentation"]["job"] == "Stored wording that hosts must not re-word."
        assert second["fingerprint"] != first["fingerprint"]

    def test_change_to_a_decision_relevant_field_invalidates_stored_framing(
        self, store: Any, tmp_path: Path
    ) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki = self._wiki(tmp_path)
        (first,) = list_pending_decisions(store)
        path = wiki / PRESENTATIONS_FILENAME
        row = json.loads(path.read_text())
        row["presentation"]["job"] = "STALE"
        path.write_text(json.dumps(row) + "\n")
        # change the question text of the underlying block
        pq = wiki / "_pending_questions.md"
        pq.write_text(pq.read_text().replace("Which figure holds?", "Which figure is right?"))

        (second,) = list_pending_decisions(store)

        assert second["summary"] != first["summary"]
        assert second["presentation"]["job"] != "STALE"
        assert second["fingerprint"] != first["fingerprint"]
        stored = load_presentations(store)
        assert stored[second["id"]]["presentation"]["job"] != "STALE"

    def test_resolved_items_are_pruned_from_the_store(self, store: Any, tmp_path: Path) -> None:
        from athenaeum.decisions import list_pending_decisions

        wiki = self._wiki(tmp_path)
        list_pending_decisions(store)
        (wiki / "_pending_questions.md").write_text("")
        assert list_pending_decisions(store) == []
        assert load_presentations(store) == {}

    def test_unwritable_store_degrades_persistence_not_the_read(
        self, store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.decisions import list_pending_decisions
        from athenaeum.storage import wiki_dir

        self._wiki(tmp_path)

        def deny(*_a: Any, **_k: Any) -> None:
            raise OSError("read-only")

        monkeypatch.setattr(wiki_dir._Files, "put", deny)
        (item,) = list_pending_decisions(store)
        assert item["presentation"]["job"].strip()

    def test_list_pending_decisions_page_items_carry_the_contract(
        self, store: Any, tmp_path: Path
    ) -> None:
        from athenaeum.decisions import list_pending_decisions_page

        self._wiki(tmp_path)
        page = list_pending_decisions_page(store)
        for item in page["items"]:
            for key in (
                "contract_version",
                "state",
                "hold_reason",
                "answerable",
                "presentation",
                "fingerprint",
                "priority",
            ):
                assert key in item


def test_save_presentations_re_plans_when_another_writer_lands_first(
    store: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry written between our read and our put is merged with, not overwritten."""
    from athenaeum.decision_presentations import (
        PRESENTATIONS_FILENAME,
        load_presentations,
        save_presentations,
    )
    from athenaeum.storage import wiki_dir

    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    mine = {"state_digest": "d1", "presentation": {"job": "mine"}}
    theirs = {"state_digest": "d2", "presentation": {"job": "theirs"}}
    real_put = wiki_dir._Files.put
    calls = {"n": 0}

    def racing_put(self: Any, name: str, data: bytes, **kwargs: Any) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            line = '{"id": "theirs", "state_digest": "d2", "presentation": {"job": "theirs"}}\n'
            (wiki / PRESENTATIONS_FILENAME).write_text(line, encoding="utf-8")
        return real_put(self, name, data, **kwargs)

    monkeypatch.setattr(wiki_dir._Files, "put", racing_put)
    assert save_presentations(wiki, {}, {"mine": mine}, prune=False, live_ids=set()) is True
    assert calls["n"] == 2
    assert load_presentations(store) == {"mine": mine, "theirs": theirs}


def test_save_presentations_overwrites_an_unreadable_store(store: Any, tmp_path: Path) -> None:
    """A store whose read fails is replaced, not conflicted with forever."""
    from athenaeum.decision_presentations import (
        PRESENTATIONS_FILENAME,
        load_presentations,
        save_presentations,
    )

    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    (wiki / PRESENTATIONS_FILENAME).write_bytes(b"\xff\xfe not utf-8")
    mine = {"state_digest": "d1", "presentation": {"job": "mine"}}
    assert save_presentations(wiki, {}, {"mine": mine}, prune=False, live_ids=set()) is True
    assert load_presentations(store) == {"mine": mine}


# -- the store seam of athenaeum#3919 (wave 0) ----------------------------------------------


def test_load_presentations_accepts_a_store_or_a_path(
    store: Any, tmp_path: Path
) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    (wiki / PRESENTATIONS_FILENAME).write_text(
        '{"id":"i1","state_digest":"d","presentation":{"job":"j"}}\n', encoding="utf-8"
    )
    expected = {"i1": {"state_digest": "d", "presentation": {"job": "j"}}}
    assert load_presentations(store) == expected
    assert load_presentations(wiki) == expected
    # a path the seam refuses reads as a missing sidecar, as an unreadable one does
    inside = wiki / "sub"
    inside.mkdir()
    assert load_presentations(inside) == {}
    with pytest.raises(TypeError):
        load_presentations()


def test_save_presentations_never_raises_on_an_unusable_store_argument() -> None:
    """athenaeum#3919: resolving the store is inside the never-raises contract."""
    from athenaeum.decision_presentations import save_presentations

    assert (
        save_presentations(
            123,  # type: ignore[arg-type]
            {},
            {"x": {"state_digest": "d", "presentation": {}}},
            prune=False,
            live_ids={"x"},
        )
        is False
    )
