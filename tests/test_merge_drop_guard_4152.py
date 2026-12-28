# SPDX-License-Identifier: Apache-2.0
"""No writer's merge draft drops a field value unasked (athenaeum#4152)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from athenaeum.decision_answers import DecisionAnswer, preflight_merge
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import (
    NAME_COLLISION_RATIONALE_PREFIX,
    parse_pending_merges,
    write_pending_merge,
)
from tests.conftest import init_git_repo
from tests.store_support import queue_store
from tests.test_name_collision_union_4152 import _page, _proposal, _run, _store


def _pair(wiki: Path) -> tuple[Path, Path]:
    one = _page(wiki, "aaa-example.md", "Body text.\n", a="alpha")
    two = _page(wiki, "bbb-example.md", b="beta")
    return one, two


def _queue(wiki: Path, one: Path, two: Path, draft: str | None = None, **kwargs: Any) -> str:
    """Queue a proposal the way the other writers do: the canonical page's own text."""
    write_pending_merge(
        wiki / "_pending_merges.md",
        store=queue_store(wiki / "_pending_merges.md"),
        merge_target_name=one.stem,
        sources=[str(one), str(two)],
        rationale=kwargs.pop("rationale", "queued by another writer"),
        draft_merged_body=draft if draft is not None else one.read_text(encoding="utf-8"),
        confidence=1.0,
        **kwargs,
    )
    return _proposal(wiki).id


def _approve(wiki: Path, merge_id: str, **kwargs: Any) -> dict:
    return resolve_merge(
        wiki / "_pending_merges.md", merge_id, "approve", store=_store(wiki), **kwargs
    )


def _assert_refused(result: dict, wiki: Path, other: Path) -> None:
    assert result["ok"] is False, result
    assert result["error_code"] == "fold_drops_values"
    assert result["dropped_fields"] == ["b"]
    assert "status: folded" not in other.read_text(encoding="utf-8")
    assert not _proposal(wiki).resolved


@pytest.mark.parametrize("unattended", [True, False])
def test_value_dropping_draft_is_refused(tmp_path: Path, unattended: bool) -> None:
    wiki = tmp_path / "wiki"
    one, two = _pair(wiki)
    init_git_repo(tmp_path)
    result = _approve(wiki, _queue(wiki, one, two), auto_applied=unattended)
    _assert_refused(result, wiki, two)


def test_accepting_the_loss_applies(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one, two = _pair(wiki)
    init_git_repo(tmp_path)
    result = _approve(wiki, _queue(wiki, one, two), accept_loss=True)
    assert result["ok"], result
    assert "status: folded" in two.read_text(encoding="utf-8")


def test_a_draft_that_drops_nothing_applies(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", "Body text.\n", a="alpha")
    two = _page(wiki, "bbb-example.md", a="alpha")
    init_git_repo(tmp_path)
    assert _approve(wiki, _queue(wiki, one, two), auto_applied=True)["ok"]


def test_answer_value_is_accepted_end_to_end(tmp_path: Path) -> None:
    from athenaeum import decision_answers

    wiki = tmp_path / "wiki"
    one, two = _pair(wiki)
    init_git_repo(tmp_path)
    merges = wiki / "_pending_merges.md"
    merge_id = _queue(wiki, one, two)
    assert preflight_merge(merges, merge_id, "approve-drop-values")[0]

    def answer(verdict: str) -> Any:
        return decision_answers._apply_merge_answer(
            merges,
            _store(wiki),
            DecisionAnswer(
                path=tmp_path / "answer.md",
                decision_id=merge_id,
                decision_type="merge",
                verdict=verdict,
                note="",
                resolved_at="2026-01-01T00:00:00Z",
            ),
            location=None,
            config=None,
        )

    assert answer("approve").error_code == "fold_drops_values"
    assert answer("approve-drop-values").applied


def test_auto_apply_writer_is_refused_unattended(tmp_path: Path) -> None:
    from athenaeum import storage
    from athenaeum.auto_apply import AUTO_FOLD_EXECUTED_ACTION, enact_verdict_effect
    from athenaeum.comparator import VERDICT_DUPLICATE, CompareOutcome, page_from_path
    from athenaeum.request_context import RequestContext
    from tests.test_auto_apply import _AUTO_APPLY_CONFIG, _append_entry

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    a_path = wiki / "alpha.md"
    b_path = wiki / "beta.md"
    a_path.write_text("---\nname: Alpha\ntype: concept\n---\nShared.\n", encoding="utf-8")
    b_path.write_text(
        "---\nname: Beta\ntype: concept\nb: beta\n---\nShared.\n", encoding="utf-8"
    )
    init_git_repo(wiki)
    with storage.acting_as(RequestContext.system("cli")):
        store = storage.open_facade(storage.load_config(tmp_path), tmp_path)
        _append_entry(store, wiki, "alpha", "beta")
        effect = enact_verdict_effect(
            page_from_path(a_path),
            page_from_path(b_path),
            CompareOutcome(verdict=VERDICT_DUPLICATE, widened_coords={}),
            store=store,
            path_a=a_path,
            path_b=b_path,
            config=_AUTO_APPLY_CONFIG,
        )

    assert effect.action != AUTO_FOLD_EXECUTED_ACTION
    assert effect.details["auto_apply_blocked_reason"] == "fold_drops_values"
    assert "status: folded" not in b_path.read_text(encoding="utf-8")


def test_ratified_fold_question_is_refused(tmp_path: Path, open_test_store) -> None:
    from athenaeum.answer_ingest import IngestAnswersReport
    from tests.test_fold_question_answers import _run as run_answer
    from tests.test_fold_question_answers import _setup_pages

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    raw = tmp_path / "raw"
    raw.mkdir()
    _setup_pages(wiki)
    other = wiki / "other-page.md"
    other.write_text(
        other.read_text(encoding="utf-8").replace("type: concept", "type: concept\nb: beta"),
        encoding="utf-8",
    )
    init_git_repo(wiki)
    report = IngestAnswersReport()

    run_answer(wiki, raw, open_test_store(tmp_path), answer="approve", report=report)

    assert report.folds_applied == 0
    assert "status: folded" not in other.read_text(encoding="utf-8")
    assert not _proposal(wiki).resolved


def test_propose_fold_without_draft_file_is_refused(tmp_path: Path) -> None:
    from athenaeum._cmd_merges import _cmd_propose_fold

    wiki = tmp_path / "wiki"
    one = _page(wiki, "example-record.md", "Body text.\n", a="alpha")
    two = _page(wiki, "bbb-example.md", b="beta")
    init_git_repo(tmp_path)

    rc = _cmd_propose_fold(
        argparse.Namespace(
            path=tmp_path,
            into=one.name,
            source=[two.name],
            draft_file=None,
            rationale=None,
            apply=True,
            json=True,
        )
    )

    assert rc == 0
    _assert_refused(_approve(wiki, _proposal(wiki).id), wiki, two)


def test_stale_stored_block_is_not_auto_merged(tmp_path: Path) -> None:
    """The scan's union is complete, but the STORED block is another writer's."""
    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", "Body text.\n", a="alpha")
    two = _page(wiki, "bbb-example.md", a="alpha", b="beta")
    init_git_repo(tmp_path)
    _queue(wiki, one, two)

    counts = _run(wiki, auto_merge=True)

    assert counts["merged"] == 0
    assert "status: folded" not in two.read_text(encoding="utf-8")


def test_edited_draft_is_left_alone_and_reported(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _pair(wiki)
    _run(wiki)
    merges = wiki / "_pending_merges.md"
    merges.write_text(
        merges.read_text(encoding="utf-8").replace("b: beta", "b: corrected by hand"),
        encoding="utf-8",
    )
    _page(wiki, "bbb-example.md", b="beta", c="gamma")

    counts = _run(wiki)

    assert counts["edited_left"] == 1
    assert "corrected by hand" in _proposal(wiki).draft_merged_body


def test_unedited_scan_draft_is_refreshed(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _pair(wiki)
    _run(wiki)
    _page(wiki, "bbb-example.md", b="beta", c="gamma")

    counts = _run(wiki)

    assert "edited_left" not in counts
    assert "c: gamma" in _proposal(wiki).draft_merged_body


def test_resolved_block_is_never_replaced(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _pair(wiki)
    _run(wiki)
    merges = wiki / "_pending_merges.md"
    merges.write_text(
        merges.read_text(encoding="utf-8").replace("- [ ] Approve", "- [x] Approve"),
        encoding="utf-8",
    )
    before = merges.read_text(encoding="utf-8")
    _page(wiki, "bbb-example.md", b="beta", c="gamma")

    _run(wiki)

    assert merges.read_text(encoding="utf-8") == before


def test_another_writers_block_under_the_same_id_is_never_replaced(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one, two = _pair(wiki)
    _queue(wiki, one, two)

    _run(wiki)

    assert _proposal(wiki).rationale == "queued by another writer"


@pytest.mark.parametrize("key", ["access", "audience", "embedded"])
def test_each_visibility_key_keeps_the_page_out_of_the_draft(tmp_path: Path, key: str) -> None:
    wiki = tmp_path / "wiki"
    value: Any = {"access": "confidential", "audience": ["team"], "embedded": False}[key]
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", b="beta", **{key: value})
    _run(wiki)

    meta = parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert "b" not in meta
    assert key not in meta


def test_lifecycle_keys_are_never_adopted(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    keys = {
        "superseded_by": "zzz",
        "merged_from": ["old-uid"],
        "merged_from_sources": {"old-uid": "manual:x"},
        "retired_at": "2026-01-01",
    }
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", b="beta", **keys)
    _run(wiki)

    meta = parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert meta["b"] == "beta"
    assert not set(keys) & set(meta)


def test_fold_widened_coordinates_are_never_adopted(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", b="beta", valid_until="2026-01-01", claimed_scope="org")
    _run(wiki)

    meta = parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert meta["b"] == "beta"
    assert "valid_until" not in meta
    assert "claimed_scope" not in meta


def test_owner_address_is_not_written_onto_another_page(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", emails=["contact@example.com"])
    _page(wiki, "bbb-example.md", emails=["Me@example.org", "second@example.com"])
    _run(wiki, config={"owner": {"uid": "someone-else", "emails": ["me@example.org"]}})

    meta = parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert meta["emails"] == ["contact@example.com", "second@example.com"]


def test_supersession_leaves_other_writers_and_non_subsets_open(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", industry="Widgets")
    two = _page(wiki, "bbb-example.md", industry="Gadgets")
    outside = _page(wiki, "other-example.md")
    outside.write_text(
        outside.read_text(encoding="utf-8").replace("Example Record", "Unrelated"),
        encoding="utf-8",
    )
    merges = wiki / "_pending_merges.md"
    single = {"sources": [str(two)], "confidence": 0.5, "draft_merged_body": "new page\n"}
    write_pending_merge(
        merges,
        store=queue_store(merges),
        merge_target_name="brand-new",
        rationale="foreign",
        **single,
    )
    write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name=outside.stem,
        sources=[str(one), str(outside)],
        rationale=f"{NAME_COLLISION_RATIONALE_PREFIX}: overlaps, is not a subset",
        draft_merged_body="x\n",
        confidence=0.5,
    )

    _run(wiki)

    open_targets = {
        p.merge_target_name for p in parse_pending_merges(merges) if not p.resolved
    }
    assert {"brand-new", outside.stem, one.stem} <= open_targets


def test_item_shows_the_drop_for_a_name_keyed_proposal_on_a_uid_page(tmp_path: Path) -> None:
    from athenaeum.decisions import list_pending_decisions

    wiki = tmp_path / "wiki"
    one = _page(wiki, "abc-example-record.md", "Body.\n", uid="abc", a="alpha")
    two = _page(wiki, "def-example-record.md", uid="def", b="beta")
    write_pending_merge(
        wiki / "_pending_merges.md", store=queue_store(wiki / "_pending_merges.md"),
        merge_target_name="Example Record",
        sources=[str(one), str(two)],
        rationale="queued by name",
        draft_merged_body=one.read_text(encoding="utf-8"),
        confidence=1.0,
    )

    item = list_pending_decisions(_store(wiki))[0]

    assert item["payload"]["dropped_fields"] == ["b"]
    assert "approve-drop-values" in item["response_schema"]["properties"]["verdict"]["enum"]


def _qualified_split(wiki: Path, store_opener: Any, bare: str, qualified: str) -> Any:
    wiki.mkdir()
    for filename, name, extra in (
        ("parent01.md", "Acme", bare),
        ("child001.md", "Acme (Pricing)", qualified),
    ):
        (wiki / filename).write_text(
            f"---\nuid: {filename[:-3]}\ntype: project\nname: {name}\n{extra}---\nBody.\n",
            encoding="utf-8",
        )
    init_git_repo(wiki)
    return store_opener.for_directory(wiki).store


def test_qualified_name_writer_keeps_every_value(tmp_path: Path, open_test_store) -> None:
    from athenaeum.name_structure import propose_qualified_name_merges

    wiki = tmp_path / "wiki"
    store = _qualified_split(
        wiki, open_test_store, "tags: [one, shared]\n", "tags: [shared, two]\nb: beta\n"
    )
    assert propose_qualified_name_merges(store)["queued"] == 1

    result = resolve_merge(
        wiki / "_pending_merges.md", _proposal(wiki).id, "approve", store=store
    )

    assert result["ok"], result
    meta = parse_frontmatter((wiki / "parent01.md").read_text(encoding="utf-8"))[0]
    assert meta["tags"] == ["one", "shared", "two"]
    assert meta["b"] == "beta"


def test_qualified_name_writer_is_refused_on_a_conflict(tmp_path: Path, open_test_store) -> None:
    from athenaeum.name_structure import propose_qualified_name_merges

    wiki = tmp_path / "wiki"
    store = _qualified_split(wiki, open_test_store, "b: alpha\n", "b: beta\n")
    assert propose_qualified_name_merges(store)["queued"] == 1

    result = resolve_merge(
        wiki / "_pending_merges.md", _proposal(wiki).id, "approve", store=store
    )

    assert result["error_code"] == "fold_drops_values", result
    assert result["dropped_fields"] == ["b"]


@pytest.mark.parametrize("key", ["status", "parent", "refines"])
def test_never_adopted_content_is_named_instead_of_vanishing(tmp_path: Path, key: str) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", **{key: "2026-01-01"})
    _run(wiki)

    assert key not in parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert f'"{key}"' in _proposal(wiki).rationale


def test_provenance_keys_are_never_adopted(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    keys = {
        "asserter": {"principal": "someone"},
        "submitter": "tool",
        "on_behalf_of": "person",
        "originSessionId": "abc",
        "source_type": "external",
    }
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", b="beta", **keys)
    _run(wiki)

    meta = parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]
    assert meta["b"] == "beta"
    assert not set(keys) & set(meta)


def _entity_pair(wiki: Path) -> list[Path]:
    """Two real engine-built pages that differ only in the times stamped on them."""
    from athenaeum.models import WikiEntity

    wiki.mkdir(parents=True)
    pages = []
    for uid, stamp in (("aaa", "2026-01-01T00:00:01+00:00"), ("bbb", "2026-02-02T00:00:02+00:00")):
        entity = WikiEntity(
            uid=uid,
            type="company",
            name="Example Record",
            created=stamp[:10],
            updated=stamp[:10],
            recorded_at=stamp,
        )
        text = entity.render().replace(
            "recorded_at:", f"observed_at: '{stamp[:10]}'\nrecorded_at:"
        )
        path = wiki / entity.filename
        path.write_text(text, encoding="utf-8")
        pages.append(path)
    return pages


def test_timestamp_only_copies_are_unambiguous_and_plain_approve_applies(tmp_path: Path) -> None:
    from athenaeum.name_collisions import classify_collision, scan_name_collisions

    wiki = tmp_path / "wiki"
    one, two = _entity_pair(wiki)
    init_git_repo(tmp_path)

    assert classify_collision(scan_name_collisions(_store(wiki))[0]) == "unambiguous"
    result = _approve(wiki, _queue(wiki, one, two))
    assert result["ok"], result


def test_timestamp_only_copies_are_auto_merged(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _entity_pair(wiki)
    init_git_repo(tmp_path)

    assert _run(wiki, auto_merge=True)["merged"] == 1


def test_a_source_without_frontmatter_is_named_on_the_item(tmp_path: Path) -> None:
    from athenaeum.decisions import list_pending_decisions

    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", "Body.\n", a="alpha")
    bare = wiki / "bare-notes.md"
    bare.write_text("Only body text.\n", encoding="utf-8")
    _queue(wiki, one, bare)

    item = list_pending_decisions(_store(wiki))[0]

    note = "bare-notes.md: no fields to compare; its body is not merged."
    assert note in item["presentation"]["context"]
    approve = next(o for o in item["presentation"]["options"] if o["value"] == "approve")
    assert note in approve["cons"]
