# SPDX-License-Identifier: Apache-2.0
"""Measurement and reporting CLI writers run under an open store (athenaeum#3851).

Drives the real ``main()`` dispatch of ``subject-population --apply`` (the only
group-G04 entry point whose writes land inside the knowledge root) and asserts none
of its write sites took the unbound branch of ``DirView._access``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from athenaeum.cli import main
from athenaeum.subject_population import SubjectRegistry
from tests.test_cmd_subject_population import _commit_all, _init_git_repo, _page
from tests.unbound_writes import record_unbound_writes


def test_subject_population_apply_writes_run_under_an_open_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The git-history probe also opens the store; take that away so the handler itself
    # must open it.
    import athenaeum._cmd_subject_population as cmd

    monkeypatch.setattr(cmd, "_has_history", lambda root: True)

    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    page = _page(wiki, "a.md", uid="u1", name="Alpha")
    _init_git_repo(knowledge)
    _commit_all(knowledge)
    report = tmp_path / "report.jsonl"
    row = {
        "uid": "u1",
        "name": "Alpha",
        "type": "concept",
        "path": str(page),
        "subject": "subject-000001",
        "reason": "minted",
        "matched_uid": None,
        "confirmer_ran": False,
        "top_k_uids": [],
    }
    report.write_text(json.dumps(row) + "\n", encoding="utf-8")

    with record_unbound_writes() as writes:
        rc = main(
            [
                "subject-population",
                "--path",
                str(knowledge),
                "--from-report",
                str(report),
                "--apply",
            ]
        )
    assert rc == 0
    assert "subject: subject-000001" in page.read_text(encoding="utf-8")  # _rewrite_text ran
    assert SubjectRegistry.load(wiki / "_subject_registry.json").subjects  # save ran
    assert not writes.from_modules("subject_population.py"), writes.describe()
