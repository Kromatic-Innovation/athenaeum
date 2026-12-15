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

import pytest

from athenaeum import merge, storage
from athenaeum.merge import MergedWikiEntry, _route_merged_entry_write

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


def test_tainted_compiled_page_is_refused_and_nothing_lands_in_the_corpus(tmp_path: Path) -> None:
    kroot = tmp_path / "knowledge"
    wiki = kroot / "wiki"
    wiki.mkdir(parents=True)

    with pytest.raises(storage.ErasureRouteRefused):
        _route_merged_entry_write(
            _entry(),
            _TAINTED,
            store=kroot,
            wiki_root=wiki,
            config=None,
            erasure_class_slugs={"fact-a"},
        )

    assert _tree(tmp_path) == [], "refused: nothing was written, to the corpus or anywhere"


def test_untainted_compiled_page_is_written_as_before(tmp_path: Path) -> None:
    kroot = tmp_path / "knowledge"
    wiki = kroot / "wiki"
    wiki.mkdir(parents=True)
    entry = _entry()

    path = _route_merged_entry_write(
        entry,
        "---\nname: Plain\n---\nA plain page.\n",
        store=kroot,
        wiki_root=wiki,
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
        merge.merge_clusters_to_wiki(root, out_stats=stats)

    assert stats["erasure_refused"] == 1
    assert sorted((root / "wiki").glob("*.md")) == []
    assert any("erasure-class write refused" in r.message for r in caplog.records)
