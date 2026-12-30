# SPDX-License-Identifier: Apache-2.0
"""A held note is tried again when something that decides about it changed, and only then
(athenaeum#4002)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import privacy_decide, sensitivity
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.pii_classification_decision import NOT_PII_CLASSES
from athenaeum.pii_verdicts import record_not_pii
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import content_reader_for, hold_net, hold_rows, load_config, local
from athenaeum.storage.clears import (
    BY_OPERATOR,
    OUTCOME_REVOKED,
    Clear,
    append_clears,
    rule_revision,
)
from athenaeum.storage.runlock import RunLock
from athenaeum.stuck_ledger import load_stuck_ledger, write_stuck_ledger
from tests.conftest import _forget_described_stores, init_git_repo
from tests.privacy_support import (
    MAPPED,
    Model,
    compile_store,
    leave_undecided_in_the_text,
    note,
    opened,
    page,
    seed,
    text_of,
)
from tests.test_4188_batch_orphan_spend import _quick_polls

UID = "bbbb0001"
PAGE = f"{UID}-moss.md"
EMAIL = "desk@mossreed.example.com"
TEXT = page(UID, "company", "Moss", f"Write to {EMAIL} about it.")
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")


@pytest.fixture(autouse=True)
def left_in(monkeypatch: pytest.MonkeyPatch) -> None:
    leave_undecided_in_the_text(monkeypatch)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = seed(tmp_path / "k", MAPPED)
    note(made, 0, TEXT)
    return made


def _clear(root: Path, uid: str = UID, value: str = EMAIL) -> None:
    with opened(root) as store:
        config = load_config(root)
        context = build_attribution_context(store, config)
        rule = next(iter(active_rules(config)))
        key = value_key_for(context, value)
        append_clears(store, [Clear(uid, rule.name, rule_revision(rule), key)])


def _allow(root: Path) -> None:
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        json.dumps([{"value": EMAIL, "reason": "public"}]), encoding="utf-8"
    )


def _pattern(root: Path) -> None:
    (root / "wiki" / "_pii-allowlist.yml").write_text(
        json.dumps([{"pattern": r"[^@]+@mossreed\.example\.com", "reason": "public"}]),
        encoding="utf-8",
    )


def _not_pii(root: Path) -> None:
    with opened(root) as store, RunLock(root) as lock:
        record_not_pii(
            store,
            page_id=UID,
            value=EMAIL,
            verdict_class=sorted(NOT_PII_CLASSES)[0],
            decided_by="operator",
            lock=lock,
        )


def _no_rule(root: Path) -> None:
    rule = {
        "name": "contact-details",
        "description": "Nothing is looked for.",
        "detectors": [],
        "to": {"field": "contact_details"},
    }
    text = yaml.safe_dump({**MAPPED, "privacy": {"rules": [rule]}})
    (root / "athenaeum.yaml").write_text(text, encoding="utf-8")
    _forget_described_stores()  # as a new process: a store open since before has old rules


def _edit(root: Path) -> None:
    note(root, 0, page(UID, "company", "Moss", "They print by hand."))


@TRANSPORTS
@pytest.mark.parametrize("held_runs", [1, 5])
@pytest.mark.parametrize("change", [_clear, _allow, _pattern, _not_pii, _no_rule, _edit])
def test_a_held_note_is_released_by_each_thing_that_decides(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, held_runs: int, change: Any
) -> None:
    model = Model({})  # not sure about anything
    codes = [compile_store(root, model, monkeypatch, batch=batch) for _ in range(held_runs)]
    assert codes == [1, *[0] * (held_runs - 1)] and len(model.asked) == 1
    assert not (root / "wiki" / PAGE).exists()
    change(root)
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert (root / "wiki" / PAGE).exists() and len(model.asked) == 1
    assert not list((root / "raw").rglob("*.md"))


@TRANSPORTS
def test_nothing_new_asks_nothing_and_still_reports(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({})
    compile_store(root, model, monkeypatch, batch=batch)
    rows = len(hold_rows())
    # A decision about another page, and another note, change nothing for this one.
    _clear(root, uid="cccc0009")
    note(root, 1, page("bbbb0002", "company", "Fern", "They print by hand."))
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert (root / "wiki" / "bbbb0002-fern.md").exists()
    assert len(model.asked) == 1 and len(hold_rows()) == rows + 1  # listed as held again
    with opened(root) as store:
        assert load_stuck_ledger(store) == {}


@TRANSPORTS
def test_a_change_that_does_not_help_costs_one_question(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({})
    compile_store(root, model, monkeypatch, batch=batch)
    _clear(root, value="other@mossreed.example.com")
    codes = [compile_store(root, model, monkeypatch, batch=batch) for _ in range(3)]
    assert codes == [1, 0, 0] and len(model.asked) == 2


@TRANSPORTS
def test_no_answer_is_not_an_answer(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The call fails, as when nobody is logged in: the next run asks again."""
    model = Model({EMAIL: "clear"})

    def down(items: Any) -> str:
        raise ConnectionError("no route")

    model.answer = down
    monkeypatch.setattr(privacy_decide, "with_retry", lambda call, **kw: call())
    for _ in range(4):
        compile_store(root, model, monkeypatch, batch=batch)
    assert not (root / "wiki" / PAGE).exists()
    with opened(root) as store:
        waiting = load_stuck_ledger(store)
        assert all(entry["failures"] == 0 and entry["waits"] for entry in waiting.values())
        assert waiting
        write_stuck_ledger(store, {})  # as when the wait is over
    model.answer = None
    compile_store(root, model, monkeypatch, batch=batch)
    assert (root / "wiki" / PAGE).exists()


@TRANSPORTS
def test_a_reply_that_cannot_be_read_is_asked_for_three_times(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({})
    model.answer = lambda items: "I would rather not say."
    codes = [compile_store(root, model, monkeypatch, batch=batch) for _ in range(6)]
    assert len(model.asked) == 3 and codes == [1, 1, 1, 0, 0, 0]


@TRANSPORTS
def test_a_note_held_after_other_model_calls_is_not_paid_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """A page held at the end of a whole compile costs that compile once."""
    from athenaeum import tiers
    from tests.privacy_support import PERSON_UID, PRIVATE_EMAIL, two_page_model

    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill gave a personal address today.\n")
    real = tiers._scrub_prose_compile_body
    monkeypatch.setattr(
        tiers,
        "_scrub_prose_compile_body",
        lambda body, **kw: body if kw["subject_uid"] == PERSON_UID else real(body, **kw),
    )
    model, calls = two_page_model(), []
    respond = model.respond
    model.client = type(model.client)(lambda params: calls.append(1) or respond(params))
    compile_store(root, model, monkeypatch, batch=batch)
    paid = len(calls)
    assert paid and hold_rows()
    for _ in range(4):
        assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert len(calls) == paid and list((root / "raw" / "sessions").glob("*.md"))
    with opened(root) as store:
        assert load_stuck_ledger(store) == {}
    _clear(root, uid=PERSON_UID, value=PRIVATE_EMAIL)
    compile_store(root, model, monkeypatch, batch=batch)
    assert not list((root / "raw" / "sessions").glob("*.md"))


@TRANSPORTS
def test_a_held_update_of_a_structured_note_is_asked_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED, pages={PAGE: page(UID, "company", "Moss")})
    note(root, 0, TEXT)
    model = Model({})
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
    assert EMAIL not in (root / "wiki" / PAGE).read_text(encoding="utf-8")
    assert len(model.asked) <= 1


def test_a_held_memory_is_asked_about_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_librarian_auto_memory import _write_am

    config = {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    line = f"Write to {EMAIL} first."
    _write_am(scope, "feedback_desk.md", name="desk", session="s-1", turn=1, body=line)
    model = Model({})
    for _ in range(4):
        compile_store(root, model, monkeypatch, retire=False)
    assert len(model.asked) == 1 and not list((root / "wiki").glob("auto-*.md"))
    _allow(root)
    compile_store(root, model, monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    assert line in made.read_text(encoding="utf-8") and len(model.asked) == 1


def test_the_record_has_no_value(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compile_store(root, Model({}), monkeypatch)
    rows = local.ledger("privacy_held").read()
    assert len(rows) == 1 and [p for p, _ in rows[0]["pages"]] == [UID]
    text = json.dumps(rows)
    assert EMAIL not in text and "mossreed" not in text


def test_a_damaged_record_stops_no_run_and_only_costs_another_try(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model({})
    compile_store(root, model, monkeypatch)
    ledger = local.ledger("privacy_held")
    (row,) = ledger.read()
    broken: list[dict[str, Any]] = [
        {},
        {**row, "pages": None},
        {**row, "pages": [["bbbb0001"]]},
        {**row, "pages": [[UID, [["rule", "detector", "many"]]]]},
        {**row, "tries": "1"},
        {**row, "subject": None},
        {key: value for key, value in row.items() if key != "state"},
    ]
    for bad in broken:
        ledger.append(bad)
    assert compile_store(root, model, monkeypatch) == 0 and len(model.asked) == 1
    ledger.append({**row, "state": "another"})
    assert compile_store(root, model, monkeypatch) == 1 and len(model.asked) == 2


def test_a_cache_inside_a_store_remembers_nothing_and_stops_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Machine-local files may not lie beside store content, so there is no record there."""
    from athenaeum.storage.held_memory import HeldMemory
    from athenaeum.storage.hold_net import Checked, Held

    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        monkeypatch.setattr(store, "_cache_dir", root / "wiki" / "cache")
        memory = HeldMemory(store, load_config(root), "model")
        found = [Checked(UID, (Held("rule", "detector"),), "state")]
        memory.remember("note", "digest", found, answered=True)
    assert not (root / "wiki" / "cache").exists()


def test_without_the_key_or_the_record_a_note_is_tried(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = Model({})
    compile_store(root, model, monkeypatch)
    (key,) = root.rglob("_attribution/_key")
    key.unlink()
    assert compile_store(root, model, monkeypatch) == 1 and len(model.asked) == 2


def test_a_held_note_does_not_count_as_work_that_waits(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum.intake import discover_raw_files
    from athenaeum.intake_waiting import HELD_PRIVACY, held_raw_refs

    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        config = load_config(root)
        raws = discover_raw_files(store, config, reader=content_reader_for(root))
        found = held_raw_refs(store, raws, stuck_threshold=3, config=config)
        assert list(found.values()) == [HELD_PRIVACY]
        _allow(root)
        assert held_raw_refs(store, raws, stuck_threshold=3, config=config) == {}


# --- what a hold was decided on, not what is there when it is written down ---


def _fails_once(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[int]:
    """Make the first call of *name* fail as a read of a network disk may."""
    real, left = getattr(module, name), [1]

    def flaky(*args: Any, **kwargs: Any) -> Any:
        if left[0]:
            left[0] -= 1
            raise OSError(5, "Input/output error")
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, flaky)
    return left


#: Every read and write between a value and the decision about it, in both steps.
READS = pytest.mark.parametrize(
    ("module", "name"),
    [
        (hold_net, "read_clears"),
        (hold_net, "allowed_values"),
        (hold_net, "card_location"),
        (privacy_decide, "read_clears"),
        (privacy_decide, "allowed_values"),
        (privacy_decide, "append_clears"),
    ],
    ids=lambda x: x if isinstance(x, str) else x.__name__.rpartition(".")[2],
)


@TRANSPORTS
@READS
def test_one_failed_read_does_not_hold_a_cleared_value_for_good(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, module: Any, name: str
) -> None:
    left = _fails_once(monkeypatch, module, name)
    model = Model({EMAIL: "clear"})
    first = compile_store(root, model, monkeypatch, batch=batch)
    assert left == [0] and first == 1 and not (root / "wiki" / PAGE).exists()
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert EMAIL in (root / "wiki" / PAGE).read_text(encoding="utf-8")


@READS
def test_one_failed_read_does_not_hold_a_memory_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: Any, name: str
) -> None:
    root = _memory_store(tmp_path, f"Write to {EMAIL} first.")
    left = _fails_once(monkeypatch, module, name)
    model = Model({EMAIL: "clear"})
    compile_store(root, model, monkeypatch, retire=False)
    assert left == [0] and not list((root / "wiki").glob("auto-*.md"))
    compile_store(root, model, monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    assert EMAIL in made.read_text(encoding="utf-8")


@TRANSPORTS
def test_a_withheld_value_that_cannot_be_read_holds_only_while_that_lasts(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The index names a record that is gone, so nobody knows whether the value was matched."""
    _clear(root)
    with opened(root) as store:
        key = value_key_for(build_attribution_context(store, load_config(root)), EMAIL)
    index = root / "vault" / "sensitivity" / "contact-details" / "_index.jsonl"
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"key": key, "id": "ab" * 16}) + "\n", encoding="utf-8")
    model = Model({})
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    assert not (root / "wiki" / PAGE).exists()
    index.unlink()
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert (root / "wiki" / PAGE).exists() and model.asked == []


def _memory_store(tmp_path: Path, body: str, config: dict[str, Any] = MAPPED) -> Path:
    from tests.test_librarian_auto_memory import _write_am

    config = {**config, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    _write_am(scope, "feedback_desk.md", name="desk", session="s-1", turn=1, body=body)
    return root


def test_the_report_says_that_the_withheld_values_could_not_be_read(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _fails_once(monkeypatch, hold_net, "card_location")
    compile_store(root, Model({EMAIL: "clear"}), monkeypatch)
    assert "the withheld values of rule contact-details cannot be used: OSError" in caplog.text
    assert {row["rule"] for row in hold_rows()} >= {"unreadable", "contact-details"}
    assert EMAIL not in caplog.text


@TRANSPORTS
def test_an_edit_while_the_model_is_asked_is_not_taken_for_the_held_text(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({})

    def edited_meanwhile(items: Any) -> str:
        _edit(root)
        return '{"decisions": []}'

    model.answer = edited_meanwhile
    assert compile_store(root, model, monkeypatch, batch=batch) == 1
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    text = (root / "wiki" / PAGE).read_text(encoding="utf-8")
    assert "print by hand" in text and len(model.asked) == 1


def test_a_memory_edited_while_the_model_is_asked_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _memory_store(tmp_path, f"Write to {EMAIL} first.")
    (raw,) = root.rglob("feedback_desk.md")
    model = Model({})

    def edited_meanwhile(items: Any) -> str:
        text = raw.read_text(encoding="utf-8")
        raw.write_text(text.replace(f"Write to {EMAIL}", "Print by hand"), encoding="utf-8")
        return '{"decisions": []}'

    model.answer = edited_meanwhile
    for _ in range(2):
        compile_store(root, model, monkeypatch, retire=False)
    (made,) = (root / "wiki").glob("auto-*.md")
    assert "Print by hand" in made.read_text(encoding="utf-8")


@pytest.fixture
def flaky_rule(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], list[bool]]:
    """A store's settings with a rule whose detector fails while the switch is on."""
    failing = [True]

    class Flaky:
        name = "flaky"

        def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
            if failing[0]:
                raise RuntimeError("for now")
            return []

    known = dict(sensitivity._REGISTERED_RECOGNIZERS)
    monkeypatch.setattr(sensitivity, "_REGISTERED_RECOGNIZERS", known)
    sensitivity.register_recognizer(Flaky())
    rule = {
        "name": "clients",
        "description": "Terms of a client.",
        "detectors": ["flaky"],
        "to": {"field": "client_notes", "in": "vault"},
    }
    return {**MAPPED, "privacy": {"rules": [rule]}}, failing


@TRANSPORTS
def test_a_detector_that_works_again_releases_the_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, flaky_rule: Any
) -> None:
    config, failing = flaky_rule
    root = seed(tmp_path / "k", config)
    note(root, 0, page(UID, "company", "Moss", "They print by hand."))
    model = Model({})
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    assert not (root / "wiki" / PAGE).exists()
    (raw,) = (root / "raw" / "sessions").glob("*.md")
    assert {row["page"] for row in hold_rows()} == {f"sessions/{raw.name}"}  # the owner's note
    failing[0] = False
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    assert (root / "wiki" / PAGE).exists()


def test_a_detector_that_works_again_releases_the_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flaky_rule: Any
) -> None:
    config, failing = flaky_rule
    root = _memory_store(tmp_path, "Print by hand first.", config)
    for _ in range(2):
        compile_store(root, Model({}), monkeypatch, retire=False)
    assert not list((root / "wiki").glob("auto-*.md"))
    # Its name could not be checked for a value either.
    assert {row["page"] for row in hold_rows()} == {"(a page whose name is not shown)"}
    failing[0] = False
    compile_store(root, Model({}), monkeypatch, retire=False)
    assert len(list((root / "wiki").glob("auto-*.md"))) == 1


@TRANSPORTS
def test_a_held_page_does_not_make_another_refused_page_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from athenaeum import batch as batch_module
    from athenaeum import compile_file, tiers
    from tests.privacy_support import COMPANY_PAGE, PERSON_UID, two_page_model

    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill of Larkspur Press gave a personal address today.\n")
    real_scrub = tiers._scrub_prose_compile_body
    monkeypatch.setattr(
        tiers,
        "_scrub_prose_compile_body",
        lambda body, **kw: (
            body if kw["subject_uid"] == PERSON_UID else real_scrub(body, **kw)
        ),
    )
    refusing = [True]
    module = batch_module if batch else compile_file
    real = module.admit_page_write

    def refuse_company(store: Any, path: Path, *args: Any, **kwargs: Any) -> bool:
        if refusing[0] and path.name == COMPANY_PAGE:
            return False
        return real(store, path, *args, **kwargs)

    monkeypatch.setattr(module, "admit_page_write", refuse_company)
    model = two_page_model()
    compile_store(root, model, monkeypatch, batch=batch)
    assert hold_rows() and "General enquiries" not in text_of(root, COMPANY_PAGE)
    refusing[0] = False
    compile_store(root, model, monkeypatch, batch=batch)
    assert "General enquiries" in text_of(root, COMPANY_PAGE)


@pytest.mark.parametrize("record", ["held", "holds", "clears", "verdicts", "cards"])
def test_a_deeply_nested_row_is_a_damaged_row(
    root: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    model = Model({EMAIL: "match"} if record == "cards" else {})
    compile_store(root, model, monkeypatch)
    note(root, 1, TEXT.replace("They", "We"))
    path = {
        "held": lambda: local.ledger("privacy_held").path,
        "holds": lambda: local.ledger("privacy_holds").path,
        "clears": lambda: root / "wiki" / "_privacy_clears.jsonl",
        "verdicts": lambda: root / "wiki" / "_verdicts" / "2024-01.jsonl",
        "cards": lambda: next(root.rglob("contact-details/_index.jsonl")),
    }[record]()
    path.parent.mkdir(exist_ok=True)
    before = path.read_bytes() if path.exists() else b""
    path.write_bytes(before + b"[" * 50_000 + b"\n")
    compile_store(root, model, monkeypatch)  # raises nothing
    path.write_bytes(before)  # the suite reads what a test leaves behind
    hold_rows()
    page_file = root / "wiki" / PAGE
    assert not page_file.exists() or EMAIL not in page_file.read_text(encoding="utf-8")


# --- a note a batch keeps, and how often a note is tried again ---


def _git_store(
    root: Path, config: dict[str, Any], *, pages: dict[str, str] | None = None
) -> Path:
    """A store with git history that leaves a raw note out of it until it is processed."""
    storage = {k: v for k, v in config["storage"].items() if k != "history"}
    whole = {"page_type": "health", "fields": ["*"], "to": ["vault"]}
    storage["routes"] = [*storage["routes"], whole]
    seed(root, {**config, "storage": storage}, pages=pages)
    (root / ".gitignore").write_text("vault/\n", encoding="utf-8")
    init_git_repo(root)
    return root


def _committed(root: Path, value: str) -> set[str]:
    """The files that have *value* in any commit of *root*."""
    found = subprocess.run(
        ["git", "-C", str(root), "log", "--all", "--format=", "--name-only", f"-S{value}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return {line for line in found.stdout.splitlines() if line}


def _leave_in_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The step that decides about the person's page lets everything through."""
    from athenaeum import tiers
    from tests.privacy_support import PERSON_UID

    real = tiers._scrub_prose_compile_body
    monkeypatch.setattr(
        tiers,
        "_scrub_prose_compile_body",
        lambda body, **kw: body if kw["subject_uid"] == PERSON_UID else real(body, **kw),
    )


@TRANSPORTS
@pytest.mark.parametrize("why", ["nobody decided", "a read failed"])
def test_the_note_of_a_held_page_is_in_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, why: str
) -> None:
    from tests.privacy_support import PRIVATE_EMAIL, two_page_model

    root = _git_store(tmp_path / "k", MAPPED)
    note(root, 0, f"Ada Quill gave an address today: {PRIVATE_EMAIL}\n")
    model = two_page_model()
    if why == "nobody decided":
        _leave_in_the_text(monkeypatch)
    else:
        model = two_page_model(**{PRIVATE_EMAIL: "clear"})
        _fails_once(monkeypatch, hold_net, "read_clears")
    compile_store(root, model, monkeypatch, batch=batch)
    assert hold_rows() and list((root / "raw" / "sessions").glob("*.md"))
    note(root, 1, "Nothing about anybody.\n")  # so that the next run commits something
    if why != "a read failed":
        compile_store(root, model, monkeypatch, batch=batch)
    assert _committed(root, PRIVATE_EMAIL) == set()


@TRANSPORTS
@pytest.mark.parametrize("there", [False, True], ids=["create", "structured-update"])
def test_a_held_note_that_is_taken_in_as_it_is_does_not_count_as_processed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, there: bool
) -> None:
    from athenaeum import raw_screening

    pages = {PAGE: page(UID, "company", "Moss")} if there else {}
    upsert = {"company": {"sections": ["Notes"]}}
    config = {**MAPPED, "librarian": {"structured_upsert": upsert}}
    root = _git_store(tmp_path / "k", config, pages=pages)
    note(root, 0, page(UID, "company", "Moss", f"## Notes\n\nWrite to {EMAIL}."))
    marked: list[Any] = []
    monkeypatch.setattr(raw_screening, "mark_processed", lambda *a, **k: marked.append(a))
    compile_store(root, Model({}), monkeypatch, batch=batch)
    assert hold_rows() and marked == []


def test_the_note_of_a_page_held_when_its_batch_is_collected_is_in_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.privacy_support import PRIVATE_EMAIL, two_page_model

    root = _git_store(tmp_path / "k", MAPPED)
    note(root, 0, f"Ada Quill gave an address today: {PRIVATE_EMAIL}\n")
    _leave_in_the_text(monkeypatch)
    model = two_page_model()
    batches = model.client.batches
    batches._never_end = True
    with monkeypatch.context() as patched:
        _quick_polls(patched, timeout=60.0)
        compile_store(root, model, monkeypatch, batch=True)
    assert not hold_rows() and batches.submitted
    batches._never_end = False
    for number in range(1, 5):
        note(root, number, "Nothing about anybody.\n")
        compile_store(root, model, monkeypatch, batch=True)
    assert hold_rows() and list((root / "raw" / "sessions").glob("*.md"))
    assert _committed(root, PRIVATE_EMAIL) == set()


@TRANSPORTS
def test_a_page_that_was_written_gets_the_note_three_times_at_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    from athenaeum import batch as batch_module
    from athenaeum import compile_file
    from tests.privacy_support import COMPANY_PAGE, PERSON_PAGE, PRIVATE_EMAIL, two_page_model

    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, "Ada Quill of Larkspur Press gave an address today.\n")
    module = batch_module if batch else compile_file
    admit, read, page_now = module.admit_page_write, hold_net.card_location, [""]

    def admitting(store: Any, path: Path, *args: Any, **kwargs: Any) -> bool:
        page_now[0] = path.name
        return admit(store, path, *args, **kwargs)

    def unreadable(*args: Any, **kwargs: Any) -> Any:
        if page_now[0] == PERSON_PAGE:
            raise OSError(5, "Input/output error")
        return read(*args, **kwargs)

    monkeypatch.setattr(module, "admit_page_write", admitting)
    monkeypatch.setattr(hold_net, "card_location", unreadable)
    model = two_page_model(**{PRIVATE_EMAIL: "clear"})
    for _ in range(5):
        compile_store(root, model, monkeypatch, batch=batch)
        page_now[0] = ""
    assert PRIVATE_EMAIL not in text_of(root, PERSON_PAGE)
    assert text_of(root, COMPANY_PAGE).count("General enquiries") == 3


def _decisions_cannot_be_written(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    real, failing = privacy_decide.append_clears, [True]

    def append(*args: Any, **kwargs: Any) -> Any:
        if failing[0]:
            raise OSError(30, "Read-only file system")
        return real(*args, **kwargs)

    monkeypatch.setattr(privacy_decide, "append_clears", append)
    return failing


@pytest.mark.parametrize("kind", ["live", "batch", "memory"])
def test_a_decision_that_cannot_be_written_down_is_asked_for_three_times_and_then_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    from datetime import timedelta

    from athenaeum.storage import held_memory

    if kind == "memory":
        root = _memory_store(tmp_path, f"Write to {EMAIL} first.")
    else:
        root = seed(tmp_path / "k", MAPPED)
        note(root, 0, TEXT)
    failing = _decisions_cannot_be_written(monkeypatch)
    model = Model({EMAIL: "clear"})

    def once() -> None:
        compile_store(root, model, monkeypatch, batch=kind == "batch", retire=kind != "memory")

    for _ in range(6):
        caplog.clear()
        once()
        assert "could not be written down" in caplog.text and EMAIL not in caplog.text
    assert len(model.asked) == 3
    assert "decision-not-recorded" in {row["detector"] for row in hold_rows()}
    monkeypatch.setattr(held_memory, "LONGEST_WAIT", timedelta(0))  # the next night
    failing[0] = False
    once()
    assert len(model.asked) == 4
    assert any(EMAIL in p.read_text(encoding="utf-8") for p in (root / "wiki").glob("*.md"))


def test_a_held_memory_costs_no_other_call_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _memory_store(tmp_path, f"Write to {EMAIL} first.")
    model, calls = Model({}), []
    respond = model.respond

    def answer(params: dict[str, Any]) -> str:
        calls.append(1)
        system = str(params.get("system"))
        if "EPISTEMIC KIND" in system:
            return '{"claim_kind": "policy"}'
        return '{"bucket": "durable"}' if "HOW IT DECAYS" in system else respond(params)

    model.client = type(model.client)(answer)
    compile_store(root, model, monkeypatch, retire=False)
    paid = len(calls)
    for _ in range(3):
        compile_store(root, model, monkeypatch, retire=False)
    assert paid == 3 and len(calls) == paid and hold_rows()


@TRANSPORTS
def test_what_the_owner_decides_while_the_model_is_asked_stands(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    model = Model({})

    def answer(items: Any) -> str:
        with opened(root) as store:
            config = load_config(root)
            rule = next(iter(active_rules(config)))
            key = value_key_for(build_attribution_context(store, config), EMAIL)
            row = Clear(
                UID, rule.name, rule_revision(rule), key, by=BY_OPERATOR, outcome=OUTCOME_REVOKED
            )
            append_clears(store, [row])
        return json.dumps(
            {"decisions": [{"id": i["id"], "rule": i["rule"], "decision": "clear"} for i in items]}
        )

    model.answer = answer
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    assert not (root / "wiki" / PAGE).exists()


@pytest.mark.parametrize("why", ["not written", "not read", "detector"])
def test_a_memory_named_like_a_value_is_not_named_in_a_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    flaky_rule: Any,
    why: str,
) -> None:
    from tests.test_librarian_auto_memory import _write_am

    number = "4155550134"
    config = {
        **(flaky_rule[0] if why == "detector" else MAPPED),
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
    }
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    line = f"Call {number} first."
    _write_am(scope, f"feedback_{number}.md", name=number, session="s-1", turn=1, body=line)

    def failing(*args: Any, **kwargs: Any) -> Any:
        raise OSError(5, "Input/output error")

    if why == "not written":
        monkeypatch.setattr(privacy_decide, "append_clears", failing)
    elif why == "not read":
        for module in (privacy_decide, hold_net):
            monkeypatch.setattr(module, "read_clears", failing)
    caplog.clear()
    compile_store(root, Model({number: "clear"}), monkeypatch, retire=False)
    rows = hold_rows()
    assert rows and not any(number in json.dumps(row) for row in rows)
    privacy = [r.getMessage() for r in caplog.records if r.getMessage().startswith("privacy")]
    assert privacy and not any(number in text for text in privacy)
    assert "(a page whose name is not shown)" in {row["page"] for row in rows}
