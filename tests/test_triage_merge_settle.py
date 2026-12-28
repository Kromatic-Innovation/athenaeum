# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: F811 - the fixtures are those of test_triage_agreement
"""An agent's approval of a merge is not a person's, and triage may approve small merges
without a person where that was measured (athenaeum#4362).

Invented pages, a fake model client and an invented agreement ledger. The queue, the page
reader, the answer files, the applier and the commands are the real ones.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.decision_answers import write_decision_answer
from athenaeum.merge_provenance import read_merge_provenance
from athenaeum.models import is_tombstone, parse_frontmatter
from athenaeum.pending_merges import parse_pending_merges
from tests.conftest import init_git_repo
from tests.test_triage_agreement import client, isolated, live, root  # noqa: F401
from tests.test_triage_auto_settle import ingest
from tests.test_triage_evidence import item_of, merge, page_id, path_of, write

AGENT = {"id": "invented-agent", "kind": "agent"}
UNKNOWN = {"id": "somebody"}
PERSON = {"id": "robin", "kind": "human"}


def proposal(root: Path) -> Any:
    [found] = parse_pending_merges(root / "wiki" / "_pending_merges.md")
    return found


def folded(path: Path) -> bool:
    return is_tombstone(parse_frontmatter(path.read_text("utf-8"))[0])


# -- Who approved it ----


def approve_as(
    root: Path, live: Any, answerer: dict[str, str] | None, extra: str = ""
) -> tuple[list[Path], Any]:
    """Queue a fold of beta into alpha, answer it as *answerer*, and apply the answer."""
    pages = [
        write(root, "alpha", extra and f"{extra}: one\n"),
        write(root, "beta", extra and f"{extra}: two\n"),
    ]
    merge(
        root,
        live,
        merge_target_name=page_id("alpha"),
        sources=[str(p) for p in pages],
        write_kind="fold-into-existing",
        draft_merged_body=pages[0].read_text("utf-8"),
    )
    init_git_repo(root / "wiki")
    write_decision_answer(
        live,
        decision_id=item_of(live, "merge")["id"],
        decision_type="merge",
        verdict="approve",
        **({"answerer": answerer} if answerer else {}),
    )
    [outcome] = ingest(live).outcomes
    return pages, outcome


@pytest.mark.parametrize("answerer", [AGENT, UNKNOWN])
def test_a_fold_only_a_person_may_widen_is_refused_to_anybody_else(
    root: Path, live: Any, answerer: dict[str, str]
) -> None:
    pages, outcome = approve_as(root, live, answerer, "subject")
    assert (outcome.applied, outcome.error_code) == (False, "fold_narrows_coordinate")
    assert not any(folded(p) for p in pages)
    assert not proposal(root).resolved
    assert read_merge_provenance(root / "wiki") == []


@pytest.mark.parametrize("answerer", [AGENT, UNKNOWN])
def test_the_record_says_that_no_person_approved_it(
    root: Path, live: Any, answerer: dict[str, str]
) -> None:
    pages, outcome = approve_as(root, live, answerer)
    assert outcome.applied, outcome
    assert folded(pages[1]) and proposal(root).auto_applied
    [record] = read_merge_provenance(root / "wiki")
    assert record["auto_applied"] is True


@pytest.mark.parametrize("answerer", [PERSON, None])
def test_a_persons_approval_is_what_it_was(
    root: Path, live: Any, answerer: dict[str, str] | None
) -> None:
    pages, outcome = approve_as(root, live, answerer, "subject")
    assert outcome.applied, outcome
    assert folded(pages[1]) and not proposal(root).auto_applied
    [record] = read_merge_provenance(root / "wiki")
    assert record["auto_applied"] is False
    assert parse_frontmatter(path_of(root, "alpha").read_text("utf-8"))[0]["subject"] == "one"
