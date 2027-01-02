# SPDX-License-Identifier: Apache-2.0
"""A note about a page with no ``uid:`` reaches that page, or is kept (athenaeum#4282)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import batch, embedding
from athenaeum.librarian import run
from athenaeum.models import TokenUsage
from tests.test_batch_deadline_4159 import _apply, _Clock, _collect
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _patch_uids,
    _scripted_responder,
    _seed_root,
    _store_over,
)

_NOTE = "Met with Zenith Widget about the new roadmap. Last sentence of the note."
_UID_LINES = {"valid": "uid: zen00001\n", "blank": "uid:\n", "missing": ""}
_ALIASES = {"none": "", "blank": "aliases:\n", "odd": "aliases: [3]\n"}


def _respond(params: dict[str, Any]) -> str:
    user_msg = params["messages"][0]["content"]
    if "## Existing page content" in user_msg:
        return json.dumps({"ops": [{"op": "append_section", "text": "Merged the roadmap note."}]})
    if "## Entity to create" in user_msg:
        return "# Created\n\nbody"
    if "zen00001" in user_msg:
        return json.dumps([{"candidate_uid": "zen00001", "observations": _NOTE}])
    return "[]"


_RESPONDER = _respond


def _page(wiki: Path, stem: str, kind: str, uid_line: str, aliases: str = "") -> Path:
    path = wiki / f"{stem}.md"
    path.write_text(
        f"---\n{uid_line}type: {kind}\nname: Zenith Widget\n{aliases}access: internal\n---\n\n"
        "# Zenith Widget\n\nOriginal body line.\n"
    )
    return path


def _run(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> int:
    client = _FakeClient(_RESPONDER)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    return run(store, batch_mode=batch, max_api_calls=20)


def _root(tmp_path: Path, pages: list[tuple[str, str, str, str]]) -> Path:
    root = _seed_root(tmp_path, "kb", [_NOTE + "\n"])
    for stem, kind, uid_line, aliases in pages:
        _page(root / "wiki", stem, kind, uid_line, aliases)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    return root


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    # A stub embedder: the run embeds page names, and the real model is a download.
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)


# Each state of the page in each transport, for a person and a company in turn, so that each
# state and each transport has both. The page an update goes to is found in one place.
@pytest.mark.parametrize(
    ("kind", "uid", "aliases", "batch"),
    [
        pytest.param(
            ("person", "company")[(u + b) % 2], uid, aliases, bool(b),
            id=f"{('person', 'company')[(u + b) % 2]}-{uid}-{aliases}-{'batch' if b else 'live'}",
        )
        for u, (uid, aliases) in enumerate(
            [("valid", "none"), ("blank", "none"), ("missing", "none"), ("valid", "blank"),
             ("valid", "odd")]
        )
        for b in (0, 1)
    ],
)  # fmt: skip
def test_the_note_is_on_the_page_or_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, uid: str, aliases: str, batch: bool
) -> None:
    root = _root(tmp_path, [("zenith", kind, _UID_LINES[uid], _ALIASES[aliases])])
    page = root / "wiki" / "zenith.md"
    before = page.read_text()

    assert _run(root, monkeypatch, batch) == 0

    after = page.read_text()
    assert len(list((root / "wiki").glob("[!_]*.md"))) == 1, "a second page was made"
    assert "Merged the roadmap note." in after
    assert "Original body line." in after
    if uid != "valid":
        assert ("uid:" in after) == ("uid:" in before)
        assert "uid: Zenith" not in after


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_two_pages_of_one_name_are_not_guessed_between(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [("one", "company", "", ""), ("two", "company", "", "")])

    assert _run(root, monkeypatch, batch) == 0

    for stem in ("one", "two"):
        assert "Merged" not in (root / "wiki" / f"{stem}.md").read_text()
    assert "Last sentence of the note." in (root / "wiki" / "_pending_questions.md").read_text()


def _at_first_call(monkeypatch: pytest.MonkeyPatch, do: Any) -> None:
    """Run *do* when the classify call is made: after the match, before the merge."""
    done: list[bool] = []

    def respond(params: dict[str, Any]) -> str:
        if not done:
            done.append(True)
            do()
        return _respond(params)

    monkeypatch.setattr(f"{__name__}._RESPONDER", respond)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_page_deleted_before_its_merge_escalates_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [("zenith", "company", "uid: zen00001\n", "")])
    _at_first_call(monkeypatch, (root / "wiki" / "zenith.md").unlink)

    assert _run(root, monkeypatch, batch) == 0

    assert "Last sentence of the note." in (root / "wiki" / "_pending_questions.md").read_text()


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_page_that_cannot_be_read_keeps_the_raw_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [("zenith", "company", "uid: zen00001\n", "")])
    page = root / "wiki" / "zenith.md"

    def refused(_path: Path) -> str:
        raise PermissionError("not readable")

    for module in ("tiers", "batch"):
        monkeypatch.setattr(f"athenaeum.{module}._read_page_text", refused)

    _run(root, monkeypatch, batch)

    assert list((root / "raw" / "sessions").glob("*.md"))
    assert "Original body line." in page.read_text()


def _questions(root: Path) -> str:
    path = root / "wiki" / "_pending_questions.md"
    return path.read_text() if path.exists() else ""


@pytest.mark.parametrize("batch_mode", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("name", ["auto-zenith", "zz-zenith"])
def test_a_generated_page_takes_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_mode: bool, name: str
) -> None:
    root = _seed_root(tmp_path, "kb", [_NOTE + "\n"])
    page = root / "wiki" / f"{name}.md"
    page.write_text(
        "---\nname: zenith-widget\ntype: auto-memory\ncluster_id: c1\n"
        "aliases:\n  - Zenith Widget\n---\n\nCompiled from memories.\n"
    )
    before = page.read_text()
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return _respond(params)

    monkeypatch.setattr(f"{__name__}._RESPONDER", respond)

    assert _run(root, monkeypatch, batch_mode) == 0

    assert page.read_text() == before
    assert not any("## Existing page content" in call for call in asked)


@pytest.mark.parametrize("batch_mode", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    "pages",
    [
        [("a", "", "Zenith Widget", ""), ("b", "uid: zen00001\n", "Zenith Widget", "")],
        [("a", "uid: zen00001\n", "Zenith Widget", ""), ("b", "", "Zenith Widget", "")],
        [("a", "uid: oth00001\n", "Other Co", "aliases: [Zenith Widget]\n"),
         ("b", "", "Zenith Widget", "")],
        [("a", "", "Zenith Widget", ""),
         ("b", "uid: oth00001\n", "Other Co", "aliases: [Zenith Widget]\n")],
    ],
    ids=["uidless-first", "uid-first", "alias-first", "alias-last"],
)
def test_a_name_shared_with_a_page_without_a_uid_is_escalated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_mode: bool, pages: list[Any]
) -> None:
    root = _seed_root(tmp_path, "kb", [_NOTE + "\n"])
    for stem, uid_line, name, aliases in pages:
        (root / "wiki" / f"{stem}.md").write_text(
            f"---\n{uid_line}type: company\nname: {name}\n{aliases}access: internal\n---\n\n"
            "Original body line.\n"
        )
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)

    assert _run(root, monkeypatch, batch_mode) == 0

    for stem in ("a", "b"):
        assert "Merged" not in (root / "wiki" / f"{stem}.md").read_text()
    assert "Last sentence of the note." in _questions(root)
    assert "Answering this question writes nothing to a page" in _questions(root)


def test_a_page_gone_between_two_merges_of_one_batch_keeps_the_second_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_root(
        tmp_path, "kb",
        ["Zenith Widget first note.\n", "Zenith Widget second note, the later one.\n"],
    )
    page = _page(root / "wiki", "zenith", "company", "uid: zen00001\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)

    merged: list[bool] = []
    real_read = batch._read_page_text

    def respond(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            merged.append(True)
        return _respond(params)

    def read(path: Path) -> str | None:
        # Gone once the first of the two merges has been made.
        return None if merged and path == page else real_read(path)

    monkeypatch.setattr(f"{__name__}._RESPONDER", respond)
    monkeypatch.setattr(batch, "_read_page_text", read)

    assert _run(root, monkeypatch, True) == 0
    assert page.exists()

    # The note is the one copy, and it is not in the committed queue.
    assert "the later one" not in _questions(root)
    (left,) = (root / "raw" / "sessions").glob("*.md")
    assert "the later one" in left.read_text()


def test_a_page_gone_before_a_held_batch_is_collected_keeps_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    _patch_uids(monkeypatch)
    text = "Acme Corp shipped a WidgetZ gadget. Write to zoe@home.example.com.\n"
    root = _seed_root(
        tmp_path, "k", ["Standalone fact about WidgetAlpha gadget.\n", text], with_acme=True
    )
    clock = _Clock(monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False)
    clock.slow(monkeypatch, "remove_file", 100.0)
    result = _apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 50)
    assert len(result.in_flight_refs) == 1
    (page,) = (root / "wiki").glob("*acme-corp.md")
    page.unlink()

    _collect(root, client, TokenUsage(), content_reader)

    assert _questions(root) == ""
    (left,) = (root / "raw" / "sessions").glob("*.md")
    assert left.read_text() == text
    holders = [
        p for p in root.rglob("*")
        if p.is_file() and ".git" not in p.parts and b"zoe@home" in p.read_bytes()
    ]  # fmt: skip
    assert holders == [left]
    # Its lease is over: the next run reads the note again.
    after = _apply(root, client, TokenUsage(), content_reader, deadline=None)
    assert not after.in_flight_refs and not list((root / "raw" / "sessions").glob("*.md"))


def test_a_damaged_held_batch_entry_keeps_the_raw_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    _patch_uids(monkeypatch)
    root = _seed_root(
        tmp_path, "k",
        ["Standalone fact about WidgetAlpha gadget.\n", "Acme Corp shipped a WidgetZ gadget.\n"],
        with_acme=True,
    )
    clock = _Clock(monkeypatch)
    client = _FakeClient(_scripted_responder, allow_sync=False)
    clock.slow(monkeypatch, "remove_file", 100.0)
    result = _apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 50)
    assert len(result.in_flight_refs) == 1
    left = sorted((root / "raw" / "sessions").glob("*.md"))
    # Only the merge action is damaged: the create beside it is whole, so the merge
    # branch alone has to keep the file.
    real_action = batch._action_from_json
    monkeypatch.setattr(
        batch,
        "_action_from_json",
        lambda data: None if data.get("kind") == "update" else real_action(data),
    )

    _collect(root, client, TokenUsage(), content_reader)

    assert sorted((root / "raw" / "sessions").glob("*.md")) == left


@pytest.mark.parametrize("held", [False, True], ids=["same-run", "collected"])
def test_a_note_about_two_pages_reaches_each_once_when_one_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, held: bool
) -> None:
    _patch_uids(monkeypatch)
    texts = ["Acme Corp and Zenith Widget both shipped.\n"]
    if held:
        texts.insert(0, "Standalone fact about WidgetAlpha gadget.\n")
    else:  # merges of one page by two notes are made one after the other, at the end
        texts.append("Acme Corp and Zenith Widget shipped again.\n")
    root = _seed_root(tmp_path, "k", texts, with_acme=True)
    (acme,) = (root / "wiki").glob("*acme-corp.md")
    zenith = _page(root / "wiki", "zenith", "company", "uid: zen00001\n")
    kept = zenith.read_bytes()
    clock = _Clock(monkeypatch)

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Existing page content" in user:
            if not held and zenith.exists():
                zenith.unlink()
            return json.dumps({"ops": [{"op": "append_section", "text": "Merged once."}]})
        return _scripted_responder(params) if "WidgetAlpha" in user else "[]"

    client = _FakeClient(respond)
    if held:
        with monkeypatch.context() as slow:
            clock.slow(slow, "remove_file", 100.0)
            deadline = time.monotonic() + 50
            result = _apply(root, client, TokenUsage(), content_reader, deadline=deadline)
        assert len(result.in_flight_refs) == 1
        zenith.unlink()
        _collect(root, client, TokenUsage(), content_reader)
    else:
        _apply(root, client, TokenUsage(), content_reader, deadline=None)
    assert "Merged once." not in acme.read_text()
    assert len(list((root / "raw" / "sessions").glob("*.md"))) == (1 if held else 2)

    zenith.write_bytes(kept)
    held = True  # the page stays from now on
    _apply(root, client, TokenUsage(), content_reader, deadline=None)
    notes = 1 if len(texts) == 2 and "WidgetAlpha" in texts[0] else 2
    for page in (acme, zenith):
        assert page.read_text().count("Merged once.") == notes
    assert not list((root / "raw" / "sessions").glob("*.md"))
