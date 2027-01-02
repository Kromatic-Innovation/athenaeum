# SPDX-License-Identifier: Apache-2.0
"""More records that do not name or quote a note that belongs, or may belong, in a private
place: labels in a list, files that no run takes, rows of older releases, proposed rules.

Every person here is invented."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import note_names, storage
from athenaeum.adapter_provenance import read_adapter_provenance
from athenaeum.cli import main
from athenaeum.corrections import _update_parked_corrections, load_parked_corrections
from athenaeum.decisions import list_pending_decisions
from athenaeum.intake import discover_raw_files
from athenaeum.models import parse_frontmatter
from athenaeum.rule_proposals import run_rule_proposal_detection
from athenaeum.rules import _shape_rule_disposition_row, append_shape_rule_disposition_row
from athenaeum.storage import local, note_is_private, place_of_new_page
from tests.privacy_support import LIVE_AND_BATCH, Model, compile_store, once_each, opened
from tests.test_ledger_rows import (
    FILE,
    OPEN,
    PICKED,
    REF,
    RULED,
    TEXT,
    WORDS,
    _git,
    _nowhere,
    _rows,
    _store,
)
from tests.test_note_rights import _ask, _serve
from tests.test_private_people_in_questions import BATCH
from tests.test_rule_proposals import _fake_client

LABELS = [
    "personal",
    "Personal",
    "' personal '",
    "[personal]",
    "[team, personal]",
    "[personal, team]",
    "\n  - personal",
    "\n  - team\n  - PERSONAL",
    "[[personal]]",
    "{level: personal}",
    "[]",
    "[null]",
    "[team]",
    "team",
    "null",
    "true",
    "[true]",
]


def _labelled(written: str) -> str:
    return f"---\ntype: concept\naccess: {written}\nname: Neo Newcomer\n---\n\n{TEXT}"


@BATCH
@pytest.mark.parametrize(
    "written", ["[personal]", "\n  - personal", "[team, Personal]"], ids=["inline", "block", "two"]
)
def test_a_label_in_a_list(tmp_path: Path, monkeypatch: Any, written: str, batch: bool) -> None:
    root = _store(tmp_path, monkeypatch, "label", _labelled(written))
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    _nowhere(root, *WORDS)


@pytest.mark.parametrize("below", ["", "---\naccess: public\n---\n"], ids=["one", "two"])
@pytest.mark.parametrize("place", ["sessions", "auto-memory/scope/feedback_"])
@pytest.mark.parametrize("written", LABELS)
def test_the_note_is_read_as_its_page_is(
    tmp_path: Path, monkeypatch: Any, written: str, place: str, below: str
) -> None:
    """Whatever puts a page with this label in the private place makes the note private."""
    text = _labelled(written)
    if below:  # a second block right below the first
        text = text.replace("---\n\n", f"---\n{below}\n")
    root = _store(tmp_path, monkeypatch, "label", text)
    meta = parse_frontmatter(text)[0]
    with opened(root) as store:
        config = storage.load_config(root)
        kept = place_of_new_page(store, config, {**meta, "uid": "new-page"}) is not None
        ref = f"{place}x.md" if place.endswith("_") else f"{place}/x.md"
        said = note_is_private(store, ref, text)
    if kept:
        assert said


def test_a_block_that_gives_a_type_but_cannot_be_read(tmp_path: Path, monkeypatch: Any) -> None:
    """athenaeum#4576 takes the type from such a block. Its label stays unknown."""
    text = f"---\ndescription: a note: on boats\ntype: concept\naccess: team\n---\n\n{TEXT}"
    root = _store(tmp_path, monkeypatch, "label", text)
    with opened(root) as store:
        assert note_is_private(store, REF, text)


PLACES = {
    "deep": "sessions/a/Neo Newcomer/b/note.md",
    "loose": "Neo Newcomer.md",
    "text": "sessions/Neo Newcomer.txt",
    "memory": "auto-memory/scope/Neo Newcomer.md",
    "memory text": "auto-memory/scope/Neo Newcomer.txt",
}


def _placed(root: Path, place: str, text: str) -> None:
    (root / "raw" / "sessions" / FILE).unlink()
    path = root / "raw" / PLACES[place]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@RULED
@pytest.mark.parametrize("place", PLACES)
def test_a_file_that_no_run_takes_has_an_id(
    tmp_path: Path, monkeypatch: Any, capsys: Any, kind: str, text: str, place: str
) -> None:
    """Each place with each rule, by the one function that names such a file in a question."""
    root = _store(tmp_path, monkeypatch, kind, text)
    _placed(root, place, text)
    assert main(["intake", "unrecognised", "--path", str(root)]) == 0
    (line, count) = capsys.readouterr().out.splitlines()
    assert line.startswith(f"raw/{PLACES[place]}  ") and count.startswith("1 file(s)")
    assert note_names.is_note_id(line.rpartition("  ")[2])


#: Each place and each rule once, and a run of each kind for a memory file and another one.
#: The whole product is in the test above: a run names the file with the same function. Whether
#: a memory file that gives no type stays out of the commits is decided elsewhere
#: (``raw_screening``), so it has a run with a rule for a type too.
_RUNS = [
    ("deep", "label", PICKED["label"], False),
    ("loose", "type", TEXT, False),
    ("text", "route", PICKED["route"], True),
    ("memory", "type", PICKED["type"], True),
    ("memory", "type", TEXT, False),
    ("memory", "label", TEXT, False),
    ("memory text", "route", TEXT, False),
]


@pytest.mark.parametrize(
    ("place", "kind", "text", "batch"),
    _RUNS,
    ids=[f"{p}-{k}-{'says nothing' if t == TEXT else 'picked'}-{'batch' if b else 'live'}"
         for p, k, t, b in _RUNS],
)  # fmt: skip
def test_a_file_that_no_run_takes(
    tmp_path: Path, monkeypatch: Any, capsys: Any, kind: str, text: str, place: str, batch: bool
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text)
    _placed(root, place, text)
    for _ in range(2):
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    _nowhere(root, *WORDS)
    asked = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert asked.count("were not recognised") == 1
    assert "1 of them belong, or may belong" in asked
    server = _serve(root)
    for tool in ("list_pending_questions", "list_pending_decisions"):
        said = str(_ask(server, tool))
        assert "not recognised" in said and "Neo" not in said
    capsys.readouterr()
    assert main(["intake", "unrecognised", "--path", str(root)]) == 0
    (line, count) = capsys.readouterr().out.splitlines()
    assert line.startswith(f"raw/{PLACES[place]}  ") and count.startswith("1 file(s)")
    assert line.rpartition("  ")[2] in asked


@pytest.mark.parametrize("kind", ["label", "nothing"])
@pytest.mark.parametrize("place", ["deep", "loose", "text"])
def test_an_open_file_that_no_run_takes_is_named(
    tmp_path: Path, monkeypatch: Any, kind: str, place: str
) -> None:
    root = _store(tmp_path, monkeypatch, kind, OPEN)
    _placed(root, place, OPEN)
    compile_store(root, Model({}), monkeypatch)
    asked = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert f"  - raw/{PLACES[place]}" in asked and "may belong" not in asked


def test_a_group_is_asked_about_once_and_hides_its_folder(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "label", OPEN)
    _placed(root, "deep", TEXT)
    (root / "raw/sessions/a/Neo Newcomer/b/open.md").write_text(OPEN, encoding="utf-8")
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch)
    asked = (root / "wiki" / "_pending_questions.md").read_text(encoding="utf-8")
    assert asked.count("2 raw intake file(s) under raw/sessions/ ") == 1
    assert "- raw/sessions/.../open.md" in asked
    assert "Neo" not in _git(root, "log", "--all", "-p", "--", "wiki")


ROW = {
    "v": 1,
    "ts": "2026-12-20T10:00:00Z",
    "raw_ref": REF,
    "stage": "classify",
    "reason": "Neo Newcomer is not worth a page",
    "excerpt": "zzsecret about the boat.",
    "run_id": "r1",
}


def _older(root: Path, kind: str, *rows: dict[str, Any]) -> None:
    lines = "".join(json.dumps(row) + "\n" for row in rows)
    local.text(kind, cache_dir=root.parent / "cache").write(lines)


def _migrate(root: Path, monkeypatch: Any) -> None:
    for _ in range(2):
        assert main(["storage", "migrate", "--apply", "--path", str(root)]) == 0
    compile_store(root, Model({}), monkeypatch)


#: A note that is gone says nothing, whatever it said: once for each rule.
_MOVED = [
    pytest.param(kind, text, gone, id=f"{kind}-{said}-{'gone' if gone else 'there'}")
    for kind in PICKED
    for said, text, gone in (
        ("picked", PICKED[kind], False),
        ("says nothing", TEXT, False),
        ("says nothing", TEXT, True),
    )
]


@pytest.mark.parametrize(("kind", "text", "gone"), _MOVED)
def test_older_drops_are_moved_without_names(
    tmp_path: Path, monkeypatch: Any, capsys: Any, kind: str, text: str, gone: bool
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text, drop_log=False)
    open_row = {**ROW, "raw_ref": "sessions/boats.md", "excerpt": OPEN}
    memory = {**ROW, "raw_ref": "auto-memory/scope/user_Neo Newcomer.md"}
    _older(root, "legacy_drop_ledger", ROW, open_row, memory)
    if gone:
        (root / "raw" / "sessions" / FILE).unlink()
    _migrate(root, monkeypatch)
    first, second, third = _rows(root)
    _nowhere(root, "Neo Newcomer visit", "user_Neo")
    assert second == open_row
    assert first["raw_ref"] != third["raw_ref"]
    assert {note_names.is_note_id(row["raw_ref"]) for row in (first, third)} == {True}
    assert (first["ts"], first["run_id"], first["reason"]) == (ROW["ts"], "r1", None)
    for ref in (REF, first["raw_ref"]):
        assert main(["drops", "restore", ref, "--path", str(root)]) == 0
        written = capsys.readouterr().out.rpartition("-> ")[2].splitlines()[0]
        assert "zzsecret" in Path(written).read_text(encoding="utf-8")


def test_older_drops_without_a_rule_are_moved_as_they_are(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "nothing", TEXT, drop_log=False)
    _older(root, "legacy_drop_ledger", ROW)
    (root / "raw" / "sessions" / FILE).unlink()
    _migrate(root, monkeypatch)
    assert _rows(root) == [ROW]


@RULED
def test_an_older_quarantined_note_stays_on_the_machine(
    tmp_path: Path, monkeypatch: Any, capsys: Any, kind: str, text: str
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text, drop_log=False)
    (root / "raw" / "sessions" / FILE).unlink()
    _older(root, "legacy_drop_ledger", ROW)
    area = local.area("legacy_drop_quarantine", cache_dir=tmp_path / "cache")
    area.put(REF, (text + "the end\n").encode("utf-8"))
    _migrate(root, monkeypatch)
    assert area.list() == []
    _nowhere(root, *WORDS)
    capsys.readouterr()
    assert main(["drops", "restore", _rows(root)[0]["raw_ref"], "--path", str(root)]) == 0
    written = Path(capsys.readouterr().out.rpartition("-> ")[2].splitlines()[0])
    assert written.read_text(encoding="utf-8").endswith("zzsecret about the boat.\nthe end\n")


@pytest.mark.parametrize("kind", ["label", "nothing"])
def test_older_provenance_rows(tmp_path: Path, monkeypatch: Any, kind: str) -> None:
    root = _store(tmp_path, monkeypatch, kind, TEXT)
    row = {
        "v": 1,
        "source": "drive",
        "raw_ref": "drive/Neo Newcomer.md",
        "page_uid": "a1b2c3d4",
        "source_object_id": "x1",
        "fields": {"room": "Neo Newcomer"},
        "recorded_at": "2026-12-20T10:00:00Z",
    }
    _older(root, "legacy_adapter_provenance", row)
    _migrate(root, monkeypatch)
    with opened(root) as store:
        (moved,) = read_adapter_provenance(store)
    if kind == "nothing":
        assert moved == row
        return
    assert note_names.is_note_id(moved["raw_ref"]) and moved["fields"] == {}
    _nowhere(root, *WORDS)


SETTINGS = {"librarian": {"rule_proposals": {"threshold": 3, "window_days": 7}}}


def _shapes(root: Path, text: str, *, old: bool) -> dict[str, Any]:
    (root / "raw" / "sessions" / FILE).unlink()
    for n in range(3):
        path = root / "raw" / "sessions" / f"Neo Newcomer {n}.md"
        path.write_text(text, encoding="utf-8")
    client = _fake_client()
    with opened(root) as store:
        reader = storage.content_reader_for(root, storage.load_config(root))
        for raw in discover_raw_files(store, None, reader=reader):
            row = _shape_rule_disposition_row(
                store=store,
                raw=raw,
                record=dict(parse_frontmatter(raw.content)[0]),
                rule_id=None,
                disposition="no-match",
            )
            for ref in (raw.ref, row["source_ref"]) if old else (row["source_ref"],):
                append_shape_rule_disposition_row(store, {**row, "source_ref": ref})
        done = run_rule_proposal_detection(
            store=store, config=SETTINGS, client=client, now=datetime.now(timezone.utc)
        )
        decided = [
            d for d in list_pending_decisions(store) if d["type"] == "proposed-rule"
        ]
    return {"done": done, "asked": str(client.calls), "decided": decided}


NAMED = f"---\nname: Neo Newcomer\n---\n\n{TEXT}"


@pytest.mark.parametrize("old", [False, True], ids=["new rows", "both rows"])
@pytest.mark.parametrize("text", [PICKED["label"], NAMED], ids=["picked", "says nothing"])
def test_a_rule_is_proposed_without_names(
    tmp_path: Path, monkeypatch: Any, text: str, old: bool
) -> None:
    root = _store(tmp_path, monkeypatch, "label", text)
    got = _shapes(root, text, old=old)
    assert got["done"]["proposed"] == 1
    written = (root / "wiki" / "_rule_proposals.jsonl").read_text(encoding="utf-8")
    assert json.loads(written)["count"] == 3
    assert "Neo" not in written and "Neo" not in got["asked"] and "Neo" not in str(got["decided"])
    assert set(map(note_names.is_note_id, json.loads(written)["exemplar_refs"])) == {True}


def test_a_proposal_of_an_older_release_is_shown_without_names(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "label", NAMED)
    _shapes(root, NAMED, old=False)
    path = root / "wiki" / "_rule_proposals.jsonl"
    row = {**json.loads(path.read_text(encoding="utf-8")), "exemplar_refs": [REF]}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    with opened(root) as store:
        (shown,) = [d for d in list_pending_decisions(store) if d["type"] == "proposed-rule"]
    assert note_names.is_note_id(shown["payload"]["exemplar_refs"][0])


@pytest.mark.parametrize("kind", ["label", "nothing"])
def test_a_rule_for_open_notes_is_proposed_as_before(
    tmp_path: Path, monkeypatch: Any, kind: str
) -> None:
    root = _store(tmp_path, monkeypatch, kind, OPEN)
    got = _shapes(root, OPEN, old=True)
    assert got["done"]["proposed"] == 1 and "Boats" in got["asked"]
    refs = got["decided"][0]["payload"]["exemplar_refs"]
    assert set(refs) <= {f"sessions/Neo Newcomer {n}.md" for n in range(3)} and refs


def test_a_damaged_key_is_replaced_and_said(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "label", TEXT)
    with opened(root) as store:
        before = note_names.public_ref(store, REF)
        (key,) = (tmp_path / "cache").rglob("*note_names*")
        key.write_bytes(b"\xffjunk")
        with caplog.at_level(logging.WARNING):
            after = [note_names.public_ref(store, ref) for ref in (REF, "sessions/other.md", REF)]
    assert len({before, *after}) == 3 and note_names.NO_ID not in after
    assert [r for r in caplog.messages if "is damaged" in r and "A new one was made" in r]


def test_without_a_key_no_other_note_is_given_back(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, monkeypatch, "label", TEXT)
    compile_store(root, Model({}), monkeypatch)
    (key,) = (tmp_path / "cache").rglob("*note_names*")
    key.unlink()
    with opened(root) as store:
        assert note_names.removed_notes(store, {note_names.NO_ID: 0.0}) == {}
        assert set(note_names.removed_notes(store, {REF: 0.0})) == {REF}


@once_each(kind=[*PICKED, "nothing"], batch=LIVE_AND_BATCH)
def test_a_correction_for_a_page_that_is_not_found(
    tmp_path: Path, monkeypatch: Any, kind: str, batch: bool
) -> None:
    fields = {"role_note": {"shape": "scalar", "writers": ["mailer"]}}
    root = _store(tmp_path, monkeypatch, kind, TEXT, corrections={"fields": fields})
    (root / "raw" / "sessions" / FILE).unlink()
    stamp = "20261201T030000Z-1a2b3c4d"
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "mailer",
        "batch_id": stamp,
        "created_at": "2026-12-01T03:00:00Z",
    }
    record = {
        "record": "correction",
        "target": {"type": "person", "handle": {"email": "neo@example.com"}},
        "op": "set",
        "field": "role_note",
        "value": "zzsecret of Neo Newcomer",
        "source": "mail:1",
        "observed_at": "2026-12-01T03:00:00Z",
    }
    (root / "raw" / "mailer").mkdir()
    (root / "raw" / "mailer" / f"{stamp}.jsonl").write_text(
        f"{json.dumps(envelope)}\n{json.dumps(record)}\n", encoding="utf-8"
    )
    for _ in range(2):  # the second run tries it again
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    with opened(root) as store:
        (row,) = load_parked_corrections(store).values()
    assert row["value"] == record["value"] and row["attempts"] == 1
    assert (root / "wiki" / "_corrections_parked.json").exists() == (kind == "nothing")
    if kind != "nothing":
        _nowhere(root, *WORDS)


@pytest.mark.parametrize("kind", ["type", "nothing"])
def test_a_cache_inside_a_store_holds_no_waiting_correction(
    tmp_path: Path, monkeypatch: Any, kind: str
) -> None:
    """Such a cache keeps nothing. A store without a rule works as before, and one with a rule
    refuses to keep the row, and does not put it in the wiki."""
    root = _store(tmp_path, monkeypatch, kind, TEXT)

    def refuse(*_args: Any, **_named: Any) -> Any:
        raise local.LocalRefusal("inside a store")

    def add(rows: dict[str, Any]) -> None:
        rows["c1"] = {"value": "zzsecret"}

    monkeypatch.setattr(storage.raw_hold, "own_list", refuse)
    listed = root / "wiki" / "_corrections_parked.json"
    with opened(root) as store:
        assert load_parked_corrections(store) == {}
        if kind == "nothing":
            _update_parked_corrections(store, add)
            assert load_parked_corrections(store) == {"c1": {"value": "zzsecret"}}
        else:
            with pytest.raises(local.LocalRefusal):
                _update_parked_corrections(store, add)
    assert listed.exists() == (kind == "nothing")
