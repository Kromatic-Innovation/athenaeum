# SPDX-License-Identifier: Apache-2.0
"""A held note is tried again when something that decides about it changed, and only then
(athenaeum#4002)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import privacy_decide
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.pii_classification_decision import NOT_PII_CLASSES
from athenaeum.pii_verdicts import record_not_pii
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import content_reader_for, hold_rows, load_config, local
from athenaeum.storage.clears import Clear, append_clears, rule_revision
from athenaeum.storage.runlock import RunLock
from athenaeum.stuck_ledger import load_stuck_ledger, write_stuck_ledger
from tests.conftest import _forget_described_stores
from tests.privacy_support import MAPPED, Model, compile_store, note, opened, page, seed

UID = "bbbb0001"
PAGE = f"{UID}-moss.md"
EMAIL = "desk@mossreed.example.com"
TEXT = page(UID, "company", "Moss", f"Write to {EMAIL}.")
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")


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
        assert bool(waiting) is not batch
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
    from athenaeum.storage.hold_net import Held

    compile_store(root, Model({}), monkeypatch)
    with opened(root) as store:
        monkeypatch.setattr(store, "_cache_dir", root / "wiki" / "cache")
        memory = HeldMemory(store, load_config(root), "model")
        memory.remember("note", b"text", ((UID, (Held("rule", "detector"),)),), answered=True)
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
