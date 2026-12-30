# SPDX-License-Identifier: Apache-2.0
"""The check before a public page is written: what is held, and what may pass (athenaeum#4002)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import sensitivity, storage
from athenaeum.config_core import ConfigFileError
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.pii_classification_decision import NOT_PII_CLASSES
from athenaeum.pii_verdicts import record_not_pii
from athenaeum.privacy_rules import active_rules
from athenaeum.request_context import RequestContext
from athenaeum.storage import HeldPublicWrite, hold_rows
from athenaeum.storage.backend import NotFoundError
from athenaeum.storage.clears import (
    ANY_PAGE,
    BY_ALLOWLIST,
    BY_LIBRARIAN,
    BY_NAME_FIELD,
    BY_OPERATOR,
    CLEARS_FILENAME,
    OUTCOME_REVOKED,
    Clear,
    append_clears,
    rule_revision,
)
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import discard_marker, pointer_text
from athenaeum.storage.routing import Ref
from athenaeum.storage.runlock import RunLock
from tests.privacy_support import MAPPED, UNMAPPED, VAULT_ADAPTER, opened, page, seed

UID = "bbbb0001"
NAME = f"{UID}-moss-and-reed.md"
EMAIL = "desk@mossreed.example.com"
PHONE = "+1 415 555 0134"
STREET = "123 Maple Street, Springfield, IL 62704"
BODY = f"Write to {EMAIL} or call {PHONE}."
RULE = "contact-details"


class Store:
    """An open store, with short ways to write a page and to record a decision."""

    def __init__(self, root: Path, facade: Any) -> None:
        self.root, self.facade = root, facade
        self.config = load_config(root)

    def text(self, body: str, *, uid: str = UID, name: str = "Moss and Reed") -> str:
        return page(uid, "company", name, body)

    def put(self, body: str, file: str = NAME, **meta: str) -> None:
        self.facade.pages.put(file, self.text(body, **meta).encode("utf-8"))

    def on_disk(self, body: str, name: str = NAME) -> str:
        """A page that was there before, whatever is in it."""
        text = self.text(body)
        (self.root / "wiki" / name).write_text(text, encoding="utf-8")
        return text

    def read(self, name: str = NAME) -> str | None:
        path = self.root / "wiki" / name
        return path.read_text(encoding="utf-8") if path.exists() else None

    def clear(self, value: str, **changes: Any) -> None:
        context = build_attribution_context(self.facade, self.config)
        rule = next(r for r in active_rules(self.config) if r.name == changes.get("rule", RULE))
        row = {
            "page": UID,
            "rule": rule.name,
            "rev": rule_revision(rule),
            "key": value_key_for(context, value),
            "by": BY_LIBRARIAN,
        }
        append_clears(self.facade, [Clear(**{**row, **changes})])

    def allow(self, *entries: dict[str, str]) -> None:
        path = self.root / "wiki" / "_pii-allowlist.yml"
        path.write_text(json.dumps([{**e, "reason": "public"} for e in entries]), encoding="utf-8")


@pytest.fixture
def make(tmp_path: Path) -> Iterator[Callable[..., Store]]:
    contexts = []

    def build(config: dict[str, Any] = MAPPED) -> Store:
        root = seed(tmp_path / f"k{len(contexts)}", config, pages={})
        context = opened(root)
        contexts.append(context)
        return Store(root, context.__enter__())

    yield build
    for context in contexts:
        context.__exit__(None, None, None)


@pytest.fixture
def store(make: Callable[..., Store]) -> Store:
    return make()


@pytest.fixture
def pay_rule(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A second rule, whose detector flags every address at ``mossreed``."""

    class Mossreed:
        name = "mossreed"

        def detect(self, *, text: str, frontmatter: Any) -> list[Any]:
            start = text.find(EMAIL)
            if start < 0:
                return []
            span = (start, start + len(EMAIL))
            return [sensitivity.SensitivityMatch(recognizer=self.name, value=EMAIL, span=span)]

    known = dict(sensitivity._REGISTERED_RECOGNIZERS)
    monkeypatch.setattr(sensitivity, "_REGISTERED_RECOGNIZERS", known)
    sensitivity.register_recognizer(Mossreed())
    rule = {
        "name": "clients",
        "description": "Who our clients are.",
        "detectors": ["mossreed"],
        "to": {"field": "client_notes", "in": "vault"},
    }
    return {**MAPPED, "privacy": {"rules": [rule]}}


# -- held or published ---------------------------------------------------------------


@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
@pytest.mark.parametrize("body", [BODY, EMAIL, PHONE, f"Visit {STREET}."])
def test_a_page_with_a_value_nobody_cleared_is_not_published(
    make: Callable[..., Store], config: dict[str, Any], body: str
) -> None:
    store = make(config)
    with pytest.raises(HeldPublicWrite):
        store.put(body)
    assert store.read() is None


def test_a_page_whose_values_are_cleared_is_published_byte_for_byte(store: Store) -> None:
    store.clear(EMAIL)
    with pytest.raises(HeldPublicWrite) as caught:
        store.put(BODY)
    assert [(h.detector, h.count) for h in caught.value.held] == [("phone", 1)]
    store.clear(PHONE)
    store.put(BODY)
    assert store.read() == store.text(BODY)


@pytest.mark.parametrize("cleared", [False, True])
def test_the_net_never_changes_a_byte(store: Store, cleared: bool) -> None:
    text = store.text(f"{BODY}  \r\n\ttail {pointer_text(RULE, 'a' * 32)}")
    if cleared:
        store.clear(EMAIL)
        store.clear(PHONE)
    try:
        store.facade.pages.put(NAME, text.encode("utf-8"))
    except HeldPublicWrite:
        assert not cleared and store.read() is None
    else:
        assert cleared and (store.root / "wiki" / NAME).read_bytes() == text.encode("utf-8")


def test_a_page_without_a_flagged_value_opens_no_record(store: Store) -> None:
    (store.root / "wiki" / CLEARS_FILENAME).write_text("not a row\n", encoding="utf-8")
    store.put("They print by hand.")
    assert store.read() == store.text("They print by hand.")


# -- the report ----------------------------------------------------------------------


def test_a_hold_is_counted_and_reported_without_the_value(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    before = storage.hold_counts()
    with caplog.at_level(logging.DEBUG), pytest.raises(HeldPublicWrite) as caught:
        store.put(f"{BODY} Again: {EMAIL}. Or {STREET}.")
    rows = hold_rows()
    assert {(r["page"], r["rule"], r["detector"], r["count"]) for r in rows} == {
        (UID, RULE, "email", 1),
        (UID, RULE, "phone", 1),
        (UID, RULE, "street-address", 1),
    }
    assert {r["writer"] for r in rows} == {"system:cli"}
    assert storage.hold_counts() == before + 1
    told = "\n".join([str(caught.value), caplog.text, json.dumps(rows), repr(caught.value)])
    assert UID in told and RULE in told
    for secret in (EMAIL, "desk", "mossreed", PHONE, "555", "0134", "Maple"):
        assert secret not in told


@pytest.mark.parametrize(
    "uid, name", [("", "auto-desk-mossreed-example-com.md"), (EMAIL, NAME), (PHONE, NAME)]
)
def test_a_page_named_after_the_value_is_not_named_in_the_report(
    store: Store, caplog: pytest.LogCaptureFixture, uid: str, name: str
) -> None:
    with pytest.raises(HeldPublicWrite) as caught:
        store.put(BODY, name, uid=uid)
    told = f"{caught.value} {caplog.text} {json.dumps(hold_rows())}".casefold()
    assert "desk" not in told and "0134" not in told


def test_a_report_that_cannot_be_written_still_holds(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise OSError("no space")

    monkeypatch.setattr("athenaeum.storage.local.ledger", refuse)
    with pytest.raises(HeldPublicWrite):
        store.put(BODY)
    assert store.read() is None


# -- what the page already has -------------------------------------------------------


def test_a_value_the_page_has_does_not_block_other_edits(store: Store) -> None:
    store.on_disk(BODY)
    store.put(f"{BODY}\n\nThey print by hand. Again: {EMAIL.upper()}.")
    assert "by hand" in (store.read() or "")


def test_redaction_of_one_value_is_not_blocked_by_another(store: Store) -> None:
    store.on_disk(BODY)
    store.put(f"Call {PHONE}.")
    assert EMAIL not in (store.read() or "")


@pytest.mark.parametrize("new", ["sk@mossreed.example.com", "helpdesk@mossreed.example.com"])
def test_a_longer_or_shorter_value_is_not_the_one_the_page_has(store: Store, new: str) -> None:
    old = store.on_disk(BODY)
    with pytest.raises(HeldPublicWrite):
        store.put(f"{BODY} Or {new}.")
    assert store.read() == old


@pytest.mark.parametrize("longer", [f"{EMAIL}.example", f"front{EMAIL}"])
def test_a_clear_does_not_cover_a_longer_value(store: Store, longer: str) -> None:
    store.clear(EMAIL)
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL} or {longer}.")


def test_a_value_only_in_the_old_frontmatter_is_not_on_the_page(store: Store) -> None:
    text = store.text("Nothing.").replace("---\n\n#", f"emails: [{EMAIL}]\n---\n\n#", 1)
    (store.root / "wiki" / NAME).write_text(text, encoding="utf-8")
    with pytest.raises(HeldPublicWrite):
        store.put(BODY)


# -- pointers ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text", [pointer_text(RULE, "0" * 32), discard_marker(RULE), pointer_text("pii", "a1" * 16)]
)
def test_a_real_pointer_passes(store: Store, text: str) -> None:
    store.put(f"Write to {text}.")
    assert text in (store.read() or "")


@pytest.mark.parametrize(
    "text",
    [
        f"[sensitive:{RULE}:{'0' * 32} — {EMAIL}]",
        f"[sensitive:{RULE} — {PHONE}]",
        f"[sensitive:{EMAIL}]",
        pointer_text("415-555-0134", "a" * 32),
        f"{pointer_text(RULE, 'a' * 32)}{EMAIL}",
        f"{EMAIL}{pointer_text(RULE, 'a' * 32)}",
    ],
    ids=["prose", "marker-prose", "no-id", "value-as-name", "after", "before"],
)
def test_text_that_only_looks_like_a_pointer_or_touches_one_is_held(
    store: Store, text: str
) -> None:
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {text}.")


# -- who may clear -------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"page": "bbbb0002"},
        {"rule": "health"},
        {"rev": "0" * 64},
        {"outcome": OUTCOME_REVOKED},
        {"page": ANY_PAGE},
        {"by": BY_ALLOWLIST},
        {"by": BY_ALLOWLIST, "page": ANY_PAGE},
        {"by": BY_NAME_FIELD},
    ],
    ids=str,
)
def test_a_row_that_does_not_stand_for_this_page_clears_nothing(
    store: Store, changes: dict[str, Any]
) -> None:
    if "rule" in changes:
        context = build_attribution_context(store.facade, store.config)
        key = value_key_for(context, EMAIL)
        append_clears(store.facade, [Clear(UID, "health", "0" * 64, key)])
    else:
        store.clear(EMAIL, **changes)
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.")


def test_one_rules_clear_does_not_cover_what_another_rule_flags(
    make: Callable[..., Store], pay_rule: dict[str, Any]
) -> None:
    store = make(pay_rule)
    store.clear(EMAIL)
    with pytest.raises(HeldPublicWrite) as caught:
        store.put(f"Write to {EMAIL}.")
    assert [h.rule for h in caught.value.held] == ["clients"]
    store.clear(EMAIL, rule="clients")
    store.put(f"Write to {EMAIL}.")


def test_an_operators_row_outlives_a_change_of_the_rule(store: Store) -> None:
    store.clear(EMAIL, by=BY_OPERATOR, rev="0" * 64)
    store.put(f"Write to {EMAIL}.")


@pytest.mark.parametrize(
    "entry",
    [{"value": EMAIL}, {"pattern": r"[^@]+@mossreed\.example\.com"}],
    ids=["value", "pattern"],
)
def test_the_allowlist_is_read_as_it_is_now(store: Store, entry: dict[str, str]) -> None:
    store.allow(entry)
    store.put(f"Write to {EMAIL}.")
    assert EMAIL in (store.read() or "")
    store.allow()  # the entry is gone; no run has said so in the ledger
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.", "bbbb0002-other.md", uid="bbbb0002")


def test_a_pattern_must_match_the_whole_value(store: Store) -> None:
    store.allow({"pattern": r"desk@mossreed"})
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.")


@pytest.mark.parametrize("entry", [{"value": EMAIL}, {"pattern": r".*mossreed.*"}])
def test_the_allowlist_outranks_what_the_librarian_said(
    store: Store, entry: dict[str, str]
) -> None:
    store.clear(EMAIL, outcome=OUTCOME_REVOKED)
    store.allow(entry)
    store.put(f"Write to {EMAIL}.")


@pytest.mark.parametrize("entry", [{"value": EMAIL}, {"pattern": r".*mossreed.*"}])
def test_the_operator_outranks_the_allowlist_on_the_page_asked_about(
    store: Store, entry: dict[str, str]
) -> None:
    store.clear(EMAIL, by=BY_OPERATOR, outcome=OUTCOME_REVOKED)
    store.allow(entry)
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.")


def test_a_not_pii_verdict_holds_for_its_own_page(store: Store) -> None:
    with RunLock(store.root) as lock:
        record_not_pii(
            store.facade,
            page_id=UID,
            value=EMAIL,
            verdict_class=sorted(NOT_PII_CLASSES)[0],
            decided_by="operator",
            lock=lock,
        )
    store.put(f"Write to {EMAIL}.")
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.", "bbbb0002-other.md", uid="bbbb0002")


def test_a_page_named_by_an_address_keeps_it_only_while_it_has_that_name(store: Store) -> None:
    store.clear(EMAIL, by=BY_NAME_FIELD)
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.")
    store.put(f"Write to {EMAIL}.", name=EMAIL)
    assert EMAIL in (store.read() or "")


def test_raw_cannot_set_pii_true_to_pass(store: Store) -> None:
    text = store.text(BODY).replace("type: company\n", "type: company\npii: true\n")
    for _ in range(2):
        with pytest.raises(HeldPublicWrite):
            store.facade.pages.put(NAME, text.encode("utf-8"))
        plain = store.text("Nothing.").replace("type: company\n", "type: company\npii: true\n")
        store.facade.pages.put(NAME, plain.encode("utf-8"))


# -- what cannot be read -------------------------------------------------------------


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        ("ledger", f"line 2 of {CLEARS_FILENAME}"),
        ("key", "what it holds is not a key"),
        ("no-key", "key of the value hashes is missing"),
        ("short-key", "what it holds is not a key"),
        ("allowlist-dir", "the verdicts in _verdicts/"),
    ],
)
def test_a_record_that_cannot_be_read_holds_the_page_and_no_other(
    store: Store, damage: str, named: str, caplog: pytest.LogCaptureFixture
) -> None:
    store.clear(EMAIL)
    key = store.root / "vault" / "_attribution" / "_key"
    if damage == "ledger":
        path = store.root / "wiki" / CLEARS_FILENAME
        path.write_text(path.read_text(encoding="utf-8") + '{"v":1,"page"\n', encoding="utf-8")
    elif damage == "key":
        key.write_text("not hex\n", encoding="utf-8")
    elif damage == "short-key":
        key.write_text("ab\n", encoding="utf-8")
    elif damage == "no-key":
        key.unlink()
    else:
        path = store.root / "wiki" / "_verdicts" / "2024-01.jsonl"
        path.parent.mkdir()
        path.write_bytes(b"\xff\xfe\n")
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {EMAIL}.")
    assert named in caplog.text and EMAIL not in caplog.text
    if damage == "no-key":
        assert not key.exists()  # the check makes no key
    store.put("They print by hand.", "bbbb0002-other.md", uid="bbbb0002")


@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_the_key_is_found_where_the_store_keeps_it(
    make: Callable[..., Store], config: dict[str, Any]
) -> None:
    store = make(config)
    store.clear(EMAIL)
    store.put(f"Write to {EMAIL}.")
    # An earlier version kept the key in wiki/. The check reads it there and moves nothing.
    (key,) = store.root.rglob("_attribution/_key")
    old = store.root / "wiki" / "_attribution" / "_key"
    old.parent.mkdir()
    key.rename(old)
    store.put(f"Do write to {EMAIL}.", "bbbb0001-old-key.md")
    assert list(store.root.rglob("_key*")) == [old]


@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_a_key_that_cannot_be_used_holds_what_the_allowlist_has(
    make: Callable[..., Store], config: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    store = make(config)
    store.allow({"value": EMAIL})
    store.put(f"Write to {EMAIL}.")  # no key yet, and nothing recorded
    assert not list(store.root.rglob("_attribution"))  # none is made to look
    build_attribution_context(store.facade, store.config)
    (key,) = store.root.rglob("_attribution/_key")
    key.write_text("not a key\n", encoding="utf-8")
    with pytest.raises(HeldPublicWrite, match="cannot be read") as caught:
        store.put(f"Do write to {EMAIL}.", "bbbb0003-new.md", uid="bbbb0003")
    assert "privacy settle" not in str(caught.value)  # it would not help
    assert "is not a key" in caplog.text and EMAIL not in caplog.text
    assert key.read_text(encoding="utf-8") == "not a key\n"


def test_settings_that_cannot_be_used_are_an_error_and_not_a_hold(store: Store) -> None:
    """The rules in the file are not known, so nothing is written and nothing is counted."""
    text = store.text(BODY).encode("utf-8")
    (store.root / "athenaeum.yaml").write_text("storage: [", encoding="utf-8")
    ref = Ref("pages", NAME)
    for attempt in (
        lambda: store.put(BODY),
        lambda: store.put("Nothing."),
        lambda: store.facade.would_hold(ref, text),
        lambda: store.facade.undecided_values(NAME, text),
        lambda: storage.dir_view(store.root / "wiki").pages.put(NAME, text),
    ):
        with pytest.raises(ConfigFileError) as caught:
            attempt()
        assert not isinstance(caught.value, HeldPublicWrite)
    assert store.read() is None and hold_rows() == [] and storage.hold_counts() == 0


def test_a_detector_that_fails_holds_a_changed_page(
    store: Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(self: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(f"cannot read {EMAIL}")

    store.put("They print by hand.")
    recognizer = sensitivity.available_recognizers(None)["email"]
    monkeypatch.setattr(type(recognizer), "detect", broken)
    with pytest.raises(HeldPublicWrite):
        store.put("They print by machine.")
    assert EMAIL not in caplog.text
    stamped = store.text("They print by hand.").replace("type: company", "type: company\nkind: x")
    store.facade.pages.put(NAME, stamped.encode("utf-8"))  # the body is what it was


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xfe" + BODY.encode(),
        f"---\nuid: [{UID}\nnote: {EMAIL}\n---\n\nText.\n".encode(),
        f"---\n- {EMAIL}\n---\n\nText.\n".encode(),
        f"\n---\nnote: {EMAIL}\n---\n\nText.\n".encode(),
    ],
    ids=["not-text", "bad-yaml", "a-list", "late-block"],
)
def test_a_page_whose_parts_cannot_be_told_apart_is_checked_whole(
    store: Store, data: bytes
) -> None:
    with pytest.raises(HeldPublicWrite):
        store.facade.pages.put(NAME, data)
    assert store.read() is None


def test_a_value_a_setting_stores_nowhere_is_held_whatever_was_cleared(
    make: Callable[..., Store],
) -> None:
    config = {
        "storage": {
            "history": "none",
            "adapters": VAULT_ADAPTER,
            "routes": [{"page_type": "company", "fields": ["emails"], "to": []}],
        }
    }
    store = make(config)
    store.clear(EMAIL)
    store.clear(PHONE)
    with pytest.raises(HeldPublicWrite):
        store.put(BODY)
    store.put(f"Call {PHONE}.")


# -- every door of the storage layer -------------------------------------------------


def _facade_put(store: Store, data: bytes) -> None:
    store.facade.pages.put(NAME, data)


def _view_page_put(store: Store, data: bytes) -> None:
    storage.dir_view(store.root / "wiki").pages.put(NAME, data)


def _view_file_put(store: Store, data: bytes) -> None:
    storage.dir_view(store.root).files.put(f"wiki/{NAME}", data)


def _write_file(store: Store, data: bytes) -> None:
    storage.write_file(store.root / "wiki" / NAME, data)


def _redact_file(store: Store, data: bytes) -> None:
    storage.redact_file(store.root / "wiki" / NAME, data)


def _facade_append(store: Store, data: bytes) -> None:
    cut = data.index(b"mossreed")
    store.facade.pages.append(NAME, data[:cut])
    store.facade.pages.append(NAME, data[cut:])


def _view_append(store: Store, data: bytes) -> None:
    cut = data.index(b"mossreed")
    files = storage.dir_view(store.root / "wiki").files
    files.append(NAME, data[:cut])
    files.append(NAME, data[cut:])


def _transaction(store: Store, data: bytes) -> None:
    from athenaeum.storage.backend import Key

    with store.facade.transaction() as txn:
        txn.put(storage.DEFAULT_ADAPTER_NAME, Key("pages", NAME), data, expect=None)


def _facade_move(store: Store, data: bytes) -> None:
    store.facade.quarantine.put(f"_quarantine/{NAME}", data)
    store.facade.move(Ref("quarantine", f"_quarantine/{NAME}"), Ref("pages", NAME))


def _view_move(store: Store, data: bytes) -> None:
    files = storage.dir_view(store.root / "wiki").files
    files.put("_quarantine/held.md", data)
    files.move("_quarantine/held.md", NAME)


def _restore_undo(store: Store, data: bytes) -> None:
    from athenaeum.storage.undo import restore_undo

    (store.root / "wiki" / NAME).write_bytes(data)
    undo_id = store.facade._undo_copy(storage.DEFAULT_ADAPTER_NAME, _key())
    (store.root / "wiki" / NAME).unlink()
    restore_undo(store.facade, undo_id)


def _key() -> Any:
    from athenaeum.storage.backend import Key

    return Key("pages", NAME)


DOORS = {
    f.__name__.strip("_"): f
    for f in (
        _facade_put,
        _view_page_put,
        _view_file_put,
        _write_file,
        _redact_file,
        _facade_append,
        _view_append,
        _transaction,
        _facade_move,
        _view_move,
        _restore_undo,
    )
}


@pytest.mark.parametrize("cleared", [False, True], ids=["held", "cleared"])
@pytest.mark.parametrize("door", sorted(DOORS))
def test_every_door_of_the_store_is_checked(store: Store, door: str, cleared: bool) -> None:
    data = store.text(f"Write to {EMAIL}.").encode("utf-8")
    if cleared:
        store.clear(EMAIL)
        DOORS[door](store, data)
        assert (store.root / "wiki" / NAME).read_bytes() == data
        return
    with pytest.raises(HeldPublicWrite):
        DOORS[door](store, data)
    assert EMAIL not in (store.read() or "")


def test_a_held_append_leaves_the_page_as_it_was(store: Store) -> None:
    old = store.on_disk("They print by hand.")
    with pytest.raises(HeldPublicWrite):
        store.facade.pages.append(NAME, EMAIL.encode())
    assert store.read() == old


def test_a_store_in_memory_is_checked_too(tmp_path: Path) -> None:
    config = {"storage": {"backend": "memory"}}
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade(config, tmp_path / "k", create=True)
        try:
            with pytest.raises(HeldPublicWrite):
                facade.pages.put(NAME, page(UID, "company", "Moss", BODY).encode())
            with pytest.raises(NotFoundError):
                facade.pages.read(NAME)
        finally:
            storage.close_facade(facade)


def test_another_searchable_location_is_checked_and_a_private_one_is_not(
    make: Callable[..., Store],
) -> None:
    policy = {"embedded": True, "recallable": True, "merge_eligible": True}
    team = {"backing_store": "markdown", "surface_root": "team", "corpus_policy": policy}
    store = make(
        {"storage": {"history": "none", "adapters": {**VAULT_ADAPTER, "team": team}}}
    )
    data = store.text(BODY).encode("utf-8")
    with pytest.raises(HeldPublicWrite):
        store.facade.pages.put(NAME, data, location="team")
    assert not (store.root / "team" / NAME).exists()
    store.facade.pages.put(NAME, data, location="vault")
    assert (store.root / "vault" / NAME).read_bytes() == data


@pytest.mark.parametrize("door", ["facade", "view"])
def test_whatever_search_lists_in_a_location_is_checked(
    make: Callable[..., Store], door: str
) -> None:
    """The names are asked of search itself, so the two rules cannot part."""
    from athenaeum.search import _extra_page_kept

    policy = {"embedded": True, "recallable": True, "merge_eligible": True}
    team = {"backing_store": "markdown", "surface_root": "team", "corpus_policy": policy}
    store = make(
        {"storage": {"history": "none", "adapters": {**VAULT_ADAPTER, "team": team}}}
    )
    data = store.text(BODY).encode("utf-8")
    names = [
        "a.md", "_notes.md", "sub/_x.md", ".h.md", "sub/.h.md", "a/b/c.md",
        "_store/x.md", "sub/_store/x.md", "x.txt",
    ]  # fmt: skip
    listed = {name for name in names if _extra_page_kept(name, "team", False, None, None)}
    assert listed == set(names[:6])
    held = set()
    for name in names:
        try:
            if door == "facade":
                store.facade.pages.put(name, data, location="team")
            else:
                storage.dir_view(store.root / "team").files.put(name, data)
        except HeldPublicWrite:
            held.add(name)
    assert held == listed


def test_a_hidden_page_that_search_lists_is_checked(store: Store) -> None:
    from athenaeum.search import _iter_wiki_entries

    files = storage.dir_view(store.root / "wiki").files
    files.put(".hidden.md", store.text("Nothing.").encode("utf-8"))
    assert ".hidden.md" in [name for name, _ in _iter_wiki_entries(store.facade)]
    with pytest.raises(HeldPublicWrite):
        files.put(".other.md", store.text(BODY).encode("utf-8"))


@pytest.mark.parametrize("name", ["_pending_questions.md", "_index.md"])
def test_the_engines_own_files_are_not_pages(store: Store, name: str) -> None:
    storage.dir_view(store.root / "wiki").files.put(name, BODY.encode())


def test_would_hold_answers_and_reports_without_writing(store: Store) -> None:
    ref, data = Ref("pages", NAME), store.text(BODY).encode("utf-8")
    assert store.facade.would_hold(ref, data)
    assert len(hold_rows()) == 2 and store.read() is None
    store.clear(EMAIL)
    store.clear(PHONE)
    assert not store.facade.would_hold(ref, data)
    assert len(hold_rows()) == 2


# -- a value matched and cleared for one page ----------------------------------------


@pytest.mark.parametrize("value", [EMAIL, STREET])
@pytest.mark.parametrize("index", ["there", "missing", "damaged"])
@pytest.mark.parametrize("config", [MAPPED, UNMAPPED], ids=["mapped", "unmapped"])
def test_a_value_withheld_from_the_page_is_not_let_back_by_the_librarians_clear(
    make: Callable[..., Store], config: dict[str, Any], index: str, value: str
) -> None:
    """After a merge the page can have both: a match of its own and a carried clear."""
    from athenaeum.privacy_decide import deciding, settle_text
    from tests.test_privacy_decide import Client, decisions

    store = make(config)
    context = build_attribution_context(store.facade, store.config)
    with deciding(Client(decisions({value: "match"})), store.config, None):
        settled = settle_text(
            f"Write to {value}.",
            page=UID,
            page_type="company",
            page_name="Moss and Reed",
            source_ref="note.md",
            context=context,
        )
    assert value not in settled.text
    (path,) = store.root.rglob("sensitivity/contact-details/_index.jsonl")
    if index == "missing":
        path.unlink()
    elif index == "damaged":
        path.write_text(path.read_text(encoding="utf-8") + "{\n", encoding="utf-8")
    store.clear(value)
    with pytest.raises(HeldPublicWrite):
        store.put(f"Write to {value}.")
    store.put(settled.text)
    # Another page was never asked to keep it back, and a person's word comes first.
    store.clear(value, page="bbbb0002")
    store.put(f"Write to {value}.", "bbbb0002-other.md", uid="bbbb0002")
    store.clear(value, by=BY_OPERATOR)
    store.put(f"Write to {value}.")


def test_the_withheld_values_are_read_once_and_again_after_a_change(
    make: Callable[..., Store], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Listing the folder for each value, or for each page, takes seconds in a large store."""
    from athenaeum.storage import hold_net
    from athenaeum.storage.withheld import Card

    monkeypatch.setattr(hold_net, "_SETTLED_NS", 0)
    listings = []
    real = hold_net._CardFolder._unnamed
    monkeypatch.setattr(
        hold_net._CardFolder,
        "_unnamed",
        lambda self, named: listings.append(1) or real(self, named),
    )
    store = make()
    values = [f"desk{n}@mossreed.example.com" for n in range(4)]
    for uid in (UID, "bbbb0002", "bbbb0003"):
        for value in values:
            store.clear(value, page=uid)
    folder = store.root / "vault" / "sensitivity" / RULE
    folder.mkdir(parents=True)

    def card(number: int, value: str, page: str) -> None:
        made = Card(f"{number:02x}" * 16, RULE, "emails", "matched", (page,), value=value)
        (folder / f"{made.record_id}.md").write_text(made.render(value), encoding="utf-8")

    card(1, "else@mossreed.example.com", UID)
    store.put(" ".join(values))
    store.put(" ".join(values), "bbbb0002-other.md", uid="bbbb0002")
    assert len(listings) == 1
    # A card the index does not name, as after a crash between the two writes.
    card(2, values[2], "bbbb0003")
    with pytest.raises(HeldPublicWrite):
        store.put(" ".join(values), "bbbb0003-other.md", uid="bbbb0003")
    assert len(listings) == 2


@pytest.mark.parametrize("strict_first", [True, False])
def test_every_open_store_of_a_page_is_asked(tmp_path: Path, strict_first: bool) -> None:
    """Two stores open on one root with different rules: one that holds is enough."""
    shipped = {"storage": {"history": "none"}}
    off = {"name": RULE, "description": "Off.", "detectors": [], "to": {"field": "contact_details"}}
    loose = {**shipped, "privacy": {"rules": [off]}}
    root = tmp_path / "k"
    (root / "wiki").mkdir(parents=True)
    page_path = root / "wiki" / NAME
    with storage.acting_as(RequestContext.system("cli")):
        order = [shipped, loose] if strict_first else [loose, shipped]
        stores = [storage.open_facade(cfg, root, create=True) for cfg in order]
        try:
            text = page(UID, "company", "Moss", BODY).encode()
            with pytest.raises(HeldPublicWrite):
                storage.dir_view(page_path.parent).pages.put(NAME, text)
            assert not page_path.exists()
        finally:
            for store in stores:
                storage.close_facade(store)
