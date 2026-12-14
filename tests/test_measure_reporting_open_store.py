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
from athenaeum.storage import local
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
# owns. They go through the storage layer's off-store writer (``local.export(...)``:
# compare-and-swap, create-only, delete-if-present), not a directory view, so none takes the
# unbound branch of ``DirView._access`` (athenaeum#3922).


def test_measure_shadow_linkage_snapshot_has_no_unbound_write(tmp_path: Path) -> None:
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
    assert not writes, writes.describe()


def test_push_metrics_baseline_snapshot_has_no_unbound_write(tmp_path: Path) -> None:
    from tests.test_push_metrics_cli import _seed_valid_ledger

    cache = tmp_path / "cache"
    _seed_valid_ledger(cache)
    docs = tmp_path / "docs.md"
    with record_unbound_writes() as writes:
        rc = main(["push-metrics", "baseline", "--cache-dir", str(cache), "--docs-path", str(docs)])
    assert rc == 0
    assert "## Push-precision and coverage baseline" in docs.read_text(encoding="utf-8")
    assert not writes, writes.describe()


def test_measure_shadow_parity_has_no_unbound_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scratch workdir's mkdir and member writes (``run_shadow_parity``,
    ``materialise_members``) never take the unbound branch on a full run: the workdir is a
    store root the run opens itself. The operator-named ``--out`` report is written by the
    off-store writer."""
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
    assert not writes, writes.describe()


def test_registry_out_outside_the_root_removes_the_stale_index_off_store(tmp_path: Path) -> None:
    from athenaeum.registry import BODY_EMAIL_INDEX_NAME

    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    out_dir = tmp_path / "elsewhere"
    out_dir.mkdir()
    stale = out_dir / BODY_EMAIL_INDEX_NAME
    stale.write_text("{}", encoding="utf-8")
    with record_unbound_writes() as writes:
        rc = main(["registry", "--path", str(knowledge), "--out", str(out_dir / "registry.json")])
    assert rc == 0
    assert (out_dir / "registry.json").is_file()
    assert not stale.exists()
    assert not writes, writes.describe()


# A target inside an open store keeps going through that store's view; only a target
# outside every store goes to the off-store writer (athenaeum#3922).


@pytest.fixture
def open_root(tmp_path: Path) -> Path:
    from athenaeum import storage
    from tests.storage.facade_support import _store_locations  # noqa: F401

    root = tmp_path / "knowledge"
    storage.open_facade({"storage": {"history": "none"}}, root, create=True)
    return root


def test_rewrite_text_inside_an_open_store_goes_through_the_store(open_root: Path) -> None:
    from athenaeum.measurement_docs import rewrite_text

    docs = open_root / "wiki" / "measurements.md"
    docs.parent.mkdir(parents=True, exist_ok=True)
    assert local.in_store_location(docs.parent)
    with record_unbound_writes() as writes:
        rewrite_text(docs, lambda existing: (existing or "") + "one\n")
        rewrite_text(docs, lambda existing: (existing or "") + "two\n")
    assert docs.read_text(encoding="utf-8") == "one\ntwo\n"
    assert not writes, writes.describe()


def test_write_report_inside_an_open_store_goes_through_the_store(open_root: Path) -> None:
    from athenaeum.shadow_parity import render_report, write_report
    from tests.test_shadow_parity import TestReportShape

    report = TestReportShape()._sample_report()
    out = open_root / "wiki" / "reports"
    assert local.in_store_location(out)
    with record_unbound_writes() as writes:
        first = write_report(report, out_dir=out)
        second = write_report(report, out_dir=out)
    assert first != second and second.name.endswith("-2.md")
    assert first.read_text(encoding="utf-8") == render_report(report)
    assert not writes, writes.describe()
