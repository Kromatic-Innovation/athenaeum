# SPDX-License-Identifier: Apache-2.0
"""Relevance policy slice 7 (athenaeum#2649): conversational policy tool.

Local stdio edits the policy file directly with an audit record; ``--transport
http`` files a proposal that surfaces in the decision queue and, on approval,
applies the same audited edit.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.decision_framing import frame_decision
from athenaeum.decisions import list_pending_decisions
from athenaeum.relevance_policy import POLICY_FILENAME, RelevancePolicyError
from athenaeum.relevance_policy_edit import (
    apply_rule_edit,
    file_rule_edit_proposal,
    list_pending_proposals,
    read_audit,
    validate_rule,
)
from athenaeum.relevance_policy_file import load_relevance_policy, policy_vocabulary
from athenaeum.storage import ConflictError
from athenaeum.storage.wiki_dir import _Files

TAGS = (
    "| Tag | U |\n|---|---|\n| active | x |\n| personal | x |\n"
    "| personal/travel | x |\n| hr | x |\n"
)
TYPES = "| Type | D |\n|---|---|\n| person | x |\n| preference | x |\n"
EXISTING = (
    "# Relevance policy\n\nOperator note kept verbatim.\n\n"
    "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n| never | | personal | |\n"
)


def _shown(wiki_root: Path, decision_type: str, decision_id: str) -> str:
    """The fingerprint the pending item has now, as a host that just listed
    it would echo it back (issue athenaeum#2530). Authority-routed items
    hold an answer that names no fingerprint (ruling D2)."""
    from athenaeum.decision_answers import current_fingerprints

    return min(current_fingerprints(wiki_root, decision_type, decision_id), default="")


@pytest.fixture
def kb(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    (wiki / "_schema").mkdir(parents=True)
    (wiki / "_schema" / "tags.md").write_text(TAGS)
    (wiki / "_schema" / "types.md").write_text(TYPES)
    (tmp_path / "raw").mkdir()
    return tmp_path


def _server(kb: Path, **kw):
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    return create_server(_store(kb), **kw)


def _call(server, name: str, **kwargs):
    async def _run():
        return (await server.get_tool(name)).fn(**kwargs)

    return asyncio.run(_run())


def _policy_file(kb: Path) -> Path:
    return kb / "wiki" / "_schema" / POLICY_FILENAME


#: One store per test, over ``tmp_path`` (athenaeum#3919): the helpers below are keyed by
#: ``tmp_path``, so the autouse fixture registers the ``store`` fixture against it.
_STORES: dict[Path, object] = {}


@pytest.fixture(autouse=True)
def _bind_store(store, tmp_path: Path):
    _STORES[tmp_path] = store
    yield
    _STORES.pop(tmp_path, None)


def _store(tmp_path: Path):
    return _STORES[tmp_path]


class TestLocalEdit:
    def test_tool_changes_policy_file_not_corpus(self, kb: Path) -> None:
        server = _server(kb)  # default transport: stdio
        out = _call(server, "set_capture_rule", verdict="always", tag="personal/travel")
        assert out["ok"] and out["mode"] == "applied" and out["changed"] is True
        # S1 read-back sees it, through both the loader and the MCP read tool.
        policy = load_relevance_policy(_store(kb))
        assert policy.resolve(tags=["personal/travel"]) == "always"
        rb = _call(server, "relevance_policy")
        assert [r["verdict"] for r in rb["rules"]] == ["always"]
        # Nothing entered the corpus: no raw intake, no wiki page.
        assert list((kb / "raw").rglob("*")) == []
        assert [p.name for p in (kb / "wiki").glob("*.md")] == []

    def test_appends_after_existing_rules_and_keeps_operator_text(self, kb: Path) -> None:
        _policy_file(kb).write_text(EXISTING)
        apply_rule_edit(_store(kb), "always", tag="personal/travel", transport="stdio")
        text = _policy_file(kb).read_text()
        assert "Operator note kept verbatim." in text
        policy = load_relevance_policy(_store(kb))
        assert [(r.verdict, r.tag) for r in policy.rules] == [
            ("never", "personal"),
            ("always", "personal/travel"),
        ]
        # last match wins: the new exception overrides the general rule.
        assert policy.resolve(tags=["personal/travel"]) == "always"
        assert policy.resolve(tags=["personal"]) == "never"

    def test_subject_uid_parameter_scopes_the_rule(self, kb: Path) -> None:
        out = _call(_server(kb), "set_capture_rule", verdict="never", subject_uid="ada-example")
        assert out["ok"] and out["rule"]["subject"] == "ada-example"
        policy = load_relevance_policy(_store(kb))
        assert policy.resolve(subject="ada-example") == "never"
        assert policy.resolve(subject="someone-else") is None

    def test_invalid_rule_writes_nothing(self, kb: Path) -> None:
        server = _server(kb)
        for kwargs in (
            {"verdict": "maybe", "tag": "personal"},
            {"verdict": "always", "tag": "no-such-tag"},
            {"verdict": "always"},
            {"verdict": "always", "subject_uid": "a|b"},
        ):
            out = _call(server, "set_capture_rule", **kwargs)
            assert out["ok"] is False and out["error_code"] == "invalid_rule"
        assert not _policy_file(kb).exists()
        assert read_audit(_store(kb)) == []

    def test_refuses_to_edit_an_already_invalid_file(self, kb: Path) -> None:
        _policy_file(kb).write_text(EXISTING.replace("personal", "bogus-tag"))
        with pytest.raises(RelevancePolicyError):
            apply_rule_edit(_store(kb), "always", tag="personal", transport="stdio")

    def test_repeating_the_last_rule_is_a_noop(self, kb: Path) -> None:
        apply_rule_edit(_store(kb), "always", tag="personal", transport="stdio")
        again = apply_rule_edit(_store(kb), "always", tag="personal", transport="stdio")
        assert again.changed is False
        assert len(load_relevance_policy(_store(kb)).rules) == 1
        assert len(read_audit(_store(kb))) == 1


class TestAudit:
    def test_direct_edit_appends_audit_record(self, kb: Path) -> None:
        _policy_file(kb).write_text(EXISTING)
        before = load_relevance_policy(_store(kb)).canonical_hash()[:8]
        _call(_server(kb), "set_capture_rule", verdict="always", tag="personal/travel")
        (rec,) = read_audit(_store(kb))
        assert rec["transport"] == "stdio"
        assert rec["at"]
        assert rec["rule"] == {
            "verdict": "always",
            "type": None,
            "tag": "personal/travel",
            "subject": None,
            "store": None,
        }
        assert rec["before"]["rules"] == [["never", None, "personal", None, None]]
        assert rec["before"]["hash"] == before
        assert rec["after"]["rules"] == [
            ["never", None, "personal", None, None],
            ["always", None, "personal/travel", None, None],
        ]
        assert rec["after"]["hash"] == load_relevance_policy(_store(kb)).canonical_hash()[:8]
        assert rec["proposal_id"] is None

    def test_audit_is_jsonl_one_line_per_edit(self, kb: Path) -> None:
        apply_rule_edit(_store(kb), "never", tag="personal", transport="stdio")
        apply_rule_edit(_store(kb), "always", type_="preference", transport="stdio")
        lines = (kb / "wiki" / "_relevance_policy_audit.jsonl").read_text().splitlines()
        assert [json.loads(x)["rule"]["verdict"] for x in lines] == ["never", "always"]


class TestRemoteProposal:
    def test_http_files_proposal_and_does_not_edit(self, kb: Path) -> None:
        server = _server(kb, transport="http")
        out = _call(
            server,
            "set_capture_rule",
            verdict="always",
            tag="personal/travel",
            rationale="user said so",
        )
        assert out["ok"] and out["mode"] == "proposed" and out["proposal_id"] is None
        assert not _policy_file(kb).exists()
        assert read_audit(_store(kb)) == []
        (pending,) = list_pending_proposals(_store(kb))
        assert pending["rule"]["tag"] == "personal/travel"

    def test_duplicate_pending_proposal_is_not_refiled(self, kb: Path) -> None:
        a, created_a = file_rule_edit_proposal(_store(kb), "always", tag="personal")
        b, created_b = file_rule_edit_proposal(_store(kb), "always", tag="personal")
        assert created_a and not created_b and a["id"] == b["id"]
        assert len(list_pending_proposals(_store(kb))) == 1

    def test_noop_rule_waits_for_nobody(self, kb: Path) -> None:
        # Seer review on PR athenaeum#2675: a rule identical to the policy's
        # current last rule changes nothing, so no approval is queued for it. The caller is
        # not told.
        apply_rule_edit(_store(kb), "always", tag="personal/travel", transport="stdio")
        out = _call(
            _server(kb, transport="http"),
            "set_capture_rule",
            verdict="always",
            tag="personal/travel",
        )
        assert out["ok"] is True and out["mode"] == "proposed"
        assert list_pending_proposals(_store(kb)) == []

    def test_invalid_proposal_is_never_queued(self, kb: Path) -> None:
        out = _call(
            _server(kb, transport="http"), "set_capture_rule", verdict="always", tag="nope"
        )
        assert out["ok"] is False and out["error_code"] == "invalid_rule"
        assert list_pending_proposals(_store(kb)) == []

    def test_proposal_appears_in_decision_queue_framed_and_answerable(self, kb: Path) -> None:
        _call(_server(kb, transport="http"), "set_capture_rule", verdict="never", tag="personal")
        items = [
            d for d in list_pending_decisions(_store(kb)) if d["type"] == "relevance-policy-edit"
        ]
        assert len(items) == 1
        item = items[0]
        assert item["payload"]["rule"]["tag"] == "personal"
        framed = frame_decision(item, max_context_tokens=1500)
        assert framed["answerable"] is True
        assert framed["reversibility"] == "reversible"

    def _answer(self, kb: Path, proposal_id: str, verdict: str) -> None:
        write_decision_answer(
            _store(kb),
            decision_id=proposal_id,
            decision_type="relevance-policy-edit",
            shown_fingerprint=_shown(_store(kb), "relevance-policy-edit", proposal_id),
            verdict=verdict,
        )

    def test_approval_applies_the_edit_with_audit(self, kb: Path) -> None:
        _call(
            _server(kb, transport="http"),
            "set_capture_rule",
            verdict="always",
            tag="personal/travel",
        )
        (proposal,) = [p["id"] for p in list_pending_proposals(_store(kb))]
        self._answer(kb, proposal, "approve")
        report = apply_decision_answers(_store(kb))
        assert [o.applied for o in report.outcomes] == [True], report.outcomes
        assert load_relevance_policy(_store(kb)).resolve(tags=["personal/travel"]) == "always"
        (rec,) = read_audit(_store(kb))
        assert rec["transport"] == "http"
        assert rec["proposal_id"] == proposal
        assert list_pending_proposals(_store(kb)) == []
        assert all(
            d["type"] != "relevance-policy-edit" for d in list_pending_decisions(_store(kb))
        )

    def test_rejection_leaves_policy_unchanged(self, kb: Path) -> None:
        _call(
            _server(kb, transport="http"), "set_capture_rule", verdict="never", tag="personal"
        )
        (proposal,) = [p["id"] for p in list_pending_proposals(_store(kb))]
        self._answer(kb, proposal, "reject")
        report = apply_decision_answers(_store(kb))
        assert [o.applied for o in report.outcomes] == [True]
        assert not _policy_file(kb).exists()
        assert read_audit(_store(kb)) == []
        assert list_pending_proposals(_store(kb)) == []

    def test_approval_refused_when_vocabulary_no_longer_allows_rule(self, kb: Path) -> None:
        _call(
            _server(kb, transport="http"), "set_capture_rule", verdict="never", tag="personal"
        )
        (kb / "wiki" / "_schema" / "tags.md").write_text("| Tag | U |\n|---|---|\n| active | x |\n")
        (proposal,) = [p["id"] for p in list_pending_proposals(_store(kb))]
        self._answer(kb, proposal, "approve")
        report = apply_decision_answers(_store(kb))
        assert [o.applied for o in report.outcomes] == [False]
        assert report.outcomes[0].error_code == "invalid_rule"
        assert not _policy_file(kb).exists()


# ---------------------------------------------------------------------------
# athenaeum#2796: ``route`` rules carry a store
# ---------------------------------------------------------------------------

STORE = "st_h4r5n2kd6wq3"


class TestRouteRule:
    def test_stdio_appends_widens_header_and_audits_the_store(self, kb: Path) -> None:
        _policy_file(kb).write_text(EXISTING)
        before_lines = _policy_file(kb).read_text().splitlines()
        server = _server(kb)
        args = {"verdict": "route", "tag": "hr", "store": STORE}
        out = _call(server, "set_capture_rule", **args)
        assert out["ok"] and out["mode"] == "applied" and out["changed"] is True
        assert out["rule"]["store"] == STORE
        lines = _policy_file(kb).read_text().splitlines()
        header = next(i for i, ln in enumerate(lines) if ln.startswith("| Verdict"))
        assert lines[header] == "| Verdict | Type | Tag | Subject | Store |"
        assert lines[header + 1].endswith("-------|")
        # Every existing rule row and the operator's prose keep their bytes.
        rule_row = "| never | | personal | |"
        assert rule_row in lines
        assert [ln for ln in lines if ln not in (lines[header], lines[header + 1])][:-1] == [
            ln for ln in before_lines if not ln.startswith(("| Verdict", "|---"))
        ]
        assert lines[-1] == f"| route |  | hr |  | {STORE} |"
        policy = load_relevance_policy(_store(kb))
        assert policy.match_route(tags=["hr"]).store == STORE
        assert policy.resolve(tags=["personal"]) == "never"
        (rec,) = read_audit(_store(kb))
        assert rec["rule"]["store"] == STORE
        assert rec["after"]["rules"][-1] == ["route", None, "hr", None, STORE]
        again = _call(server, "set_capture_rule", **args)
        assert again["ok"] and again["changed"] is False
        assert len(read_audit(_store(kb))) == 1

    def test_stdio_creates_a_five_column_table_when_there_is_no_file(self, kb: Path) -> None:
        _call(_server(kb), "set_capture_rule", verdict="route", tag="hr", store="personal")
        first = _policy_file(kb).read_text().splitlines()[0]
        assert first == "| Verdict | Type | Tag | Subject | Store |"

    def test_http_files_a_proposal_with_the_store_and_approval_applies_it(
        self, kb: Path
    ) -> None:
        _policy_file(kb).write_text(EXISTING)
        original = _policy_file(kb).read_text()
        out = _call(
            _server(kb, transport="http"),
            "set_capture_rule",
            verdict="route",
            tag="hr",
            store=STORE,
        )
        assert out["ok"] and out["mode"] == "proposed" and out["rule"]["store"] == STORE
        assert _policy_file(kb).read_text() == original
        (pending,) = list_pending_proposals(_store(kb))
        proposal = pending["id"]
        assert pending["rule"]["store"] == STORE
        assert pending["rule_key"] == ["route", None, "hr", None, STORE]
        (item,) = [
            d for d in list_pending_decisions(_store(kb)) if d["type"] == "relevance-policy-edit"
        ]
        assert f"route to store {STORE}" in item["summary"]
        write_decision_answer(
            _store(kb),
            decision_id=proposal,
            decision_type="relevance-policy-edit",
            shown_fingerprint=_shown(_store(kb), "relevance-policy-edit", proposal),
            verdict="approve",
        )
        report = apply_decision_answers(_store(kb))
        assert [o.applied for o in report.outcomes] == [True], report.outcomes
        assert load_relevance_policy(_store(kb)).match_route(tags=["hr"]).store == STORE
        (rec,) = read_audit(_store(kb))
        assert rec["rule"]["store"] == STORE
        assert rec["proposal_id"] == proposal

    def test_bad_input_is_rejected_without_writing(self, kb: Path) -> None:
        _policy_file(kb).write_text(EXISTING)
        server = _server(kb)
        for kwargs in (
            {"verdict": "route", "tag": "hr"},
            {"verdict": "never", "tag": "personal", "store": STORE},
            {"verdict": "route", "tag": "hr", "store": "hr"},  # an adapter name
        ):
            out = _call(server, "set_capture_rule", **kwargs)
            assert out["ok"] is False and out["error_code"] == "invalid_rule", kwargs
        assert _policy_file(kb).read_text() == EXISTING
        assert read_audit(_store(kb)) == []
        http = _call(
            _server(kb, transport="http"), "set_capture_rule", verdict="route", tag="hr"
        )
        assert http["error_code"] == "invalid_rule"
        assert list_pending_proposals(_store(kb)) == []


class TestRouteRuleOverStrayCells:
    """Seer review on athenaeum#2959: widening must not turn a stray cell into a Store."""

    STRAY = (
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        "| never | | personal | | old note |\n"
    )

    def test_widening_is_refused_clearly_and_nothing_is_written(self, kb: Path) -> None:
        _policy_file(kb).write_text(self.STRAY)
        assert load_relevance_policy(_store(kb)).resolve(tags=["personal"]) == "never"
        out = _call(_server(kb), "set_capture_rule", verdict="route", tag="hr", store=STORE)
        assert out["ok"] is False and out["error_code"] == "invalid_rule"
        assert "line 3" in out["message"] and "old note" in out["message"]
        assert "must leave Store blank" not in out["message"]
        assert _policy_file(kb).read_text() == self.STRAY
        assert read_audit(_store(kb)) == []

    def test_a_non_route_edit_over_stray_cells_is_unaffected(self, kb: Path) -> None:
        _policy_file(kb).write_text(self.STRAY)
        out = _call(_server(kb), "set_capture_rule", verdict="always", tag="personal/travel")
        assert out["ok"] is True
        assert _policy_file(kb).read_text().startswith(self.STRAY)


class TestEditConflicts:
    """The policy file is replaced under compare-and-swap; a conflict re-plans."""

    def test_a_rule_added_between_read_and_write_survives(
        self, kb: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _policy_file(kb).write_text(EXISTING)
        real_put = _Files.put
        raced: list[int] = []

        def racing_put(self, name, data, **kwargs):
            if not raced:
                raced.append(1)  # the operator adds a rule by hand after our read
                _policy_file(kb).write_text(EXISTING + "| never | | hr | |\n")
            return real_put(self, name, data, **kwargs)

        monkeypatch.setattr(_Files, "put", racing_put)

        result = apply_rule_edit(_store(kb), "always", tag="personal/travel", transport="stdio")

        assert result.changed is True
        policy = load_relevance_policy(_store(kb))
        assert [(r.verdict, r.tag) for r in policy.rules] == [
            ("never", "personal"),
            ("never", "hr"),
            ("always", "personal/travel"),
        ]
        assert [a["kind"] for a in read_audit(_store(kb))] == ["edit"]

    def test_a_policy_that_never_settles_raises_and_audits_nothing(
        self, kb: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _policy_file(kb).write_text(EXISTING)
        real_put = _Files.put
        attempts: list[int] = []

        def racing_put(self, name, data, **kwargs):
            attempts.append(1)
            _policy_file(kb).write_text(_policy_file(kb).read_text() + "\n")
            return real_put(self, name, data, **kwargs)

        monkeypatch.setattr(_Files, "put", racing_put)

        with pytest.raises(ConflictError):
            apply_rule_edit(_store(kb), "always", tag="personal/travel", transport="stdio")

        assert len(attempts) == 5
        assert "personal/travel" not in _policy_file(kb).read_text()
        assert read_audit(_store(kb)) == []


class TestSurfaceRootAsTheWikiSide:
    """Store open at <root>, its ``excluded/`` surface passed as the wiki root (athenaeum#3911).

    Each call, and a write-then-read round trip, touches only that surface: the main
    ``wiki/`` is never read or written in its place.
    """

    @staticmethod
    def _surface(store, tmp_path: Path) -> Path:
        (tmp_path / "excluded").mkdir(exist_ok=True)
        (tmp_path / "wiki").mkdir(exist_ok=True)
        return tmp_path / "excluded"

    def test_ledgers_round_trip_on_the_surface_only(self, store, tmp_path: Path) -> None:
        from athenaeum.relevance_policy_edit import (
            audit_path,
            proposals_path,
            read_proposals_ledger,
            record_override,
        )

        surface = self._surface(store, tmp_path)
        res = storage.Resolved(store, "excluded")
        loc = res.location
        assert audit_path(res.store, location=loc) == surface / "_relevance_policy_audit.jsonl"
        assert (
            proposals_path(res.store, location=loc)
            == surface / "_relevance_policy_edit_proposals.jsonl"
        )

        class _Rule:
            verdict, type, tag, subject = "never", None, "personal", None
            number, line = 1, 3

        class _Drop:
            rule = _Rule()

        for _ in range(2):
            assert record_override(res.store, [_Drop()], transport="stdio", location=loc) == 1
        assert len(read_audit(res.store, location=loc)) == 2
        assert read_proposals_ledger(res.store, location=loc) == []
        assert read_audit(store) == []
        assert not (tmp_path / "wiki" / "_relevance_policy_audit.jsonl").exists()

    def test_policy_edit_round_trips_on_the_surface_only(self, store, tmp_path: Path) -> None:
        surface = self._surface(store, tmp_path)
        res = storage.Resolved(store, "excluded")
        (surface / "_schema").mkdir()
        (surface / "_schema" / "tags.md").write_text(TAGS)
        (surface / "_schema" / "types.md").write_text(TYPES)
        for _ in range(2):
            apply_rule_edit(
                res.store, "never", tag="personal", transport="stdio", location=res.location
            )
        policy = load_relevance_policy(res.store, location=res.location)
        assert policy.present
        assert len(policy.rules) == 1
        assert not load_relevance_policy(store).present
        assert not (tmp_path / "wiki" / "_schema").exists()


def test_a_rule_with_an_unreadable_vocabulary_and_no_policy_file_says_so(kb: Path) -> None:
    (kb / "wiki" / "_schema" / "types.md").write_bytes(b"\xff\xfe")
    assert not _policy_file(kb).exists()
    with pytest.raises(RelevancePolicyError, match="not UTF-8"):
        validate_rule(_store(kb), "drop", "person", None, None)


def test_the_vocabulary_is_read_from_the_wiki_asked_for(kb: Path) -> None:
    schema = kb / "excluded" / "_schema"
    schema.mkdir(parents=True)
    (schema / "types.md").write_text(TYPES.replace("person", "zebra"))
    found, _tags = policy_vocabulary(_store(kb), location="excluded")
    assert "zebra" in found
    assert "zebra" not in policy_vocabulary(_store(kb))[0]
