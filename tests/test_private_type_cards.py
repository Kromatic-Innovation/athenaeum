# SPDX-License-Identifier: Apache-2.0
"""A note of a type that is kept in a private location, and that is also about something
else: its own page is made there, the note is on a card there, and no word of it is public
(athenaeum#3174, with the cards of athenaeum#4490).

Every person, organisation and address here is invented.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import storage, stricter_note
from athenaeum.batch import collect_pending_batches
from athenaeum.decisions import list_pending_decisions
from athenaeum.models import TokenUsage
from athenaeum.storage.loading import load_config
from athenaeum.stricter_note import keep_label_and_pointers
from tests import test_batch_deadline_4159 as late
from tests import test_batch_mode as mode
from tests import test_page_rules as rules
from tests.privacy_support import COMPANY_PAGE, VAULT_ADAPTER, compile_store, note, opened, seed
from tests.store_support import wiki_index
from tests.test_batch_mode import _open_stores  # noqa: F401 - its stores end with the test
from tests.test_page_rules import config, git, holding
from tests.test_page_rules_notes import LATER, Creating
from tests.test_routed_type_pages import (
    ANOTHER,
    SAID,
    WHOLE,
    Answers,
    _never_public,
    _quick,
    _shown,
    both,
    store_with,
)

cache = rules.cache

NOTES = ("open", "shut", "typed")

BESIDE = SAID.replace("Neo Newcomer:", "Neo Newcomer of Larkspur Press:")
TWO = {**VAULT_ADAPTER, "drawer": {**VAULT_ADAPTER["vault"], "surface_root": "drawer"}}
ORDER = {
    "order": ["open", "internal", "confidential", "personal"],
    "unlabelled": "internal",
    "private_part": {"store": "drawer"},
}


@pytest.fixture()
def root(tmp_path: Path, cache: Path) -> Path:
    return store_with(tmp_path, WHOLE)


def _company(root: Path) -> str:
    return (root / "wiki" / COMPANY_PAGE).read_text(encoding="utf-8")


def _cards(root: Path) -> list[Path]:
    return sorted(root.rglob("stricter-note/*.md"))


def _queue(root: Path) -> str:
    queue = root / "wiki" / "_pending_questions.md"
    return queue.read_text(encoding="utf-8") if queue.exists() else ""


def _raws(root: Path) -> list[Path]:
    return sorted((root / "raw" / "sessions").glob("*.md"))


@both
def test_the_page_is_made_and_the_rest_is_on_a_card(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any, batch: bool
) -> None:
    caplog.set_level("INFO")
    before = _company(root)
    note(root, 0, BESIDE)
    assert compile_store(root, Answers(also=ANOTHER), monkeypatch, batch=batch) == 0

    [card] = _cards(root)
    assert card.is_relative_to(root / "vault")
    assert "Neo Newcomer of Larkspur Press" in card.read_text(encoding="utf-8")
    made = {name for name in holding(root, "zzkettle") if "stricter-note" not in name}
    assert len(made) == 1 and made.pop().startswith("vault/")
    assert not _raws(root)
    _never_public(root)
    # The page the note names gets one line that points to the card, and nothing else.
    added = _company(root).removeprefix(before.rstrip("\n")).strip()
    assert card.stem in added and len(added.splitlines()) == 1
    # The page that would have been new is not made, and the owner is told, without its name.
    assert not list((root / "wiki").glob("*glaze*"))
    assert _queue(root).count("## [") == 1 and card.stem in _queue(root)
    assert not re.search("glaze|newcomer", _queue(root), re.I)
    assert "zzkettle" not in caplog.text and "Glaze Method" not in caplog.text
    with opened(root) as store:
        assert "Glaze Method" in json.dumps(list_pending_decisions(store, include_sensitive=True))
        shut = list_pending_decisions(
            store, include_sensitive=True, vault_read_allowed=lambda _name: False
        )
        assert "Glaze Method" not in json.dumps(shut)


@both
def test_nobody_is_asked_when_a_line_on_a_page_says_it(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note(root, 0, BESIDE)
    assert compile_store(root, Answers(), monkeypatch, batch=batch) == 0
    [card] = _cards(root)
    assert card.stem in _company(root) and "## [" not in _queue(root)
    before = _company(root)
    compile_store(root, Answers(), monkeypatch, batch=batch)
    assert _company(root) == before and _cards(root) == [card]


@both
def test_the_type_comes_before_the_label(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """A note with both goes where its type goes, not to the location for labels."""
    root = store_with(tmp_path, WHOLE, adapters=TWO, labels=ORDER)
    note(root, 0, BESIDE.replace("type: person\n", "type: person\naccess: confidential\n"))
    assert compile_store(root, Answers(also=ANOTHER), monkeypatch, batch=batch) == 0
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"vault"}
    assert len(_cards(root)) == 1 and _cards(root)[0].stem in _company(root)
    [made] = (root / "vault").glob("*.md")
    assert "access: confidential" in made.read_text(encoding="utf-8")


@both
@pytest.mark.parametrize("text", ["I should plan the page first.\n", ""], ids=["plan", "empty"])
def test_the_note_waits_when_its_own_page_was_not_made(
    root: Path, monkeypatch: pytest.MonkeyPatch, text: str, batch: bool
) -> None:
    _quick(root)
    note(root, 0, BESIDE)
    compile_store(root, Answers(also=ANOTHER, page=text), monkeypatch, batch=batch)
    assert len(_raws(root)) == 1 and "## [" not in _queue(root)
    _never_public(root)
    compile_store(root, Answers(also=ANOTHER), monkeypatch, batch=batch)
    [card] = _cards(root)  # the same card, and now the owner is told
    assert not _raws(root) and _company(root).count(card.stem) == 1
    assert _queue(root).count("## [") == 1 and card.stem in _queue(root)


@both
def test_a_card_that_cannot_be_written_changes_no_page(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    def full(*_a: Any, **_k: Any) -> str:
        raise OSError(28, "No space left on device")

    before = _company(root)
    note(root, 0, BESIDE)
    with monkeypatch.context() as patched:
        patched.setattr(stricter_note, "keep_note_card", full)
        compile_store(root, Answers(also=ANOTHER), patched, batch=batch)
    assert _company(root) == before and "## [" not in _queue(root)
    assert {name.split("/")[0] for name in holding(root, "zzkettle")} == {"raw"}
    assert git(root, "log", "--all", "--format=%h", "-S", "zzkettle") == ""


@both
def test_a_labelled_note_with_a_private_page_and_a_question_is_finished(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """Its question goes onto its card, so it is no reason to keep the note."""
    rule = {"name": "own", "select": {"label": "personal"}, "to": {"store": "vault"}}
    root = seed(tmp_path / "k", config(rule, labels=ORDER, adapters=TWO), pages={})
    asked = "Neo Newcomer wrote.\n\nMailing address: 1 Example Street, Springfield, IL 62701.\n"
    note(root, 0, f"---\naccess: personal\n---\n\n{asked}")
    assert compile_store(root, Creating({}), monkeypatch, batch=batch) == 0
    assert {name.rsplit("/", 1)[0] for name in holding(root, LATER)} == {"vault/whole-pages"}
    assert not _raws(root)
    assert "Example Street" not in _queue(root)


def test_what_was_left_out_is_told_when_a_later_run_collects_the_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any
) -> None:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    mode._patch_uids(monkeypatch)
    model = Answers(also=ANOTHER)
    root = mode._seed_root(tmp_path, "m", [SAID], with_acme=True)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config(routes=[WHOLE])), encoding="utf-8")
    client = mode._FakeClient(model.respond, allow_sync=False, never_end=False)
    real, ends = client.batches.create, []

    def create(**kwargs: Any) -> Any:
        ends.append(None)
        client.batches._never_end = len(ends) > 1  # the second request, for the page, waits
        return real(**kwargs)

    client.batches.create = create  # type: ignore[method-assign]
    sent = late._apply(root, client, TokenUsage(), content_reader, deadline=time.monotonic() + 5)
    assert len(sent.in_flight_refs) == 1 and "## [" not in _queue(root)
    client.batches._never_end = False
    with opened(root) as store:
        out = collect_pending_batches(
            wiki_index(root / "wiki", reader=content_reader), store, client,
            ["person", "concept"], mode.FALLBACK_TAGS, mode.FALLBACK_ACCESS,
            usage=TokenUsage(), config=load_config(root), max_api_calls=100,
            sleep=lambda s: None,
        )  # fmt: skip
    assert out.collected_refs == sent.in_flight_refs
    [card] = _cards(root)
    assert "Glaze Method" in card.read_text(encoding="utf-8")
    assert _queue(root).count("## [") == 1 and card.stem in _queue(root)


def test_with_labels_alone_open_notes_are_shown_without_the_list_of_this_machine(
    tmp_path: Path, cache: Path
) -> None:
    """Whose page a note is about matters only where a rule keeps whole pages private."""
    root = seed(tmp_path / "k", config(labels=ORDER, adapters=TWO), pages={})
    folder = root / "raw" / "sessions"
    (folder / "open.md").write_text("Plain.\n", encoding="utf-8")
    (folder / "shut.md").write_text("---\naccess: personal\n---\nx\n", encoding="utf-8")
    (folder / "typed.md").write_text(SAID, encoding="utf-8")  # no setting names its type
    shown = {name: _shown(root, f"sessions/{name}.md", allowed=False) for name in NOTES}
    assert shown == {"open": True, "shut": False, "typed": True}
    assert _shown(root, "sessions/shut.md", allowed=True) is True


def test_a_page_made_again_keeps_its_pointers_without_a_rule_for_labels(tmp_path: Path) -> None:
    page = tmp_path / "auto-kettle.md"
    pointer = storage.note_pointer("a" * 32)
    page.write_text(f"---\nname: Kettle\n---\n\nOld.\n\n{pointer}\n", encoding="utf-8")
    assert pointer in keep_label_and_pointers(page, "---\nname: Kettle\n---\n\nNew.\n", None)


class Unfinished(Answers):
    """An answer that gives no page: cut off before a word of it, or a name that is an address."""

    def __init__(self, how: str) -> None:
        super().__init__(page=CUT_OFF if how == "cut-off" else None)
        self.how = how

    def respond(self, params: dict[str, Any]) -> str:
        answer = super().respond(params)
        if self.how == "address" and answer.startswith("[{"):
            return answer.replace("Neo Newcomer", "neo.newcomer@home.example.com")
        return answer


CUT_OFF = "(cut off)"
BY_RULE = {"name": "people", "select": {"page_type": "person"}, "to": {"store": "vault"}}


@both
@pytest.mark.parametrize("by", ["route", "rule"])
@pytest.mark.parametrize("how", ["cut-off", "address"])
def test_a_note_no_page_can_be_made_of_is_quoted_in_no_public_file(
    tmp_path: Path, cache: Path, monkeypatch: pytest.MonkeyPatch, how: str, by: str, batch: bool
) -> None:
    message = mode._msg

    def cut(text: str, **over: Any) -> Any:
        if text == CUT_OFF:
            return message("", **{**over, "stop_reason": "max_tokens"})
        return message(text, **over)

    monkeypatch.setattr(mode, "_msg", cut)
    cfg = config(BY_RULE, history="git") if by == "rule" else config(routes=[WHOLE], history="git")
    root = seed(tmp_path / "k", cfg, pages={})
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "start"]):
        git(root, *command)
    note(root, 0, SAID)
    for _ in range(2):
        assert compile_store(root, Unfinished(how), monkeypatch, batch=batch) == 0
    for word in ("zzkettle", "Neo Newcomer", "neo.newcomer"):
        assert {name.split("/")[0] for name in holding(root, word)} <= {"raw", "vault"}
        assert git(root, "log", "--all", "--format=%h", "-S", word) == ""
    assert len(_raws(root)) == 1  # nothing was made of it, so it waits
