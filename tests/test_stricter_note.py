# SPDX-License-Identifier: Apache-2.0
"""A stricter note stays off a looser page, which points to it (athenaeum#4490)."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anthropic as anthropic_mod
import pytest
import yaml

from athenaeum import (
    answer_ingest,
    batch_state,
    compile_file,
    doctor,
    embedding,
    memory_passes,
    run_bookkeeping,
    storage,
    stricter_note,
)
from athenaeum import batch as batch_module
from athenaeum.answer_ingest import _writeback_source, ingest_answers
from athenaeum.answers import PendingQuestion, parse_pending_questions
from athenaeum.batch import collect_pending_batches, process_batch_run
from athenaeum.cli import main
from athenaeum.clusters import Cluster, resolve_cluster_output_path
from athenaeum.comparator import CompareOutcome
from athenaeum.config_core import StorageConfigError
from athenaeum.content_hashing import content_hash
from athenaeum.decision_digest import queue_digest
from athenaeum.decisions import (
    collect_unframed_decisions,
    list_pending_decisions,
    list_pending_decisions_page,
)
from athenaeum.dedupe import DuplicatePair, merge_duplicate_persons
from athenaeum.delta import _relpath_for
from athenaeum.doctor import check_unreadable_labels
from athenaeum.drops import DROP_STAGE_OTHER, record_drop
from athenaeum.intake import discover_raw_files
from athenaeum.librarian import run
from athenaeum.merge import merge_cluster_row, merge_clusters_to_wiki, read_cluster_rows
from athenaeum.merge_resolution import _with_pointers
from athenaeum.models import (
    AutoMemoryFile,
    EscalationItem,
    RawFile,
    TokenUsage,
    is_tombstone,
    parse_frontmatter,
    render_frontmatter,
    stamp_tombstone,
)
from athenaeum.page_labels import (
    PAGE_NOT_WRITTEN,
    POINTER_REFUSED,
    QUESTION_PREFIX,
    may_join,
    parse_labels,
)
from athenaeum.page_recompile_apply import access_widening_reason
from athenaeum.pending_merges import PendingMerge
from athenaeum.quarantine import quarantine_file, release_quarantine
from athenaeum.queue_access import QueueReader
from athenaeum.remember import _inject_provenance_frontmatter
from athenaeum.request_context import RequestContext
from athenaeum.run_settings import librarian_stuck_file_threshold
from athenaeum.storage import cards as storage_cards
from athenaeum.storage import content_reader_for, load_config, page_links, screen
from athenaeum.storage.facade import VaultSpace
from athenaeum.storage.markers import pointer_text
from athenaeum.storage.raw_hold import make_raw_hold
from athenaeum.storage.routing import configured_routes
from athenaeum.storage.withheld import card_from, read_locations
from athenaeum.stricter_note import (
    LabelRefusedError,
    card_views,
    guard_for,
    keep_pointers,
    label_rule,
    takes_unlabelled,
)
from athenaeum.stuck_ledger import load_stuck_ledger
from athenaeum.unfold import UNFOLD_DIRECT, unfold_page
from athenaeum.wiki_index import rebuild_index
from tests.store_support import wiki_index
from tests.test_batch_mode import (
    FALLBACK_ACCESS,
    FALLBACK_TAGS,
    FALLBACK_TYPES,
    _clean_env,
    _FakeClient,
    _open_stores,  # noqa: F401  (autouse)
    _seed_root,
    _store_over,
)
from tests.test_comparator_question_answers import _answer, _ingest, _meta, _raise
from tests.test_librarian_auto_memory import _write_am, _write_clusters
from tests.test_unfold import _base_record, _write_fold_record

SENTINEL = "QUARTZHERON"
ORDER = ["open", "internal", "confidential"]
LABELS = {"order": ORDER, "unlabelled": "internal", "private_part": {"store": "vault"}}
CONFIG: dict[str, Any] = {
    "storage": {
        "history": "none",
        "adapters": {
            "vault": {
                "backing_store": "markdown",
                "surface_root": "vault",
                "sensitive": True,
                "corpus_policy": {
                    "embedded": False,
                    "recallable": False,
                    "merge_eligible": False,
                },
            }
        },
    },
    "privacy": {"labels": LABELS},
}
BOTH = pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])

_PAGES = {
    "zq000001": ("Thornhollow", "access: internal\n"),
    "zq000002": ("Vantor Mills", "access: confidential\n"),
    "zq000003": ("Okonvar Press", "access: mystery\n"),
    "zq000004": ("Brackenfold", ""),
}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Any:
    _clean_env(monkeypatch)
    monkeypatch.setattr(embedding, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
    monkeypatch.setattr(embedding, "_EF_LOADED", True)
    yield
    _STORES.clear()


def _note(uid: str, label: str | None, *, extra: str = "") -> str:
    name = _PAGES[uid][0]
    access = "" if label is None else f"access: {label}\n"
    return (
        f"---\nuid: {uid}\ntype: company\nname: {name}\n{access}{extra}---\n\n"
        f"The board of {name} discussed {SENTINEL}.\n\nIt stays between us.\n"
    )


def _root(tmp_path: Path, notes: list[str], config: dict[str, Any] | None = CONFIG) -> Path:
    root = _seed_root(tmp_path, "kb", notes)
    for uid, (name, access) in _PAGES.items():
        (root / "wiki" / f"{uid}-{name.split()[0].lower()}.md").write_text(
            f"---\nuid: {uid}\ntype: company\nname: {name}\n{access}"
            f"created: '2026-08-20'\nupdated: '2026-08-20'\n---\n\n# {name}\n\nBody.\n"
        )
    if config is not None:
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "pages"], cwd=root, check=True)
    return root


def _store(root: Path) -> Any:
    """The store as the command line opens it: with the settings of *root*, so that it
    knows the labels and the private location."""
    _store_over(root)  # sets the caller, and closes with the test
    opened = _STORES.get(root)
    if opened is None:
        opened = _STORES[root] = storage.facade_for(root, load_config(root))
    return opened


_STORES: dict[Path, Any] = {}


def _compile(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> list[str]:
    """Run a compile; what was asked of the model."""
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        asked.append(user)
        if "## Existing page content" in user:
            added = SENTINEL if SENTINEL in user else "nothing"
            return json.dumps({"ops": [{"op": "append_section", "text": f"Heard: {added}."}]})
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    assert run(_store(root), batch_mode=batch) == 0
    return asked


def _page(root: Path, uid: str) -> str:
    return next((root / "wiki").glob(f"{uid}-*.md")).read_text()


def _labels(root: Path) -> dict[str, Any]:
    return {uid: parse_frontmatter(_page(root, uid))[0].get("access", "-") for uid in _PAGES}


def _cards(root: Path) -> list[Any]:
    found = sorted((root / "vault").rglob("stricter-note/*.md"))
    return [card_from(p.read_text(), "stricter-note") for p in found]


def _outside(root: Path) -> str:
    """Every file outside the private location and raw/."""
    return "\n".join(
        p.read_text(errors="replace")
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.relative_to(root).parts[0] not in ("vault", "raw", ".git")
    )


def _merge_requests(asked: list[str]) -> list[str]:
    return [a for a in asked if "## Existing page content" in a]


def test_may_join() -> None:
    for i, note in enumerate(ORDER):
        for j, page in enumerate(ORDER):
            assert may_join(note, page, ORDER) is (i <= j)
    for unknown in (None, "mystery", ""):
        assert may_join(unknown, "confidential", ORDER) is True
        assert may_join(unknown, "internal", ORDER) is False
        assert may_join("open", unknown, ORDER) is False


@BOTH
@pytest.mark.parametrize(
    "label", ["confidential", "mystery", "[a, b]"], ids=["stricter", "unknown", "list"]
)
def test_a_stricter_note_is_kept_off_the_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    label: str,
) -> None:
    note = _note("zq000001", label)
    root = _root(tmp_path, [note])
    before = _labels(root)
    caplog.set_level(logging.DEBUG)

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    assert SENTINEL not in _outside(root)
    assert SENTINEL not in caplog.text
    assert _labels(root) == before
    [card] = _cards(root)
    assert card.value.strip() == note.strip()
    assert card.pages
    assert _page(root, "zq000001").count(card.pointer) == 1
    assert not list((root / "raw").rglob("*.md"))


@BOTH
def test_a_page_with_an_unknown_label_accepts_no_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000003", "open")])

    asked = _compile(root, monkeypatch, batch)

    assert not _merge_requests(asked)
    assert SENTINEL not in _outside(root)
    assert _page(root, "zq000003").count(_cards(root)[0].pointer) == 1


@BOTH
@pytest.mark.parametrize(
    "uid,label",
    [
        ("zq000001", "internal"),
        ("zq000001", "open"),
        ("zq000001", None),
        ("zq000002", "confidential"),
        ("zq000002", "mystery"),
        ("zq000004", "internal"),
    ],
)
def test_a_note_no_stricter_than_the_page_joins_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, uid: str, label: str | None
) -> None:
    root = _root(tmp_path, [_note(uid, label)])
    before = _labels(root)

    asked = _compile(root, monkeypatch, batch)

    assert len(_merge_requests(asked)) == 1
    assert SENTINEL in _page(root, uid)
    assert not _cards(root)
    assert _labels(root) == before


@BOTH
def test_a_note_dropped_again_after_it_was_compiled_gets_its_own_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = _note("zq000001", "confidential")
    root = _root(tmp_path, [note])
    raw = next((root / "raw").rglob("*.md"))

    _compile(root, monkeypatch, batch)
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(note)
    _compile(root, monkeypatch, batch)

    first, second = _cards(root)
    for card in (first, second):
        assert SENTINEL in (card.value or "")
        assert _page(root, "zq000001").count(card.pointer) == 1


@BOTH
def test_a_note_that_cannot_be_kept_privately_stays_in_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    (root / "vault").write_text("not a directory")
    page = _page(root, "zq000001")

    asked: list[str] = []
    try:
        asked = _compile(root, monkeypatch, batch)
    except AssertionError:
        pass  # a run with a failed file exits non-zero

    assert not _merge_requests(asked)
    assert _page(root, "zq000001") == page
    assert list((root / "raw").rglob("*.md"))


@BOTH
def test_without_labels_the_note_joins_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {"storage": CONFIG["storage"]}
    root = _root(tmp_path, [_note("zq000001", "confidential")], config)

    asked = _compile(root, monkeypatch, batch)

    assert len(_merge_requests(asked)) == 1
    assert SENTINEL in _page(root, "zq000001")
    assert not (root / "vault").exists()


@BOTH
def test_a_structured_note_does_not_change_the_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = (
        "---\nuid: zq000001\ntype: company\nname: Thornhollow\naccess: confidential\n"
        f"description: {SENTINEL}\n---\n\n## Notes\n\n{SENTINEL} was discussed.\n"
    )
    spec = {"sections": ["Notes"], "append_sections": ["Notes"], "set_keys": ["description"]}
    config = {**CONFIG, "librarian": {"structured_upsert": {"company": spec}}}
    root = _root(tmp_path, [note], config)
    before = _labels(root)

    asked = _compile(root, monkeypatch, batch)

    assert not asked
    assert SENTINEL not in _outside(root)
    assert _labels(root) == before
    [card] = _cards(root)
    assert _page(root, "zq000001").count(card.pointer) == 1


def test_the_card_is_where_a_reader_looks(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    assert read_locations("stricter-note", load_config(root)) == ("vault",)


@pytest.mark.parametrize(
    "private_part",
    [{"store": "nowhere"}, {"store": "wiki-markdown-embedded"}, {}, {"store": ""}],
)
def test_a_private_part_that_is_not_private_is_refused(
    tmp_path: Path, private_part: dict[str, str]
) -> None:
    config = {**CONFIG, "privacy": {"labels": {**LABELS, "private_part": private_part}}}
    (tmp_path / "athenaeum.yaml").write_text(yaml.safe_dump(config))
    with pytest.raises(StorageConfigError):
        configured_routes(load_config(tmp_path))


def _classifying(name: str) -> Any:
    """A model that finds *name* in the note, and writes a page or a merge."""

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        if "## Existing page content" in user:
            return json.dumps({"ops": [{"op": "append_section", "text": "Heard."}]})
        if "## Entity to create" in user:
            return f"# {name}\n\nThe board discussed {SENTINEL}.\n\n[^1]: src"
        return json.dumps(
            [
                {
                    "name": name,
                    "entity_type": "company",
                    "tags": [],
                    "access": "internal",
                    "observations": f"Discussed {SENTINEL}.",
                }
            ]
        )

    return respond


def _compile_as(
    root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, respond: Any
) -> list[str]:
    asked: list[str] = []

    def record(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return respond(params)

    client = _FakeClient(record)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    assert run(_store(root), batch_mode=batch) == 0
    return asked


@BOTH
def test_a_page_found_by_name_is_guarded_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = f"---\naccess: confidential\n---\n\nBrackenfold discussed {SENTINEL}.\n"
    root = _root(tmp_path, [note])

    asked = _compile_as(root, monkeypatch, batch, _classifying("Brackenfold"))

    assert not _merge_requests(asked)
    assert SENTINEL not in _outside(root)
    assert _page(root, "zq000004").count(_cards(root)[0].pointer) == 1


@BOTH
def test_a_new_page_is_no_looser_than_its_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = f"---\naccess: confidential\n---\n\nHarrowgate Looms discussed {SENTINEL}.\n"
    root = _root(tmp_path, [note])

    _compile_as(root, monkeypatch, batch, _classifying("Harrowgate Looms"))

    pages = [p for p in (root / "wiki").glob("*.md") if "Harrowgate" in p.read_text()]
    [page] = [p for p in pages if not p.name.startswith("_")]
    assert parse_frontmatter(page.read_text())[0]["access"] == "confidential"


@BOTH
def test_an_opt_out_is_kept_and_its_wording_is_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    note = (
        "---\nuid: zq000001\naccess: confidential\n---\n\n"
        f"Do not email two@example.com. {SENTINEL} reported it.\n"
    )
    root = _root(tmp_path, [note])

    _compile(root, monkeypatch, batch)

    meta, _ = parse_frontmatter(_page(root, "zq000001"))
    assert meta["do_not_email"] is True
    assert "do_not_email_reason" not in meta
    assert SENTINEL not in _outside(root)
    assert SENTINEL not in caplog.text


def test_a_question_about_a_stricter_note_does_not_repeat_it(tmp_path: Path) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    guard = _guard_of(root)
    question = EscalationItem(
        raw_ref="sessions/x.md",
        entity_name=SENTINEL,
        conflict_type="ambiguous",
        description=SENTINEL,
    )

    [kept] = guard.redact([question])

    assert SENTINEL not in f"{kept.entity_name} {kept.description}"
    assert _cards(root)[0].pointer in kept.description
    assert f"page: {SENTINEL}; kind: ambiguous; {SENTINEL}" in _cards(root)[0].value


def test_a_pointer_survives_a_merge_that_drops_it() -> None:
    pointer = pointer_text("stricter-note", "0" * 32)
    assert pointer in keep_pointers(f"old\n\n{pointer}\n", "rewritten\n")
    assert keep_pointers(f"old {pointer}", f"new {pointer}") == f"new {pointer}"


def _person(root: Path, uid: str, access: str) -> Path:
    path = root / "wiki" / f"{uid}-wren-tallow.md"
    path.write_text(
        f"---\nuid: {uid}\ntype: person\nname: Wren Tallow\naccess: {access}\n"
        f"apollo_id: apo-x\ncreated: '2026-08-20'\nupdated: '2026-08-20'\n---\n\n# Wren\n"
    )
    return path


@pytest.mark.parametrize(
    "other,merged", [("confidential", False), ("mystery", False), ("internal", True)]
)
def test_pages_with_different_labels_are_not_merged(
    tmp_path: Path, other: str, merged: bool
) -> None:
    root = _root(tmp_path, [])
    kept = _person(root, "11111111", "internal")
    gone = _person(root, "22222222", other)
    before = (kept.read_text(), gone.read_text())
    pair = DuplicatePair(
        canonical_uid="11111111",
        absorbed_uid="22222222",
        match_signal="apollo_id",
        canonical_path=str(kept),
        absorbed_path=str(gone),
    )

    report = merge_duplicate_persons([pair], apply=True, store=_store(root))

    if merged:
        assert report.merged == 1
    else:
        assert "labels" in report.errors[0]
        assert (kept.read_text(), gone.read_text()) == before


@pytest.mark.parametrize("label,joins", [("confidential", False), ("open", True)])
def test_a_cluster_member_stricter_than_a_compiled_page_is_left_out(
    tmp_path: Path, label: str, joins: bool
) -> None:
    member = tmp_path / "scope" / "feedback_one.md"
    member.parent.mkdir()
    member.write_text(
        f"---\nname: one\ntype: feedback\naccess: {label}\n---\n\n{SENTINEL}\n"
    )
    entry = merge_cluster_row(
        {"cluster_id": "c1", "member_paths": [str(member)]},
        indexed_roots=[tmp_path],
        am_by_path={},
        config=CONFIG,
        reader=content_reader_for(tmp_path),
    )
    assert (entry is not None) is joins


def test_a_page_takes_unlabelled_text_only_when_its_label_does(tmp_path: Path) -> None:
    rule = label_rule(CONFIG)
    root = _root(tmp_path, [])
    takes = {
        uid: takes_unlabelled(next((root / "wiki").glob(f"{uid}-*.md")), rule)
        for uid in _PAGES
    }
    assert takes == {"zq000001": True, "zq000002": True, "zq000003": False, "zq000004": True}
    assert access_widening_reason({"access": "confidential"}, {"access": "internal"}, rule)
    assert not access_widening_reason({"access": "internal"}, {"access": "internal"}, rule)


@pytest.mark.parametrize(
    "own,screened,kept",
    [
        ("secret", "confidential", "secret"),
        ("mystery", "confidential", "mystery"),
        ("internal", "confidential", "confidential"),
    ],
)
def test_screening_does_not_loosen_a_configured_label(
    own: str, screened: str, kept: str
) -> None:
    order = [*ORDER, "secret"]
    rule = label_rule({"privacy": {"labels": {**LABELS, "order": order}}})
    text = _inject_provenance_frontmatter(
        f"---\naccess: {own}\n---\n\nx\n", None, None, None,
        screened_access=screened, labels=rule,
    )
    assert parse_frontmatter(text)[0]["access"] == kept


def test_a_folded_draft_keeps_the_pointers_of_its_pages(tmp_path: Path) -> None:
    pointer = pointer_text("stricter-note", "1" * 32)
    page = tmp_path / "page.md"
    page.write_text(f"body\n\n{pointer}\n")
    pm = PendingMerge(
        id="m1",
        merge_target_name="page",
        sources=[str(page)],
        rationale="",
        confidence=1.0,
        draft_merged_body="draft\n",
        created_at="",
        resolved=False,
        raw_block="",
    )
    assert pointer in _with_pointers([str(page)], page, pm).draft_merged_body


@BOTH
def test_a_question_raised_by_a_stricter_note_points_to_its_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
) -> None:
    note = "---\naccess: confidential\n---\n\nSomebody wrote in.\n"
    root = _root(tmp_path, [note])
    caplog.set_level(logging.DEBUG)
    name = f"{SENTINEL.lower()}@example.com"

    _compile_as(root, monkeypatch, batch, _classifying(name))

    questions = (root / "wiki" / "_pending_questions.md").read_text()
    assert SENTINEL.lower() not in _outside(root).lower()
    assert SENTINEL.lower() not in caplog.text.lower()
    assert _cards(root)[0].pointer in questions


def test_the_pointer_leads_to_the_whole_note_for_the_owner_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    _compile(root, monkeypatch, False)
    page = _page(root, "zq000001")
    store = storage.open_facade(load_config(root), root)

    with storage.acting_as(RequestContext.system("librarian")):
        assert store.vault.resolve(page) == page
    with storage.acting_as(RequestContext.system("cli")):
        shown = store.vault.resolve(page)

    assert f"discussed {SENTINEL}.\n\nIt stays between us." in shown


@BOTH
def test_a_value_a_rule_stores_nowhere_is_not_on_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    routes = [{"page_type": "company", "fields": ["gossip"], "to": []}]
    config = {**CONFIG, "storage": {**CONFIG["storage"], "routes": routes}}
    note = _note("zq000001", "confidential", extra="gossip: NEVERSTORED\n")
    root = _root(tmp_path, [note], config)

    _compile(root, monkeypatch, batch)

    [card] = _cards(root)
    assert SENTINEL in card.value
    assert "NEVERSTORED" not in card.value


@BOTH
def test_the_drop_ledger_holds_no_text_of_a_stricter_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = f"---\naccess: confidential\ntags: [gossip]\n---\n\n{SENTINEL}\n"
    root = _root(tmp_path, [note])
    schema = root / "wiki" / "_schema"
    schema.mkdir(exist_ok=True)
    (schema / "tags.md").write_text("| Tag | D |\n|---|---|\n| gossip | x |\n")
    (schema / "relevance-policy.md").write_text(
        "# Relevance policy\n\n| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        "| never | | gossip | |\n"
    )

    _compile(root, monkeypatch, batch)

    assert SENTINEL not in _outside(root)
    # A row was written, and it has the pointer instead of the text.
    [card] = _cards(root)
    assert card.record_id in _outside(root)


def test_an_answer_for_a_looser_page_keeps_the_question_open(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    page = next((root / "wiki").glob("zq000003-*.md"))
    before = page.read_text()
    pq = PendingQuestion(
        id="q1",
        entity="Okonvar Press",
        source=str(page),
        question="Which?",
        conflict_type="ambiguous",
        description="",
        created_at="2026-08-25",
        answered=True,
        answer_lines=["The first."],
        raw_block="",
    )
    with pytest.raises(LabelRefusedError):
        _writeback_source(pq, [root / "raw", root / "wiki"], config=load_config(root))
    assert page.read_text() == before


_MARK = SENTINEL.lower()
_TIER0 = {
    "handle": (
        "---\nuid: zq000001\ntype: company\nname: Thornhollow\naccess: confidential\n"
        f"linkedin_url: https://www.linkedin.com/company/{_MARK}-example\n---\n"
    ),
    "bounce": (
        "---\nuid: zq000001\naccess: confidential\nobserved_at: 2026-08-25\n"
        "source: script:example-relay\n---\n\nEmail bounce observed: one@example.com — hard "
        f"bounce on 2026-08-25.\n\nDelivery diagnostic, verbatim: 550 {SENTINEL}\n"
    ),
}


@BOTH
@pytest.mark.parametrize("kind", sorted(_TIER0))
def test_a_stricter_note_that_needs_no_model_is_kept_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    batch: bool,
    kind: str,
) -> None:
    root = _root(tmp_path, [_TIER0[kind]])
    caplog.set_level(logging.DEBUG)

    _compile(root, monkeypatch, batch)

    assert _MARK not in _outside(root).lower()
    assert _MARK not in caplog.text.lower()
    [card] = _cards(root)
    assert _MARK in card.value.lower()
    assert _page(root, "zq000001").count(card.pointer) == 1


def _guard_of(root: Path) -> Any:
    [raw] = discover_raw_files(_store(root), reader=content_reader_for(root, {}))
    guard = guard_for(raw, _store(root), load_config(root), root=root)
    assert guard is not None
    return guard


def test_an_edited_note_keeps_its_one_card(tmp_path: Path) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    first = _guard_of(root).place()
    path = next((root / "raw").rglob("*.md"))
    path.write_text(path.read_text() + "\nAdded later.\n")

    assert _guard_of(root).place() == first
    [card] = _cards(root)
    assert "Added later." in card.value
    assert SENTINEL not in card.record_id


@pytest.mark.parametrize("knob", ["classify", "write"])
def test_a_batch_collected_after_the_page_became_looser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader: Any, knob: str
) -> None:
    routes = [{"page_type": "company", "fields": ["gossip"], "to": []}]
    config = {**CONFIG, "storage": {**CONFIG["storage"], "routes": routes}}
    note = _note("zq000001", "internal", extra="gossip: NEVERSTORED\n")
    root = _root(tmp_path, [note], config)
    cache = tmp_path / "kb-cache"
    cache.mkdir()

    def respond(params: dict[str, Any]) -> str:
        if "## Existing page content" in params["messages"][0]["content"]:
            return json.dumps({"ops": [{"op": "append_section", "text": f"{SENTINEL}."}]})
        return "[]"

    classify = _FakeClient(respond, allow_sync=False, never_end=knob == "classify")
    write = _FakeClient(respond, allow_sync=False, never_end=knob == "write")
    process_batch_run(
        discover_raw_files(_store(root), reader=content_reader),
        wiki_index(root / "wiki", reader=content_reader),
        _store(root),
        classify,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=TokenUsage(),
        config=load_config(root),
        max_api_calls=100,
        write_client=write,
        sleep=lambda _s: None,
        deadline=time.monotonic() - 1.0,
        cache_dir=cache,
    )
    (handle,) = batch_state.load(cache).values()
    assert handle.knob == knob
    classify.batches._never_end = write.batches._never_end = False
    page = next((root / "wiki").glob("zq000001-*.md"))
    page.write_text(page.read_text().replace("access: internal", "access: open"))

    collect_pending_batches(
        wiki_index(root / "wiki", reader=content_reader),
        _store(root),
        classify,
        FALLBACK_TYPES,
        FALLBACK_TAGS,
        FALLBACK_ACCESS,
        usage=TokenUsage(),
        config=load_config(root),
        max_api_calls=100,
        write_client=write,
        sleep=lambda _s: None,
        cache_dir=cache,
    )

    assert SENTINEL not in _outside(root)
    [card] = _cards(root)
    assert "NEVERSTORED" not in card.value
    assert _page(root, "zq000001").count(card.pointer) == 1


@pytest.mark.parametrize("private", ["vault", "excluded"])
def test_a_card_is_committed_like_any_card_of_its_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private: str
) -> None:
    labels = {**LABELS, "private_part": {"store": private}}
    storage_block = {k: v for k, v in CONFIG["storage"].items() if k != "history"}
    config = {"storage": storage_block, "privacy": {"labels": labels}}
    root = _root(tmp_path, [_note("zq000001", "confidential")], config)

    _compile(root, monkeypatch, False)

    [card] = sorted(root.rglob("stricter-note/*.md"))
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=root, check=True, capture_output=True, text=True
    ).stdout
    if private == "excluded":  # nobody cleared it for commits: held, and listed as ignored
        assert "stricter-note" not in tracked
        ignored = subprocess.run(["git", "check-ignore", "-q", str(card)], cwd=root)
        assert ignored.returncode == 0
    else:
        assert card.relative_to(root).as_posix() in tracked


# -- review of 1ee75541a ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "---\naccess: open\n---\n---\naccess: confidential\n---\nx\n",
        "---\naccess: confidential\naccess: open\n---\nx\n",
        "---\n{access: confidential, access: open}\n---\nx\n",
        "---\naccess: confidential\nx: [\n---\nx\n",
        "# About\n\n---\naccess: confidential\n---\nx\n",
        "---\nname: a\n---\n# About\n---\naccess: confidential\n---\nx\n",
        "---\naccess: open\n---\n---\naccess: confidential\nname: [x\n---\nx\n",
        "---\nmetadata:\n  access: confidential\n  access: open\n---\nx\n",
        "---\nAccess: confidential\n---\nx\n",
        "---\nrear entrance\n",
    ],
    ids=["stacked", "twice", "flow_twice", "broken", "below_heading", "second_below",
         "second_broken", "twice_nested", "case", "open_fence"],
)
def test_an_unreadable_label_counts_as_the_strictest(text: str) -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None and rule.of(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "\n---\naccess: confidential\n---\nx\n",
        "<!-- note -->\n---\naccess: confidential\n---\nx\n",
        "\ufeff---\naccess: confidential\n---\nx\n",
        "\u200b---\naccess: confidential\n---\nx\n",
        "---\n\u2060access: confidential\n---\nx\n",
        '{"access": "confidential", "text": "x"}\n',
        '{"text": "x"}\n{"access": "confidential"}\n',
        '[{"text": "x"}, {"access": "confidential"}]\n',
        '{\n  "access": "confidential",\n  "text": "x"\n}\n',
        '# from the sync\n{"access": "confidential"}\n',
        '// from the sync\n[\n  {"access": "confidential"},\n  {"text": "x"}\n]\n',
    ],
    ids=["blank", "html_comment", "bom", "zero_width", "hidden_key", "record", "second_record",
         "array", "pretty", "comment", "comment_array"],
)
def test_what_a_reader_takes_as_a_field_is_read(text: str) -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None and rule.of(text) == "confidential"


@pytest.mark.parametrize(
    "text",
    [
        "Access: rear entrance\n",
        "---\nname: a\n---\nAccess: rear entrance\n",
        "Forwarded:\n---\naccess: confidential\n---\nx\n",
        "---\nname: a\n---\nIntro.\n\n---\n\nAccess: rear entrance\n",
        "---\nextra:\n  access: confidential\n---\nx\n",
        "---\nfield_sources: {access: a note}\n---\nx\n",
        "---\nname: a\n---\n```\n---\naccess: confidential\n---\n```\n",
        '---\ndescription: "rooms, access: rear"\n---\nx\n',
        "> ---\n> access: confidential\n> ---\n",
        '+++\naccess = "confidential"\n+++\nx\n',
    ],
    ids=["first_line", "body_line", "forwarded", "after_rule", "nested", "field_sources",
         "code_block", "description", "quoted", "toml"],
)
def test_everything_else_is_text(text: str) -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None and rule.of(text) == "internal"


def test_prose_about_access_is_not_a_label() -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None
    assert rule.of("# Doors\n\nAccess: the side door.\n\n---\n\nMore.\n") == "internal"


@pytest.mark.parametrize("note", [None, "confidential"])
def test_an_unlisted_label_is_never_replaced_by_a_listed_one(note: str | None) -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None
    source = "---\n" + ("" if note is None else f"access: {note}\n") + "---\nx\n"
    page = "---\nuid: a\naccess: personal\n---\nx\n"

    made = rule.no_looser(page, rule.read(source))

    assert parse_frontmatter(made)[0]["access"] == "personal"


def test_remember_keeps_a_label_its_own_block_would_hide() -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None
    written = _inject_provenance_frontmatter(
        "\n---\naccess: confidential\n---\nx\n", "sessions", None, labels=rule
    )
    assert parse_frontmatter(written)[0]["access"] == "confidential"
    assert not may_join(rule.of(written), "internal", ORDER)


@BOTH
def test_a_stricter_note_is_never_committed_where_it_lies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {**CONFIG, "storage": {k: v for k, v in CONFIG["storage"].items() if k != "history"}}
    root = _root(tmp_path, [], config)
    for i, note in enumerate(
        [_note("zq000001", "confidential", extra="x: [\n"), _note("zq000002", "confidential")]
    ):  # written after the first commit, so only the run could commit them
        (root / "raw" / "sessions" / f"20240411T12000{i}Z-aabbcce{i}.md").write_text(note)
    _compile(root, monkeypatch, batch)

    history = subprocess.run(
        ["git", "log", "-p", "--all", "--", "raw"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert SENTINEL not in history


@BOTH
def test_an_ordinary_note_is_still_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    config = {**CONFIG, "storage": {k: v for k, v in CONFIG["storage"].items() if k != "history"}}
    root = _root(tmp_path, [], config)
    (root / "raw" / "sessions" / "20240411T120000Z-aabbcce0.md").write_text(
        _note("zq000001", "internal")
    )
    _compile(root, monkeypatch, batch)

    history = subprocess.run(
        ["git", "log", "-p", "--all", "--", "raw"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert SENTINEL in history


@BOTH
def test_no_page_is_written_when_its_label_changes_during_the_compile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "internal")])
    page = next((root / "wiki").glob("zq000001-*.md"))

    def respond(params: dict[str, Any]) -> str:
        if "## Existing page content" not in params["messages"][0]["content"]:
            return "[]"
        page.write_text(page.read_text().replace("access: internal", "access: confidential"))
        return json.dumps({"ops": [{"op": "append_section", "text": f"{SENTINEL}."}]})

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    run(_store(root), batch_mode=batch)

    assert "access: confidential" in page.read_text()
    assert SENTINEL not in page.read_text()
    assert list((root / "raw").rglob("*.md"))


@BOTH
def test_a_note_whose_card_cannot_be_written_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000002", "confidential"), _note("zq000001", "confidential")])
    (root / "vault").write_text("not a folder")
    before = _page(root, "zq000001")

    first = _compile_failing(root, monkeypatch, batch)
    again = _compile_failing(root, monkeypatch, batch)

    assert _page(root, "zq000001") == before
    assert len(list((root / "raw").rglob("*.md"))) >= 1
    assert len(_merge_requests(again)) < max(len(_merge_requests(first)), 1)


def _compile_failing(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool) -> list[str]:
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        if "## Existing page content" in asked[-1]:
            return json.dumps({"ops": [{"op": "append_section", "text": "Heard."}]})
        return "[]"

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    run(_store(root), batch_mode=batch)
    return asked


def test_the_index_does_not_name_a_stricter_page(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    rebuild_index(_store(root), config=load_config(root))

    index = (root / "wiki" / "_index.md").read_text()
    assert "Thornhollow" in index and "Vantor Mills" not in index


def test_a_dropped_level_is_warned_about(caplog: pytest.LogCaptureFixture) -> None:
    labels = {**LABELS, "order": ["open", "internal", "confidential", "topsecret"]}
    label_rule({"privacy": {"labels": labels}})
    assert "lacks personal" in caplog.text


def test_the_listing_shows_the_owner_what_a_question_is_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])
    name = f"{SENTINEL.lower()}@example.com"
    _compile_as(root, monkeypatch, False, _classifying(name))

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(load_config(root), root)
        plain = json.dumps(list_pending_decisions(store))
        shown = json.dumps(list_pending_decisions(store, include_sensitive=True))

    assert "## Questions about this note" not in plain
    assert "## Questions about this note" in shown


def test_a_card_is_shown_by_the_location_grant_and_never_to_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])
    _compile_as(root, monkeypatch, False, _classifying(f"{SENTINEL.lower()}@example.com"))
    [card] = _cards(root)
    config = load_config(root)

    def views(caller: str, **kwargs: Any) -> dict[str, str]:
        with storage.acting_as(RequestContext.system(caller)):
            store = storage.open_facade(config, root)
            return card_views(f"See {card.pointer}.", store, config, **kwargs)

    [(pointer, shown)] = views("cli").items()
    assert pointer == card.pointer and card.value.strip() in shown
    assert shown.startswith(screen.REVEALED_MARK)  # a write refuses it
    assert views("librarian") == {} and views("scheduled") == {}
    assert views("cli", vault_read_allowed=lambda _location: False) == {}
    monkeypatch.setattr(VaultSpace, "may_read", lambda *_a, **_k: False)
    assert views("cli") == {}


def test_a_question_of_a_stricter_note_is_listed_only_with_the_right_to_its_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])
    _compile_as(root, monkeypatch, False, _classifying(f"{SENTINEL.lower()}@example.com"))
    queue = (root / "wiki" / "_pending_questions.md").read_text()
    note_name = next((root / "raw").rglob("*.md"), None)
    assert QUESTION_PREFIX in queue and "sessions/" not in queue and note_name is None
    config = load_config(root)

    class Closed(QueueReader):
        def may_read(self, location: str | None) -> bool:
            return location != "vault" and super().may_read(location)

    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(config, root)
        [mine] = list_pending_decisions(store)
        assert mine["payload"]["source"].startswith("sessions/")  # which note it is
        assert QUESTION_PREFIX not in mine["payload"]["source"]
        open_to = QueueReader(store, owner=True)
        closed = Closed(store, owner=True)
        assert collect_unframed_decisions(store, view=open_to)
        assert collect_unframed_decisions(store, view=closed) == []
        [asked] = parse_pending_questions(root / "wiki" / "_pending_questions.md")
        assert open_to.shows_question(asked) and not closed.shows_question(asked)
        digest = queue_digest(store, config=config, view=closed)
        assert digest["pending_total"] == 0 and digest["actionable_now"] == []


@pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
def test_no_merge_request_carries_a_note_that_names_several_looser_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = (
        "---\naccess: confidential\n---\n\nThornhollow, Brackenfold and Okonvar Press "
        f"heard of {SENTINEL}.\n"
    )
    root = _root(tmp_path, [note])
    asked = _compile(root, monkeypatch, batch)

    assert not [a for a in asked if "## Existing page content" in a and SENTINEL in a]
    [card] = _cards(root)
    for uid in ("zq000001", "zq000003", "zq000004"):
        assert card.pointer in _page(root, uid)


@pytest.mark.parametrize(
    ("frontmatter", "label"),
    [
        ("base: &b {access: confidential}\n<<: *b\n", "confidential"),
        ("metadata:\n  access: confidential\n", "confidential"),
        ("metadata:\n  access: open\n", "open"),
        ("access: open\nmetadata:\n  access: confidential\n", "confidential"),
        ("access: confidential\nmetadata:\n  access: open\n", "confidential"),
        ("access: open\nmetadata:\n  access: mystery\n", None),
    ],
    ids=["merge-key", "under-metadata", "looser-under", "both-a", "both-b", "unlisted"],
)
def test_where_a_label_is_read(frontmatter: str, label: str | None) -> None:
    rule = label_rule({"privacy": {"labels": LABELS}})
    assert rule is not None
    assert rule.of(f"---\n{frontmatter}---\n\nText.\n") == label


@pytest.mark.parametrize("label", ["open", "confidential"])
def test_a_compiled_page_written_again_keeps_label_and_pointers(
    tmp_path: Path, label: str
) -> None:
    config = {**CONFIG, "recall": {"extra_intake_roots": ["raw/auto-memory"]}}
    root = _root(tmp_path, [], config)
    scope = "-Users-x-Code-home"
    _write_am(
        root / "raw" / "auto-memory" / scope,
        "feedback_tea.md",
        name="tea",
        session="s1",
        turn=1,
        body="Tea is good.",
    )
    row = {
        "cluster_id": "home-1",
        "member_paths": [f"{scope}/feedback_tea.md"],
        "centroid_score": 1.0,
        "rationale": "s",
    }
    _write_clusters(root, [row])
    store = _store(root)
    merge_clusters_to_wiki(store, config=load_config(root))
    page = next((root / "wiki").glob("auto-*.md"))
    pointer = pointer_text("stricter-note", "0" * 32)
    text = page.read_text().replace("---\n", f"---\naccess: {label}\n", 1)
    page.write_text(f"{text}\n{pointer}\n")

    merge_clusters_to_wiki(store, config=load_config(root))

    assert parse_frontmatter(page.read_text())[0]["access"] == label
    assert pointer in page.read_text()


def test_a_failed_batch_does_not_log_what_the_model_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])

    def respond(params: dict[str, Any]) -> str:
        if "## Entity to create" in params["messages"][0]["content"]:
            raise ValueError(f"bad answer about {SENTINEL}")
        return json.dumps(
            [{"name": "Wren", "entity_type": "company", "tags": [], "observations": "x"}]
        )

    client = _FakeClient(respond)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    run(_store(root), batch_mode=True)

    assert SENTINEL not in caplog.text


@pytest.mark.parametrize("label,stays", [("confidential", True), ("open", False)])
def test_a_stricter_note_over_a_bound_is_not_moved_under_the_wiki(
    tmp_path: Path, label: str, stays: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", label)])
    store = _store(root)
    [path] = (root / "raw").rglob("*.md")
    raw = RawFile(
        path=path,
        source=path.parent.name,
        timestamp="20240410T120000Z",
        uuid8="aabbccd0",
        reader=content_reader_for(root)
    )
    ctx = SimpleNamespace(
        config=load_config(root), now=None, quarantined_files=[], store=store, dry_run=False
    )
    candidates: dict[str, Any] = {}

    with patch.object(run_bookkeeping, "_quarantine_file") as moved:
        moved.return_value = {"id": "q", "quarantine_path": "x"}
        with patch.object(run_bookkeeping, "run_wiki"), patch.object(run_bookkeeping, "run_raw"):
            run_bookkeeping.handle_bound_violation(
                ctx, candidates, raw, bound="bytes", detail="d", threshold=1,
                max_attempts=None, retry_delays_days=None,
            )

    assert moved.called is not stays


def test_a_question_about_a_merge_of_a_stricter_note_holds_none_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, [_note("zq000002", "confidential")])
    client = _FakeClient(lambda params: "ESCALATE: Berlin or Paris")
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)

    run(_store(root), batch_mode=False)

    assert SENTINEL not in _outside(root)
    assert any(SENTINEL in card.value for card in _cards(root))


def test_a_released_quarantined_note_stays_off_the_looser_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")])
    store = _store(root)
    [path] = (root / "raw").rglob("*.md")
    raw = RawFile(
        path=path,
        source=path.parent.name,
        timestamp="20240410T120000Z",
        uuid8="aabbccd0",
        reader=content_reader_for(root),
    )
    record = quarantine_file(
        raw, wiki_store=store, raw_store=store, bound="bytes", detail="d", violations=1
    )
    release_quarantine(store, store, quarantine_id=record["id"])

    asked = _compile(root, monkeypatch, False)

    assert SENTINEL not in _outside(root)
    assert not any(SENTINEL in request for request in _merge_requests(asked))


# -- the switch for unscreened files does not switch the label hold off --------

_SWITCH_OFF = {
    **CONFIG,
    "storage": {k: v for k, v in CONFIG["storage"].items() if k != "history"},
    "librarian": {"hold_unscreened_raw": False},
}


@BOTH
def test_the_label_hold_ignores_the_unscreened_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [], _SWITCH_OFF)
    for i, note in enumerate(
        [_note("zq000001", "confidential", extra="x: [\n"), _note("zq000002", "confidential")]
    ):
        (root / "raw" / "sessions" / f"20240411T12000{i}Z-aabbcce{i}.md").write_text(note)
    _compile(root, monkeypatch, batch)

    history = subprocess.run(
        ["git", "log", "-p", "--all", "--", "raw"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert SENTINEL not in history


def test_with_the_switch_off_only_stricter_notes_are_held(tmp_path: Path) -> None:
    root = _root(tmp_path, [], _SWITCH_OFF)
    (root / "raw" / "sessions" / "a.md").write_text(_note("zq000001", "confidential"))
    (root / "raw" / "sessions" / "b.md").write_text(_note("zq000001", "internal"))
    names = ["raw/sessions/a.md", "raw/sessions/b.md"]
    hold = make_raw_hold(lambda: storage.dir_view(root), load_config(root))

    assert hold(root, names) == ["raw/sessions/a.md"]


# -- the committed cluster report ----------------------------------------------


@pytest.mark.parametrize("linked", [False, True], ids=["plain", "linked"])
@pytest.mark.parametrize("delta", [False, True], ids=["full", "delta"])
def test_the_cluster_report_does_not_name_a_stricter_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delta: bool, linked: bool
) -> None:
    root = _root(tmp_path, [])
    scope = root / "raw" / "auto-memory" / "-scope"
    scope.parent.mkdir(parents=True)
    if linked:  # a memory directory symlinked in from elsewhere
        (tmp_path / "elsewhere").mkdir()
        scope.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    paths = [
        _write_am(
            scope,
            f"feedback_{name}.md",
            name=name,
            session="s",
            turn=1,
            body="words",
            extra_fm=f"access: {label}\n",
        )
        for name, label in [
            ("open_one", "internal"),
            ("quartz_merger", "confidential"),
            ("heron_alone", "confidential"),
        ]
    ]
    rel = [_relpath_for(p, [scope.parent]) for p in paths]
    found = [
        Cluster("scope-1", rel[:2], rationale="members share tokens: merger"),
        Cluster("scope-2", rel[2:], rationale="singleton; scope=-scope"),
    ]
    monkeypatch.setattr(memory_passes, "cluster_auto_memory_files", lambda *a, **k: found)
    monkeypatch.setattr(
        memory_passes,
        "compute_affected_clusters",
        lambda *a, **k: SimpleNamespace(pool=[], affected_ids={"scope-1"}),
    )
    reader = content_reader_for(root)
    files = [AutoMemoryFile(p, "-scope", "feedback", p.stem, reader=reader) for p in paths]

    def run_pass(changed: set[Path] | None) -> set[str] | None:
        return memory_passes._run_cluster_pass(
            files, _store(root), config=load_config(root), changed_paths=changed
        )

    ids = run_pass(None)
    if delta:  # over the report just written, with a stricter member changed
        ids = run_pass({paths[1]})

    report = (root / "raw" / "_librarian-clusters.jsonl").read_text()
    assert "quartz" not in report and "heron" not in report and "merger" not in report
    [row] = [json.loads(line) for line in report.splitlines()]
    assert row["member_paths"] == rel[:1]
    assert row["stricter_members"] == 1
    assert ids == (None if not delta else set())  # only the left-out member changed


# -- unfold and comparator answers ---------------------------------------------


def test_unfold_gives_back_a_stricter_page_with_its_label(tmp_path: Path) -> None:
    # A fold of two labels is refused now; this is one made before the rule.
    root = _root(tmp_path, [])
    wiki = root / "wiki"
    canonical = wiki / "zq000001-thornhollow.md"
    source = wiki / "zq000002-vantor.md"
    meta, body = parse_frontmatter(source.read_text())
    source.write_text(render_frontmatter(stamp_tombstone(dict(meta), canonical.stem)) + body)
    before = canonical.read_text()
    _write_fold_record(
        wiki,
        _base_record(
            canonical_slug=canonical.stem,
            folded_sources=[source.name],
            aliases_added=[],
            links_rewritten=[],
            canonical_content_hash=content_hash(before),
            coordinates_widened={},
        ),
    )

    result = unfold_page(source, store=_store(root), cache_dir=tmp_path / "cache-unfold")

    assert result.action == UNFOLD_DIRECT, result
    restored, restored_body = parse_frontmatter(source.read_text())
    assert not is_tombstone(restored)
    assert restored["access"] == "confidential"
    assert restored_body.strip() == body.strip()
    assert canonical.read_text() == before


@pytest.mark.parametrize("key", ["access", "sensitivity"])
def test_a_superseding_answer_neither_copies_nor_loosens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    config = {**CONFIG, "privacy": {"labels": {**LABELS, "key": key}}}
    root = _root(tmp_path, [], config)
    passages = [f"The price is {SENTINEL}.", "Ship on Mondays."]
    pages = {}
    for name, label, text in [
        ("zulu-page", "confidential", passages[0]),
        ("alpha-page", "internal", passages[1]),
    ]:
        pages[name] = root / "wiki" / f"{name}.md"
        pages[name].write_text(f"---\nname: {name}\n{key}: {label}\n---\n\n{text}\n")
    _raise(
        root,
        pages["zulu-page"],
        pages["alpha-page"],
        CompareOutcome(
            verdict="contradiction", conflicting_passages=passages, conflict_type="principled"
        ),
    )
    _answer(root, "A supersedes B")

    _ingest(root, capsys)

    loser, winner = _meta(pages["alpha-page"]), _meta(pages["zulu-page"])
    assert loser["superseded_by"] == "zulu-page"
    assert SENTINEL not in pages["alpha-page"].read_text()
    assert (loser[key], winner[key]) == ("internal", "confidential")
    assert passages[0] in pages["zulu-page"].read_text()


# -- one card per note ---------------------------------------------------------

_HAWK = "BASALTHAWK"


def _drop(root: Path, rel: str, note: str) -> Path:
    path = root / "raw" / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(note)
    return path


def _raw_text(root: Path) -> str:
    return "\n".join(p.read_text() for p in (root / "raw").rglob("*.md"))


@BOTH
def test_two_notes_with_one_name_get_a_card_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [])
    first = _note("zq000004", "confidential")
    _drop(root, "hestia/lanea/summary.md", first)
    _drop(root, "hestia/laneb/summary.md", first.replace(SENTINEL, _HAWK))
    _compile(root, monkeypatch, batch)

    kept = "\n".join(card.value or "" for card in _cards(root)) + _raw_text(root)
    assert SENTINEL in kept and _HAWK in kept
    assert len(_cards(root)) == 2


@BOTH
def test_a_later_note_of_the_same_name_leaves_the_first_card_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [])
    note = _note("zq000001", "confidential")
    _drop(root, "sessions/standup.md", note)
    _compile(root, monkeypatch, batch)
    [first] = _cards(root)
    _drop(root, "sessions/standup.md", note.replace(SENTINEL, _HAWK))
    _compile(root, monkeypatch, batch)

    cards = {card.record_id: card.value for card in _cards(root)}
    assert len(cards) == 2
    assert SENTINEL in cards[first.record_id] and _HAWK not in cards[first.record_id]
    assert all(record_id in _page(root, "zq000001") for record_id in cards)


@BOTH
def test_a_note_whose_card_does_not_read_back_stays_in_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    real = storage_cards.put_record

    def other_text(dest: Any, name: str, rendered: str, **kw: Any) -> None:
        real(dest, name, rendered.replace(SENTINEL, _HAWK), **kw)

    monkeypatch.setattr(storage_cards, "put_record", other_text)
    root = _root(tmp_path, [])
    path = _drop(root, "sessions/standup.md", _note("zq000001", "confidential"))
    with contextlib.suppress(AssertionError):  # the run reports the note
        _compile(root, monkeypatch, batch)

    assert path.exists() and SENTINEL in path.read_text()


# -- a note over the byte limit ------------------------------------------------


def _big(label: str | None) -> str:
    return _note("zq000001", label) + "filler words here\n" * 320_000  # over 5 MiB


@BOTH
@pytest.mark.parametrize(
    ("label", "stays"), [(None, False), ("internal", False), ("confidential", True)]
)
def test_a_note_over_the_byte_limit_does_not_crash_a_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    label: str | None,
    stays: bool,
) -> None:
    root = _root(tmp_path, [])
    path = _drop(root, "sessions/20240411T120000Z-aabbccee.md", _big(label))
    for _run in range(2):
        if batch:  # the batch transport reports such a file and leaves it, rule or not
            with pytest.raises(AssertionError, match="assert 1 == 0"):
                _compile(root, monkeypatch, batch)
        else:
            _compile(root, monkeypatch, batch)

    stays = stays or batch
    assert path.exists() is stays
    held = (root / "wiki" / "_quarantine.jsonl").exists() or [
        p for p in (root / "wiki").rglob("*") if path.name in p.name
    ]
    assert bool(held) is not stays


def test_doctor_names_a_note_whose_label_cannot_be_read(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    _drop(root, "sessions/fine.md", _note("zq000001", "confidential"))
    broken = _drop(root, "sessions/broken.md", "---\naccess: confidential\nx: [\n---\nx\n")
    unterminated = _drop(root, "sessions/big.md", "---\n" + "key: words\n" * 600_000)

    found = check_unreadable_labels(_store(root), load_config(root))

    assert found.status == "warn" and found.detail.startswith("2 raw note(s)")
    assert str(broken) in found.detail and str(unterminated) in found.detail
    assert "fine.md" not in found.detail


# -- what waits, and what is set aside -----------------------------------------

_NO_PAUSE = {**CONFIG, "librarian": {"stuck_file_backoff_base_seconds": 0}}


def _run(root: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, respond: Any) -> int:
    asked: list[str] = []

    def record(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return respond(params)

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: _FakeClient(record))
    run(_store(root), batch_mode=batch)
    return len(asked)


@BOTH
def test_a_note_is_tried_again_once_its_private_location_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    root = _root(tmp_path, [_note("zq000001", "confidential")], _NO_PAUSE)
    (root / "vault").write_text("not a directory")
    respond = _classifying("Thornhollow")
    for _attempt in range(5):
        _run(root, monkeypatch, batch, respond)
    assert list((root / "raw").rglob("*.md")) and not _cards(root)
    held = doctor.check_held_notes(_store(root), {**_NO_PAUSE}, root / "wiki")
    assert held.status == "warn" and "1 note(s) stay in raw/" in held.detail
    assert SENTINEL not in held.detail + held.fix

    (root / "vault").unlink()
    _run(root, monkeypatch, batch, respond)

    [card] = _cards(root)
    assert card.pointer in _page(root, "zq000001")
    assert not list((root / "raw").rglob("*.md"))


@BOTH
def test_a_refused_new_page_is_not_asked_for_on_every_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = f"---\naccess: confidential\n---\n\nHarrowgate Looms discussed {SENTINEL}.\n"
    root = _root(tmp_path, [note], _NO_PAUSE)
    for module in (compile_file, batch_module):
        monkeypatch.setattr(module, "guard_entity_write_type", lambda *a, **k: False)
    respond = _classifying("Harrowgate Looms")

    calls = [_run(root, monkeypatch, batch, respond) for _attempt in range(6)]

    assert calls[0] and calls[3:] == [0, 0, 0], calls
    assert list((root / "raw").rglob("*.md"))


def test_a_failed_batch_logs_its_status_and_request_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Refused(RuntimeError):
        status_code, request_id = 400, "req_011abc"

    def submit(**_params: Any) -> Any:
        raise Refused(f"invalid request: {SENTINEL}")

    client = _FakeClient(_classifying("Thornhollow"))
    monkeypatch.setattr(client.messages.batches, "create", submit)
    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: client)
    root = _root(tmp_path, [_note("zq000001", "confidential")])

    run(_store(root), batch_mode=True)

    assert "status_code=400 request_id=req_011abc" in caplog.text
    assert SENTINEL not in caplog.text


@BOTH
def test_a_note_with_several_refused_pages_counts_once_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    names = ["Harrowgate Looms", "Kestrelmoor", "Vantablue Mills"]
    note = f"---\naccess: confidential\n---\n\n{', '.join(names)} discussed {SENTINEL}.\n"
    root = _root(tmp_path, [note], _NO_PAUSE)
    for module in (compile_file, batch_module):
        monkeypatch.setattr(module, "guard_entity_write_type", lambda *a, **k: False)

    def respond(_params: dict[str, Any]) -> str:
        return json.dumps(
            [
                {"name": n, "entity_type": "company", "tags": [], "observations": "x"}
                for n in names
            ]
        )

    calls = [_run(root, monkeypatch, batch, respond) for _attempt in range(5)]

    assert all(calls[:3]) and calls[3:] == [0, 0], calls


@pytest.mark.parametrize("batch", [False, True], ids=["direct", "batch"])
def test_a_page_that_refuses_the_pointer_is_tried_a_limited_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    note = f"---\naccess: confidential\n---\n\nThornhollow heard of {SENTINEL}.\n"
    root = _root(tmp_path, [note])
    monkeypatch.setattr(stricter_note, "admit_page_write", lambda *_a, **_k: False)
    # The waits between the tries are the usual ones; here they are none.
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    threshold = librarian_stuck_file_threshold(load_config(root))
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return "[]"

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: _FakeClient(respond))
    for _run in range(threshold):
        run(_store(root), batch_mode=batch)

    [entry] = load_stuck_ledger(_store(root)).values()
    assert entry["last_error"] == POINTER_REFUSED and entry["failures"] == threshold
    before = len(asked)
    assert before
    run(_store(root), batch_mode=batch)
    assert len(asked) == before  # set aside
    result = doctor.check_held_notes(_store(root), load_config(root), root / "wiki")
    assert result.status == "warn" and "would not take the line" in result.detail


def test_the_cluster_report_drops_the_name_of_a_file_that_is_gone(tmp_path: Path) -> None:
    config = {
        **CONFIG,
        "recall": {"extra_intake_roots": ["raw/auto-memory"]},
        "privacy": {
            **CONFIG.get("privacy", {}),
            "rules": [
                {
                    "name": "journal",
                    "description": "Kept apart.",
                    "select": {"page_type": "journal"},
                    "to": {"store": "vault"},
                }
            ],
        },
    }
    root = _root(tmp_path, [], config)
    scope = "-Users-x-Code-home"
    _write_am(
        root / "raw" / "auto-memory" / scope,
        "feedback_tea.md",
        name="tea",
        session="s-1",
        turn=1,
        body="Tea.",
    )
    members = [f"{scope}/feedback_tea.md", f"{scope}/feedback_{SENTINEL.lower()}.md"]
    _write_clusters(
        root,
        [{"cluster_id": "c", "member_paths": members, "centroid_score": 1.0, "rationale": "x"}],
    )
    store = _store(root)
    memory_passes.forget_picked_memories(store, load_config(root))
    report = resolve_cluster_output_path(store, config=load_config(root))
    [row] = read_cluster_rows(report)
    assert row["member_paths"] == members[:1]


#: A raw file name is text of its note too.
NAMED = "quillfennel"


def _committed_history(root: Path) -> str:
    found = subprocess.run(
        ["git", "log", "--all", "-p", "--no-renames"], cwd=root, capture_output=True, check=True
    )
    return found.stdout.decode("utf-8", "replace")


@BOTH
def test_no_committed_file_names_a_stricter_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool
) -> None:
    notes = [
        f"---\naccess: confidential\n---\n\nVantor Mills discussed {SENTINEL}.\n",
        f"---\naccess: confidential\n---\n\nNothing to keep about {SENTINEL}.\n",
    ]
    root = _root(tmp_path, notes)
    for number, path in enumerate(sorted((root / "raw").rglob("*.md"))):
        path.rename(path.with_name(f"{path.stem}-{NAMED}{number}.md"))

    def respond(params: dict[str, Any]) -> str:
        user = params["messages"][0]["content"]
        return "ESCALATE: Berlin or Paris" if "## Existing page content" in user else "[]"

    _compile_as(root, monkeypatch, batch, respond)

    named = [
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file()
        and p.relative_to(root).parts[0] not in (".git", "raw", "vault")
        and NAMED.encode() in p.read_bytes()
    ]
    assert named == []
    assert NAMED not in _committed_history(root)
    # The owner reads which note it was on the card.
    assert any(NAMED in card.value for card in _cards(root))


def test_an_answer_shown_without_pointers_still_shows_the_card_to_its_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])
    _compile_as(root, monkeypatch, False, _classifying(f"{SENTINEL.lower()}@example.com"))
    [card] = _cards(root)
    config = load_config(root)
    hidden = storage.pointer_view(lambda _name: False)

    def listed(**kwargs: Any) -> str:
        with storage.acting_as(RequestContext.system("cli")):
            store = storage.open_facade(config, root)
            page = list_pending_decisions_page(store, shown_as=hidden, **kwargs)
        return json.dumps(page)

    assert "Note file" in listed(include_sensitive=True)
    assert "Note file" not in listed(include_sensitive=False)
    assert "Note file" not in listed(include_sensitive=True, vault_read_allowed=lambda _v: False)
    monkeypatch.setattr(VaultSpace, "may_read", lambda *_a, **_k: False)
    assert "Note file" not in listed(include_sensitive=True)
    assert card.pointer


def _page_write_fails(monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    def fail(*_args: Any, **_kwargs: Any) -> bool:
        raise OSError(number, "no")

    monkeypatch.setattr(stricter_note, "admit_page_write", fail)


@BOTH
@pytest.mark.parametrize(
    ("number", "counted"),
    [(errno.EACCES, True), (errno.ENOSPC, False)],
    ids=["refused-by-the-file", "disk-full"],
)
def test_a_page_that_cannot_be_written_has_its_own_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, number: int, counted: bool
) -> None:
    note = f"---\naccess: confidential\n---\n\nThornhollow heard of {SENTINEL}.\n"
    root = _root(tmp_path, [note])
    _page_write_fails(monkeypatch, number)
    monkeypatch.setenv("ATHENAEUM_STUCK_FILE_BACKOFF_BASE_SECONDS", "0")
    threshold = librarian_stuck_file_threshold(load_config(root))
    asked: list[str] = []

    def respond(params: dict[str, Any]) -> str:
        asked.append(params["messages"][0]["content"])
        return "[]"

    monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **_kw: _FakeClient(respond))
    for _run in range(threshold):
        run(_store(root), batch_mode=batch)

    [entry] = load_stuck_ledger(_store(root)).values()
    assert entry["last_error"] == PAGE_NOT_WRITTEN
    before = len(asked)
    run(_store(root), batch_mode=batch)
    assert (len(asked) == before) is counted
    result = doctor.check_held_notes(_store(root), load_config(root), root / "wiki")
    assert "could not be written" in result.detail
    assert "private store" not in result.detail


def _dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, action: str, extra: str = ""
) -> tuple[Path, str, str]:
    """A stricter note the compile drops: the root, the note's ref and the ledger's ref."""
    head = "---\naccess: confidential\ntags: [gossip]\n---\n\n"
    note = f"{head}Nothing to keep about {SENTINEL}.\n{extra}"
    root = _root(tmp_path, [note], {**CONFIG, "librarian": {"drop_action": action}})
    # A "never" rule drops the note on both ways of running.
    schema = root / "wiki" / "_schema"
    schema.mkdir(exist_ok=True)
    (schema / "tags.md").write_text("| Tag | D |\n|---|---|\n| gossip | x |\n")
    (schema / "relevance-policy.md").write_text(
        "# Relevance policy\n\n| Verdict | Type | Tag | Subject |\n|---|---|---|---|\n"
        "| never | | gossip | |\n"
    )
    [raw] = sorted((root / "raw").rglob("*.md"))
    ref = raw.relative_to(root / "raw").as_posix()
    _compile_as(root, monkeypatch, batch, lambda _params: "[]")
    assert not raw.exists()
    # Read as a file: a store this test holds open would stand in for the command's own.
    [line] = (root / "wiki" / "_drops.jsonl").read_text().splitlines()
    listed = json.loads(line)["raw_ref"]
    assert listed.startswith(QUESTION_PREFIX)
    return root, ref, listed


def _restore(root: Path, ref: str) -> int:
    """``athenaeum drops restore`` as typed, with the store a new process would open."""
    with pytest.MonkeyPatch.context() as patch, storage.acting_as(RequestContext.system("cli")):
        opened = storage.open_facade(load_config(root), root)
        patch.setattr(storage, "facade_for", lambda *_args, **_kwargs: opened)
        return main(["drops", "restore", ref, "--path", str(root)])


@BOTH
@pytest.mark.parametrize("action", ["delete", "quarantine"])
@pytest.mark.parametrize("by", ["ledger-ref", "note-name"])
def test_a_dropped_stricter_note_is_restored_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, action: str, by: str
) -> None:
    root, ref, listed = _dropped(tmp_path, monkeypatch, batch, action)

    assert _restore(root, listed if by == "ledger-ref" else ref) == 0

    [dest] = sorted((root / "raw").rglob("*.md"))
    assert dest.parent == root / "raw" / ref.split("/")[0]
    text = dest.read_text()
    assert f"Nothing to keep about {SENTINEL}." in text and "access: confidential" in text
    assert "[sensitive:" not in text and screen.REVEALED_MARK not in text


def test_a_drop_is_restored_from_the_card_when_no_other_copy_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, ref, listed = _dropped(tmp_path, monkeypatch, False, "delete")
    monkeypatch.setattr(storage, "find_undo_for_path", lambda *_a, **_k: [])

    assert _restore(root, listed) == 0
    [dest] = sorted((root / "raw").rglob("*.md"))
    text = dest.read_text()

    assert f"Nothing to keep about {SENTINEL}." in text and "access: confidential" in text
    assert "## Note file" not in text and ref not in text


@pytest.mark.parametrize("by", ["ledger-ref", "note-name"])
def test_a_drop_whose_card_cannot_be_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], by: str
) -> None:
    root, ref, listed = _dropped(tmp_path, monkeypatch, False, "quarantine")
    monkeypatch.setattr(VaultSpace, "may_read", lambda *_a, **_k: False)

    assert _restore(root, listed if by == "ledger-ref" else ref) == 1

    said = capsys.readouterr().err
    assert "card" in said and SENTINEL not in said
    assert list((root / "raw").rglob("*.md")) == []


def test_a_drop_of_a_stricter_memory_says_where_the_file_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _root(tmp_path, [])
    record_drop(
        _store(root),
        raw_ref="auto-memory/scope/(withheld)",
        content="(withheld)",
        stage=DROP_STAGE_OTHER,
        reason=None,
        run_id="r",
    )

    assert _restore(root, "auto-memory/scope/(withheld)") == 1
    assert "memory folder" in capsys.readouterr().err

    assert list((root / "raw").rglob("*.md")) == []


def _later(days: int) -> type[datetime]:
    """A ``datetime`` whose now is *days* ahead."""

    class Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> "Later":
            return super().now(tz) + timedelta(days=days)

    return Later


@BOTH
@pytest.mark.parametrize("answer", ["Her number is 555 0100.", "dismiss"])
def test_an_answer_about_a_stricter_note_is_never_resubmitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, answer: str
) -> None:
    root = _root(tmp_path, ["---\naccess: confidential\n---\n\nSomebody wrote in.\n"])
    _compile_as(root, monkeypatch, batch, _classifying(f"{SENTINEL.lower()}@example.com"))
    queue = root / "wiki" / "_pending_questions.md"
    queue.write_text(queue.read_text().replace("- [ ]", "- [x]", 1) + f"\n{answer}\n")

    # Twice, a day apart: a note that is not found is given up on the second time.
    for days in (0, 3):
        monkeypatch.setattr(answer_ingest, "datetime", _later(days))
        with storage.acting_as(RequestContext.system("cli")):
            ingest_answers(queue, _store(root))

    assert not list((root / "raw").glob("question-answers/*.md"))
    written = queue.read_text() if queue.exists() else ""
    if answer == "dismiss":
        assert "- [x]" not in written
    else:
        assert "Write-back**: held" in written and "stricter label" in written
        assert "missing" not in written and "restore the source" not in written


_STATED = {
    "block-after-a-blank-line": "\n---\naccess: %s\n---\n\nSomebody wrote in.\n",
    "record": '{"access": "%s", "text": "Somebody wrote in."}\n',
}


@pytest.mark.parametrize("value", ["open", "internal", "confidential", "personal", "secret"])
@pytest.mark.parametrize("shape", sorted(_STATED))
def test_remember_keeps_the_stated_label_with_no_order_configured(shape: str, value: str) -> None:
    written = _inject_provenance_frontmatter(_STATED[shape] % value, "session:example", None)

    meta, _ = parse_frontmatter(written)
    assert meta["access"] == value


@pytest.mark.parametrize(
    ("content", "stamped"),
    [
        ("\n---\nname: x\n---\n\naccess: the side door.\n", None),
        ("Somebody wrote in.\n\naccess: the side door.\n", None),
        ("\n---\naccess: [\n---\n\nSomebody wrote in.\n", "personal"),
    ],
    ids=["block-without-the-key", "prose", "unreadable-block"],
)
def test_remember_stamps_only_what_a_note_states(content: str, stamped: str | None) -> None:
    written = _inject_provenance_frontmatter(content, "session:example", None)

    meta, _ = parse_frontmatter(written)
    assert meta.get("access") == stamped


def test_a_record_that_cannot_be_parsed_counts_as_the_strictest() -> None:
    rule = parse_labels(CONFIG["privacy"])
    assert rule is not None

    assert rule.of('{"text": "a"}\n{"access": "confidential", "text": \n') is None
    assert rule.of('{"access": "confidential",\n') is None
    assert rule.of("[[Thornhollow]] wrote in.\n") == rule.unlabelled


@pytest.mark.parametrize(
    "opening",
    ["[[Thornhollow]] wrote in.", "{{date}} notes", "[the page](https://example.com) says:"],
    ids=["link", "template", "markdown-link"],
)
def test_prose_with_a_json_line_is_not_a_broken_record(opening: str) -> None:
    rule = parse_labels(CONFIG["privacy"])
    assert rule is not None

    assert rule.of(opening + '\n\n```\n{"a": 1}\n```\n') == rule.unlabelled


@pytest.mark.parametrize(
    "broken",
    [
        '{"text": "a"}\n{"access": "confidential", "text": \n',
        '{"access": "confidential",\n',
        '{"access": "confidential", "text": \n{"text": "a"}\n',
        '[\n{"text": "a"},\n{"access": "confidential"\n]\n',
        '[{"access": "confidential", "text": "a"\n',
        '# exported\n{\n  "access": "confidential",\n  "text": \n}\n',
    ],
    ids=["second-line", "one-line", "first-line", "array", "open-array", "pretty"],
)
def test_a_broken_record_counts_as_the_strictest(broken: str) -> None:
    rule = parse_labels(CONFIG["privacy"])
    assert rule is not None

    assert rule.of(broken) is None


@pytest.mark.parametrize("named", ["../outside.md", "/etc/outside.md"])
def test_a_ledger_row_that_leads_outside_raw_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    root = _root(tmp_path, [])
    record_drop(
        _store(root),
        raw_ref=named,
        content="text",
        stage=DROP_STAGE_OTHER,
        reason=None,
        run_id="r",
    )

    assert _restore(root, named) == 1

    assert "outside raw/" in capsys.readouterr().err
    assert list((root / "raw").rglob("*.md")) == []


@BOTH
@pytest.mark.parametrize("action", ["delete", "quarantine"])
@pytest.mark.parametrize("stricter", [True, False], ids=["stricter", "ordinary"])
def test_a_note_classified_into_nothing_leaves_a_row_and_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: bool, action: str, stricter: bool
) -> None:
    head = "---\naccess: confidential\n---\n\n" if stricter else ""
    note = f"{head}Nothing to keep about {SENTINEL}.\n"
    root = _root(tmp_path, [note], {**CONFIG, "librarian": {"drop_action": action}})
    [raw] = sorted((root / "raw").rglob("*.md"))
    ref = raw.relative_to(root / "raw").as_posix()

    _compile_as(root, monkeypatch, batch, lambda _params: "[]")

    assert not raw.exists()
    [line] = (root / "wiki" / "_drops.jsonl").read_text().splitlines()
    row = json.loads(line)
    assert row["stage"] == "classify"
    assert row["raw_ref"].startswith(QUESTION_PREFIX) if stricter else row["raw_ref"] == ref
    assert (SENTINEL in line) is not stricter

    assert _restore(root, ref) == 0

    [dest] = sorted((root / "raw").rglob("*.md"))
    assert dest.read_text() == note


def test_only_a_link_to_a_page_the_index_names_is_left_alone(tmp_path: Path) -> None:
    root = _root(tmp_path, [])
    for stem, access in (("aaaa0003-call-1", "confidential"), ("aaaa0004-call-2", "open")):
        (root / "wiki" / f"{stem}.md").write_text(
            f"---\nuid: {stem[:8]}\nname: {stem}\naccess: {access}\n---\n\nText.\n"
        )
    text = "See [[aaaa0003-call-1]], [[aaaa0004-call-2]] and [[aaaa0005-gone]]."

    found = page_links(_store(root), load_config(root), text)

    assert [text[a:b] for a, b in found] == ["aaaa0004-call-2"]


@pytest.mark.parametrize(
    "block",
    ["Somebody wrote in.", "- one\n- two", "42"],
    ids=["sentence", "list", "number"],
)
def test_text_between_two_dashed_lines_carries_no_label(block: str) -> None:
    labels = label_rule({"privacy": {"labels": LABELS}})
    assert labels is not None
    assert labels.of(f"---\n{block}\n---\n\nMore.\n") == labels.unlabelled


@pytest.mark.parametrize(
    "block",
    [
        "- access: personal",
        "Somebody wrote in,\naccess: personal",
        "- one\n-   access: personal",
        '"Somebody wrote.\n    access: personal"',
        '- one\n- "access": personal',
        "Somebody wrote in,\n> access: personal",
        "Somebody wrote in,\nAccess: personal",
        "unclosed: [one",
    ],
)
def test_a_text_block_with_a_line_of_the_label_key_is_unknown(block: str) -> None:
    labels = label_rule({"privacy": {"labels": LABELS}})
    assert labels is not None
    assert labels.of(f"---\n{block}\n---\n\nMore.\n") is None
