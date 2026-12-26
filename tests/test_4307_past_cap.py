# SPDX-License-Identifier: Apache-2.0
"""A person past the hint cap is asked about, not written unchecked (athenaeum#4307)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

from athenaeum import search, tiers
from athenaeum.librarian import run
from athenaeum.models import EntityAction
from athenaeum.person_hints import PERSON_HINT_MAX_CANDIDATES
from tests.test_batch_mode import (
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)

_SURNAMES = (
    "Vastrade Okonvar Brellis Cadorin Delmasse Everlin Farrowby Gantrell Hollisey "
    "Iverandt Jessamer Kettrick Lomaxen Merrivale"
).split()
_PEOPLE = {f"zq{i:06d}": f"Person{chr(97 + i)} {s}" for i, s in enumerate(_SURNAMES)}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(search, "_EF_LOADED", True)


def _note(count: int) -> str:
    names = list(_PEOPLE.values())[:count]
    return "Call notes.\n\n" + "\n\n".join(f"{name} reported on item {name}." for name in names)


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    batch: bool,
    *,
    note: str | None = None,
    pages: str = "wiki",
    files: dict[str, str] | None = None,
    aliases: dict[str, str] | None = None,
) -> tuple[Path, list[str]]:
    root = _seed_root(tmp_path, "kb", [note or _note(count)])
    (root / pages).mkdir(exist_ok=True)
    for uid, name in _PEOPLE.items():
        also = f"aliases: [{aliases[uid]}]\n" if aliases and uid in aliases else ""
        (root / pages / f"{uid}-person.md").write_text(
            f"---\nuid: {uid}\ntype: person\nname: {name}\n{also}access: internal\n---\n\n"
            f"# {name}\n\nOriginal body line.\n"
        )
    for relative, text in (files or {}).items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    merged: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        content = params["messages"][0]["content"]
        if "## Existing page content" in content:
            merged.append(content)
            return '{"ops": [{"op": "append_section", "text": "Merged."}]}'
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    store = _store_over(root)
    assert run(raw_store=store, wiki_store=store, store=store, batch_mode=batch) == 0
    return root, merged


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_people_past_the_cap_are_asked_about_and_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    count = PERSON_HINT_MAX_CANDIDATES + 2

    root, merged = _run(tmp_path, monkeypatch, count, batch)

    assert not merged
    asked = (root / "wiki" / "_pending_questions.md").read_text()
    assert asked.count("\n## [") == 1
    assert "names more people than are checked at once" in asked
    past = [n for n in list(_PEOPLE.values())[:count] if f"{n} reported on item" in asked]
    assert len(past) >= 2
    for page in (root / "wiki").glob("zq*.md"):
        assert "Merged." not in page.read_text()


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_note_at_the_cap_asks_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, _merged = _run(tmp_path, monkeypatch, PERSON_HINT_MAX_CANDIDATES, batch)

    assert not (root / "wiki" / "_pending_questions.md").exists()


_LAST = "zq000013"
_LAST_NAME = _PEOPLE[_LAST]
_FOURTEEN = PERSON_HINT_MAX_CANDIDATES + 2
_SCHEMA = {
    "wiki/_schema/types.md": "# Types\n\n| Type |\n|------|\n| person |\n| company |\n",
    "wiki/_schema/tags.md": "# Tags\n\n| Tag |\n|-----|\n| active |\n",
    "wiki/_schema/access-levels.md": "# Access\n\n| Level |\n|-------|\n| internal |\n",
}


def _asked(root: Path) -> str:
    return (root / "wiki" / "_pending_questions.md").read_text()


def _asked_about(root: Path) -> str:
    """The people a question says got nothing; its text may name others around them."""
    return _asked(root).split("written to the pages of: ")[1].split(". Answering")[0]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_person_the_relevance_policy_drops_is_not_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    policy = (
        "| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        f"| never | person | | {_LAST} |\n"
    )

    root, _merged = _run(
        tmp_path,
        monkeypatch,
        _FOURTEEN,
        batch,
        files={**_SCHEMA, "wiki/_schema/relevance-policy.md": policy},
    )

    assert _asked_about(root) == _PEOPLE["zq000012"]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_the_owner_named_late_is_checked_and_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, _merged = _run(
        tmp_path,
        monkeypatch,
        _FOURTEEN,
        batch,
        files={"athenaeum.yaml": f"owner:\n  uid: {_LAST}\n"},
    )

    assert _asked_about(root) == _PEOPLE["zq000012"]


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_passage_using_only_an_alias_reaches_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    later = "Later on, Quill Nickname resigned from the board."
    note = _note(_FOURTEEN) + "\n\n" + later

    root, _merged = _run(
        tmp_path, monkeypatch, _FOURTEEN, batch, note=note, aliases={_LAST: "Quill Nickname"}
    )

    assert later in _asked(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_person_the_name_match_misses_is_asked_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root, _merged = _run(
        tmp_path,
        monkeypatch,
        _FOURTEEN,
        batch,
        pages="people",
        files={"athenaeum.yaml": "person_registry:\n  root: people\n"},
    )

    assert f"{_LAST_NAME} reported" in _asked(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_every_part_of_a_long_question_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    lines = [
        f"{name} point {i}. " + "detail " * 200
        for i in range(4)
        for name in list(_PEOPLE.values())[:_FOURTEEN]
    ]
    note = "Call notes.\n\n" + "\n\n".join(lines)

    root, _merged = _run(tmp_path, monkeypatch, _FOURTEEN, batch, note=note)

    asked = _asked(root)
    assert "(part 2 of " in asked
    assert all(f"{_LAST_NAME} point {i}." in asked for i in range(4))


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_fact_in_the_paragraph_before_a_list_of_names_reaches_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    names = list(_PEOPLE.values())[:_FOURTEEN]
    note = "Resigned today:\n\n" + "\n".join(f"- {name}" for name in names) + "\n"

    root, _merged = _run(tmp_path, monkeypatch, _FOURTEEN, batch, note=note)

    assert "Resigned today:" in _asked(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_fact_in_the_paragraph_after_a_name_reaches_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    *names, last = list(_PEOPLE.values())[:_FOURTEEN]
    said = [f"{name}\n\nItem {i} is settled." for i, name in enumerate(names)]
    note = "\n\n".join([*said, f"{last}\n\nI am leaving in May."])

    root, _merged = _run(tmp_path, monkeypatch, _FOURTEEN, batch, note=note)

    assert "I am leaving in May." in _asked(root)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
def test_a_list_with_someone_unknown_keeps_the_line_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    names = [*list(_PEOPLE.values())[:_FOURTEEN], "Nobody Unfiled"]
    note = "Resigned today:\n\n" + "\n".join(f"- {name}" for name in names) + "\n"

    root, _merged = _run(tmp_path, monkeypatch, _FOURTEEN, batch, note=note)

    assert "Resigned today:" in _asked(root)


def test_a_loose_list_is_passed_over_to_the_text_on_each_side() -> None:
    content = "Resigned today:\n\n- Ana Brellis\n\n1. Quillon Vastrade\n\nEnd of May."

    _kept, asked = tiers.hold_past_cap(
        [_update("u", "Quillon Vastrade")],
        content,
        [("u", "Quillon Vastrade")],
        {},
        ["Ana Brellis"],
    )

    said = "".join(text for _at, text in asked["Quillon Vastrade"])
    assert said == content


def test_two_people_past_the_cap_with_one_name_keep_both_passages() -> None:
    content = "Old Alias left.\n\n" + "filler " * 300 + "\n\nOther Alias joined."

    _kept, asked = tiers.hold_past_cap(
        [_update("a", "Sam Rowe"), _update("b", "Sam Rowe")],
        content,
        [("a", "Sam Rowe"), ("b", "Sam Rowe")],
        {"a": ("Old Alias",), "b": ("Other Alias",)},
    )

    said = " ".join(text for _at, text in asked["Sam Rowe"])
    assert "Old Alias left." in said and "Other Alias joined." in said


def _update(uid: str, name: str) -> EntityAction:
    return EntityAction(
        kind="update",
        name=name,
        entity_type="",
        tags=[],
        access="",
        existing_uid=uid,
        observations="x",
    )


def test_what_one_question_cannot_hold_goes_into_more_and_none_is_lost() -> None:
    content = "\n\n".join(f"Quillon Vastrade point {i}. " + "detail " * 200 for i in range(30))

    kept, asked = tiers.hold_past_cap(
        [_update("u", "Quillon Vastrade"), _update("v", "Thornhollow")],
        content,
        [("u", "Quillon Vastrade")],
        {},
    )
    questions = tiers.left_out_escalations(kept, {}, "r", unchecked=asked)

    assert [a.name for a in kept] == ["Thornhollow"]
    assert len(questions) > 1
    said = " ".join(q.description for q in questions)
    assert all(f"point {i}." in said for i in range(30))
    assert said.count("detail") == content.count("detail")


def test_a_person_matched_another_way_gets_the_whole_note_into_the_question() -> None:
    _kept, asked = tiers.hold_past_cap(
        [_update("u", "Quillon Vastrade")], "Q.V. resigned.", [("u", "Quillon Vastrade")], {}
    )

    assert asked == {"Quillon Vastrade": [(0, "Q.V. resigned.")]}
