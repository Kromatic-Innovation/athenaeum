# SPDX-License-Identifier: Apache-2.0
"""A fold answer drops the pass's entity index only when it wrote, and a
rebuild re-reads only changed pages (athenaeum#4197)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import pending_merges
from athenaeum._cmd_pending import _resolve_fold_question
from athenaeum.answers import IngestAnswersReport, ingest_answers
from athenaeum.models import EntityIndex
from athenaeum.storage import facade_for
from tests.conftest import init_git_repo
from tests.test_fold_question_answers import _fold_block
from tests.test_ingest_answers_pass_4184 import (
    CONFIG,
    CORPUS,
    _block,
    _page,
    _pending,
    _seed,
    _title,
)


class _Reads:
    """Page reads made while the pass's entity index is being built."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.builds: list[list[str]] = []
        real_build = EntityIndex.from_page_records.__func__
        real_read = EntityIndex.read_page_record
        since_build: list[str] = []

        def read(fpath: Path, **kwargs: Any) -> Any:
            if kwargs.get("keys") is not None:  # only an index scan asks for keys
                since_build.append(fpath.name)
            return real_read(fpath, **kwargs)

        def build(cls: Any, store: Any, records: Any, locator: Any, **kw: Any) -> Any:
            records = list(records)
            if len(records) > 1:
                self.builds.append(list(since_build))
                since_build.clear()
            return real_build(cls, store, records, locator, **kw)

        monkeypatch.setattr(EntityIndex, "read_page_record", staticmethod(read))
        monkeypatch.setattr(EntityIndex, "from_page_records", classmethod(build))


def _ingest(root: Path, *blocks: str) -> IngestAnswersReport:
    _pending(root / "wiki", list(blocks))
    store = facade_for(root, CONFIG)
    report = IngestAnswersReport()
    ingest_answers(
        root / "wiki" / "_pending_questions.md",
        store,
        config=CONFIG,
        report=report,
        fold_applier=lambda pq: _resolve_fold_question(pq, store, config=CONFIG),
    )
    return report


def _fold(pair: str, canonical: str, answer: str = "approve") -> str:
    return _fold_block(pair_key=pair, canonical_id=canonical, answer=answer)


_PAIR = ("p1-person-1+p2-person-2", "p1-person-1")


def test_held_fold_answers_leave_the_index_built_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = _seed(tmp_path)
    reads = _Reads(monkeypatch)

    report = _ingest(
        tmp_path,
        _block(0, {"uid": "p0"}),
        _fold("p1-person-1+gone-page", "p1-person-1"),
        _fold("p2-person-2+also-gone", "p2-person-2"),
        _block(3, {"uid": "p3"}),
    )

    assert len(report.closed) == 2  # athenaeum#4242: nothing to fold
    assert _title(wiki, 3) == "VP"
    assert len(reads.builds) == 1


@pytest.mark.parametrize(
    ("code", "counts"),
    [("fold_drops_values", (1, 0)), ("fold_widen_impossible", (0, 1))],
)
def test_a_fold_refused_by_the_merge_path_keeps_the_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str, counts: tuple[int, int]
) -> None:
    wiki = _seed(tmp_path)

    def refuse(*_args: Any, **_kwargs: Any) -> dict:
        return {"ok": False, "error_code": code, "message": "no"}

    monkeypatch.setattr(pending_merges, "resolve_merge", refuse)
    reads = _Reads(monkeypatch)

    report = _ingest(
        tmp_path,
        _block(0, {"uid": "p0"}),
        _fold(*_PAIR),
        _block(3, {"uid": "p3"}),
    )

    assert (report.held, report.folds_refused) == counts
    assert _title(wiki, 3) == "VP"
    assert len(reads.builds) == 1


@pytest.mark.parametrize("fails_part_way", [False, True])
def test_a_fold_that_writes_drops_the_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails_part_way: bool
) -> None:
    wiki = _seed(tmp_path)
    (wiki / "p1-person-1.md").write_text(
        _page("p1", "Person Number1", "aliases:\n- Kept Alias\n"), encoding="utf-8"
    )
    (wiki / "p2-person-2.md").write_text(
        _page("p2", "Person Number2", "aliases:\n- Folded Alias\n"), encoding="utf-8"
    )
    init_git_repo(wiki)
    if fails_part_way:
        real = pending_merges._apply_fold_into_existing

        def apply_then_fail(*args: Any, **kwargs: Any) -> Any:
            real(*args, **kwargs)
            raise OSError("disk went away")

        monkeypatch.setattr(pending_merges, "_apply_fold_into_existing", apply_then_fail)
    reads = _Reads(monkeypatch)

    report = _ingest(
        tmp_path,
        _block(0, {"uid": "p0"}),
        _fold(*_PAIR),
        # Resolves to p1 only once the fold has moved the alias there.
        _block(3, {"type": "person", "name": "Folded Alias"}, value="CTO"),
    )

    assert report.folds_applied == (0 if fails_part_way else 1)
    assert _title(wiki, 1) == "CTO"
    assert len(reads.builds) == 2
    # Only the pages written since the first build are read again: the first
    # correction's and the fold's two.
    assert len(reads.builds[0]) == CORPUS
    assert sorted(reads.builds[1]) == ["p0-person-0.md", "p1-person-1.md", "p2-person-2.md"]


def test_a_rebuild_reads_only_changed_pages_for_the_attribution_context_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person-name and inline-value scan is rebuilt with the index."""
    from athenaeum import pii_attribution

    wiki = _seed(tmp_path)
    scans: list[list[str]] = []
    real_scan = pii_attribution._build_child_c_indexes
    real_read = pii_attribution._read_text_at
    since: list[str] = []

    def read(path: Path) -> Any:
        since.append(path.name)
        return real_read(path)

    def scan(*args: Any) -> Any:
        since.clear()
        built = real_scan(*args)
        scans.append(list(since))
        return built

    monkeypatch.setattr(pii_attribution, "_read_text_at", read)
    monkeypatch.setattr(pii_attribution, "_build_child_c_indexes", scan)

    # The first write adds an alias, so the next block rebuilds both.
    _ingest(
        tmp_path,
        _block(0, {"uid": "p0"}, field="aliases", op="add", value="Another Name"),
        _block(3, {"uid": "p3"}),
    )

    assert _title(wiki, 3) == "VP"
    assert len(scans) == 2
    assert len(scans[0]) == CORPUS
    assert scans[1] == ["p0-person-0.md"]
