# SPDX-License-Identifier: Apache-2.0
"""An erasure-class write with no off-corpus location configured is refused (athenaeum#3526).

Operator ruling on athenaeum#3526: the storage seam refuses; nothing lands in the
ordinary corpus. The seam is :mod:`athenaeum.storage.off_corpus_route`. The per-writer
refusals (answers, decay sweep) are asserted in ``tests/test_erasure_wiring.py``; this
file asserts the seam itself and the compiled-page writer, whose taint cannot be
reached through ``merge_clusters_to_wiki`` while off-corpus is unconfigured (the taint
set is seeded from off-corpus membership), so it is driven through its own entry point.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from athenaeum import merge, storage
from athenaeum.merge import MergedWikiEntry, _route_merged_entry_write
from athenaeum.storage import dir_view


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


_TAINTED = (
    "---\nname: Derived\n---\n## Inference\n**Basis**: [[fact-a]]\n**Confidence**: 0.8\nA claim.\n"
)


def _entry() -> MergedWikiEntry:
    return MergedWikiEntry(
        topic_slug="derived",
        cluster_id="c-1",
        cluster_centroid_score=0.9,
        contradictions_detected=False,
    )


def _config(off_dir: Path) -> dict:
    return {
        "off_corpus": {"enabled": True, "adapter": "off-corpus-test"},
        "storage": {
            "adapters": {
                "off-corpus-test": {
                    "backing_store": "markdown",
                    "surface_root": str(off_dir),
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": True,
                        "merge_eligible": False,
                    },
                }
            },
            "mapping": {},
        },
    }


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_seam_refuses_and_writes_nothing_when_off_corpus_is_unconfigured(tmp_path: Path) -> None:
    kroot = tmp_path / "knowledge"
    (kroot / "wiki").mkdir(parents=True)

    with pytest.raises(storage.ErasureRouteRefused) as raised:
        storage.route_erasure_class_write(None, kroot, "x.md", b"data", subject="a test page")

    assert "a test page" in str(raised.value)
    assert _tree(tmp_path) == []
    # The refusal is the error these paths raised before it had a name.
    assert isinstance(raised.value, storage.OffCorpusConfigError)


def test_seam_writes_to_the_configured_location_not_the_corpus(tmp_path: Path) -> None:
    kroot = tmp_path / "knowledge"
    (kroot / "wiki").mkdir(parents=True)
    off = tmp_path / "off"

    storage.route_erasure_class_write(_config(off), kroot, "answers/x.md", b"data", subject="s")

    assert _tree(tmp_path) == ["off/answers/x.md"]


def test_seam_ledger_append_refuses_when_unconfigured(tmp_path: Path) -> None:
    with pytest.raises(storage.ErasureRouteRefused):
        storage.append_erasure_class_ledger(
            None, tmp_path, "_ledger.jsonl", b"{}\n", subject="the ledger"
        )
    assert _tree(tmp_path) == []


def test_tainted_compiled_page_is_refused_and_nothing_lands_in_the_corpus(
    tmp_path: Path, open_test_store
) -> None:
    kroot = tmp_path / "knowledge"
    wiki = kroot / "wiki"
    wiki.mkdir(parents=True)

    with pytest.raises(storage.ErasureRouteRefused):
        _route_merged_entry_write(
            _entry(),
            _TAINTED,
            store=open_test_store(kroot),
            wiki_view=dir_view(wiki),
            config=None,
            erasure_class_slugs={"fact-a"},
        )

    assert _tree(tmp_path) == [], "refused: nothing was written, to the corpus or anywhere"


def test_untainted_compiled_page_is_written_as_before(tmp_path: Path, open_test_store) -> None:
    kroot = tmp_path / "knowledge"
    wiki = kroot / "wiki"
    wiki.mkdir(parents=True)
    entry = _entry()

    path = _route_merged_entry_write(
        entry,
        "---\nname: Plain\n---\nA plain page.\n",
        store=open_test_store(kroot),
        wiki_view=dir_view(wiki),
        config=None,
        erasure_class_slugs={"fact-a"},
    )

    assert path == wiki / entry.filename
    assert path.read_text(encoding="utf-8").endswith("A plain page.\n")


def test_a_refused_page_does_not_stop_the_merge_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Refused per page: the run goes on, counts the refusal and logs it at error level."""
    root = tmp_path / "knowledge"
    am = root / "raw" / "auto-memory" / "scope"
    am.mkdir(parents=True)
    (am / "a.md").write_text(
        "---\nname: a\ntype: auto-memory\n---\n## Inference\n**Basis**: [[fact-a]]\n"
        "**Confidence**: 0.8\nA derived claim.\n",
        encoding="utf-8",
    )
    (root / "wiki").mkdir()
    (root / "raw" / "_librarian-clusters.jsonl").write_text(
        '{"cluster_id": "c-1", "member_paths": ["scope/a.md"], "centroid_score": 0.9, '
        '"rationale": "t"}\n',
        encoding="utf-8",
    )
    # The unconfigured store has no membership to taint from; force the taint set.
    monkeypatch.setattr(merge, "_off_corpus_erasure_class_slugs", lambda *a, **k: {"fact-a"})

    stats: dict = {}
    with caplog.at_level(logging.ERROR, logger="athenaeum.merge"):
        merge.merge_clusters_to_wiki(_store(root), out_stats=stats)

    assert stats["erasure_refused"] == 1
    assert stats["entries_merged"] == 0, "a refused page is not counted as merged"
    assert sorted((root / "wiki").glob("*.md")) == []
    assert any("erasure-class write refused" in r.message for r in caplog.records)


# --- merge then retire (athenaeum#3994 review) -------------------------------------------


def _seed_derived_cluster(root: Path) -> Path:
    """One auto-memory file whose ``## Inference`` cites ``fact-a``, as a git repo."""
    import subprocess

    am = root / "raw" / "auto-memory" / "scope"
    am.mkdir(parents=True)
    raw = am / "a.md"
    raw.write_text(
        "---\nname: a\ntype: auto-memory\n---\n## Inference\n**Basis**: [[fact-a]]\n"
        "**Confidence**: 0.8\nA derived claim.\n",
        encoding="utf-8",
    )
    (root / "wiki").mkdir()
    (root / "raw" / "_librarian-clusters.jsonl").write_text(
        '{"cluster_id": "c-1", "member_paths": ["scope/a.md"], "centroid_score": 0.9, '
        '"rationale": "t"}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "seed"], check=True)
    return raw


def _merge_then_retire(root: Path, config: dict | None) -> tuple[list, object]:
    from athenaeum.retire import run_retire_pass
    from athenaeum.store_decisions import open_store_scope

    with open_store_scope(root, config):
        entries = merge.merge_clusters_to_wiki(_store(root), config=config)
    with open_store_scope(root, config):
        report = run_retire_pass(
            entries, storage.facade_for(root, config), config=config, live_session_guard=False
        )
    return entries, report


def test_a_refused_page_is_not_retired_into_the_wiki(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    raw = _seed_derived_cluster(root)
    monkeypatch.setattr(merge, "_off_corpus_erasure_class_slugs", lambda *a, **k: {"fact-a"})

    entries, report = _merge_then_retire(root, None)

    assert entries == [], "a refused entry is not returned as written"
    assert report.moved == []  # type: ignore[attr-defined]
    assert sorted((root / "wiki").glob("*.md")) == [], "nothing of the page reached wiki/"
    assert raw.exists(), "the raw file is kept"


def test_an_off_corpus_routed_page_is_not_retired_into_the_wiki(tmp_path: Path) -> None:
    import yaml

    from athenaeum.storage import load_config

    root = tmp_path / "knowledge"
    root.mkdir()
    raw = _seed_derived_cluster(root)
    off = tmp_path / "off"
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config(off)), encoding="utf-8")
    config = load_config(root)
    # Off-corpus already holds the erasure-class page the derived claim cites.
    storage.route_erasure_class_write(
        config, root, "fact-a.md", b"---\nname: fact-a\n---\nx\n", subject="a fixture page"
    )

    entries, report = _merge_then_retire(root, config)

    assert entries == [], "a routed entry is not in the wiki, so it is not returned"
    assert report.moved == []  # type: ignore[attr-defined]
    assert sorted((root / "wiki").glob("*.md")) == []
    assert raw.exists(), "the raw file is kept"
    assert [p.name for p in off.glob("auto-*.md")] != [], "the page itself went off-corpus"


def test_an_untainted_page_is_still_retired_into_the_wiki(tmp_path: Path) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    raw = _seed_derived_cluster(root)

    # Nothing cites an erasure-class page, so nothing is tainted.
    entries, report = _merge_then_retire(root, None)

    assert len(entries) == 1
    assert len(report.moved) == 1  # type: ignore[attr-defined]
    assert not raw.exists(), "the raw file moved into the wiki entry"


# --- refusals are shown where users look, not only in the log (athenaeum#3994 review) ---------


def test_the_run_summary_names_refused_pages_only_when_there_are_some() -> None:
    from athenaeum.librarian import _erasure_refused_field

    assert _erasure_refused_field({"entries_merged": 3}) == {}
    assert _erasure_refused_field({"erasure_refused": 0}) == {}
    assert _erasure_refused_field({"erasure_refused": 2}) == {"erasure_refused": 2}


def test_ingest_answers_prints_the_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    from athenaeum import provider
    from athenaeum._cmd_pending import cmd_ingest_answers

    monkeypatch.setattr(provider, "build_llm_client", lambda config, **kw: None)
    raw_root = tmp_path / "raw"
    raw_root.mkdir()
    (raw_root / "recall-offcorpus:jane-doe").write_text("recall\n", encoding="utf-8")
    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir()
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-06-01] Entity: "Jane Doe" (from recall-offcorpus:jane-doe)\n'
        "- [x] Was Jane's role confirmed?\n"
        "**Conflict type**: principled\n"
        "**Description**: Recalled from an off-corpus record.\n\nConfirmed.\n",
        encoding="utf-8",
    )

    code = cmd_ingest_answers(argparse.Namespace(path=tmp_path))

    out = capsys.readouterr().out
    assert code == 0
    assert "1 answer(s) refused and left pending" in out
