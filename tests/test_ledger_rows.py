# SPDX-License-Identifier: Apache-2.0
"""Records in the wiki do not name or quote a note that belongs, or may belong, in a private
place, whichever rule keeps it there.

Every person here is invented."""

from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import librarian, storage
from athenaeum.adapter_provenance import record_adapter_provenance_for_pages
from athenaeum.cli import main
from athenaeum.drops import record_drop
from athenaeum.intake import discover_raw_files
from athenaeum.page_recompile_plan import PlanGroup, RecompilePlan, _verify_and_record
from athenaeum.quarantine import record_attempt
from athenaeum.rules import _shape_rule_disposition_row
from tests.conftest import init_git_repo
from tests.privacy_support import (
    LIVE_AND_BATCH,
    PERSON_UID,
    PRIVATE_EMAIL,
    VAULT_ADAPTER,
    Model,
    compile_store,
    once_each,
    opened,
    page,
    seed,
)
from tests.test_fold_keeps_all_4556 import GONE, OTHER, STAYS, approve_merge
from tests.test_never_ingest import _manifest
from tests.test_note_rights import _ask, _serve
from tests.test_page_rules import move
from tests.test_private_people_in_questions import _config

FILE = "Neo Newcomer visit.md"
REF = f"sessions/{FILE}"
WORDS = ("zzsecret", "Neo Newcomer")
TEXT = "zzsecret about the boat.\n"
#: What a note says of itself, for each kind of rule: what the rule picks, and nothing.
PICKED = {
    "label": "---\naccess: personal\nname: Neo Newcomer\n---\n\n" + TEXT,
    "type": "---\ntype: person\nname: Neo Newcomer\n---\n\n" + TEXT,
    "route": "---\ntype: person\nname: Neo Newcomer\n---\n\n" + TEXT,
}
NOTES = [
    pytest.param(kind, text, id=f"{kind}-{said}")
    for kind in PICKED
    for said, text in (("picked", PICKED[kind]), ("says nothing", TEXT))
]
RULED = pytest.mark.parametrize(("kind", "text"), NOTES)
#: For a run: each of those once, a note a rule picks live and one that says nothing through the
#: batch API. Whether a rule keeps the note is one function, which
#: test_every_other_record_of_a_note asks for each of them; how the note is sent has no part in it.
RULED_RUNS = once_each(**{"kind,text": NOTES, "batch": LIVE_AND_BATCH})
#: A note no rule picks, whatever asks.
OPEN = "---\ntype: concept\naccess: public\nname: Boats\n---\n\n" + TEXT


def _store(tmp_path: Path, monkeypatch: Any, kind: str, text: str, **librarian_: Any) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    config = _config(kind)
    config["storage"]["history"] = "git"
    config["librarian"].update(librarian_)
    root = seed(tmp_path / "k", config)
    (root / ".gitignore").write_text("vault/\n", encoding="utf-8")
    init_git_repo(root)
    (root / "raw" / "sessions" / FILE).write_text(text, encoding="utf-8")
    return root


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)
    return done.stdout.decode("utf-8", "replace")


def _nowhere(root: Path, *words: str) -> None:
    """None of *words* is in the wiki, in the name of a file there, or in any commit."""
    for path in (root / "wiki").rglob("*"):
        if path.is_file():
            said = f"{path.name}\n{path.read_text(encoding='utf-8', errors='replace')}"
            assert not [word for word in words if word in said], path
    history = _git(root, "log", "--all", "-p", "--format=%B")
    assert "diff --git" in history
    assert not [word for word in words if word in history]


def _rows(root: Path) -> list[dict[str, Any]]:
    text = (root / "wiki" / "_drops.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


@once_each(
    **{"kind,text": NOTES},
    action=["delete", "quarantine", "quarantine", "delete"],
    batch=[*LIVE_AND_BATCH[:1] * 2, *LIVE_AND_BATCH[1:] * 2],
)
def test_a_note_nothing_is_made_of(
    tmp_path: Path, monkeypatch: Any, kind: str, text: str, action: str, batch: bool
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text, drop_action=action)
    assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
    _nowhere(root, *WORDS)


#: Half of the sixteen, so that every three values of different arguments are together once.
_BACK = [
    pytest.param(
        text, asked, action, batch,
        id=f"{said}-{asked}-{action}-{'batch' if batch else 'live'}",
    )
    for a, (said, text) in enumerate((("picked", PICKED["label"]), ("says nothing", TEXT)))
    for b, asked in enumerate(("name", "id"))
    for c, action in enumerate(("delete", "quarantine"))
    for batch in [bool((a + b + c) % 2)]
]  # fmt: skip


@pytest.mark.parametrize(("text", "asked", "action", "batch"), _BACK)
def test_the_owner_gets_the_whole_note_back(
    tmp_path: Path, monkeypatch: Any, capsys: Any, text: str, asked: str, action: str, batch: bool
) -> None:
    whole = text + "More of it. " * 100 + "the end\n"
    root = _store(tmp_path, monkeypatch, "label", whole, drop_action=action)
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (row,) = _rows(root)
    ref = REF if asked == "name" else row["raw_ref"]
    assert main(["drops", "restore", ref, "--path", str(root)]) == 0
    (back,) = (root / "raw" / "sessions").glob("*.md")
    said = back.read_text(encoding="utf-8")  # with the source the store adds to its frontmatter
    assert said.endswith(whole.rpartition("---\n")[2])
    assert ("access: personal" in said) == ("access: personal" in text)
    capsys.readouterr()
    assert main(["drops", "list", "--path", str(root)]) == 0
    assert "Neo" not in capsys.readouterr().out
    assert main(["drops", "list", "--include-sensitive", "--path", str(root)]) == 0
    shown = capsys.readouterr().out
    assert REF in shown and "zzsecret" in shown


def test_without_a_copy_nothing_is_restored(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "label", PICKED["label"])
    compile_store(root, Model({}), monkeypatch)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "other"))
    for ref in (REF, _rows(root)[0]["raw_ref"]):
        assert main(["drops", "restore", ref, "--path", str(root)]) == 1
    assert not list((root / "raw" / "sessions").glob("*.md"))


@RULED_RUNS
def test_a_note_the_owner_never_takes_in(
    tmp_path: Path, monkeypatch: Any, kind: str, text: str, batch: bool
) -> None:
    topics = "topics: [webfont-embedding]\n---\n\n"
    said = text.replace("---\n\n", topics) if text.startswith("---") else f"---\n{topics}{text}"
    root = _store(tmp_path, monkeypatch, kind, said)
    monkeypatch.setattr(librarian, "load_authority_manifest", lambda *a, **k: _manifest())
    for _ in range(2):  # the second run finds it in the list of this machine
        assert compile_store(root, Model({}), monkeypatch, batch=batch) == 0
        assert (root / "raw" / "sessions" / FILE).exists()
        _nowhere(root, *WORDS)


@RULED_RUNS
def test_a_note_that_is_left_for_the_next_run(
    tmp_path: Path, monkeypatch: Any, kind: str, text: str, batch: bool
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text)
    (root / "raw" / "sessions" / "boats.md").write_text(OPEN, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch, batch=batch, max_api_calls=0)
    listed = (root / "wiki" / "_deferred_work.md").read_text(encoding="utf-8")
    assert "- sessions/boats.md" in listed and "- 1 that belong" in listed
    assert "deferred_count: 2" in listed
    assert FILE not in listed and FILE not in _git(root, "log", "--all", "-p")


@once_each(kind=["label", "type", "route", "nothing"], batch=LIVE_AND_BATCH)
def test_a_note_no_rule_picks_is_named_as_before(
    tmp_path: Path, monkeypatch: Any, kind: str, batch: bool
) -> None:
    root = _store(tmp_path, monkeypatch, kind, OPEN)
    compile_store(root, Model({}), monkeypatch, batch=batch)
    (row,) = _rows(root)
    assert row["raw_ref"] == REF and "zzsecret" in row["excerpt"]


def test_an_item_left_out_of_an_open_note_is_named(tmp_path: Path, monkeypatch: Any) -> None:
    """A part of a note says no label. The note on disk does."""
    root = _store(tmp_path, monkeypatch, "label", OPEN)
    with opened(root) as store:
        record_drop(store, raw_ref=REF, content="zzpart", stage="other", reason=None, run_id="r")
    (row,) = _rows(root)
    assert (row["raw_ref"], row["excerpt"]) == (REF, "zzpart")


def test_contact_details_kept_apart_hide_no_note(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, monkeypatch, "nothing", TEXT)
    compile_store(root, Model({}), monkeypatch)
    (row,) = _rows(root)
    assert row["raw_ref"] == REF and "zzsecret" in row["excerpt"]


@RULED
def test_every_other_record_of_a_note(
    tmp_path: Path, monkeypatch: Any, kind: str, text: str
) -> None:
    root = _store(tmp_path, monkeypatch, kind, text)
    with opened(root) as store:
        config = storage.load_config(root)
        reader = storage.content_reader_for(root, config)
        (raw,) = discover_raw_files(store, config, reader=reader)
        attempt = record_attempt(raw, wiki_store=store, attempt={"detail": "too slow"})
        # A part of a note says neither label nor type: the whole note decides.
        for part in ("a part", "another"):
            record_drop(
                store, raw_ref=raw.ref, content=part, note=raw.content, stage="other",
                reason=None, run_id="r",
            )  # fmt: skip
        row = _shape_rule_disposition_row(
            store=store, raw=raw, record={"a": 1}, rule_id="r", disposition="emit"
        )
        mural = "---\nmural_board_id: b1\nroom: Neo Newcomer room\n"
        said = mural + text.removeprefix("---\n") if text[:3] == "---" else f"{mural}---\n{text}"
        joined = record_adapter_provenance_for_pages(
            "mural-board-summary", "mural-board-summary/Neo Newcomer.md", said, ["bbbb0002"],
            store=store,
        )  # fmt: skip
    first, second = _rows(root)
    assert first["raw_ref"] == second["raw_ref"] == attempt["ref"] == row["source_ref"]
    assert "part" not in first["excerpt"] and joined[0].page_uid == "bbbb0002"
    _git(root, "add", "-A", "wiki")
    _git(root, "commit", "-qm", "records")
    _nowhere(root, *WORDS)


def test_no_record_joins_a_private_page(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, monkeypatch, "type", PICKED["type"])
    with opened(root) as store:
        move(root)
        assert not record_adapter_provenance_for_pages(
            "mural-board-summary", "mural-board-summary/a.md",
            "---\ntype: person\nmural_board_id: b1\n---\nText.\n", [PERSON_UID], store=store,
        )  # fmt: skip


def test_doctor_counts_older_rows_and_shows_none(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    root = _store(tmp_path, monkeypatch, "nothing", PICKED["label"])
    (root / "raw" / "sessions" / "boats.md").write_text(OPEN, encoding="utf-8")
    compile_store(root, Model({}), monkeypatch)

    def found() -> str:
        capsys.readouterr()
        main(["doctor", "--path", str(root), "--home", str(tmp_path)])
        said = capsys.readouterr().out
        assert not [word for word in WORDS if word in said]
        (line,) = (x for x in said.splitlines() if "drop_ledger_private_notes" in x)
        return line

    assert "[OK]" in found()
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(_config("label")), encoding="utf-8")
    assert "[WARN]" in (line := found()) and "1 row(s)" in line


def test_a_page_folded_into_a_private_one_is_asked_about_nowhere(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config: dict[str, Any] = {"storage": {"history": "none", "adapters": VAULT_ADAPTER}}
    kept = page(PERSON_UID, "person", "Ada Quill").replace("name:", "access: personal\nname:")
    root = seed(tmp_path / "k", config, pages={STAYS: kept, GONE: page(OTHER, "person", "Ada Q")})
    approve_merge(root)
    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
    config["privacy"] = {"rules": [rule]}
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    move(root)
    before = (root / "wiki" / GONE).read_bytes()
    capsys.readouterr()
    for apply in ([], ["--apply"]):
        assert main(["decisions", "unfold", GONE, *apply, "--path", str(root)]) == 1
        said = capsys.readouterr()
        assert "private store" in said.err and "no question was asked" in said.err
    assert (root / "wiki" / GONE).read_bytes() == before
    assert not (root / "wiki" / "_pending_questions.md").exists()
    for tool in ("list_pending_questions", "list_pending_decisions"):
        assert "ada-quill" not in _ask(_serve(root), tool)


def test_a_plan_is_recorded_without_flagged_values(tmp_path: Path, monkeypatch: Any) -> None:
    root = _store(tmp_path, monkeypatch, "nothing", TEXT)
    plan = RecompilePlan(
        uid="bbbb0002", content_hash="x", dispositions=(), merges=(), page_actions=(),
        groups=(
            PlanGroup("g", f"Notes of {PRIVATE_EMAIL}", f"Mail to {PRIVATE_EMAIL}.", 0.9),
            PlanGroup("h", "Boats", "All about boats.", 0.9),
        ),
        summary=f"Write to {PRIVATE_EMAIL} on weekdays.", scope="s", issues=(), verified=None,
    )  # fmt: skip
    with opened(root) as store:
        done = _verify_and_record(
            plan, SimpleNamespace(), None, store=store, config=storage.load_config(root),
            usage=SimpleNamespace(), ledger_path=None, record=True, location=None,
        )  # fmt: skip
    (line,) = (root / "wiki" / "_page_recompiles.jsonl").read_text("utf-8").splitlines()
    recorded = json.loads(line)
    assert PRIVATE_EMAIL not in line and recorded["id"] == done.plan_id == done.plan.plan_id()
    first, second = recorded["plan"]["groups"]
    assert first["name"].startswith("Notes (") and second["name"] == "Boats"
    assert replace(done.plan, groups=plan.groups, summary=plan.summary) == plan
