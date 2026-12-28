# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3854: the decisions, merges and pending CLI answer paths run under an open store.

One test per entry point: ``ingest-answers`` (both the re-ingest and the new-note
write), ``decisions answer``, ``decisions scan-retractions``, ``decisions
challenge-coordinate`` and ``decisions unfold`` (a supersession and a fold). Each
drives the real handler on a fresh knowledge root inside ``record_unbound_writes``,
asserts the write happened, and asserts no write site of the group's modules took
the unbound branch.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.cli import main
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext
from tests import unbound_writes
from tests.test_auto_supersession_wiring import ON, _apply, _setup
from tests.test_classification_failed_reingest_2705 import _held_block
from tests.test_decision_answers import _write_question_block
from tests.unbound_writes import record_unbound_writes

_GROUP = (
    "answer_ingest.py",
    "answers.py",
    "decision_answers.py",
    "retraction_cascade.py",
    "supersession.py",
    "unfold.py",
    "verdicts.py",
)


@pytest.fixture(autouse=True)
def _watch_append(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorder watches put/delete/erase; this group also appends."""
    monkeypatch.setattr(unbound_writes, "WRITE_OPS", unbound_writes.WRITE_OPS | {"append"})


@contextlib.contextmanager
def _seed_store(root: Path) -> Iterator[Any]:
    """A store over *root* for seeding and reading fixtures (athenaeum#3919).

    Closed before the command under test runs: that command must open its own store, and
    a seeding store left open would bind its writes for it and hide a missing open.
    """
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


def _assert_bound(writes: Any) -> None:
    assert not writes.from_modules(*_GROUP), writes.describe()


def test_ingest_answers_reingest_writes_bound(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (tmp_path / "raw").mkdir()
    (wiki / "_pending_questions.md").write_text(
        "# Pending Questions\n\n" + _held_block(observation=True), encoding="utf-8"
    )
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    assert list((tmp_path / "raw" / "question-answers").glob("*.md"))
    _assert_bound(writes)


def test_ingest_answers_new_note_writes_bound(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    raw = tmp_path / "raw"
    wiki.mkdir()
    (raw / "sessions").mkdir(parents=True)
    (raw / "sessions" / "test.md").write_text("Acme Corp notes.\n", encoding="utf-8")
    (wiki / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-04-20] Entity: "Acme Corp" (from sessions/test.md)\n'
        "- [x] Question about Acme?\n"
        "**Conflict type**: principled\n"
        "**Description**: Conflicting Series info.\n"
        "\nSeries B, closed March 2026.\n",
        encoding="utf-8",
    )
    with record_unbound_writes() as writes:
        assert main(["ingest-answers", "--path", str(tmp_path)]) == 0
    assert list((raw / "answers").glob("*.md"))
    _assert_bound(writes)


def test_decisions_answer_writes_bound(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    (tmp_path / "raw").mkdir()
    qid = _write_question_block(tmp_path / "wiki" / "_pending_questions.md")
    argv = [
        "decisions", "answer", "--path", str(tmp_path), "--id", qid, "--type", "question",
        "--answer", json.dumps({"verdict": "Series B."}), "--json",
    ]  # fmt: skip
    with record_unbound_writes() as writes:
        assert main(argv) == 0
    assert list((tmp_path / "raw" / "answers").glob("*"))
    assert "- [x]" in (tmp_path / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    _assert_bound(writes)


def test_scan_retractions_ledger_append_bound(tmp_path: Path) -> None:
    from athenaeum.merge_provenance import record_merge_provenance
    from athenaeum.pii import append_supersession, contacts_surface_root
    from athenaeum.storage import load_config

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    record_merge_provenance(
        wiki,
        merge_id="m1",
        write_kind="create-merged",
        canonical_slug="topic",
        source_paths=["obs-1"],
    )
    with _seed_store(tmp_path) as seed:
        contacts_root = contacts_surface_root(seed, load_config(tmp_path))
    append_supersession(
        contacts_root,
        retracts="obs-1",
        reason="bad source",
        at="2026-07-24T00:00:00Z",
    )
    with record_unbound_writes() as writes:
        assert main(["decisions", "scan-retractions", "--path", str(tmp_path)]) == 0
    assert list(wiki.rglob("*retraction*")), "the cascade ledger was not written"
    _assert_bound(writes)


def test_challenge_coordinate_marks_stale_bound(tmp_path: Path) -> None:
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry, iter_live_entries

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with _seed_store(tmp_path) as seed, RunLock(tmp_path) as lock:
        entry = build_verdict_entry(
            "page-a",
            "page-b",
            "distinct",
            basis=Basis(coord_origins={"subject": "answer-1"}),
            decided_by="comparator",
        )
        append_verdict(seed, entry, lock=lock)
    with record_unbound_writes() as writes:
        argv = ["decisions", "challenge-coordinate", "answer-1", "--path", str(tmp_path)]
        assert main(argv) == 1  # the answer has no record: its values were not restored
    with _seed_store(tmp_path) as seed:
        assert [e.stale for _, e in iter_live_entries(seed)] == [True]
    _assert_bound(writes)


def test_unfold_apply_unsupersede_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    wiki, old_path, page_old, page_new = _setup(tmp_path, monkeypatch)
    with _seed_store(tmp_path) as seed:
        _apply(seed, old_path, page_old, page_new, ON)
    with record_unbound_writes() as writes:
        assert main(["decisions", "unfold", "old", "--apply", "--path", str(tmp_path)]) == 0
    meta, _ = parse_frontmatter(old_path.read_text(encoding="utf-8"))
    assert "superseded_by" not in meta
    _assert_bound(writes)


def test_unfold_apply_restore_fold_bound(tmp_path: Path) -> None:
    from athenaeum.content_hashing import content_hash
    from athenaeum.models import is_tombstone
    from tests.test_unfold import _base_record, _write_fold_record, _write_live, _write_tombstone

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical, source = wiki / "canonical.md", wiki / "source.md"
    _write_live(canonical, name="Canonical", body="canonical body\n")
    _write_tombstone(source, name="Source", folded_into="canonical")
    linking = wiki / "linking.md"
    _write_live(linking, name="Linking", body="See [[canonical]] for more.\n")
    _write_fold_record(
        wiki,
        _base_record(
            folded_sources=["source.md"],
            aliases_added=[],
            links_rewritten=[{"from_slug": "source", "path": "linking.md", "to_slug": "canonical"}],
            canonical_content_hash=content_hash(canonical.read_text(encoding="utf-8")),
            coordinates_widened={},
        ),
    )
    with record_unbound_writes() as writes:
        assert main(["decisions", "unfold", "source", "--apply", "--path", str(tmp_path)]) == 0
    meta, _ = parse_frontmatter(source.read_text(encoding="utf-8"))
    assert not is_tombstone(meta)
    assert "[[source]]" in linking.read_text(encoding="utf-8")  # unfold._rewrite_page ran
    _assert_bound(writes)
