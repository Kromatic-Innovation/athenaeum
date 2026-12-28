"""The other paths that ledger a page read from disk, with unquoted dates."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum.comparator import page_from_path
from athenaeum.decision_answers import (
    ScopeSameness,
    apply_decision_answers,
    write_decision_answer,
)
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.storage import facade_for
from athenaeum.storage.runlock import RunLock
from athenaeum.verdicts import iter_live_entries
from athenaeum.wiki_dedupe import propose_wiki_page_merges
from tests.test_coordinate_scope_sameness import _scope_client, _seed_same_subject_scope_pending
from tests.test_wiki_dedupe import (
    _BODY_A,
    _BODY_B,
    _content_payload,
    _fake_embed,
    _fake_llm_client,
    _write_page,
)

_DATES = {"valid_from": date(2026, 1, 1), "valid_until": date(2026, 12, 31)}
_LEDGERED = {"valid_from": "2026-01-01", "valid_until": "2026-12-31"}


def _date_pages(*paths: Path) -> None:
    """Give each page the two dates, written unquoted."""
    for path in paths:
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        path.write_text(render_frontmatter(meta | _DATES) + body, encoding="utf-8")
        assert page_from_path(path).meta["valid_from"] == date(2026, 1, 1)


def _ledgered_windows(store: Any) -> list[Any]:
    return [c["valid-time"] for _, e in iter_live_entries(store) for c in e.basis.coords]


def test_wiki_dedupe_ledgers_dated_pages(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _write_page(wiki, "page-a.md", body=_BODY_A)
    _write_page(wiki, "page-b.md", body=_BODY_B)
    _date_pages(wiki / "page-a.md", wiki / "page-b.md")
    store = facade_for(tmp_path)

    with RunLock(tmp_path) as lock:
        propose_wiki_page_merges(
            store,
            list_pending=list_pending_decisions,
            config={},
            threshold=0.8,
            embedding_provider=_fake_embed,
            client=_fake_llm_client(_content_payload("equivalent")),
            lock=lock,
        )

    assert _ledgered_windows(store) == [_LEDGERED, _LEDGERED]


@pytest.mark.parametrize(
    "subjects",
    [("alice", "alice"), ("alice", "bob")],
    ids=["scope-item-ledger", "recompare"],
)
def test_a_coordinate_answer_ledgers_dated_pages(
    tmp_path: Path, subjects: tuple[str, str]
) -> None:
    """Same subject reaches ``ledger_outcome``; different subjects reach
    ``record_comparison``."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    store = facade_for(tmp_path)
    with RunLock(tmp_path) as lock:
        path_a, path_b, id_a, id_b, pair_key, pq = _seed_same_subject_scope_pending(
            wiki, scope_a="release tooling", scope_b="the release tools"
        )
        _date_pages(path_a, path_b)
        answer = {
            "answers": [
                {
                    "pair": pair_key,
                    "dimensions": {"subject": {id_a: subjects[0], id_b: subjects[1]}},
                }
            ]
        }
        write_decision_answer(
            store,
            decision_id=pq.id,
            decision_type="coordinate",
            verdict=json.dumps(answer),
        )
        report = apply_decision_answers(
            store, lock=lock, client=_scope_client(ScopeSameness.UNCLEAR)
        )

    assert report.applied == 1
    assert _ledgered_windows(store) == [_LEDGERED, _LEDGERED]
