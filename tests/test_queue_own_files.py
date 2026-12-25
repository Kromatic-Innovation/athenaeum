# SPDX-License-Identifier: Apache-2.0
"""A question acts only on files of its own store."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import answers, decisions, storage
from athenaeum.answers import ingest_answers
from athenaeum.pending_merges import parse_pending_merges, resolve_merge
from athenaeum.storage import load_config
from athenaeum.tiers import reresolve_open_questions


def _root(tmp_path: Path, config: str = "") -> Path:
    root = tmp_path / "knowledge"
    for part in ("wiki", "raw/sessions", "raw/auto-memory/scope"):
        (root / part).mkdir(parents=True, exist_ok=True)
    (root / "athenaeum.yaml").write_text(config, encoding="utf-8")
    return root


def _page(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nname: Note\n---\nThe build takes ten minutes.\n", encoding="utf-8")
    return path


def _open(root: Path) -> storage.StorageFacade:
    return storage.facade_for(root, load_config(root))


def _ask(root: Path, ref: str, answer: str) -> Path:
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        f'## [2026-01-02] Entity: "Build time" (from {ref})\n'
        "- [x] How long does the build take?\n\n"
        "**Conflict type**: factual\n"
        "**Description**: Two notes disagree.\n\n"
        f"{answer}\n",
        encoding="utf-8",
    )
    return pending


def _answer(root: Path, ref: str, answer: str = "forget_a") -> str:
    pending = _ask(root, ref, answer)
    store = _open(root)
    ingest_answers(pending, store)
    return pending.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "answer", ["forget_a", "deprecate: old", "the build takes five minutes"]
)
@pytest.mark.parametrize("how", ["absolute", "dotdot", "symlink", "store-settings"])
def test_a_file_that_is_not_the_stores_holds_the_question(
    how: str, answer: str, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    ref = {
        "absolute": str(other),
        "dotdot": "../../elsewhere/note.md",
        "symlink": "sessions/link.md",
        "store-settings": str(root / "athenaeum.yaml"),
    }[how]
    if how == "symlink":
        (root / "raw" / "sessions" / "link.md").symlink_to(other)
    if how == "store-settings":
        other = root / "athenaeum.yaml"
        other.write_text("# settings\n", encoding="utf-8")
    before = other.read_text(encoding="utf-8")

    left = _answer(root, ref, answer)

    assert other.read_text(encoding="utf-8") == before
    assert "**Write-back**: held" in left
    assert "is not a file of this store" in left


def _known_places(tmp_path: Path) -> dict[str, tuple[Path, str]]:
    root = tmp_path / "knowledge"
    outside = tmp_path / "declared"
    surface = tmp_path / "surface"
    outside.mkdir()
    surface.mkdir()
    _root(
        tmp_path,
        f"recall:\n  extra_intake_roots:\n    - {outside}\n"
        "storage:\n  adapters:\n    notes:\n      backing_store: markdown\n"
        f"      surface_root: {surface}\n",
    )
    return {
        "wiki": (root / "wiki" / "note.md", str(root / "wiki" / "note.md")),
        "raw": (root / "raw" / "sessions" / "note.md", "sessions/note.md"),
        "auto-memory": (root / "raw" / "auto-memory" / "scope" / "note.md", "scope/note.md"),
        "extra-root": (outside / "note.md", str(outside / "note.md")),
        "surface": (surface / "note.md", str(surface / "note.md")),
    }


@pytest.mark.parametrize("place", ["wiki", "raw", "auto-memory", "extra-root", "surface"])
def test_every_known_place_of_the_store_is_acted_on(place: str, tmp_path: Path) -> None:
    path, ref = _known_places(tmp_path)[place]
    _page(path)

    left = _answer(tmp_path / "knowledge", ref, "deprecate: old")

    assert "held" not in left
    assert "deprecated: true" in path.read_text(encoding="utf-8")


def test_a_symlinked_wiki_and_a_relative_root_are_the_stores_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    (tmp_path / "real-wiki").mkdir()
    root.mkdir()
    (root / "wiki").symlink_to(tmp_path / "real-wiki")
    (root / "athenaeum.yaml").write_text("", encoding="utf-8")
    page = _page(root / "wiki" / "note.md")
    monkeypatch.chdir(tmp_path)
    store = _open(Path("knowledge"))

    assert storage.question_may_act_on(store, page)
    assert storage.question_may_act_on(store, "knowledge/wiki/note.md")
    assert storage.question_may_act_on(store, tmp_path / "real-wiki" / "note.md")
    assert not storage.question_may_act_on(store, root / "athenaeum.yaml")
    assert not storage.question_may_act_on(store, "knowledge/wiki/../../x.md")


def test_another_spelling_on_a_case_insensitive_volume_is_the_same_file(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    page = _page(root / "wiki" / "note.md")
    alias = root / "WIKI" / "note.md"
    if not alias.exists():
        pytest.skip("case-sensitive volume")
    store = _open(root)

    assert page.exists() and storage.question_may_act_on(store, alias)


def test_a_deleted_source_is_not_reported_as_foreign(tmp_path: Path) -> None:
    root = _root(tmp_path)

    left = _answer(root, "sessions/gone.md", "deprecate: old")

    assert "is not a file of this store" not in left


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_a_merge_naming_a_file_of_no_store_is_refused(
    decision: str, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    own = _page(root / "wiki" / "note.md")
    other = _page(tmp_path / "elsewhere" / "note2.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        '## [2026-01-02] Merge: "note"\n'
        "- [ ] Merge 2 source memories into one wiki entry.\n\n"
        "**Confidence**: 0.90\n"
        "**Rationale**: the same subject\n"
        f"**Sources**:\n- {own}\n- {other}\n\n"
        "**Draft merged entry**:\n\n```\nmerged\n```\n",
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)
    before = (own.read_text(), other.read_text(), merges.read_text())

    result = resolve_merge(
        merges, pm.id, decision, store=_open(root)
    )

    assert (result["ok"], result["error_code"]) == (False, "source_outside_store")
    assert (own.read_text(), other.read_text(), merges.read_text()) == before


def test_a_listing_does_not_read_a_file_of_no_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    resolver = decisions.SubjectResolver(_open(root))

    assert resolver.page(str(other))["title"] != "Note"
    assert resolver.page(str(_page(root / "wiki" / "note.md")))["title"] == "Note"


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
def test_a_linked_memory_folder_is_the_stores_own(
    declared: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    memory = tmp_path / "claude" / "projects" / "p" / "memory"
    page = _page(memory / "note.md")
    link = tmp_path / "knowledge" / "raw" / "auto-memory" / "linked"
    config = (
        "storage:\n  intake_roots:\n    - link: raw/auto-memory/linked\n"
        f"      target: {memory}\n"
        if declared
        else ""
    )
    root = _root(tmp_path, config)
    link.symlink_to(memory)

    left = _answer(root, "linked/note.md", "deprecate: old")

    assert "held" not in left
    assert "deprecated: true" in page.read_text(encoding="utf-8")


def test_a_link_elsewhere_in_raw_is_not_the_stores_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    other = tmp_path / "elsewhere"
    page = _page(other / "note.md")
    root = _root(tmp_path)
    (root / "raw" / "auto-memory" / "linked").symlink_to(other)

    left = _answer(root, "linked/note.md")

    assert "is not a file of this store" in left
    assert page.exists()


def test_the_pass_goes_on_past_a_held_question(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    own = _page(root / "raw" / "sessions" / "own.md")
    pending = _ask(root, str(other), "deprecate: old")
    second = _ask(root, "sessions/own.md", "deprecate: old").read_text(encoding="utf-8")
    pending.write_text(
        "# Pending Questions\n\n"
        f'## [2026-01-02] Entity: "Other" (from {other})\n'
        "- [x] Which is right?\n\n**Conflict type**: factual\n"
        "**Description**: Two notes disagree.\n\ndeprecate: old\n\n---\n\n"
        + second.split("# Pending Questions\n\n", 1)[1],
        encoding="utf-8",
    )
    before = other.read_text(encoding="utf-8")

    ingest_answers(pending, _open(root))

    left = pending.read_text(encoding="utf-8")
    assert left.count("**Write-back**: held") == 1 and str(other) in left
    assert "Build time" not in left
    assert "deprecated: true" in own.read_text(encoding="utf-8")
    assert other.read_text(encoding="utf-8") == before
    notes = [p.read_text(encoding="utf-8") for p in (root / "raw" / "answers").glob("*.md")]
    # Each question leaves its provenance note; none copies the other file's text.
    assert len(notes) == 2 and not any("takes ten minutes" in n for n in notes)


def test_the_re_resolve_pass_leaves_such_a_question_open(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    _page(root / "raw" / "auto-memory" / "scope" / "note2.md")
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Build time" (from scope/note2.md)\n'
        "- [ ] Which is right?\n\n**Conflict type**: factual\n"
        "**Description**: Two notes disagree.\n"
        'Passage 1: "ten minutes"\nPassage 2: "five minutes"\n'
        f"Members involved: {other}, scope/note2.md\n",
        encoding="utf-8",
    )
    before = (pending.read_text(encoding="utf-8"), other.read_text(encoding="utf-8"))

    reresolve_open_questions(pending, client=None)
    reresolve_open_questions(pending, client=object())

    assert (pending.read_text(encoding="utf-8"), other.read_text(encoding="utf-8")) == before
    assert f"{other} is not a file of this store" in caplog.text


def test_a_notice_to_re_submit_does_not_read_a_file_of_no_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    own = _page(root / "wiki" / "note.md")
    other = _page(tmp_path / "elsewhere" / "note.md")
    pending = _ask(root, str(other), "add it to the build page")
    pending.write_text(
        pending.read_text(encoding="utf-8").replace(
            "**Conflict type**: factual\n",
            f"**Conflict type**: classification_failed\n**Compiled page**: {own}\n",
        ),
        encoding="utf-8",
    )

    ingest_answers(pending, _open(root))

    assert "is not a file of this store" in pending.read_text(encoding="utf-8")
    assert not (root / "raw" / "question-answers").exists()


@pytest.mark.parametrize(
    "answer", ["forget_a", "deprecate: old", "the build takes five minutes"]
)
def test_a_folder_swapped_after_the_check_is_not_written_through(
    answer: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    own = _page(root / "raw" / "sessions" / "note.md")
    other = _page(tmp_path / "elsewhere" / "note.md")
    before = other.read_text(encoding="utf-8")
    real = answers._writeback_source
    swapped: list[bool] = []

    def swap_then_write(*args: Any, **kwargs: Any) -> int:
        own.parent.rename(tmp_path / "moved")
        own.parent.symlink_to(other.parent)
        swapped.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(answers, "_writeback_source", swap_then_write)

    _answer(root, "sessions/note.md", answer)

    assert swapped == [True]
    assert other.read_text(encoding="utf-8") == before
