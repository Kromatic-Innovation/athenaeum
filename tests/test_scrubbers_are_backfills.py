# SPDX-License-Identifier: Apache-2.0
"""The compile scrubbers are backfill commands; the compile settles instead (athenaeum#4003).

Every person, organisation, address and number here is invented.
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
from pathlib import Path
from typing import Any

import anthropic as anthropic_mod
import pytest

import athenaeum
from athenaeum import (
    _cmd_merges,
    _cmd_storage,
    pending_merges_pii,
    pii_attribution,
    privacy_questions,
    privacy_settle,
    tiers,
)
from athenaeum.cli import main
from athenaeum.doctor import check_unlooked_contact_values
from athenaeum.pii_attribution import build_attribution_context, recorded_value_key
from athenaeum.privacy_decide import UndecidedText
from athenaeum.privacy_questions import PutBack
from athenaeum.privacy_rules import active_rules, available_recognizers
from athenaeum.storage.clears import (
    BY_OPERATOR,
    OUTCOME_CLEAR,
    OUTCOME_REVOKED,
    Clear,
    append_clears,
    rule_revision,
)
from athenaeum.storage.hold_net import Held, record_hold
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import POINTER_RE
from tests.privacy_support import (
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    Model,
    compile_store,
    files_holding,
    opened,
    page,
    seed,
    text_of,
    two_notes,
    two_page_model,
)
from tests.test_batch_mode import _clean_env
from tests.test_privacy_hold_paths import EMAIL as LINE_VALUE
from tests.test_privacy_hold_paths import _auto_pages, auto_memory

EMAIL = "desk@mossreed.example.com"
OTHER = "press@mossreed.example.com"
PHONE = "+1 415 555 0134"
TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
NO_RULE = {"name": "contact-details", "description": "Not private here.", "detectors": []}
OFF = {"privacy": {"rules": [{**NO_RULE, "to": {"field": "contact_details"}}]}}
PROTECT = {"access": {"version": 2, "contact_details": {"protect": "vault"}}}
SOURCE = Path(athenaeum.__file__).parent

#: The four that only a command calls. The fifth is the compile's own helper, which keeps
#: its name and only settles now.
BACKFILLS = (
    (pii_attribution, "scrub_compiled_contact_tokens"),
    (pending_merges_pii, "scrub_pending_merges"),
    (_cmd_storage, "_scrub_merge_sidecar"),
    (_cmd_merges, "_cmd_scrub_pii"),
)
#: The modules of a compile or a merge run.
COMPILE = ("librarian", "batch", "compile_file", "tiers", "merge", "memory_passes")


def _no_scrubbers(monkeypatch: pytest.MonkeyPatch) -> None:
    def called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a backfill was called in a run")

    for module, name in BACKFILLS:
        monkeypatch.setattr(module, name, called)


# -- nothing in a run calls a backfill --------------------------------------------------


def test_no_compile_module_names_a_backfill() -> None:
    names = {name for _, name in BACKFILLS}
    found = []
    for module in COMPILE:
        for node in ast.walk(ast.parse((SOURCE / f"{module}.py").read_text(encoding="utf-8"))):
            said = getattr(node, "id", None) or getattr(node, "attr", None)
            said = node.name if isinstance(node, ast.alias) else said
            if said in names:
                found.append((module, said))
    assert not found


@TRANSPORTS
def test_a_run_calls_no_backfill_and_publishes_nothing_uncleared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    model = two_page_model()
    model.verdicts = {}  # nothing is cleared
    _no_scrubbers(monkeypatch)
    assert compile_store(root, model, monkeypatch, batch=batch) == 0
    for name in (PERSON_PAGE,):
        text = text_of(root, name)
        assert "@home.example.com" not in text and POINTER_RE.search(text)


def test_a_merge_only_run_calls_no_backfill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    auto_memory(root)
    _no_scrubbers(monkeypatch)
    model = two_page_model()
    model.verdicts = {}
    assert compile_store(root, model, monkeypatch, merge_only=True) == 0
    pages = _auto_pages(root).values()
    assert len(pages) == 2 and any(POINTER_RE.search(text) for text in pages)
    assert not any(LINE_VALUE in text for text in pages)


# -- every compile has a decider --------------------------------------------------------

#: Who calls what compiles pages, as ``(module, function)``.
CALLERS = {
    "process_one": {("librarian", "_run_entity_tier_phase")},
    "process_batch_run": {
        ("librarian", "_run_entity_tier_phase"),
        ("batch", "collect_pending_batches"),
    },
    "collect_pending_batches": {("librarian", "_run_pending_batch_collect_phase")},
    "_run_pending_batch_collect_phase": {("librarian", "_run_entity_tier_phase")},
    "compile_auto_memory": {("librarian", "_run_auto_memory_phase")},
    "merge_clusters_to_wiki": {
        ("librarian", "_run_merge_only_phase"),
        ("memory_passes", "compile_auto_memory"),
        # Named exception: it writes an export of a past state to a folder of its own, not
        # the wiki, asks no model and never scrubbed (athenaeum#4003).
        ("merge", "compile_as_of"),
    },
}
PHASES = {"_run_entity_tier_phase", "_run_auto_memory_phase", "_run_merge_only_phase"}


def _calls(tree: ast.AST) -> list[tuple[str, str]]:
    """``(function called, function it is called in)``."""
    out = []
    for outer in ast.walk(tree):
        if not isinstance(outer, ast.FunctionDef):
            continue
        for node in ast.walk(outer):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                out.append((str(name), outer.name))
    return out


def test_every_caller_of_the_compile_is_known() -> None:
    found: dict[str, set[tuple[str, str]]] = {name: set() for name in CALLERS}
    for path in SOURCE.rglob("*.py"):
        for called, inside in _calls(ast.parse(path.read_text(encoding="utf-8"))):
            if called in found:
                found[called].add((path.stem, inside))
    assert found == CALLERS


def test_each_compile_phase_runs_with_a_decider() -> None:
    tree = ast.parse((SOURCE / "librarian.py").read_text(encoding="utf-8"))
    deciding, seen = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.With) and "_deciding_privacy" in ast.dump(node.items[0]):
            deciding |= {id(inner) for inner in ast.walk(node)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in PHASES and isinstance(node.ctx, ast.Load):
            seen.append((node.id, id(node) in deciding))
    assert sorted(seen) == sorted((name, True) for name in PHASES)


def _helper(root: Path, body: str, **changes: Any) -> str:
    with opened(root) as store:
        context = build_attribution_context(store, load_config(root))
        return str(
            tiers._scrub_prose_compile_body(
                body,
                subject_uid=PERSON_UID,
                target_name="Ada Quill",
                target_type="person",
                source_ref="test",
                attribution_context=dataclasses.replace(context, **changes),
            )
        )


def test_without_a_decider_a_flagged_value_leaves_the_page(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    text = _helper(root, f"Write to {EMAIL} first.")
    assert EMAIL not in text and POINTER_RE.search(text)
    assert files_holding(root, EMAIL)  # and it is kept


def test_without_a_store_a_flagged_value_stops_the_write(tmp_path: Path) -> None:
    root = seed(tmp_path / "k", MAPPED)
    with pytest.raises(UndecidedText):
        _helper(root, f"Write to {EMAIL} first.", store=None)
    assert _helper(root, "Nothing to see.", store=None) == "Nothing to see."


@pytest.mark.parametrize("changes", [{}, {"store": None}], ids=["store", "no-store"])
def test_without_a_decider_a_failed_detector_stops_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    root = seed(tmp_path / "k", MAPPED)

    def broken(**_kwargs: Any) -> Any:
        raise RuntimeError("no")

    monkeypatch.setattr(available_recognizers(None)["email"], "detect", broken)
    with pytest.raises(UndecidedText):
        _helper(root, f"Write to {EMAIL} first.", **changes)


# -- what no rule looks for -------------------------------------------------------------


def _said(model: Model) -> Model:
    model.merge["# Ada Quill"] = f"Write to {EMAIL} first."
    return model


@TRANSPORTS
def test_a_value_no_rule_looks_for_stays_on_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", {**MAPPED, **OFF})
    two_notes(root)
    compile_store(root, _said(two_page_model()), monkeypatch, batch=batch)
    assert EMAIL in text_of(root, PERSON_PAGE)


def test_a_value_a_setting_stores_nowhere_still_leaves(tmp_path: Path) -> None:
    config = {**MAPPED, **OFF}
    config["storage"] = {
        **MAPPED["storage"],
        "routes": [{"page_type": "person", "fields": ["emails"], "to": []}],
    }
    root = seed(tmp_path / "k", config)
    assert EMAIL not in _helper(root, f"Write to {EMAIL} first.")


@TRANSPORTS
def test_a_value_a_class_routes_is_still_taken_off_at_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {**MAPPED, **OFF, **PROTECT}
    root = seed(tmp_path / "k", config)
    two_notes(root)
    compile_store(root, _said(two_page_model()), monkeypatch, batch=batch)
    assert EMAIL not in text_of(root, PERSON_PAGE)


@pytest.mark.parametrize(
    ("config", "warned"),
    [(OFF, True), (MAPPED, False), ({**OFF, **PROTECT}, False)],
    ids=["off", "shipped", "class-routed"],
)
def test_doctor_says_when_nothing_looks_for_a_contact_value(
    config: dict[str, Any], warned: bool
) -> None:
    assert bool(check_unlooked_contact_values(config)) is warned


# -- athenaeum privacy scrub ------------------------------------------------------------


def _pages(body: str, **more: str) -> dict[str, str]:
    return {PERSON_PAGE: page(PERSON_UID, "person", "Ada Quill", body), **more}


def _tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in root.rglob("*")
        if p.is_file() and not p.name.startswith(".athenaeum") and ".athenaeum" not in p.parts
    }


def _answered(root: Path, value: str, outcome: str = OUTCOME_CLEAR) -> None:
    """The owner says *value* is not private on the page, or takes that back."""
    with opened(root) as store:
        config = load_config(root)
        build_attribution_context(store, config)
        rule = next(r for r in active_rules(config) if r.name == "contact-details")
        key = recorded_value_key(store, config)
        assert key is not None
        row = Clear(
            PERSON_UID,
            rule.name,
            rule_revision(rule),
            key.of(value),
            outcome=outcome,
            by=BY_OPERATOR,
        )
        append_clears(store, [row])


@pytest.fixture
def old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A store with a page compiled before the check before a write."""
    _clean_env(monkeypatch)
    record = "0123456789abcdef0123456789abcdef"
    body = (
        f"Write to {EMAIL} or {OTHER}, or call {PHONE}. "
        f"Kept: [sensitive:contact-details:{record} — value withheld]."
    )
    root = seed(tmp_path / "k", MAPPED, pages=_pages(body))
    card = root / "vault" / "sensitivity" / "contact-details" / f"{record}.md"
    card.parent.mkdir(parents=True)
    card.write_text("---\ntype: sensitive\n---\n", encoding="utf-8")
    return root


def _scrub(root: Path, *flags: str) -> int:
    return main(["privacy", "scrub", "--all", "--path", str(root), *flags])


@pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["default", "dry-run"])
def test_scrub_counts_and_writes_nothing(
    old: Path, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    before = _tree(old)
    assert _scrub(old, *flags) == 0
    out = capsys.readouterr().out
    assert "3 value(s) on 1 page(s)" in out and EMAIL not in out and PHONE not in out
    assert _tree(old) == before


def test_scrub_applies_keeps_what_it_removes_and_does_it_once(
    old: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pointer = POINTER_RE.search(text_of(old, PERSON_PAGE))
    assert pointer is not None
    assert _scrub(old, "--apply") == 0
    text = text_of(old, PERSON_PAGE)
    for value in (EMAIL, OTHER, PHONE):
        assert value not in text
        held = files_holding(old, value)
        assert held and not [name for name in held if name.startswith("wiki/")]
    assert pointer.group(0) in text
    after = _tree(old)
    capsys.readouterr()
    assert _scrub(old, "--apply") == 0
    assert _tree(old) == after
    assert EMAIL not in capsys.readouterr().out


def test_scrub_leaves_what_the_owner_said_is_not_private(old: Path) -> None:
    _answered(old, EMAIL)
    assert _scrub(old, "--apply") == 0
    text = text_of(old, PERSON_PAGE)
    assert EMAIL in text and OTHER not in text and PHONE not in text


def test_scrub_leaves_what_the_allowlist_names(old: Path) -> None:
    (old / "wiki" / "_pii-allowlist.yml").write_text(
        f"- value: {OTHER}\n  reason: public desk\n", encoding="utf-8"
    )
    assert _scrub(old, "--apply") == 0
    text = text_of(old, PERSON_PAGE)
    assert OTHER in text and EMAIL not in text


@pytest.mark.parametrize("listed", [True, False], ids=["allowlisted", "cleared-before"])
def test_scrub_takes_off_what_the_owner_took_back(old: Path, listed: bool) -> None:
    if listed:
        (old / "wiki" / "_pii-allowlist.yml").write_text(
            f"- value: {EMAIL}\n  reason: public desk\n", encoding="utf-8"
        )
    else:
        _answered(old, EMAIL)
    _answered(old, EMAIL, OUTCOME_REVOKED)
    assert _scrub(old, "--apply") == 0
    assert EMAIL not in text_of(old, PERSON_PAGE)


def test_scrub_stops_when_the_allowlist_cannot_be_used(
    old: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (old / "wiki" / "_pii-allowlist.yml").write_text("{not yaml\n", encoding="utf-8")
    before = text_of(old, PERSON_PAGE)
    assert _scrub(old, "--apply") == 1
    assert text_of(old, PERSON_PAGE) == before
    assert "Nothing was taken off a page" in capsys.readouterr().err


def test_scrub_leaves_a_page_that_changed_since_it_was_read(old: Path) -> None:
    with opened(old) as store:
        config = load_config(old)
        kept = privacy_settle.said_not_private(store, config)
        plan = privacy_settle.plan_scrub(store, PERSON_PAGE, config, kept, 1)
        assert plan is not None and plan.spans
        path = old / "wiki" / PERSON_PAGE
        edited = path.read_text(encoding="utf-8").replace("Write to", "Please write to")
        path.write_text(edited, encoding="utf-8")
        context = build_attribution_context(store, config)
        assert not privacy_settle.scrub_page(store, plan, context)
    assert text_of(old, PERSON_PAGE) == edited


def test_scrub_stops_when_the_decisions_cannot_be_read(
    old: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (old / "wiki" / "_privacy_clears.jsonl").write_text("{not json\n", encoding="utf-8")
    before = text_of(old, PERSON_PAGE)
    assert _scrub(old, "--apply") == 1
    assert text_of(old, PERSON_PAGE) == before
    assert "Nothing was taken off a page" in capsys.readouterr().err


def test_scrub_leaves_the_page_its_own_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_env(monkeypatch)
    text = page(PERSON_UID, "person", EMAIL, f"Also {OTHER}.")
    root = seed(tmp_path / "k", MAPPED, pages={PERSON_PAGE: text})
    assert _scrub(root, "--apply") == 0
    assert EMAIL in text_of(root, PERSON_PAGE) and OTHER not in text_of(root, PERSON_PAGE)


def test_scrub_leaves_a_value_a_setting_stores_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_env(monkeypatch)
    routes = [{"page_type": "person", "fields": ["emails"], "to": []}]
    config = {**MAPPED, "storage": {**MAPPED["storage"], "routes": routes}}
    root = seed(tmp_path / "k", config, pages=_pages(f"Write to {EMAIL}."))
    assert _scrub(root, "--apply") == 0
    assert EMAIL in text_of(root, PERSON_PAGE)
    assert "stores nowhere were left" in capsys.readouterr().out


def _with_a_nameless_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: Any) -> Path:
    """A store whose one page has no uid and a number for a file name."""
    _clean_env(monkeypatch)
    text = f"---\ntype: person\nname: Plain Page\n---\n\nWrite to {EMAIL} or {OTHER}.\n"
    return seed(tmp_path / "k", config, pages={"4155550134.md": text})


@pytest.mark.parametrize("config", [MAPPED, {**MAPPED, **OFF}], ids=["shipped", "no-detectors"])
@pytest.mark.parametrize("flags", [(), ("--apply",), ("--json",)], ids=["dry", "apply", "json"])
def test_scrub_prints_no_value_and_counts_a_page_with_no_uid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    config: Any,
    flags: tuple[str, ...],
) -> None:
    root = _with_a_nameless_page(tmp_path, monkeypatch, config)

    assert _scrub(root, *flags) == 0

    said = "".join(capsys.readouterr())
    assert "4155550134" not in said and EMAIL not in said and OTHER not in said
    assert "a page without a uid (number 1 of the wiki's pages by file name)" in said
    assert ('"values": 2' if "--json" in flags else "2 value(s)") in said
    assert "athenaeum privacy settle" in said
    assert EMAIL in text_of(root, "4155550134.md")


@pytest.mark.parametrize(
    "argv",
    [
        ["settle", "--all", "--dry-run"],
        ["settle", "--all", "--dry-run", "--json"],
        ["settle", "--all"],
        ["holds"],
        ["holds", "--json"],
    ],
    ids=["count", "count-json", "settle", "holds", "holds-json"],
)
def test_no_privacy_command_names_a_page_with_no_uid_by_its_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    argv: list[str],
) -> None:
    root = _with_a_nameless_page(tmp_path, monkeypatch, MAPPED)
    cache = tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    held = [Held("contact-details", "email", 1)]
    record_hold("name:4155550134", held, writer="t", cache_dir=cache)
    waiting = PutBack("contact-details", "excluded", "0" * 32, "name:4155550134", shown="name:x")
    monkeypatch.setattr(privacy_questions, "awaiting_put_back", lambda *a: iter([waiting]))
    model = Model({EMAIL: "match", OTHER: "match"})
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kw: model.client)
    caplog.set_level("DEBUG")
    caplog.clear()

    main(["privacy", *argv, "--path", str(root)])

    out = capsys.readouterr()
    said = out.out + out.err + "".join(r.getMessage() for r in caplog.records)
    assert "4155550134" not in said
    assert "name:x" not in said
    assert "a page without a uid (number 1 of the wiki's pages by file name)" in said


def test_scrub_says_where_what_it_took_off_is_kept(
    old: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _scrub(old, "--apply") == 0

    assert "athenaeum attribution show" in capsys.readouterr().out
    kept = [p for p in old.rglob("_attribution/suspects/*.md")]
    assert kept
    assert main(["attribution", "show", kept[0].stem, "--path", str(old)]) == 0
    shown = capsys.readouterr().out
    assert EMAIL in shown or OTHER in shown or PHONE in shown


def test_scrub_stopped_in_the_middle_says_what_is_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_env(monkeypatch)
    second = page("zz000002", "person", "Bea Stone", f"Write to {OTHER}.")
    root = seed(tmp_path / "k", MAPPED, pages=_pages(f"Write to {EMAIL}.", **{"zz.md": second}))
    written: list[str] = []
    real = privacy_settle.scrub_page

    def once(store: Any, plan: Any, context: Any) -> bool:
        if written:
            raise OSError(f"a message that holds {OTHER}")
        written.append(plan.name)
        return real(store, plan, context)

    monkeypatch.setattr(privacy_settle, "scrub_page", once)

    assert _scrub(root, "--apply") == 1

    said = "".join(capsys.readouterr())
    assert "stopped at" in said and "(OSError)" in said
    assert "Written: " in said and "Not written: " in said
    assert OTHER not in said and EMAIL not in said


@pytest.mark.parametrize("argv", [["scrub"], ["settle", "--dry-run"]], ids=["scrub", "settle"])
def test_a_caller_with_no_grant_is_told_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    _clean_env(monkeypatch)
    config = {**MAPPED, "access": {"version": 2}}
    root = seed(tmp_path / "k", config, pages=_pages(f"Write to {EMAIL}."))

    assert main(["privacy", *argv, "--all", "--path", str(root)]) == 1

    out = capsys.readouterr()
    assert "cannot be read: AccessDenied" in out.err and "0 page(s)" not in out.out


@TRANSPORTS
def test_a_merge_discards_an_address_stored_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {**MAPPED, **OFF}
    routes = [
        {"page_type": "person", "fields": ["emails"], "to": []},
        {
            "page_type": "person",
            "fields": ["phones", "former_emails", "alt_emails"],
            "to": ["vault"],
        },
    ]
    config["storage"] = {**MAPPED["storage"], "routes": routes}
    root = seed(tmp_path / "k", config)
    two_notes(root)

    compile_store(root, _said(two_page_model()), monkeypatch, batch=batch)

    text = text_of(root, PERSON_PAGE)
    assert "Write to" in text and EMAIL not in text


@pytest.mark.parametrize("argv", [["scrub"], ["scrub", "x", "--all"]], ids=["neither", "both"])
def test_scrub_wants_one_page_or_all(tmp_path: Path, argv: list[str]) -> None:
    (tmp_path / "wiki").mkdir()
    assert main(["privacy", *argv, "--path", str(tmp_path)]) == 2


# -- the other backfills still run ------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["decisions", "scrub-pii"],
        ["decisions", "scrub-pii", "--apply"],
        ["storage", "migrate-pii", "--all"],
        ["storage", "migrate-pii", "--all", "--apply"],
    ],
    ids=" ".join,
)
def test_each_other_backfill_runs(old: Path, argv: list[str]) -> None:
    assert main([*argv, "--path", str(old)]) == 0
