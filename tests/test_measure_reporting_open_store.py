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


# The writes below go to an operator-named path (``--docs-path`` / ``--out``) that no store
# owns, so no open store can bind them. They cannot move off a directory view without
# losing a tested guarantee (the compare-and-swap in ``measurement_docs.rewrite_text``,
# the create-only put in ``shadow_parity.write_report``): the tests pin what is unbound
# today, so a later change that binds or moves them shows up here.


def _sites(writes: object) -> set[tuple[str, str]]:
    return {w.site for w in writes.writes if w.site}  # type: ignore[attr-defined]


def test_measure_shadow_linkage_snapshot_is_the_only_unbound_write(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    (knowledge / "wiki" / "a.md").write_text(
        "---\nname: a\ntype: concept\n---\nhello world alpha\n", encoding="utf-8"
    )
    docs = tmp_path / "docs" / "measurements.md"
    with record_unbound_writes() as writes:
        rc = main(["measure", "shadow-linkage", "--path", str(knowledge), "--docs-path", str(docs)])
    assert rc == 0
    assert docs.read_text(encoding="utf-8").startswith("# Memory model measurements")
    assert _sites(writes) == {("measurement_docs.py", "rewrite_text")}, writes.describe()


def test_push_metrics_baseline_snapshot_is_the_only_unbound_write(tmp_path: Path) -> None:
    from tests.test_push_metrics_cli import _seed_valid_ledger

    cache = tmp_path / "cache"
    _seed_valid_ledger(cache)
    docs = tmp_path / "docs.md"
    with record_unbound_writes() as writes:
        rc = main(["push-metrics", "baseline", "--cache-dir", str(cache), "--docs-path", str(docs)])
    assert rc == 0
    assert "## Push-precision and coverage baseline" in docs.read_text(encoding="utf-8")
    assert _sites(writes) == {("measurement_docs.py", "rewrite_text")}, writes.describe()


def test_measure_shadow_parity_only_the_report_is_unbound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scratch workdir's mkdir and member writes (``run_shadow_parity``,
    ``materialise_members``) never take the unbound branch on a full run: the workdir is a
    store root the run opens itself. Only the operator-named ``--out`` report does."""
    from tests.test_shadow_parity import EVAL_DATA_ROOT, _detector_payload, _uniform_client

    monkeypatch.setattr(
        "athenaeum.provider.build_llm_client",
        lambda *_a, **_k: _uniform_client(_detector_payload(detected=False)),
    )
    out = tmp_path / "out"
    cases = EVAL_DATA_ROOT / "detector" / "cases.yaml"
    with record_unbound_writes() as writes:
        main(["measure", "shadow-parity", "--cases", str(cases), "--out", str(out), "--json"])
    reports = sorted(out.glob("shadow-parity-*.md"))
    assert len(reports) == 1 and reports[0].read_text(encoding="utf-8")
    assert _sites(writes) == {("shadow_parity.py", "write_report")}, writes.describe()
