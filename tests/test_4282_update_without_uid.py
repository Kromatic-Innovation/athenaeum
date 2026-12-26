# SPDX-License-Identifier: Apache-2.0
"""A note about a page with no ``uid:`` reaches that page, or is kept (athenaeum#4282)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum.librarian import run
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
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
    return run(raw_store=store, wiki_store=store, store=store, batch_mode=batch, max_api_calls=20)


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


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize(
    ("uid", "aliases"),
    [("valid", "none"), ("blank", "none"), ("missing", "none"), ("valid", "blank"),
     ("valid", "odd")],
)
@pytest.mark.parametrize("kind", ["person", "company"])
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
