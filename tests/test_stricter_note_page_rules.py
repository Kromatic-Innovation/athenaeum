# SPDX-License-Identifier: Apache-2.0
"""One store with both a label order (athenaeum#4490) and a rule that keeps whole pages
private (athenaeum#4486)."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.models import parse_frontmatter
from athenaeum.remember import remember_write
from athenaeum.storage import load_config
from athenaeum.storage.raw_hold import make_raw_hold
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)
from tests.test_stricter_note import (
    BOTH,
    CONFIG,
    SENTINEL,
    _cards,
    _compile,
    _compile_as,
    _env,  # noqa: F401  (autouse)
    _merge_requests,
    _note,
    _page,
    _root,
    _store,
)

NEW = "Harrowgate Looms"
UNLABELLED = "Quillby unlabelled words"
REMEMBERED = "Ostermere remembered words"


def _config(key: str = "access", **librarian: Any) -> dict[str, Any]:
    cfg = copy.deepcopy(CONFIG)
    order = [*cfg["privacy"]["labels"]["order"], "personal"]
    cfg["privacy"]["labels"] = {**cfg["privacy"]["labels"], "key": key, "order": order}
    cfg["privacy"]["rules"] = [
        {"name": "private-pages", "select": {"label": "personal"}, "to": {"store": "vault"}}
    ]
    if librarian:
        cfg["librarian"] = librarian
    return cfg


@BOTH
@pytest.mark.parametrize("key", ["access", "sensitivity"])
def test_a_new_page_the_rule_picks_is_private_as_a_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, key: str
) -> None:
    note = f"---\n{key}: personal\n---\n\n{NEW} discussed {SENTINEL}.\n"
    root = _root(tmp_path, [note], _config(key))

    def respond(params: dict[str, Any]) -> str:
        if "## Entity to create" in params["messages"][0]["content"]:
            return f"# {NEW}\n\nThe board discussed {SENTINEL}.\n\n[^1]: src"
        found = {"name": NEW, "entity_type": "company", "tags": [], "access": "internal"}
        return json.dumps([{**found, "observations": f"Discussed {SENTINEL}."}])

    _compile_as(root, monkeypatch, batch, respond)

    (page,) = (root / "vault" / storage.WHOLE_PAGES_DIR).glob("*.md")
    text = page.read_text(encoding="utf-8")
    assert parse_frontmatter(text)[0][key] == "personal" and SENTINEL in text
    assert not _cards(root)
    for public in (root / "wiki").rglob("*.md"):
        said = public.read_text(encoding="utf-8")
        assert SENTINEL not in said and "[sensitive:stricter-note:" not in said, public.name


@BOTH
def test_a_looser_public_page_gets_the_card_and_the_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "personal")], _config())

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    (card,) = _cards(root)
    assert card.pointer in _page(root, "zq000001") and SENTINEL in card.value
    assert SENTINEL not in _page(root, "zq000001")


@pytest.mark.parametrize("switch", [True, False], ids=["hold-on", "hold-off"])
def test_both_holds(tmp_path: Path, switch: bool) -> None:
    """The page rule's hold follows the switch; a stricter note is held either way."""
    root = _root(tmp_path, [], _config(hold_unscreened_raw=switch))
    notes = {
        "stricter.md": "---\ntype: company\naccess: confidential\n---\nx\n",
        "picked.md": "---\ntype: company\naccess: personal\n---\nx\n",
        "unlabelled.md": "---\ntype: company\n---\nx\n",  # a rule may pick it
        "open.md": "---\ntype: company\naccess: open\n---\nx\n",
    }
    for name, text in notes.items():
        (root / "raw" / "sessions" / name).write_text(text, encoding="utf-8")
    names = [f"raw/sessions/{name}" for name in notes]

    held = make_raw_hold(lambda: storage.dir_view(root), load_config(root))(root, names)

    stricter = ["raw/sessions/stricter.md", "raw/sessions/picked.md"]
    assert set(stricter) <= set(held)
    if switch:
        assert "raw/sessions/unlabelled.md" in held
    else:
        assert held == stricter


@BOTH
@pytest.mark.parametrize("switch", [True, False], ids=["hold-on", "hold-off"])
def test_what_git_holds_after_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, switch: bool
) -> None:
    """Notes that reach ``raw/`` of a store with a history: stricter ones are never
    committed; one a page rule may pick is committed only with the switch off."""
    cfg = _config(hold_unscreened_raw=switch)
    cfg["storage"] = {k: v for k, v in cfg["storage"].items() if k != "history"}
    root = _root(tmp_path, [], cfg)
    broken = _note("zq000001", "confidential", extra="x: [\n")  # stays in raw/
    notes = {
        "20240411T120000Z-aabbcce0.md": broken,
        "20240411T120001Z-aabbcce1.md": _note("zq000002", "confidential"),
        "20240411T120002Z-aabbcce2.md": f"---\ntype: company\n---\n\n{UNLABELLED}\n",
    }
    for name, text in notes.items():
        (root / "raw" / "sessions" / name).write_text(text, encoding="utf-8")
    remember_write(
        _store(root),
        f"---\naccess: confidential\n---\n\n{REMEMBERED}\n",
        sources="user-stated:test",
    )

    _compile(root, monkeypatch, batch)

    history = subprocess.run(
        ["git", "log", "-p", "--all", "--", "raw"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert SENTINEL not in history and REMEMBERED not in history
    assert (UNLABELLED in history) is (not switch)
