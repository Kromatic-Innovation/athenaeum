# SPDX-License-Identifier: Apache-2.0
"""A page that is private as a whole keeps its values, and nobody is asked about them
(athenaeum#4000 with athenaeum#4486).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests import test_page_rules as rules
from tests.privacy_support import (
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    note,
    page,
    seed,
)
from tests.test_page_rules import LABEL_RULE, MOVED, config, holding, move
from tests.test_page_rules_notes import Creating
from tests.test_privacy_questions import questions

cache = rules.cache

EMAIL = "bo.reed@home.example.com"
PHONE = "+1 415 555 0134"
QUEUE = "_pending_questions.md"
LIVE_AND_BATCH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])


def ada(label: str | None) -> str:
    text = page(PERSON_UID, "person", "Ada Quill", f"Her desk is by the door. Write to {EMAIL}.")
    fields = f"door_line: {json.dumps(['ext. 4', PHONE])}\n"
    if label is not None:
        fields += f"access: {label}\n"
    return text.replace("type: person\n", f"type: person\n{fields}")


def write_config(root: Path, *page_rules: Any) -> None:
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(*page_rules)), encoding="utf-8")


def nobody_asked(model: Model) -> bool:
    return model.asked == model.checked == []


@LIVE_AND_BATCH
def test_a_new_private_page_keeps_its_text_and_its_fields(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", config(LABEL_RULE))
    (root / "wiki" / PERSON_PAGE).unlink(missing_ok=True)
    note(root, 0, ada("personal"))
    model = Model({EMAIL: "clear", PHONE: "clear"})
    for _ in range(2):
        assert compile_store(root, model, monkeypatch, batch=batch) == 0
    text = (root / MOVED / PERSON_PAGE).read_text(encoding="utf-8")
    assert EMAIL in text and PHONE in text and "[sensitive:" not in text
    assert nobody_asked(model) and questions(root) == []
    assert {name.split("/")[0] for name in holding(root, EMAIL)} == {"vault"}


@LIVE_AND_BATCH
def test_a_new_private_page_the_librarian_writes_is_not_asked_about(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    class Quoting(Creating):
        def respond(self, params: dict[str, Any]) -> str:
            return super().respond(params).replace("zzlaternote", f"Anyone may write to {EMAIL}")

    root = seed(tmp_path / "k", config(LABEL_RULE))
    note(root, 0, "Bo Reed gave an address today.\n")
    model = Quoting({EMAIL: "clear"}, "Bo Reed")
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    (name,) = holding(root, EMAIL)
    assert name.startswith(MOVED) and nobody_asked(model) and questions(root) == []


def undecided(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: Model) -> Path:
    """A store without a page rule, where Ada's public page has two undecided values."""
    root = seed(tmp_path / "k", config())
    (root / "wiki" / PERSON_PAGE).unlink(missing_ok=True)
    note(root, 0, ada("personal"))
    assert compile_store(root, model, monkeypatch) == 0
    text = (root / "wiki" / PERSON_PAGE).read_text(encoding="utf-8")
    assert text.count("[sensitive:") == 2 and EMAIL not in text and PHONE not in text
    return root


def test_a_question_goes_with_its_page_and_comes_back_with_it(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = undecided(tmp_path, monkeypatch, Model({}))
    assert len(questions(root)) == 2
    write_config(root, LABEL_RULE)
    assert len(move(root).moved) == 1
    left = (root / "wiki" / QUEUE).read_text(encoding="utf-8")
    assert questions(root) == [] and "Quill" not in left and PERSON_UID not in left
    assert (root / MOVED / "_questions.md").read_text(encoding="utf-8").count("withheld") >= 2
    assert not [name for name in holding(cache, "withheld value, Ada Quill")]
    model = Model({EMAIL: "clear", PHONE: "clear"})
    assert compile_store(root, model, monkeypatch) == 0
    assert nobody_asked(model) and questions(root) == []
    # Whoever may read the location reads the values with the page.
    seen = rules.read(root, PERSON_UID, include_excluded=True)
    assert EMAIL in seen["body"] and PHONE in json.dumps(seen["frontmatter"])
    # The owner takes the page back, as the guide says.
    write_config(root)
    shutil.move(root / MOVED / PERSON_PAGE, root / "wiki" / PERSON_PAGE)
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert len(questions(root)) == 2
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert len(questions(root)) == 2


def test_nobody_is_asked_in_the_run_that_moves_the_page(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    silent = Model({})
    silent.answer = lambda items: "?"  # both values wait for a model
    root = undecided(tmp_path, monkeypatch, silent)
    assert questions(root) == []
    write_config(root, LABEL_RULE)
    model = Model({EMAIL: "clear"})
    assert compile_store(root, model, monkeypatch) == 0
    assert (root / MOVED / PERSON_PAGE).exists() and not (root / "wiki" / PERSON_PAGE).exists()
    assert nobody_asked(model) and questions(root) == []


def test_a_question_about_another_page_stays(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = undecided(tmp_path, monkeypatch, Model({}))
    note(root, 1, ada(None).replace(PERSON_UID, "cccc0009").replace("Ada Quill", "Bo Reed"))
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert len(questions(root)) == 4
    write_config(root, LABEL_RULE)
    move(root)
    left = questions(root)
    assert len(left) == 2 and all("Bo Reed (cccc0009)" in q.question for q in left)


@pytest.mark.parametrize("many", [2, 5], ids=["single-questions", "one-question"])
def test_a_question_goes_with_the_page_its_value_was_merged_into(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, many: int
) -> None:
    root = seed(tmp_path / "k", config())
    lines = "\n".join(f"- d{n}@mossreed.example.com" for n in range(many))
    note(root, 0, page("bbbb0001", "company", "Moss", lines))
    fern = page("bbbb0002", "company", "Fern", "Grows ferns.")
    note(root, 1, fern.replace("type: company\n", "type: company\naccess: personal\n"))
    assert compile_store(root, Model({}), monkeypatch) == 0
    old, new = root / "wiki" / "bbbb0001-moss.md", root / "wiki" / "bbbb0002-fern.md"
    taken = [line for line in old.read_text(encoding="utf-8").splitlines() if "- [" in line]
    new.write_text(new.read_text(encoding="utf-8") + "\n".join(["", *taken, ""]), encoding="utf-8")
    old.unlink()
    assert compile_store(root, Model({}), monkeypatch) == 0
    asked = questions(root)
    assert len(asked) == (1 if many > 3 else many)
    for question in asked:  # the page the value is on now, and no other
        said = question.entity + question.question + question.description
        assert "Fern (bbbb0002)" in question.entity and "Moss" not in said
        assert "Fern (bbbb0002)" in question.question
    ids = [question.id for question in asked]
    assert compile_store(root, Model({}), monkeypatch) == 0
    assert [question.id for question in questions(root)] == ids
    write_config(root, LABEL_RULE)
    assert len(move(root).moved) == 1
    left = (root / "wiki" / QUEUE).read_text(encoding="utf-8")
    assert questions(root) == [] and "Fern" not in left and "bbbb0002" not in left
    assert not holding(cache, "Fern (bbbb0002)")
