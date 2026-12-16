# SPDX-License-Identifier: Apache-2.0
"""Versioned raw intake file shapes (athenaeum#3316).

A prose file may declare ``intake_format``; a batch declares ``schema_version``. A
file of either shape declaring a version the engine does not accept is set aside:
left in place, not compiled, not counted as backlog, reported as ``unsupported_format``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import corrections, intake, storage
from athenaeum.intake import discover_raw_files, tier0_passthrough, unsupported_format_key
from athenaeum.librarian import run
from athenaeum.models import parse_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.run_summary_log import default_run_summary_ledger_path, read_run_summary_ledger
from athenaeum.status import status
from athenaeum.storage import load_config
from tests.test_librarian_run_summary import _seed_knowledge_root, _summary_lines


@pytest.fixture
def store_at() -> Iterator[Callable[[Path], Any]]:
    """Open a files-backed store over a root of the test's own (the ``store`` fixture's
    shape, for a test whose tree is not ``tmp_path``; athenaeum#3919)."""
    opened: list[Any] = []
    with storage.acting_as(RequestContext.system("cli")):

        def _open(root: Path) -> Any:
            facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
            opened.append(facade)
            return facade

        yield _open
        for facade in opened:
            close = getattr(facade, "close", None)
            if callable(close):
                close()


CONTRACT_DOC = Path(__file__).parent.parent / "docs" / "extending" / "adapter-contract.md"

PROSE_NAME = "20260806T140211Z-9f3ac1d2.md"
BATCH_NAME = "20260806T140212Z-9f3ac1d3.jsonl"


def _prose(extra: str = "") -> str:
    return (
        "---\nuid: abc12345\ntype: person\nname: Alice Example\n"
        f"custom_field: kept\n{extra}---\n\nAlice Example leads Example Co.\n"
    )


def _batch(**over: Any) -> str:
    env = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "delivery-monitor",
        "batch_id": "batch-1",
        "created_at": "2026-08-06T14:02:11Z",
    }
    env.update(over)
    rec = {
        "record": "correction",
        "target": {"uid": "abc12345"},
        "op": "set",
        "field": "current_title",
        "value": "Director",
        "source": "delivery-monitor",
        "observed_at": "2026-08-06T05:58:40Z",
    }
    return json.dumps(env) + "\n" + json.dumps(rec) + "\n"


def _put(root: Path, name: str, text: str) -> Path:
    path = root / "raw" / "sessions" / name
    path.write_text(text, encoding="utf-8")
    return path


def _run(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    store_at,
    stats: dict[str, Any] | None = None,
) -> int:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
    return run(
        raw_store=store_at(root),
        wiki_store=store_at(root),
        store=store_at(root),
        max_api_calls=100,
        out_run_stats=stats,
    )


def _pages(root: Path) -> list[Path]:
    return sorted((root / "wiki").glob("abc12345-*.md"))


def test_prose_with_and_without_intake_format_1_compile_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    store_at,
) -> None:
    compiled = []
    for label, extra in (("plain", ""), ("declared", "intake_format: 1\n")):
        (tmp_path / label).mkdir()
        root = _seed_knowledge_root(tmp_path / label)
        _put(root, PROSE_NAME, _prose(extra))
        assert _run(root, monkeypatch, store_at) == 0
        (page,) = _pages(root)
        compiled.append((page.name, page.read_text(encoding="utf-8")))
    assert compiled[0] == compiled[1]
    meta, _body = parse_frontmatter(compiled[1][1])
    assert meta["custom_field"] == "kept"


def test_intake_format_never_appears_in_a_compiled_page(
    tmp_path: Path, content_reader,
    store,
) -> None:
    from athenaeum.storage import load_entity_index

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    index = load_entity_index(wiki, reader=content_reader)
    raw = intake.RawFile(
        path=tmp_path / "raw" / PROSE_NAME,
        source="sessions",
        timestamp="20260806T140211Z",
        uuid8="9f3ac1d2",
        _content=_prose("intake_format: 1\n"),
        reader=content_reader,
    )
    assert tier0_passthrough(raw, index, store, ["person"]) is not None
    (page,) = wiki.glob("*.md")
    text = page.read_text(encoding="utf-8")
    assert "intake_format" not in text
    meta, _ = parse_frontmatter(text)
    assert meta["custom_field"] == "kept"
    # The raw file's own frontmatter is not what was edited.
    assert "intake_format: 1" in raw.content


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (PROSE_NAME, _prose("intake_format: 99\n")),
        (BATCH_NAME, _batch(schema_version=99)),
    ],
    ids=["prose", "batch"],
)
def test_unaccepted_version_is_set_aside_and_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    content_reader,
    name: str,
    text: str,
    store_at,
) -> None:
    root = _seed_knowledge_root(tmp_path)
    path = _put(root, name, text)
    before = path.read_bytes()
    set_aside: list[str] = []

    # Discovery: out of the work list; named.
    assert discover_raw_files(store_at(root), load_config(root), reader=content_reader) == []
    discover_raw_files(
        store_at(root), load_config(root), reader=content_reader, unsupported=set_aside
    )
    assert set_aside == [f"sessions/{name}"]
    # Out of the backlog count `status` reports.
    assert status(store_at(root))["raw_pending"] == 0

    caplog.set_level(logging.INFO, logger="athenaeum")
    stats: dict[str, Any] = {}
    assert _run(root, monkeypatch, store_at, stats) == 0

    # Never compiled (a batch is not compiled as prose either), never touched.
    assert _pages(root) == []
    assert path.exists() and path.read_bytes() == before
    # Counted as unsupported_format, with its name, in the summary line and the ledger.
    (line,) = _summary_lines(caplog)
    assert "unsupported_format=1" in line
    assert f"unsupported_format_files=sessions/{name}" in line
    entity = read_run_summary_ledger(default_run_summary_ledger_path())[-1]["phases"]["entity"]
    assert str(entity["unsupported_format"]) == "1"
    assert entity["unsupported_format_files"] == f"sessions/{name}"
    assert stats["unsupported_format_files"] == [f"sessions/{name}"]
    # And again on the next run: nothing removed it.
    caplog.clear()
    assert _run(root, monkeypatch, store_at) == 0
    assert "unsupported_format=1" in _summary_lines(caplog)[0]


def test_a_clean_run_reports_no_unsupported_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    store_at,
) -> None:
    root = _seed_knowledge_root(tmp_path)
    _put(root, PROSE_NAME, _prose())
    caplog.set_level(logging.INFO, logger="athenaeum")
    stats: dict[str, Any] = {}
    assert _run(root, monkeypatch, store_at, stats) == 0
    assert "unsupported_format" not in _summary_lines(caplog)[0]
    assert stats["unsupported_format_files"] == []


def test_a_batch_header_failing_for_another_reason_still_falls_through_to_prose(
    tmp_path: Path, content_reader,
    store_at,
) -> None:
    root = _seed_knowledge_root(tmp_path)
    path = _put(root, BATCH_NAME, _batch(batch_id=""))
    assert unsupported_format_key(path) is None
    files = discover_raw_files(store_at(root), load_config(root), reader=content_reader)
    assert [f.path for f in files] == [path]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_prose(), None),
        (_prose("intake_format: 1\n"), None),
        (_prose("intake_format: 99\n"), "intake_format"),
        (_prose("intake_format: '1'\n"), "intake_format"),
        (_prose("intake_format: true\n"), "intake_format"),
        ("no frontmatter, mentions intake_format: 99\n", None),
        ("---\nuid: x\n---\n\nintake_format: 99 in the body\n", None),
    ],
)
def test_prose_declaration_rule(tmp_path: Path, text: str, expected: str | None) -> None:
    path = tmp_path / PROSE_NAME
    path.write_text(text, encoding="utf-8")
    assert unsupported_format_key(path) == expected


@pytest.mark.parametrize(
    "first_line",
    [
        json.dumps({"schema_version": 99, "event": "login"}),
        json.dumps({"record": "event", "schema_version": 99}),
        json.dumps({"record": "event", "schema_version": 1}),
    ],
)
def test_non_batch_jsonl_with_a_schema_version_key_is_ordinary_intake(
    tmp_path: Path, first_line: str, content_reader,
    store_at,
) -> None:
    root = _seed_knowledge_root(tmp_path)
    path = _put(root, BATCH_NAME, first_line + "\n" + json.dumps({"event": "x"}) + "\n")
    assert unsupported_format_key(path) is None
    unsupported: list[str] = []
    files = discover_raw_files(
        store_at(root), load_config(root), reader=content_reader, unsupported=unsupported
    )
    assert [f.path for f in files] == [path]
    assert unsupported == []


def test_batch_header_with_unknown_version_is_still_unsupported(tmp_path: Path) -> None:
    root = _seed_knowledge_root(tmp_path)
    path = _put(root, BATCH_NAME, _batch(schema_version=99))
    assert unsupported_format_key(path) == "schema_version"


@pytest.mark.parametrize(
    "text",
    [
        "---\n- a\n- intake_format\n---\n\nbody\n",
        "---\njust text intake_format\n---\n\nbody\n",
    ],
)
def test_non_mapping_frontmatter_is_no_declaration(tmp_path: Path, text: str) -> None:
    path = tmp_path / PROSE_NAME
    path.write_text(text, encoding="utf-8")
    assert unsupported_format_key(path) is None


def _doc_table() -> dict[str, dict[str, list[int]]]:
    section = CONTRACT_DOC.read_text(encoding="utf-8").split("## Format versions", 1)[1]
    section = section.split("\n## ", 1)[0]
    rows = [ln for ln in section.splitlines() if ln.startswith("|")]
    header = [c.strip() for c in rows[0].strip("|").split("|")]
    assert header[:4] == ["Shape", "Version key", "Current version", "Accepted versions"]
    table: dict[str, dict[str, list[int]]] = {}
    for row in rows[2:]:
        cells = [c.strip() for c in row.strip("|").split("|")]
        ints = lambda cell: [int(n) for n in re.findall(r"\d+", cell)]  # noqa: E731
        table[cells[0]] = {"current": ints(cells[2]), "accepted": ints(cells[3])}
    return table


def test_doc_table_matches_the_accepted_version_constants() -> None:
    table = _doc_table()
    prose = table["Prose (`.md`)"]
    batch = table["Corrections batch (`.jsonl`)"]
    assert prose["accepted"] == sorted(intake.PROSE_FORMAT_VERSIONS)
    assert batch["accepted"] == sorted(corrections.KNOWN_SCHEMA_VERSIONS)
    assert prose["current"] == [max(intake.PROSE_FORMAT_VERSIONS)]
    assert batch["current"] == [max(corrections.KNOWN_SCHEMA_VERSIONS)]
