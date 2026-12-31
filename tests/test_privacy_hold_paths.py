# SPDX-License-Identifier: Apache-2.0
"""Every way athenaeum writes a public page meets the check, and copes with it (athenaeum#4002).

For each writer: a value nobody cleared does not reach the page, what the writer was to
write from is still there, and the next item is still done. A cleared value goes through.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii, storage, tiers
from athenaeum.answer_ingest import IngestAnswersReport, ingest_answers
from athenaeum.corrections import HELD_FOR_PRIVACY, process_correction_record
from athenaeum.decision_answers import apply_decision_answers, write_decision_answer
from athenaeum.dedupe import find_duplicate_persons, merge_duplicate_persons
from athenaeum.entity_rename import apply_rename, build_rename_preview
from athenaeum.merge import merge_clusters_to_wiki
from athenaeum.merge_resolution import resolve_merge
from athenaeum.note_corrections import apply_batch, load_batch
from athenaeum.page_decompose import _attach_to_target
from athenaeum.page_recompile_apply import write_apply
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.pii_attribution import build_attribution_context, value_key_for
from athenaeum.privacy_decide import deciding
from athenaeum.privacy_rules import active_rules
from athenaeum.storage import HeldPublicWrite, facade_for, hold_rows
from athenaeum.storage.clears import Clear, append_clears, rule_revision
from athenaeum.storage.loading import load_config
from athenaeum.storage.markers import POINTER_RE
from tests.conftest import init_git_repo
from tests.privacy_support import (
    COMPANY_PAGE,
    COMPANY_UID,
    GENERAL_EMAIL,
    MAPPED,
    PERSON_PAGE,
    PERSON_UID,
    PRIVATE_EMAIL,
    UNMAPPED,
    Model,
    allow,
    compile_store,
    files_holding,
    leave_undecided_in_the_text,
    ledger_rows,
    note,
    opened,
    page,
    seed,
    text_of,
    two_notes,
    two_page_model,
)
from tests.store_support import wiki_index
from tests.test_page_recompile_apply import _BODY, _simple_plan, _write_page
from tests.test_privacy_decide import Client, decisions

TRANSPORTS = pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
DECIDED = pytest.mark.parametrize("cleared", [False, True], ids=["held", "cleared"])
EMAIL = "desk@mossreed.example.com"
LINE = f"Write to {EMAIL} first."


def raw_notes(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "raw").rglob("*.md") if "answers" not in p.parts)


def clear(store: Any, uid: str, value: str = EMAIL, config: Any = None) -> None:
    context = build_attribution_context(store, config)
    rule = next(r for r in active_rules(config) if r.name == "contact-details")
    key = value_key_for(context, value)
    append_clears(store, [Clear(uid, rule.name, rule_revision(rule), key, "operator")])


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "wiki").mkdir(parents=True)
    return path


# -- a real compile ------------------------------------------------------------------


@TRANSPORTS
def test_a_compile_that_skips_the_decision_cannot_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    allow(root, GENERAL_EMAIL)
    two_notes(root)
    before = text_of(root, PERSON_PAGE)
    real = tiers._scrub_prose_compile_body

    def skipped(body: Any, **kwargs: Any) -> Any:
        return body if kwargs["subject_uid"] == PERSON_UID else real(body, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(tiers, "_scrub_prose_compile_body", skipped)
        compile_store(root, two_page_model(), monkeypatch, batch=batch)

    assert text_of(root, PERSON_PAGE) == before
    assert files_holding(root, PRIVATE_EMAIL) == set()  # nothing parked under wiki/ either
    assert GENERAL_EMAIL in text_of(root, COMPANY_PAGE)  # the other page is written
    (kept,) = raw_notes(root)
    assert kept.startswith("20240410")
    assert {(r["page"], r["rule"], r["detector"]) for r in hold_rows()} == {
        (PERSON_UID, "contact-details", "email")
    }

    # Kept, tried again, and settled once the decision is made.
    note(root, 0, "Ada Quill gave a personal address today, again.\n")
    compile_store(root, two_page_model(), monkeypatch, batch=batch)
    assert raw_notes(root) == []
    assert POINTER_RE.search(text_of(root, PERSON_PAGE))


@TRANSPORTS
def test_a_cleared_page_is_published_as_the_librarian_wrote_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 1, "Larkspur Press published its address and number.\n")
    allow(root, GENERAL_EMAIL, PHONE)
    model = two_page_model()
    line = f"Write to {GENERAL_EMAIL} or call +1 415 555 0134 on weekdays."
    model.merge["# Larkspur Press"] = line
    compile_store(root, model, monkeypatch, batch=batch)
    assert line in text_of(root, COMPANY_PAGE)
    assert hold_rows() == [] and raw_notes(root) == []


def structured(uid: str, name: str, body: str, page_type: str = "company") -> str:
    return page(uid, page_type, name, body)


@TRANSPORTS
@pytest.mark.parametrize("verdict", ["match", "clear", "unsure", "allowed"])
def test_a_structured_note_is_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, verdict: str
) -> None:
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, structured("bbbb0001", "Moss and Reed", LINE))
    note(root, 1, structured("bbbb0002", "Fern Works", "They print by hand."))
    model = Model({EMAIL: verdict})
    if verdict == "allowed":
        allow(root, EMAIL)
    compile_store(root, model, monkeypatch, batch=batch)

    assert "by hand" in text_of(root, "bbbb0002-fern-works.md")
    path = root / "wiki" / "bbbb0001-moss-and-reed.md"
    asked = [[i["value"] for i in asked] for asked in model.asked]
    assert asked == ([] if verdict == "allowed" else [[EMAIL]])
    assert raw_notes(root) == [] and hold_rows() == []
    if verdict == "allowed":
        assert LINE in path.read_text(encoding="utf-8")
    else:
        assert EMAIL not in path.read_text(encoding="utf-8")
        assert POINTER_RE.search(path.read_text(encoding="utf-8"))
        assert {f.split("/")[0] for f in files_holding(root, EMAIL)} == {"vault"}


@TRANSPORTS
def test_a_note_cannot_get_a_clear_for_every_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The uid ``*`` is how a person's clear names every page."""
    root = seed(tmp_path / "k", MAPPED)
    note(root, 0, structured("'*'", "Moss and Reed", LINE))
    compile_store(root, Model({EMAIL: "clear"}), monkeypatch, batch=batch)
    with opened(root) as store, pytest.raises(HeldPublicWrite):
        store.pages.put("bbbb0002-fern.md", page("bbbb0002", "company", "Fern", LINE).encode())


@TRANSPORTS
@pytest.mark.parametrize("verdict", ["match", "clear", "unsure", "allowed"])
def test_a_structured_update_is_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, verdict: str
) -> None:
    upsert = {"company": {"sections": ["Notes"], "append_sections": ["Notes"]}}
    config = {**MAPPED, "librarian": {"structured_upsert": upsert}}
    body = "Original body line.\n\n## Notes\n\n- Old line."
    pages = {COMPANY_PAGE: page(COMPANY_UID, "company", "Larkspur Press", body)}
    root = seed(tmp_path / "k", config, pages=pages)
    note(root, 0, structured(COMPANY_UID, "Larkspur Press", f"## Notes\n\n- {LINE}"))
    if verdict == "allowed":
        allow(root, EMAIL)
    compile_store(root, Model({EMAIL: verdict}), monkeypatch, batch=batch)
    after = text_of(root, COMPANY_PAGE)
    assert "- Old line." in after and raw_notes(root) == []
    assert (LINE in after) == (verdict == "allowed")
    assert bool(POINTER_RE.search(after)) == (verdict != "allowed")


# -- auto-memory pages ---------------------------------------------------------------


def auto_memory(root: Path) -> None:
    from tests.test_librarian_auto_memory import _write_am, _write_clusters

    scope = root / "raw" / "auto-memory" / "-home-code"
    texts = {"desk_address": LINE, "print_method": "They print by hand."}
    for turn, (name, body) in enumerate(texts.items(), start=1):
        _write_am(scope, f"{name}.md", name=name, session=f"s-{turn}", turn=turn, body=body)
    _write_clusters(
        root,
        [
            {
                "cluster_id": f"home-{name}",
                "member_paths": [f"-home-code/{name}.md"],
                "centroid_score": 1.0,
                "rationale": "singleton",
            }
            for name in texts
        ],
    )


def _auto_pages(root: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in (root / "wiki").glob("auto-*.md")}


@pytest.mark.parametrize("verdict", ["match", "clear", "unsure", "allowed"])
def test_an_auto_memory_page_is_settled(tmp_path: Path, verdict: str) -> None:
    root = seed(
        tmp_path / "k", {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}, pages={}
    )
    auto_memory(root)
    config = load_config(root)
    stats: dict[str, Any] = {}
    client = Client(decisions({EMAIL: verdict}))
    if verdict == "allowed":
        allow(root, EMAIL)
    calls = int(verdict != "allowed")
    with opened(root) as store:
        with deciding(client, config, None):
            written = merge_clusters_to_wiki(store, config=config, out_stats=stats)
        pages = _auto_pages(root)
        assert len(client.requests) == calls
        assert any("by hand" in text for text in pages.values())
        assert len(written) == len(pages) == 2 and stats["held_for_privacy"] == 0
        assert any(EMAIL in text for text in pages.values()) == (verdict == "allowed")
        if verdict != "allowed":
            assert [f.split("/")[0] for f in files_holding(root / "wiki", EMAIL)] == []
        # The next pass gives the same pages and asks nothing.
        with deciding(client, config, None):
            merge_clusters_to_wiki(store, config=config)
        assert len(client.requests) == calls and _auto_pages(root) == pages


def test_an_auto_memory_page_is_held_when_nobody_can_be_asked(tmp_path: Path) -> None:
    root = seed(
        tmp_path / "k", {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}, pages={}
    )
    auto_memory(root)
    with opened(root) as store:
        assert len(merge_clusters_to_wiki(store, config=load_config(root))) == 1
    assert files_holding(root / "wiki", EMAIL) == set()


def test_a_held_memory_is_tried_again_though_its_file_did_not_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later run looks at changed files only, so a held one may not count as compiled."""
    leave_undecided_in_the_text(monkeypatch)
    from tests.test_librarian_auto_memory import _write_am

    config = {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    _write_am(scope, "feedback_desk.md", name="desk", session="s-1", turn=1, body=LINE)
    other = "They print by hand."
    _write_am(scope, "project_print.md", name="print", session="s-2", turn=2, body=other)
    model = Model({})  # not sure about anything
    options = {"retire": False}
    compile_store(root, model, monkeypatch, **options)
    assert files_holding(root / "wiki", EMAIL) == set()
    assert "by hand" in "".join(_auto_pages(root).values())
    asked = len(model.asked)

    (root / "wiki" / "_pii-allowlist.yml").write_text(
        json.dumps([{"value": EMAIL, "reason": "public"}]), encoding="utf-8"
    )
    for _ in range(2):
        compile_store(root, model, monkeypatch, **options)
        assert LINE in "".join(_auto_pages(root).values())
    assert len(model.asked) == asked


def test_an_undecided_memory_does_not_start_one_ingest_after_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ingest`` runs on every tick. Neither it nor the nightly run asks again."""
    leave_undecided_in_the_text(monkeypatch)
    from athenaeum import librarian
    from tests.test_librarian_auto_memory import _write_am

    config = {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    _write_am(scope, "feedback_desk.md", name="desk", session="s-1", turn=1, body=LINE)
    model = Model({})  # not sure about anything
    compile_store(root, model, monkeypatch, retire=False)  # the last nightly run
    asked, held = len(model.asked), len(hold_rows())
    assert asked and held

    def ingest() -> None:
        with opened(root) as store:
            librarian.ingest(store, config=load_config(root), batch_mode=False, retire=False)

    for _ in range(3):
        ingest()
    compile_store(root, model, monkeypatch, retire=False)
    assert len(model.asked) == asked


def test_a_page_named_after_the_value_is_not_named_in_any_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import retire
    from tests.test_librarian_auto_memory import _write_am, _write_clusters

    config = {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = seed(tmp_path / "k", config, pages={})
    scope = root / "raw" / "auto-memory" / "-home-code"
    name = "desk-mossreed-example-com"
    _write_am(scope, f"{name}.md", name=EMAIL, session="s-1", turn=1, body=LINE)
    row = {"cluster_id": "home-1", "member_paths": [f"-home-code/{name}.md"]}
    _write_clusters(root, [{**row, "centroid_score": 1.0, "rationale": "singleton"}])
    with opened(root) as store:
        merge_clusters_to_wiki(store, config=load_config(root))
    report = retire.RetireReport()
    held = [f"{scope}/{name}.md"]
    report.moved = list(held)
    entry: Any = type("E", (), {"filename": f"auto-{name}.md", "cluster_id": "home-1"})()
    retire._hold_members(report, entry, [Path(held[0])], "has a value nobody cleared")
    said = "\n".join(r.getMessage() for r in caplog.records if "held" in r.getMessage())
    said += "".join(str(d.reason) for d in report.dispositions) + json.dumps(hold_rows())
    assert "home-1" in said and hold_rows()
    for spelling in (EMAIL, name, name.replace("-", "_")):
        assert spelling not in said


@pytest.mark.parametrize("phase", ["_run_auto_memory_phase", "_run_merge_only_phase"])
def test_a_run_can_decide_in_every_phase_that_writes_auto_memory_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from athenaeum import librarian, privacy_decide

    can_ask: list[bool] = []

    def probe(_ctx: Any) -> int:
        decider = privacy_decide._DECIDER.get()
        can_ask.append(decider is not None and decider.client is not None)
        return 0

    monkeypatch.setattr(librarian, phase, probe)
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    compile_store(root, two_page_model(), monkeypatch, merge_only=phase == "_run_merge_only_phase")
    assert can_ask == [True]


def test_a_commit_has_the_value_of_a_held_page_only_in_its_source_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real run on a store without settings, with git history. The value is in no commit
    but as the source note, and nothing says there that a page was held."""
    from tests.test_librarian_auto_memory import _write_am

    root = seed(tmp_path / "k", {"recall": {"extra_intake_roots": ["raw/auto-memory"]}})
    init_git_repo(root)
    scope = root / "raw" / "auto-memory" / "-home-code"
    _write_am(scope, "feedback_desk.md", name="desk", session="s-1", turn=1, body=LINE)
    two_notes(root)
    real = tiers._scrub_prose_compile_body

    def skipped(body: Any, **kwargs: Any) -> Any:
        return body if kwargs["subject_uid"] == PERSON_UID else real(body, **kwargs)

    monkeypatch.setattr(tiers, "_scrub_prose_compile_body", skipped)
    for _ in range(2):
        compile_store(root, two_page_model(), monkeypatch, retire=False)
    assert hold_rows() and "@" not in json.dumps(hold_rows())

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
        )
        return done.stdout

    assert git("log", "--format=%H", "--", f"wiki/{COMPANY_PAGE}").count("\n") > 1
    for value in (EMAIL, PRIVATE_EMAIL):
        found = git("log", "--all", "--format=", "--name-only", f"-S{value}").split("\n")
        wanted = {"raw/auto-memory/-home-code/feedback_desk.md"} if value == EMAIL else set()
        assert {p for p in found if p} == wanted
        # ``excluded/`` is the private location: the other page's value is on a card there.
        outside = (".git/", "raw/", "excluded/")
        assert {p for p in files_holding(root, value) if not p.startswith(outside)} == set()
    names = set(git("log", "--all", "--format=", "--name-only").split("\n"))
    assert not {n for n in names if "holds" in n or n.startswith("excluded/")}



@pytest.mark.parametrize("verdict", ["match", "clear", "unsure", "allowed"])
def test_retiring_raw_files_publishes_no_undecided_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from athenaeum import retire

    root = seed(
        tmp_path / "k", {**MAPPED, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}, pages={}
    )
    auto_memory(root)
    config = load_config(root)
    monkeypatch.setattr(retire, "_move_eligibility", lambda *a, **k: (True, ""))
    real = retire._enrich_entry

    def enrich(entry: Any, projects_root: Any) -> None:
        real(entry, projects_root)
        for source in entry.sources:
            source["claim"] = f"The number is {PHONE}."

    monkeypatch.setattr(retire, "_enrich_entry", enrich)
    allow(root, EMAIL, *([PHONE] if verdict == "allowed" else []))
    client = Client(decisions({PHONE: verdict}))
    with opened(root) as store, deciding(client, config, None):
        entries = merge_clusters_to_wiki(store, config=config)
        retire.run_retire_pass(entries, store, config=config, live_session_guard=False)
    left = sorted(p.name for p in (root / "raw" / "auto-memory").rglob("*.md"))
    text = "\n".join(_auto_pages(root).values())
    assert (PHONE in text) == (verdict == "allowed")
    assert left == []


PHONE = "+1 415 555 0134"


# -- merges --------------------------------------------------------------------------


@DECIDED
def test_merging_two_pages_of_one_person(root: Path, cleared: bool) -> None:
    bodies = {"aaaa0001": "One.", "aaaa0002": LINE, "aaaa0003": "x", "aaaa0004": "y"}
    for uid, body in bodies.items():
        name = "Ada Quill" if uid < "aaaa0003" else "Bea Ross"
        slug = name.lower().replace(" ", "-")
        text = page(uid, "person", name, body).replace(
            "type: person", f"type: person\nlinkedin_url: https://www.linkedin.com/in/{slug}"
        )
        (root / "wiki" / f"{uid}-{slug}.md").write_text(text, encoding="utf-8")
    store = facade_for(root)
    if cleared:
        clear(store, "aaaa0002")
    report = merge_duplicate_persons(find_duplicate_persons(store), apply=True, store=store)
    assert [EMAIL in e or "nobody cleared" not in e for e in report.errors] in ([], [False])
    left = {p.name[:8]: p.read_text(encoding="utf-8") for p in (root / "wiki").glob("aaaa*.md")}
    assert len({"aaaa0003", "aaaa0004"} & set(left)) == 1  # the other pair is merged
    if cleared:
        assert len({"aaaa0001", "aaaa0002"} & set(left)) == 1
        assert sum(LINE in text for text in left.values()) == 1
    elif "aaaa0001" in left:
        assert EMAIL not in left["aaaa0001"] and LINE in left["aaaa0002"]


def _approve(root: Path, kind: str, sources: list[Path], target: str, draft: str) -> dict:
    store = facade_for(root)
    queue = root / "wiki" / "_pending_merges.md"
    write_pending_merge(
        queue,
        store=store,
        merge_target_name=target,
        sources=[str(s) for s in sources],
        rationale="r",
        draft_merged_body=draft,
        confidence=0.9,
        write_kind=kind,
    )
    return resolve_merge(queue, parse_pending_merges(queue)[0].id, "approve", store=store)


@DECIDED
@pytest.mark.parametrize("kind", ["fold-into-existing", "create-merged"])
def test_an_approved_merge(root: Path, kind: str, cleared: bool) -> None:
    wiki = root / "wiki"
    one, two = wiki / "aaaa0001-topic.md", wiki / "aaaa0002-topic-variant.md"
    one.write_text(page("aaaa0001", "concept", "Topic"), encoding="utf-8")
    two.write_text(page("aaaa0002", "concept", "Topic Variant", LINE), encoding="utf-8")
    init_git_repo(wiki)
    if cleared:
        clear(facade_for(root), "aaaa0002")
    if kind == "fold-into-existing":
        target, draft = "Topic", page("aaaa0001", "concept", "Topic", LINE)
    else:
        target, draft = "Both Topics", "---\nname: Both Topics\ntype: concept\n---\n\n" + LINE
    before = {p.name: p.read_bytes() for p in wiki.glob("*.md") if not p.name.startswith("_")}

    result = _approve(root, kind, [two, one], target, draft)

    after = {p.name: p.read_bytes() for p in wiki.glob("*.md") if not p.name.startswith("_")}
    assert result["ok"] is cleared, result
    if not cleared:
        assert result["error_code"] == "held_for_privacy" and EMAIL not in result["message"]
        assert after == before
        assert not parse_pending_merges(wiki / "_pending_merges.md")[0].resolved


# -- answers -------------------------------------------------------------------------


def _block(entity: str, compiled: str, answer: str) -> str:
    return (
        f'## [2026-04-20] Entity: "{entity}" (from sessions/20260601T120000Z-aabb.md)\n'
        f"- [x] Which one is right?\n"
        f"{answer}\n"
        f"**Conflict type**: principled\n"
        f"**Description**: Two claims differ.\n"
        f"**Compiled page**: {compiled}\n"
    )


@DECIDED
def test_an_answer_with_a_value_stays_open(root: Path, cleared: bool) -> None:
    wiki = root / "wiki"
    for uid, name in (("aaaa0001", "One"), ("aaaa0002", "Two")):
        (wiki / f"{uid}.md").write_text(page(uid, "company", name), encoding="utf-8")
    pending = wiki / "_pending_questions.md"
    blocks = [_block("One", "aaaa0001.md", LINE), _block("Two", "aaaa0002.md", "The second.")]
    pending.write_text("# Pending Questions\n\n" + "\n---\n\n".join(blocks), encoding="utf-8")
    store = facade_for(root)
    if cleared:
        clear(store, "aaaa0001")
    report = IngestAnswersReport()
    ingest_answers(pending, store, report=report)
    assert "The second." in (wiki / "aaaa0002.md").read_text(encoding="utf-8")
    left = pending.read_text(encoding="utf-8")
    assert (EMAIL in (wiki / "aaaa0001.md").read_text(encoding="utf-8")) == cleared
    assert ('Entity: "One"' in left) != cleared and 'Entity: "Two"' not in left
    assert report.held == (0 if cleared else 1)
    if not cleared:
        assert "**Write-back**: held — page aaaa0001 was not written" in left
        clear(store, "aaaa0001")
        ingest_answers(pending, store)
        assert EMAIL in (wiki / "aaaa0001.md").read_text(encoding="utf-8")


@DECIDED
def test_a_parked_observation_stays_parked(root: Path, cleared: bool) -> None:
    from tests.test_decision_answers import _write_entity_page, _write_short_name_escalated_block

    wiki = root / "wiki"
    target = _write_entity_page(wiki, uid="aaaa0001", name="Moss")
    pending = wiki / "_pending_questions.md"
    decision_id = _write_short_name_escalated_block(pending, observation=LINE)
    store = facade_for(root)
    if cleared:
        clear(store, "aaaa0001")
    write_decision_answer(
        store,
        decision_id=decision_id,
        decision_type="question",
        verdict="aaaa0001",
    )
    apply_decision_answers(store)
    assert (EMAIL in target.read_text(encoding="utf-8")) == cleared
    if not cleared:
        assert LINE in pending.read_text(encoding="utf-8")


# -- corrections ---------------------------------------------------------------------


def _correction(root: Path, value: str) -> Any:
    fields = {"desk": {"shape": "scalar", "writers": ["enrichment-service"]}}
    slots = {"desk": {"prose": True}}
    from tests.test_corrections import _envelope

    return process_correction_record(
        {
            "record": "correction",
            "target": {"uid": "aaaa0001"},
            "op": "set",
            "field": "desk",
            "value": value,
            "source": "api:enrichment-vendor",
            "observed_at": "2026-08-06T05:58:40Z",
        },
        _envelope(submitter="enrichment-service"),
        index=wiki_index(root / "wiki", reader=facade_for(root).content_reader()),
        store=facade_for(root),
        registry_entities={},
        config={"librarian": {"corrections": {"fields": fields, "schema_slots": slots}}},
    )


@DECIDED
def test_a_correction_recorded_as_text(root: Path, cleared: bool) -> None:
    from athenaeum.corrections import _FIRST_PASS_TERMINAL

    path = root / "wiki" / "aaaa0001.md"
    path.write_text(page("aaaa0001", "company", "Moss"), encoding="utf-8")
    if cleared:
        clear(facade_for(root), "aaaa0001")
    result = _correction(root, EMAIL)
    assert (EMAIL in path.read_text(encoding="utf-8")) == cleared
    if not cleared:
        assert result.disposition == HELD_FOR_PRIVACY and EMAIL not in result.reason
        assert HELD_FOR_PRIVACY not in _FIRST_PASS_TERMINAL  # so its batch is kept


@DECIDED
def test_a_bullet_moved_to_another_page(root: Path, cleared: bool) -> None:
    from athenaeum.note_corrections import _parse_sections  # noqa: F401  (the module loads)
    from tests.test_note_corrections import _bid, _write_batch

    wiki, bullet = root / "wiki", f"- {LINE}"
    source, target = wiki / "aaaa0001.md", wiki / "aaaa0002.md"
    source.write_text(page("aaaa0001", "company", "Moss", f"## Notes\n\n{bullet}"), "utf-8")
    target.write_text(page("aaaa0002", "company", "Fern", "## Notes\n\n- Old."), "utf-8")
    move = {"bullet_id": f"1-{_bid(bullet)}", "action": "move", "target_uid": "aaaa0002"}
    batch = load_batch(_write_batch(root, "b1", [move], uid="aaaa0001"))
    store = facade_for(root)
    if cleared:
        clear(store, "aaaa0002")
        apply_batch(store, batch)
    else:
        with pytest.raises(HeldPublicWrite):
            apply_batch(store, batch)
    assert (EMAIL in target.read_text("utf-8")) == cleared
    assert (EMAIL in source.read_text("utf-8")) != cleared  # in one place, never none


# -- splits, renames and stamps ------------------------------------------------------


@DECIDED
def test_a_page_split_into_sub_pages(root: Path, cleared: bool) -> None:
    wiki = root / "wiki"
    body = _BODY.replace("## Pricing\n", f"## Pricing\n\n{LINE}\n")
    assert LINE in body
    _write_page(wiki, uid="page0001", name="Acme", body=body)
    _simple_plan(wiki, body=body)
    store = facade_for(root)
    before = {p.name: p.read_bytes() for p in wiki.glob("*.md")}
    if cleared:
        clear(store, "page0001")
    outcome = write_apply(store, uid="page0001", client=None, config=None)
    assert outcome.ok is cleared, outcome
    if not cleared:
        assert "nobody cleared" in outcome.reason
        assert {p.name: p.read_bytes() for p in wiki.glob("*.md")} == before


@DECIDED
def test_a_bullet_attached_to_the_page_it_is_about(root: Path, cleared: bool) -> None:
    from types import SimpleNamespace

    target = root / "wiki" / "aaaa0002.md"
    target.write_text(page("aaaa0002", "company", "Fern", "## Notes\n\n- Old."), "utf-8")
    store = facade_for(root)
    plan: Any = SimpleNamespace(raw=f"- {LINE}")
    if cleared:
        clear(store, "aaaa0002")
        assert _attach_to_target(target, plan, "**Source:** `x.md`", "2026-01-01")
    else:
        with pytest.raises(HeldPublicWrite):
            _attach_to_target(target, plan, "**Source:** `x.md`", "2026-01-01")
    assert (EMAIL in target.read_text("utf-8")) == cleared


@DECIDED
def test_a_page_under_another_file_name_shows_nothing_new(root: Path, cleared: bool) -> None:
    old = root / "wiki" / "aaaa0001-old-name.md"
    old.write_text(page("aaaa0001", "company", "Old Name", LINE), encoding="utf-8")
    store = facade_for(root)
    if cleared:
        clear(store, "aaaa0001")
    preview = build_rename_preview(store, "aaaa0001", "New Name", reslug=True)
    apply_rename(store, preview, by="test")
    (new,) = (root / "wiki").glob("*new-name.md")
    assert LINE in new.read_text("utf-8") and not old.exists()


def _describe(root: Path, path: Path) -> None:
    from athenaeum.page_description import apply_description_backfill, build_description_report

    store = facade_for(root)
    assert apply_description_backfill(build_description_report(store, mechanical=True)) == 1


def _bucket(root: Path, path: Path) -> None:
    from athenaeum.frontmatter_stamp import stamp_in_place

    assert callable(stamp_in_place)
    text = path.read_text("utf-8").replace("type: company", "type: company\nbucket: durable")
    storage.write_file(path, text.encode("utf-8"))


def _rename_only(root: Path, path: Path) -> None:
    store = facade_for(root)
    apply_rename(store, build_rename_preview(store, "aaaa0001", "New Name"), by="test")


@pytest.mark.parametrize("stamp", [_describe, _bucket, _rename_only])
def test_upkeep_of_an_old_page_goes_on(
    root: Path, stamp: Callable[[Path, Path], None]
) -> None:
    path = root / "wiki" / "aaaa0001-moss.md"
    path.write_text(page("aaaa0001", "company", "Moss", f"They print. {LINE}"), "utf-8")
    before = path.read_text("utf-8")
    stamp(root, path)
    after = path.read_text("utf-8")
    assert after != before and LINE in after and hold_rows() == []


# -- the record of a clear and the date the tests run --------------------------------


def test_no_row_of_a_run_has_a_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    leave_undecided_in_the_text(monkeypatch)
    root = seed(tmp_path / "k", MAPPED)
    two_notes(root)
    note(root, 2, structured("bbbb0001", "Moss and Reed", LINE))
    compile_store(root, two_page_model(), monkeypatch)
    rows = json.dumps([*hold_rows(), *ledger_rows(root)])
    assert hold_rows() and hold_rows()[0]["at"][:4] == str(date.today().year)
    for value in (EMAIL, PRIVATE_EMAIL, GENERAL_EMAIL):
        assert value not in rows


@pytest.mark.parametrize("public", [True, False])
def test_a_preserved_log_is_not_published_with_a_value(tmp_path: Path, public: bool) -> None:
    from athenaeum.rules import run_shape_rule_phase
    from tests.test_rules_preserve import _preserve_rule, _write_rule

    logs = tmp_path / "logs"
    policy = {"embedded": public, "recallable": public, "merge_eligible": public}
    adapter = {"backing_store": "markdown", "surface_root": str(logs), "corpus_policy": policy}
    config = {
        "storage": {"history": "none", "adapters": {"log-archive": adapter}},
        "librarian": {"preserved_log_adapter": "log-archive"},
    }
    root = seed(tmp_path / "k", config, pages={})
    match = {"source": "daily", "format": "md"}
    _write_rule(root / "rules", "r1.yaml", {**_preserve_rule(), "match": match})
    raw = root / "raw" / "daily" / "20260815T000000Z-aabbccdd.md"
    raw.parent.mkdir(parents=True)
    raw.write_text(f"{LINE}\n", encoding="utf-8")
    with opened(root) as store:
        summary = run_shape_rule_phase(knowledge_store=store, config=load_config(root))
    assert summary["dispositions"] == {"preserve-failed" if public else "preserve": 1}
    assert raw.exists() is public and bool(files_holding(logs, EMAIL)) is not public


# -- putting things back after a failure ---------------------------------------------


def test_a_rollback_that_is_held_keeps_the_new_pages(
    root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from athenaeum import page_recompile_apply

    made, other = root / "wiki" / "made.md", root / "wiki" / "other.md"
    old, new = page("aaaa0001", "company", "Moss", LINE), page("aaaa0001", "company", "Moss")
    facade_for(root)
    versions = {p: storage.write_file(p, new.encode()) for p in (made, other)}
    target: Any = SimpleNamespace(path=other, pre_text=old)
    page_recompile_apply._rollback_apply([(made, versions[made])], [(target, versions[other])])
    assert made.exists() and other.read_text("utf-8") == new
    assert "rollback: not complete" in caplog.text and EMAIL not in caplog.text


@pytest.mark.parametrize("usage", ["observed", "unclassified"])
def test_a_contact_record_that_is_a_page_has_the_value_in_its_fields_only(
    root: Path, usage: str
) -> None:
    """Where no private location is set the record is a page, and its text is checked."""
    with opened(root):
        made = pii.record_contact_value(
            root / "wiki",
            EMAIL,
            uid=PERSON_UID,
            usage_class=usage,
            source="s",
            observed_at="2026-01-01",
        )
    assert made.outcome == pii.OBSERVED_CONTACT_MINTED and made.path is not None
    _, fields, body = made.path.read_text(encoding="utf-8").split("---\n", 2)
    assert EMAIL in fields and EMAIL not in body


# -- the check changes nothing -------------------------------------------------------


@TRANSPORTS
def test_the_check_changes_no_byte_of_a_cleared_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    """The same run with and without it leaves the same pages."""
    from athenaeum.storage.facade import StorageFacade

    pages = []
    for name in ("with", "without"):
        root = seed(tmp_path / name, MAPPED)
        note(root, 1, "Larkspur Press published its address and number.\n")
        note(root, 2, structured("bbbb0001", "Moss and Reed", LINE))
        allow(root, GENERAL_EMAIL, PHONE, EMAIL)
        model = two_page_model()
        model.merge["# Larkspur Press"] = f"Write to {GENERAL_EMAIL} or call {PHONE}."
        with monkeypatch.context() as patch:
            if name == "without":
                patch.setattr(StorageFacade, "_hold_uncleared", lambda *_a, **_k: None)
            compile_store(root, model, monkeypatch, batch=batch)
        found = sorted((root / "wiki").glob("*.md"))
        clock = re.compile(r"^last_audited: .*$", re.M)  # the time of the run, to the second
        texts = {p.name: p.read_bytes().decode() for p in found if p.name[0] != "_"}
        pages.append({n: clock.sub("last_audited: x", text) for n, text in texts.items()})
    assert pages[0] == pages[1]
    text = "".join(pages[0].values())
    assert all(value in text for value in (GENERAL_EMAIL, PHONE, EMAIL))


def test_a_contact_record_can_be_made_where_no_private_place_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = seed(tmp_path / "k", UNMAPPED)
    note(root, 0, structured("bbbb0001", "Ann Moss", LINE, page_type="person"))
    two_notes(root)
    compile_store(root, two_page_model(**{EMAIL: "match"}), monkeypatch)
    assert raw_notes(root) == [] and hold_rows() == []
    assert not any(f.startswith("wiki/") for f in files_holding(root, EMAIL))


@pytest.mark.parametrize("verdict", ["match", "clear", "unsure", "allowed"])
@pytest.mark.parametrize(
    "text",
    [
        "Write to 5550100177@example.com about it.",  # the number is a part of the address
        f"Ask joann@example.com, ann@example.com or {EMAIL}, or call {PHONE}.",
        f"{PHONE} is the desk at 123 Maple Street, Springfield, IL 62704, not {EMAIL}.",
        f"_{EMAIL}_ and Desk@MossReed.example.com are one.",
    ],
)
def test_what_the_librarian_settled_is_never_held(
    tmp_path: Path, text: str, verdict: str
) -> None:
    from athenaeum.tiers import _scrub_prose_compile_body

    class _All(dict[str, str]):
        def get(self, _key: str, _default: Any = None) -> Any:
            return verdict

    root = seed(tmp_path / "k", MAPPED, pages={})
    if verdict == "allowed":
        street = "123 Maple Street, Springfield, IL 62704"
        others = ("5550100177@example.com", "joann@example.com", "ann@example.com")
        # The "_" in front is taken for a part of the address.
        allow(root, EMAIL, f"_{EMAIL}", PHONE, street, *others)
    config = load_config(root)
    model = Model(_All())
    with opened(root) as store, deciding(model.client, config, None):  # type: ignore[arg-type]
        body = _scrub_prose_compile_body(
            text,
            subject_uid="bbbb0001",
            target_name="Moss and Reed",
            target_type="company",
            source_ref="test",
            attribution_context=build_attribution_context(store, config),
        )
        assert (body == text) == (verdict == "allowed")
        store.pages.put("bbbb0001-moss.md", structured("bbbb0001", "Moss", body or "").encode())
    assert hold_rows() == []


@pytest.mark.parametrize("field", ["name", "aliases", "preferred_name", "description"])
def test_a_correction_brings_no_value_into_a_name(root: Path, field: str) -> None:
    from athenaeum.corrections import process_correction_record
    from tests.store_support import wiki_index
    from tests.test_corrections import _envelope

    handle = "linkedin:ann" if field == "name" else "Ann Reed"
    path = root / "wiki" / "cccc0001-ann.md"
    path.write_text(page("cccc0001", "person", handle, "Plain."), encoding="utf-8")
    shape = "list" if field == "aliases" else "scalar"
    allowed = {field: {"shape": shape, "writers": ["enrichment-service"]}}
    record = {
        "record": "correction",
        "target": {"uid": "cccc0001"},
        "op": "add" if shape == "list" else "set",
        "field": field,
        "value": f"Ann {EMAIL}",
        "source": "api:enrichment-vendor",
        "observed_at": "2027-08-06T05:58:40Z",
    }
    done = process_correction_record(
        record,
        _envelope(submitter="enrichment-service"),
        index=wiki_index(root / "wiki", reader=facade_for(root).content_reader()),
        store=facade_for(root),
        registry_entities={},
        config={"librarian": {"corrections": {"fields": allowed}}},
    )
    assert done.disposition == "held-for-privacy" and EMAIL not in done.reason
    assert EMAIL not in path.read_text(encoding="utf-8")


def test_a_held_correction_does_not_stop_the_others(root: Path) -> None:
    from athenaeum.corrections import process_batch_file
    from tests.store_support import wiki_index
    from tests.test_corrections import _envelope

    path = root / "wiki" / "cccc0001-ann.md"
    path.write_text(page("cccc0001", "person", "Ann Reed", "Plain."), encoding="utf-8")
    writer = "enrichment-service"
    given = {"description": f"Call {EMAIL}", "status": "active", "current_title": "Printer"}
    records = [
        {
            "record": "correction",
            "target": {"uid": "cccc0001"},
            "op": "set",
            "field": field,
            "value": value,
            "source": "api:enrichment-vendor",
            "observed_at": "2027-08-06T05:58:40Z",
        }
        for field, value in given.items()
    ]
    batch = root / "raw" / writer / "b.jsonl"
    batch.parent.mkdir(parents=True)
    envelope = _envelope(submitter=writer)
    batch.write_text("\n".join(map(json.dumps, [envelope, *records])) + "\n", encoding="utf-8")
    fields = {f: {"shape": "scalar", "writers": [writer]} for f in given}
    process_batch_file(
        batch,
        envelope,
        writer,
        index=wiki_index(root / "wiki", reader=facade_for(root).content_reader()),
        store=facade_for(root),
        config={"librarian": {"corrections": {"fields": fields}}},
    )
    text = path.read_text(encoding="utf-8")
    assert "status: active" in text and "current_title: Printer" in text and EMAIL not in text
