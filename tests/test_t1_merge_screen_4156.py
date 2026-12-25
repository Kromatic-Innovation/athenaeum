# SPDX-License-Identifier: Apache-2.0
"""T1 merge screen: "same entity" must never reject a merge (athenaeum#4156).

The model is faked. These tests pin the prompt wording, the response guard and
the audit record; they say nothing about what a live model answers.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum import reasoning_screens
from athenaeum.calibration import read_calibration_ledger
from athenaeum.reasoning_screens import t1_screen_rejects_merge_proposal
from athenaeum.reasoning_tiers import (
    REJECT_REASON_OTHER,
    T1_SYSTEM_PROMPT,
    ReasoningProposal,
    read_reasoning_tier_decisions,
    run_t1_tier,
)

_CONFIG = {"librarian": {"audit_sample_rate_t1_rejects": 1.0}}
_SAME_ENTITY_REASON = (
    "both sources describe the same entity; they are duplicates rather than "
    "distinct entities to be merged"
)


@pytest.fixture
def store(tmp_path: Path, open_test_store: Any) -> Iterator[Any]:
    (tmp_path / "wiki").mkdir()
    yield open_test_store(tmp_path)


def _page(
    tmp_path: Path,
    filename: str,
    *,
    uid: str,
    extra: str = "",
    name: str = "Example Widget",
    body: str = "The example widget turns inputs into outputs.",
) -> str:
    path = tmp_path / "wiki" / filename
    path.write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: reference\n{extra}---\n\n{body}\n",
        encoding="utf-8",
    )
    return str(path)


def _client(**payload: Any) -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(text=json.dumps(payload))]
    client.messages.create.return_value = response
    return client


def _reject(
    same_entity: bool | None,
    *,
    code: str = "other",
    reason: str = _SAME_ENTITY_REASON,
) -> MagicMock:
    payload: dict[str, Any] = {
        "verdict": "reject",
        "reason": reason,
        "reason_code": code,
    }
    if same_entity is not None:
        payload["same_entity"] = same_entity
    return _client(**payload)


def _screen(store: Any, paths: list[str], client: MagicMock) -> bool:
    return t1_screen_rejects_merge_proposal(
        member_paths=paths,
        merge_target_name="Example Widget",
        cluster_id="c1",
        client=client,
        usage=None,
        store=store,
        config=_CONFIG,
        provider="",
        authority_manifest=None,
        enabled=True,
        dry_run=False,
    )


def _logged(store: Any) -> dict[str, Any]:
    (record,) = read_reasoning_tier_decisions(store)
    return record


def _audits(store: Any) -> list[dict[str, Any]]:
    return [r for r in read_calibration_ledger(store) if r.get("kind") == "audit"]


class TestSameEntityNeverRejects:
    def test_identical_live_pages_are_passed_up(self, tmp_path: Path, store: Any) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        assert _screen(store, paths, _reject(True)) is False
        record = _logged(store)
        assert record["decision"] == "pass_up"
        assert record["reason_code"] is None
        assert "same_entity: true" in record["reason"]
        # The model's own words stay in the log, so the mistake can be read later.
        assert _SAME_ENTITY_REASON in record["reason"]
        assert _audits(store) == []

    def test_distinct_pair_still_rejects(self, tmp_path: Path, store: Any) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(
                tmp_path,
                "b.md",
                uid="uid-b",
                name="Example Harbor",
                body="The example harbor shelters small boats.",
            ),
        ]
        client = _reject(
            False,
            code="different_entities",
            reason="a widget and a harbor are different things",
        )
        assert _screen(store, paths, client) is True
        assert _logged(store)["decision"] == "reject"

    def test_reject_of_live_pages_with_same_entity_true_is_passed_up(
        self, tmp_path: Path, store: Any
    ) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        client = _reject(True, code="different_entities")
        assert _screen(store, paths, client) is False
        record = _logged(store)
        assert record["decision"] == "pass_up"
        assert _SAME_ENTITY_REASON in record["reason"]

    def test_two_same_named_people_judged_different_under_other_stay_rejected(
        self, tmp_path: Path, store: Any
    ) -> None:
        # A pass-up here would let the caller merge two different people.
        paths = [
            _page(
                tmp_path,
                "a.md",
                uid="uid-a",
                name="Alex Example",
                body="Alex Example is a violinist.",
            ),
            _page(
                tmp_path,
                "b.md",
                uid="uid-b",
                name="Alex Example",
                body="Alex Example is a plumber.",
            ),
        ]
        client = _reject(False, reason="two different people who share a name")
        assert _screen(store, paths, client) is True
        record = _logged(store)
        assert record["decision"] == "reject"
        assert record["reason_code"] == REJECT_REASON_OTHER

    def test_different_entities_without_same_entity_fails_the_schema(
        self, tmp_path: Path, store: Any
    ) -> None:
        # The response shape the earlier prompt asked for.
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        client = _reject(None, code="different_entities")
        assert _screen(store, paths, client) is False
        record = _logged(store)
        assert record["decision"] == "pass_up"
        assert "failed schema validation" in record["reason"]

    def test_guard_checks_the_sources_that_were_recorded(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        read = reasoning_screens.bounded_views_for

        def read_then_fold(proposal: Any) -> Any:
            views = read(proposal)
            _page(tmp_path, "b.md", uid="uid-b", extra="status: folded\n")
            return views

        monkeypatch.setattr(reasoning_screens, "bounded_views_for", read_then_fold)
        # A second read would see the fold and let the reject stand.
        assert _screen(store, paths, _reject(True)) is False
        assert _logged(store)["decision"] == "pass_up"

    @pytest.mark.parametrize(
        "extra", ["status: folded\n", "status: retired\n", "folded_into: example-widget\n"]
    )
    def test_tier_lets_a_tombstone_reject_stand(
        self, tmp_path: Path, store: Any, extra: str
    ) -> None:
        # The screen drops tombstones before the tier (athenaeum#4154), so this
        # calls the tier directly: the guard itself must not undo such a reject.
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b", extra=extra),
        ]
        proposal = ReasoningProposal(
            proposal_id="p1", merge_target_name="Example Widget", sources=tuple(paths)
        )
        decision = run_t1_tier(proposal, client=_reject(True))
        assert decision.verdict == "reject"
        assert decision.reason_code == REJECT_REASON_OTHER

    def test_reject_without_same_entity_is_passed_up(
        self, tmp_path: Path, store: Any
    ) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        assert _screen(store, paths, _reject(None)) is False
        assert _logged(store)["decision"] == "pass_up"


class TestAuditRecordKeepsSourceState:
    def test_ids_and_tombstone_state_are_recorded(
        self, tmp_path: Path, store: Any
    ) -> None:
        first = _page(tmp_path, "a.md", uid="uid-a")
        second = _page(tmp_path, "b.md", uid="uid-b")
        gone = str(tmp_path / "wiki" / "gone.md")
        client = _reject(False, code="different_entities")
        assert _screen(store, [first, second, gone], client) is True
        (audit,) = _audits(store)
        assert audit["source_states"] == [
            {"path": first, "uid": "uid-a", "tombstone": False},
            {"path": second, "uid": "uid-b", "tombstone": False},
            {"path": gone, "uid": None, "tombstone": None},
        ]

    def test_state_is_the_one_that_was_screened(
        self, tmp_path: Path, store: Any
    ) -> None:
        paths = [
            _page(tmp_path, "a.md", uid="uid-a"),
            _page(tmp_path, "b.md", uid="uid-b"),
        ]
        client = _reject(False, code="different_entities")
        response = client.messages.create.return_value

        def rewrite_during_call(**_: Any) -> Any:
            _page(tmp_path, "b.md", uid="uid-rewritten")
            return response

        client.messages.create.side_effect = rewrite_during_call
        assert _screen(store, paths, client) is True
        (audit,) = _audits(store)
        assert [s["uid"] for s in audit["source_states"]] == ["uid-a", "uid-b"]


class TestPromptWording:
    def test_prompt_defines_reject_as_keep_separate(self) -> None:
        prompt = " ".join(T1_SYSTEM_PROMPT.split())
        assert '"reject" means "do NOT merge these sources' in prompt
        assert "never reject them for that" in prompt
        assert "look like duplicates/the same entity" not in prompt
        assert '"same_entity"' in prompt
