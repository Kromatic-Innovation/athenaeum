# SPDX-License-Identifier: Apache-2.0
"""A question acts only on files of its own store."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import answer_ingest, corrections, decisions, storage
from athenaeum.answer_ingest import ingest_answers
from athenaeum.answers import parse_pending_questions
from athenaeum.intake import discover_auto_memory_files, discover_raw_files
from athenaeum.merge_resolution import _holding_sources, resolve_merge
from athenaeum.pending_merges import parse_pending_merges, render_block
from athenaeum.storage import facade as storage_facade
from athenaeum.storage import load_config
from athenaeum.tiers import reresolve_open_questions
from tests.store_support import scratch_store
from tests.test_reresolve_open_questions import _fake_client, _payload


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
    assert "is not a file a question may change" in left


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

    assert "is not a file a question may change" not in left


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

    assert "is not a file a question may change" in left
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

    reresolve_open_questions(pending, store=_open(root), client=None)
    reresolve_open_questions(pending, store=_open(root), client=object())

    after = pending.read_text(encoding="utf-8")
    assert before[0].split("\n\n", 1)[1].rstrip() in after and "**Write-back**: held" in after
    assert other.read_text(encoding="utf-8") == before[1]
    assert f"{other} is not a file a question may change" in caplog.text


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

    assert "is not a file a question may change" in pending.read_text(encoding="utf-8")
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
    real = answer_ingest._writeback_source
    swapped: list[bool] = []

    def swap_then_write(*args: Any, **kwargs: Any) -> int:
        own.parent.rename(tmp_path / "moved")
        own.parent.symlink_to(other.parent)
        swapped.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(answer_ingest, "_writeback_source", swap_then_write)

    _answer(root, "sessions/note.md", answer)

    assert swapped == [True]
    assert other.read_text(encoding="utf-8") == before


def _refused(tmp_path: Path, config: str = "") -> Any:
    root = _root(tmp_path, config)
    return root, storage.own_files(_open(root), config=load_config(root))


@pytest.mark.parametrize(
    "name",
    [
        "wiki/_calibration.jsonl",
        "wiki/_pending_merges.md",
        "wiki/_schema/policy.md",
        "wiki/_verdicts/s.jsonl",
        "wiki/principals.yaml",
        "wiki/.obsidian/app.md",
        "wiki/.git/config",
        "raw/answers/old.md",
        "raw/_stores/s1/m.md",
        "raw/sessions/notes.txt",
    ],
)
def test_the_stores_working_files_are_never_acted_on(name: str, tmp_path: Path) -> None:
    root, may_act = _refused(tmp_path)

    assert not may_act(_page(root / name))


def test_the_unscoped_notes_intake_reads_are_acted_on(tmp_path: Path) -> None:
    root, may_act = _refused(tmp_path)

    assert may_act(_page(root / "raw" / "auto-memory" / "_unscoped" / "n.md"))


def test_a_path_that_cannot_be_resolved_is_refused(tmp_path: Path) -> None:
    root, may_act = _refused(tmp_path)
    loop = root / "wiki" / "loop.md"
    loop.symlink_to(loop)

    assert not may_act(loop)


_VAULT = (
    "storage:\n  adapters:\n    v:\n      backing_store: markdown\n      sensitive: true\n"
    "      corpus_policy:\n        embedded: false\n        recallable: false\n"
    "        merge_eligible: false\n      surface_root: {where}\n"
)


@pytest.mark.parametrize("where", ["wiki/vault", "raw/vault", "elsewhere"])
def test_a_sensitive_location_is_refused_wherever_it_is(where: str, tmp_path: Path) -> None:
    place = tmp_path / "vault" if where == "elsewhere" else where
    root, may_act = _refused(tmp_path, _VAULT.format(where=place))

    assert not may_act(_page(root / place / "c.md"))


@pytest.mark.parametrize("entry", [".", ".."])
def test_an_intake_root_that_holds_the_store_is_not_one_of_its_places(
    entry: str, tmp_path: Path
) -> None:
    root, may_act = _refused(tmp_path, f"recall:\n  extra_intake_roots: ['{entry}']\n")
    beside = root / "notes.md" if entry == "." else tmp_path / "sibling.md"

    assert not may_act(_page(beside))


def test_the_check_is_built_once_for_a_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    pending = _ask(root, str(other), "deprecate: old")
    block = pending.read_text(encoding="utf-8").split("# Pending Questions\n\n", 1)[1]
    pending.write_text(
        "# Pending Questions\n\n"
        + "\n---\n\n".join(block.replace("Build time", f"B{n}") for n in range(5)),
        encoding="utf-8",
    )
    built: list[int] = []
    real = storage_facade._own_roots

    def counted(*args: Any) -> Any:
        built.append(1)
        return real(*args)

    monkeypatch.setattr(storage_facade, "_own_roots", counted)

    ingest_answers(pending, _open(root))

    assert len(built) == 1
    assert pending.read_text(encoding="utf-8").count("**Write-back**: held") == 5


def test_a_waived_question_about_another_file_is_archived(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    _answer(root, str(other), "deprecate: old")
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        pending.read_text(encoding="utf-8").replace(
            "**Write-back**: held", "**Write-back**: waived"
        ),
        encoding="utf-8",
    )

    ingest_answers(pending, _open(root))

    assert parse_pending_questions(pending) == []


def test_a_surviving_page_outside_the_store_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "survivor.md")
    (root / "wiki" / "u1-old.md").write_text(
        "---\nuid: u1\nname: Old\ntype: concept\nstatus: folded\nfolded_into: u2\n---\nx\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(corrections, "live_page", lambda *a, **k: (other, None))
    before = other.read_text(encoding="utf-8")

    left = _answer(root, "../wiki/u1-old.md", "the build takes five minutes")

    assert "**Write-back**: held" in left
    assert other.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "typed", ["**Write-back**: waived", "**Member paths**: {other}"], ids=["waived", "member"]
)
def test_a_line_typed_after_an_unclosed_fence_is_not_a_field(
    typed: str, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    _page(root / "raw" / "sessions" / "own.md")
    ref = str(other) if "waived" in typed else "sessions/own.md"
    answer = "deprecate: x\n```\n" + typed.format(other=other)

    left = _answer(root, ref, answer)

    if "waived" in typed:
        assert "**Write-back**: held" in left
    else:
        assert "is not a file a question may change" not in left


def test_a_refused_write_keeps_the_question_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    own = _page(root / "raw" / "sessions" / "note.md")
    other = _page(tmp_path / "elsewhere" / "note.md")
    real = answer_ingest._writeback_source

    def swap_then_write(*args: Any, **kwargs: Any) -> int:
        own.parent.rename(tmp_path / "moved")
        own.parent.symlink_to(other.parent)
        return real(*args, **kwargs)

    monkeypatch.setattr(answer_ingest, "_writeback_source", swap_then_write)

    left = _answer(root, "sessions/note.md", "deprecate: old")

    assert "moved since it was checked" in left
    assert len(parse_pending_questions(root / "wiki" / "_pending_questions.md")) == 1


def _open_question(root: Path, members: str) -> Path:
    pending = root / "wiki" / "_pending_questions.md"
    pending.write_text(
        "# Pending Questions\n\n"
        '## [2026-01-02] Entity: "Build time" (from scope/feedback_a.md)\n'
        "- [ ] Which is right?\n\n**Conflict type**: factual\n"
        "**Description**: Two notes disagree.\n"
        'Passage 1: "ten minutes"\nPassage 2: "five minutes"\n'
        f"Members involved: {members}\n",
        encoding="utf-8",
    )
    return pending


def test_a_folder_swapped_during_the_model_call_is_not_written_through(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    scope = root / "raw" / "auto-memory" / "scope"
    other = tmp_path / "elsewhere"
    for name in ("feedback_a.md", "feedback_b.md"):
        _page(scope / name)
        _page(other / name)
    pending = _open_question(root, "scope/feedback_a.md, scope/feedback_b.md")
    client = _fake_client(_payload("forget_a", confidence=0.99))
    reply = client.messages.create.return_value

    def swap(*_args: Any, **_kwargs: Any) -> Any:
        scope.rename(tmp_path / "moved")
        scope.symlink_to(other)
        return reply

    client.messages.create.side_effect = swap

    reresolve_open_questions(
        pending, store=_open(root), client=client, config={"resolve": {"auto_apply": True}}
    )

    assert sorted(p.name for p in other.iterdir()) == ["feedback_a.md", "feedback_b.md"]
    text = pending.read_text(encoding="utf-8")
    assert "- [ ]" in text and "moved since it was checked" in text


def test_a_question_left_open_says_why_once(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    _page(root / "raw" / "auto-memory" / "scope" / "feedback_a.md")
    pending = _open_question(root, f"{other}, scope/feedback_a.md")

    for _ in range(3):
        reresolve_open_questions(pending, store=_open(root), client=object())

    text = pending.read_text(encoding="utf-8")
    assert text.count("is not a file a question may change") == 1 and "- [ ]" in text


def test_a_merge_whose_source_moved_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    folder = root / "wiki" / "sub"
    first = _page(folder / "a.md")
    second = _page(root / "wiki" / "b.md")
    other = _page(tmp_path / "elsewhere" / "a.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="note",
            sources=[str(first), str(second)],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)
    real = storage.pin_checked

    def pin_then_swap(path: Path) -> None:
        real(path)
        if Path(path) == second and not folder.is_symlink():
            folder.rename(tmp_path / "moved")
            folder.symlink_to(other.parent)

    monkeypatch.setattr(storage, "pin_checked", pin_then_swap)
    before = (other.read_text(encoding="utf-8"), merges.read_text(encoding="utf-8"))

    result = resolve_merge(merges, pm.id, "reject", store=_open(root))

    assert (result["ok"], result["error_code"]) == (False, "source_moved")
    assert (other.read_text(encoding="utf-8"), merges.read_text(encoding="utf-8")) == before


def test_the_sensitive_locations_are_also_read_from_the_settings(tmp_path: Path) -> None:
    root = _root(tmp_path, _VAULT.format(where="wiki/vault"))
    page = _page(root / "wiki" / "vault" / "c.md")

    with scratch_store(root) as plain:  # opened with no vault of its own
        assert not storage.question_may_act_on(plain, page, config=load_config(root))


def test_a_sensitive_location_the_store_was_opened_with_stays_refused(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path, _VAULT.format(where="wiki/vault"))
    page = _page(root / "wiki" / "vault" / "c.md")

    assert not storage.question_may_act_on(_open(root), page, config={})


_RAW_NAMES = [
    "raw/sessions/a.md",
    "raw/sessions/_x.md",
    "raw/sessions/MEMORY.md",
    "raw/sessions/sub/_y.md",
    "raw/sessions/_sub/g.md",
    "raw/_custom/c.md",
    "raw/_custom/_c.md",
    "raw/answers/d.md",
    "raw/_stores/s1/e.md",
    "raw/skip-me/f.md",
    "raw/_skip/f.md",
    "raw/top.md",
    "raw/_top.md",
    "raw/auto-memory/scope/_x.md",
    "raw/auto-memory/scope/feedback_n.md",
    "raw/auto-memory/scope/MEMORY.md",
    "raw/auto-memory/_unscoped/u.md",
    "raw/auto-memory/_scope/s.md",
]


def test_a_question_acts_on_exactly_what_intake_reads(tmp_path: Path) -> None:
    root = _root(tmp_path, "librarian:\n  non_intake_sources: [skip-me, _skip]\n")
    for name in _RAW_NAMES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\nname: n\nmetadata:\n  type: feedback\n---\nA note.\n", encoding="utf-8"
        )
    config = load_config(root)
    store = _open(root)
    reader = storage.content_reader_for(root, config)

    with storage.acting_as(storage.Caller.system("cli")):
        read = {f.path for f in discover_raw_files(store, config, reader=reader)}
        read |= {
            f.path for f in discover_auto_memory_files(store, config=config, reader=reader)
        }
        may_act = storage.own_files(store, config=config)
        acted = {name for name in _RAW_NAMES if may_act(root / name)}

    seen = {name for name in _RAW_NAMES if root / name in read}
    # One more than discovery: a note directly in raw/ is a raw memory that a
    # question may still annotate. The engine's own files there start ``_``.
    assert acted == seen | {"raw/top.md"}
    assert "raw/_custom/c.md" in seen and "raw/auto-memory/scope/_x.md" in seen


@pytest.mark.parametrize("name", ["raw/sessions/.h.md", "raw/.hid/b.md"])
def test_a_dot_name_is_refused_even_where_intake_would_read_it(
    name: str, tmp_path: Path
) -> None:
    root, may_act = _refused(tmp_path)

    assert not may_act(_page(root / name))


@pytest.mark.parametrize("root_name", ["raw/_stores/s1", "wiki/_schema", "raw/answers"])
def test_an_intake_root_inside_the_store_opens_nothing_the_store_closes(
    root_name: str, tmp_path: Path
) -> None:
    config = f"recall:\n  extra_intake_roots: ['{root_name}']\n"
    (tmp_path / "knowledge" / root_name).mkdir(parents=True)
    root, may_act = _refused(tmp_path, config)

    assert not may_act(_page(root / root_name / "n.md"))


@pytest.mark.parametrize("name", ["x" * 300 + ".md", "a\x00b.md"], ids=["long", "nul"])
def test_a_source_name_the_system_cannot_hold_holds_that_question_only(
    name: str, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    own = _page(root / "raw" / "sessions" / "own.md")
    pending = _ask(root, f"sessions/{name}", "deprecate: old")
    second = _ask(root, "sessions/own.md", "deprecate: old").read_text(encoding="utf-8")
    pending.write_text(
        "# Pending Questions\n\n"
        f'## [2026-01-02] Entity: "Other" (from sessions/{name})\n'
        "- [x] Which is right?\n\n**Conflict type**: factual\n"
        "**Description**: Two notes disagree.\n\ndeprecate: old\n\n---\n\n"
        + second.split("# Pending Questions\n\n", 1)[1],
        encoding="utf-8",
    )

    ingest_answers(pending, _open(root))

    left = pending.read_text(encoding="utf-8")
    assert left.count("**Write-back**: held") == 1 and "Build time" not in left
    assert "deprecated: true" in own.read_text(encoding="utf-8")


def test_a_held_question_offers_the_way_out(tmp_path: Path) -> None:
    root = _root(tmp_path)

    left = _answer(root, str(_page(root / "raw" / "sessions" / "notes.txt")))

    assert "is not a file a question may change" in left
    assert 'change "held" to "waived"' in left


def test_a_file_named_through_a_link_leaves_the_reason_in_the_question(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    other = tmp_path / "elsewhere"
    _page(other / "note.md")
    (root / "raw" / "auto-memory" / "other").symlink_to(other)
    pending = _open_question(root, "other/note.md, scope/feedback_a.md")

    reresolve_open_questions(pending, store=_open(root), client=object())

    assert "is not a file a question may change" in pending.read_text(encoding="utf-8")


def test_a_second_folder_swapped_leaves_the_first_page_unmarked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path)
    first = _page(root / "wiki" / "a.md")
    folder = root / "wiki" / "sub"
    second = _page(folder / "b.md")
    other = _page(tmp_path / "elsewhere" / "b.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="note",
            sources=[str(first), str(second)],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)
    real = storage.refuse_if_any_moved

    def swap_then_compare() -> None:
        if not folder.is_symlink():
            folder.rename(tmp_path / "moved")
            folder.symlink_to(other.parent)
        real()

    monkeypatch.setattr(storage, "refuse_if_any_moved", swap_then_compare)
    before = first.read_text(encoding="utf-8")

    result = resolve_merge(merges, pm.id, "reject", store=_open(root))

    assert result["error_code"] == "source_moved"
    assert result["message"].endswith("nothing was applied")
    assert first.read_text(encoding="utf-8") == before


def test_a_move_between_two_writes_says_what_was_written(tmp_path: Path) -> None:
    first = _page(tmp_path / "a.md")
    folder = tmp_path / "sub"
    second = _page(folder / "b.md")

    @_holding_sources
    def two_writes() -> dict:
        for path in (first, second):
            storage.pin_checked(path)
        storage.refuse_if_moved(first)
        folder.rename(tmp_path / "moved")
        folder.symlink_to(tmp_path)
        storage.refuse_if_moved(second)
        return {"ok": True}

    result = two_writes()

    assert result["message"].endswith(f"already written: {first}")


def test_a_merge_that_swallowed_the_refusal_is_not_reported_as_done(
    tmp_path: Path,
) -> None:
    page = _page(tmp_path / "sub" / "a.md")

    @_holding_sources
    def swallows() -> dict:
        storage.pin_checked(page)
        (tmp_path / "sub").rename(tmp_path / "moved")
        (tmp_path / "sub").symlink_to(tmp_path)
        try:
            storage.refuse_if_moved(page)
        except storage.ConflictError:
            pass
        return {"ok": True}

    assert swallows()["error_code"] == "source_moved"


@pytest.mark.parametrize(
    "source", ["/", ".", "a\\b.md", "x" * 300 + ".md", "a\x00b.md"]
)
def test_a_merge_source_that_names_no_file_can_only_be_rejected(
    source: str, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    own = _page(root / "wiki" / "note.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="note",
            sources=[str(own), source],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)
    before = own.read_text(encoding="utf-8")

    approved = resolve_merge(merges, pm.id, "approve", store=_open(root))
    rejected = resolve_merge(merges, pm.id, "reject", store=_open(root))

    assert (approved["ok"], approved["error_code"]) == (False, "source_unusable")
    assert rejected["ok"]
    assert parse_pending_merges(merges)[0].resolved
    assert own.read_text(encoding="utf-8") == before


def test_a_source_that_names_a_folder_holds_the_question(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "raw" / "sessions" / "adir.md").mkdir()

    left = _answer(root, "sessions/adir.md/", "deprecate: old")

    assert "**Write-back**: held" in left


@pytest.mark.parametrize("where", [0, 1, 2])
def test_a_reject_with_one_unusable_source_is_recorded_on_the_two_good_pages(
    where: int, tmp_path: Path
) -> None:
    root = _root(tmp_path)
    good = [_page(root / "wiki" / "one.md"), _page(root / "wiki" / "two.md")]
    for page in good:
        page.write_text(f"---\nname: {page.stem}\n---\nbody\n", encoding="utf-8")
    sources = [str(p) for p in good]
    sources.insert(where, "a\\b.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="one",
            sources=sources,
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)

    assert resolve_merge(merges, pm.id, "reject", store=_open(root))["ok"]

    assert "merge_rejected_with:\n- two\n" in good[0].read_text(encoding="utf-8")
    assert "merge_rejected_with:\n- one\n" in good[1].read_text(encoding="utf-8")


def test_a_source_too_long_as_a_whole_path_can_still_be_rejected(tmp_path: Path) -> None:
    root = _root(tmp_path)
    own = _page(root / "wiki" / "note.md")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="note",
            sources=[str(own), "/".join(["abcdefgh"] * 700) + ".md"],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)

    approved = resolve_merge(merges, pm.id, "approve", store=_open(root))
    rejected = resolve_merge(merges, pm.id, "reject", store=_open(root))

    assert (approved["ok"], approved["error_code"]) == (False, "source_unusable")
    assert rejected["ok"]


def test_an_answer_to_a_linked_source_changes_the_file_the_link_leads_to(
    tmp_path: Path,
) -> None:
    root = _root(tmp_path)
    real = _page(root / "raw" / "sessions" / "real.md")
    link = root / "raw" / "sessions" / "link.md"
    link.symlink_to(real)

    _answer(root, "sessions/link.md", "deprecate: old")

    assert link.is_symlink()
    assert "deprecated" in real.read_text(encoding="utf-8")


def test_a_rejection_is_not_recorded_on_a_file_outside_the_store(tmp_path: Path) -> None:
    root = _root(tmp_path)
    other = _page(tmp_path / "elsewhere" / "note.md")
    good = [root / "wiki" / "one.md", root / "wiki" / "two.md"]
    for page in good:
        page.write_text(f"---\nname: {page.stem}\n---\nbody\n", encoding="utf-8")
    merges = root / "wiki" / "_pending_merges.md"
    merges.write_text(
        "# Pending Merges\n\n"
        + render_block(
            merge_target_name="one",
            sources=[str(other), str(good[0]), str(good[1]), "a\\b.md"],
            rationale="r",
            draft_merged_body="d",
            confidence=0.9,
            created_at="2026-01-02",
        ),
        encoding="utf-8",
    )
    (pm,) = parse_pending_merges(merges)
    before = other.read_text(encoding="utf-8")

    assert resolve_merge(merges, pm.id, "reject", store=_open(root))["ok"]

    assert other.read_text(encoding="utf-8") == before
    assert "merge_rejected_with:\n- two\n" in good[0].read_text(encoding="utf-8")
    assert "merge_rejected_with:\n- one\n" in good[1].read_text(encoding="utf-8")
