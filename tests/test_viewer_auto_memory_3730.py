"""Auto-memory ids resolve in the viewer corpus join (athenaeum#3730)."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum import _cmd_viewer
from athenaeum.viewer_corpus import (
    is_recorded_id,
    load_page_info,
    resolve_path,
)

RID = "auto-memory/proj-a/note.md"
GONE = "auto-memory/proj-a/gone.md"


def _kr(tmp_path: Path) -> Path:
    kr = tmp_path / "kr"
    (kr / "wiki").mkdir(parents=True)
    return kr


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


FM = '---\nname: Note title\ndescription: "A memory"\n---\n\nbody\n'


def test_plain_layout_resolves(tmp_path: Path) -> None:
    kr = _kr(tmp_path)
    f = _write(kr / "raw" / "auto-memory" / "proj-a" / "note.md", FM)
    info = load_page_info(RID, {}, knowledge_root=kr)
    assert info.resolved
    assert info.name == "Note title"
    assert info.description == "A memory"
    assert Path(info.path) == f.resolve()
    assert resolve_path(RID, wiki_root=kr / "wiki") == f.resolve()


def test_name_falls_back_to_stem(tmp_path: Path) -> None:
    kr = _kr(tmp_path)
    _write(kr / "raw" / "auto-memory" / "proj-a" / "note.md", "no frontmatter\n")
    info = load_page_info(RID, {}, knowledge_root=kr)
    assert info.resolved and info.name == "note" and info.description == ""


def test_missing_file_unresolved(tmp_path: Path) -> None:
    kr = _kr(tmp_path)
    (kr / "raw" / "auto-memory" / "proj-a").mkdir(parents=True)
    info = load_page_info(RID, {}, knowledge_root=kr)
    assert not info.resolved and info.path == "" and info.name == ""
    assert resolve_path(RID, wiki_root=kr / "wiki") is None
    assert load_page_info(RID, {}, knowledge_root=_kr(tmp_path / "other")).resolved is False


@pytest.mark.parametrize(
    "bad",
    [
        "auto-memory/../../etc/passwd.md",
        "auto-memory/../note.md",
        "auto-memory/proj-a/../note.md",
        "auto-memory/proj-a/sub/note.md",
        "auto-memory/proj-a/note.txt",
        "auto-memory//note.md",
        "auto-memory/.hidden/..md",
        "/auto-memory/proj-a/note.md",
        "auto-memory/pro j/note.md",
        "auto-memory/proj-a/.note.md",
        # `$` would match before a trailing newline; the pattern is `\Z`-anchored.
        "auto-memory/proj-a/note.md\n",
    ],
)
def test_traversal_and_malformed_refused(tmp_path: Path, bad: str) -> None:
    kr = _kr(tmp_path)
    _write(kr / "raw" / "auto-memory" / "proj-a" / "note.md", FM)
    assert not is_recorded_id(bad)
    assert resolve_path(bad, wiki_root=kr / "wiki") is None
    assert not load_page_info(bad, {}, knowledge_root=kr).resolved


def test_file_symlink_escaping_refused(tmp_path: Path) -> None:
    kr = _kr(tmp_path)
    secret = _write(tmp_path / "secret.md", FM)
    scope = kr / "raw" / "auto-memory" / "proj-a"
    scope.mkdir(parents=True)
    (scope / "note.md").symlink_to(secret)
    assert resolve_path(RID, wiki_root=kr / "wiki") is None
    assert not load_page_info(RID, {}, knowledge_root=kr).resolved


def _linked(tmp_path: Path, *, declare: bool) -> tuple[Path, Path]:
    kr = _kr(tmp_path)
    target = tmp_path / "outside" / "memdir"
    f = _write(target / "note.md", FM)
    (kr / "raw" / "auto-memory").mkdir(parents=True)
    (kr / "raw" / "auto-memory" / "proj-a").symlink_to(target)
    if declare:
        (kr / "athenaeum.yaml").write_text(
            "storage:\n  intake_roots:\n"
            f"    - link: raw/auto-memory/proj-a\n      target: {target}\n",
            encoding="utf-8",
        )
    return kr, f


def test_declared_symlinked_scope_resolves(tmp_path: Path) -> None:
    kr, f = _linked(tmp_path, declare=True)
    info = load_page_info(RID, {}, knowledge_root=kr)
    assert info.resolved and info.name == "Note title"
    assert resolve_path(RID, wiki_root=kr / "wiki") == f.resolve()


def test_undeclared_symlinked_scope_refused(tmp_path: Path) -> None:
    kr, _ = _linked(tmp_path, declare=False)
    assert not load_page_info(RID, {}, knowledge_root=kr).resolved
    assert resolve_path(RID, wiki_root=kr / "wiki") is None


def test_enrich_payload_resolves_auto_memory(tmp_path: Path) -> None:
    kr = _kr(tmp_path)
    _write(kr / "raw" / "auto-memory" / "proj-a" / "note.md", FM)
    payload = {
        "all_items": {RID: {"id": RID}, GONE: {"id": GONE}},
        "pushed_ids": [RID],
        "pulled_ids": [],
        "referenced_ids": [],
        "unknown_ids": [],
    }
    out = _cmd_viewer.enrich_payload(payload, wiki_root=kr / "wiki")
    rows = {p["id"]: p for p in _pages(out)}
    assert rows[RID]["resolved"] is True and rows[RID]["name"] == "Note title"
    assert rows[GONE]["resolved"] is False


def _pages(out: dict) -> list[dict]:
    pages = out.get("pages")
    assert isinstance(pages, list)
    return pages


def test_symlinked_raw_is_never_followed(tmp_path: Path) -> None:
    """A symlinked ``raw/`` is refused even when the file it leads to exists."""
    kr = _kr(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    _write(elsewhere / "auto-memory" / "proj-a" / "note.md", FM)
    (kr / "raw").symlink_to(elsewhere)
    assert resolve_path(RID, wiki_root=kr / "wiki") is None
    assert not load_page_info(RID, {}, knowledge_root=kr).resolved


def test_bare_ids_reject_trailing_newline() -> None:
    assert not is_recorded_id("0123abcd\n")
    assert not is_recorded_id("note.md\n")
    assert is_recorded_id("0123abcd") and is_recorded_id("note.md")
