# SPDX-License-Identifier: Apache-2.0
"""A stricter note stays off a looser page, which points to it (athenaeum#4490)."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest
import yaml

from athenaeum import embedding
from athenaeum.storage import load_config
from athenaeum.config_core import StorageConfigError
from athenaeum.librarian import run
from athenaeum.models import parse_frontmatter
from athenaeum.page_labels import may_join
from athenaeum.storage.routing import configured_routes
from athenaeum.storage.withheld import card_from, read_locations
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

SENTINEL = "QUARTZHERON"
ORDER = ["open", "internal", "confidential"]
LABELS = {"order": ORDER, "unlabelled": "internal", "private_part": {"store": "vault"}}
CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backing_store": "markdown",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {
                    "embedded": False,
                    "recallable": False,
                    "merge_eligible": False,
                },
            }
        },
    },
    "privacy": {"labels": LABELS},
}
BOTH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])

_PAGES = {
    "zq000001": ("Thornhollow", "access: internal\n"),
    "zq000002": ("Vantor Mills", "access: confidential\n"),
    "zq000003": ("Okonvar Press", "access: mystery\n"),
    "zq000004": ("Brackenfold", ""),
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)


def _note(uid: str, label: str | None, *, extra: str = "") -> str:
    name = _PAGES[uid][0]
    access = "" if label is None else f"access: {label}\n"
    return (
        f"---\nuid: {uid}\ntype: company\nname: {name}\n{access}{extra}---\n\n"
        f"The board of {name} discussed {SENTINEL}.\n\nIt stays between us.\n"
    )


def _root(tmp_path: Path, notes: list[str], config: dict[str, Any] | None = CONFIG) -> Path:
    root = _seed_root(tmp_path, "kb", notes)
    for uid, (name, access) in _PAGES.items():
        (root / "wiki" / f"{uid}-{name.split()[0].lower()}.md").write_text(
            f"---\nuid: {uid}\ntype: company\nname: {name}\n{access}"
            f"created: '2026-08-20'\nupdated: '2026-08-20'\n---\n\n# {name}\n\nBody.\n"
        )
    if config is not None:
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    return root


def _compile(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> list[str]:
    """Run a compile; what was asked of the model."""
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        asked.append(user)
        if "## Existing page content" in user:
            added = SENTINEL if SENTINEL in user else "nothing"
            return json.dumps({"ops": [{"op": "append_section", "text": f"Heard: {added}."}]})
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    assert run(_store_over(root), batch_mode=batch) == 0
    return asked


def _page(root: Path, uid: str) -> str:
    return next((root / "wiki").glob(f"{uid}-*.md")).read_text()


def _labels(root: Path) -> dict[str, Any]:
    return {uid: parse_frontmatter(_page(root, uid))[0].get("access", "-") for uid in _PAGES}


def _cards(root: Path) -> list[Any]:
    found = sorted((root / "vault").rglob("stricter-note/*.md"))
    return [card_from(p.read_text(), "stricter-note") for p in found]


def _outside(root: Path) -> str:
    """Every file outside the private location and raw/."""
    return "\n".join(
        p.read_text(errors="replace")
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).parts[0] not in ("vault", "raw", ".git")
    )


def _merge_requests(asked: list[str]) -> list[str]:
    return [a for a in asked if "## Existing page content" in a]


def test_may_join() -> None:
    for i, note in enumerate(ORDER):
        for j, page in enumerate(ORDER):
            assert may_join(note, page, ORDER) is (i <= j)
    for unknown in (None, "mystery", ""):
        assert may_join(unknown, "confidential", ORDER) is True
        assert may_join(unknown, "internal", ORDER) is False
        assert may_join("open", unknown, ORDER) is False


@BOTH
@pytest.mark.parametrize(
    "label", ["confidential", "mystery", "[a, b]"], ids=["stricter", "unknown", "list"]
)
def test_a_stricter_note_is_kept_off_the_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    label: str,
) -> None:
    note = _note("zq000001", label)
    root = _root(tmp_path, [note])
    before = _labels(root)
    caplog.set_level(logging.DEBUG)

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    assert SENTINEL not in _outside(root)
    assert SENTINEL not in caplog.text
    assert _labels(root) == before
    [card] = _cards(root)
    assert card.value.strip() == note.strip()
    assert card.pages
    assert _page(root, "zq000001").count(card.pointer) == 1
    assert not list((root / "raw").rglob("*.md"))


@BOTH
def test_a_page_with_an_unknown_label_accepts_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000003", "open")])

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    assert SENTINEL not in _outside(root)
    assert _page(root, "zq000003").count(_cards(root)[0].pointer) == 1


@BOTH
@pytest.mark.parametrize(
    "uid,label",
    [
        ("zq000001", "internal"),
        ("zq000001", "open"),
        ("zq000001", None),
        ("zq000002", "confidential"),
        ("zq000002", "mystery"),
        ("zq000004", "internal"),
    ],
)
def test_a_note_no_stricter_than_the_page_joins_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, uid: str, label: str | None
) -> None:
    root = _root(tmp_path, [_note(uid, label)])
    before = _labels(root)

    asked = _compile(root, monkeypatch, batch)

    assert len(_merge_requests(asked)) == 1
    assert SENTINEL in _page(root, uid)
    assert not _cards(root)
    assert _labels(root) == before


@BOTH
def test_compiling_the_same_note_twice_keeps_one_copy_and_one_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = _note("zq000001", "confidential")
    root = _root(tmp_path, [note])
    raw = next((root / "raw").rglob("*.md"))

    _compile(root, monkeypatch, batch)
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(note)
    _compile(root, monkeypatch, batch)

    [card] = _cards(root)
    assert _page(root, "zq000001").count(card.pointer) == 1


@BOTH
def test_a_note_that_cannot_be_kept_privately_stays_in_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    (root / "vault").write_text("not a directory")
    page = _page(root, "zq000001")

    asked: list[str] = []
    try:
        asked = _compile(root, monkeypatch, batch)
    except AssertionError:
        pass  # a run with a failed file exits non-zero

    assert not _merge_requests(asked)
    assert _page(root, "zq000001") == page
    assert list((root / "raw").rglob("*.md"))


@BOTH
def test_without_labels_the_note_joins_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {"storage": CONFIG["storage"]}
    root = _root(tmp_path, [_note("zq000001", "confidential")], config)

    asked = _compile(root, monkeypatch, batch)

    assert len(_merge_requests(asked)) == 1
    assert SENTINEL in _page(root, "zq000001")
    assert not (root / "vault").exists()


@BOTH
def test_a_structured_note_does_not_change_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = _note("zq000001", "confidential", extra=f"description: {SENTINEL}\n")
    root = _root(tmp_path, [note])
    before = _labels(root)

    _compile(root, monkeypatch, batch)

    assert SENTINEL not in _outside(root)
    assert _labels(root) == before


def test_the_card_is_where_a_reader_looks(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    assert read_locations("stricter-note", load_config(root)) == ("vault",)


@pytest.mark.parametrize(
    "private_part",
    [{"store": "nowhere"}, {"store": "wiki-markdown-embedded"}, {}, {"store": ""}],
)
def test_a_private_part_that_is_not_private_is_refused(
    tmp_path: Path, private_part: dict[str, str]
) -> None:
    config = {**CONFIG, "privacy": {"labels": {**LABELS, "private_part": private_part}}}
    (tmp_path / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    with pytest.raises(StorageConfigError):
        configured_routes(load_config(tmp_path))
