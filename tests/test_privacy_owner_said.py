# SPDX-License-Identifier: Apache-2.0
"""What the owner said about a withheld value holds, and only the owner can say it
(athenaeum#4000, athenaeum#4001).

Every person, organisation and address here is invented."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

import pytest

from athenaeum import doctor, privacy_questions
from athenaeum.cli import main
from athenaeum.decisions import list_pending_decisions
from athenaeum.storage import load_config
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    files_holding,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
)
from tests.test_privacy_questions import EMAIL, Terminal, answer, ingest, questions

PAGE, UID = PERSON_PAGE, PERSON_UID
MOSS = "bbbb0001-moss.md"
LEDGER = "_privacy_clears.jsonl"
VALUES = [f"d{n}@mossreed.example.com" for n in range(5)]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    return seed(tmp_path / "k", MAPPED)


class Killed(BaseException):
    """The process ends here: no handler of the program sees it."""


def killed_after(monkeypatch: pytest.MonkeyPatch, step: str, verdict: str, root: Path) -> None:
    """Give *verdict* to the one question of *root*; the process ends before *step*."""

    def end(*_: Any, **__: Any) -> None:
        raise Killed

    (asked,) = still_open(root)
    with monkeypatch.context() as patch:
        if step == "resolve_by_id":
            patch.setattr("athenaeum.answers.resolve_by_id", end)
        else:
            patch.setattr(privacy_questions, step, end)
        with pytest.raises(Killed):
            answer(root, asked, verdict)


def still_open(root: Path) -> list[Any]:
    return [q for q in questions(root) if not q.answered]


def run(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compile_store(root, Model({}), monkeypatch)


def start(root: Path, monkeypatch: pytest.MonkeyPatch, values: str) -> None:
    """A note puts *values* on the page of Ada Quill, and the owner is asked about them."""
    note(root, 0, "Ada Quill moved.\n")
    compile_store(root, Model({}, merge={"# Ada Quill": f"Write to {values}."}), monkeypatch)


def bring_again(root: Path, monkeypatch: pytest.MonkeyPatch, value: str = EMAIL) -> None:
    """A later note has *value* too, and the librarian writes it on the page."""
    note(root, 5, "Ada Quill moved again.\n")
    compile_store(root, Model({}, merge={"# Ada Quill": f"Again: {value} today."}), monkeypatch)
    assert re.search(r"Again: .+ today\.", text_of(root, PAGE))


def rewrite(root: Path, change: Any) -> None:
    path = root / "wiki" / LEDGER
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    path.write_text("".join(json.dumps(row) + "\n" for row in change(rows)), encoding="utf-8")


# --- an answer after one that was stopped halfway ---


@pytest.mark.parametrize("values", [[EMAIL], VALUES], ids=["one", "five"])
def test_private_takes_off_what_a_stopped_answer_let_back(
    root: Path, monkeypatch: pytest.MonkeyPatch, values: list[str]
) -> None:
    start(root, monkeypatch, " or ".join(values))
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    assert all(value in text_of(root, PAGE) for value in values)
    (asked,) = still_open(root)
    done = answer(root, asked, "private")
    assert done.applied and f"{len(values)} value(s)" in done.message
    assert not any(value in text_of(root, PAGE) for value in values)
    assert text_of(root, PAGE).count("[sensitive:") == len(values)
    # A later note does not bring it back, and nobody is asked again.
    bring_again(root, monkeypatch, values[0])
    assert not any(value in text_of(root, PAGE) for value in values) and still_open(root) == []


def test_private_says_that_a_value_still_behind_its_pointer_was_not_on_the_page(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "put_back", "not private", root)
    (asked,) = still_open(root)
    done = answer(root, asked, "private")
    assert done.applied and "was not on the page: its pointer" in done.message
    assert "look at the page" not in done.message
    assert EMAIL not in text_of(root, PAGE)


def test_private_leaves_the_other_values_of_the_page_alone(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    path = root / "wiki" / PAGE
    path.write_text(path.read_text(encoding="utf-8") + "\nOr +1 415 555 0134.\n", encoding="utf-8")
    (asked,) = still_open(root)
    assert answer(root, asked, "private").applied
    assert EMAIL not in text_of(root, PAGE) and "+1 415 555 0134" in text_of(root, PAGE)


def test_private_for_a_value_in_the_frontmatter(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = page("bbbb0001", "company", "Moss").replace(
        "name: Moss", f"name: Moss\ndesk: {EMAIL}"
    )
    note(root, 0, text)
    run(root, monkeypatch)
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    assert EMAIL in text_of(root, MOSS)
    (asked,) = still_open(root)
    assert answer(root, asked, "private").applied
    assert EMAIL not in text_of(root, MOSS) and "desk: '[sensitive:" in text_of(root, MOSS)


def test_a_run_closes_a_question_it_has_carried_out(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "put_back", "not private", root)
    assert EMAIL not in text_of(root, PAGE)
    run(root, monkeypatch)
    assert EMAIL in text_of(root, PAGE) and still_open(root) == []
    ingest(root)
    assert EMAIL in text_of(root, PAGE) and questions(root) == []


def test_a_run_finishes_a_private_that_was_stopped(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    killed_after(monkeypatch, "_take_off", "private", root)
    assert EMAIL in text_of(root, PAGE)
    run(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE) and still_open(root) == []


def test_private_is_not_called_done_while_the_page_cannot_be_changed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    (asked,) = still_open(root)
    with monkeypatch.context() as patch:
        patch.setattr(privacy_questions, "_take_off", lambda *_: None)
        done = answer(root, asked, "private")
    assert not done.applied and "still on it" in done.message
    run(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE) and still_open(root) == []


def test_not_private_after_a_stopped_private_says_that_nothing_was_changed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "resolve_by_id", "private", root)
    (asked,) = still_open(root)
    done = answer(root, asked, "not private")
    assert not done.applied and "nothing was changed" in done.message
    assert EMAIL not in text_of(root, PAGE)


# --- a row nobody but the store's key can write ---


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": "clear"},
        {"outcome": "clear", "seal": None},
        {"outcome": "clear", "seal": "0" * 64},
        {"outcome": "clear", "at": "2999-01-01T00:00:00Z"},
    ],
    ids=["outcome", "no-seal", "other-seal", "later"],
)
def test_a_changed_row_lets_nothing_stay(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    start(root, monkeypatch, EMAIL)
    (asked,) = questions(root)
    assert answer(root, asked, "private").applied
    rewrite(root, lambda rows: [{**row, **change} for row in rows])
    bring_again(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE)


@pytest.mark.parametrize("name", ["page", "rule", "key", "rev", "by", "from", "question", "at"])
def test_every_part_of_a_row_is_sealed(
    root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    start(root, monkeypatch, EMAIL)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    with opened(root) as store:
        assert [row.outcome for row in privacy_questions.read_clears(store)] == ["clear"]
        rewrite(root, lambda rows: [{**row, name: "allowlist"} for row in rows])
        clears = privacy_questions.read_clears(store)
    assert list(clears) == [] and clears.unsealed == 1


def test_a_row_of_a_model_that_was_made_the_owners_counts_for_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As an unreleased version wrote it, and with another name in it."""
    start(root, monkeypatch, EMAIL)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied

    def by_a_model(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in r.items() if k not in ("seal", "question")} for r in rows]

    rewrite(root, by_a_model)
    path = root / "wiki" / PAGE
    path.write_text(path.read_text(encoding="utf-8").replace(EMAIL, "the desk"), encoding="utf-8")
    bring_again(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE)
    (asked,) = still_open(root)  # the owner is asked again, and the new answer counts
    assert answer(root, asked, "not private").applied and EMAIL in text_of(root, PAGE)


def test_an_older_row_that_is_moved_or_repeated_does_not_count_again(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    killed_after(monkeypatch, "resolve_by_id", "not private", root)
    (asked,) = still_open(root)
    assert answer(root, asked, "private").applied
    assert [row["outcome"] for row in ledger_rows(root)] == ["clear", "revoked"]
    rewrite(root, lambda rows: [rows[1], rows[0], rows[0]])
    bring_again(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE)


def test_a_computer_with_a_slow_clock_can_change_an_answer(root: Path) -> None:
    from athenaeum.pii_attribution import build_attribution_context
    from athenaeum.storage import Clear, append_clears, clears, read_clears

    row = Clear(UID, "contact-details", "r", "k" * 64, "operator")
    with opened(root) as store:
        _ = build_attribution_context(store, load_config(root)).value_key_secret
        append_clears(store, [row])
        rewrite_time = "2999-01-01T00:00:00Z"
        key = clears.stored_key(store, None)
        assert key is not None
        ahead = clears.replace(row, at=rewrite_time).row(key)
        rewrite(root, lambda rows: [ahead])
        append_clears(store, [clears.replace(row, outcome="revoked")])
        assert read_clears(store).kept_private(UID, "contact-details", "k" * 64)


def test_a_computer_without_the_key_lets_nothing_stay(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    path = root / "wiki" / PAGE
    path.write_text(path.read_text(encoding="utf-8").replace(EMAIL, "the desk"), encoding="utf-8")
    (key,) = (root / "vault").rglob("_key")
    key.unlink()
    bring_again(root, monkeypatch)
    assert EMAIL not in text_of(root, PAGE)


def test_doctor_counts_the_rows_without_a_seal(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(root, monkeypatch, EMAIL)
    (asked,) = questions(root)
    assert answer(root, asked, "not private").applied
    with opened(root) as store:
        assert doctor.check_privacy_questions(load_config(root), store).status == "ok"
        rewrite(root, lambda rows: [{**row, "seal": "0" * 64} for row in rows])
        row = doctor.check_privacy_questions(load_config(root), store)
    assert row.status == "warn" and "1 row(s)" in row.detail


def test_doctor_calls_no_field_of_a_private_record_undeclared(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    assert files_holding(root, EMAIL)
    with opened(root) as store:
        row = doctor.check_undeclared_vault_data(load_config(root), store)
    assert not re.search(r"\b(pages|rule_field|state|seems|held_in)\b", row.detail), row.detail


# --- who gave the answer ---


def command(root: Path, verdict: str, *more: str) -> int:
    (asked,) = still_open(root)
    said = json.dumps({"verdict": verdict})
    argv = ["decisions", "answer", "--type", "question", "--id", asked.id, "--answer", said]
    return main([*argv, "--shown-fingerprint", "current", "--path", str(root), *more])


def surfaces(root: Path) -> list[str]:
    texts = [p.read_text(encoding="utf-8") for p in (root / "raw" / "answers").rglob("*.md")]
    return re.findall(r"surface: (\S+)", "\n".join(texts))


@pytest.mark.parametrize("said", [(), ("--channel-surface", "tty")], ids=["plain", "says-tty"])
def test_a_program_without_a_terminal_makes_nothing_public(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    said: tuple[str, ...],
) -> None:
    start(root, monkeypatch, EMAIL)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    capsys.readouterr()
    assert command(root, "not private", *said) == 1
    told = "".join(capsys.readouterr())
    assert "in a terminal" in told and "--" not in told.partition("in a terminal")[2]
    assert EMAIL not in text_of(root, PAGE) and ledger_rows(root) == []
    assert surfaces(root) == ["no-terminal"] and len(still_open(root)) == 1


def test_what_the_owner_confirmed_is_applied_and_recorded_as_that(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert command(root, "not private", "--confirmed-by-owner") == 0
    assert EMAIL in text_of(root, PAGE) and surfaces(root) == ["confirmed-by-owner"]


def test_an_answer_in_a_terminal_is_recorded_as_that(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start(root, monkeypatch, EMAIL)
    monkeypatch.setattr("sys.stdin", Terminal())
    assert command(root, "not private") == 0
    assert EMAIL in text_of(root, PAGE) and surfaces(root) == ["tty"]


def test_private_needs_no_terminal(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start(root, monkeypatch, EMAIL)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    assert command(root, "private") == 0
    assert still_open(root) == [] and surfaces(root) == ["no-terminal"]


def test_the_reply_over_mcp_has_no_command(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_pointer_compare import ask, serve

    start(root, monkeypatch, EMAIL)
    (asked,) = still_open(root)
    with opened(root) as store:
        (shown,) = list_pending_decisions(store)
    given = {"id": asked.id, "answer": "not private", "shown_fingerprint": shown["fingerprint"]}
    given["channel"] = {"host": "cli", "surface": "tty", "adapter": "athenaeum-cli"}
    said = str(ask(serve(root, sensitive_reads=None), "resolve_question", **given))
    assert "in a terminal" in said and "athenaeum decisions" not in said and "--" not in said
    assert EMAIL not in text_of(root, PAGE)


def test_running_under_the_owners_account_is_no_proof_of_a_person() -> None:
    from athenaeum.decision_answers import proven_person

    assert not proven_person({"id": "ada", "kind": "person", "proof": "local-account"})
    assert proven_person({"id": "ada", "kind": "person", "proof": "key-signed"})
