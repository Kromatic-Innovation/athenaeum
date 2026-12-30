# SPDX-License-Identifier: Apache-2.0
"""What happens to a recorded clear when its page is merged, split or renamed (athenaeum#3999)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.dedupe import find_duplicate_persons, merge_duplicate_persons
from athenaeum.entity_rename import apply_rename, build_rename_preview
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import parse_frontmatter
from athenaeum.page_recompile_apply import write_apply
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.storage import (
    Card,
    ConflictError,
    StorageFacade,
    ValueKey,
    every_cards,
    facade_for,
    store_config,
)
from athenaeum.storage import clears as clears_mod
from athenaeum.storage.clears import (
    BY_ALLOWLIST,
    BY_NAME_FIELD,
    BY_OPERATOR,
    OUTCOME_REVOKED,
    Clear,
    append_clears,
    carry_clears,
    clear_page_ref,
    read_clears,
    reconcile_allowlist,
)
from tests import test_page_recompile_cross_page as cross_page
from tests.conftest import init_git_repo
from tests.privacy_support import page
from tests.test_page_recompile_apply import _BODY, _simple_plan, _write_page

RULE, REV, KEY = "contact-details", "r" * 64, "k" * 64


def _clear(ref: str, **kwargs: Any) -> Clear:
    return Clear(**{"page": ref, "rule": RULE, "rev": REV, "key": KEY, **kwargs})


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "wiki").mkdir(parents=True)
    return path


def _stands(store: Any, ref: str) -> bool:
    return read_clears(store).standing(ref, RULE, KEY, REV) is not None


# -- the copy itself ----------------------------------------------------------------------


def test_carry_copies_once_and_names_where_from(root: Path) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001")])
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 1
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 0
    copied = read_clears(store).last("aaaa0002", RULE, KEY)
    assert copied is not None and copied.origin == "aaaa0001"


@pytest.mark.parametrize(
    "there",
    [_clear("aaaa0002", outcome=OUTCOME_REVOKED), _clear("aaaa0002", by=BY_OPERATOR, rev="old")],
    ids=["taken-back", "operator"],
)
def test_carry_never_overrules_what_the_target_has(root: Path, there: Clear) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001"), there])
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 0


def test_carry_replaces_no_clear_the_target_has(root: Path) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001", rev="old"), _clear("aaaa0002")])
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 0
    assert _stands(store, "aaaa0002")


def test_carry_leaves_a_name_and_a_revoked_clear_behind(root: Path) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001", by=BY_NAME_FIELD)])
    append_clears(store, [_clear("aaaa0003"), _clear("aaaa0003", outcome=OUTCOME_REVOKED)])
    assert carry_clears(store, ["aaaa0001", "aaaa0003"], "aaaa0002") == 0


def test_a_ledger_that_cannot_be_read_stops_no_merge(root: Path) -> None:
    (root / "wiki" / "_privacy_clears.jsonl").write_text("{damaged\n", encoding="utf-8")
    assert carry_clears(facade_for(root), ["aaaa0001"], "aaaa0002") == 0


def test_a_ledger_that_cannot_be_written_stops_no_merge(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001")])

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise ConflictError("changed under the write")

    monkeypatch.setattr(clears_mod, "append_clears", refuse)
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 0


def test_clear_page_ref_is_the_uid_else_the_file_name() -> None:
    assert clear_page_ref("aaaa0001", "auto-topic") == "aaaa0001"
    assert clear_page_ref(None, "auto-topic") == "name:auto-topic"
    assert clear_page_ref("", "") == ""


# -- the callers -----------------------------------------------------------------------------


def _withheld_on(store: StorageFacade, page_ref: str) -> Card:
    """The card of a value the owner said may go back on *page_ref* (athenaeum#4001)."""
    (cards,) = every_cards(store, store_config(store), ValueKey(b"k" * 32))
    card = cards.put("ada@example.com", page=page_ref, rule_field="contact", state="unsure")
    cards.advance(card.record_id, page_ref, "put-back-said")
    return card


def _may_go_back(store: StorageFacade, card: Card, page_ref: str) -> bool:
    (cards,) = every_cards(store, store_config(store), ValueKey(b"k" * 32))
    now = cards.card(card.record_id)
    return now is not None and now.status(page_ref) == "put-back-said"


def test_merging_two_pages_of_one_person_keeps_the_clear(root: Path) -> None:
    for uid in ("aaaa0001", "aaaa0002"):
        text = page(uid, "person", "Ada Quill").replace(
            "type: person", "type: person\nlinkedin_url: https://www.linkedin.com/in/ada-quill"
        )
        (root / "wiki" / f"{uid}-ada-quill.md").write_text(text, encoding="utf-8")
    store = facade_for(root)
    (pair,) = find_duplicate_persons(store)
    append_clears(store, [_clear(pair.absorbed_uid)])
    card = _withheld_on(store, pair.absorbed_uid)
    absorbed = root / "wiki" / f"{pair.absorbed_uid}-ada-quill.md"
    absorbed.write_text(
        absorbed.read_text(encoding="utf-8") + f"\nAsk {card.pointer}.\n", encoding="utf-8"
    )

    report = merge_duplicate_persons([pair], apply=True, store=store)

    assert not report.errors
    assert _stands(store, pair.canonical_uid)
    assert _may_go_back(store, card, pair.canonical_uid)


def test_a_fold_keeps_the_clear(root: Path) -> None:
    wiki = root / "wiki"
    for uid, name in (("aaaa0001", "Topic"), ("aaaa0002", "Topic Variant")):
        slug = name.lower().replace(" ", "-")
        (wiki / f"{uid}-{slug}.md").write_text(page(uid, "concept", name), encoding="utf-8")
    init_git_repo(wiki)
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0002")])
    card = _withheld_on(store, "aaaa0002")
    queue = wiki / "_pending_merges.md"
    write_pending_merge(
        queue,
        store=store,
        merge_target_name="Topic",
        sources=[str(wiki / "aaaa0002-topic-variant.md"), str(wiki / "aaaa0001-topic.md")],
        rationale="r",
        draft_merged_body=page("aaaa0001", "concept", "Topic", f"Merged. {card.pointer}"),
        confidence=0.9,
        write_kind="fold-into-existing",
    )
    result = resolve_merge(queue, parse_pending_merges(queue)[0].id, "approve", store=store)
    assert result["ok"] is True, result
    assert _stands(store, "aaaa0001")
    assert _may_go_back(store, card, "aaaa0001")


def test_a_sub_page_gets_the_clears_of_its_parent(root: Path) -> None:
    wiki = root / "wiki"
    store = facade_for(root)
    card = _withheld_on(store, "page0001")
    body = _BODY.replace("Widgets cost", f"Ask {card.pointer}. Widgets cost")
    _write_page(wiki, uid="page0001", name="Acme", body=body)
    _simple_plan(wiki, body=body)
    append_clears(store, [_clear("page0001")])
    outcome = write_apply(store, uid="page0001", client=None, config=None)
    assert outcome.ok, outcome
    (child,) = outcome.created_uids
    assert _stands(store, child)
    assert _may_go_back(store, card, child)


@pytest.mark.parametrize("move", ["standalone", "existing"])
def test_text_that_moves_to_another_subject_is_asked_about_again(root: Path, move: str) -> None:
    wiki = root / "wiki"
    cross_page._seed(wiki)
    if move == "standalone":
        _plan, plan_id = cross_page._standalone_plan(wiki, name="Widget Logistics")
    else:
        _plan, plan_id = cross_page._move_one_section(wiki)
    store = facade_for(root)
    append_clears(store, [_clear("page0001")])
    outcome = write_apply(
        store, plan_id=plan_id, config=cross_page._CONFIG, verdict=cross_page.VERDICT_APPROVE
    )
    assert outcome.ok, (outcome.reason, outcome.issues)
    assert {c.page for c in read_clears(store)} == {"page0001"}


def test_only_merges_folds_and_sub_pages_carry() -> None:
    """A splitter that attaches text to other subjects (``page_decompose``) is not here."""
    src = Path(clears_mod.__file__).parent.parent
    callers = {
        path.relative_to(src).as_posix()
        for path in src.glob("*.py")
        if "carry_clears(" in path.read_text(encoding="utf-8")
    }
    assert callers == {"dedupe.py", "merge_resolution.py", "page_recompile_apply.py"}
    # What may go back goes along wherever a clear does.
    assert callers == {
        path.name
        for path in src.glob("*.py")
        if "carry_put_back(" in path.read_text(encoding="utf-8")
    }


def test_a_new_page_made_by_a_merge_gets_the_clears_of_its_sources(root: Path) -> None:
    wiki = root / "wiki"
    for stem in ("auto-one", "auto-two"):
        (wiki / f"{stem}.md").write_text(
            f"---\nname: {stem}\ntype: feedback\n---\n\nBody.\n", encoding="utf-8"
        )
    store = facade_for(root)
    append_clears(store, [_clear("name:auto-two")])
    card = _withheld_on(store, "name:auto-two")
    queue = wiki / "_pending_merges.md"
    write_pending_merge(
        queue,
        store=store,
        merge_target_name="Both Topics",
        sources=[str(wiki / "auto-one.md"), str(wiki / "auto-two.md")],
        rationale="r",
        draft_merged_body="---\nname: Both Topics\ntype: feedback\n---\n\nMerged. "
        f"{card.pointer}\n",
        confidence=0.9,
        write_kind="create-merged",
    )
    result = resolve_merge(queue, parse_pending_merges(queue)[0].id, "approve", store=store)
    assert result["ok"] is True, result
    assert _stands(store, "name:both-topics")
    assert _may_go_back(store, card, "name:both-topics")


def test_a_rename_keeps_the_clear_because_the_uid_stays(root: Path) -> None:
    store = facade_for(root)
    path = root / "wiki" / "aaaa0001-old-name.md"
    path.write_text(page("aaaa0001", "company", "Old Name"), encoding="utf-8")
    append_clears(store, [_clear("aaaa0001")])
    preview = build_rename_preview(store, "aaaa0001", "New Name", reslug=True)
    apply_rename(store, preview, by="test")
    (renamed,) = (root / "wiki").glob("*new-name.md")
    meta, _ = parse_frontmatter(renamed.read_text(encoding="utf-8"))
    assert _stands(store, clear_page_ref(meta["uid"], renamed.stem))


def test_a_persons_verdict_survives_the_merge_and_the_next_reconcile(root: Path) -> None:
    store = facade_for(root)
    verdict = _clear("aaaa0001", by=BY_ALLOWLIST)
    append_clears(store, [verdict])
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 1
    assert carry_clears(store, ["aaaa0002"], "aaaa0003") == 1

    wanted = {("aaaa0001", RULE, KEY): "new-rev"}
    clears = reconcile_allowlist(store, read_clears(store), wanted)
    for ref in ("aaaa0001", "aaaa0002", "aaaa0003"):
        assert clears.standing(ref, RULE, KEY, "new-rev") is not None
    before = len(list(read_clears(store)))
    reconcile_allowlist(store, read_clears(store), wanted)
    assert len(list(read_clears(store))) == before

    clears = reconcile_allowlist(store, read_clears(store), {})  # the verdict is withdrawn
    for ref in ("aaaa0001", "aaaa0002", "aaaa0003"):
        assert clears.standing(ref, RULE, KEY, "new-rev") is None


def test_a_persons_verdict_replaces_the_targets_librarian_clear(root: Path) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("aaaa0001", by=BY_ALLOWLIST), _clear("aaaa0002")])
    assert carry_clears(store, ["aaaa0001"], "aaaa0002") == 1
    kept = read_clears(store).last("aaaa0002", RULE, KEY)
    assert kept is not None and kept.by == BY_ALLOWLIST


@pytest.mark.parametrize("by", [BY_ALLOWLIST, BY_OPERATOR])
def test_a_persons_row_for_every_page_comes_before_the_librarians(root: Path, by: str) -> None:
    store = facade_for(root)
    append_clears(store, [_clear("*", by=by), _clear("aaaa0001")])
    found = read_clears(store).standing("aaaa0001", RULE, KEY, REV)
    assert found is not None and found.by == by
