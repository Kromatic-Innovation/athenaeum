# SPDX-License-Identifier: Apache-2.0
"""A held approve stays visible in the decision queue (athenaeum#4195)."""
# ruff: noqa: F811 - an imported pytest fixture, taken as a parameter


from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum import storage
from athenaeum.answers import parse_pending_questions, resolve_by_id
from athenaeum.cli import main
from athenaeum.comparator import CompareOutcome
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import list_pending_decisions, list_pending_decisions_page
from tests.test_comparator_question_answers import _pair, _pending, _raise, kb  # noqa: F401


def _held_approve(kb: Path, capsys: pytest.CaptureFixture[str]) -> tuple[Path, str]:
    """A fold question whose approve cannot be carried out: one page is gone."""
    a, b = _pair(kb)
    _raise(kb, a, b, CompareOutcome(verdict="duplicate"))
    [pq] = parse_pending_questions(_pending(kb))
    assert resolve_by_id(_pending(kb), pq.id, "approve")["ok"]
    b.rename(b.parent / "gone.md")  # still named, so not gone (athenaeum#4242)
    _ingest(kb, capsys)
    return b, pq.id


def _ingest(kb: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ingest-answers", "--path", str(kb)]) == 0
    capsys.readouterr()


def _listed(kb: Path, capsys: pytest.CaptureFixture[str]) -> list[dict]:
    assert main(["decisions", "list", "--json", "--path", str(kb)]) == 0
    return json.loads(capsys.readouterr().out)


def test_a_held_approve_is_listed_as_held_with_its_reason(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, decision_id = _held_approve(kb, capsys)

    [item] = _listed(kb, capsys)

    assert item["id"] == decision_id
    assert item["state"] == "held"
    assert item["answerable"] is False
    assert "not found" in item["hold_reason"]
    assert "Next:" in item["hold_reason"]
    assert main(["decisions", "list", "--path", str(kb)]) == 0
    text = capsys.readouterr().out
    assert "held:" in text and "not found" in text
    store = storage.facade_for(kb)
    assert [d["state"] for d in list_pending_decisions_page(store)["items"]] == ["held"]


def test_the_digest_counts_it_as_held_and_does_not_offer_it(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _held_approve(kb, capsys)

    digest = queue_digest(storage.facade_for(kb))

    assert digest["held_total"] == 1
    assert digest["pending_total"] == 0
    assert digest["actionable_now"] == []


def test_it_is_not_counted_or_offered_as_pending_work(
    kb: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _held_approve(kb, capsys)

    assert list_pending_decisions(storage.facade_for(kb)) == []
    assert main(["decisions", "count", "--json", "--path", str(kb)]) == 0
    assert json.loads(capsys.readouterr().out)["count"] == 0
    assert main(["decisions", "next", "--json", "--path", str(kb)]) == 0
    assert json.loads(capsys.readouterr().out) == {"id": None, "type": None, "held": 1}


@pytest.mark.parametrize("way_out", ["applied", "rejected", "waived"])
def test_it_leaves_the_list_once_applied_rejected_or_waived(
    kb: Path, capsys: pytest.CaptureFixture[str], way_out: str
) -> None:
    import subprocess

    missing, _ = _held_approve(kb, capsys)
    (missing.parent / "gone.md").rename(missing)
    pending = _pending(kb)
    text = pending.read_text(encoding="utf-8")
    if way_out == "applied":
        subprocess.run(["git", "init", "-q", str(kb)], check=True)
        for key, value in (("user.email", "t@example.com"), ("user.name", "t")):
            subprocess.run(["git", "-C", str(kb), "config", key, value], check=True)
        subprocess.run(["git", "-C", str(kb), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(kb), "commit", "-qm", "seed"], check=True)
    elif way_out == "rejected":
        pending.write_text(text.replace("\napprove\n", "\nreject\n"), encoding="utf-8")
    else:
        pending.write_text(
            text.replace("**Write-back**: held", "**Write-back**: waived"), encoding="utf-8"
        )

    _ingest(kb, capsys)

    assert _listed(kb, capsys) == []
    assert queue_digest(storage.facade_for(kb))["held_total"] == 0
    assert parse_pending_questions(pending) == []
