# SPDX-License-Identifier: Apache-2.0
"""A queue file that cannot be read stops what needs the queue, and nothing else
(athenaeum#4534)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import batch_state, claude_code_adapter, embedding, librarian, queue_file, retire
from athenaeum.answers import parse_pending_questions, parse_pending_questions_text
from athenaeum.batch import process_batch_run
from athenaeum.cli import main
from athenaeum.decision_answers import apply_decision_answers
from athenaeum.intake import discover_raw_files
from athenaeum.librarian import run
from athenaeum.mcp_server import create_server
from athenaeum.models import TokenUsage
from athenaeum.pending_merges import ingest_resolved_merges
from athenaeum.queue_file import QueueUnreadable
from athenaeum.stricter_note import NotPlacedError
from tests import test_stricter_note as stricter
from tests.store_support import wiki_index
from tests.test_batch_mode import (
    DEFAULT_CLASSIFY_MODEL as CLASSIFY,
)
from tests.test_batch_mode import (
    FALLBACK_ACCESS,
    FALLBACK_TAGS,
    FALLBACK_TYPES,
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _scripted_responder,
    _seed_root,
    _store_over,
)
from tests.test_serve_transport import _free_port, _wait_until_listening

BOTH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
QUESTIONS = "_pending_questions.md"
QUEUE_FILES = [
    QUESTIONS,
    "_pending_questions_archive.md",
    "_pending_merges.md",
    "_pending_merges_archive.md",
]
SENTINEL = "QUARTZHERON"

_QUESTION = f"""# Pending Questions

## [2026-05-01] Entity: "Okonvar Press" (from sessions/okonvar.md)
- [x] Is the press still open?

**Conflict type**: principled
**Description**: Two notes disagree about {SENTINEL}.

It is closed, says @@.

---

## [2026-05-02] Entity: "Brackenfold" (from sessions/bracken.md)
- [ ] Who runs it?

**Conflict type**: ambiguous
**Description**: Nobody said.
"""
_PAGE = "- Release branches are cut weekly."
_ESCALATE = (
    "ESCALATE: The cadence is disputed.\nPAGE_QUOTE: Release branches are cut weekly.\n"
    "NEW_QUOTE: Release branches are never cut."
)

#: How a file is damaged, and the line the message names.
DAMAGE: dict[str, tuple[bytes, int | None]] = {
    "byte-in-an-answer": (_QUESTION.encode().replace(b"@@", b"\xff"), 9),
    "utf-16": (_QUESTION.encode("utf-16"), 1),
    "utf-16-without-mark": (_QUESTION.encode("utf-16-le"), 1),
    "only-nul-bytes": (b"\0" * 64, 1),
    "no-permission": (_QUESTION.encode(), None),
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)


def _root(tmp_path: Path) -> Path:
    """A store with a note that asks a question and gives text to a second page, and a
    note that asks nothing."""
    root = _seed_root(
        tmp_path,
        "k",
        [
            "Acme Corp and Vexford Mill met. Release branches are never cut.\n",
            "WidgetAlpha is a thing.\n",
        ],
        with_acme=True,
    )
    (root / "wiki" / "vexf1234-vexford-mill.md").write_text(
        "---\nuid: vexf1234\ntype: company\nname: Vexford Mill\naccess: internal\n---\n\n"
        f"# Vexford Mill\n\n{_PAGE}\n"
    )
    return root


def _damage(root: Path, name: str, how: str) -> bytes:
    data = DAMAGE[how][0]
    path = root / "wiki" / name
    path.write_bytes(data)
    if how == "no-permission":
        if os.geteuid() == 0:
            pytest.skip("root reads every file")
        path.chmod(0)
    return data


def _bytes(path: Path) -> bytes:
    path.chmod(0o644)
    return path.read_bytes()


def _compile(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, **kwargs: Any) -> Any:
    """Run a compile: ``(exit code, what the model was asked)``."""
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        asked.append(user)
        if "## Existing page content" in user and _PAGE in user:
            return _ESCALATE
        return _scripted_responder(params)

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    return run(_store_over(root), batch_mode=batch, **kwargs), asked


def _raw(root: Path) -> list[str]:
    return [p.read_text() for p in sorted((root / "raw").rglob("*.md"))]


def _pages(root: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in (root / "wiki").glob("[!_]*.md")}


@BOTH
def test_the_question_is_asked_when_the_queue_can_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path)
    (root / "wiki" / QUESTIONS).write_text(_QUESTION)

    code, _ = _compile(root, monkeypatch, batch)

    assert code == 0
    assert "vexford mill" in [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]
    assert not _raw(root)


@BOTH
@pytest.mark.parametrize(
    "name,how",
    [(QUESTIONS, how) for how in DAMAGE] + [(n, "byte-in-an-answer") for n in QUEUE_FILES[1:]],
)
def test_a_run_goes_on_without_the_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    name: str,
    how: str,
) -> None:
    root = _root(tmp_path)
    before = _pages(root)
    data = _damage(root, name, how)
    others = {n: (root / "wiki" / n) for n in QUEUE_FILES if n != name}

    code, _ = _compile(root, monkeypatch, batch)

    assert code == 1
    line = DAMAGE[how][1]
    assert name in caplog.text
    if line is not None:
        assert f"line {line}" in caplog.text
    assert SENTINEL not in caplog.text
    assert "Traceback" not in caplog.text
    after = _pages(root)
    assert any("widgetalpha" in page.lower() for page in after)  # the plain note compiled
    assert {n: after[n] for n in before} == before  # nothing of the waiting note was written
    [waiting] = _raw(root)
    assert "Vexford Mill" in waiting
    assert _bytes(root / "wiki" / name) == data
    assert not [n for n, p in others.items() if p.exists()]


@BOTH
def test_the_waiting_note_costs_nothing_and_is_asked_about_after_the_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path)
    data = _damage(root, QUESTIONS, "byte-in-an-answer")
    _compile(root, monkeypatch, batch)

    code, asked = _compile(root, monkeypatch, batch)

    assert (code, asked) == (1, [])
    assert len(_raw(root)) == 1
    ledger = json.loads((root / "wiki" / "_stuck_files.json").read_text())
    assert "QueueUnreadable" in json.dumps(ledger)

    (root / "wiki" / QUESTIONS).write_bytes(data.replace(b"\xff", b"Ada"))
    code, _ = _compile(root, monkeypatch, batch)

    assert code == 0
    assert not _raw(root)
    entities = [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]
    assert entities == ["Okonvar Press", "Brackenfold", "vexford mill"]
    assert _pages(root)["acme1234-acme-corp.md"].count("Merged note from") == 1


@BOTH
def test_an_empty_queue_file_is_an_empty_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path)
    (root / "wiki" / QUESTIONS).write_bytes(b"")

    code, _ = _compile(root, monkeypatch, batch)

    assert code == 0
    assert [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)] == [
        "vexford mill"
    ]


_FIELD = {"shape": "scalar", "writers": ["vendor"]}
CORRECTIONS = {
    "librarian": {"corrections": {"fields": {"current_title": _FIELD, "city": _FIELD}}}
}


def _correction(uid: str, field: str, value: str) -> str:
    return json.dumps(
        {
            "record": "correction",
            "target": {"uid": uid},
            "op": "set",
            "field": field,
            "value": value,
            "source": "api:enrichment-vendor",
            "observed_at": "2026-08-06T05:58:40Z",
        }
    )


@BOTH
def test_a_correction_with_a_question_is_carried_over_and_the_rest_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _seed_root(tmp_path, "k", [])
    (root / "athenaeum.yaml").write_text(json.dumps(CORRECTIONS))
    page = root / "wiki" / "person-a.md"
    page.write_text(
        "---\nuid: person-a\ntype: person\nname: Ada Okonvar\ncurrent_title: CTO\n"
        "field_sources:\n  current_title: 'api:apollo'\n---\n\nBody.\n"
    )
    other = root / "wiki" / "person-b.md"
    other.write_text("---\nuid: person-b\ntype: person\nname: Bo Brackenfold\n---\n\nBody.\n")
    batch_file = root / "raw" / "vendor" / "20260806T030000Z-1a2b3c4d.jsonl"
    batch_file.parent.mkdir(parents=True)
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "vendor",
        "batch_id": batch_file.stem,
        "created_at": "2026-08-06T03:00:00Z",
    }
    rows = [json.dumps(envelope), _correction("person-a", "current_title", "CEO")]
    rows.append(_correction("person-b", "city", "Ulm"))
    batch_file.write_text("\n".join(rows) + "\n")
    data = _damage(root, QUESTIONS, "byte-in-an-answer")

    code, _ = _compile(root, monkeypatch, batch)

    assert code == 1
    assert batch_file.exists()
    assert "city: Ulm" in other.read_text()
    assert _bytes(root / "wiki" / QUESTIONS) == data

    (root / "wiki" / QUESTIONS).write_bytes(data.replace(b"\xff", b"Ada"))
    code, _ = _compile(root, monkeypatch, batch)

    assert code == 0
    asked = parse_pending_questions(root / "wiki" / QUESTIONS)
    assert [q.conflict_type for q in asked].count("field-correction") == 1
    assert not batch_file.exists()


@pytest.mark.parametrize("kwargs", [{"merge_only": True}, {"cluster_only": True}])
def test_a_run_of_one_part_says_so_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, bool]
) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")

    assert _compile(root, monkeypatch, False, **kwargs)[0] == 1


def _queue(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in (root / "wiki").glob("_pending*")}


@pytest.mark.parametrize("name", QUEUE_FILES)
@pytest.mark.parametrize(
    "command",
    [["decisions", "list"], ["ingest-answers"], ["decisions", "revalidate", "--apply"], ["doctor"]],
    ids=" ".join,
)
def test_a_command_names_the_file_and_the_line_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: list[str], name: str
) -> None:
    root = _root(tmp_path)
    (root / "wiki" / QUESTIONS).write_text(_QUESTION)
    _damage(root, name, "byte-in-an-answer")
    before = _queue(root)

    code = main([*command, "--path", str(root)])

    said = capsys.readouterr()
    assert code != 0
    assert f"{name}, line 9, cannot be read" in said.out + said.err
    assert SENTINEL not in said.out + said.err
    assert _queue(root) == before
    assert not (root / "raw" / "answers").exists()


@pytest.mark.parametrize("name", QUEUE_FILES)
def test_a_resolved_merge_stays_while_a_queue_file_cannot_be_read(
    tmp_path: Path, name: str
) -> None:
    root = _root(tmp_path)
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        '# Pending Merges\n\n## [2026-05-01] Merge: "acme"\n- [x] Approve?\n\n'
        "**Sources**:\n- wiki/acme1234-acme-corp.md\n- wiki/vexf1234-vexford-mill.md\n"
        "**Rationale**: same\n**Decision**: reject\n"
    )
    _damage(root, name, "byte-in-an-answer")
    before = _queue(root)

    with pytest.raises(QueueUnreadable):
        ingest_resolved_merges(merges, store=_store_over(root))

    assert _queue(root) == before


@pytest.mark.parametrize("name", QUEUE_FILES)
def test_a_scheduled_tick_applies_no_answer_and_still_compiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    root = _root(tmp_path)
    (root / "wiki" / QUESTIONS).write_text(_QUESTION)
    _damage(root, name, "byte-in-an-answer")
    before = _queue(root)
    client = _FakeClient(_scripted_responder)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)

    code = main(["ingest", "--path", str(root), "--cache-dir", str(tmp_path / "cache")])

    assert code == 1
    assert f"no answer is applied: wiki/{name}, line 9" in caplog.text
    assert any("widgetalpha" in page.lower() for page in _pages(root))
    assert _queue(root) == before
    assert not (root / "raw" / "answers").exists()


def test_nothing_is_retired_while_what_a_question_holds_back_is_not_known(tmp_path: Path) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")

    with pytest.raises(QueueUnreadable):
        retire._unresolved_pending_text(_store_over(root))


def test_a_nul_in_a_note_does_not_close_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    note = next((root / "raw" / "sessions").glob("*0T*.md"))
    note.write_text("Acme Corp and Vexford Mill met\0. Release branches are never cut.\n")

    code, _ = _compile(root, monkeypatch, False)

    assert code == 0
    assert "vexford mill" in [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]


def test_a_remote_caller_gets_neither_the_path_nor_the_text(tmp_path: Path) -> None:
    fastmcp = pytest.importorskip("fastmcp")
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    before = _queue(root)
    port = _free_port()
    serve = ["serve", "--path", str(root), "--transport", "http", "--port", str(port)]
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; from athenaeum.cli import main; main(sys.argv[1:])"]
        + [*serve, "--host", "127.0.0.1"],
        env={**os.environ, "ATHENAEUM_CACHE_DIR": str(tmp_path / "cache")},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    calls: list[tuple[str, dict[str, Any]]] = [
        ("list_pending_questions", {}),
        ("list_pending_merges", {}),
        ("list_pending_decisions", {}),
        ("queue_digest", {}),
        ("raise_decision", {"question": "Who?", "context": "None.", "entity": "Okonvar Press"}),
        ("recall", {"query": "Vexford"}),
    ]

    async def _converse() -> dict[str, str]:
        said = {}
        async with fastmcp.Client(f"http://127.0.0.1:{port}/mcp") as client:
            for name, given in calls:
                answer = await client.call_tool(name, given, raise_on_error=False)
                said[name] = f"{answer.is_error} {answer.content} {answer.structured_content}"
        return said

    try:
        _wait_until_listening(port, proc)
        said = asyncio.run(asyncio.wait_for(_converse(), timeout=60))
    finally:
        proc.terminate()
        proc.wait(timeout=30)

    for name, text in said.items():
        assert SENTINEL not in text, name
        assert str(root) not in text, name
        assert "validation error" not in text, (name, text)
    assert "the call failed" in said["list_pending_questions"]
    assert "the call failed" in said["list_pending_decisions"]
    assert _queue(root) == before


@pytest.mark.parametrize("name", QUEUE_FILES)
def test_an_answer_given_meanwhile_is_not_applied(tmp_path: Path, name: str) -> None:
    pytest.importorskip("fastmcp")
    root = _root(tmp_path)
    (root / "wiki" / QUESTIONS).write_text(_QUESTION)
    _damage(root, name, "byte-in-an-answer")
    before, pages = _queue(root), _pages(root)
    [_, question] = parse_pending_questions_text(_QUESTION)
    server = create_server(_store_over(root), cache_dir=tmp_path / "cache", config={})

    async def _call() -> Any:
        return (await server.get_tool("resolve_question")).fn(id=question.id, answer="Ada runs it.")

    if name == QUESTIONS:
        with pytest.raises(QueueUnreadable):
            asyncio.run(_call())
    else:  # the question is there, so the answer is recorded for a later pass
        said = asyncio.run(_call())
        assert not said["applied"]
        with pytest.raises(QueueUnreadable):  # as the next pass does, before any page
            apply_decision_answers(_store_over(root))
        assert f"{name}, line 9, cannot be read" in said["message"]

    assert _queue(root) == before
    assert _pages(root) == pages


def test_a_note_collected_from_an_earlier_batch_waits_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    root = _root(tmp_path)
    before = _pages(root)
    note = next((root / "raw" / "sessions").glob("*0T*.md"))

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Existing page content" in user and _PAGE in user:
            return _ESCALATE
        return _scripted_responder(params)

    client = _FakeClient(respond, never_end=True)
    process_batch_run(
        [r for r in discover_raw_files(_store_over(root), reader=content_reader) if r.path == note],
        wiki_index(root / "wiki", reader=content_reader),
        _store_over(root),
        _FakeClient(respond),
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=TokenUsage(),
        config={},
        max_api_calls=100,
        write_client=client,
        sleep=lambda _s: None,
        deadline=time.monotonic() - 1.0,
        cache_dir=batch_state.resolve_cache_dir(),
    )
    [handle] = batch_state.load(batch_state.resolve_cache_dir()).values()
    assert handle.knob in ("classify", "write")
    client.batches._never_end = False
    data = _damage(root, QUESTIONS, "byte-in-an-answer")
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)

    assert run(_store_over(root), batch_mode=True) == 1

    assert note.exists()
    assert {n: t for n, t in _pages(root).items() if n in before} == before
    assert _bytes(root / "wiki" / QUESTIONS) == data
    ledger = (root / "wiki" / "_stuck_files.json").read_text()
    assert "QueueUnreadable" in ledger


#: A note that names who wrote it. Its compile may ask whose address that is, and it does so
#: after the pages are written.
_FROM_SOMEBODY = (
    '---\ncorrespondent_email: "dana.quill@example.org"\ncorrespondent_name: "Dana Quill"\n'
    "---\n\nAcme Corp met Bo Brackenfold, who runs the mill.\n"
)
_REPAIRED = _QUESTION.encode().replace(b"@@", b"Ada")


def _person_found(params: dict[str, Any]) -> str:
    user = params["messages"][0]["content"]
    if params["model"] == CLASSIFY and "Brackenfold" in user:
        person = {"name": "Bo Brackenfold", "entity_type": "person", "tags": []}
        return json.dumps([{**person, "access": "internal", "observations": "Runs the mill."}])
    return _scripted_responder(params)


@BOTH
def test_a_note_from_somebody_is_on_its_page_once_and_its_sender_is_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _seed_root(tmp_path, "k", [_FROM_SOMEBODY], with_acme=True)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    client = _FakeClient(_person_found)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    before = _pages(root)

    assert [run(_store_over(root), batch_mode=batch) for _ in range(2)] == [1, 1]
    if not batch:  # the other transport never asks this question
        assert _pages(root) == before

    (root / "wiki" / QUESTIONS).write_bytes(_REPAIRED)
    assert run(_store_over(root), batch_mode=batch) == 0
    assert _pages(root)["acme1234-acme-corp.md"].count("Merged note from") == 1
    asked = [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]
    assert asked.count("Dana Quill") == (0 if batch else 1)
    assert not _raw(root)


@pytest.mark.parametrize("earlier_run", [False, True])
def test_a_card_nobody_was_told_of_waits_for_the_queue(tmp_path: Path, earlier_run: bool) -> None:
    root = stricter._root(tmp_path, [stricter._note("zq000001", "confidential")])
    guard = stricter._guard_of(root)
    guard._untold = True
    if earlier_run:
        guard.place()
        guard = stricter._guard_of(root)
    cards = stricter._cards(root)
    _damage(root, QUESTIONS, "byte-in-an-answer")

    with queue_file.asking(root / "wiki" / QUESTIONS), pytest.raises(NotPlacedError):
        guard.redact([])

    assert stricter._cards(root) == cards


def _ingest(root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], *args: str) -> Any:
    capsys.readouterr()
    code = main(["ingest", *args, "--path", str(root), "--cache-dir", str(tmp_path / "cache")])
    said = capsys.readouterr()
    return code, json.loads(said.out.splitlines()[-1]), said.err


def _answering(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Existing page content" in user and _PAGE in user:
            return _ESCALATE
        return _scripted_responder(params)

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)


def test_an_ingest_records_what_it_took_and_not_the_waiting_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    _answering(monkeypatch)

    code, first, err = _ingest(root, tmp_path, capsys, "--if-triggered")
    assert (code, first["compiled"]) == (1, 1)
    assert f"{QUESTIONS}, line 9" in first["queue_unreadable"]
    assert "exit 1 only because the decision queue cannot be read" in err
    stamp = json.loads((tmp_path / "cache" / "ingest-manifest.json").read_text())
    [waiting] = [p.name for p in (root / "raw").rglob("*.md")]
    assert stamp["hashes"]
    assert waiting not in json.dumps(stamp["hashes"])

    for args in ([], ["--if-triggered"]):  # nothing to do until the repair: no run
        code, again, _ = _ingest(root, tmp_path, capsys, *args)
        assert (code, again["noop"]) == (0, True)
    assert again["trigger"] != "retry-due"

    (root / "wiki" / QUESTIONS).write_bytes(_REPAIRED)
    code, last, _ = _ingest(root, tmp_path, capsys, "--if-triggered")
    assert (code, last["compiled"]) == (0, 1)
    assert "vexford mill" in [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]


def test_an_ingest_of_one_file_says_why_it_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    _answering(monkeypatch)
    plain = next(p for p in (root / "raw").rglob("*.md") if "WidgetAlpha" in p.read_text())

    code, said, err = _ingest(root, tmp_path, capsys, "--raw", str(plain))

    assert (code, said["compiled"]) == (1, 1)
    assert "1 file(s) compiled" in err
    assert plain.name in (tmp_path / "cache" / "ingest-manifest.json").read_text()


def test_a_partial_run_stays_a_partial_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    monkeypatch.setattr(librarian, "_stopped_on_a_failed_poll", lambda _ctx: True)

    assert _compile(root, monkeypatch, False)[0] == librarian.EXIT_GRACEFUL_PARTIAL


def _corrections_root(tmp_path: Path) -> Path:
    root = _seed_root(tmp_path, "k", [])
    (root / "athenaeum.yaml").write_text(json.dumps(CORRECTIONS))
    (root / "wiki" / "person-a.md").write_text(
        "---\nuid: person-a\ntype: person\nname: Ada Okonvar\ncurrent_title: CTO\n"
        "field_sources:\n  current_title: 'api:apollo'\n---\n\nBody.\n"
    )
    return root


def _batch(root: Path, stem: str) -> Path:
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "vendor",
        "batch_id": stem,
        "created_at": "2026-08-06T03:00:00Z",
    }
    path = root / "raw" / "vendor" / f"{stem}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(envelope) + "\n" + _correction("person-a", "current_title", "CEO") + "\n"
    )
    return path


def test_a_queue_repaired_during_the_corrections_gets_no_question_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _corrections_root(tmp_path)
    queue = root / "wiki" / QUESTIONS

    _batch(root, "20260806T030000Z-1a2b3c4d")
    assert _compile(root, monkeypatch, False)[0] == 0
    good = queue.read_bytes()
    _batch(root, "20260808T030000Z-1a2b3c4f")
    queue.write_bytes(good + b"\xff")
    phase = librarian.run_correction_phase

    def repaired_first(**kwargs: Any) -> Any:
        queue.write_bytes(good)
        return phase(**kwargs)

    monkeypatch.setattr(librarian, "run_correction_phase", repaired_first)
    _compile(root, monkeypatch, False)

    assert len(parse_pending_questions(queue)) == 1


@pytest.mark.parametrize("tick", [(), ("--if-triggered",)])
def test_a_correction_batch_is_taken_by_the_first_ingest_after_the_repair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tick: tuple[str, ...]
) -> None:
    root = _corrections_root(tmp_path)
    path = _batch(root, "20260806T030000Z-1a2b3c4d")
    _damage(root, QUESTIONS, "byte-in-an-answer")

    assert _ingest(root, tmp_path, capsys)[0] == 1
    for _ in range(2):
        code, waits, _err = _ingest(root, tmp_path, capsys)
        assert (code, waits["noop"], waits["set_aside"]) == (0, True, {"decision-queue": 1})
        code, idle, _err = _ingest(root, tmp_path, capsys, "--if-triggered")
        assert (code, idle["noop"]) == (0, True)
    assert path.exists()

    (root / "wiki" / QUESTIONS).write_bytes(_REPAIRED)
    code, taken, _err = _ingest(root, tmp_path, capsys, *tick)
    assert (code, taken["noop"], taken.get("set_aside")) == (0, False, None)
    assert not path.exists()
    asked = [q.entity for q in parse_pending_questions(root / "wiki" / QUESTIONS)]
    assert asked.count("Ada Okonvar") == 1
    assert _ingest(root, tmp_path, capsys, *tick)[1]["noop"]


def test_an_ingest_with_nothing_to_do_still_says_that_the_queue_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    _damage(root, QUESTIONS, "byte-in-an-answer")
    _answering(monkeypatch)
    _ingest(root, tmp_path, capsys, "--if-triggered")

    for args in ([], ["--if-triggered"]):
        code, said, _err = _ingest(root, tmp_path, capsys, *args)
        assert (code, said["noop"]) == (0, True)
        assert f"{QUESTIONS}, line 9" in said["queue_unreadable"]
    where = ["--path", str(root), "--cache-dir", str(tmp_path / "cache")]
    assert main(["session-end", *where]) == 0
    ended = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert f"{QUESTIONS}, line 9" in ended["ingest"]["queue_unreadable"]

    (root / "wiki" / QUESTIONS).write_bytes(_REPAIRED)
    assert "queue_unreadable" not in _ingest(root, tmp_path, capsys)[1]


def test_a_session_start_says_that_the_queue_is_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path)
    data = _damage(root, QUESTIONS, "byte-in-an-answer")

    claude_code_adapter._run_session_start(tmp_path / "cache", _store_over(root))

    said = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert f"wiki/{QUESTIONS}, line 9, cannot be read" in said
    assert "`athenaeum doctor`" in said
    assert "\n" not in said and str(root) not in said
    lines = [t for t in data.decode("utf-8", "replace").splitlines() if len(t) >= 8]
    assert lines and not [line for line in lines if line in said]


_ADVICE = {
    "byte-in-an-answer": "correct that line",
    "utf-16": "save it again as UTF-8",
    "utf-16-without-mark": "save it again as UTF-8",
    "no-permission": "the right to read",
    "folder": "put the file itself there",
    "link-out": "put the file itself there",
    "dangling-link-out": "put the file itself there",
}


@pytest.mark.parametrize("how", _ADVICE)
def test_doctor_names_every_file_what_to_do_and_how_many_notes_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    root = _root(tmp_path)
    path = root / "wiki" / QUESTIONS
    if how == "folder":
        path.mkdir()
    elif how.endswith("link-out"):
        if not how.startswith("dangling"):
            (tmp_path / "elsewhere.md").write_text(_QUESTION)
        path.symlink_to(tmp_path / "elsewhere.md")
    else:
        _damage(root, QUESTIONS, how)
    _damage(root, "_pending_merges_archive.md", "byte-in-an-answer")
    assert _compile(root, monkeypatch, False)[0] == 1
    assert len(_raw(root)) == 1

    main(["doctor", "--path", str(root)])

    out = capsys.readouterr().out
    assert QUESTIONS in out and "_pending_merges_archive.md, line 9" in out
    assert _ADVICE[how] in out
    assert "a question to ask: 1 note(s)" in out


@pytest.mark.parametrize("name", QUEUE_FILES)
def test_a_scrub_names_the_one_file_it_could_not_look_at(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    root = _root(tmp_path)
    _damage(root, name, "byte-in-an-answer")

    assert main(["decisions", "scrub-pii", "--path", str(root)]) == 1

    err = capsys.readouterr().err
    assert name in err
    assert not [n for n in QUEUE_FILES if n != name and n in err]


@pytest.mark.parametrize("how", ["byte-in-an-answer", "no-permission", "folder"])
def test_a_file_that_was_readable_a_moment_ago_is_looked_at_again(tmp_path: Path, how: str) -> None:
    root = _root(tmp_path)
    questions, archive = root / "wiki" / QUESTIONS, root / "wiki" / QUEUE_FILES[1]
    archive.write_text(_QUESTION)
    assert queue_file.problem_beside(questions) is None
    assert queue_file.problem_beside(questions) is None

    if how == "folder":
        archive.unlink()
        archive.mkdir()
    elif how == "no-permission":
        _damage(root, archive.name, how)
    else:  # the same size and the same modified time as before
        before = archive.stat()
        archive.write_bytes(_QUESTION.encode().replace(b"@@", b"@\xff"))
        os.utime(archive, ns=(before.st_atime_ns, before.st_mtime_ns))

    found = queue_file.problem_beside(questions)
    assert found is not None
    assert found.name == archive.name
